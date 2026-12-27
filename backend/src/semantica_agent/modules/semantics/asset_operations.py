"""Closed operations over native Ossie documents. No raw YAML enters this interface."""

from dataclasses import dataclass, field
from typing import Annotated, Any, ClassVar, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from semantica_agent.core.errors import AppError

from . import native as n
from .candidate_tree import (
    CandidateTree,
    checked_path,
    new_mapping_doc,
    new_ontology_doc,
    new_semantic_model_doc,
)
from .native import (
    AiContext,
    ConceptRef,
    Expression,
    KnowledgeRef,
    Label,
    MetricRef,
    Name,
    Text,
    Variant,
)
from .promotions import dependencies_match

Column = Annotated[str, Field(pattern=r"^[A-Za-z_]\w*$")]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class ClosedOpBase(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _File(ClosedOpBase):
    directory: ClassVar[str]
    file_path: str


class _Ontology(_File):
    directory = "ontology"


class _Model(_File):
    directory = "semantic_models"


class _Upsert(ClosedOpBase):
    mode: Literal["create", "update", "upsert"] = "upsert"


class AddConcept(_Ontology):
    op: Literal["add_concept"] = "add_concept"
    create_file: bool = False
    ontology_name: Name | None = None
    ontology_description: Text | None = None
    ref: ConceptRef
    concept: Name
    type: Literal["EntityType", "ValueType"]
    display_name: Label
    description: Text
    extends: (
        n.Single[Literal["String", "Integer", "Decimal", "Date", "Timestamp", "Boolean"]] | None
    ) = None
    identify_by: list[Name] = []
    relationships: list[n.Relation] = []
    knowledge_refs: list[KnowledgeRef] = []


class ReviseConcept(_Ontology):
    op: Literal["revise_concept"] = "revise_concept"
    ref: ConceptRef
    display_name: Label | None = None
    description: Text | None = None
    identify_by: list[Name] | None = None
    relationships: list[n.Relation] | None = None
    knowledge_refs: list[KnowledgeRef] | None = None

    @model_validator(mode="after")
    def require_change(self) -> Self:
        if not self.model_dump(exclude={"op", "file_path", "ref"}, exclude_none=True):
            raise ValueError("概念修订至少提供一项变更")
        return self


class UpsertBusinessRule(_Ontology, _Upsert, n.BusinessRule):
    op: Literal["upsert_business_rule"] = "upsert_business_rule"


class UpdateScenarioMembers(_Ontology, _Upsert):
    op: Literal["update_scenario_members"] = "update_scenario_members"
    ref: str = Field(pattern=r"^scenario:[a-z][a-z0-9_]*__[a-z][a-z0-9_]*$", max_length=160)
    display_name: Label | None = None
    description: Text | None = None
    concept_refs: list[ConceptRef] | None = None
    metric_groups: list[n.MetricGroup] | None = Field(None, min_length=1)
    overview_metrics: list[MetricRef] | None = None
    ai_context: AiContext | None = None
    knowledge_refs: list[KnowledgeRef] | None = None


class DeclarePendingMetric(_Ontology, _Upsert, n.PendingMetric):
    op: Literal["declare_pending_metric"] = "declare_pending_metric"


class EnsureDataset(_Model):
    op: Literal["ensure_dataset"] = "ensure_dataset"
    create_file: bool = False
    model_name: Name | None = None
    model_description: Text | None = None
    dataset_name: Name
    source: str = Field(pattern=r"^[a-zA-Z_]\w*\.[a-zA-Z_]\w*\.[a-zA-Z_]\w*$")
    fields: list[n.LogicalField] = []
    grain: list[Name] | None = Field(None, min_length=1)


class EnsureLogicalField(_Model):
    op: Literal["ensure_logical_field"] = "ensure_logical_field"
    dataset_name: Name
    field_name: Name
    column: Column
    display_name: Label | None = None
    description: Text | None = None
    nonportable_dialects: list[n.Dialect] | None = None


class _Metric(_Model, _Upsert):
    ref: MetricRef
    name: Name | None = None
    expression: Expression | None = None
    display_name: Label | None = None
    description: Text | None = None
    ai_context: AiContext | None = None
    supported_dimensions: list[ConceptRef] | None = None
    unsupported_dimensions: list[ConceptRef] | None = None
    dimension_roles: dict[ConceptRef, Name] | None = None
    unit: Label | None = None
    knowledge_refs: list[KnowledgeRef] | None = None


class ReviseMetric(_Metric):
    op: Literal["revise_metric"] = "revise_metric"
    dataset_name: Name
    required_filters: list[Text] | None = None
    metric_variants: list[Variant] | None = None


class DefineDerivedMetric(_Metric):
    op: Literal["define_derived_metric"] = "define_derived_metric"
    depends_on_metrics: list[MetricRef] | None = None


class PartitionAlignment(ClosedOpBase):
    model_config = ConfigDict(extra="forbid", strict=True, serialize_by_alias=True)
    left: Name = Field(alias="from", serialization_alias="from")
    to: Name


class DeclareRelationship(_Model, _Upsert):
    op: Literal["declare_relationship"] = "declare_relationship"
    ref: str = Field(pattern=r"^join:[a-z][a-z0-9_]*__[a-z][a-z0-9_]*$", max_length=160)
    name: Name
    from_dataset: Name
    to_dataset: Name
    from_columns: list[Name] = Field(min_length=1)
    to_columns: list[Name] = Field(min_length=1)
    cardinality: Literal["OneToOne", "ManyToOne", "OneToMany"] = "ManyToOne"
    is_default_join: bool = False
    partition_alignment: PartitionAlignment | None = None
    quality_report_sha256: Digest | None = None


class _Mapping(_File, _Upsert):
    directory = "mappings"
    create_file: bool = False
    mapping_name: Name | None = None
    ontology_name: Name | None = None
    semantic_model_name: Name | None = None
    dataset_name: Name


class BindConcept(_Mapping, n.Binding):
    op: Literal["bind_concept"] = "bind_concept"
    fields: list[Name] = Field(min_length=1)


class RemapPhysicalField(_Model):
    op: Literal["remap_physical_field"] = "remap_physical_field"
    dataset_name: Name
    field_name: Name
    new_column: Column
    expected_old_column: Column | None = None


class UpsertSegment(_Mapping):
    op: Literal["upsert_segment"] = "upsert_segment"
    ref: str = Field(pattern=r"^segment:[a-z][a-z0-9_]*__[a-z][a-z0-9_]*$", max_length=160)
    display_name: Label
    filter_predicate: Text


class ReplaceTopicParagraph(_File):
    directory = "knowledge"
    op: Literal["replace_topic_paragraph"] = "replace_topic_paragraph"
    mode: Literal["replace_section", "create_topic", "append_section"] = "replace_section"
    section_anchor: str | None = Field(None, pattern=r"^p[1-9][0-9]*$")
    expected_section_sha256: Digest | None = None
    expected_file_sha256: Digest | None = None
    new_content: Text
    heading: Label | None = Field(None, pattern=r"^[^\r\n]+$")

    @model_validator(mode="after")
    def check_mode(self) -> Self:
        if self.mode == "replace_section":
            if not self.section_anchor or not self.expected_section_sha256:
                raise ValueError("替换须提供段落锚点和摘要")
        elif self.section_anchor or self.expected_section_sha256:
            raise ValueError("仅替换模式允许指定段落")
        if (
            self.heading
            and self.mode != "append_section"
            or self.expected_file_sha256
            and self.mode == "create_topic"
        ):
            raise ValueError("专题参数与模式不符")
        return self


class AttachKnowledgeReference(_File):
    directory = ""
    op: Literal["attach_knowledge_reference"] = "attach_knowledge_reference"
    target_ref: str = Field(
        pattern=r"^(concept|scenario|pending_metric|metric):[a-z][a-z0-9_]*__[a-z][a-z0-9_]*$",
        max_length=168,
    )
    knowledge_ref: KnowledgeRef
    action: Literal["attach", "detach"] = "attach"


class EquivalenceCheck(ClosedOpBase):
    status: Literal["verified", "unverified", "not_applicable"]
    note: Text | None = None


class PromotionEquivalenceChecks(ClosedOpBase):
    formula: EquivalenceCheck
    unit: EquivalenceCheck
    scope: EquivalenceCheck
    effective_window: EquivalenceCheck
    required_filters: EquivalenceCheck
    exceptions: EquivalenceCheck
    dependencies: EquivalenceCheck
    null_rounding: EquivalenceCheck


class PromotePendingMetric(ClosedOpBase):
    op: Literal["promote_pending_metric"] = "promote_pending_metric"
    ontology_file_path: str
    semantic_model_file_path: str
    ref: MetricRef
    target_scope: Literal["dataset", "derived"]
    dataset_name: Name | None = None
    metric_name: Name
    expression: Expression
    display_name: Label | None = None
    description: Text | None = None
    ai_context: AiContext | None = None
    required_filters: list[Text] = []
    supported_dimensions: list[ConceptRef] = []
    unsupported_dimensions: list[ConceptRef] = []
    dimension_roles: dict[ConceptRef, Name] = {}
    metric_variants: list[Variant] = []
    unit: Label | None = None
    depends_on_metrics: list[MetricRef] = []
    knowledge_refs: list[KnowledgeRef] | None = None
    equivalence_checks: PromotionEquivalenceChecks | None = None

    @model_validator(mode="after")
    def check_scope(self) -> Self:
        dataset = self.target_scope == "dataset"
        forbidden = (
            self.depends_on_metrics if dataset else self.required_filters or self.metric_variants
        )
        if dataset != bool(self.dataset_name) or forbidden:
            raise ValueError("指标作用域与数据集、过滤、变体或依赖不匹配")
        return self


AssetOperation = Annotated[
    AddConcept
    | ReviseConcept
    | UpsertBusinessRule
    | UpdateScenarioMembers
    | DeclarePendingMetric
    | EnsureDataset
    | EnsureLogicalField
    | ReviseMetric
    | DefineDerivedMetric
    | DeclareRelationship
    | BindConcept
    | RemapPhysicalField
    | UpsertSegment
    | ReplaceTopicParagraph
    | AttachKnowledgeReference
    | PromotePendingMetric,
    Field(discriminator="op"),
]


class PatchIntent(ClosedOpBase):
    intent_version: Literal[1] = 1
    operations: list[AssetOperation] = Field(min_length=1)
    authorized_targets: list[str] | None = None
    rationale: str | None = Field(None, max_length=2000)


@dataclass(frozen=True)
class OperationEffect:
    touched_paths: frozenset[str]
    written_refs: frozenset[str]
    read_refs: frozenset[str]
    promotion_checks: dict[str, dict[str, Any]] = field(default_factory=dict)


def operation_paths(op: AssetOperation) -> tuple[str, ...]:
    if isinstance(op, PromotePendingMetric):
        pairs = [
            (op.ontology_file_path, "ontology"),
            (op.semantic_model_file_path, "semantic_models"),
        ]
    else:
        directory = op.directory
        if isinstance(op, AttachKnowledgeReference):
            directory = (
                "semantic_models"
                if op.target_ref.startswith("metric:")
                and op.file_path.startswith("semantic_models/")
                else "ontology"
            )
        pairs = [(op.file_path, directory)]
    for path, folder in pairs:
        if not checked_path(path).startswith(folder + "/"):
            raise AppError.invalid("SEMANTIC_INVALID_PATH", path)
    return tuple(path for path, _ in pairs)


def _find(rows, key, value):
    return next((row for row in rows if row.get(key) == value), None)


def _required(row, ref):
    if row is None:
        raise AppError.invalid("SEMANTIC_ASSET_NOT_FOUND", ref)
    return row


def _mode(old, mode, ref):
    if old is not None and mode == "create":
        raise AppError.invalid("SEMANTIC_ASSET_ALREADY_EXISTS", ref)
    if mode == "update":
        _required(old, ref)


def _store(rows, old, new):
    if old is None:
        rows.append(new)
    else:
        rows[rows.index(old)] = new


def _dump(op, keys):
    return op.model_dump(include=set(keys), exclude_none=True, by_alias=True)


def _ext(row):
    return row["nonportable_extensions"][0]["data"]


def _extensions(data):
    return [dict(vendor_name="SEMANTICA", data=dict(schema_version=1, **data))]


def _open(tree, op):
    if not getattr(op, "create_file", False):
        return tree.mutate_doc(op.file_path)
    if isinstance(op, AddConcept) and op.ontology_name:
        doc = new_ontology_doc(op.ontology_name, description=op.ontology_description)
    elif isinstance(op, EnsureDataset) and op.model_name:
        doc = new_semantic_model_doc(op.model_name, description=op.model_description)
    elif (
        isinstance(op, _Mapping) and op.mapping_name and op.ontology_name and op.semantic_model_name
    ):
        doc = new_mapping_doc(
            op.mapping_name,
            ontology_name=op.ontology_name,
            semantic_model_name=op.semantic_model_name,
        )
    else:
        raise AppError.invalid("PATCH_MISSING_DOCUMENT_NAME", "新建文件须明确名称和引用")
    return tree.create_doc(op.file_path, doc)


def _concept(doc, ref):
    return _required(
        next((c for c in doc["ontology"] if n.ontology_data(c)["ref"] == ref), None), ref
    )


def _ontology(doc, op):
    if isinstance(op, (AddConcept, ReviseConcept)):
        values = _dump(op, n.Concept.model_fields)
        data = _dump(op, n.ConceptData.model_fields)
        if isinstance(op, AddConcept):
            for c in doc["ontology"]:
                if c["concept"] == op.concept or n.ontology_data(c)["ref"] == op.ref:
                    raise AppError.invalid("SEMANTIC_ASSET_ALREADY_EXISTS", op.ref)
            values["annotations"] = {"semantica": dict(schema_version=1, **data)}
            doc["ontology"].append(values)
        else:
            c = _concept(doc, op.ref)
            c.update(values)
            n.ontology_data(c).update(data)
        return
    key, schema = {
        UpsertBusinessRule: ("rules", n.BusinessRule),
        DeclarePendingMetric: ("pending_metrics", n.PendingMetric),
        UpdateScenarioMembers: ("scenarios", n.Scenario),
    }[type(op)]
    ann = doc.get("annotations")
    if ann is None:
        ann = {}
        doc["annotations"] = ann
    root = ann.get("semantica")
    if root is None:
        root = {"schema_version": 1}
        ann["semantica"] = root
    rows = root.setdefault(key, [])
    old = _find(rows, "ref", op.ref)
    _mode(old, op.mode, op.ref)
    values = _dump(op, schema.model_fields)
    if old and isinstance(op, UpdateScenarioMembers):
        values = old | values
    schema.model_validate(values)
    _store(rows, old, values)


def _dataset(doc, name):
    return _required(_find(doc["datasets"], "name", name), name)


def _ensure_dataset(doc, op):
    ds = _find(doc["datasets"], "name", op.dataset_name)
    prefix = f"{doc['name']}.{op.dataset_name}"
    writes = set()
    if ds is None:
        if not op.fields:
            raise AppError.invalid("PATCH_MISSING_FIELDS", "新数据集至少需要一个字段")
        ds = dict(name=op.dataset_name, source=op.source, fields=[])
        doc["datasets"].append(ds)
        writes.add("dataset:" + prefix)
    elif ds["source"] != op.source:
        raise AppError.invalid("DATASET_SOURCE_MISMATCH", op.dataset_name)
    if op.grain is not None:
        ds["nonportable_extensions"] = _extensions({"grain": list(op.grain)})
        writes.add("dataset:" + prefix)
    for item in op.fields:
        old = _find(ds["fields"], "name", item.name)
        if old is None:
            value = item.model_dump(exclude_none=True, exclude_unset=True)
            if not item.expression.nonportable_dialects:
                value["expression"].pop("nonportable_dialects", None)
            ds["fields"].append(value)
            writes.add(f"field:{prefix}.{item.name}")
        elif old["expression"]["sql"].strip() != item.expression.sql.strip():
            raise AppError.invalid("REMAP_REQUIRED", "请用 RemapPhysicalField 显式改列")
    return writes or {"dataset:" + prefix}


def _field(doc, op):
    fields = _dataset(doc, op.dataset_name)["fields"]
    old = _find(fields, "name", op.field_name)
    if isinstance(op, RemapPhysicalField):
        expression = _required(old, op.field_name)["expression"]
        column = expression["sql"].strip()
        if op.expected_old_column is not None and column != op.expected_old_column:
            raise AppError.conflict("PHYSICAL_COLUMN_DRIFT", op.field_name)
        if column == op.new_column:
            raise AppError.invalid("PATCH_NO_CHANGE", op.field_name)
        expression["sql"] = op.new_column
    else:
        if old is None:
            old = dict(name=op.field_name, expression={"sql": op.column})
            fields.append(old)
        if old["expression"]["sql"].strip() != op.column:
            raise AppError.invalid("REMAP_REQUIRED", "请用 RemapPhysicalField 显式改列")
        old.update(_dump(op, ["description", "display_name"]))
        if op.nonportable_dialects is not None:
            if op.nonportable_dialects:
                old["expression"].update(_dump(op, ["nonportable_dialects"]))
            else:
                old["expression"].pop("nonportable_dialects", None)
    return {f"field:{doc['name']}.{op.dataset_name}.{op.field_name}"}


def _metric(doc, op):
    parent = _dataset(doc, op.dataset_name) if isinstance(op, ReviseMetric) else doc
    rows = parent.get("metrics", [])
    old = next((m for m in rows if _ext(m)["ref"] == op.ref), None)
    _mode(old, op.mode, op.ref)
    values = _dump(op, n.Metric.model_fields)
    if op.expression and not op.expression.nonportable_dialects:
        values["expression"].pop("nonportable_dialects", None)
    data = _dump(op, n.MetricData.model_fields)
    if old is None:
        if not op.name or not op.expression:
            raise AppError.invalid("PATCH_MISSING_METRIC_FIELDS", "新指标须有名称和表达式")
        if any(m["name"].casefold() == op.name.casefold() for m in rows) or any(
            _ext(m)["ref"] == op.ref
            for scope in [doc, *doc["datasets"]]
            for m in scope.get("metrics", [])
        ):
            raise AppError.invalid("SEMANTIC_ASSET_ALREADY_EXISTS", op.ref)
        parent.setdefault("metrics", []).append(
            dict(values, nonportable_extensions=_extensions(data))
        )
    else:
        old.update(values)
        _ext(old).update(data)


def _promote(tree, op):
    ontology = tree.read_doc(op.ontology_file_path)
    rows = n.ontology_data(ontology).get("pending_metrics", [])
    current = _find(rows, "ref", op.ref)
    if current is None:
        raise AppError.invalid("PENDING_METRIC_NOT_FOUND", op.ref)
    pending = tree.original_pending(op.ontology_file_path, op.ref)
    if current != pending:
        raise AppError.conflict("PROMOTION_MUTATED_PENDING", op.ref)
    cls = ReviseMetric if op.target_scope == "dataset" else DefineDerivedMetric
    values = _dump(op, cls.model_fields.keys() - {"op"})
    for key in ("unit", "display_name", "knowledge_refs"):
        if key in pending:
            values.setdefault(key, pending[key])
    metric = cls(
        **values, file_path=op.semantic_model_file_path, mode="create", name=op.metric_name
    )
    if not dependencies_match(pending, _dump(metric, n.MetricData.model_fields)):
        raise AppError.conflict("METRIC_DEPENDENCY_CHANGED", f"{op.ref} 转正须保留已审业务依赖")
    _metric(tree.mutate_doc(metric.file_path), metric)
    n.ontology_data(tree.mutate_doc(op.ontology_file_path))["pending_metrics"].remove(pending)
    checks = (
        {op.ref: op.equivalence_checks.model_dump(exclude_none=True)}
        if op.equivalence_checks
        else {}
    )
    return checks


def _join(doc, op):
    rows = doc.setdefault("relationships", [])
    old = next((r for r in rows if _ext(r)["ref"] == op.ref), None)
    _mode(old, op.mode, op.ref)
    values = _dump(op, n.Join.model_fields)
    values.update(
        {"from": op.from_dataset, "to": op.to_dataset},
        nonportable_extensions=_extensions(_dump(op, n.JoinData.model_fields)),
    )
    _store(rows, old, values)


def _replace_mapping(groups, old_name, old_fields, name, target):
    if old_name:
        for group in list(groups):
            if group["concept"] != old_name:
                continue
            objects = group["object_mappings"]
            for obj in objects:
                fields = [r["expression"] for r in obj.get("referent_mappings", [])] or [
                    obj.get("expression")
                ]
                if fields != old_fields:
                    continue
                if old_name == name:
                    _store(objects, obj, target)
                    return
                objects.remove(obj)
                if not objects:
                    groups.remove(group)
                break
            else:
                continue
            break
        else:
            raise AppError.conflict("BINDING_MAPPING_DRIFT", old_name)
    group = _find(groups, "concept", name)
    if group is None:
        groups.append(dict(concept=name, object_mappings=[target]))
    else:
        group["object_mappings"].append(target)


def _mapping(tree, doc, op):
    segment = isinstance(op, UpsertSegment)
    rows = _ext(doc).setdefault("segments" if segment else "bindings", [])
    old = _find(rows, "ref", op.ref)
    _mode(old, op.mode, op.ref)
    if segment:
        values = dict(_dump(op, n.Segment.model_fields), dataset=op.dataset_name)
    else:
        ontology = tree.find_ontology_by_name(doc["ontology_ref"]["name"])
        concept = _concept(_required(ontology, doc["ontology_ref"]["name"]), op.concept_ref)
        values = _dump(op, n.Binding.model_fields)
        fields = values["fields"] = [f"{op.dataset_name}.{key}" for key in op.fields]
        if len(fields) == 1:
            target = {"expression": fields[0]}
        else:
            keys = concept.get("identify_by", [])
            if len(keys) != len(fields):
                raise AppError.invalid("BINDING_KEY_MISMATCH", op.ref)
            target = dict(
                referent_mappings=[
                    dict(relationship=k, expression=v) for k, v in zip(keys, fields, strict=True)
                ]
            )
        _replace_mapping(
            doc["concept_mappings"],
            _concept(ontology, old["concept_ref"])["concept"] if old else None,
            old["fields"] if old else None,
            concept["concept"],
            target,
        )
    _store(rows, old, values)


def _attach(doc, op):
    ref = op.target_ref.replace("pending_metric:", "metric:", 1)
    if ref.startswith("concept:"):
        target = n.ontology_data(_concept(doc, ref))
    elif "ontology" in doc:
        key = "scenarios" if ref.startswith("scenario:") else "pending_metrics"
        target = _find(n.ontology_data(doc).get(key, []), "ref", ref)
    else:
        target = next(
            (
                _ext(m)
                for scope in [doc, *doc["datasets"]]
                for m in scope.get("metrics", [])
                if _ext(m)["ref"] == ref
            ),
            None,
        )
    _required(target, ref)
    rows = target.get("knowledge_refs", [])
    old = _find(rows, "ref", op.knowledge_ref.ref)
    if op.action == "attach":
        _store(target.setdefault("knowledge_refs", []), old, op.knowledge_ref.model_dump())
    elif old:
        rows.remove(old)
    return {ref}


def _topic(tree, op):
    path = op.file_path
    text = op.new_content
    create = op.mode == "create_topic"
    if not create:
        doc = tree.read_doc(path)
        if op.expected_file_sha256 and op.expected_file_sha256 != doc["content_sha256"]:
            raise AppError.conflict("TOPIC_FILE_DRIFT", path)
        raw = doc["markdown"]
        if op.mode == "append_section":
            text = raw + "\n\n" + (f"## {op.heading}\n\n" if op.heading else "") + text
        else:
            section = _find(doc["sections"], "section_anchor", op.section_anchor)
            if not section or section["content_sha256"] != op.expected_section_sha256:
                raise AppError.conflict("TOPIC_SECTION_DRIFT", path)
            if (
                not op.expected_file_sha256
                and sum(s["content_sha256"] == op.expected_section_sha256 for s in doc["sections"])
                > 1
            ):
                raise AppError.conflict(
                    "TOPIC_AMBIGUOUS_SECTION", "存在重复正文段落，请提供 expected_file_sha256"
                )
            lines = raw.split("\n")
            end = section["end_line"]
            suffix = "\r" if lines[end - 1].endswith("\r") else ""
            lines[section["start_line"] - 1 : end] = [text + suffix]
            text = "\n".join(lines)
    return {tree.set_topic_markdown(path, text, create=create)["ref"]}


def _reads(op):
    refs = set()
    for key in (
        "concept_refs",
        "overview_metrics",
        "depends_on_metrics",
        "supported_dimensions",
        "unsupported_dimensions",
    ):
        refs.update(getattr(op, key, None) or [])
    for group in getattr(op, "metric_groups", None) or []:
        refs.update(group.metrics)
    refs.update(k.ref for k in getattr(op, "knowledge_refs", None) or [])
    if isinstance(op, BindConcept):
        refs.add(op.concept_ref)
    if isinstance(op, AttachKnowledgeReference):
        refs.add(op.knowledge_ref.ref)
    return frozenset(refs)


def apply_operation(tree: CandidateTree, op: AssetOperation) -> OperationEffect:
    paths = operation_paths(op)
    with tree.atomic_operation(paths):
        return _apply(tree, op, paths)


def _apply(tree, op, paths):
    checks = {}
    writes = {op.ref} if hasattr(op, "ref") else set()
    try:
        if isinstance(op, PromotePendingMetric):
            checks = _promote(tree, op)
        elif isinstance(op, ReplaceTopicParagraph):
            writes = _topic(tree, op)
        else:
            doc = _open(tree, op)
            if isinstance(op, _Ontology):
                _ontology(doc, op)
            elif isinstance(op, EnsureDataset):
                writes = _ensure_dataset(doc, op)
            elif isinstance(op, (EnsureLogicalField, RemapPhysicalField)):
                writes = _field(doc, op)
            elif isinstance(op, _Metric):
                _metric(doc, op)
            elif isinstance(op, DeclareRelationship):
                _join(doc, op)
            elif isinstance(op, _Mapping):
                _mapping(tree, doc, op)
                if op.create_file:
                    writes.add(f"mapping:{op.ontology_name}.{op.semantic_model_name}")
            elif isinstance(op, AttachKnowledgeReference):
                writes = _attach(doc, op)
    except ValidationError as exc:
        raise AppError.invalid("PATCH_INVALID_ASSET", str(exc)) from exc
    return OperationEffect(frozenset(paths), frozenset(writes), _reads(op), checks)
