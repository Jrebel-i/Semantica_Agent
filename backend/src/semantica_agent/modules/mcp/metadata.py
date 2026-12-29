"""Project the same S07 read view for metadata and the CLI's other tools."""

from collections import defaultdict

from sqlalchemy.orm import Session

from semantica_agent.core.errors import AppError
from semantica_agent.modules.builds.dimensions import binding_literal
from semantica_agent.modules.builds.views import read_release
from semantica_agent.modules.query.grain import types_compatible
from semantica_agent.modules.warehouse.published_lineage import trace

from .evidence import bind, effective_grain, unavailable, visible_nodes

TOOLS = frozenset({"describe_tables", "lookup_dim_values", "trace_lineage"})


def _join_hint(node, nodes, tables, requested, defaults):
    """Resolve structurally valid default joins against visible queryable table cards."""
    data = node["payload"]
    if (
        data.get("is_default_join") is not True
        or data.get("cardinality") not in ("OneToOne", "ManyToOne")
        or not data.get("join_keys")
    ):
        return None
    sides = ("from", "to")
    datasets = [data[side] for side in sides]
    if datasets[0] == datasets[1] or defaults[(datasets[0], datasets[1])] != 1:
        return None
    names = []
    for dataset in datasets:
        target = nodes.get("dataset:" + dataset)
        if not target or target["payload"]["table_ref"] not in tables:
            return None
        names.append(target["payload"]["table_ref"])
    if names[0] == names[1] or names[0] not in requested:
        return None
    pairs = list(data["join_keys"])
    alignment = data.get("partition_alignment")
    if alignment:
        pairs.append(alignment)
    keys = []
    side_cols = ([], [])
    for pair in pairs:
        columns = []
        types = []
        for idx, (side, dataset, name) in enumerate(zip(sides, datasets, names, strict=True)):
            field = nodes.get(f"field:{dataset}.{pair[side]}")
            column = field and field["payload"].get("column")
            physical = next((c for c in tables[name]["columns"] if c["name"] == column), None)
            if not column or not physical:
                return None
            types.append(physical["data_type"])
            columns.append(column)
            side_cols[idx].append(column)
        if not types_compatible(*types):
            return names[0], None
        keys.append(columns)
    for idx, name in enumerate(names):
        if len(set(side_cols[idx])) != len(side_cols[idx]):
            return None
        expected_part = [side_cols[idx][-1]] if alignment else []
        if expected_part != list(tables[name].get("partition_columns") or ()):
            return None
    return names[0], dict(
        ref=node["id"],
        to=names[1],
        partition_alignment=keys.pop() if alignment else None,
        keys=keys,
        cardinality=data["cardinality"],
    )


def _describe(view, tables, names):
    requested = set(names)
    if not requested <= tables.keys():
        raise unavailable()
    nodes = visible_nodes(view)
    defaults = defaultdict(int)
    for node in nodes.values():
        if node["kind"] == "join" and node["payload"].get("is_default_join") is True:
            defaults[(node["payload"]["from"], node["payload"]["to"])] += 1
    bindings = defaultdict(set)
    joins = defaultdict(list)
    skipped_join = False
    for node in nodes.values():
        if node["kind"] == "join":
            if hint := _join_hint(node, nodes, tables, requested, defaults):
                start, recommendation = hint
                if recommendation is None:
                    skipped_join = True
                else:
                    joins[start].append(recommendation)
            continue
        if node["kind"] not in ("field", "binding"):
            continue
        evidence = view["evidence"][node["id"]]
        if evidence["table_ref"] not in requested:
            continue
        key = (evidence["table_ref"], evidence["column"])
        bindings[key].add(node["id"])
        if node["kind"] == "binding" and node["payload"]["concept_ref"] in nodes:
            bindings[key].add(node["payload"]["concept_ref"])
    rows = []
    for name in names:
        table = tables[name]
        raw = table.get("grain_candidates") or []
        grain = effective_grain(view, nodes["table:" + name])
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
                grain=grain,
                grain_source=("verified_b1" if raw else "verified_declaration") if grain else None,
                partition_columns=[
                    dict(name=c, required=True, format=None) for c in table["partition_columns"]
                ],
                columns=columns,
                recommended_join_keys=joins[name],
            )
        )
    notice = "表粒度仅供核对。未映射列仅供发现，加工血缘不能证明关联键。"
    if skipped_join:
        notice += "固定发布中类型不兼容的关联键已省略。"
    return dict(tables=rows), notice


def _concepts(view):
    return {ref: n["payload"] for ref, n in visible_nodes(view).items() if n["kind"] == "concept"}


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
    for node in visible_nodes(view).values():
        if node["kind"] != "binding":
            continue
        data = node["payload"]
        mapping = view["evidence"][node["id"]]
        fqn, field = mapping["table_ref"], mapping["column"]
        if (
            fqn not in tables
            or not field
            or not any(c["name"] == field for c in tables[fqn]["columns"])
            or (column and field != column)
        ):
            continue
        if concepts is None:
            concepts = _concepts(view)
        concept = concepts.get(data["concept_ref"])
        if not concept:
            continue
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


def _describe_live(state, release, tables, names):
    """Keep the pinned projection and check only its requested tables and join endpoints."""
    from semantica_agent.modules.chat.grounding import format_drift_notice, schema_for_turn

    data, notice = _describe(release.manifest, tables, names)
    rows = data["tables"]
    targets = {hint["to"] for row in rows for hint in row["recommended_join_keys"]}
    try:
        schema = schema_for_turn(state, release, set(names) | targets)
    except AppError as exc:
        if exc.code != "SNAPSHOT_STALE":
            raise
        if targets:
            notice += "最新快照无法核验的关联键已省略。"
        for row in rows:
            row["recommended_join_keys"] = []
        return data, notice + "仅展示固定发布结构，最新物理快照无法核验。"

    def verified_types(name, keys):
        target = schema.get_table(name)
        pinned = tables[name]
        if not target or tuple(pinned["partition_columns"]) != target.partition_columns:
            return None
        types = {c["name"]: c["data_type"] for c in pinned["columns"]}
        if all(target.column_types.get(k) == types[k] for k in keys):
            return target.column_types
        return None

    findings = []
    skipped_join = False
    for row in rows:
        name = row["table_fqn"]
        valid = []
        for hint in row["recommended_join_keys"]:
            pairs = list(hint["keys"])
            if hint["partition_alignment"]:
                pairs.append(hint["partition_alignment"])
            left = verified_types(name, (a for a, _ in pairs))
            right = verified_types(hint["to"], (b for _, b in pairs))
            if left and right and all(types_compatible(left[a], right[b]) for a, b in pairs):
                valid.append(hint)
        if len(valid) != len(row["recommended_join_keys"]):
            skipped_join = True
        row["recommended_join_keys"] = valid
        live = schema.get_table(name)
        pinned = {c["name"]: c["data_type"] for c in row["columns"]}
        if not live:
            message = f"{name} 已不在最新可查询快照中。"
        elif (
            pinned != live.column_types
            or tuple(tables[name]["partition_columns"]) != live.partition_columns
        ):
            changed = sorted(k for k, v in pinned.items() if live.column_types.get(k) != v)
            message = f"{name} 的列或分区结构已变化。"
            if changed:
                message += "已移除或类型变化的列包括 " + "、".join(changed[:10]) + "。"
        else:
            continue
        findings.append(
            dict(
                table_fqn=name,
                message=message,
                available_columns=sorted(live.column_names) if live else [],
            )
        )
    if findings:
        detail, _ = format_drift_notice(findings, header="表结构来自固定发布，请核对最新数仓快照。")
        notice += detail
    if skipped_join:
        notice += "最新快照无法核验的关联键已省略。"
    return data, notice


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
        for n in visible_nodes(view).values()
        if n["kind"] == "table" and n["zone"] == "B" and n["payload"]["query_policy"] == "queryable"
    }
    if name == "lookup_dim_values":
        return _lookup(view, tables, args, False)
    return _describe_live(state, release, tables, args["table_fqns"])
