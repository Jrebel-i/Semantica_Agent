"""Project the same S07 read view for metadata and the CLI's other tools."""

from collections import defaultdict

from sqlalchemy.orm import Session

from semantica_agent.core.errors import AppError
from semantica_agent.modules.builds.dimensions import binding_literal
from semantica_agent.modules.builds.views import read_release
from semantica_agent.modules.warehouse.published_lineage import trace

from .evidence import bind, unavailable

TOOLS = frozenset({"describe_tables", "lookup_dim_values", "trace_lineage"})


def _describe(view, tables, names):
    requested = set(names)
    if not requested <= tables.keys():
        raise unavailable()
    bindings = defaultdict(set)
    for node in view["graph"]:
        if node["kind"] not in ("field", "binding") or not node["sql_eligible"]:
            continue
        evidence = view["evidence"][node["id"]]
        if evidence["table_ref"] not in requested:
            continue
        key = (evidence["table_ref"], evidence["column"])
        bindings[key].add(node["id"])
        if node["kind"] == "binding":
            bindings[key].add(node["payload"]["concept_ref"])
    joins = defaultdict(list)
    for ref, proof in view.get("join_proofs", {}).items():
        scope = proof["scope"]
        start, end = scope["tables"]
        if start in requested and end in tables:
            joins[start].append(
                dict(
                    ref=ref,
                    to=end,
                    keys=scope["keys"],
                    partition_alignment=scope["alignment"],
                    cardinality=scope["cardinality"],
                )
            )
    rows = []
    for name in names:
        table = tables[name]
        raw = table["grain_candidates"]
        proof = view.get("grain_proofs", {}).get(name)
        columns = []
        for c in table["columns"]:
            column = {key: c[key] for key in ("name", "data_type", "comment")}
            if "inline_enum_values" in c:
                column["inline_enum_values"] = c["inline_enum_values"]
            column["mapped_c_refs"] = sorted(bindings[name, c["name"]])
            columns.append(column)
        rows.append(
            dict(
                table_fqn=name,
                comment=table["table_comment"],
                raw_grain_candidates=raw,
                grain=raw or (proof["columns"] if proof else []),
                grain_source="verified_b1" if raw else ("verified_declaration" if proof else None),
                partition_columns=[
                    dict(name=c, required=True, format=None) for c in table["partition_columns"]
                ],
                columns=columns,
                recommended_join_keys=joins[name],
            )
        )
    return dict(tables=rows), "表粒度仅供核对。未映射列仅供发现，加工血缘不能证明关联键。"


def _concepts(view):
    return {n["id"]: n["payload"] for n in view["graph"] if n["kind"] == "concept"}


def _concept_matches(view, keyword):
    for ref, concept in _concepts(view).items():
        for alias in concept.get("ai_context", {}).get("synonyms", []):
            if keyword in alias.casefold():
                yield dict(
                    concept_ref=ref,
                    display_label=concept["display_name"],
                    synonym=alias,
                    source="c_synonym",
                )


def _physical_matches(view, tables, keyword, args):
    table, column = args.get("table_fqn"), args.get("column_name")
    if table:
        if table not in tables:
            raise unavailable()
        tables = {table: tables[table]}
    matches = []
    roles = set()
    inline = set()
    # Both sets can only grow. Once ambiguous, top_k cannot select a meaning.
    for fqn, b1 in tables.items():
        for field in b1["columns"]:
            name = field["name"]
            if column and name != column:
                continue
            for record in field.get("inline_enum_values", []):
                if any(keyword in value.casefold() for value in record.values()):
                    inline.add((fqn, name))
                    if len(inline) > 1:
                        return None
                    matches.append(
                        dict(
                            table_fqn=fqn,
                            column_name=name,
                            **record,
                            source="b1_inline_enum",
                            confidence=1.0,
                        )
                    )
    concepts = None
    for node in view["graph"]:
        if node["kind"] != "binding" or not node["sql_eligible"]:
            continue
        data = node["payload"]
        mapping = view["evidence"][node["id"]]
        fqn, field = mapping["table_ref"], mapping["column"]
        if fqn not in tables or column and field != column:
            continue
        if concepts is None:
            concepts = _concepts(view)
        concept = concepts[data["concept_ref"]]
        name = concept["display_name"]
        value = binding_literal(node)
        aliases = concept.get("ai_context", {}).get("synonyms", [])
        relevant = any(keyword in label.casefold() for label in [name, *aliases, value or ""])
        if relevant or (fqn, field) in inline:
            roles.add((data["concept_ref"], data.get("role_alias", "default")))
            if len(roles) > 1:
                return None
        if relevant and value:
            matches.append(
                dict(
                    table_fqn=fqn,
                    column_name=field,
                    physical_value=value,
                    display_label=name,
                    source="c_binding",
                    confidence=1.0,
                )
            )
    return matches


def _lookup(view, tables, args, knowledge):
    keyword = args["keyword"].strip().casefold()
    limit = min(int(args.get("top_k", 10)), 20)
    if (
        not keyword
        or limit < 1
        or any(k in args and not args[k].strip() for k in ("table_fqn", "column_name"))
    ):
        raise AppError.invalid("INVALID_TOOL_ARGUMENTS", "请核对关键词与数量")
    if knowledge:
        matches = list(_concept_matches(view, keyword))
    else:
        matches = _physical_matches(view, tables, keyword, args)
        if matches is None:
            return dict(matches=[]), "存在多个概念或角色，请先澄清数据集和字段。"
    matches.sort(
        key=lambda row: (
            keyword
            not in (
                row.get("physical_value", "").casefold(),
                row["display_label"].casefold(),
                row.get("synonym", "").casefold(),
            ),
            row["display_label"],
            row.get("table_fqn", ""),
            row.get("column_name", ""),
        )
    )
    notice = "只返回同版授权记录，无命中时请勿猜测码值。"
    if len(matches) > limit:
        notice += "结果已截断。"
    return dict(matches=matches[:limit]), notice


def query(state, context, project_type, name, args):
    release = read_release(
        state.engine,
        state.settings,
        context.project_id,
        user_id=context.user_id,
        release_id=context.release_id,
    )
    bind(context, release)
    view = release.manifest
    if view["policy"]["project_type"] != project_type or project_type not in {
        "warehouse",
        "knowledge_only",
    }:
        raise unavailable()
    if name == "trace_lineage":
        with Session(state.engine) as session:
            result = trace(session, view, args)
        return result, "仅用于加工血缘追溯，不授予查询或关联权限。" + (
            "展开受限，结果不完整。" if result["truncated"] else ""
        )
    if name == "lookup_dim_values" and project_type == "knowledge_only":
        return _lookup(view, {}, args, True)
    tables = {
        n["payload"]["table_fqn"]: n["payload"]
        for n in view["graph"]
        if n["kind"] == "table" and n["zone"] == "B" and n["payload"]["query_policy"] == "queryable"
    }
    if name == "lookup_dim_values":
        return _lookup(view, tables, args, False)
    return _describe(view, tables, args["table_fqns"])
