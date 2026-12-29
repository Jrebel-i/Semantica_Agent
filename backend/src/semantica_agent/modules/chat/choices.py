"""Resolve competing meanings against one authorized search."""

import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal

from semantica_agent.modules.builds.impacts import LABELS
from semantica_agent.modules.mcp import evidence
from semantica_agent.modules.query.mapping import Mapping
from semantica_agent.modules.query.targets import UNKNOWN, physical_scope, refusal
from semantica_agent.modules.retrieval.catalog import _active
from semantica_agent.modules.retrieval.postgres import METADATA_INTENT, contains_term, identifiers

from .grounding import MAX_METADATA_TABLES, queryable_tables

_EXPLAIN_NOUN = r"(?:统计|计算|业务)?(?:口径|定义|方法|规则|公式|方式|逻辑|过程|原理|步骤|含义)"
_EXPLAIN_VERB = re.compile(
    r"(?:如何|怎么|怎样)(?:计算|算|统计|理解)|解释|说明|什么意思|是什么|介绍|区别|差异"
)
_NEGATED_EXPLAIN = re.compile(r"不(?:用|需要|要|必)(?:再)?(?:解释|说明|介绍)")
_EXPLAIN_HEAD = re.compile(rf"{_EXPLAIN_NOUN}(?:[呢吗呀啊吧])?$")
_METADATA_QUESTION = re.compile(
    r"(?:支持按?哪些维度(?:拆解|分组|分析)?|适用范围(?:是什么|有哪些))$"
)
_EXPLANATION_LIMIT = re.compile(
    r"仅(?:做|限|需)?(?:知识|口径|定义)?(?:解答|解释|说明)"
    r"|(?:不(?:用|需要?|要|必|再|去)?|无需|无须|别|禁止)(?:执行|生成|进行|做)?(?:取数|查询|查数|sql)"
)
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
    r"sql|取数|查数|查询|统计|计算|汇总|多少|几[个张笔单次条家]|排名|明细|导出|列出|给出|展示|报出"
    r"|汇报|输出|返回|数值|数据|实际(?:金额|数值|值|结果|销量|收入|数量|数据)"
    r"|真实(?:金额|数值|数据)|具体(?:数值|金额|数据)|查一下|查下|看下|看一下|算一下|算下"
    r"|拉一下|拉取|(?:上|本|这|前|去|今|明|下)个?(?:周|星期|礼拜|月|季度?|年|天|日)"
    r"|昨日|昨天|前天|今日|今天|最近|[0-9]{4}年|(?:[0-9]{1,2}|[一二三四五六七八九十两]{1,2})月份?|[0-9]{4}[-/][0-9]{1,2}"
    r"|q[1-4]|第[1-4一二三四]季度"
    r"|(?:近|过去)[0-9一二三四五六七八九十两半]+个?(?:天|日|周|星期|礼拜|月|季度?|年)"
    r"|趋势|同比|环比|占比|分布"
)
_METRIC_META_SPLIT = re.compile(
    r"(?:以及|及|和|与)(?=[^，,。？！?!]{0,6}(?:字段|列|表|血缘|上游|下游|来源))"
)
_META_NOISE = re.compile(
    r"(?:数据|字段|列)类型"
    r"|(?:来源|映射|物理)?(?:字段|列|表)(?:总共|一共|共|大约)?(?:有)?(?:多少|几)[个条张列]?"
    r"|(?:字段|列|表)数(?:量)?"
)
_CLAUSE_SPLIT = re.compile(
    r"并且|(?<![合兼吞归一相])并(?![行购列举网入发])|同时|顺便|以及|然后|另外|还有"
    r"|[。？！?!，,;；]|\.(?![a-z0-9])|(?<![a-z0-9])\."
)
_RULE_BACKREF = re.compile(
    r"(?:按照?|基于|根据)(?:原|现行|默认|统一|官方|统计|计算|业务|当前|已有)?(?:口径|定义|规则|公式|原则)下?"
    r"(?=$|[，,。？！?!；;\s]|进行|查询|统计|汇总|计算|查看|看下|看一下|查下|查一下|分析|拆解|分组|取数|查数|列出|展示|导出)"
    r"|(?:按照?|基于|根据)(?:原|现行|默认|统一|官方|财务|业务|统计)标准下?"
    r"(?=$|[，,。？！?!；;\s]|进行|查询|统计|汇总|计算|查看|看下|看一下|查下|查一下|分析|拆解|分组|取数|查数|列出|展示|导出)"
)
_GROUP_CLAUSE_SPLIT = re.compile(
    r"(?:[，,]\s*)?(?:并且|(?<![合兼吞归一相])并(?![行购列举网入发])|同时|顺便|然后|另外|还有|接着)"
    r"|[，,]\s*再"
    r"|[。？！?!；;\n]"
)
_GROUP_START = re.compile(r"按照?")
_GROUP_VERB = re.compile(r"(?:进行)?(?:统计|汇总|拆解|分组|分析)")
_DIM_JOIN_TAIL = re.compile(r"(?:[、]|以及|和|及|与)\s*$")
_COMMA_TAIL = re.compile(r"[，,]\s*$")
_NEXT_DIM_VERB = re.compile(r"^[^。？！?!；;\n按]{1,12}?(?:进行)?(?:统计|汇总|拆解|分组|分析)")
_GROUP_DIM_SPLIT = re.compile(r"[、,，]|以及|和|及|与")


def _extract_group_dimensions(query: str) -> tuple[bool, list[str]]:
    """Extract all explicitly requested grouping dimensions across every clause."""
    found = False
    parts: list[str] = []
    cleaned = _RULE_BACKREF.sub(" ", query)
    for clause in _GROUP_CLAUSE_SPLIT.split(cleaned):
        if not clause.strip():
            continue
        cursor = 0
        while match := _GROUP_START.search(clause, cursor):
            dim_start = match.end()
            next_start = _GROUP_START.search(clause, dim_start)
            limit = min(len(clause), dim_start + 64)
            if next_start is not None:
                limit = min(limit, next_start.start())
            chosen_verb = None
            for verb in _GROUP_VERB.finditer(clause, dim_start, limit):
                raw_dim = clause[dim_start : verb.start()]
                if not raw_dim.strip():
                    continue
                if _DIM_JOIN_TAIL.search(raw_dim):
                    continue
                if _COMMA_TAIL.search(raw_dim) and _NEXT_DIM_VERB.match(clause[verb.end() : limit]):
                    continue
                chosen_verb = verb
                break
            if chosen_verb is None:
                cursor = dim_start
                continue
            found = True
            raw_dim = _COMMA_TAIL.sub("", clause[dim_start : chosen_verb.start()])
            for part in _GROUP_DIM_SPLIT.split(raw_dim):
                norm = re.sub(r"^按照?", "", part.strip()).casefold()
                if norm:
                    parts.append(norm)
            cursor = chosen_verb.end()
    return found, parts


_POLITE_FILLER = re.compile(r"^(?:请问|你好|您好|麻烦问一下|麻烦问下|麻烦|请教一下|请教)$")


def _explain_clause(clause):
    """A verbless clause asks for a definition only when the definition noun is its head."""
    if _NEGATED_EXPLAIN.search(clause):
        return False
    if match := _QUERY_DEFINITION.match(clause):
        clause = match.group(1)
    cleaned = _PREP_BACKREF.sub(" ", clause)
    if _METADATA_QUESTION.search(cleaned):
        remainder = _EXPLAIN.sub(" ", _METADATA_QUESTION.sub(" ", cleaned))
        return not _DATA_REQUESTS.search(remainder)
    if not (_EXPLAIN_VERB.search(cleaned) or _EXPLAIN_HEAD.search(cleaned)):
        return False
    return not _DATA_REQUESTS.search(_EXPLAIN.sub(" ", cleaned))


def explanation_only(question):
    text = re.sub(r"\s+", "", question.casefold()).rstrip("？?。！!，,；;.")
    text = _LEADING_POLITE.sub("", text)
    has_question = False
    for clause in _CLAUSE_SPLIT.split(text):
        if not clause or _POLITE_FILLER.match(clause) or _EXPLANATION_LIMIT.fullmatch(clause):
            continue
        if not _explain_clause(clause):
            return False
        has_question = True
    return has_question


@dataclass
class Decision:
    reason: str | None = None
    execution_notice: str | None = None
    mapping_unavailable: bool = False
    metadata_columns: dict[str, set[str]] = field(default_factory=dict)
    options: list[dict] = field(default_factory=list)
    question: str = ""
    selected_refs: list[str] | None = None
    can_generate_sql: bool = True
    answer_mode: (
        Literal["semantic_query", "metadata_discovery", "physical_check", "explanation_only"] | None
    ) = None

    def __post_init__(self):
        if self.answer_mode is None:
            self.answer_mode = "semantic_query" if self.can_generate_sql else "explanation_only"
        elif self.answer_mode in {"metadata_discovery", "explanation_only"}:
            self.can_generate_sql = False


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


def _readonly_options(ctx, result, nodes, group, isolated):
    options = []
    for row in group["candidates"]:
        ref = row["entity_ref"]
        if ref in isolated:
            options.append(isolated[ref])
        else:
            _cite(ctx, result, ref, nodes[ref])
            options.append(_option(row, nodes[ref]))
    return options


def _explanation(ctx, result, view, query, isolated, *, metadata=False):
    """Only merge roles with a common approved identity. Other choices stay read-only."""
    if not metadata and not explanation_only(query):
        return None
    text = query.casefold()
    nodes = {
        n["id"]: n for n in view["graph"] if n["zone"] == "C" and n["id"] not in view["quarantine"]
    }
    matches = evidence.entity_matches(query, nodes)
    refs = {r for r, match in matches.items() if match.strong}
    groups = result["ambiguity_candidates"]
    if groups:
        result["b_zone_tables"] = []
        if len(groups) != 1 or not 2 <= len(groups[0]["candidates"]) <= 5:
            return Decision(reason="请先限定要解释的业务范围。", can_generate_sql=False)
        group = groups[0]
        disputed = {c["entity_ref"] for c in group["candidates"]}
        if not disputed <= matches.keys() | isolated.keys():
            return Decision(reason="缺少可核验的定义。", can_generate_sql=False)
        if isolated or not _same_roles(disputed, nodes):
            options = _readonly_options(ctx, result, nodes, group, isolated)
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
        if metadata:
            return None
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


def _metric_fields(mapping, metrics):
    """Exact mapped field/column/comment terms of matched metrics' own datasets."""
    datasets = set()
    pending = list(metrics)
    seen = set()
    while pending:
        ref = pending.pop()
        if ref in seen or ref not in mapping.items or not ref.startswith("metric:"):
            continue
        seen.add(ref)
        data = mapping.items[ref]["payload"]
        pending.extend(data.get("expression_dependencies", []))
        if data.get("dataset"):
            datasets.add("dataset:" + data["dataset"])

    rows = []
    for dataset in datasets:
        if dataset not in mapping.items:
            continue
        ds_name = dataset.removeprefix("dataset:")
        table = mapping.items[dataset]["table_ref"]
        if dataset not in mapping.datasets[table]:
            continue
        prefix = "field:" + ds_name + "."
        for column in mapping.nodes["table:" + table]["payload"]["columns"]:
            name = column["name"]
            origin = table, name
            for ref in mapping.fields.get(origin, ()):
                if ref.startswith(prefix) and dataset in mapping.items[ref]["sources"]:
                    logical = ref.removeprefix(prefix).casefold()
                    comment = (column.get("comment") or "").strip().casefold()
                    rows.append((logical, name.casefold(), comment))
    return rows


def _bound_dimension_terms(mapping, metrics):
    """Map unambiguous, role-safe field/column/comment terms to their binding ref."""
    if not metrics or any(ref not in mapping.items for ref in metrics):
        return {}
    try:
        allowed = set.intersection(
            *(evidence.metric_bindings(ref, mapping.nodes, mapping.items) for ref in metrics)
        )
    except (ValueError, KeyError):
        return {}
    if not allowed:
        return {}
    by_origin = defaultdict(list)
    binding_origins = {}
    for ref in sorted(allowed):
        data = mapping.items[ref]["payload"]
        ds = data["dataset"]
        if "dataset:" + ds not in mapping.items:
            continue
        keys = list(dict.fromkeys([data["field"], *(data.get("composite_keys") or ())]))
        try:
            origins = [(key, mapping.origin(ds, key, record=False)) for key in keys]
        except (ValueError, KeyError):
            continue
        binding_origins[ref] = origins
        for _, origin in origins:
            by_origin[origin].append(ref)
    by_term = defaultdict(set)
    for ref, origins in binding_origins.items():
        data = mapping.items[ref]["payload"]
        if data.get("role_alias"):
            continue
        if any(len(by_origin[origin]) != 1 for _, origin in origins):
            continue
        for key, (table, col_name) in origins:
            by_term[key.casefold()].add(ref)
            by_term[col_name.casefold()].add(ref)
            for col in mapping.nodes["table:" + table]["payload"]["columns"]:
                if col["name"] == col_name:
                    comment = (col.get("comment") or "").strip().casefold()
                    if len(comment) >= 2:
                        by_term[comment].add(ref)
                    break
    return {term: next(iter(refs)) for term, refs in by_term.items() if len(refs) == 1}


def _resolve_group_bindings(mapping, nodes, matched, metrics, group_parts):
    """Resolve every requested grouping clause against matched entities or metric bindings."""
    if not group_parts:
        return None
    bound_terms = _bound_dimension_terms(mapping, metrics)
    grouped = set()
    for dimension in group_parts:
        stripped = re.sub(r"\s*(?:字段|列)$", "", dimension).strip()
        if any(
            nodes[r]["kind"] in {"concept", "segment"}
            and (term in dimension or (stripped and term in stripped))
            for r, term in matched.items()
        ):
            continue
        if binding_ref := bound_terms.get(dimension) or (
            stripped and bound_terms.get(stripped)
        ):
            grouped.add(binding_ref)
            continue
        return None
    return grouped


def _related_metadata(view, result, decision):
    """Project only source fields of the selected definition, never broad B recall."""
    result["b_zone_tables"] = []
    pending = list(decision.selected_refs or ())
    seen = set()
    columns = defaultdict(set)
    while pending:
        ref = pending.pop()
        if ref in seen or ref in view["quarantine"]:
            continue
        seen.add(ref)
        item = view["evidence"].get(ref)
        if not item:
            continue
        if ref.startswith("field:") and item["table_ref"] and item["column"]:
            columns[item["table_ref"]].add(item["column"])
        elif ref.startswith(("metric:", "segment:", "binding:")):
            pending.extend(s for s in item["sources"] if s.startswith(("metric:", "field:")))
    tables = queryable_tables(view, [{"table_fqn": t} for t in columns])
    for name in sorted(tables)[:MAX_METADATA_TABLES]:
        table = tables[name]
        result["b_zone_tables"].append(
            dict(
                table_fqn=name,
                layer=table["table_layer"],
                grain="",
                partition_columns=table["partition_columns"],
                score=0.0,
            )
        )
        decision.metadata_columns[name] = columns[name]
    if decision.metadata_columns:
        decision.execution_notice = (
            "业务口径来自已审 C 区，来源字段仅补充数仓物理元数据，不生成 SQL。"
        )


def restore_metadata(ctx, result, decision):
    release, zones, query = ctx._choice_search
    view = release.manifest
    if (
        decision.answer_mode == "explanation_only"
        and decision.selected_refs
        and "B" in zones
        and "C" in zones
        and view["b_version"]
        and view["policy"]["project_type"] == "warehouse"
        and METADATA_INTENT.search(query)
    ):
        _related_metadata(view, result, decision)


def _metric_data_request(view, query):
    if explanation_only(query):
        return False
    compact = re.sub(r"\s+", "", query.casefold())
    if _EXPLANATION_LIMIT.search(compact):
        return False
    # “查询来源字段” and “数据来源” name metadata. Preserve independent requests
    # such as “给出一月机票净销售额及来源字段” even when another part names a field.
    clauses = []
    for raw_clause in _CLAUSE_SPLIT.split(compact):
        for clause in _METRIC_META_SPLIT.split(raw_clause):
            if match := METADATA_INTENT.search(clause):
                prefix = re.sub(
                    r"查询|查一下|查下|查看|看一下|看下|列出|展示|给出|返回|输出",
                    " ",
                    clause[: match.start()],
                )
                clause = prefix + " " + _META_NOISE.sub(" ", clause[match.start() :])
                clause = METADATA_INTENT.sub(" ", clause)
            else:
                clause = _META_NOISE.sub(" ", clause)
            clauses.append(_EXPLAIN.sub(" ", clause))
    if not any(_DATA_REQUESTS.search(clause) for clause in clauses):
        return False
    nodes = {n["id"]: n for n in view["graph"] if n["zone"] == "C"}
    return any(
        ref.startswith("metric:") and match.strong
        for ref, match in evidence.entity_matches(query, nodes).items()
    )


def _discovery(result, view, query, *, cli):
    terms = identifiers(query)
    explicit = METADATA_INTENT.search(query)
    if not explicit and (not terms or _DATA_REQUESTS.search(query.casefold())):
        return None
    tables = queryable_tables(view, result["b_zone_tables"])
    hits = [h for h in result["b_zone_tables"] if h["table_fqn"] in tables]
    named = [h for h in hits if h["table_fqn"].casefold() in terms]
    if any(t.count(".") == 2 for t in terms) and not named:
        return Decision(reason="无法核验所请求的物理表。", can_generate_sql=False)
    short = [h for h in hits if h["table_fqn"].rsplit(".", 1)[-1].casefold() in terms]
    fields = [
        h
        for h in hits
        if any(c["name"].casefold() in terms for c in tables[h["table_fqn"]]["columns"])
    ]
    candidates = named or short or fields or (hits if explicit else [])
    if not candidates:
        return None
    if not explicit and any(
        match.strong
        for match in evidence.entity_matches(query, {n["id"]: n for n in view["graph"]}).values()
    ):
        return None
    if cli and named and query == named[0]["table_fqn"] and Mapping(view).datasets.get(query):
        return Decision(answer_mode="physical_check")
    result.update(
        b_zone_tables=candidates[:MAX_METADATA_TABLES],
        c_zone_hits=[],
        a_zone_chunks=[],
        ambiguity_candidates=[],
        similar_tickets=[],
    )
    coverage = {
        view.get("coverage_index", {}).get(h["table_fqn"], {}).get("declared_coverage")
        for h in result["b_zone_tables"]
    }
    status = "请逐表核对 C 区声明覆盖情况"
    if coverage == {True}:
        status = "已有 C 区声明，执行资格需单独核验"
    elif coverage == {False}:
        status = "尚未沉淀为 C 区审定口径"
    notice = f"来自数仓物理元数据（{status}）。仅供发现和解释，血缘不能证明关联键。"
    if not named and len(short) > 1:
        notice += "短表名对应多张表，请按三段表名区分候选：" + "、".join(
            h["table_fqn"] for h in short[:MAX_METADATA_TABLES]
        )
    return Decision(answer_mode="metadata_discovery", selected_refs=[], execution_notice=notice)


def assess(state, ctx, result, kind, question, *, dialect=None):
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
    if kind == "warehouse" and (
        scope := physical_scope(query, allow_filters=not getattr(ctx, "sa_id", None))
    ):
        # Only ChatRun.content can authorize a physical scope in S09.
        if "B" in zones and any(t["table_fqn"] == scope["table"] for t in result["b_zone_tables"]):
            mapping = Mapping(view, dialect=dialect)
            if all(mapping.mapped_fields((scope["table"], column)) for column in scope["columns"]):
                return Decision(answer_mode="physical_check")
        return Decision(
            reason="无法核验所请求的物理表列。",
            can_generate_sql=False,
            answer_mode="physical_check",
        )
    isolated = {}
    if "C" in zones and (blocked := _quarantine(result, view, query, isolated)):
        result["b_zone_tables"] = []
        return blocked
    allow_metadata = kind == "warehouse" and "B" in zones and view["b_version"]
    metadata = bool(METADATA_INTENT.search(query))
    metric_request = metadata and "C" in zones and _metric_data_request(view, query)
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
            result["b_zone_tables"] = []
            node = max(pending, key=lambda n: (n["id"] in query, len(n["payload"]["display_name"])))
            _cite(ctx, result, node["id"], node)
            return Decision(
                selected_refs=[node["id"]],
                execution_notice=f"“{node['payload']['display_name']}”待绑定，不能取数。",
                can_generate_sql=False,
            )
        if kind == "warehouse" and metadata and not metric_request:
            meaning = _explanation(ctx, result, view, query, isolated, metadata=True)
            if meaning:
                restore_metadata(ctx, result, meaning)
                return meaning
    if (
        allow_metadata
        and not metric_request
        and result["b_zone_tables"]
        and not result["ambiguity_candidates"]
    ):
        if discovery := _discovery(result, view, query, cli=bool(getattr(ctx, "sa_id", None))):
            return discovery
    if (
        "C" in zones
        and kind == "warehouse"
        and (meaning := _explanation(ctx, result, view, query, isolated))
    ):
        return meaning
    if not _has_hits(result):
        return Decision(reason="当前发布缺少可核验证据，请澄清指标或表列。", can_generate_sql=False)
    groups = result["ambiguity_candidates"]
    if len(groups) > 1 or any(not 2 <= len(g["candidates"]) <= 5 for g in groups):
        result["b_zone_tables"] = []
        return Decision(reason="存在多组或过多同名口径，请先限定业务范围。", can_generate_sql=False)
    if kind != "warehouse" or not view["b_version"] or "C" not in zones:
        if groups:
            result["b_zone_tables"] = []
            group = groups[0]
            nodes = {node["id"]: node for node in view["graph"] if node["zone"] == "C"}
            options = _readonly_options(ctx, result, nodes, group, isolated)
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
        if groups:
            result["b_zone_tables"] = []
        return _unbound(ctx, result, release, query)
    disputed = {c["entity_ref"] for group in groups for c in group["candidates"]}
    if groups:
        result["b_zone_tables"] = []
    metric_disputed = {ref for ref in disputed if ref.startswith("metric:")}
    # An explicit grouping must be accounted for before offering a metric alone.
    # Strip narrow rule/definition back-references (e.g. "按原口径") without touching
    # dimension names such as "支付方式" or "标准舱位", split clauses on true boundaries,
    # then validate every grouping clause in the query.
    group_by, group_parts = _extract_group_dimensions(query)
    metrics = {ref for ref in matched if ref.startswith("metric:")}
    definitions = (
        list(_definitions(view, folded)) if "A" in zones and release.a_recall_enabled else []
    )
    grouped_bindings = set()
    if group_by and not metric_disputed and metrics:
        resolved = _resolve_group_bindings(mapping, nodes, matched, metrics, group_parts)
        if resolved is None:
            result["b_zone_tables"] = []
            return Decision(reason="缺少可验证的分组维度。", can_generate_sql=False)
        grouped_bindings = resolved
    elif group_by and metric_disputed and not group_parts:
        result["b_zone_tables"] = []
        return Decision(reason="缺少可验证的分组维度。", can_generate_sql=False)
    # A valid dimension does not establish the requested business definition.
    fields = _metric_fields(mapping, metrics) if definitions else []
    for term, mention in definitions:
        if any(
            term in label.casefold() or mention["mention_id"] in nodes[ref]["sources"]
            for ref, label in matched.items()
        ):
            continue
        if not any(
            term in (logical, name) or (bool(comment) and term == comment)
            for logical, name, comment in fields
        ):
            return _unbound(ctx, result, release, query)
    if any(nodes[ref]["payload"].get("metric_variants") for ref in matched if ref not in disputed):
        result["b_zone_tables"] = []
        return Decision(
            reason="该指标包含未明确的版本，尚无唯一可核验公式。", can_generate_sql=False
        )
    bindings = {} if groups else _bindings(mapping, view, query, matched)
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
    selected = set(grouped_bindings)
    for ref in matched:
        _cite(ctx, result, ref, nodes[ref])
        if ref in disputed:
            continue
        if ref.startswith("concept:"):
            if groups:
                continue
            if len(bindings.get(ref, [])) != 1:
                return Decision(
                    reason="当前数据集缺少唯一有效的口径绑定，不能生成 SQL。",
                    mapping_unavailable=True,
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
    if disputed and any(ref not in mapping.items for ref in selected):
        return Decision(
            reason="缺少可验证的口径绑定。", mapping_unavailable=True, can_generate_sql=False
        )
    if not groups:
        _include_physical(ctx, result, view, mapping, selected, zones)
        return Decision(selected_refs=sorted(selected) or None)
    group = groups[0]
    options = []
    executable_refs = set()
    variant_blocked = False
    base_matched = {r: term for r, term in matched.items() if r not in disputed}
    non_disputed_concepts = [r for r in base_matched if r.startswith("concept:")]
    for row in group["candidates"]:
        ref = row["entity_ref"]
        if ref in isolated:
            options.append(isolated[ref])
            continue
        _cite(ctx, result, ref, nodes[ref])
        if nodes[ref]["payload"].get("metric_variants"):
            variant_blocked = True
            options.append(_option(row, nodes[ref], ()))
            continue
        candidate_matched = dict(base_matched)
        candidate_matched[ref] = matched.get(ref, nodes[ref]["payload"].get("display_name") or ref)
        candidate_bindings = _bindings(mapping, view, query, candidate_matched)
        option_selected = set(selected)
        concept_ok = True
        for c_ref in non_disputed_concepts:
            c_matches = candidate_bindings.get(c_ref, [])
            if len(c_matches) != 1:
                concept_ok = False
                break
            option_selected.add(c_matches[0])
        if not concept_ok:
            options.append(_option(row, nodes[ref], ()))
            continue
        if ref.startswith("metric:"):
            if ref not in mapping.items:
                options.append(_option(row, nodes[ref], ()))
                continue
            bound = ref
        else:
            col_matches = [
                b
                for b in candidate_bindings.get(ref, [])
                if b in mapping.items
                and (row.get("column") is None or mapping.items[b]["column"] == row.get("column"))
            ]
            if len(col_matches) != 1:
                options.append(_option(row, nodes[ref], ()))
                continue
            bound = col_matches[0]
        option_selected.add(bound)
        option_metrics = {r for r in option_selected if r.startswith("metric:")}
        if metric_disputed and not option_metrics:
            options.append(_option(row, nodes[ref], ()))
            continue
        if group_by and metric_disputed:
            option_group_bindings = _resolve_group_bindings(
                mapping, nodes, candidate_matched, option_metrics, group_parts
            )
            if option_group_bindings is None:
                options.append(_option(row, nodes[ref], ()))
                continue
            option_selected |= option_group_bindings
        executable_refs |= option_selected
        options.append(_option(row, nodes[ref], option_selected))
    if not any(o["can_generate_sql"] for o in options):
        if variant_blocked:
            return Decision(
                reason="该指标包含未明确的版本，尚无唯一可核验公式。", can_generate_sql=False
            )
        if group_by:
            return Decision(reason="缺少可验证的分组维度。", can_generate_sql=False)
        return Decision(
            reason="缺少可验证的口径绑定。", mapping_unavailable=True, can_generate_sql=False
        )
    if len({o["key"] for o in options}) != len(options):
        return Decision(reason="口径标识不唯一，请限定数据集。", can_generate_sql=False)
    _include_physical(ctx, result, view, mapping, executable_refs, zones)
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


def _include_physical(ctx, result, view, mapping, selected, zones):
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
            if not mapping.datasets.get(table):
                continue
            node = nodes["table:" + table]
            b = node["payload"]
            grain_text = "、".join(evidence.effective_grain(view, node))
            existing = next(
                (t for t in result["b_zone_tables"] if t["table_fqn"] == table),
                None,
            )
            if existing is not None:
                if not existing.get("grain") and grain_text:
                    existing["grain"] = grain_text
                continue
            result["b_zone_tables"].append(
                dict(
                    table_fqn=table,
                    layer=b["table_layer"],
                    grain=grain_text,
                    partition_columns=b["partition_columns"],
                    score=0.0,
                )
            )


def _isolation_causes(view, ref):
    # A live fence carries the original FQN and column in its diagnostic. A
    # freshly compiled quarantine instead records the cause on the leaf field.
    pending, seen, damaged = [ref], set(), set()
    if ref.startswith("dataset:"):
        prefix = "field:" + ref.removeprefix("dataset:") + "."
        pending.extend(key for key in view["quarantine"] if key.startswith(prefix))
    other = set()
    while pending:
        key = pending.pop()
        if key in seen:
            continue
        seen.add(key)
        item = view["evidence"].get(key, {})
        reasons = view["quarantine"].get(key, ())
        if key in view["quarantine"] and not reasons:
            other.add("未知隔离原因")
        for reason in reasons:
            detail = (
                reason.split(" · ", 1)[1]
                if " · " in reason and not reason.startswith("B 区待重验")
                else reason
            )
            if reason.startswith("B 区待重验") and any(
                t in reason for t in ("缺列", "类型不兼容", "删除表", "分区变化", "粒度变化")
            ):
                damaged.add(reason)
            elif (
                detail in {"删除表，原引用悬空", "粒度变化"}
                or detail.startswith(
                    (
                        "缺列 ",
                        "当前 B1 缺表",
                        "当前 B1 粒度与发布不一致",
                        "数据集缺少经证明的物理粒度",
                        "数据集粒度与 B1 键不一致",
                        "B1 分区或候选粒度键已变更",
                        "B1 分区无法核验",
                        "未映射 B1 分区列",
                    )
                )
                or detail.endswith(" 类型不兼容")
            ):
                if detail != reason:
                    damaged.add(reason)
                else:
                    location = ".".join(filter(None, [item.get("table_ref"), item.get("column")]))
                    damaged.add(f"{location} · {reason}" if location else reason)
            elif reason.startswith(
                ("当前 B1 快照未找到完整表名", "B1 未找到原物理列", "B1 列类型")
            ):
                location = ".".join(filter(None, [item.get("table_ref"), item.get("column")]))
                damaged.add(f"{location} · {reason}")
            elif reason.endswith(" 未通过校验") and reason.removesuffix(" 未通过校验") in item.get(
                "sources", ()
            ):
                # Visit the referenced asset below, including its governance fences.
                continue
            elif (
                reason.endswith((" 的 B1 类型不支持数值聚合", " 的 B1 类型与概念值类型不匹配"))
                or reason == "关联键对的 B1 列类型不一致"
            ):
                damaged.add(reason)
            elif not reason.endswith(" 不可用于生成 SQL"):
                other.add(reason)
        pending.extend(item.get("sources", ()))
    return sorted(damaged), other


def _quarantine(result, view, query, isolated=None):
    folded = query.casefold()
    quarantine = view["quarantine"]
    if not quarantine:
        return None
    nodes = {node["id"]: node for node in view["graph"] if node["zone"] == "C"}
    for ref in quarantine:
        if ref.startswith(("metric:", "segment:")) and ref in view["evidence"]:
            nodes[ref] = dict(
                zone="C", kind=ref.partition(":")[0], payload=view["evidence"][ref]["payload"]
            )
    matches = evidence.entity_matches(query, nodes)
    targets = [
        ref
        for ref, m in matches.items()
        if m.strong and ref in quarantine and ref.startswith(("metric:", "segment:"))
    ]
    if not matches and re.search(r"状态|受损|损坏|健康|缺列|可用|隔离|异常", query):
        targets.extend(
            ref
            for ref in view["evidence"]
            if ref.startswith("dataset:")
            and contains_term(folded, ref.removeprefix("dataset:").casefold())
        )
    decisions = []
    physical = set()
    for ref in targets:
        item = view["evidence"][ref]
        payload = item["payload"]
        name = payload.get("display_name") or payload.get("name") or ref
        damage, other = _isolation_causes(view, ref)
        if ref not in quarantine and not damage:
            continue
        notice = f"“{name}”{refusal(view, [ref])}，已隔离，不能生成 SQL。"
        public = (
            item.get("file_path") in view.get("reviews", {})
            and "deprecated" not in payload
            and item.get("status") != "deprecated"
            and (
                ref.startswith("dataset:")
                or (ref.startswith("metric:") and payload.get("description"))
            )
        )
        explainable_conflict = other and other <= {
            LABELS["business_conflict"],
            LABELS["missing_exception"],
        }
        if (
            not public
            or (other and not explainable_conflict)
            or not (damage or explainable_conflict)
        ):
            result["c_zone_hits"] = [
                h for h in result["c_zone_hits"] if h["entity_ref"] not in targets
            ]
            return Decision(reason=notice, mapping_unavailable=bool(damage), can_generate_sql=False)
        if damage:
            physical.add(ref)
        if damage and not other:
            notice = (
                f"“{name}”物理映射已隔离，不能生成 SQL。"
                + "；".join(damage[:5])
                + "。请到 B-C 对齐工作台处理。"
            )
        decisions.append((ref, name, payload.get("description") or name, notice))
    if not decisions:
        return None
    result["c_zone_hits"] = [
        dict(
            entity_ref=ref,
            entity_kind=ref.partition(":")[0],
            display_name=name,
            description=description,
            **evidence.location(None),
            rerank_score=0.0,
        )
        for ref, name, description, _ in decisions
    ]
    if (
        isolated is not None
        and all(ref.startswith("metric:") for ref in targets)
        and sum(ref.startswith("metric:") for ref in matches) > 1
    ):
        groups = evidence.ambiguities(query, nodes, view["evidence"], False)
        if groups:
            if len(groups) != 1 or len(groups[0]["candidates"]) > 5:
                return Decision(reason="请先限定业务范围。", can_generate_sql=False)
            candidates = {row["entity_ref"] for row in groups[0]["candidates"]}
            if set(targets) <= candidates and all(r.startswith("metric:") for r in candidates):
                # Only approved summaries can stand in for quarantined graph nodes.
                for ref, name, description, notice in decisions:
                    isolated[ref] = dict(
                        key=ref,
                        title=name,
                        description=description + " · " + notice,
                        evidence_ref=ref,
                        selected_refs=[],
                        can_generate_sql=False,
                        execution_notice=notice,
                        mapping_unavailable=ref in physical,
                    )
                result["ambiguity_candidates"] = groups
                result["b_zone_tables"] = []
                if candidates == set(isolated):
                    return Decision(
                        question=f"请选择要解释的{groups[0]['term']}口径",
                        options=[isolated[ref] for ref in sorted(isolated)],
                        can_generate_sql=False,
                    )
                return None
    return Decision(
        selected_refs=[row[0] for row in decisions],
        execution_notice="\n".join(row[3] for row in decisions),
        mapping_unavailable=bool(physical),
        can_generate_sql=False,
    )
