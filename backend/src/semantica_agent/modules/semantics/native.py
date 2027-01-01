"""Pinned, offline Ossie admission for a complete project tree."""

import hashlib
import json
import math
import re
import unicodedata
from functools import lru_cache
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import unquote

import sqlglot
from jsonschema import Draft202012Validator
from pydantic import BaseModel, ConfigDict, Field, StrictInt, ValidationError, field_validator
from referencing import Registry, Resource
from sqlglot import exp

from semantica_agent._vendor.ossie.validation.validate import BUILT_IN_CONCEPTS
from semantica_agent.semantic_audit.public_text import contains_sql_predicate_or_expression

from .extensions import rule_has_expression
from .topics import PART, parse_topic

REVISION = "f215e7758e62353d44f76c88f92343f33fbce4eb"
ROOT = Path(__file__).resolve().parents[2] / "_vendor/ossie"
SCHEMAS = {
    "ontology": (
        "ontology/ontology.json",
        "4e4732da74596b03a8ecc10f01fb98c612ce5c75c0e050619b16283c27689923",
    ),
    "semantic": (
        "core-spec/ossie-schema.json",
        "32f10006a1ecfe6024ac152c3eeac31828f5d289d41153a4e1348db5bbd1b4f4",
    ),
    "mapping": (
        "ontology/mapping.json",
        "dfeb28d3be05d1bd0645dfdd42924155c17c3b5ab6ad10ae297e6e8c8f7909bd",
    ),
}
LAYERS = {
    "knowledge": "knowledge",
    "ontology": "ontology",
    "semantic_models": "semantic",
    "mappings": "mapping",
}
SUFFIXES = {"ontology": "ontology", "semantic_models": "semantic_model", "mappings": "mapping"}


@lru_cache(maxsize=1)
def validators():
    schemas = {}
    registry = Registry()
    for layer, (path, digest) in SCHEMAS.items():
        raw = (ROOT / path).read_bytes()
        if hashlib.sha256(raw).hexdigest() != digest:
            raise RuntimeError(f"Ossie {REVISION} digest mismatch: {path}")
        schema = schemas[layer] = json.loads(raw)
        resource = Resource.from_contents(schema)
        registry = registry.with_resource(schema["$id"], resource).with_resource(
            f"https://raw.githubusercontent.com/apache/ossie/main/{path}", resource
        )
    return {k: Draft202012Validator(v, registry=registry) for k, v in schemas.items()}


class Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


Name = Annotated[str, Field(pattern=r"^[a-zA-Z][a-zA-Z0-9_]*$", max_length=48)]
Label = Annotated[str, Field(min_length=1, max_length=256, pattern=r"\S")]
Text = Annotated[str, Field(min_length=1, pattern=r"\S")]
ConceptRef = Annotated[
    str, Field(pattern=r"^concept:[a-z][a-z0-9_]*__[a-z][a-z0-9_]*$", max_length=160)
]


class Versioned(Closed):
    schema_version: Annotated[StrictInt, Field(ge=1, le=1)]


class KnowledgeRef(Closed):
    ref: str = Field(pattern=rf"^knowledge:{PART}__{PART}$", max_length=192)
    purpose: Literal["background", "explanation"]


class ConceptData(Versioned):
    knowledge_refs: list[KnowledgeRef] = []
    ref: ConceptRef
    display_name: Label


MetricRef = Annotated[
    str, Field(pattern=r"^metric:[a-z][a-z0-9_]*__[a-z][a-z0-9_]*$", max_length=160)
]


class Variant(Closed):
    name: Label
    sql: Text


class MetricDeprecation(Closed):
    reason: Label
    replacement_ref: MetricRef | None = None


class MetricData(Versioned):
    deprecated: MetricDeprecation | None = None
    knowledge_refs: list[KnowledgeRef] = []
    ref: MetricRef
    required_filters: list[Text] = []
    supported_dimensions: list[ConceptRef] = []
    unsupported_dimensions: list[ConceptRef] = []
    dimension_roles: dict[ConceptRef, Name] = {}
    metric_variants: list[Variant] = []
    unit: Label | None = None
    approval_policy: Literal["manual_required"] = "manual_required"
    depends_on_metrics: list[MetricRef] = []


class Binding(Closed):
    ref: Annotated[
        str, Field(pattern=r"^binding:[a-z][a-z0-9_]*__[a-z][a-z0-9_]*$", max_length=160)
    ]
    concept_ref: ConceptRef
    fields: list[str] = Field(min_length=1)
    relationship_path: list[Name] = []
    role_alias: Name = "default"
    filter_predicate: Text | None = None
    composite_keys: list[Name] = []


class Segment(Closed):
    ref: Annotated[
        str, Field(pattern=r"^segment:[a-z][a-z0-9_]*__[a-z][a-z0-9_]*$", max_length=160)
    ]
    display_name: Label
    dataset: Name
    filter_predicate: Text


class MappingData(Versioned):
    bindings: list[Binding] = []
    segments: list[Segment] = []


class Extension[T](Closed):
    vendor_name: Literal["SEMANTICA"]
    data: T


type Single[T] = Annotated[list[T], Field(min_length=1, max_length=1)]


class Document(Closed):
    version: Literal["0.3.0.dev0"]
    name: Name
    description: Text | None = None


class Annotations[T](Closed):
    semantica: T


class RelationData(Versioned):
    type: Literal["identified-by", "mutually-exclusive", "related-to"]


class Role(Closed):
    concept: Name
    name: Name | None = None
    annotations: Annotations[Versioned] | None = None


class Relation(Closed):
    name: Name
    description: Text | None = None
    roles: Single[Role]
    verbalizes: list[Text] = Field(min_length=1)
    multiplicity: Literal["ManyToOne", "OneToOne"] | None = None
    annotations: Annotations[RelationData] | None = None


class Concept(Closed):
    concept: Name
    type: Literal["EntityType", "ValueType"]
    extends: (
        Single[Literal["String", "Integer", "Decimal", "Date", "Timestamp", "Boolean"]] | None
    ) = None
    identify_by: list[Name] = []
    relationships: list[Relation] = []
    description: Text
    annotations: Annotations[ConceptData]


class AiContext(Closed):
    synonyms: list[Label] | None = None
    examples: list[Text] | None = None
    instructions: Text | None = None


class MetricGroup(Closed):
    name: Label
    metrics: list[MetricRef] = Field(min_length=1)


class Scenario(Closed):
    knowledge_refs: list[KnowledgeRef] = []
    ref: Annotated[
        str, Field(pattern=r"^scenario:[a-z][a-z0-9_]*__[a-z][a-z0-9_]*$", max_length=160)
    ]
    display_name: Label
    description: Text
    ai_context: AiContext | None = None
    concept_refs: list[ConceptRef] = []
    metric_groups: list[MetricGroup] = Field(min_length=1)
    overview_metrics: list[MetricRef] = []


class PendingMetric(Closed):
    knowledge_refs: list[KnowledgeRef] = Field(default_factory=list)
    ref: MetricRef
    display_name: Label
    business_formula: Text
    pending_reason: Text
    scope: Text | None = None
    unit: Label | None = None
    depends_on_metrics: list[MetricRef] = []

    @field_validator("business_formula")
    @classmethod
    def business_only(cls, value):
        cleaned = "".join(
            "" if unicodedata.category(ch) in ("Cf", "Cc") and not ch.isspace() else ch
            for ch in unicodedata.normalize("NFKC", value)
        )
        normalized = re.sub(r"\s+", " ", cleaned)
        if re.search(
            r"[`;]|--|/\*|[a-z_]\w*\s*\.\s*[a-z_]|[a-z_]\w*\s*\(|\b(?:select|from|where|join|union|insert|update|delete|drop|case|when|group\s+by)\b|(?<![a-z0-9_])(?:[a-z0-9]+_[a-z0-9_]*|_[a-z0-9_]+)",
            normalized,
            re.I | re.ASCII,
        ):
            raise ValueError("业务公式不能包含 SQL 或物理表列")
        return value


class BusinessRule(Closed):
    ref: str = Field(pattern=r"^rule:[a-z][a-z0-9_]*__[a-z][a-z0-9_]*$", max_length=160)
    display_name: Label
    description: Text
    scope: Text
    concept_refs: list[ConceptRef] = Field(min_length=1)
    conditions: list[Text] = []
    exceptions: list[Text] = []
    effective_from: str | None = None
    effective_to: str | None = None

    @field_validator("display_name", "description", "scope", "conditions", "exceptions")
    @classmethod
    def non_formula(cls, value):
        for text in value if isinstance(value, list) else [value]:
            if rule_has_expression(text):
                raise ValueError("业务规则不能包含表列、SQL 或计算公式")
        return value

    @field_validator("effective_from", "effective_to")
    @classmethod
    def day(cls, value):
        from datetime import date

        if value is not None and date.fromisoformat(value).isoformat() != value:
            raise ValueError("有效期须为 ISO 日期")
        return value


class OntologyData(Versioned):
    rules: list[BusinessRule] = []
    scenarios: list[Scenario] = []
    pending_metrics: list[PendingMetric] = []


def ontology_data(doc):
    return doc.get("annotations", {}).get("semantica", {})


class Ontology(Document):
    annotations: Annotations[OntologyData] | None = None
    ontology: list[Concept] = Field(min_length=1)


class Dialect(Closed):
    dialect: Text
    expression: Text


class Expression(Closed):
    sql: Text
    nonportable_dialects: list[Dialect] = []


class LogicalField(Closed):
    name: Name
    expression: Expression
    description: Text | None = None
    display_name: Label | None = None


class Metric(LogicalField):
    ai_context: AiContext | None = None
    nonportable_extensions: Single[Extension[MetricData]]


class DatasetData(Versioned):
    grain: list[Name] = Field(min_length=1)


class Pair(Closed):
    left: Name = Field(alias="from")
    to: Name


class JoinData(Versioned):
    ref: Annotated[str, Field(pattern=r"^join:[a-z][a-z0-9_]*__[a-z][a-z0-9_]*$", max_length=160)]
    partition_alignment: Pair | None = None
    is_default_join: bool
    quality_report_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")] | None = None


class Join(Pair):
    name: Name
    from_columns: list[Name] = Field(min_length=1)
    to_columns: list[Name] = Field(min_length=1)
    cardinality: Literal["OneToOne", "ManyToOne", "OneToMany"] = "ManyToOne"
    nonportable_extensions: Single[Extension[JoinData]]


class Dataset(Closed):
    nonportable_extensions: Single[Extension[DatasetData]] | None = None
    name: Name
    source: Annotated[str, Field(pattern=r"^[a-zA-Z_]\w*\.[a-zA-Z_]\w*\.[a-zA-Z_]\w*$")]
    fields: list[LogicalField] = Field(min_length=1)
    metrics: list[Metric] = []


class Model(Document):
    datasets: list[Dataset] = Field(min_length=1)
    metrics: list[Metric] = []
    relationships: list[Join] = []
    nonportable_extensions: Single[Extension[Versioned]] | None = None


class Reference(Closed):
    name: Name


class Referent(Closed):
    relationship: Name
    expression: Text


class ObjectMapping(Closed):
    expression: Text | None = None
    referent_mappings: list[Referent] = []


class ConceptMapping(Closed):
    concept: Name
    object_mappings: list[ObjectMapping] = Field(min_length=1)


class Mapping(Document):
    ontology_ref: Reference
    semantic_model_ref: Reference
    concept_mappings: list[ConceptMapping]
    nonportable_extensions: Single[Extension[MappingData]]


TYPES = {"ontology": Ontology, "mapping": Mapping, "semantic": Model}


def location(parts):
    return "".join(f"[{v}]" if isinstance(v, int) else f".{v}" for v in parts).lstrip(".") or "$"


class Invalid(ValueError):
    def __init__(self, path, message):
        self.path = path
        super().__init__(message)


# Public model strings cannot carry source evidence. Treat URL-encoded paths and
# Windows separators like their literal counterparts without resolving any URL.
_SOURCE = re.compile(
    r"(?<![a-z0-9])(?:(?:a[_-]zone|zone[_-]a)(?u:\s*)/|doc_[a-z0-9_]+)|(?:https?|file)://",
    re.I | re.ASCII,
)


def check_scalars(node, path=()):
    if len(path) > 40:
        raise Invalid(location(path), "文档嵌套过深")
    if isinstance(node, dict):
        for k, v in node.items():
            if not isinstance(k, str):
                raise Invalid(location(path), "键必须为字符串")
            if "\x00" in k:
                raise Invalid(location(path), "键不能含 NUL")
            check_scalars(v, (*path, k))
    elif isinstance(node, list):
        for n, v in enumerate(node):
            check_scalars(v, (*path, n))
    elif isinstance(node, str):
        if "\x00" in node:
            raise Invalid(location(path), "字符串不能含 NUL")
        if _SOURCE.search(unquote(node).replace("\\", "/")):
            raise Invalid(location(path), "公开文本禁止引用 A 区来源、文档标识或原文链接")
    elif (
        type(node) not in (int, float, bool) or isinstance(node, float) and not math.isfinite(node)
    ):
        raise Invalid(location(path), "不支持的标量，请将日期写为字符串并使用有限数值")


def preflight(doc):
    for key in ("layer", "ontology_mappings"):
        if key in doc:
            raise Invalid(key, "只接受独立的原生 Ossie 文档")
    for key in ("ontology_ref", "semantic_model_ref"):
        if isinstance(doc.get(key), dict) and "iri" in doc[key]:
            raise Invalid(key + ".iri", "文档只允许按 name 引用")
    check_scalars(doc)


def check_expression(item, path):
    sql = item.expression.sql.strip()
    if not re.fullmatch(r"[A-Za-z_]\w*", sql):
        raise Invalid(path, "只支持物理列名")
    try:
        for dialect in ("doris", "presto"):
            node = sqlglot.parse_one(sql, read=dialect)
            if not isinstance(node, exp.Column) or node.name != sql:
                raise Invalid(path, "表达式不是单列引用")
    except sqlglot.errors.SqlglotError as exc:
        raise Invalid(path, "无法解析标准 SQL") from exc


def unique(keys, key, path):
    if key in keys:
        raise Invalid(path, f"重复定义 {key}")
    keys.add(key)


_IDENT = r"[a-z_][a-z0-9_]*"
_PHYSICAL_OR_FORMULA = re.compile(
    rf"(?<![a-z0-9_])(?:{_IDENT}\.{_IDENT}\.{_IDENT}|"
    r"(?:SUM|COUNT|AVG|MIN|MAX|AGG)(?u:\s*)\()",
    re.I | re.ASCII,
)
# Additional SQL type names reserved by the warehouse subset.
_RESERVED = BUILT_IN_CONCEPTS | {"Timestamp", "Double", "Binary", "Time"}


def _check_business_text(path, value):
    if _PHYSICAL_OR_FORMULA.search(value) or (
        re.search(r"\bselect\b", value, re.I | re.ASCII)
        and contains_sql_predicate_or_expression(value)
    ):
        raise Invalid(path, "本体禁止物理表或公式")


def _check_business_value(path, value):
    if isinstance(value, str):
        _check_business_text(path, value)
    elif isinstance(value, list):
        for item in value:
            _check_business_value(path, item)
    elif isinstance(value, dict):
        for item in value.values():
            _check_business_value(path, item)


def index_document(doc, refs):
    if isinstance(doc, Ontology):
        _check_business_text("description", doc.description or "")
        if doc.annotations:
            for key in ("scenarios", "pending_metrics", "rules"):
                for i, entry in enumerate(getattr(doc.annotations.semantica, key)):
                    prefix = f"annotations.semantica.{key}[{i}]"
                    unique(refs, entry.ref, prefix + ".ref")
                    for field, value in entry.model_dump(exclude_none=True).items():
                        _check_business_value(prefix + "." + field, value)
        names = set()
        for i, concept in enumerate(doc.ontology):
            prefix = f"ontology[{i}]"
            if concept.concept in _RESERVED:
                raise Invalid(prefix + ".concept", "不可将内置类型名重新定义为概念")
            unique(names, concept.concept, prefix + ".concept")
            unique(refs, concept.annotations.semantica.ref, prefix + ".annotations.semantica.ref")
            for key, value in (
                ("description", concept.description),
                ("annotations.semantica.display_name", concept.annotations.semantica.display_name),
            ):
                _check_business_text(prefix + "." + key, value)
        concepts = {c.concept: c for c in doc.ontology}
        for i, c in enumerate(doc.ontology):
            p = f"ontology[{i}]"
            if c.type == "ValueType" and (not c.extends or c.identify_by):
                raise Invalid(p + ".extends", "值类型须继承一个标量类型")
            if c.type == "EntityType" and (c.extends or not c.identify_by):
                raise Invalid(p + ".identify_by", "实体须声明标识关系")
            rels = set()
            for j, r in enumerate(c.relationships):
                rp = f"{p}.relationships[{j}]"
                unique(rels, r.name, rp + ".name")
                target = concepts.get(r.roles[0].concept)
                identifier = r.name in c.identify_by
                if (
                    not target
                    or (identifier and target.type != "ValueType")
                    or (
                        r.annotations
                        and (r.annotations.semantica.type == "identified-by") != identifier
                    )
                ):
                    raise Invalid(rp, "关系目标不存在或标识类型不符")
                for text in [r.description or "", *r.verbalizes]:
                    _check_business_text(rp, text)
            if set(c.identify_by) - rels:
                raise Invalid(p + ".identify_by", "标识关系不存在")
    if isinstance(doc, Model):
        from .scoped import check_model

        check_model(doc, refs)


def check_mapping(doc, ontologies, models, pairs, refs, bound):
    a, b = doc.ontology_ref.name, doc.semantic_model_ref.name
    if a not in ontologies:
        raise Invalid("ontology_ref.name", "引用的本体不存在")
    if b not in models:
        raise Invalid("semantic_model_ref.name", "引用的语义模型不存在")
    unique(pairs, (a, b), "semantic_model_ref.name")
    from .scoped import predicate

    concepts = {c.concept: c for c in ontologies[a].ontology}
    datasets = {ds.name: {f.name for f in ds.fields} for ds in models[b].datasets}
    fields = {ds + "." + key for ds, keys in datasets.items() for key in keys}
    targets = {}
    for i, cm in enumerate(doc.concept_mappings):
        prefix = f"concept_mappings[{i}]"
        concept = concepts.get(cm.concept)
        if not concept:
            raise Invalid(prefix + ".concept", "概念不存在")
        for j, obj in enumerate(cm.object_mappings):
            p = f"{prefix}.object_mappings[{j}]"
            path = [r.relationship for r in obj.referent_mappings]
            if obj.expression and len(concept.identify_by) == 1 and not path:
                path = concept.identify_by
            elif path != concept.identify_by or bool(path) == bool(obj.expression):
                raise Invalid(p, "须按标识关系顺序完整映射")
            expressions = tuple(r.expression for r in obj.referent_mappings) or (obj.expression,)
            if (
                set(expressions) - fields
                or len({s.split(".")[0] for s in expressions}) != 1
                or len(set(expressions)) != len(expressions)
            ):
                raise Invalid(p + ".expression", "目标模型中不存在该逻辑字段或标识字段冲突")
            key = concept.annotations.semantica.ref, expressions
            if key in targets:
                raise Invalid(p, "标准映射歧义")
            targets[key] = path
    root = doc.nonportable_extensions[0].data
    for i, binding in enumerate(root.bindings):
        p = f"nonportable_extensions[0].data.bindings[{i}]"
        unique(refs, binding.ref, p + ".ref")
        ds = binding.fields[0].split(".")[0]
        unique(bound, (b, ds, binding.concept_ref, binding.role_alias), p + ".concept_ref")
        key = binding.concept_ref, tuple(binding.fields)
        if key not in targets:
            raise Invalid(p + ".fields[0]", "概念或有序字段与标准映射冲突")
        path = targets.pop(key)
        if binding.relationship_path and binding.relationship_path != path:
            raise Invalid(p + ".relationship_path", "标识关系路径不匹配")
        keys = [s.split(".")[1] for s in binding.fields]
        if (len(keys) > 1 or binding.composite_keys) and (
            not path or keys != binding.composite_keys
        ):
            raise Invalid(p + ".composite_keys", "复合键顺序或字段不匹配")
        if binding.filter_predicate:
            predicate(binding.filter_predicate, datasets[ds], p + ".filter_predicate")
    if targets or not (root.bindings or root.segments):
        raise Invalid("nonportable_extensions[0].data.bindings", "缺少绑定或切片")
    for i, segment in enumerate(root.segments):
        p = f"nonportable_extensions[0].data.segments[{i}]"
        unique(refs, segment.ref, p + ".ref")
        if segment.dataset not in datasets:
            raise Invalid(p + ".dataset", "切片数据集不存在")
        predicate(segment.filter_predicate, datasets[segment.dataset], p + ".filter_predicate")


def _check_members(docs, refs):
    graph = {}
    locations = {}
    for path, doc in docs.items():
        root = ontology_data(doc)
        for i, entry in enumerate(root.get("rules", [])):
            field = f"annotations.semantica.rules[{i}]"
            concepts = entry["concept_refs"]
            if set(concepts) - refs or len(set(concepts)) != len(concepts):
                yield path, field, "规则概念引用缺失或重复"
            if (entry.get("effective_from") or "") > (entry.get("effective_to") or "9999-12-31"):
                yield path, field, "规则有效期倒置"
        for i, entry in enumerate(root.get("pending_metrics", [])):
            field = f"annotations.semantica.pending_metrics[{i}].depends_on_metrics"
            deps = entry.get("depends_on_metrics", [])
            if set(deps) - refs or len(set(deps)) != len(deps):
                yield path, field, "指标依赖缺失或重复"
            graph[entry["ref"]] = deps
            locations[entry["ref"]] = path, field
        for i, entry in enumerate(root.get("scenarios", [])):
            field = f"annotations.semantica.scenarios[{i}]"
            members = set()
            names = set()
            for j, group in enumerate(entry["metric_groups"]):
                metrics = group["metrics"]
                if (
                    group["name"] in names
                    or set(metrics) - refs
                    or len(set(metrics)) != len(metrics)
                ):
                    yield path, f"{field}.metric_groups[{j}]", "分组重复或指标缺失、重复"
                names.add(group["name"])
                members.update(metrics)
            for key, allowed in [("concept_refs", refs), ("overview_metrics", members)]:
                values = entry.get(key, [])
                if set(values) - allowed or len(values) != len(set(values)):
                    yield path, field + "." + key, "引用缺失、重复或不属于场景分组"
    try:
        TopologicalSorter(graph).prepare()
    except CycleError as exc:
        path, field = locations[exc.args[1][0]]
        yield path, field, "待绑定指标依赖成环"


def validate_tree(docs, project_type, *, pending_expansions=None):
    """Yield (file, field, reason). No path resolution based on user input."""
    for path, raw in docs.items():
        try:
            if path.startswith("knowledge/"):
                if raw != parse_topic(path, raw.get("markdown")):
                    raise Invalid("$", "专题内容与解析结果不一致")
                continue
            preflight(raw)
        except Invalid as exc:
            yield path, exc.path, str(exc)
            return
    indexes = {k: {} for k in TYPES}
    mappings = []
    refs, pairs, bound = set(), set(), set()
    for path, raw in docs.items():
        layer = LAYERS[path.split("/")[0]]
        try:
            if project_type != "warehouse" and layer not in {"ontology", "knowledge"}:
                raise Invalid("file_path", "纯知识项目不支持数仓模型")
            if layer == "knowledge":
                continue
            doc = TYPES[layer].model_validate(raw)
            error = next(validators()[layer].iter_errors(raw), None)
            if error:
                raise Invalid(location(error.absolute_path), error.message)
            if doc.name in indexes[layer]:
                raise Invalid("name", "项目内文档名称重复")
            indexes[layer][doc.name] = doc
            index_document(doc, refs)
            if isinstance(doc, Mapping):
                mappings.append((path, doc))
        except ValidationError as exc:
            for error in exc.errors(include_input=False):
                yield path, location(error["loc"]), error["msg"]
            return
        except Invalid as exc:
            yield path, exc.path, str(exc)
            return
    for path, doc in mappings:
        try:
            check_mapping(doc, indexes["ontology"], indexes["semantic"], pairs, refs, bound)
        except Invalid as exc:
            yield path, exc.path, str(exc)
            return
    from .mapping_types import build_assets
    from .scoped import check_dimensions, check_expansion

    yield from _check_members(docs, refs)
    items = build_assets(docs, include_yaml=False)
    for item in items.values():
        replacement = item.payload.get("deprecated", {}).get("replacement_ref")
        if replacement:
            target = items.get(replacement)
            if not target or target.kind != "metric" or "deprecated" in target.payload:
                yield (
                    item.file_path,
                    "deprecated.replacement_ref",
                    f"{item.ref} 必须指定仍有效的替代指标",
                )
        topics = [entry["ref"] for entry in item.payload.get("knowledge_refs", [])]
        if len(topics) != len(set(topics)) or set(topics) - items.keys():
            yield item.file_path, "knowledge_refs", f"{item.ref} 引用的专题不存在或重复"
    for errors in (check_expansion(items, pending_expansions), check_dimensions(items)):
        for ref, reason in errors:
            path = items[ref].file_path
            yield path, "metrics", f"{ref} · {reason}"
            return
