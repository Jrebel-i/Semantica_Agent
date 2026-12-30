"""Bind a verified definition to a single frozen source, without guessing a role."""

import re
from dataclasses import dataclass

from semantica_agent.modules.semantics.ledger import _append_binding
from semantica_agent.modules.semantics.scoped import predicate

from .feedback import digest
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
_ROLE = re.compile(r"角色|\brole(?:_alias)?\b", re.I)
_FILTER = re.compile(r"筛选|过滤|仅限|\b(?:where|filter_predicate)\b", re.I)


class MappingUnproven(ValueError):
    code = "MAPPING_UNPROVEN"


class MappingAmbiguous(MappingUnproven):
    code = "MAPPING_AMBIGUOUS"


def _unique(values):
    if len(values) > 1:
        raise MappingAmbiguous("映射候选有歧义，请核实模型、字段与绑定范围")
    return next(iter(values), None)


def _evidence(claim, source_lines):
    rule = claim.statement
    # Qualified logical names cannot be copied into public business descriptions.
    # Recover explicit declarations from this definition's frozen lines only.
    excerpts = []
    for source in claim.sources:
        anchor = source.anchor
        lines = source_lines((anchor["doc_id"], anchor["version_id"]))
        span = lines[anchor["start_line"] - 1 : anchor["end_line"]]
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
        excerpts.extend(span)
    names = set(_LOGICAL.findall(rule.assertion))
    declaration = re.compile(
        re.escape(rule.target) + r"[ ：:]*(?:对应|映射到|绑定到|的)?[ ：:]*" + _LOGICAL.pattern
    )
    declared = {name for line in excerpts for name in declaration.findall(line)}
    if names and not declared:
        raise MappingUnproven("逻辑字段声明缺少原文依据，请核实")
    logical = _unique(names | declared)
    candidates = set()
    for item in claim.mapping_evidence:
        table = item.get("proposed_table_ref")
        column = item.get("proposed_column")
        condition = item.get("proposed_predicate")
        if (
            item.get("physical_mapping_blocked")
            or not all(isinstance(v, str) and v.strip() for v in (table, column))
            or (
                "proposed_predicate" in item
                and (not isinstance(condition, str) or not condition.strip())
            )
        ):
            raise MappingUnproven("物理映射依据不完整，请核实来源表、列和适用条件")
        candidates.add((table.casefold(), column.casefold(), condition))
    table, column, condition = _unique(candidates) or (None, None, None)
    if not logical and not table:
        return None
    # The current S04 protocol carries no verified role or composite identifier.
    # Never turn an unsupported restriction into a default, unrestricted binding.
    context = "\n".join([rule.assertion, *excerpts])
    if (
        _ROLE.search(context)
        or (_FILTER.search(context) and not condition)
        or rule.exceptions
        or rule.effective_from
        or rule.effective_to
        or any(c != condition for c in rule.conditions)
    ):
        raise MappingUnproven("请核实映射角色、筛选条件及有效范围")
    return logical, table, column, condition, rule.grain


@dataclass
class _DatasetEvidence:
    source_table_fqn: str
    raw_table_fqn: str
    logical_fields: dict[str, str]
    partition_fields: dict[str, str]
    physical_column_casing: dict[str, str]
    grain_columns: list[str]


def _dataset(docs, catalog, logical, table_name, column, condition, declared_grain):
    if not catalog:
        raise MappingUnproven("缺少冻结的 B 区快照，请核实")
    table = catalog.resolve_table(table_name) if table_name else None
    if isinstance(table, AdmissionBlocker):
        raise MappingUnproven("请核实冻结快照中的来源表及查询权限")
    if column and "." in column:
        reference = _parse_column_reference(column)
        if _prove_column(table, reference, "mapping"):
            raise MappingUnproven("请核实限定列名与来源表的一致性")
        column = reference.name.casefold()
    matches = []
    datasets = []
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
                if not column or column == sql:
                    matches.append((path, model, dataset, name, sql))
    match = _unique(matches)
    if match:
        path, model, dataset, name, column = match
        if not table:
            table = catalog.resolve_table(dataset["source"])
    elif logical or not table:
        raise MappingUnproven("请核实逻辑字段、模型与来源列的一致性")
    else:
        path, model, dataset = _unique(datasets) or (None, None, None)
        name = column
    if isinstance(table, AdmissionBlocker) or len(table.grain_candidates) != 1:
        raise MappingUnproven("请核实冻结快照中的来源表及唯一粒度")
    (grain,) = table.grain_candidates
    if not grain or len(set(grain)) != len(grain):
        raise MappingUnproven("请核实冻结快照中的粒度字段")
    node = None
    required = [column, *grain, *table.partition_columns]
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
            if sql in exact:
                if sql in aliases:
                    raise MappingAmbiguous("同一来源列有多个逻辑字段，请核实歧义")
                aliases[sql] = field["name"]
        ext = dataset.get("nonportable_extensions")
        if (
            not set(grain).issubset(aliases)
            or not ext
            or set(ext[0]["data"].get("grain", [])) != {aliases[g] for g in grain}
        ):
            raise MappingUnproven("请核实既有模型的粒度、分区列和筛选字段")
    if aliases.keys() != exact.keys():
        for key in exact:
            aliases.setdefault(key, key)
        if len(set(aliases.values())) != len(aliases):
            raise MappingAmbiguous("新增来源列与既有逻辑字段有歧义，请核实")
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
    rewritten = None
    if node is not None:
        rewritten = _rewrite_columns(node, aliases, predicate=True)
        predicate(rewritten, set(aliases.values()), "filter_predicate")
    return path, model, dataset["name"] + "." + name, rewritten


def bind_definition(docs, catalog, source_lines, claim, owner, concept_ref):
    evidence = _evidence(claim, source_lines)
    if not evidence:
        return None
    concept = next(
        (
            c
            for c in (owner or {}).get("ontology", [])
            if c["annotations"]["semantica"]["ref"] == concept_ref
        ),
        None,
    )
    if not concept or len(concept.get("identify_by", [])) > 1:
        raise MappingUnproven("请核实概念归属和完整标识字段")
    try:
        path, model, field, condition = _dataset(docs, catalog, *evidence)
    except MappingUnproven:
        raise
    except ValueError as exc:
        raise MappingUnproven("请核实冻结快照中的列、粒度与筛选条件") from exc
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
    ref = concept_ref
    for existing in mapping["nonportable_extensions"][0]["data"].get("bindings", []):
        if (
            existing["concept_ref"] != ref
            or existing["fields"][0].split(".")[0] != field.split(".")[0]
        ):
            continue
        if (
            existing["fields"] == [field]
            and existing.get("role_alias", "default") == "default"
            and existing.get("filter_predicate") == condition
        ):
            docs[path] = model
            return existing["ref"]
        raise MappingAmbiguous("已有绑定与本次字段、角色或筛选条件有歧义，请核实")
    binding = dict(
        ref="binding:migration__b" + digest(ref, model["name"], field)[:24],
        concept_ref=ref,
        fields=[field],
    )
    if condition:
        binding["filter_predicate"] = condition
    _append_binding(mapping, concept, binding)
    docs[path] = model
    if mapping_path:
        docs[mapping_path] = mapping
    return binding["ref"]
