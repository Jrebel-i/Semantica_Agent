"""Capture bounded, explicitly selected business fields, never a transcript or result set."""

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import JSON, DateTime, ForeignKey, Index, String, select
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, mapped_column, object_session

from semantica_agent.core.envelope import PaginatedData
from semantica_agent.core.errors import AppError
from semantica_agent.db.base import Base
from semantica_agent.modules.builds.models import Build
from semantica_agent.modules.documents.parser import ParsedLine, scan_sensitive_content
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import _as_utc, _utc_now, resolve_job_actor
from semantica_agent.modules.jobs.usecases import SubmitJobInput, submit_job_in_session
from semantica_agent.modules.projects.models import Project

from .usecases import EvidenceAnchorInput

Channel = Literal["correction", "gaps", "conversation", "coldstart"]
PREFIXES = {"correction": "COR-", "gaps": "GAP-", "conversation": "CHAT-", "coldstart": "SQL-"}
KIND = "feedback.draft"
ERROR_STATUSES = {"SOURCE_UNAVAILABLE", "BUDGET_EXHAUSTED"}


MANUAL_MCP_SOURCES = ("mcp_correction", "mcp_supplement")


@dataclass(frozen=True)
class FeedbackClaimContext:
    source_kind: str = ""
    contribution_kind: str | None = None
    domain_key: str | None = None
    scope: str | dict[str, str] | None = None
    effective_from: str | None = None
    effective_to: str | None = None

    def checked_fields(self):
        if self.source_kind not in (
            "",
            "web_correction",
            "web_gap",
            "mcp_gap",
            *MANUAL_MCP_SOURCES,
        ):
            raise invalid()
        if self.contribution_kind not in (None, "concept", "business_rule", "metric", "mapping"):
            raise invalid()
        fields = {}
        if self.domain_key:
            fields["domain_key"] = checked(self.domain_key, 128)
        if self.scope:
            fields["scope"] = (
                checked(self.scope, 256)
                if isinstance(self.scope, str)
                else {checked(str(k), 64): checked(str(v), 256) for k, v in self.scope.items()}
            )
        for key, value in (
            ("effective_from", self.effective_from),
            ("effective_to", self.effective_to),
        ):
            if value in (None, ""):
                continue
            try:
                if date.fromisoformat(value).isoformat() != value:
                    raise invalid()
            except (TypeError, ValueError) as exc:
                raise invalid() from exc
            fields[key] = value
        if self.effective_from and self.effective_to and self.effective_from > self.effective_to:
            raise invalid()
        return fields


def is_traditional_gap(channel, details):
    return channel == "gaps" and details.get("source_kind") != "mcp_supplement"


def await_gap_triage(row):
    row.status = "pending_triage"
    row.details = dict(
        row.details,
        requires_manual_review=True,
        remaining=["待管理员核对缺口并补充业务口径。"],
    )


def requires_manual_review(channel, details):
    return bool(
        channel in ("correction", "gaps")
        or details.get("requires_manual_review")
        or details.get("source_kind") in MANUAL_MCP_SOURCES
        or details.get("expected_definition")
    )


def _comparable_details(channel, details):
    comparable = dict(details)
    comparable["requires_manual_review"] = requires_manual_review(channel, details)
    if channel == "gaps" and comparable.get("source_kind") in ("", "mcp_gap", "web_gap", None):
        comparable.pop("source_kind", None)
    elif channel == "correction" and comparable.get("source_kind") in ("", "web_correction", None):
        comparable.pop("source_kind", None)
    return comparable


class Feedback(Base):
    __tablename__ = "feedback_items"
    item_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), index=True)
    channel: Mapped[str] = mapped_column(String(16))
    scope_key: Mapped[str] = mapped_column(String(64), unique=True)
    release_id: Mapped[str] = mapped_column(String(32))
    job_id: Mapped[str | None] = mapped_column(ForeignKey("background_jobs.job_id"), nullable=True)
    _status: Mapped[str] = mapped_column("status", String(32))
    trigger_count: Mapped[int]
    content_version: Mapped[int] = mapped_column(server_default="1")
    budget_epoch: Mapped[int] = mapped_column(server_default="0")
    error_code: Mapped[str | None] = mapped_column(String(64))
    details: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    @hybrid_property
    def status(self):
        return self._status

    @status.inplace.setter
    def _set_status(self, status):
        self._status = status
        self.error_code = status if status in ERROR_STATUSES else None

    @status.inplace.expression
    @classmethod
    def _status_column(cls):
        # Return the column so SQLAlchemy dispatches bulk writes to the hybrid.
        return cls.__table__.c.status

    @status.inplace.update_expression
    @classmethod
    def _update_status(cls, status):
        # Job recovery uses ORM bulk UPDATE, which skips the attribute setter.
        return [
            (cls._status, status),
            (cls.error_code, status if status in ERROR_STATUSES else None),
        ]


class Mention(Base):
    __tablename__ = "feedback_mentions"
    __table_args__ = (Index("uq_feedback_mentions_receipt_id", "receipt_id", unique=True),)
    receipt_id: Mapped[str | None] = mapped_column(String(64))
    registration_kind: Mapped[str | None] = mapped_column(String(24))
    auto_draft_triggered: Mapped[bool | None]
    personal_disposition: Mapped[str | None] = mapped_column(String(32))
    adopted_release_id: Mapped[str | None] = mapped_column(String(64))
    fingerprint: Mapped[str] = mapped_column(String(64), primary_key=True)
    item_id: Mapped[str] = mapped_column(ForeignKey("feedback_items.item_id"), index=True)
    user_id: Mapped[str] = mapped_column(String(64))
    source_ref: Mapped[str] = mapped_column(String(64))
    fields: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Correction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message_id: str = Field(min_length=1, max_length=32)
    target_entity_ref: str | None = Field(default=None, max_length=160)
    reason: str = Field(min_length=1, max_length=400)
    expected_definition: str = Field(min_length=1, max_length=512)


class FeedbackReceipt(BaseModel):
    item_id: str
    channel: Channel
    auto_draft_triggered: bool
    registration_kind: Literal["created", "merged", "replayed"] = "created"
    receipt_id: str | None = None


class FeedbackBudget(BaseModel):
    model: str
    version: str
    window: int
    input_limit: int
    output_reserve: int
    input_tokens: int
    output_tokens: int
    unknown: int
    rounds: int
    calls: int
    elapsed_ms: int


class FeedbackItem(BaseModel):
    content_version: int = 1
    budget_epoch: int = 0
    error_code: str | None = None
    reasons: list[str] = Field(default_factory=list)
    budget: FeedbackBudget | None = None
    source_kind: str = ""
    contribution_kind: str | None = None
    domain_key: str | None = None
    scope: str | dict[str, str] | None = None
    effective_from: str | None = None
    effective_to: str | None = None
    requires_manual_review: bool = False
    source_refs: list[str] = Field(default_factory=list)
    item_id: str
    channel: Channel
    question: str
    reason: str
    expected_definition: str
    target_entity_ref: str
    release_id: str
    expert_hint: str
    status: str
    created_at: datetime
    missing_concepts: list[str]
    searched_scope: list[str]
    candidate_b_tables: list[str]
    evidence_refs: list[str]
    evidence_items: list[EvidenceAnchorInput] = Field(default_factory=list)
    remaining: list[str]
    alternatives: list[str] = Field(default_factory=list)
    proposal_id: str | None
    trigger_count: int
    rounds: int
    calls: int
    elapsed_ms: int


class FeedbackPage(PaginatedData[FeedbackItem]):
    pass


class Retry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expert_hint: str = Field(max_length=400)


def invalid():
    return AppError.invalid("INVALID_FEEDBACK", "请提供脱敏的问题、缺失项和已检索范围")


_FQN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*){2}")
_NAME = r"[A-Za-z][A-Za-z0-9_]*"
_REF = re.compile(
    rf"field:{_NAME}\.{_NAME}\.{_NAME}|(?:dataset|mapping):{_NAME}\.{_NAME}|"
    r"(?:metric|concept|rule|binding|segment|knowledge|scenario|join|pending_metric):"
    r"[a-z][a-z0-9_]*__[a-z][a-z0-9_]*"
)
_FEEDBACK_ID = re.compile(r"(?:COR|GAP|CHAT|SQL)-[0-9a-f]{32}")
_DATE_OR_CONTACT = re.compile(
    r"(?P<email>[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,})"
    rf"|(?P<ref>(?<![A-Za-z0-9_@])(?:{_REF.pattern})(?![A-Za-z0-9_@.-]))"
    r"|(?P<date>(?<![A-Za-z0-9_+-])(?:19|20)\d{2}"
    r"(?:(?P<sep>[-/.])(?:0[1-9]|1[0-2])(?P=sep)(?:0[1-9]|[12]\d|3[01])"
    r"|(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01]))(?![A-Za-z0-9_@-]))"
    r"|(?P<phone>(?<!\d)\+?\d(?:[ \t\r\n-]*\d){6,}[xX]?(?!\d))"
)
_SKIP_REDACT_KEYS = {
    "frozen",
    "budget",
    "proposal_id",
    "job",
    "evidence_id",
    "doc_id",
    "version_id",
}


def _mask_feedback_contacts(text: str) -> str:
    if scan_sensitive_content([ParsedLine(1, text, "feedback")]):
        return "[已脱敏]"
    if _REF.fullmatch(text) or _FEEDBACK_ID.fullmatch(text) or _FQN.fullmatch(text):
        return text
    return _DATE_OR_CONTACT.sub(
        lambda match: match.group(0) if (match.group("ref") or match.group("date")) else "[已脱敏]",
        text,
    )


def _unsafe(text):
    return (
        re.search(r"(姓名|工号|身份证|手机号|客户编号|账号)\s*:", text)
        or re.search(r"结果行|明细行", text)
        or re.search(
            r"(?i)(?<![a-z])(?:select|insert|update|delete|drop|alter|truncate)(?![a-z])", text
        )
        or re.search(r"(?i)\.(?:csv|xlsx|zip|parquet|png)(?![a-z])", text)
        or scan_sensitive_content([ParsedLine(1, text, "feedback")])
        or re.search(
            r"(?i)https?://|bearer\s|sk-|token\s*[:=]|密码|密钥|凭据|[|\t]|"
            r"[^,\n]+,[^,\n]+,\s*\d",
            text,
        )
        or re.search(
            r"(?i)authorization|cookie\s*[:=]|(?:password|passwd|secret|api[_ -]?key|"
            r"access[_ -]?key|pwd)\s*[:=]|\b(?:ghp|sda_sa)_",
            text,
        )
    )


def checked(value, limit=512, *, multiline=False, identifier: Literal["ref", "fqn"] | None = None):
    text = unicodedata.normalize("NFKC", value)
    if multiline:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    printable = text.replace("\n", "") if multiline else text
    if len(text) > limit or not text.strip() or not printable.isprintable():
        raise invalid()
    if identifier is not None:
        pattern = {"ref": _REF, "fqn": _FQN}.get(identifier)
        if (
            not pattern
            or not pattern.fullmatch(text)
            or text != value
            or scan_sensitive_content([ParsedLine(1, text, "feedback")])
            or re.search(r"(?i)(?:^|[:._])(?:sda_sa|ghp)_", text)
        ):
            raise invalid()
        return text
    if re.search(r"[a-zA-Z0-9_+/=-]{32,}", text.replace("\n", "")):
        raise invalid()
    if _unsafe(text) or (
        "\n" in text
        and (any(_unsafe(line) for line in text.split("\n")) or _unsafe(text.replace("\n", "")))
    ):
        raise invalid()
    text = redact_contacts(text)
    if "@" in text or len(text) > limit:
        raise invalid()
    return text.strip()


def redact_contacts(value):
    """Mask historical contacts without mutating frozen evidence, refs, or replay fingerprints."""
    if isinstance(value, str):
        return _mask_feedback_contacts(value)
    if isinstance(value, dict):
        return {
            key: (item if key in _SKIP_REDACT_KEYS else redact_contacts(item))
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact_contacts(item) for item in value]
    return value


def feedback_reasons(db, row):
    """Recover pre-0065 supplements in registration order without rewriting mentions."""
    reasons = row.details.get("reasons")
    if reasons is None:
        reasons = [row.details.get("reason", "")]
        if db is not None:
            reasons.extend(
                db.scalars(
                    select(Mention.fields["reason"].as_string())
                    .where(Mention.item_id == row.item_id)
                    .order_by(Mention.created_at, Mention.fingerprint)
                )
            )
    return list(dict.fromkeys(redact_contacts(value) for value in reasons if value))


def digest(*parts):
    return hashlib.sha256(
        json.dumps(parts, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def project_lock(db, pid, uid, permission, *additional):
    project = db.get(Project, pid, with_for_update=True, populate_existing=True)
    if not project or project.status != "active":
        raise invalid()
    actor = resolve_job_actor(db, user_id=uid, job_id="feedback", project_id=pid)
    for required in (permission, *additional):
        require_permission(actor, required, project_id=pid)
    return project


def enqueue(db, row, uid, *, retry=False):
    job = submit_job_in_session(
        db,
        SubmitJobInput(
            project_id=row.project_id,
            kind=KIND,
            dedupe_key=row.item_id,
            input_version=str(row.trigger_count),
            max_attempts=1,
            payload={"item_id": row.item_id, "retry": retry},
        ),
        user_id=uid,
    )
    row.job_id = job.job_id
    row.status = "open"


def record(db, **kwargs):
    if kwargs["channel"] == "gaps":
        kwargs.setdefault("source_kind", "web_gap")
    row, _ = register(db, **kwargs)
    return row


def register(
    db,
    *,
    project,
    uid,
    channel,
    ref,
    release,
    backend,
    question,
    target="",
    reason="",
    expected="",
    missing=(),
    searched=(),
    tables=(),
    scope_version=None,
    original_question=None,
    domain_key=None,
    scope_context=None,
    effective_from=None,
    effective_to=None,
    source_kind: str = "",
    contribution_kind: str | None = None,
    validate_all_tables: bool = False,
):
    pid = project.project_id
    build = db.scalar(
        select(Build).where(
            Build.project_id == pid, Build.release_id == release, Build.storage_backend == backend
        )
    )
    if not release or not build or (tables and project.project_type == "knowledge_only"):
        raise invalid()
    if len(missing) > 12 or len(tables) > 12:
        raise invalid()
    target_ref = checked(target, 160, identifier="ref") if target else ""
    if question is None:
        if source_kind != "mcp_correction" or not target_ref:
            raise invalid()
        checked_question = f"纠正知识定义:{target_ref}"
    else:
        checked_question = checked(question, multiline=True)
    fields = dict(
        question=checked_question,
        target_entity_ref=target_ref,
        reason=checked(reason, 400, multiline=True) if reason else "",
        expected_definition=checked(expected, multiline=True) if expected else "",
        missing_concepts=sorted({checked(term, 120) for term in missing}),
        searched_scope=[checked(value) for value in searched],
        candidate_b_tables=sorted({checked(table, 160, identifier="fqn") for table in tables}),
    )
    claim = FeedbackClaimContext(
        source_kind, contribution_kind, domain_key, scope_context, effective_from, effective_to
    )
    fields.update(claim.checked_fields())
    if source_kind in ("mcp_correction", "web_correction") and channel != "correction":
        raise invalid()
    if source_kind in ("mcp_supplement", "mcp_gap", "web_gap") and channel != "gaps":
        raise invalid()
    if source_kind == "mcp_supplement" and contribution_kind is None:
        raise invalid()
    if contribution_kind is not None and source_kind != "mcp_supplement":
        raise invalid()
    if contribution_kind == "mapping" and (project.project_type == "knowledge_only" or not tables):
        raise invalid()
    if source_kind in MANUAL_MCP_SOURCES:
        validate_all_tables = True
    if tables:
        from semantica_agent.modules.warehouse.models import ZoneBTableSnapshot

        names = {
            name
            for name in fields["candidate_b_tables"]
            if validate_all_tables or re.search(r"[a-zA-Z0-9_]{32,}", name)
        }
        if names and names != set(
            db.scalars(
                select(ZoneBTableSnapshot.table_fqn).where(
                    ZoneBTableSnapshot.project_id == pid,
                    ZoneBTableSnapshot.batch_id == build.b_version,
                    ZoneBTableSnapshot.table_fqn.in_(names),
                )
            )
        ):
            raise invalid()

    # Never infer equivalence across differently scoped questions from a term alone.
    def group_key(values):
        return digest(
            pid,
            channel,
            release,
            values["question"],
            values["target_entity_ref"],
            values["missing_concepts"],
        )

    scope = group_key(fields)
    raw_question = (
        unicodedata.normalize(
            "NFKC",
            original_question
            if original_question is not None
            else (question if question is not None else checked_question),
        )
        .replace("\r\n", "\n")
        .replace("\r", "\n")
        .strip()
    )
    if not scope_version and raw_question != fields["question"]:
        scope_version = digest("redacted_question", raw_question)
    if source_kind in MANUAL_MCP_SOURCES:
        claim_scope = digest(
            "mcp_feedback_v1",
            source_kind,
            contribution_kind or "",
            fields.get("domain_key", ""),
            fields.get("scope", ""),
            fields.get("effective_from", ""),
            fields.get("effective_to", ""),
        )
        scope_version = digest(scope_version, claim_scope) if scope_version else claim_scope
    if channel == "conversation" and ref.startswith("cli_clue:"):
        scope_version = ref
    if scope_version:
        scope = digest(scope, scope_version)
    # Legacy Web/gap fingerprints predate the source labels and derived review flag.
    labels = {}
    if source_kind:
        labels["source_kind"] = source_kind
    if contribution_kind:
        labels["contribution_kind"] = contribution_kind
    if source_kind in MANUAL_MCP_SOURCES:
        fields.update(labels)
    fingerprint = digest(scope, uid, ref, fields)
    mention = db.get(Mention, fingerprint)
    if not mention and channel in {"correction", "gaps"} and source_kind not in MANUAL_MCP_SOURCES:
        # Reconstruct only the old digest. Never save the raw contacts on new mentions.
        def original(value):
            return unicodedata.normalize("NFKC", value).strip()

        legacy = dict(
            fields,
            question=original(original_question or question),
            reason=original(reason),
            expected_definition=original(expected),
            missing_concepts=sorted({original(v) for v in missing}),
            searched_scope=[original(v) for v in searched],
        )
        legacy_matches = redact_contacts(legacy) == fields or (
            original_question is not None
            and fields["question"] == "原问题已脱敏，请根据纠错说明核对。"
            and redact_contacts(dict(legacy, question=fields["question"])) == fields
        )
        if legacy != fields and legacy_matches:
            mention = db.get(Mention, digest(group_key(legacy), uid, ref, legacy))
    if mention:
        row = db.get(Feedback, mention.item_id)
        if not mention.receipt_id:
            mention.receipt_id = mention.fingerprint
        return row, FeedbackReceipt(
            item_id=row.item_id,
            channel=channel,
            registration_kind="replayed",
            receipt_id=mention.receipt_id,
            auto_draft_triggered=False,
        )
    fields.update(labels)
    fields["requires_manual_review"] = requires_manual_review(channel, fields)
    from semantica_agent.modules.jobs.models import BackgroundJob

    from .evolution import clustering
    from .evolution_models import ProjectDailyBudget
    from .evolution_policy import _available, _daily_limit

    actor = resolve_job_actor(db, user_id=uid, job_id="feedback", project_id=pid)
    govern = clustering.can_manage(actor, pid)
    triage = is_traditional_gap(channel, fields)
    budget_ok = True
    if govern:
        # All registration callers hold Project. Bind and read policy before Feedback.
        clustering.authorize(db, pid, uid)
        if not triage:
            limit, day = _daily_limit(db, pid, lock_policy=False)
            budget_ok = _available(db.get(ProjectDailyBudget, (pid, day)), limit, False) > 0
    row = db.scalar(clustering.locked(select(Feedback).where(Feedback.scope_key == scope)))
    now = _utc_now()
    created = row is None
    triggered = False
    if not row:
        row = Feedback(
            item_id=PREFIXES[channel] + uuid4().hex,
            project_id=pid,
            channel=channel,
            scope_key=scope,
            release_id=release,
            trigger_count=1,
            created_at=now,
            details=dict(
                **fields,
                reasons=[fields["reason"]] if reason else [],
                frozen=dict(
                    project_id=pid,
                    release_id=release,
                    project_type=project.project_type,
                    backend=backend,
                    a_snapshot_ref=build.a_version,
                    b_snapshot_ref=build.b_version,
                    base_c_commit=build.c_commit,
                    manifest_digest=build.published_digest,
                ),
                expert_hint="",
                proposal_id=None,
                evidence_refs=[],
                remaining=[],
                rounds=0,
                calls=0,
                elapsed_ms=0,
            ),
        )
        changed = True
    else:
        row.trigger_count += 1
        updated = dict(row.details)
        for key, value in labels.items():
            updated.setdefault(key, value)
        updated["requires_manual_review"] = (
            requires_manual_review(channel, updated) or fields["requires_manual_review"]
        )
        for key in ("searched_scope", "candidate_b_tables"):
            updated[key] = sorted(set(updated[key] + fields[key]))
        reasons = feedback_reasons(db, row)
        if reason and fields["reason"] not in reasons:
            updated["reasons"] = [*reasons, fields["reason"]]
        if expected and updated["expected_definition"] != fields["expected_definition"]:
            updated["alternatives"] = sorted(
                set(updated.get("alternatives", []) + [fields["expected_definition"]])
            )
        if any(
            len(updated.get(k, [])) > 48
            for k in ("alternatives", "candidate_b_tables", "searched_scope", "reasons")
        ):
            raise invalid()
        changed = _comparable_details(channel, updated) != _comparable_details(channel, row.details)
        if changed:
            row.content_version += 1
        if changed and row.status != "open":
            # Keep old revisions readable and retain prior_proposal_id so worker/PATCH can
            # re-link the existing active proposal instead of creating an orphan duplicate.
            prior_pid = updated.get("proposal_id") or updated.get("prior_proposal_id")
            updated.update(
                proposal_id=None,
                prior_proposal_id=prior_pid,
                expert_hint="",
                remaining=["收到新增反馈，正在重新核对。"],
            )
        row.details = updated
    mention = Mention(
        receipt_id=uuid4().hex,
        registration_kind="created" if created else "merged",
        personal_disposition="undecided",
        fingerprint=fingerprint,
        item_id=row.item_id,
        user_id=uid,
        source_ref=ref,
        fields=fields,
        created_at=now,
    )
    case = clustering.admit_mention(db, row, mention) if govern else None
    rejected = case and case.disposition == "previously_rejected"
    shared_job = clustering.active_operation_job(db, row) if created and not rejected else None
    if triage and changed and row.status != "open":
        await_gap_triage(row)
        if created:
            # Feedback has a non-null job FK. Intake is complete, with no draft or outbox.
            row.job_id = "job_" + uuid4().hex
            db.add(
                BackgroundJob(
                    job_id=row.job_id,
                    project_id=pid,
                    kind="feedback.intake",
                    dedupe_key=row.item_id,
                    state="succeeded",
                    user_id=uid,
                    input_version="1",
                    payload_json=json.dumps({"item_id": row.item_id}),
                    result_json=json.dumps({"status": row.status}),
                    created_at=now,
                    updated_at=now,
                )
            )
            db.flush()
    elif shared_job:
        row.job_id = shared_job
        row.status = "open"
        row.details = dict(row.details, remaining=["同一业务建议正在核对，已合并至现有事项。"])
    elif changed and row.status != "open":
        if budget_ok and not rejected:
            enqueue(db, row, uid)
            triggered = True
        else:
            # Feedback has a mandatory job FK. Record a terminal admission failure,
            # never a dispatchable job or outbox event.
            row.status = "UNRESOLVED" if rejected else "BUDGET_EXHAUSTED"
            row.details = dict(
                row.details,
                remaining=[case.disposition_reason if rejected else "项目今日调查额度已用尽。"],
            )
            if created:
                row.job_id = "job_" + uuid4().hex
                db.add(
                    BackgroundJob(
                        job_id=row.job_id,
                        project_id=pid,
                        kind=KIND,
                        dedupe_key=row.item_id,
                        state="failed",
                        user_id=uid,
                        input_version="1",
                        payload_json=json.dumps({"item_id": row.item_id}),
                        error_code="PREVIOUSLY_REJECTED" if rejected else row.status,
                        created_at=now,
                        updated_at=now,
                    )
                )
                db.flush()
    if created:
        db.add(row)
        db.flush()
    mention.auto_draft_triggered = triggered
    receipt = FeedbackReceipt(
        item_id=row.item_id,
        channel=channel,
        receipt_id=mention.receipt_id,
        registration_kind=mention.registration_kind,
        auto_draft_triggered=triggered,
    )
    db.add(mention)
    db.flush()
    return row, receipt


def item(row, *, detail=True):
    details = redact_contacts(row.details)
    if row.status == "closed":
        details["remaining"] = []
    details["requires_manual_review"] = requires_manual_review(row.channel, details)
    if "reasons" not in details:
        details["reasons"] = feedback_reasons(object_session(row), row)
    evidence = {}
    if detail:
        for attempt in reversed(details.get("attempts", [])):
            for anchor in attempt["evidence"]:
                evidence.setdefault(anchor["evidence_id"], anchor)
            if len(evidence) >= 96:
                break
    return FeedbackItem(
        item_id=row.item_id,
        channel=row.channel,
        status=row.status,
        content_version=row.content_version,
        budget_epoch=row.budget_epoch,
        error_code=row.status if row.status in ERROR_STATUSES else row.error_code,
        release_id=row.release_id,
        trigger_count=row.trigger_count,
        created_at=_as_utc(row.created_at),
        evidence_items=list(evidence.values())[:96],
        **details,
    )


def gap(db, context, args):
    if not context.release_id or context.searched_release != context.release_id:
        raise invalid()
    project = project_lock(db, context.project_id, context.user_id, "ask:chat")
    row, receipt = register(
        db,
        project=project,
        uid=context.user_id,
        channel="gaps",
        source_kind="mcp_gap",
        ref=context.session_hash,
        release=context.release_id,
        backend=context.backend,
        question=args["user_question"],
        missing=args["missing_concepts"],
        searched=[args["searched_scope"]],
        tables=args.get("candidate_b_tables", []),
    )
    return dict(
        gap_id=row.item_id,
        channel="gaps",
        status=row.status,
        auto_draft_triggered=receipt.auto_draft_triggered,
        user_facing_notice=f"已登记至知识缺口队列 {row.item_id}，待知识维护者审校。",
    )


def check_scan_sources(db, row, *, require_current=True):
    if row.channel not in {"conversation", "coldstart"}:
        return
    from semantica_agent.modules.builds.usecases import current_id

    if require_current and current_id(db, row.project_id) != row.release_id:
        raise invalid()
    if row.channel == "conversation":
        from .conversations import still_valid

        refs = db.execute(
            select(Mention.user_id, Mention.source_ref).where(Mention.item_id == row.item_id)
        ).all()
        if not refs or not all(
            still_valid(
                db,
                uid=uid,
                pid=row.project_id,
                release_id=row.release_id,
                source_ref=ref,
                require_current=require_current,
            )
            for uid, ref in refs
        ):
            raise invalid()
