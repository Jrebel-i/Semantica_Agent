"""Resolve competing meanings against one authorized search."""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime

from semantica_agent.modules.mcp import evidence
from semantica_agent.modules.query.mapping import Mapping
from semantica_agent.modules.query.targets import UNKNOWN, physical_scope, refusal
from semantica_agent.modules.retrieval.catalog import _active


@dataclass
class Decision:
    reason: str | None = None
    execution_notice: str | None = None
    options: list[dict] = field(default_factory=list)
    question: str = ""
    selected_refs: list[str] | None = None
    can_generate_sql: bool = True


def _cite(ctx, result, ref, node):
    if any(hit["entity_ref"] == ref for hit in result["c_zone_hits"]):
        return
    locator = evidence.location(node)
    data = node["payload"]
    result["c_zone_hits"].append(
        dict(
            entity_ref=ref,
            entity_kind=node["kind"],
            display_name=data.get("display_name") or ref,
            description=data.get("description") or data.get("business_formula") or ref,
            **locator,
            rerank_score=0.0,
        )
    )
    evidence.register(ctx.evidence, ctx._choice_search[0], node, locator)


def _document_choices(ctx, result, view, query):
    """A zone definitions can distinguish business scopes, never authorize SQL."""
    groups = defaultdict(dict)
    today = datetime.now(UTC).date()
    for mention in view["mentions"]:
        term = mention["normalized_term"]
        scope = (mention["business_domain"], mention["applicable_scope"])
        if (
            term
            and term.casefold() in query.casefold()
            and all(scope)
            and mention["mention_role"] == "primary_def"
            and _active(mention, today)
        ):
            groups[term.casefold()].setdefault(scope, mention)
    conflicts = [(term, rows) for term, rows in groups.items() if len(rows) > 1]
    if not conflicts:
        return Decision(can_generate_sql=False)
    if len(conflicts) > 1:
        return Decision(reason="同名定义过多，请先限定业务范围。", can_generate_sql=False)
    term, rows = conflicts[0]
    for i in (0, 1):
        explicit = {
            scope: m for scope, m in rows.items() if scope[i].casefold() in query.casefold()
        }
        rows = explicit or rows
    if len(rows) > 5:
        return Decision(reason="同名定义过多，请先限定业务范围。", can_generate_sql=False)
    if len(rows) == 1:
        result["a_zone_chunks"] = []
    options = []
    for scope, mention in sorted(rows.items()):
        anchor = mention["version_id"] + ":" + mention["section_id"]
        chunk = next(
            (
                c
                for c in view["chunks"]
                if c["zone"] == "A"
                and c["source"] == anchor
                and c["start_line"] <= mention["start_line"] <= mention["end_line"] <= c["end_line"]
            ),
            None,
        )
        if not chunk:
            return Decision(reason="无法核对完整定义的行号。", can_generate_sql=False)
        doc = chunk["doc_id"]
        path = view["documents"][doc]["file_path"]
        lines = f"L{chunk['start_line']}-L{chunk['end_line']}"
        item = dict(doc_id=doc, file_path=path, anchor=anchor, line_range=lines)
        ctx.evidence[chunk["id"]] = dict(item, zone="A", version_id=chunk["version_id"])
        if not any(
            h["anchor"] == anchor and h["line_range"] == lines for h in result["a_zone_chunks"]
        ):
            result["a_zone_chunks"].append(
                dict(item, snippet=chunk["text"][:512], rerank_score=0.0)
            )
        options.append(
            dict(
                key=mention["mention_id"],
                title=" · ".join(scope),
                description=mention["summary_claim"],
                evidence_ref=path + "#" + lines,
                selected_refs=[],
                can_generate_sql=False,
            )
        )
    if len(options) == 1:
        return Decision(can_generate_sql=False)
    return Decision(
        question=f"请选择“{term}”适用的业务范围", options=options, can_generate_sql=False
    )


def _unbound(ctx, result, release, query):
    # Only the gap message depends on intent. An unrecognized request cannot enable SQL.
    requests = (
        "sql",
        "取数",
        "查询",
        "统计",
        "计算",
        "汇总",
        "多少",
        "几张",
        "几笔",
        "排名",
        "明细",
    )
    if any(word in query.casefold() for word in requests):
        return Decision(reason=UNKNOWN, can_generate_sql=False)
    if release.a_recall_enabled and result["a_zone_chunks"]:
        return _document_choices(ctx, result, release.manifest, query)
    return Decision(can_generate_sql=False)


def assess(state, ctx, result, kind, question):
    if not hasattr(ctx, "_choice_search"):
        if not any(
            result[k]
            for k in ("a_zone_chunks", "c_zone_hits", "b_zone_tables", "ambiguity_candidates")
        ):
            return Decision(reason="当前发布缺少可核验证据，不能生成 SQL。", can_generate_sql=False)
        return Decision(reason="没有可核验的发布依据，已停止生成 SQL。", can_generate_sql=False)
    release, zones, query = ctx._choice_search
    evidence.bind(ctx, release)
    view = release.manifest
    if query != question.strip() or view["policy"]["project_type"] != kind:
        raise evidence.unavailable()
    if kind == "warehouse" and (scope := physical_scope(query)):
        # Only ChatRun.content can authorize a physical scope in S09.
        if "B" in zones and any(t["table_fqn"] == scope["table"] for t in result["b_zone_tables"]):
            return Decision()
        return Decision(reason="无法核验所请求的物理表列。", can_generate_sql=False)
    if "C" in zones and (blocked := _quarantine(result, view, query)):
        return blocked
    if "C" in zones:
        pending = [
            node
            for node in view["graph"]
            if node["kind"] == "pending_metric"
            and (
                node["id"] in query
                or node["payload"]["display_name"].casefold() in query.casefold()
            )
        ]
        if pending:
            node = max(pending, key=lambda n: (n["id"] in query, len(n["payload"]["display_name"])))
            _cite(ctx, result, node["id"], node)
            return Decision(
                selected_refs=[node["id"]],
                execution_notice=f"“{node['payload']['display_name']}”待绑定，不能取数。",
                can_generate_sql=False,
            )
    if not any(
        result[k] for k in ("a_zone_chunks", "c_zone_hits", "b_zone_tables", "ambiguity_candidates")
    ):
        return Decision(reason="当前发布缺少可核验证据，请澄清指标或表列。", can_generate_sql=False)
    groups = result["ambiguity_candidates"]
    if len(groups) > 1 or any(not 2 <= len(g["candidates"]) <= 5 for g in groups):
        return Decision(reason="存在多组或过多同名口径，请先限定业务范围。", can_generate_sql=False)
    if kind != "warehouse" or not view["b_version"] or "C" not in zones:
        if groups:
            group = groups[0]
            options = []
            nodes = {node["id"]: node for node in view["graph"] if node["zone"] == "C"}
            for row in group["candidates"]:
                ref = row["entity_ref"]
                _cite(ctx, result, ref, nodes[ref])
                options.append(
                    dict(
                        key=ref,
                        title=row["display_name"],
                        description=nodes[ref]["payload"]["description"],
                        evidence_ref=ref,
                        selected_refs=[],
                        can_generate_sql=False,
                    )
                )
            return Decision(
                question=f"请选择本次的{group['term']}口径", options=options, can_generate_sql=False
            )
        if kind == "warehouse":
            return _unbound(ctx, result, release, query)
        if release.a_recall_enabled and result["a_zone_chunks"] and not result["c_zone_hits"]:
            return _document_choices(ctx, result, view, query)
        return Decision(can_generate_sql=False)
    mapping = Mapping(view)
    nodes = mapping.nodes
    matched = evidence.matched_entities(query, nodes)
    if not matched:
        # A table search can request static diagnostics only.
        if any(query == t["table_fqn"] for t in result["b_zone_tables"]):
            return Decision()
        return _unbound(ctx, result, release, query)
    # A valid dimension does not establish the requested business definition.
    if "A" in zones and release.a_recall_enabled:
        today = datetime.now(UTC).date()
        for mention in view["mentions"]:
            term = mention["normalized_term"].casefold()
            if (
                term
                and term in query.casefold()
                and mention["mention_role"] == "primary_def"
                and _active(mention, today)
                and not any(
                    term in label.casefold() or mention["mention_id"] in nodes[ref]["sources"]
                    for ref, label in matched.items()
                )
            ):
                return _unbound(ctx, result, release, query)
    if any(nodes[ref]["payload"].get("metric_variants") for ref in matched):
        return Decision(
            reason="该指标包含未明确的版本，尚无唯一可核验公式。", can_generate_sql=False
        )
    bindings = _bindings(mapping, view, query, matched)
    disputed = {c["entity_ref"] for group in groups for c in group["candidates"]}
    # Incomplete ambiguity evidence must never turn same-name metrics into a
    # multi-metric selection, even if one candidate was omitted upstream.
    meanings = defaultdict(set)
    for ref, term in matched.items():
        if ref.startswith("metric:"):
            meanings[term.casefold()].add(ref)
    if any(len(refs) > 1 and not refs <= disputed for refs in meanings.values()):
        return Decision(reason="同名指标候选不完整，请先澄清适用范围。", can_generate_sql=False)
    selected = set()
    for ref in matched:
        _cite(ctx, result, ref, nodes[ref])
        if ref in disputed:
            continue
        if ref.startswith("concept:"):
            if len(bindings.get(ref, [])) != 1:
                return Decision(
                    reason="当前数据集缺少唯一有效的口径绑定，不能生成 SQL。",
                    can_generate_sql=False,
                )
            selected.add(bindings[ref][0])
        else:
            selected.add(ref)
    _include_physical(ctx, result, mapping, selected, zones)
    if not groups:
        return Decision(selected_refs=sorted(selected) or None)
    group = groups[0]
    options = []
    for row in group["candidates"]:
        ref = row["entity_ref"]
        payload = nodes[ref]["payload"]
        if ref.startswith("metric:"):
            bound = ref
        else:
            matches = [
                b for b in bindings.get(ref, []) if mapping.items[b]["column"] == row.get("column")
            ]
            if len(matches) != 1:
                return Decision(reason="缺少可验证的口径绑定。", can_generate_sql=False)
            bound = matches[0]
        _include_physical(ctx, result, mapping, {bound}, zones)
        options.append(
            dict(
                key=row.get("column") or ref,
                title=row["display_name"],
                description=payload["description"],
                evidence_ref=ref,
                selected_refs=sorted(selected | {bound}),
                can_generate_sql=True,
            )
        )
    if len({o["key"] for o in options}) != len(options):
        return Decision(reason="口径标识不唯一，请限定数据集。", can_generate_sql=False)
    return Decision(
        question=f"请选择本次的{group['term']}口径", options=options, can_generate_sql=False
    )


def _bindings(mapping, view, query, matched):
    nodes = mapping.nodes
    candidates = evidence.matching_bindings(query, nodes, view["evidence"], matched)
    bindings = {}
    for ref, rows in candidates.items():
        bindings[ref] = []
        for node in rows:
            key = node["id"]
            if key not in mapping.items:
                continue
            item = mapping.items[key]
            payload = item["payload"]
            dataset = payload["dataset"]
            table = item["table_ref"]
            field = f"field:{dataset}.{payload['field']}"
            if (
                "dataset:" + dataset in mapping.datasets[table]
                and field in mapping.fields[table, item["column"]]
            ):
                bindings[ref].append(key)
    return bindings


def _include_physical(ctx, result, mapping, selected, zones):
    nodes = mapping.nodes
    for ref in sorted(selected):
        _cite(ctx, result, ref, nodes[ref])
        if "B" not in zones:
            continue
        item = mapping.items[ref]
        tables = set()
        if item["table_ref"]:
            tables.add(item["table_ref"])
        if ref.startswith("metric:"):
            fields = evidence.metric_fields(nodes[ref], nodes, None)
            tables.update(fields.get("base_table_refs", []))
        for table in sorted(tables):
            if not mapping.datasets.get(table) or any(
                t["table_fqn"] == table for t in result["b_zone_tables"]
            ):
                continue
            b = nodes["table:" + table]["payload"]
            result["b_zone_tables"].append(
                dict(
                    table_fqn=table,
                    layer=b["table_layer"],
                    grain="、".join(b.get("grain_candidates", [])),
                    partition_columns=b["partition_columns"],
                    score=0.0,
                )
            )


def _quarantine(result, view, query):
    for ref in view["quarantine"]:
        item = view["evidence"].get(ref)
        if item and ref.startswith(("metric:", "segment:")):
            payload = item["payload"]
        else:
            continue
        name = payload.get("display_name") or ref
        if ref.casefold() not in query.casefold() and not evidence.matching_term(
            query, name, payload
        ):
            continue
        if not any(hit["entity_ref"] == ref for hit in result["c_zone_hits"]):
            result["c_zone_hits"].append(
                dict(
                    entity_ref=ref,
                    entity_kind=ref.split(":")[0],
                    display_name=name,
                    description=payload.get("description") or name,
                    **evidence.location(None),
                    rerank_score=0.0,
                )
            )
        notice = f"“{name}”{refusal(view, [ref])}，已隔离，不能生成 SQL。"
        # Quarantined assets have no read grant. Only the approved public meaning
        # is available, without the disabled expression or its physical mapping.
        from semantica_agent.modules.builds.impacts import LABELS

        reasons = set(view["quarantine"][ref])
        if (
            ref.startswith("metric:")
            and payload.get("description")
            and reasons
            and reasons <= {LABELS["business_conflict"], LABELS["missing_exception"]}
        ):
            return Decision(selected_refs=[ref], execution_notice=notice, can_generate_sql=False)
        return Decision(selected_refs=[ref], reason=notice, can_generate_sql=False)
