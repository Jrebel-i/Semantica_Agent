"""Pinned, offline Ossie admission for a complete project tree."""

import hashlib
import json
import math
import re
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import unquote

import sqlglot
from jsonschema import Draft202012Validator
from pydantic import BaseModel, ConfigDict, Field, StrictInt, ValidationError
from referencing import Registry, Resource
from sqlglot import exp

from semantica_agent._vendor.ossie.validation.validate import BUILT_IN_CONCEPTS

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
LAYERS = {"ontology": "ontology", "semantic_models": "semantic", "mappings": "mapping"}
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


class ConceptData(Versioned):
    ref: ConceptRef
    display_name: Label


class MetricData(Versioned):
    ref: Annotated[str, Field(pattern=r"^metric:[a-z][a-z0-9_]*__[a-z][a-z0-9_]*$", max_length=160)]


class Binding(Closed):
    ref: Annotated[
        str, Field(pattern=r"^binding:[a-z][a-z0-9_]*__[a-z][a-z0-9_]*$", max_length=160)
    ]
    concept_ref: ConceptRef
    fields: list[str] = Field(min_length=1, max_length=1)


class MappingData(Versioned):
    bindings: list[Binding] = Field(min_length=1)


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


class Concept(Closed):
    concept: Name
    type: Literal["ValueType"]
    extends: Single[Literal["String"]]
    description: Text
    annotations: Annotations[ConceptData]


class Ontology(Document):
    annotations: Annotations[Versioned] | None = None
    ontology: list[Concept] = Field(min_length=1)


class Expression(Closed):
    sql: Text


class LogicalField(Closed):
    name: Name
    expression: Expression
    description: Text | None = None
    display_name: Label | None = None


class AiContext(Closed):
    synonyms: list[Label] | None = None
    examples: list[Text] | None = None
    instructions: Text | None = None


class Metric(LogicalField):
    ai_context: AiContext | None = None
    nonportable_extensions: Single[Extension[MetricData]]


class Dataset(Closed):
    name: Name
    source: Annotated[str, Field(pattern=r"^[a-zA-Z_]\w*\.[a-zA-Z_]\w*\.[a-zA-Z_]\w*$")]
    fields: list[LogicalField] = Field(min_length=1)
    metrics: list[Metric] = Field(min_length=1)


class Model(Document):
    datasets: Single[Dataset]
    nonportable_extensions: Single[Extension[Versioned]] | None = None


class Reference(Closed):
    name: Name


class ObjectMapping(Closed):
    expression: str


class ConceptMapping(Closed):
    concept: Name
    object_mappings: Single[ObjectMapping]


class Mapping(Document):
    ontology_ref: Reference
    semantic_model_ref: Reference
    concept_mappings: list[ConceptMapping] = Field(min_length=1)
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


def check_expression(item, path, fields=None):
    sql = item.expression.sql.strip()
    metric = fields is not None
    pattern = r"(?i:SUM)\s*\(\s*([A-Za-z_]\w*)\s*\)" if metric else r"([A-Za-z_]\w*)"
    match = re.fullmatch(pattern, sql)
    if not match:
        raise Invalid(path, "只支持 SUM(逻辑字段)" if metric else "只支持物理列名")
    try:
        for dialect in ("doris", "presto"):
            node = sqlglot.parse_one(sql, read=dialect)
            if metric:
                if not isinstance(node, exp.Sum):
                    raise Invalid(path, "只支持 SUM(逻辑字段)")
                node = node.this
            if not isinstance(node, exp.Column) or node.name != match[1]:
                raise Invalid(path, "表达式不是单列引用")
    except sqlglot.errors.SqlglotError as exc:
        raise Invalid(path, "无法解析标准 SQL") from exc
    if metric and match[1] not in fields:
        raise Invalid(path, "指标只能引用本数据集的逻辑字段")


def unique(keys, key, path):
    if key in keys:
        raise Invalid(path, f"重复定义 {key}")
    keys.add(key)


_IDENT = r"[a-z_][a-z0-9_]*"
_PHYSICAL_OR_FORMULA = re.compile(
    rf"(?<![a-z0-9_])(?:{_IDENT}\.{_IDENT}\.{_IDENT}|"
    r"(?:SUM|COUNT|AVG|MIN|MAX|AGG)(?u:\s*)\(|SELECT(?![a-z0-9_]))",
    re.I | re.ASCII,
)
# Additional SQL type names reserved by the warehouse subset.
_RESERVED = BUILT_IN_CONCEPTS | {"Timestamp", "Double", "Binary", "Time"}


def _check_business_text(path, value):
    if _PHYSICAL_OR_FORMULA.search(value):
        raise Invalid(path, "本体禁止物理表或公式")


def index_document(doc, refs):
    if isinstance(doc, Ontology):
        _check_business_text("description", doc.description or "")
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
    if isinstance(doc, Model):
        ds = doc.datasets[0]
        names = set()
        for i, field in enumerate(ds.fields):
            prefix = f"datasets[0].fields[{i}]"
            unique(names, field.name.casefold(), prefix + ".name")
            check_expression(field, prefix + ".expression.sql")
        fields = {f.name for f in ds.fields}
        for i, metric in enumerate(ds.metrics):
            prefix = f"datasets[0].metrics[{i}]"
            unique(names, metric.name.casefold(), prefix + ".name")
            unique(
                refs,
                metric.nonportable_extensions[0].data.ref,
                prefix + ".nonportable_extensions[0].data.ref",
            )
            check_expression(metric, prefix + ".expression.sql", fields)


def check_mapping(doc, ontologies, models, pairs, refs, bound):
    a, b = doc.ontology_ref.name, doc.semantic_model_ref.name
    if a not in ontologies:
        raise Invalid("ontology_ref.name", "引用的本体不存在")
    if b not in models:
        raise Invalid("semantic_model_ref.name", "引用的语义模型不存在")
    unique(pairs, (a, b), "semantic_model_ref.name")
    concepts = {c.concept: c.annotations.semantica.ref for c in ontologies[a].ontology}
    ds = models[b].datasets[0]
    fields = {ds.name + "." + f.name for f in ds.fields}
    targets = {}
    for i, cm in enumerate(doc.concept_mappings):
        prefix = f"concept_mappings[{i}]"
        ref = concepts.get(cm.concept)
        if not ref or ref in targets:
            raise Invalid(prefix + ".concept", "概念不存在或重复映射")
        expression = cm.object_mappings[0].expression
        if expression not in fields:
            raise Invalid(prefix + ".object_mappings[0].expression", "目标模型中不存在该逻辑字段")
        targets[ref] = expression
    for i, binding in enumerate(doc.nonportable_extensions[0].data.bindings):
        prefix = f"nonportable_extensions[0].data.bindings[{i}]"
        unique(refs, binding.ref, prefix + ".ref")
        unique(bound, binding.concept_ref, prefix + ".concept_ref")
        if binding.concept_ref not in targets:
            raise Invalid(prefix + ".concept_ref", "未找到本体内的标准映射")
        if binding.fields[0] != targets.pop(binding.concept_ref):
            raise Invalid(prefix + ".fields[0]", "字段不存在或与标准映射冲突")
    if targets:
        raise Invalid("nonportable_extensions[0].data.bindings", "标准映射缺少绑定")


def validate_tree(docs, project_type):
    """Yield (file, field, reason). No path resolution based on user input."""
    for path, raw in docs.items():
        try:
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
            if project_type != "warehouse" and layer != "ontology":
                raise Invalid("file_path", "纯知识项目不支持数仓模型")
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
