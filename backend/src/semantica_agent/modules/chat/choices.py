"""Resolve competing meanings against one authorized search."""

import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime

from semantica_agent.modules.mcp import evidence
from semantica_agent.modules.query.mapping import Mapping
from semantica_agent.modules.query.targets import UNKNOWN, physical_scope, refusal
from semantica_agent.modules.retrieval.catalog import _active
from semantica_agent.modules.retrieval.postgres import contains_term

_EXPLAIN_NOUN = (
    r"(?:统计|计算|业务)?(?:口径|定义|方法|规则|公式|方式|逻辑|过程|原理|步骤|含义)"
)
_EXPLAIN_VERB = re.compile(
    r"(?:如何|怎么|怎样)(?:计算|算|统计|理解)|解释|说明|什么意思|是什么|介绍|区别|差异"
)
_EXPLAIN_HEAD = re.compile(rf"{_EXPLAIN_NOUN}(?:[呢吗呀啊吧])?$")
_EXPLAIN = re.compile(rf"{_EXPLAIN_VERB.pattern}|{_EXPLAIN_NOUN}")
_PREP_BACKREF = re.compile(
    rf"(?:按|按照|基于|根据)[^，,。？！?!]{{0,8}}?{_EXPLAIN_NOUN}下?"
    rf"|{_EXPLAIN_NOUN}下"
)
_LEADING_POLITE = re.compile(r"^(?:请问|你好|您好|麻烦问一下|麻烦问下|麻烦|请教一下|请教)[，,、]*")
_QUERY_DEFINITION = re.compile(
    r"^请?(?:帮我)?查询((?:(?!(?:并且|(?<![合兼吞归一相])并(?![行购列举网入发])|同时|顺便|以及"
    r"|然后|另外|还有|[。？！?!，,;；]|\.(?![a-z0-9])|(?<![a-z0-9])\.)).)+?"
    r"(?:(?:定义|口径|公式|规则|含义|逻辑|方法|方式|过程|原理|步骤|区别|差异)"
    r"(?:是什么|什么意思)?|是什么|什么意思))$"
)
_DATA_REQUESTS = re.compile(
    r"sql|取数|查询|统计|计算|汇总|多少|几[个张笔单次条家]|排名|明细|导出|列出|给出|展示|报出"
    r"|汇报|输出|返回|数值|数据|实际(?:金额|数值|值|结果|销量|收入|数量|数据)"
    r"|真实(?:金额|数值|数据)|具体(?:数值|金额|数据)|查一下|查下|看下|看一下|算一下|算下"
    r"|拉一下|拉取|(?:上|本|这|前|去|今|明|下)个?(?:周|星期|礼拜|月|季度?|年|天|日)"
    r"|昨日|昨天|前天|今日|今天|最近|[0-9]{4}年|[0-9]{1,2}月份?|[0-9]{4}[-/][0-9]{1,2}"
    r"|q[1-4]|第[1-4一二三四]季度"
    r"|(?:近|过去)[0-9一二三四五六七八九十两半]+个?(?:天|日|周|星期|礼拜|月|季度?|年)"
    r"|趋势|同比|环比|占比|分布"
)
_CLAUSE_SPLIT = re.compile(
    r"并且|(?<![合兼吞归一相])并(?![行购列举网入发])|同时|顺便|以及|然后|另外|还有"
    r"|[。？！?!，,;；]|\.(?![a-z0-9])|(?<![a-z0-9])\."
)
_POLITE_FILLER = re.compile(r"^(?:请问|你好|您好|麻烦问一下|麻烦问下|麻烦|请教一下|请教)$")


def _explain_clause(clause):
    """A verbless clause asks for a definition only when the definition noun is its head."""
    cleaned = _PREP_BACKREF.sub(" ", clause)
    ok = bool(_EXPLAIN_VERB.search(cleaned) or _EXPLAIN_HEAD.search(cleaned))
    return ok, cleaned


def explanation_only(question):
    text = re.sub(r"\s+", "", question.casefold()).rstrip("？?。！!，,；;.")
    text = _LEADING_POLITE.sub("", text)
    # Only a single-clause definition lookup consumes a leading 查询.
    if match := _QUERY_DEFINITION.match(text):
        text = match.group(1)
    clauses = [c for c in _CLAUSE_SPLIT.split(text) if c]
    if not clauses:
        return False
    cleaned_parts = []
    for clause in clauses:
        if _POLITE_FILLER.match(clause):
            continue
        ok, cleaned = _explain_clause(clause)
        if not ok:
            return False
        cleaned_parts.append(cleaned)
    if not cleaned_parts:
        return False
    remainder, count = _EXPLAIN.subn(" ", " ".join(cleaned_parts))
    return bool(count) and not _DATA_REQUESTS.search(remainder)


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


def _definitions(view, folded):
    today = datetime.now(UTC).date()
    for mention in view["mentions"]:
        term = mention["normalized_term"].casefold()
        if (
            term
            and contains_term(folded, term)
            and mention["mention_role"] == "primary_def"
            and _active(mention, today)
        ):
            yield term, mention


def _document_choices(ctx, result, view, query):
    """A zone definitions can distinguish business scopes, never authorize SQL."""
    groups = defaultdict(dict)
    folded = query.casefold()
    for term, mention in _definitions(view, folded):
        scope = (mention["business_domain"], mention["applicable_scope"])
        if all(scope):
            groups[term].setdefault(scope, mention)
    conflicts = [(term, rows) for term, rows in groups.items() if len(rows) > 1]
    if not conflicts:
        return Decision(can_generate_sql=False)
    if len(conflicts) > 1:
        return Decision(reason="同名定义过多，请先限定业务范围。", can_generate_sql=False)
    term, rows = conflicts[0]
    for i in (0, 1):
        explicit = {scope: m for scope, m in rows.items() if scope[i].casefold() in folded}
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
    folded = query.casefold()
    if _DATA_REQUESTS.search(folded):
        return Decision(reason=UNKNOWN, can_generate_sql=False)
    if release.a_recall_enabled and result["a_zone_chunks"]:
        return _document_choices(ctx, result, release.manifest, query)
    return Decision(can_generate_sql=False)


def _option(row, node, sql_refs=()):
    ref = row["entity_ref"]
    return dict(
        key=(row.get("column") or ref) if sql_refs else ref,
        title=row["display_name"],
        description=node["payload"].get("description") or row["display_name"],
        evidence_ref=ref,
        selected_refs=sorted(sql_refs),
        can_generate_sql=bool(sql_refs),
    )


def _has_hits(result):
    return any(
        result[k] for k in ("a_zone_chunks", "c_zone_hits", "b_zone_tables", "ambiguity_candidates")
    )


def _same_roles(refs, nodes):
    if not refs or any(nodes[r]["kind"] != "concept" for r in refs):
        return False
    if len(refs) == 1:
        return True
    identifiers = [
        {
            link["target"]
            for link in nodes[r]["payload"].get("relations", [])
            if link["type"] == "identified-by" and link["target"] in nodes
        }
        for r in refs
    ]
    return bool(set.intersection(*identifiers))


def _explanation(ctx, result, view, query):
    """Only merge roles with a common approved identity. Other choices stay read-only."""
    if not explanation_only(query):
        return None
    text = query.casefold()
    nodes = {
        n["id"]: n for n in view["graph"] if n["zone"] == "C" and n["id"] not in view["quarantine"]
    }
    matches = evidence.entity_matches(query, nodes)
    refs = {r for r, match in matches.items() if match.strong}
    groups = result["ambiguity_candidates"]
    if groups:
        if len(groups) != 1 or not 2 <= len(groups[0]["candidates"]) <= 5:
            return Decision(reason="请先限定要解释的业务范围。", can_generate_sql=False)
        group = groups[0]
        disputed = {c["entity_ref"] for c in group["candidates"]}
        if not disputed <= matches.keys():
            return Decision(reason="缺少可核验的定义。", can_generate_sql=False)
        if not _same_roles(disputed, nodes):
            options = []
            for row in group["candidates"]:
                ref = row["entity_ref"]
                _cite(ctx, result, ref, nodes[ref])
                options.append(_option(row, nodes[ref]))
            return Decision(
                question=f"请选择要解释的{group['term']}口径",
                options=options,
                can_generate_sql=False,
            )
        refs.update(disputed)
        result["ambiguity_candidates"] = []
    for hit in result["c_zone_hits"]:
        ref = hit["entity_ref"]
        if (
            ref in nodes
            and hit.get("source_path")
            and nodes[ref]["kind"] in {"knowledge", "rule", "scenario"}
        ):
            node = nodes[ref]
            if any(
                evidence.strong_term(text, ref, label, node["payload"])
                for label in [node["name"], *hit["display_name"].split(" / ")]
            ):
                refs.add(ref)
    if not refs:
        if (
            result["a_zone_chunks"]
            and "A" in ctx._choice_search[1]
            and ctx._choice_search[0].a_recall_enabled
        ):
            return _document_choices(ctx, result, view, query)
        return Decision(reason="当前发布缺少可核验的业务定义。", can_generate_sql=False)
    if len(refs) > 8:
        return Decision(reason="请限定要解释的业务范围。", can_generate_sql=False)
    for ref in sorted(refs):
        _cite(ctx, result, ref, nodes[ref])
    return Decision(
        selected_refs=sorted(refs),
        can_generate_sql=False,
        execution_notice="本轮仅解释已发布的业务定义，不生成 SQL。",
    )


def assess(state, ctx, result, kind, question):
    if not hasattr(ctx, "_choice_search"):
        if not _has_hits(result):
            return Decision(reason="当前发布缺少可核验证据，不能生成 SQL。", can_generate_sql=False)
        return Decision(reason="没有可核验的发布依据，已停止生成 SQL。", can_generate_sql=False)
    release, zones, query = ctx._choice_search
    folded = query.casefold()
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
            and evidence.strong_term(
                folded, node["id"], node["payload"]["display_name"], node["payload"]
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
        if kind == "warehouse" and (meaning := _explanation(ctx, result, view, query)):
            return meaning
    if not _has_hits(result):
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
                options.append(_option(row, nodes[ref]))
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
    matches = evidence.entity_matches(query, nodes)
    matched = {ref: match.term for ref, match in matches.items()}
    if not matched:
        # A table search can request static diagnostics only.
        if any(query == t["table_fqn"] for t in result["b_zone_tables"]):
            return Decision()
        return _unbound(ctx, result, release, query)
    # An explicit grouping must be accounted for before offering a metric alone.
    group_by = re.search(r"按([^，。]{1,64}?)(?:统计|汇总)", query)
    if (
        group_by
        and not groups
        and any(r.startswith("metric:") for r in matched)
        and not any(
            nodes[r]["kind"] in {"concept", "segment"} and term in group_by[1].casefold()
            for r, term in matched.items()
        )
    ):
        return Decision(reason="缺少可验证的分组维度。", can_generate_sql=False)
    # A valid dimension does not establish the requested business definition.
    if "A" in zones and release.a_recall_enabled:
        for term, mention in _definitions(view, folded):
            if not any(
                term in label.casefold() or mention["mention_id"] in nodes[ref]["sources"]
                for ref, label in matched.items()
            ):
                return _unbound(ctx, result, release, query)
    if any(nodes[ref]["payload"].get("metric_variants") for ref in matched):
        return Decision(
            reason="该指标包含未明确的版本，尚无唯一可核验公式。", can_generate_sql=False
        )
    bindings = _bindings(mapping, view, query, matched)
    disputed = {c["entity_ref"] for group in groups for c in group["candidates"]}
    if any(not m.strong and ref not in disputed for ref, m in matches.items()):
        return Decision(reason="请先澄清业务范围。", can_generate_sql=False)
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
    if not disputed and any(ref not in mapping.items for ref in selected):
        return Decision(
            selected_refs=sorted(selected),
            execution_notice="当前发布缺少有效的执行映射，仅解释业务定义。",
            can_generate_sql=False,
        )
    if disputed and any(
        ref not in mapping.items
        for ref in selected | {r for r in disputed if r.startswith("metric:")}
    ):
        return Decision(reason="缺少可验证的口径绑定。", can_generate_sql=False)
    _include_physical(ctx, result, mapping, selected, zones)
    if not groups:
        return Decision(selected_refs=sorted(selected) or None)
    group = groups[0]
    options = []
    for row in group["candidates"]:
        ref = row["entity_ref"]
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
        options.append(_option(row, nodes[ref], selected | {bound}))
    if len({o["key"] for o in options}) != len(options):
        return Decision(reason="口径标识不唯一，请限定数据集。", can_generate_sql=False)
    return Decision(
        question=f"请选择本次的{group['term']}口径", options=options, can_generate_sql=False
    )


def _bindings(mapping, view, query, matched):
    nodes = mapping.nodes
    candidates = evidence.matching_bindings(
        query, nodes, view["evidence"], matched, eligible=mapping.items
    )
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
    folded = query.casefold()
    for ref in view["quarantine"]:
        item = view["evidence"].get(ref)
        if item and ref.startswith(("metric:", "segment:")):
            payload = item["payload"]
        else:
            continue
        name = payload.get("display_name") or ref
        if not evidence.strong_term(folded, ref, name, payload):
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
