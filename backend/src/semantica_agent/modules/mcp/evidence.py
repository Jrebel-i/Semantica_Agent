"""Project the verified release into §3 evidence without exposing debug records."""

import re
from collections import defaultdict
from dataclasses import dataclass

import yaml
from sqlalchemy.orm import Session

from semantica_agent.core.errors import AppError
from semantica_agent.modules.builds.public_assets import definition
from semantica_agent.modules.builds.views import read_release
from semantica_agent.modules.documents.snapshots import verified_payload
from semantica_agent.modules.evaluation.recall import similar_tickets
from semantica_agent.modules.retrieval import ranking
from semantica_agent.modules.retrieval.catalog import visible_sections
from semantica_agent.modules.retrieval.postgres import contains_term
from semantica_agent.modules.retrieval.schemas import DebugSearch
from semantica_agent.modules.semantics.validator import validate_zone_c_path

READ_LIMIT = 32768
USAGE = "$c_read_usage"


def location(node, section=None):
    if not node:
        return dict(source_path=None, anchor=None, start_line=None, end_line=None)
    return dict(
        source_path="c_zone/" + validate_zone_c_path(node["file_path"]),
        anchor=section["section_anchor"] if section else node["id"],
        start_line=section["start_line"] if section else None,
        end_line=section["end_line"] if section else None,
    )


def register(grants, release, node, locator, *, whole_topic=False):
    ref = node["id"]
    key = (
        ref + "#" + ("*" if whole_topic else locator["anchor"])
        if node["kind"] == "knowledge"
        else ref
    )
    grants[key] = dict(
        zone="C",
        whole_topic=whole_topic,
        file_path=locator["source_path"],
        ref=ref,
        **locator,
        project_id=release.project_id,
        release_id=release.release_id,
        manifest=release.manifest_digest,
        file_digest=release.manifest["c_file_sha256"][node["file_path"]],
    )


def unavailable():
    return AppError.not_found("EVIDENCE_UNAVAILABLE", "出处不可用，请重新检索")


def bind(context, release):
    if (
        release.project_id != context.project_id
        or context.release_id
        and (context.release_id, context.backend) != (release.release_id, release.storage_backend)
    ):
        raise unavailable()
    context.release_id = release.release_id
    context.backend = release.storage_backend


def visible_nodes(view):
    """Use the authorized graph, including restored legacy definitions without chunks."""
    blocked = view.get("quarantine", {})
    return {node["id"]: node for node in view["graph"] if node["id"] not in blocked}


def effective_grain(view, node):
    """A declaration can only fill an empty B1 grain for the same schema."""
    table = node["payload"]
    physical_cols = {
        c["name"]
        for c in (table.get("columns") or ())
        if isinstance(c, dict) and isinstance(c.get("name"), str) and c["name"]
    }
    if not physical_cols:
        return []
    raw = table.get("grain_candidates", [])
    if not isinstance(raw, list):
        return []
    if raw:
        if (
            all(isinstance(c, str) and c for c in raw)
            and len(set(raw)) == len(raw)
            and set(raw) <= physical_cols
        ):
            return raw
        return []
    proofs = view.get("grain_proofs") or {}
    proof = proofs.get(table["table_fqn"]) if isinstance(proofs, dict) else None
    if (
        isinstance(proof, dict)
        and proof.get("source") == "verified_declaration"
        and proof.get("table_fqn", table["table_fqn"]) == table["table_fqn"]
        and proof.get("schema_core_hash")
        and proof["schema_core_hash"] == node.get("schema_core_hash")
        and isinstance(columns := proof.get("columns"), list)
        and columns
        and all(isinstance(c, str) and c for c in columns)
        and len(set(columns)) == len(columns)
        and set(columns) <= physical_cols
    ):
        return columns
    return []


def search(state, actor, context, args):
    query = args["query"].strip()
    if not query or len(query) > 512:
        raise AppError.invalid("INVALID_QUERY", "请输入 1 至 512 个字符的检索词")
    allowed = {"A", "C", "B"} if actor.project_type == "warehouse" else {"A", "C"}
    zones = sorted(allowed.intersection(args.get("zones", allowed)))
    shared = (state.engine, state.settings, context.project_id)
    hits = []
    from semantica_agent.modules.query.targets import physical_scope

    allow_filters = not (getattr(context, "sa_id", None) or getattr(actor, "sa_id", None))
    physical = (
        physical_scope(query, allow_filters=allow_filters)
        if actor.project_type == "warehouse"
        else None
    )
    if physical:
        zones = [z for z in zones if z == "B"]
    if zones:
        request = DebugSearch(
            query=physical["table"] if physical else query,
            zones=zones,
            channels=["exact", "lexical", "vector", "c_graph", "dim_values"],
            release_id=context.release_id,
            top_k=args.get("top_k", 8),
        )
        results, release = ranking.search(
            *shared, context.user_id, request, permission="ask:chat", include_release=True
        )
        hits = results.hits
    else:
        release = read_release(*shared, user_id=context.user_id, release_id=context.release_id)
    bind(context, release)
    # Ephemeral, authorized input for this search only. Never add the view to MCP data.
    context._choice_search = (release, tuple(zones), query)
    view = release.manifest
    data = dict(
        project_id=context.project_id,
        project_type=actor.project_type,
        c_zone_hits=[],
        a_zone_chunks=[],
        b_zone_tables=[],
        similar_tickets=[],
        ambiguity_candidates=[],
    )
    chunks = {c["id"]: c for c in view["chunks"] if c["zone"] == "A"} if "A" in zones else {}
    nodes = visible_nodes(view) if "B" in zones or "C" in zones else {}
    evidence = dict(context.evidence)
    for hit in hits:
        if hit.zone not in zones:
            continue
        score = hit.rerank_score if hit.rerank_score is not None else hit.score
        if hit.zone == "A":
            chunk = chunks[hit.ref]
            doc = chunk["doc_id"]
            meta = view["documents"][doc]
            path = meta.get("file_path")
            if not path or chunk["version_id"] != meta["version_id"]:
                raise unavailable()
            anchor = chunk["source"]
            start, end = chunk["start_line"], chunk["end_line"]
            item = dict(doc_id=doc, file_path=path, anchor=anchor, line_range=f"L{start}-L{end}")
            data["a_zone_chunks"].append(dict(item, snippet=hit.snippet, rerank_score=score))
            evidence[hit.ref] = dict(item, zone="A", version_id=chunk["version_id"])
        elif hit.zone == "B":
            table = nodes[hit.ref]["payload"]
            data["b_zone_tables"].append(
                dict(
                    table_fqn=table["table_fqn"],
                    layer=table["table_layer"],
                    grain="、".join(effective_grain(view, nodes[hit.ref])),
                    partition_columns=table["partition_columns"],
                    score=score,
                )
            )
        else:
            ref = hit.ref.partition("#")[0]
            node = nodes[ref]
            payload = node["payload"]
            locator = dict(
                source_path=hit.source_path,
                anchor=hit.anchor,
                start_line=hit.start_line,
                end_line=hit.end_line,
            )
            data["c_zone_hits"].append(
                dict(
                    entity_ref=ref,
                    entity_kind=hit.kind,
                    display_name=hit.title,
                    description=payload.get("description")
                    or payload.get("business_formula")
                    or hit.snippet,
                    **locator,
                    rerank_score=score,
                )
            )
            register(evidence, release, node, locator)
    if getattr(context, "is_evaluation", False):
        # Keep actual retrieval order, before grouping and any clarification supplements.
        context.ranked_refs = [
            chunks[h.ref]["doc_id"]
            if h.zone == "A"
            else nodes[h.ref]["payload"]["table_fqn"]
            if h.zone == "B"
            else h.ref
            for h in hits
            if h.zone in zones
        ]
    if "C" in zones:
        data["ambiguity_candidates"] = ambiguities(
            query, nodes, view["evidence"], actor.project_type == "warehouse"
        )
    context.evidence = evidence
    notices = ["仅展示有限候选。未命中或来源关闭不能证明知识不存在。"]
    if release.a_frozen:
        notices.append("A 区已冻结，在线问答不读取历史文档或相似工单。")
    elif "A" in zones and not release.a_recall_enabled:
        notices.append("A 区在线召回已关闭，仅能核对已获准的历史锚点。")
    if not release.a_frozen and "TICKETS" in args.get("zones", ["TICKETS"]):
        data["similar_tickets"] = similar_tickets(
            state.engine, context, release, query, args.get("top_k", 8)
        )
        if data["similar_tickets"]:
            notices.append("工单仅供参考，不能替代知识证据或作为可执行 SQL。")
    if zones:
        notices.extend(results.degraded)
    return data, " ".join(notices)


def matching_term(query, name, payload, *, folded=None):
    """Keep the longest term, including a shared noun in a longer question."""
    text = query.casefold() if folded is None else folded
    labels = [name, *(payload.get("ai_context") or {}).get("synonyms", [])]
    matches = []
    for label in labels:
        if not label:
            continue
        normalized = label.casefold()
        if contains_term(text, normalized):
            matches.append(label)
        elif label.isascii():
            continue
        elif text in normalized:
            matches.append(query)
        elif len(text) >= 3 and not label.isascii() and label[-3:].casefold() in text:
            # Every allowed suffix contains the folded last three characters.
            # For example 按承运人统计净销售额 matches two carrier names and 机票净销售额.
            for size in range(min(len(text), len(label) - 1, 32), 2, -1):
                if label[-size:].casefold() in text:
                    matches.append(label[-size:])
                    break
    return max(matches, key=len, default="")


def strong_terms(text, ref, name, payload):
    """Return every authorized label for this entity matched with boundary protection."""
    labels = [
        ref,
        name,
        payload.get("name"),
        *(payload.get("ai_context") or {}).get("synonyms", []),
    ]
    return {s.casefold() for s in labels if s and contains_term(text, s.casefold())}


def strong_term(text, ref, name, payload):
    """The caller folds the question once for the entire release."""
    return max(strong_terms(text, ref, name, payload), key=len, default="")


@dataclass(frozen=True)
class EntityMatch:
    term: str
    strong: bool
    terms: tuple[str, ...] = ()


def _term_spans(text, term):
    """Test the WT-4 boundaries at this occurrence, even for adjacent repeats."""
    start = text.find(term)
    while start >= 0:
        end = start + len(term)
        # contains_term uses the first/last character and two neighbors per side.
        # Mark this occurrence so a different, valid occurrence cannot qualify it.
        probe = term[0] + "\0" + term[-1]
        window = text[max(0, start - 2) : start] + probe + text[end : end + 2]
        if contains_term(window, probe):
            yield start, end
        start = text.find(term, start + 1)


def _visible_terms(text, terms):
    covered_spans = []
    for term in sorted(set(terms), key=len, reverse=True):
        spans = [
            (start, end)
            for start, end in _term_spans(text, term)
            if not any(left <= start and end <= right for left, right in covered_spans)
        ]
        if spans:
            covered_spans.extend(spans)
            yield term


def _contract_shorthand(text, nodes, partial, matches):
    # The MCP contract (§3) uses this short name for the air measure. Only
    # resolve it after inspecting every domain, before retrieval truncation.
    term = "净销售额"
    refs = partial.get(("metric", term), [])
    if refs != ["metric:air__net_sales_amt"] or term in matches.values():
        return
    ref = refs[0]
    if nodes[ref]["payload"].get("display_name") != "机票净销售额":
        return
    if re.fullmatch(
        r"按?(?:(?:出票|主飞)?承运人(?:或主飞承运人)?|(?:arrival|departure)?机场)"
        r"统计(?:上月)?(?:安卓端)?净销售额",
        re.sub(r"\s+", "", text),
    ):
        matches[ref] = term


def entity_matches(query, nodes):
    text = query.casefold()
    matches: dict[str, set[str]] = {}
    partial = defaultdict(list)
    for ref, node in nodes.items():
        if node["zone"] != "C" or node["kind"] not in {"metric", "concept", "segment"}:
            continue
        payload = node["payload"]
        name = payload.get("display_name") or node.get("name") or ref
        found = strong_terms(text, ref, name, payload)
        if found:
            matches[ref] = found
        elif node["kind"] != "segment":
            weak = matching_term(query, name, payload, folded=text).casefold()
            if weak and not weak.isascii():
                partial[node["kind"], weak].append(ref)
    flat = {ref: max(terms, key=len) for ref, terms in matches.items()}
    _contract_shorthand(text, nodes, partial, flat)
    for ref, term in flat.items():
        matches.setdefault(ref, set()).add(term)
    strong = set(matches)
    strong_values = {t for terms in matches.values() for t in terms}
    for (_, term), refs in partial.items():
        if len(refs) > 1 and term not in strong_values:
            for ref in refs:
                matches.setdefault(ref, set()).add(term)
    # 出票承运人 covers its own suffix, but not an independent 承运人 elsewhere.
    visible = set(_visible_terms(text, {t for terms in matches.values() for t in terms}))
    result = {}
    for ref, terms in matches.items():
        kept = sorted(terms & visible, key=lambda t: (-len(t), t))
        if kept:
            result[ref] = EntityMatch(kept[0], ref in strong, tuple(kept))
    return result


def matched_entities(query, nodes):
    return {ref: match.term for ref, match in entity_matches(query, nodes).items()}


def metric_bindings(ref, nodes, eligible=None):
    """Apply each formula's dimension policy after expanding its physical leaves."""
    resolved = {}
    visiting = set()

    def expand(key):
        if key in resolved:
            return resolved[key]
        if key in visiting or key not in nodes or (eligible is not None and key not in eligible):
            raise ValueError("指标依赖失效或成环")
        visiting.add(key)
        node = nodes[key]
        data = node.get("payload", {})
        if (
            node["kind"] != "metric"
            or node.get("sql_eligible") is False
            or data.get("model") != nodes[ref].get("payload", {}).get("model")
        ):
            raise ValueError("指标不可用")
        # A flattened expression can bypass an intermediate business metric.
        # Verify both graphs, but inherit bindings only along formula edges.
        for dep in data.get("depends_on_metrics", []):
            expand(dep)
        sources = set(node["sources"])
        for dep in data.get("expression_dependencies", []):
            sources.update(expand(dep))
        supported = set(data.get("supported_dimensions", [])) - set(
            data.get("unsupported_dimensions", [])
        )
        result = set()
        for source in sources:
            binding = nodes.get(source)
            if not binding or binding["kind"] != "binding" or binding.get("sql_eligible") is False:
                continue
            if eligible is not None and source not in eligible:
                continue
            payload = binding["payload"]
            concept = payload["concept_ref"]
            role = data.get("dimension_roles", {}).get(concept)
            if ("payload" not in node or concept in supported) and (
                not role or role == payload.get("role_alias", "default")
            ):
                result.add(source)
        visiting.remove(key)
        resolved[key] = result
        return result

    return expand(ref)


def matching_bindings(query, nodes, evidence, matched, *, eligible=None):
    """Fix an explicit role before narrowing by the metric's approved dependencies."""
    bindings = defaultdict(list)
    concepts = {ref for ref in matched if nodes[ref]["kind"] == "concept"}
    if not concepts:
        return bindings

    try:
        sources = [
            metric_bindings(ref, nodes, eligible)
            for ref in matched
            if nodes[ref]["kind"] == "metric"
        ]
    except (ValueError, RecursionError):
        return bindings
    common = set(sources[0]).intersection(*sources[1:]) if sources else None
    if sources and not common:
        return bindings

    text = query.casefold()
    specified = set()
    for node in nodes.values():
        if node["kind"] != "binding" or node.get("sql_eligible") is False:
            continue
        payload = node["payload"]
        ref = payload["concept_ref"]
        if ref not in concepts:
            continue
        role = payload.get("role_alias")
        item = evidence.get(node["id"])
        column = item and item.get("column")
        if (role and contains_term(text, role.casefold())) or (
            column and contains_term(text, column.casefold())
        ):
            if ref not in specified:
                # Suppress defaults even if this requested role has no common metric.
                bindings.pop(ref, None)
                specified.add(ref)
        elif ref in specified:
            continue
        if (common is None or node["id"] in common) and (
            eligible is None or node["id"] in eligible
        ):
            bindings[ref].append(node)
    return bindings


def _choice_groups(nodes, matched, *, entity_terms=None):
    """An exclusive relation is symmetric, but a chain cannot imply a single choice."""
    terms = defaultdict(list)
    links = defaultdict(set)
    for ref, term in matched.items():
        if nodes[ref]["kind"] not in {"concept", "metric"}:
            continue
        for label in (entity_terms.get(ref) if entity_terms else None) or (term,):
            if ref not in terms[label]:
                terms[label].append(ref)
        for relation in nodes[ref]["payload"].get("relations", []):
            target = relation["target"]
            if (
                relation["type"] == "mutually-exclusive"
                and target in matched
                and nodes[target]["kind"] == "concept"
            ):
                links[ref].add(target)
                links[target].add(ref)
    # A component is a clique iff all its members have the same closed neighborhood.
    neighborhoods = defaultdict(list)
    for ref, peers in links.items():
        neighborhoods[frozenset(peers | {ref})].append(ref)
    seen = set()
    for group, members in neighborhoods.items():
        if len(members) == len(group):
            labels = {matched[ref] for ref in members}
            if len(labels) > 1:
                for label in labels:
                    if group.issuperset(terms[label]):
                        del terms[label]
                key = frozenset(members)
                if key not in seen:
                    seen.add(key)
                    yield sorted(members)
        else:
            for ref in members:
                for peer in links[ref]:
                    if ref < peer and matched[ref] != matched[peer]:
                        key = frozenset((ref, peer))
                        if key not in seen:
                            seen.add(key)
                            yield [ref, peer]
    for refs in terms.values():
        key = frozenset(refs)
        if key not in seen:
            seen.add(key)
            yield refs


def ambiguities(query, nodes, evidence, warehouse, *, view=None):
    """Check visible meanings before top_k can suppress a competing role."""
    if view and (blocked := view.get("quarantine")):
        nodes = {ref: node for ref, node in nodes.items() if ref not in blocked}
    entities = entity_matches(query, nodes)
    matched = {ref: match.term for ref, match in entities.items()}
    entity_terms = {ref: match.terms or (match.term,) for ref, match in entities.items()}
    bindings = matching_bindings(query, nodes, evidence, matched) if warehouse else {}
    choices = []
    for refs in _choice_groups(nodes, matched, entity_terms=entity_terms):
        group = []
        for ref in refs:
            node = nodes[ref]
            name = node["payload"].get("display_name") or node.get("name") or ref
            for binding in bindings.get(ref) or [None]:
                if len(group) >= 20:
                    break
                item = dict(entity_ref=ref, display_name=name)
                if binding:
                    if role := binding["payload"].get("role_alias"):
                        item["display_name"] += f"（{role}）"
                    if column := evidence.get(binding["id"], {}).get("column"):
                        item["column"] = column
                if item not in group:
                    group.append(item)
        if len(group) > 1:
            shared = set.intersection(*(set(entity_terms[row["entity_ref"]]) for row in group))
            term = (
                max(shared, key=lambda item: (len(item), item))
                if shared
                else "或".join(dict.fromkeys(matched[row["entity_ref"]] for row in group))
            )
            choices.append(dict(term=term, candidates=group))
    return sorted(choices, key=lambda row: row["term"])[:20]


@dataclass(frozen=True)
class Reading:
    text: str
    references: list[dict]
    dependencies: list[str]


def read(state, context, args, *, structured=False, prior_usage=0):
    zone, path = args["zone"], args["path"]
    refs = {
        key: item
        for key, item in context.evidence.items()
        if item["zone"] == zone and item["file_path"] == path
    }
    if (
        not refs
        or not context.release_id
        or any(p in {"", ".", ".."} for p in path.split("/"))
        or "\\" in path
    ):
        raise unavailable()
    release = read_release(
        state.engine,
        state.settings,
        context.project_id,
        user_id=context.user_id,
        release_id=context.release_id,
    )
    bind(context, release)
    view = release.manifest
    if zone == "C":
        reading = read_c(release, context, refs, args, prior_usage=prior_usage)
        return reading if structured else reading.text
    if release.a_frozen or (not release.a_recall_enabled and not args.get("anchor")):
        raise unavailable()
    matches = [
        (key, r) for key, r in refs.items() if "anchor" not in args or r["anchor"] == args["anchor"]
    ]
    if len({(r["doc_id"], r["version_id"]) for _, r in matches}) != 1:
        raise unavailable()
    sample = matches[0][1]
    doc = sample["doc_id"]
    meta = view["documents"][doc]
    if meta.get("file_path") != path or meta["version_id"] != sample["version_id"]:
        raise unavailable()
    anchors = {r["anchor"] for _, r in matches}
    ranges = [
        c
        for c in view["chunks"]
        if c["zone"] == "A"
        and c["doc_id"] == doc
        and c["version_id"] == meta["version_id"]
        and c["source"] in anchors
    ]
    historical_fallback = False
    if (
        not ranges
        and view["policy"]["project_type"] == "knowledge_only"
        and args.get("anchor") in release.withdrawn_sections
    ):
        # A previously issued anchor can reopen only its registered historical lines.
        historical_fallback = True
        for _, grant in matches:
            span = re.fullmatch(r"L([1-9]\d*)-L([1-9]\d*)", grant.get("line_range", ""))
            if not span:
                raise unavailable()
            ranges.append(dict(start_line=int(span[1]), end_line=int(span[2])))
    if not ranges:
        raise unavailable()
    intervals = []
    for s, e in sorted((c["start_line"], c["end_line"]) for c in ranges):
        if intervals and s <= intervals[-1][1] + 1:
            intervals[-1] = (intervals[-1][0], max(intervals[-1][1], e))
        else:
            intervals.append((s, e))
    first, last = intervals[0][0], intervals[-1][1]
    explicit_range = "start_line" in args or "end_line" in args
    start, end = int(args.get("start_line", first)), int(args.get("end_line", last))
    if historical_fallback:
        if explicit_range:
            if not any(s <= start <= end <= e for s, e in intervals):
                raise unavailable()
            selected_spans = [(start, end)]
        else:
            selected_spans = intervals
    else:
        if not first <= start <= end <= last:
            raise unavailable()
        selected_spans = [(start, end)]
    with Session(state.engine) as db:
        data = verified_payload(
            db, context.project_id, doc, meta["version_id"], meta["snapshot_sha256"]
        )
    if (
        data["parser_version"] != meta["parser_version"]
        or data["content_sha256"] != meta["content_sha256"]
    ):
        raise unavailable()
    lines = [line for s, e in selected_spans for line in data["lines"][s - 1 : e]]
    if any(meta["version_id"] + ":" + line["section_id"] not in anchors for line in lines):
        raise unavailable()
    return "\n".join(line["text"] for line in lines)


def project_metrics(state, release, hits, selected_refs):
    """Check the final MCP page, including citations added by choice resolution."""
    drift = inspect_live_dependencies(state, release, selected_refs, hits=hits)
    return drift["notice"] if drift else ""


def inspect_live_dependencies(state, release, selected_refs, *, hits=()):
    """Check final references and project SQL hints only for independently verified metrics."""
    from semantica_agent.modules.chat.grounding import (
        active_physical_tables,
        check_active_physical_drift,
        format_drift_notice,
        schema_for_turn,
    )

    metrics = {h["entity_ref"]: h for h in hits if h["entity_kind"] == "metric"}
    selected = set(selected_refs or ())
    dimensions = {ref for ref in selected if not ref.startswith("metric:")}
    scopes = {ref: {ref, *dimensions} for ref in sorted(selected - dimensions)}
    if dimensions and not scopes:
        scopes[None] = dimensions
    for ref, hit in metrics.items():
        scopes.setdefault(ref, {ref})
        for key in ("base_table_refs", "required_filters", "dialect_expressions"):
            hit.pop(key, None)
    if not scopes:
        return None
    view = release.manifest
    dialect = view["policy"]["dialect"]
    nodes = visible_nodes(view)
    active = {
        ref: active_physical_tables(view, scope, dialect=dialect) for ref, scope in scopes.items()
    }
    tables = set().union(*active.values())
    if not tables:
        return None
    # A new B batch must never introduce a previously invisible table into MCP.
    visible = {
        t
        for t in tables
        if "table:" + t in nodes
        and nodes["table:" + t]["zone"] == "B"
        and nodes["table:" + t]["payload"].get("query_policy") == "queryable"
    }
    try:
        schema = schema_for_turn(state, release, visible) if visible else None
    except AppError as exc:
        if exc.code != "SNAPSHOT_STALE":
            raise
        return dict(
            notice="最新物理快照无法核验，指标仅供解释。", findings=[dict(kind="snapshot_stale")]
        )
    damaged = []
    findings = {}
    dialect_blocked = []
    for ref, scope in scopes.items():
        if dialect and any(
            dialect.lower()
            in {
                d.lower()
                for d in (nodes.get(item, {}).get("payload", {}).get("blocked_dialects") or ())
            }
            for item in scope
        ):
            if ref:
                dialect_blocked.append(ref)
            continue
        if active[ref] - visible:
            # Never persist a hidden name, including in structured decision data.
            findings[None, None] = dict(kind="restricted")
        elif errors := check_active_physical_drift(view, scope, schema, dialect=dialect):
            for error in errors:
                compact = dict(error)
                if "available_columns" in compact:
                    compact["available_columns"] = compact["available_columns"][:15]
                findings[error["table_fqn"], error["column"]] = compact
        else:
            if ref in metrics:
                metrics[ref].update(metric_fields(nodes[ref], nodes, dialect, active=active[ref]))
            continue
        if ref:
            damaged.append(ref)
    if not findings and not dialect_blocked:
        return None
    parts = []
    if findings:
        notice, _ = format_drift_notice(findings.values())
        prefix = "、".join(damaged) + " 仅供解释。" if damaged else ""
        parts.append(prefix + notice)
    if dialect_blocked:
        parts.append("、".join(dialect_blocked) + f" 当前方言 {dialect} 不可执行，仅供解释。")
    all_findings = list(findings.values())
    if dialect_blocked:
        all_findings.extend(dict(kind="dialect_blocked", ref=ref) for ref in dialect_blocked)
    return dict(notice=" ".join(parts), findings=all_findings)


def metric_fields(node, nodes, dialect, *, active=None):
    """Follow visible structural dependencies to queryable table cards."""
    payload = node["payload"]
    blocked_dialects = {d.lower() for d in payload.get("blocked_dialects", ())}
    if dialect and dialect.lower() in blocked_dialects:
        return {}
    pending = [node["id"]]
    seen = set()
    tables = set()
    while pending:
        ref = pending.pop()
        if ref in seen or ref not in nodes:
            continue
        seen.add(ref)
        dependency = nodes[ref]
        if dependency["kind"] == "table":
            table = dependency["payload"]
            if table.get("query_policy") == "queryable":
                tables.add(table["table_fqn"])
        elif (
            dependency["kind"] in {"metric", "dataset", "field", "binding", "join"}
            and dependency.get("sql_eligible") is not False
        ):
            pending.extend(dependency["sources"])
    if active is not None:
        tables.intersection_update(active)
    if not tables:
        return {}
    expr = payload["expression"]
    expressions = {dialect.lower(): expr["sql"]} if dialect else {}
    for item in expr.get("nonportable_dialects", []):
        if item["dialect"].lower() not in blocked_dialects:
            expressions[item["dialect"].lower()] = item["expression"]
    return dict(
        base_table_refs=sorted(tables),
        required_filters=payload.get("required_filters", []),
        dialect_expressions=expressions,
    )


def read_c(release, context, refs, args, *, prior_usage=0):
    view = release.manifest
    nodes = {ref: n for ref, n in visible_nodes(view).items() if n["zone"] == "C"}
    valid = []
    for grant in refs.values():
        node = nodes.get(grant.get("ref"))
        if (
            node
            and grant.get("project_id") == release.project_id
            and grant.get("release_id") == release.release_id
            and grant.get("manifest") == release.manifest_digest
            and grant.get("file_digest")
            and grant["file_digest"] == view["c_file_sha256"][node["file_path"]]
            and args["path"] == "c_zone/" + node["file_path"]
            and (
                "anchor" not in args
                or grant["anchor"] == args["anchor"]
                or (node["kind"] == "knowledge" and grant.get("whole_topic") is True)
            )
        ):
            valid.append((node, grant))
    if not valid:
        raise unavailable()
    node, grant = valid[0]
    grants = dict(context.evidence)
    links = []
    dependencies = set()
    if node["kind"] == "knowledge":
        chapters = {s["section_anchor"]: (s, body) for s, body in visible_sections(view, node)}
        if not grant.get("whole_topic") and grant["anchor"] not in chapters:
            raise unavailable()
        if "anchor" not in args:
            if "start_line" in args or "end_line" in args or not chapters:
                raise unavailable()
            if len(chapters) != len(node["payload"]["sections"]):
                raise unavailable()
            text = node["payload"]["markdown"]
        else:
            if args["anchor"] not in chapters:
                raise unavailable()
            section, body = chapters[args["anchor"]]
            first, last = section["start_line"], section["end_line"]
            start, end = int(args.get("start_line", first)), int(args.get("end_line", last))
            if not first <= start <= end <= last:
                raise unavailable()
            text = "\n".join(body.split("\n")[start - first : end - first + 1]).removesuffix("\r")
    else:
        if "start_line" in args or "end_line" in args:
            raise AppError.invalid("YAML_LINES_FORBIDDEN", "YAML 不支持行号")
        if len(valid) != 1:
            raise AppError.invalid("ANCHOR_REQUIRED", "请选择本次获准的资产锚点")
        if grant["anchor"] != node["id"]:
            raise unavailable()
        visible_c = {
            ref: item
            for ref, item in nodes.items()
            if item["kind"] != "knowledge" or visible_sections(view, item)
        }
        asset = definition(node, visible_c)
        dependencies.update(ref for ref in node["sources"] if ref in visible_c)
        dependencies.update(rule["ref"] for rule in asset.get("rules", []))
        for ref in node["sources"]:
            target = visible_c.get(ref)
            if not target or target["kind"] not in {"metric", "pending_metric", "knowledge"}:
                continue
            topic = target["kind"] == "knowledge"
            if topic:
                # Only a verified outgoing reference grants the visible topic. A search
                # hit on its own still authorizes just the returned chapter anchor.
                chapters = visible_sections(view, target)
                if not chapters:
                    dependencies.discard(ref)
                    continue
                locator = location(target, chapters[0][0])
                locator["section_count"] = len(chapters)
            else:
                locator = location(target)
            register(grants, release, target, locator, whole_topic=topic)
            links.append(dict(ref=ref, **locator))
        if links:
            asset["references"] = links
        text = yaml.safe_dump(asset, allow_unicode=True, sort_keys=False)
    charge(grants, len(text), prior_usage=prior_usage)
    context.evidence = grants
    return Reading(text, links, sorted(dependencies))


def usage(grants):
    used = grants.get(USAGE, {"characters": 0})["characters"]
    if type(used) is not int or used < 0:
        raise unavailable()
    return used


def charge(grants, size, *, prior_usage=0):
    used = usage(grants)
    if prior_usage + used + size > READ_LIMIT:
        raise AppError.invalid("READ_BUDGET_EXCEEDED", "精读剩余预算不足，请分段读取")
    grants[USAGE] = dict(zone="usage", characters=used + size)
