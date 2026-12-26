from dataclasses import dataclass
from typing import Annotated, Literal, Self, get_args

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, model_validator

Verdict = Literal["PASS", "FAIL_REPAIRABLE", "FAIL_BLOCKING", "INCOMPLETE"]
DefectSeverity = Literal["SUBSTANTIVE", "ADVISORY"]
SubstantiveDefectCode = Literal[
    "MISSING_OBLIGATION",
    "UNSUPPORTED_CLAIM",
    "NEGATION_INVERSION",
    "CONDITION_OMISSION",
    "EXCEPTION_OMISSION",
    "TEMPORAL_DRIFT",
    "SCOPE_DRIFT",
    "FORMULA_OR_UNIT_DRIFT",
    "CLASSIFICATION_LOSS",
    "PHYSICAL_LEAK",
    "UNRESOLVED_REFERENCE",
]
AdvisoryDefectCode = Literal[
    "WORDING_VARIATION", "LABEL_VARIATION", "EQUIVALENT_DECOMPOSITION", "REDUNDANT_STATEMENT"
]
DefectCode = SubstantiveDefectCode | AdvisoryDefectCode
ObligationKind = Literal[
    "DEFINITION",
    "CONDITION",
    "EXCEPTION",
    "NEGATION",
    "FORMULA",
    "UNIT",
    "SCOPE",
    "PERIOD",
    "BOUNDARY",
    "FILTER",
    "CLASSIFICATION",
    "REFERENCE",
    "FACT",
]
ObligationPolarity = Literal["REQUIRED", "EXCLUDED", "OPTIONAL", "NEUTRAL"]
RelationKind = Literal[
    "EQUIVALENT",
    "COMPLEMENTARY",
    "DISTINCT_SCOPE",
    "DISTINCT_PERIOD",
    "CONTRADICTORY",
    "INSUFFICIENT_EVIDENCE",
]
Key = Annotated[str, Field(min_length=1, max_length=128, pattern=r"\S")]
Text = Annotated[str, Field(min_length=1, max_length=4096, pattern=r"\S")]
EvidenceText = Annotated[str, Field(min_length=1, max_length=32768, pattern=r"\S")]


class Record(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)


class ObligationItem(Record):
    id: Key
    kind: ObligationKind
    polarity: ObligationPolarity
    source_span: EvidenceText
    value_or_operator: Text | None = None
    applies_to: Text | None = None


class SourceObligationInventory(Record):
    source_id: Key
    obligations: list[ObligationItem] = Field(max_length=128)


class InventoryResponse(Record):
    inventories: list[SourceObligationInventory] = Field(max_length=128)


class ObligationDisposition(Record):
    obligation_id: Key
    disposition: Literal["COVERED", "MISSING", "DISTORTED"]
    claim_ids: list[Key] = Field(default_factory=list, max_length=128)


class AuditDefect(Record):
    _binding: tuple[str, str, str, tuple[str, ...]] | None = PrivateAttr(default=None)
    code: DefectCode
    severity: DefectSeverity
    quote: EvidenceText | None = None
    claim_id: Key | None = None
    detail: Text | None = None

    @model_validator(mode="after")
    def check_severity(self) -> Self:
        if (self.code in get_args(AdvisoryDefectCode)) != (self.severity == "ADVISORY"):
            raise ValueError("缺陷等级与代码不符")
        return self


class SourceAuditVerdict(Record):
    source_id: Key
    verdict: Verdict
    dispositions: list[ObligationDisposition] = Field(default_factory=list, max_length=128)
    defects: list[AuditDefect] = Field(default_factory=list, max_length=128)
    repair_hints: list[Text] = Field(default_factory=list, max_length=32)


class SemanticAuditResponse(Record):
    verdicts: list[SourceAuditVerdict] = Field(max_length=128)


class ReduceRelationItem(Record):
    left_id: Key
    right_id: Key
    relation: RelationKind


class ReduceRelationResponse(Record):
    relations: list[ReduceRelationItem] = Field(max_length=128)


class PhysicalFilterItem(Record):
    kind: Literal["REQUIRED", "EXPLORATORY", "EXAMPLE", "EXPLANATORY"]
    expression: Text
    source_span: EvidenceText


class PhysicalEvidenceItem(Record):
    candidate_id: Key
    formula: Text
    formula_span: EvidenceText
    source_tables: list[Text] = Field(default_factory=list, max_length=32)
    grain_columns: list[Text] = Field(default_factory=list, max_length=64)
    dimensions: list[Text] = Field(default_factory=list, max_length=128)
    filters: list[PhysicalFilterItem] = Field(default_factory=list, max_length=128)

    @property
    def required_filters(self):
        return [f.expression for f in self.filters if f.kind == "REQUIRED"]


@dataclass(frozen=True)
class QuorumDecision:
    accepted_source_ids: frozenset[str]
    repairable_source_ids: frozenset[str]
    blocking_source_ids: frozenset[str]
    defects_by_source: dict[str, list[AuditDefect]]
    repair_hints_by_source: dict[str, list[str]]
