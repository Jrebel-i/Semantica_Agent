"""Bind a verified definition to a single frozen source, without guessing a role."""

import re
from dataclasses import dataclass
from enum import StrEnum

from semantica_agent.modules.semantics.ledger import _append_binding
from semantica_agent.modules.semantics.scoped import predicate

from .evidence_identity import semantic_fingerprint
from .feedback import digest
from .field_label_evidence import _original
from .mapping_evidence import (
    _FILTER,
    _ROLE,
    binding_expression,
    definition_name_row,
    definition_row_role,
    definition_rows,
    direct_mapping,
    grounded_identifiers,
    unsafe_definition_value,
)
from .sql_variant_admission import (
    AdmissionBlocker,
    _column_qualifiers,
    _columns_from_node,
    _parse_column_reference,
    _parse_single_sql,
    _prove_column,
    _rewrite_columns,
    _validate_filter_ast,
)
from .sql_variant_plan import extensions, variant_dataset

_LOGICAL = re.compile(
    r"逻辑字段[ ：:]*([A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*){0,2})(?![A-Za-z0-9_.])"
)
_LINK = r"\s*(?:对应|映射到|绑定到|使用|用|为|[:：=])\s*"


class BindingOutcome(StrEnum):
    BOUND = "bound"
    NOT_REQUIRED = "not_required"
    MISSING_METADATA = "missing_metadata"
    REVIEW_REQUIRED = "review_required"


@dataclass(frozen=True)
class BindingDecision:
    outcome: BindingOutcome
    ref: str | None = None
    reason_code: str | None = None
    message: str = ""
    cause: Exception | None = None


class MappingUnproven(ValueError):
    code = "MAPPING_UNPROVEN"


class MappingAmbiguous(MappingUnproven):
    code = "MAPPING_AMBIGUOUS"


class _MissingGrain(MappingUnproven):
    def __init__(self, table_fqn):
        super().__init__("请核实冻结快照中的来源表及唯一粒度")
        self.table_fqn = table_fqn


def _unique(values):
    if len(values) > 1:
        raise MappingAmbiguous("映射候选有歧义，请核实模型、字段与绑定范围")
    return next(iter(values), None)


def _column_pattern(column):
    return r"(?<![a-z0-9_])" + re.escape(column) + r"(?![a-z0-9_])"


def _key_labels(owner, concept):
    displays = {
        c["concept"]: c["annotations"]["semantica"].get("display_name") for c in owner["ontology"]
    }
    relations = {r["name"]: r for r in concept.get("relationships", [])}
    for key in concept["identify_by"]:
        labels = {key}
        roles = relations.get(key, {}).get("roles", [])
        if len(roles) == 1 and (display := displays.get(roles[0].get("concept"))):
            labels.add(display)
        yield r"(?<![a-z0-9_])(?:" + "|".join(map(re.escape, sorted(labels))) + ")"


def _proven_columns(excerpts, columns, role, composite, owner, concept):
    parts = [_column_pattern(c) for c in columns]
    separator = r"\s*[,，、]\s*"
    list_sep = r"\s*(?:[,，、]|和|与|及)\s*"
    if composite:
        if not concept or len(concept.get("identify_by", [])) != len(columns):
            return False
        labels = list(_key_labels(owner, concept))
        itemized = separator.join(
            label + _LINK + column for label, column in zip(labels, parts, strict=True)
        )
        paired = (
            list_sep.join(labels)
            + r"\s*(?:分别)?"
            + _LINK
            + r"(?:[^。！？；;\n]{0,80}?的\s*)?"
            + list_sep.join(parts)
        )
        ordered = f"(?:{itemized}|{paired})"
    else:
        ordered = separator.join(parts)
    if role:
        prefix = rf"(?:{_ROLE.pattern})\s*[（(：:=]?\s*{role}(?![a-z0-9_])[）)]?"
        ordered = prefix + _LINK + r"(?:字段|列)?\s*" + ordered
    return any(
        re.search(ordered, sentence, re.I)
        for text in excerpts
        for sentence in re.split(r"[。！？；;\n]", text)
    )


def _definition_names(rule):
    names = {rule.target, getattr(rule, "display_label", None), getattr(rule, "object", None)}
    unit = getattr(rule, "unit", None)
    if unit and unit != "不适用":
        names.add(f"{rule.target} {unit}")
    return names


def _definition_metadata(claim, source_lines, excerpts):
    """Re-read extended receipts from their own frozen name anchor only."""
    rule = claim.statement
    blocks = [(text, source.anchor) for source, text in zip(claim.sources, excerpts, strict=True)]
    for item in claim.mapping_evidence:
        if "definition_anchor" not in item:
            continue
        anchor = item["definition_anchor"]
        if not isinstance(anchor, dict) or item.get("b_column_verified") is not True:
            raise MappingUnproven("定义缺少已核实的来源坐标")
        first, last = anchor.get("start_line"), anchor.get("end_line")
        owner_line = anchor.get("owner_line")
        if (
            anchor.get("start_offset") is not None
            or anchor.get("end_offset") is not None
            or type(first) is not int
            or type(last) is not int
            or type(owner_line) is not int
            or not first <= owner_line <= last
            or first < 1
            or last < first + 2
            or not any(
                all(
                    anchor.get(k) and anchor[k] == source.anchor.get(k)
                    for k in ("doc_id", "version_id", "section_id")
                )
                and source.anchor["start_line"] == source.anchor["end_line"] == owner_line
                and source.anchor.get("start_offset") is None
                and source.anchor.get("end_offset") is None
                and definition_name_row(text)
                for source, text in zip(claim.sources, excerpts, strict=True)
            )
        ):
            raise MappingUnproven("定义与映射来源坐标不一致")
        lines = source_lines((anchor["doc_id"], anchor["version_id"]))
        if last > len(lines):
            raise MappingUnproven("定义映射超出原文范围")
        blocks.append(("\n".join(lines[first - 1 : last]), anchor))
    try:
        declarations = [
            definition_rows(
                text,
                full_lines=source_lines((anchor["doc_id"], anchor["version_id"])),
                end_line=anchor["end_line"],
                section_id=anchor.get("section_id"),
            )
            if text
            else None
            for text, anchor in blocks
        ]
    except ValueError as exc:
        raise MappingUnproven(str(exc)) from exc
    if any(row is None for row in declarations[len(excerpts) :]):
        raise MappingUnproven("定义映射缺少完整原文")
    binding = _unique({row for row in declarations if row})
    if not binding:
        return None
    name, table, column = binding
    if name not in _definition_names(rule) or unsafe_definition_value(rule.assertion):
        raise MappingUnproven("请核实定义名称及单列对应关系")
    if not claim.mapping_evidence:
        raise MappingUnproven("定义缺少唯一归属的映射候选")
    if any(
        item.get("b_column_verified") is not True
        or item.get("role_verified") is False
        or item.get("proposed_predicate")
        for item in claim.mapping_evidence
    ):
        raise MappingUnproven("定义行缺少角色或筛选依据")
    return table.casefold(), column.casefold()


def _verify_sources(claim, source_lines, excerpts):
    for source, text in zip(claim.sources, excerpts, strict=True):
        anchor = source.anchor
        if (
            not anchor.get("section_id")
            or not getattr(source, "fingerprint", None)
            or not text
            or _original(source, source_lines((anchor["doc_id"], anchor["version_id"]))) != text
        ):
            raise MappingUnproven("定义与冻结原文不一致")
        if not any(
            link.get("fingerprint") == semantic_fingerprint(claim.statement)
            for link in (getattr(source, "rules", None) or ())
        ):
            raise MappingUnproven("定义与映射来源不一致")


def _verified_label(rule, excerpts, item, columns):
    """An existing physical receipt can accompany a standalone semantic label."""
    label = rule.assertion
    return (
        item.get("b_column_verified") is True
        and not item.get("proposed_predicate")
        and len(columns) == 1
        and excerpts == [label]
        and re.fullmatch(r"[^\W\d_]+", label)
        and any(label.startswith(name) for name in _definition_names(rule) if name)
        and not re.search(_column_pattern(columns[0].split(".")[-1]), label, re.I)
        and not re.search(r"或|条件|对应|映射|绑定|使用|筛选|过滤", label)
    )


def _evidence(claim, source_lines, owner, concept, catalog):
    rule = claim.statement
    # Qualified logical names cannot be copied into public business descriptions.
    # Recover explicit declarations from this definition's frozen lines only.
    excerpts = []
    direct_texts = []
    names = set(_LOGICAL.findall(rule.assertion))
    for source in claim.sources:
        anchor = source.anchor
        first, last = anchor.get("start_line"), anchor.get("end_line")
        lines = (
            source_lines((anchor["doc_id"], anchor["version_id"]))
            if anchor.get("doc_id") and anchor.get("version_id")
            else ()
        )
        if (
            type(first) is not int
            or type(last) is not int
            or not lines
            or not 1 <= first <= last <= len(lines)
        ):
            if not claim.mapping_evidence and not names:
                excerpts.append("")
                direct_texts.append("")
                continue
            raise MappingUnproven("定义映射超出原文范围")
        span = lines[first - 1 : last]
        full_span = "\n".join(span)
        left, right = anchor.get("start_offset"), anchor.get("end_offset")
        if left is not None or right is not None:
            if (
                len(span) != 1
                or type(left) is not int
                or type(right) is not int
                or not 0 <= left < right <= len(span[0])
            ):
                raise MappingUnproven("逻辑字段声明缺少原文依据，请核实")
            span = [span[0][left:right]]
        excerpts.append("\n".join(span))
        direct_texts.append(full_span)
    declaration = re.compile(
        re.escape(rule.target) + r"[ ：:]*(?:对应|映射到|绑定到|的)?[ ：:]*" + _LOGICAL.pattern
    )
    declared = {name for line in excerpts for name in declaration.findall(line)}
    if names and not declared:
        raise MappingUnproven("逻辑字段声明缺少原文依据，请核实")
    logical = _unique(names | declared)
    context = "\n".join([rule.assertion, *excerpts])
    candidates = set()
    if any(item.get("b_column_verified") for item in claim.mapping_evidence):
        _verify_sources(claim, source_lines, excerpts)
    # Even a single declaration row must not fall through to unverified direct mapping.
    if any(item.get("b_column_verified") is not True for item in claim.mapping_evidence) and any(
        definition_row_role(line) for text in direct_texts for line in text.splitlines()
    ):
        raise MappingUnproven("定义缺少已核实的来源坐标")
    metadata = _definition_metadata(claim, source_lines, excerpts)
    for item in claim.mapping_evidence:
        table = item.get("proposed_table_ref")
        column = item.get("proposed_column")
        if metadata:
            table = table or item.get("verified_b_table_fqn")
            column = column or item.get("verified_b_column_name")
        columns = item.get("proposed_columns", [column])
        condition = item.get("proposed_predicate")
        if (
            item.get("physical_mapping_blocked")
            or ("b_column_verified" in item and item.get("b_column_verified") is not True)
            or not isinstance(columns, list)
            or not columns
            or not all(isinstance(v, str) and v.strip() for v in (table, *columns))
            or (column is not None and column != columns[0])
            or (
                "proposed_predicate" in item
                and (not isinstance(condition, str) or not condition.strip())
            )
        ):
            raise MappingUnproven("物理映射依据不完整，请核实来源表、列和适用条件")
        columns = tuple(c.strip().casefold() for c in columns)
        standalone = _verified_label(rule, excerpts, item, columns)
        if (
            not metadata
            and not standalone
            and item.get("b_column_verified")
            and not grounded_identifiers(excerpts, table, columns)
        ):
            raise MappingUnproven("映射候选缺少完整原文依据")
        if metadata:
            declared_table, declared_column = metadata
            verified_column = item.get("verified_b_column_name", declared_column)
            if (
                columns != (declared_column,)
                or str(verified_column).casefold() != declared_column
                or not catalog
                or any(
                    catalog.resolve_table(ref) != catalog.resolve_table(declared_table)
                    for ref in (table, item.get("verified_b_table_fqn", table))
                )
            ):
                raise MappingUnproven("映射候选与定义中的来源表或字段不一致")
            table = declared_table
        composite = "proposed_columns" in item and not metadata
        role = item.get("proposed_role_alias")
        if (
            not metadata
            and not composite
            and not role
            and excerpts
            and item.get("b_column_verified")
        ):
            if binding_expression(rule.assertion) or not (
                standalone
                or any(
                    direct_mapping(
                        text, _definition_names(rule), table, columns[0], condition=condition
                    )
                    for text in direct_texts
                )
            ):
                raise MappingUnproven("请核实原文中的单列对应关系")
        if item.get("role_alias", role) != role or (
            role is not None
            and (
                not isinstance(role, str)
                or role.casefold() == "default"
                or not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,47}", role)
                or item.get("role_verified") is False
            )
        ):
            raise MappingUnproven("角色别名不合法，请核实原文依据")
        if (composite or role) and not _proven_columns(
            excerpts, columns, role, composite, owner, concept
        ):
            raise MappingUnproven("请核实冻结原文中的角色及有序复合键列")
        candidates.add((table.casefold(), columns, condition, role, composite))
    table, columns, condition, role_alias, composite = _unique(candidates) or (
        None,
        (),
        None,
        None,
        False,
    )
    if not logical and not table:
        return None
    if getattr(rule, "formula", None):
        raise MappingUnproven("计算公式不能作为单列映射")
    if _ROLE.search(context) and not role_alias:
        raise MappingUnproven("请核实映射角色、筛选条件及有效范围")
    if (
        (_FILTER.search(context) and not condition)
        or rule.exceptions
        or rule.effective_from
        or rule.effective_to
        or any(c != condition for c in rule.conditions)
    ):
        raise MappingUnproven("请核实映射角色、筛选条件及有效范围")
    return dict(
        logical=logical,
        table=table,
        columns=columns,
        condition=condition,
        grain=rule.grain,
        role_alias=role_alias,
        composite=composite,
    )


@dataclass
class _DatasetEvidence:
    source_table_fqn: str
    raw_table_fqn: str
    logical_fields: dict[str, str]
    partition_fields: dict[str, str]
    physical_column_casing: dict[str, str]
    grain_columns: list[str]


def _role_field(role, sql):
    return "role_" + digest(role, sql.casefold())[:24]


def _role_projections(docs):
    # Only ignore aliases created for an actual role binding. Arbitrary duplicate
    # expressions in an existing model must still fail the ambiguity check.
    return {
        (doc["semantic_model_ref"]["name"], field): binding["role_alias"]
        for path, doc in docs.items()
        if path.startswith("mappings/")
        for binding in doc["nonportable_extensions"][0]["data"].get("bindings", [])
        if binding.get("role_alias")
        for field in binding["fields"]
        if field.split(".")[1].startswith("role_")
    }


def _distinct_role_fields(model, fields, role):
    # Ossie identifies a standard mapping by concept and expressions. Give the
    # second role its own logical name while preserving the proven SQL verbatim.
    dataset, base = fields[0].split(".")
    ds = next(d for d in model["datasets"] if d["name"] == dataset)
    by_name = {f["name"]: f for f in ds["fields"]}
    expression = by_name[base]["expression"]
    alias = _role_field(role, expression["sql"])
    if alias in by_name and by_name[alias]["expression"] != expression:
        raise MappingAmbiguous("角色字段与既有逻辑字段冲突，请核实")
    if alias not in by_name:
        updated = dict(ds, fields=[*ds["fields"], dict(name=alias, expression=dict(expression))])
        model = dict(model, datasets=[updated if d is ds else d for d in model["datasets"]])
    return model, [dataset + "." + alias, *fields[1:]]


def _validate_declared_grain(table, dataset, declared_grain):
    if declared_grain == "不适用":
        return
    aliases = {
        field["name"].casefold(): field["expression"]["sql"]
        for field in (dataset or {}).get("fields", ())
    }
    resolved = set()
    for part in re.split(r"[,，、]\s*", declared_grain):
        key = part.strip().casefold()
        try:
            try:
                physical = table.exact_column_name(key)
            except ValueError:
                physical = table.exact_column_name(aliases[key])
        except (ValueError, KeyError) as exc:
            raise MappingUnproven("请核实定义中的粒度与冻结快照的一致性") from exc
        if not key or physical in resolved:
            raise MappingUnproven("请核实定义中的粒度与冻结快照的一致性")
        resolved.add(physical)


def _dataset(docs, catalog, evidence, owner, concept_ref):
    logical, table_name = evidence["logical"], evidence["table"]
    columns, condition = evidence["columns"], evidence["condition"]
    declared_grain = evidence["grain"]
    if not catalog:
        raise MappingUnproven("缺少冻结的 B 区快照，请核实")
    table = catalog.resolve_table(table_name) if table_name else None
    if isinstance(table, AdmissionBlocker):
        raise MappingUnproven("请核实冻结快照中的来源表及查询权限")
    requested_columns = []
    for value in columns:
        reference = _parse_column_reference(value)
        if _prove_column(table, reference, "mapping"):
            raise MappingUnproven("请核实限定列名与来源表的一致性")
        requested_columns.append(reference.name.casefold())
    if len(set(requested_columns)) != len(requested_columns):
        raise MappingUnproven("复合键物理列重复，请核实")
    column = requested_columns[0] if requested_columns else None

    projections = _role_projections(docs)
    datasets = []
    matches = []
    for path, model in docs.items():
        if not path.startswith("semantic_models/"):
            continue
        for dataset in model["datasets"]:
            if table and dataset["source"].casefold() != table.table_fqn:
                continue
            if table:
                datasets.append((path, model, dataset))
            for field in dataset["fields"]:
                name = field["name"]
                qualified = dataset["name"] + "." + name
                if logical and logical not in (name, qualified, model["name"] + "." + qualified):
                    continue
                sql = field["expression"]["sql"].casefold()
                role = projections.get((model["name"], qualified))
                if role and name == _role_field(role, sql):
                    continue
                if not column or column == sql:
                    matches.append((path, model, dataset, name, sql))
    match = _unique(matches)
    if match:
        path, model, dataset, name, column = match
        if not requested_columns:
            requested_columns = [column]
        if not table:
            table = catalog.resolve_table(dataset["source"])
    elif logical or not table:
        raise MappingUnproven("请核实逻辑字段、模型与来源列的一致性")
    else:
        path, model, dataset = _unique(datasets) or (None, None, None)
        name = column
    if isinstance(table, AdmissionBlocker) or len(table.grain_candidates) > 1:
        raise MappingUnproven("请核实冻结快照中的来源表及唯一粒度")
    grain = table.grain_candidates[0] if table.grain_candidates else ()
    if table.grain_candidates and (not grain or len(set(grain)) != len(grain)):
        raise MappingUnproven("请核实冻结快照中的粒度字段")
    node = None
    required = [*requested_columns, *grain, *table.partition_columns]
    if condition:
        node = _parse_single_sql(condition)
        _validate_filter_ast(node)
        for qualifier in _column_qualifiers(node):
            if catalog.resolve_table(qualifier) != table:
                raise MappingUnproven("请核实筛选字段的来源表")
        required.extend(c.name.casefold() for c in _columns_from_node(node))
    exact = {key: table.exact_column_name(key) for key in required}
    aliases = {}
    if dataset:
        for field in dataset["fields"]:
            sql = field["expression"]["sql"].casefold()
            role = projections.get((model["name"], dataset["name"] + "." + field["name"]))
            if role and field["name"] == _role_field(role, sql):
                continue
            if sql in exact:
                if sql in aliases:
                    raise MappingAmbiguous("同一来源列有多个逻辑字段，请核实歧义")
                aliases[sql] = field["name"]
        ext = dataset.get("nonportable_extensions")
        if grain and (
            not set(grain).issubset(aliases)
            or not ext
            or set(ext[0]["data"].get("grain", [])) != {aliases[g] for g in grain}
        ):
            raise MappingUnproven("请核实既有模型的粒度、分区列和筛选字段")
    extend_dataset = aliases.keys() != exact.keys()
    if extend_dataset:
        for key in exact:
            aliases.setdefault(key, key)
        if len(set(aliases.values())) != len(aliases):
            raise MappingAmbiguous("新增来源列与既有逻辑字段有歧义，请核实")
    if dataset:
        existing_by_name = {
            field["name"]: field["expression"]["sql"]
            for field in dataset["fields"]
            if not (
                (role := projections.get((model["name"], dataset["name"] + "." + field["name"])))
                and field["name"] == _role_field(role, field["expression"]["sql"].casefold())
            )
        }
        existing_by_sql = {sql.casefold(): name for name, sql in existing_by_name.items()}
        for physical, logical_name in aliases.items():
            exact_sql = exact[physical]
            if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,47}", logical_name):
                raise MappingUnproven("逻辑字段名称无效，请核实")
            if logical_name in existing_by_name and existing_by_name[logical_name] != exact_sql:
                raise MappingAmbiguous("已有数据集缺少一致的物理列绑定，请核实")
            if (
                exact_sql.casefold() in existing_by_sql
                and existing_by_sql[exact_sql.casefold()] != logical_name
            ):
                raise MappingAmbiguous("已有数据集已将物理列绑定至其他逻辑字段，请核实")
    rewritten = None
    if node is not None:
        rewritten = _rewrite_columns(node, aliases, predicate=True)
        predicate(rewritten, set(aliases.values()), "filter_predicate")
    # Only a fully proved request can be deferred. Never synthesize a grainless dataset.
    if not table.grain_candidates:
        _validate_declared_grain(table, dataset, declared_grain)
        if model and dataset:
            fields = [dataset["name"] + "." + aliases[value] for value in requested_columns]
            _check_existing_binding(
                docs, owner, concept_ref, model, fields, rewritten, evidence["role_alias"]
            )
        raise _MissingGrain(table.table_fqn)
    if extend_dataset:
        evidence = _DatasetEvidence(
            table.table_fqn, table.raw_table_fqn, aliases, {}, exact, [aliases[g] for g in grain]
        )
        path, model, dataset = variant_dataset(docs, docs, evidence)
        # Keep the updated dataset detached until the binding also passes.
        model = dict(
            model,
            datasets=[dataset if ds["name"] == dataset["name"] else ds for ds in model["datasets"]]
            or [dataset],
        )

    if declared_grain != "不适用":
        keys = re.split(r"[,，、]\s*", declared_grain.casefold())
        if keys not in (list(grain), [aliases[key].casefold() for key in grain]):
            raise MappingUnproven("请核实定义中的粒度与冻结快照的一致性")
    fields = [dataset["name"] + "." + aliases[value] for value in requested_columns]
    return path, model, fields, rewritten


def assess_definition_binding(
    docs, catalog, source_lines, claim, owner, concept_ref, *, pending_tables=()
) -> BindingDecision:
    try:
        ref = bind_definition(docs, catalog, source_lines, claim, owner, concept_ref)
    except MappingUnproven as exc:
        if isinstance(exc, _MissingGrain) and exc.table_fqn.casefold() in {
            t.casefold() for t in pending_tables
        }:
            return BindingDecision(
                BindingOutcome.MISSING_METADATA,
                reason_code="B_GRAIN_MISSING",
                message="冻结快照缺少唯一物理粒度，已保留本体概念与业务规则，待补充粒度后再建立映射",
            )
        return BindingDecision(
            BindingOutcome.REVIEW_REQUIRED, reason_code=exc.code, message=str(exc), cause=exc
        )
    if ref is None:
        return BindingDecision(BindingOutcome.NOT_REQUIRED)
    return BindingDecision(BindingOutcome.BOUND, ref=ref)


def bind_definition(docs, catalog, source_lines, claim, owner, concept_ref):
    if claim.statement.statement_type != "definition":
        raise MappingUnproven("请核实定义与字段的对应关系")
    concept = next(
        (
            c
            for c in (owner or {}).get("ontology", [])
            if c["annotations"]["semantica"]["ref"] == concept_ref
        ),
        None,
    )
    evidence = _evidence(claim, source_lines, owner, concept, catalog)
    if not evidence:
        return None
    if not concept:
        raise MappingUnproven("请核实概念归属和完整标识字段")
    identify_by = concept.get("identify_by", [])
    if len(identify_by) > 1 and (
        not evidence["composite"] or len(evidence["columns"]) != len(identify_by)
    ):
        raise MappingUnproven("复合键必须提供完整、有序且已证实的物理列组合")
    if len(identify_by) <= 1 and evidence["composite"]:
        raise MappingUnproven("非复合概念不能携带复合键列组合")
    try:
        path, model, fields, condition = _dataset(docs, catalog, evidence, owner, concept_ref)
        mapping, mapping_path, model, fields, existing = _check_existing_binding(
            docs, owner, concept_ref, model, fields, condition, evidence["role_alias"]
        )
    except MappingUnproven:
        raise
    except (ValueError, KeyError) as exc:
        raise MappingUnproven("请核实冻结快照中的列、粒度与筛选条件") from exc
    if existing:
        docs[path] = model
        return existing["ref"]
    role_alias = evidence["role_alias"] or "default"
    identity = fields if role_alias == "default" else [*fields, role_alias]
    binding = dict(
        ref="binding:migration__b" + digest(concept_ref, model["name"], *identity)[:24],
        concept_ref=concept_ref,
        fields=fields,
    )
    if role_alias != "default":
        binding["role_alias"] = role_alias
    if len(fields) > 1:
        binding["composite_keys"] = [field.split(".")[1] for field in fields]
        binding["relationship_path"] = list(identify_by)
    if condition:
        binding["filter_predicate"] = condition
    _append_binding(mapping, concept, binding)
    docs[path] = model
    if mapping_path:
        docs[mapping_path] = mapping
    return binding["ref"]


def _check_existing_binding(docs, owner, ref, model, fields, condition, declared_role):
    """Resolve conflicts without installing the mapping or any role projections."""
    pair = (owner["name"], model["name"])
    mapping = _unique(
        [
            doc
            for file, doc in docs.items()
            if file.startswith("mappings/")
            and (doc["ontology_ref"]["name"], doc["semantic_model_ref"]["name"]) == pair
        ]
    )
    mapping_path = None
    if not mapping:
        name = "mapping_" + digest(*pair)[:20]
        mapping_path = f"mappings/{name}.mapping.yaml"
        if mapping_path in docs:
            raise MappingAmbiguous("映射路径有歧义，请核实")
        mapping = dict(
            version="0.3.0.dev0",
            name=name,
            ontology_ref=dict(name=pair[0]),
            semantic_model_ref=dict(name=pair[1]),
            nonportable_extensions=extensions(),
        )
    role_alias = declared_role or "default"
    dataset_name = fields[0].split(".")[0]
    related = [
        b
        for b in mapping["nonportable_extensions"][0]["data"].get("bindings", [])
        if b["concept_ref"] == ref and b["fields"][0].split(".")[0] == dataset_name
    ]
    if (
        not declared_role
        and related
        and not any(b.get("role_alias", "default") == "default" for b in related)
    ):
        raise MappingAmbiguous("已有角色绑定，未声明角色的新增绑定不安全")
    if any(b["fields"] == fields and b.get("role_alias", "default") != role_alias for b in related):
        model, fields = _distinct_role_fields(model, fields, role_alias)
    existing = _unique([b for b in related if b.get("role_alias", "default") == role_alias])
    if existing and (existing["fields"] != fields or existing.get("filter_predicate") != condition):
        raise MappingAmbiguous("已有绑定与本次字段、角色或筛选条件有歧义，请核实")
    return mapping, mapping_path, model, fields, existing
