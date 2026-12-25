"""Persist one stage at a time. No database locks are held over gateway calls."""

import json
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import partial
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from semantica_agent.config import Settings
from semantica_agent.semantic_audit.diagnostics import (
    classify_validation_error,
    extract_usage_metrics,
    is_repair_correction_code,
)
from semantica_agent.semantic_audit.planning import (
    MAX_SPLIT_DEPTH,
    MAX_VALIDATION_ATTEMPTS_PER_NODE,
    PLANNER_VERSION,
    RequestNode,
    node_digest,
)
from semantica_agent.semantic_audit.wire import GROUNDING_VERSION, canonical_bytes

from .batches import EMPTY, Model, Piece, Record
from .migrator import DualModelCallError, valid_mention
from .models import (
    ZoneADocument,
    ZoneADocumentVersion,
    ZoneAMigrationBatch,
    ZoneAMigrationCall,
    ZoneAMigrationTask,
)
from .review import canonical_mention
from .semantic_extraction import redaction_tokens
from .semantic_repair import mapping_entries

STAGE1_PROTOCOL_V2 = "stage1-semantic-v2"
STAGE1_PROTOCOL_V3 = "stage1-semantic-v3"
ROUTE_VERSION = "statement-route-v1"

STAGE1_BEHAVIORAL_REVISION = dict(
    grounding_binding="stage1-wave-c-v1",
    repair_planning_application="stage1-wave-c-v1",
    audit_materialization="stage1-wave-c-v1",
    public_projection_attribution="stage1-wave-c-v1",
    capacity_estimation="stage1-wave-b-v2",
)

EXECUTION_V3 = dict(
    protocol=STAGE1_PROTOCOL_V3,
    grounding=GROUNDING_VERSION,
    route=ROUTE_VERSION,
    planner=PLANNER_VERSION,
    repair="obligation-patch-v1",
)


CALL_V3 = "stage1-call-v3"
CAPACITY_REASONS = {"finish_length", "content_bytes", "wire_bytes"}


def _prepare_with_retry_reason(prepare_request, retry_reason=None):
    if retry_reason is None:
        return prepare_request()
    return prepare_request(retry_reason=retry_reason)


def _repair_retry_reason(
    stage: str, error_code: str | None, data: dict, *, legacy: bool = False
) -> str | None:
    if error_code not in {"MODEL_RESPONSE_INVALID", "MIGRATION_MODEL_INVALID_JSON"}:
        return None
    diagnostic = data.get("diagnostic")
    reason = diagnostic.get("reason") if isinstance(diagnostic, dict) else None
    if stage.startswith("repair"):
        return reason if is_repair_correction_code(reason) else None
    if not legacy and stage.startswith("inventory") and reason == "ungrounded_literal":
        return reason
    return None


def _is_unledgered_ledger_failure(row, data):
    return (
        row.state == "failed"
        and row.error_code == "CHECKPOINT_INCOMPLETE"
        and data["kind"] == "terminal"
        and data.get("diagnostic") == {"reason": "CHECKPOINT_INCOMPLETE", "stage": row.stage}
        and not data.get("_blocked_sources")
        and not data.get("_redaction_tokens")
    )


def local_repair_failure(code, data):
    return data.get("patch_protocol") == "obligation-patch-v1" and code in {
        "MODEL_RESPONSE_INVALID",
        "MIGRATION_MODEL_OUTPUT_LIMIT",
    }


def stage1_limits(settings=None):
    return {
        name: getattr(settings, name, entry.default)
        for name, entry in Settings.model_fields.items()
        if name.startswith("stage1_max_")
    }


def _diagnostic(exc):
    cause = exc.__cause__ if exc.code == "MODEL_RESPONSE_INVALID" else None
    diagnostic = {"reason": classify_validation_error(cause or exc)}
    if isinstance(exc.diagnostic, dict) and isinstance(usage := exc.diagnostic.get("usage"), dict):
        diagnostic["usage"] = extract_usage_metrics(
            usage,
            finish_reason=usage.get("finish_reason"),
            content_bytes=usage.get("content_bytes"),
            wire_bytes=usage.get("wire_bytes"),
        )
    return diagnostic


def _active_stage(stage):
    return "generating" if stage.startswith(("generate", "extract", "repair")) else "verifying"


def _stage_rank(stage):
    if stage.startswith("extract"):
        return 0
    if stage.startswith("inventory"):
        return 1
    if stage.startswith("audit_repair_redacted"):
        return 5
    if stage.startswith("audit_repair"):
        return 4
    if stage.startswith("audit"):
        return 2
    if stage.startswith("repair"):
        return 3
    if stage.startswith("cross_piece_audit"):
        return 6
    return -1


@dataclass(frozen=True)
class NodeCall:
    node: RequestNode
    output_reserved: int
    children: Callable[[], list[dict]]
    allowed_sources: frozenset[str]
    repair_identity: dict | None = None

    def reservation(
        self, plan, request_sha256, attempt, input_upper, *, escalation=None, parent=None
    ):
        if self.node.stage_family == "repair" and (
            type(self.node.repair_round) is not int or self.node.repair_round != 1
        ):
            raise ValueError("INVALID_REPAIR_ROUND")
        if self.repair_identity is not None and (
            type(self.repair_identity.get("repair_round")) is not int
            or self.repair_identity["repair_round"] != 1
        ):
            raise ValueError("INVALID_REPAIR_ROUND")
        return dict(
            **(self.repair_identity or {}),
            _checkpoint=CALL_V3,
            kind="sent",
            node_digest=node_digest(plan, self.node),
            root=self.node.root_id,
            path=self.node.path,
            depth=self.node.depth,
            request_sha256=request_sha256,
            task_attempt=attempt,
            accounting=dict(
                input_upper=input_upper,
                output_reserved=escalation.window.output if escalation else self.output_reserved,
            ),
            **(
                dict(
                    tier="escalation",
                    parent_call_id=parent,
                    escalation_fingerprint=escalation.config_fingerprint,
                )
                if escalation
                else {}
            ),
        )


@dataclass
class _Reservations:
    calls: int = 0
    inputs: int = 0
    outputs: int = 0
    piece_calls: int = 0
    repairs: int = 0

    def charge(self, accounting, stage, same_piece):
        inputs, outputs = accounting["input_upper"], accounting["output_reserved"]
        if type(inputs) is not int or type(outputs) is not int or min(inputs, outputs) <= 0:
            raise ValueError("INVALID_RESERVATION")
        self.calls += 1
        self.inputs += inputs
        self.outputs += outputs
        if same_piece:
            self.piece_calls += 1
            self.repairs += stage.startswith("repair")

    def fits(self, limits):
        return (
            self.calls <= limits["stage1_max_model_calls_per_task"]
            and self.inputs <= limits["stage1_max_reserved_input_tokens"]
            and self.outputs <= limits["stage1_max_reserved_output_tokens"]
            and self.piece_calls <= limits["stage1_max_model_calls_per_piece"]
            and self.repairs <= limits["stage1_max_repair_calls_per_piece"]
        )


def valid_redaction_tokens(tokens):
    def hex_string(value, size):
        return (
            isinstance(value, str)
            and len(value) == size
            and all(c in "0123456789abcdef" for c in value)
        )

    return (
        isinstance(tokens, list)
        and len(tokens) == 2
        and hex_string(tokens[0], 16)
        and isinstance(tokens[1], list)
        and bool(tokens[1])
        and all(
            isinstance(entry, list)
            and len(entry) == 3
            and type(entry[0]) is int
            and type(entry[1]) is int
            and entry[1] >= 1
            and entry[0] in (-1, entry[1])
            and hex_string(entry[2], 32)
            for entry in tokens[1]
        )
    )


def rejection_salt(kind, digest, *metadata):
    return sha256(canonical_bytes([kind, digest, *metadata])).hexdigest()[:16]


def validate_restrictions(data, blocked):
    tokens = "_redaction_tokens" in data
    mode = "_redaction_mode" in data
    if tokens + mode != int(blocked) or (mode and data["_redaction_mode"] != "empty"):
        raise ValueError("INVALID_RESTRICTIONS")


def _blocked_candidate_identities(answer, blocked):
    identities = []
    for owner, index, _ in blocked:
        if "patches" in answer:
            row = answer["patches"][owner]
            candidates = list(row.get("add_candidates", []))
            candidates.extend(r["value"] for r in row.get("replace_candidates", []))
        else:
            row = next((r for r in answer["sources"] if r.get("source_id") == owner), None)
            if row is None:
                raise ValueError("INVALID_MAPPING_RECEIPT")
            candidates = row["candidates"]
        identities.append(sha256(canonical_bytes(candidates[index])).hexdigest())
    return identities


def _restriction_digest(data):
    payload = data.get("answer", data)
    metadata = [
        data["node_digest"],
        data["request_sha256"],
        data["_blocked_sources"],
        data.get("_prior_retries", []),
        payload.get("_blocked_mappings"),
        data.get("_redaction_mode", payload.get("_redaction_mode")),
        payload.get("_redaction_tokens"),
    ]
    if "answer" in data:
        metadata.append(
            _blocked_candidate_identities(payload, payload.get("_blocked_mappings", []))
        )
    return sha256(canonical_bytes(metadata)).hexdigest()


def _valid_prior_retries(value):
    return isinstance(value, list) and all(
        isinstance(item, list)
        and len(item) == 3
        and all(isinstance(part, str) and part for part in item)
        for item in value
    )


def _validate_attribution(data, *, strict_restrictions):
    answer = data.get("answer", {})
    blocked = answer.get("_blocked_mappings", [])
    if "_blocked_mappings" in answer:
        if not isinstance(blocked, list) or not blocked:
            raise ValueError("INVALID_MAPPING_RECEIPT")
        for owner, _, _ in mapping_entries(blocked):
            if "patches" in answer:
                if type(owner) is not int or owner < 0:
                    raise ValueError("INVALID_MAPPING_RECEIPT")
            elif not isinstance(owner, str) or not owner:
                raise ValueError("INVALID_MAPPING_RECEIPT")
    if "_redaction_tokens" in answer and not valid_redaction_tokens(answer["_redaction_tokens"]):
        raise ValueError("INVALID_MAPPING_RECEIPT")
    if not strict_restrictions:
        return
    wrapper = {"_blocked_sources", "_restriction_sha256", "_prior_retries"}
    if "_blocked_mappings" in data or wrapper.intersection(answer):
        raise ValueError("INVALID_RESTRICTIONS")
    if not data["stage"].startswith(("extract", "repair")) or data["kind"] == "sent":
        if wrapper.intersection(data) or blocked:
            raise ValueError("INVALID_RESTRICTIONS")
        validate_restrictions(data, False)
        validate_restrictions(answer, False)
        return
    if not wrapper.issubset(data) or not _valid_prior_retries(data["_prior_retries"]):
        raise ValueError("INVALID_RESTRICTION_DIGEST")
    sources = data["_blocked_sources"]
    if sources != sorted(set(sources)):
        raise ValueError("INVALID_BLOCKERS")
    if not sources:
        if data.get("_redaction_mode") != "none" or "_redaction_tokens" in data or blocked:
            raise ValueError("INVALID_RESTRICTIONS")
        validate_restrictions(answer, False)
    elif data["kind"] == "success":
        validate_restrictions(data, False)
        validate_restrictions(answer, True)
        if "patches" in answer:
            expected = {answer["patches"][i]["source_id"] for i, _, _ in blocked}
        else:
            expected = {key for key, _, _ in blocked}
        if sources != sorted(expected):
            raise ValueError("INVALID_BLOCKERS")
        if "_redaction_tokens" in answer:
            tokens = answer["_redaction_tokens"]
            if tokens[0] != rejection_salt("success", data["node_digest"], blocked, sources):
                raise ValueError("INVALID_MAPPING_RECEIPT")
    else:
        validate_restrictions(data, bool(sources))
        if "_redaction_tokens" in data:
            tokens = data["_redaction_tokens"]
            if len(tokens) != 1 or tokens[0][0] != rejection_salt(
                "marker", data["node_digest"], sources
            ):
                raise ValueError("INVALID_MAPPING_RECEIPT")
    if data["_restriction_sha256"] != _restriction_digest(data):
        raise ValueError("INVALID_RESTRICTION_DIGEST")


def _record_restrictions(marker, blocked, tokens=(), *, strict, prior_retries=()):
    if not marker["stage"].startswith(("extract", "repair")):
        return
    if not strict and (not blocked or "answer" in marker):
        return
    marker["_blocked_sources"] = sorted(blocked or ())
    if strict:
        marker["_prior_retries"] = list(prior_retries)
    if not blocked:
        marker["_redaction_mode"] = "none"
    elif "answer" not in marker:
        if tokens:
            marker["_redaction_tokens"] = tokens
        else:
            marker["_redaction_mode"] = "empty"
    marker["_restriction_sha256"] = _restriction_digest(marker)


def _decode_node(row, encoded, attempt, *, strict_restrictions):
    data = json.loads(encoded)
    if (
        not isinstance(data, dict)
        or data.get("_checkpoint") != CALL_V3
        or not isinstance(data.get("kind"), str)
        or data.get("request_sha256") != row.request_sha256
        or not isinstance(data["path"], str)
        or type(data["depth"]) is not int
        or data["depth"] != len(data["path"])
        or data["depth"] > MAX_SPLIT_DEPTH
        or set(data["path"]) - {"L", "R"}
        or type(data["task_attempt"]) is not int
        or not 1 <= data["task_attempt"] <= attempt
        or not isinstance(data["accounting"], dict)
        or data["role"] != row.role
        or data["model"] != row.model_name
        or data["stage"] != row.stage
        or type(data["batch"]) is not int
        or data["batch"] < 0
        or data["batch"] != row.batch_number
        or (
            "_blocked_sources" in data
            and not (
                isinstance(data["_blocked_sources"], list)
                and all(isinstance(s, str) and s for s in data["_blocked_sources"])
            )
        )
        or (
            "repair_round" in data
            and (type(data["repair_round"]) is not int or data["repair_round"] != 1)
        )
        or (data.get("patch_protocol") == "obligation-patch-v1" and "repair_round" not in data)
        or (
            "_redaction_tokens" in data
            and (
                not isinstance(data["_redaction_tokens"], list)
                or not data["_redaction_tokens"]
                or not all(map(valid_redaction_tokens, data["_redaction_tokens"]))
            )
        )
        or (
            data["kind"] == "sent"
            and (
                row.state not in {"sent", "unknown"}
                or "diagnostic" in data
                or (row.state == "sent" and ("reason" in data or "capacity_reason" in data))
                or (
                    row.state == "unknown"
                    and (
                        row.error_code != "MODEL_RESULT_UNKNOWN"
                        or ("reason" in data and data["reason"] != "MODEL_RESULT_UNKNOWN")
                        or ("capacity_reason" in data and data["capacity_reason"] is not None)
                    )
                )
            )
        )
        or (
            data["kind"] == "validation_retry"
            and (
                row.state != "failed"
                or row.error_code not in {"MODEL_RESPONSE_INVALID", "MIGRATION_MODEL_INVALID_JSON"}
                or data.get("reason") != row.error_code
                or "capacity_reason" in data
                or not isinstance(data.get("diagnostic"), dict)
                or not isinstance(data.get("error_types"), list)
                or not data["error_types"]
                or not all(isinstance(t, str) and t for t in data["error_types"])
            )
        )
        or (
            data["kind"] == "success"
            and (
                row.error_code is not None
                or any(
                    k in data
                    for k in (
                        "children",
                        "reason",
                        "capacity_reason",
                        "attempt",
                        "invalid_response_retry_attempt",
                        "invalid_json_retry_attempt",
                        "error_types",
                        "diagnostic",
                    )
                )
            )
        )
        or (
            data["kind"] in {"sent", "split", "terminal"}
            and any(k in data for k in ("attempt", "invalid_response_retry_attempt", "error_types"))
        )
        or (data["kind"] in {"sent", "split"} and "invalid_json_retry_attempt" in data)
        or (
            data["kind"] in {"split", "terminal"}
            and not (
                not strict_restrictions
                and data["kind"] == "terminal"
                and row.state == "unknown"
                and row.error_code == "MODEL_RESULT_UNKNOWN"
                and data.get("reason") == "MODEL_RESULT_UNKNOWN"
                and data.get("capacity_reason") is None
                and "diagnostic" not in data
            )
            and not isinstance(data.get("diagnostic"), dict)
        )
        or (
            data["kind"] == "terminal"
            and (
                "capacity_reason" not in data
                or (
                    row.error_code == "MIGRATION_MODEL_OUTPUT_LIMIT"
                    and (
                        not isinstance(data["capacity_reason"], str)
                        or data["capacity_reason"] not in CAPACITY_REASONS
                    )
                )
                or (
                    row.error_code != "MIGRATION_MODEL_OUTPUT_LIMIT"
                    and data["capacity_reason"] is not None
                )
            )
        )
        or (data["kind"] == "split") != ("children" in data)
        or (data["kind"] == "success") != (row.state == "succeeded")
        or (data["kind"] == "success") != ("answer" in data)
    ):
        raise ValueError("INVALID_CHECKPOINT")
    pending = data["kind"] == "escalation_pending"
    fallback = data.get("tier") == "escalation"
    if (pending or fallback) and (
        not strict_restrictions
        or row.role != "primary"
        or not row.stage.startswith(("extract", "repair"))
        or not isinstance(data.get("escalation_fingerprint"), str)
        or (
            fallback
            and (
                not data.get("parent_call_id")
                or (
                    data.get("parent_call_id") == "direct_repair"
                    and not row.stage.startswith("repair")
                )
                or data["kind"] not in {"success", "sent", "split", "terminal"}
            )
        )
        or (
            pending
            and (
                row.state != "failed"
                or row.error_code not in {"MODEL_RESPONSE_INVALID", "MIGRATION_MODEL_INVALID_JSON"}
                or data.get("reason") != row.error_code
                or not isinstance(data.get("diagnostic"), dict)
                or not data.get("escalation_model")
                or "capacity_reason" in data
            )
        )
    ):
        raise ValueError("INVALID_ESCALATION")
    if (
        fallback != ("tier" in data)
        or fallback != ("parent_call_id" in data)
        or pending != ("escalation_model" in data)
        or (fallback or pending) != ("escalation_fingerprint" in data)
    ):
        raise ValueError("INVALID_TIER")
    _validate_attribution(data, strict_restrictions=strict_restrictions)
    return data


class SplitNode(Exception):
    """A confirmed, committed subdivision that must be traversed on every replay."""


class Superseded(Exception):
    """The task was retried or completed while this worker was running."""


class _NeedsPrewarm(Exception):
    def __init__(self, *, children=False, tokens=()):
        self.children = children
        self.tokens = tokens


def latest_migration_call(session: Session, task_id: str) -> ZoneAMigrationCall | None:
    return session.scalar(
        select(ZoneAMigrationCall)
        .filter_by(task_id=task_id)
        .order_by(ZoneAMigrationCall.created_at.desc(), ZoneAMigrationCall.call_id.desc())
        .limit(1)
    )


def _is_replacement_task(task: ZoneAMigrationTask | None) -> bool:
    if not task or not task.batch_plan_sha256 or not task.batches:
        return False
    try:
        execution = json.loads(task.batches[0].anchor_json)["_execution"]
    except (KeyError, ValueError, TypeError):
        return False
    return execution == dict(EXECUTION_V3, repair="replacement-v1")


def is_frozen_replacement(factory: sessionmaker, task_id: str) -> bool:
    with factory() as session:
        return _is_replacement_task(session.get(ZoneAMigrationTask, task_id))


@dataclass
class Checkpoints:
    factory: sessionmaker
    task_id: str
    attempt: int
    digest: str
    limited_call: str | None = None
    last_success_id: str | None = None
    last_observed_id: str | None = None
    limits: dict = field(default_factory=stage1_limits)
    partial_quarantine_enabled: bool = False
    _call_meta_cache: dict = field(default_factory=dict, init=False, repr=False)

    _final_redactor: Callable | None = field(default=None, init=False, repr=False)
    _prepared_redactions: dict | None = field(default=None, init=False, repr=False)

    def set_final_redactor(self, redact_fn):
        self._final_redactor = redact_fn
        self._prepared_redactions = None

    def _ledger_valid(self, session, number):
        if not self.strict_restrictions:
            return True
        target = number or 1
        row = session.execute(
            select(ZoneAMigrationBatch.verified_json).filter_by(task_id=self.task_id, number=target)
        ).one_or_none()
        if row is None:
            return False
        if row[0] is None:
            return True
        if not row[0]:
            return False
        try:
            ledger = json.loads(row[0])
        except ValueError:
            return False
        if not isinstance(ledger, dict) or set(ledger) != {"_restriction_ledger"}:
            return False
        return isinstance(ledger["_restriction_ledger"], dict)

    def _resolve_ledger_failure(
        self,
        session,
        task,
        call_id,
        stage,
        prior_stage,
        *,
        prior_retries=(),
        blocked=(),
        tokens=(),
    ):
        row = session.get(ZoneAMigrationCall, call_id)
        encoded = None
        if row is not None and row.response_json:
            try:
                marker = json.loads(row.response_json)
            except ValueError:
                marker = None
            if isinstance(marker, dict) and marker.get("_checkpoint") == CALL_V3:
                marker.update(
                    kind="terminal",
                    reason="CHECKPOINT_INCOMPLETE",
                    capacity_reason=None,
                    diagnostic={"reason": "CHECKPOINT_INCOMPLETE", "stage": stage},
                )
                _record_restrictions(
                    marker,
                    blocked,
                    tokens,
                    strict=self.strict_restrictions,
                    prior_retries=prior_retries,
                )
                encoded = json.dumps(marker, allow_nan=False)
        receipt = self._resolve(
            session, task, call_id, error="CHECKPOINT_INCOMPLETE", encoded=encoded
        )
        if encoded is not None:
            self._node_meta(receipt)
        if prior_stage is not None:
            task.stage = prior_stage
        err = DualModelCallError(
            stage=stage, code="CHECKPOINT_INCOMPLETE", message="限制账本不完整"
        )
        err.call_id = call_id
        return err

    def _record_ledger(self, session, number, receipt, marker):
        if not self.strict_restrictions:
            return
        target = number or 1
        row = session.execute(
            select(ZoneAMigrationBatch.verified_json).filter_by(task_id=self.task_id, number=target)
        ).one_or_none()
        if row is None:
            raise DualModelCallError(
                stage=receipt.stage,
                code="CHECKPOINT_INCOMPLETE",
                message="限制账本不完整",
            )
        try:
            ledger = json.loads(row[0]) if row[0] else {}
        except ValueError as exc:
            raise DualModelCallError(
                stage=receipt.stage,
                code="CHECKPOINT_INCOMPLETE",
                message="限制账本不完整",
            ) from exc
        if not isinstance(ledger, dict):
            raise DualModelCallError(
                stage=receipt.stage,
                code="CHECKPOINT_INCOMPLETE",
                message="限制账本不完整",
            )
        entries = ledger.setdefault("_restriction_ledger", {})
        if not isinstance(entries, dict):
            raise DualModelCallError(
                stage=receipt.stage,
                code="CHECKPOINT_INCOMPLETE",
                message="限制账本不完整",
            )
        entries[receipt.call_id] = [
            receipt.stage,
            marker["kind"],
            marker["node_digest"],
            marker.get("_blocked_sources"),
            marker.get("_restriction_sha256"),
            sha256((receipt.response_json or "").encode("utf-8", "surrogatepass")).hexdigest(),
        ]
        session.execute(
            update(ZoneAMigrationBatch)
            .where(
                ZoneAMigrationBatch.task_id == self.task_id, ZoneAMigrationBatch.number == target
            )
            .values(verified_json=json.dumps(ledger, ensure_ascii=False, allow_nan=False))
            .execution_options(synchronize_session=False)
        )

    def _update_ledgers(self, session, updates, *, full_expected=None):
        if not self.strict_restrictions:
            return
        if full_expected is not None:
            batch_rows = list(
                session.execute(
                    select(ZoneAMigrationBatch.number, ZoneAMigrationBatch.verified_json).filter_by(
                        task_id=self.task_id
                    )
                )
            )
            batch_numbers = set()
            for batch_number, verified_json in batch_rows:
                batch_numbers.add(batch_number)
                expected = full_expected.get(batch_number, {})
                if verified_json is None:
                    if expected:
                        raise DualModelCallError(
                            stage="redact",
                            code="CHECKPOINT_INCOMPLETE",
                            message="限制账本不完整",
                        )
                    continue
                try:
                    ledger = json.loads(verified_json)
                except ValueError as exc:
                    raise DualModelCallError(
                        stage="redact",
                        code="CHECKPOINT_INCOMPLETE",
                        message="限制账本不完整",
                    ) from exc
                entries = ledger.get("_restriction_ledger") if isinstance(ledger, dict) else None
                if (
                    not isinstance(ledger, dict)
                    or set(ledger) != {"_restriction_ledger"}
                    or not isinstance(entries, dict)
                    or entries != expected
                ):
                    raise DualModelCallError(
                        stage="redact",
                        code="CHECKPOINT_INCOMPLETE",
                        message="限制账本不完整",
                    )
                batch_updates = updates.get(batch_number)
                dirty = False
                if batch_updates:
                    for cid, (_, digest_val, body_hash, changed) in batch_updates.items():
                        if changed:
                            entries[cid][4] = digest_val
                            entries[cid][5] = body_hash
                            dirty = True
                if dirty:
                    session.execute(
                        update(ZoneAMigrationBatch)
                        .where(
                            ZoneAMigrationBatch.task_id == self.task_id,
                            ZoneAMigrationBatch.number == batch_number,
                        )
                        .values(
                            verified_json=json.dumps(ledger, ensure_ascii=False, allow_nan=False)
                        )
                        .execution_options(synchronize_session=False)
                    )
            if not full_expected.keys() <= batch_numbers:
                raise DualModelCallError(
                    stage="redact",
                    code="CHECKPOINT_INCOMPLETE",
                    message="限制账本不完整",
                )
            return
        if not updates:
            return
        batch_rows = list(
            session.execute(
                select(ZoneAMigrationBatch.number, ZoneAMigrationBatch.verified_json).where(
                    ZoneAMigrationBatch.task_id == self.task_id,
                    ZoneAMigrationBatch.number.in_(updates),
                )
            )
        )
        if len(batch_rows) != len(updates):
            raise DualModelCallError(
                stage="redact",
                code="CHECKPOINT_INCOMPLETE",
                message="限制账本不完整",
            )
        for batch_number, verified_json in batch_rows:
            if not verified_json:
                raise DualModelCallError(
                    stage="redact",
                    code="CHECKPOINT_INCOMPLETE",
                    message="限制账本不完整",
                )
            try:
                ledger = json.loads(verified_json)
            except ValueError as exc:
                raise DualModelCallError(
                    stage="redact",
                    code="CHECKPOINT_INCOMPLETE",
                    message="限制账本不完整",
                ) from exc
            entries = ledger.get("_restriction_ledger") if isinstance(ledger, dict) else None
            if (
                not isinstance(ledger, dict)
                or set(ledger) != {"_restriction_ledger"}
                or not isinstance(entries, dict)
            ):
                raise DualModelCallError(
                    stage="redact",
                    code="CHECKPOINT_INCOMPLETE",
                    message="限制账本不完整",
                )
            dirty = False
            for cid, (expected_old, digest_val, body_hash, changed) in updates[
                batch_number
            ].items():
                entry = entries.get(cid)
                if not isinstance(entry, list) or entry != expected_old:
                    raise DualModelCallError(
                        stage="redact",
                        code="CHECKPOINT_INCOMPLETE",
                        message="限制账本不完整",
                    )
                if changed:
                    entry[4] = digest_val
                    entry[5] = body_hash
                    dirty = True
            if dirty:
                session.execute(
                    update(ZoneAMigrationBatch)
                    .where(
                        ZoneAMigrationBatch.task_id == self.task_id,
                        ZoneAMigrationBatch.number == batch_number,
                    )
                    .values(verified_json=json.dumps(ledger, ensure_ascii=False, allow_nan=False))
                    .execution_options(synchronize_session=False)
                )

    def _compute_redactions(self, redact_fn, stage_prefix="", audited=()):
        call = ZoneAMigrationCall
        with self.factory() as session:
            rows = list(
                session.execute(
                    select(
                        call.call_id,
                        call.batch_number,
                        call.stage,
                        call.role,
                        call.model_name,
                        call.request_sha256,
                        call.state,
                        call.error_code,
                        call.response_json,
                    ).where(
                        call.task_id == self.task_id,
                        call.state == "succeeded",
                        call.stage.like(f"{stage_prefix}%"),
                    )
                )
            )
        prepared = {}
        for row in rows:
            if row.batch_number in audited:
                continue
            if not row.response_json:
                if self.strict_restrictions:
                    raise DualModelCallError(
                        stage=stage_prefix or "redact",
                        code="CHECKPOINT_INCOMPLETE",
                        message="生成回执不完整",
                    )
                continue
            try:
                decoded = json.loads(row.response_json)
            except ValueError as exc:
                raise DualModelCallError(
                    stage=stage_prefix or "redact",
                    code="CHECKPOINT_INCOMPLETE",
                    message="生成回执不完整",
                ) from exc
            if not isinstance(decoded, dict):
                if self.strict_restrictions:
                    raise DualModelCallError(
                        stage=stage_prefix or "redact",
                        code="CHECKPOINT_INCOMPLETE",
                        message="生成回执不完整",
                    )
                continue
            if decoded.get("_checkpoint") == CALL_V3:
                if decoded.get("kind") != "success" or not isinstance(decoded.get("answer"), dict):
                    raise DualModelCallError(
                        stage=stage_prefix or "redact",
                        code="CHECKPOINT_INCOMPLETE",
                        message="生成回执不完整",
                    )
                try:
                    self._node_meta(row)
                except (ValueError, TypeError, KeyError) as exc:
                    raise DualModelCallError(
                        stage=stage_prefix or "redact",
                        code="CHECKPOINT_INCOMPLETE",
                        message="生成回执不完整",
                    ) from exc
                updated = dict(decoded, answer=redact_fn(decoded["answer"]))
                if "_restriction_sha256" in updated:
                    updated["_restriction_sha256"] = _restriction_digest(updated)
            elif self.strict_restrictions:
                raise DualModelCallError(
                    stage=stage_prefix or "redact",
                    code="CHECKPOINT_INCOMPLETE",
                    message="生成回执不完整",
                )
            else:
                updated = redact_fn(decoded)
            encoded = json.dumps(updated, ensure_ascii=False, allow_nan=False)
            prepared[row.call_id] = (row.response_json, encoded, updated)
        return prepared

    def prepare_final_redaction(self):
        if self._final_redactor is None:
            return
        self._prepared_redactions = self._compute_redactions(self._final_redactor)

    def apply_final_redaction(self, session=None):
        if self._final_redactor is None and not self.strict_restrictions:
            return
        try:
            if session is None:
                prepared = (
                    self._prepared_redactions or self._compute_redactions(self._final_redactor)
                    if self._final_redactor is not None
                    else None
                )
                with self.factory.begin() as session:
                    self.lock(session)
                    self._redact_receipts(session, self._final_redactor, prepared=prepared)
            else:
                self._redact_receipts(
                    session, self._final_redactor, prepared=self._prepared_redactions
                )
        except DualModelCallError as exc:
            if not getattr(exc, "call_id", None):
                exc.call_id = self.last_observed_id or self.last_success_id
            raise
        self._prepared_redactions = None

    def _retry_marker(self):
        return json.dumps({"invalid_json_retry_attempt": self.attempt}, separators=(",", ":"))

    def _marker_used(self, session, key, code, **scope):
        query = select(ZoneAMigrationCall.response_json).filter_by(
            task_id=self.task_id, state="failed", error_code=code, **scope
        )
        for encoded in session.scalars(query):
            if encoded is None:
                continue
            try:
                marker = json.loads(encoded)
            except ValueError:
                return True
            if isinstance(marker, dict):
                if marker.get("_checkpoint") == CALL_V3 and marker.get(key) == self.attempt:
                    return True
                marker.pop("diagnostic", None)
                if type(marker.get(key)) is int and marker == {key: self.attempt}:
                    return True
        return False

    def _retry_used(self, session):
        return self._marker_used(
            session, "invalid_json_retry_attempt", "MIGRATION_MODEL_INVALID_JSON"
        )

    def _validation_retry_used(self, session, number, stage, role, request_sha256):
        return self._marker_used(
            session,
            "invalid_response_retry_attempt",
            "MODEL_RESPONSE_INVALID",
            batch_number=number,
            stage=stage,
            role=role,
            request_sha256=request_sha256,
        )

    def lock(self, session: Session) -> ZoneAMigrationTask:
        if session.get_bind().dialect.name == "sqlite":
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")

        from semantica_agent.modules.builds.document_policy import guard_write

        pid = session.scalar(
            select(ZoneAMigrationTask.project_id).where(ZoneAMigrationTask.task_id == self.task_id)
        )
        if not pid:
            raise Superseded
        guard_write(session, pid)
        row = session.get(ZoneAMigrationTask, self.task_id, with_for_update=True)
        if (
            not row
            or row.attempt_count != self.attempt
            or row.stage
            in {"staged_candidate", "import_confirmed", "stale_ignored", "failed", "verify_warning"}
        ):
            raise Superseded
        if row.batch_plan_sha256 and row.batch_plan_sha256 != self.digest:
            error = DualModelCallError(
                stage="plan",
                code="BATCH_PLAN_CHANGED",
                message="分片计划、模型或提示版本变化，请恢复原配置后重试",
            )
            if row.status == "pending" and (prior := latest_migration_call(session, self.task_id)):
                error.call_id = prior.call_id
            raise error
        return row

    def freeze(self, pieces: list[Piece], generate: Model, verify: Model) -> None:
        self._freeze(pieces, generate.name, verify.name, semantic=False)

    def freeze_semantic_v2(
        self, pieces: list[Piece], generate_model: str, verify_model: str
    ) -> None:
        self._freeze(pieces, generate_model, verify_model, semantic=True)

    repair_protocol: str = field(default_factory=lambda: EXECUTION_V3["repair"], init=False)

    @property
    def strict_restrictions(self):
        return self.repair_protocol != "replacement-v1"

    def select_frozen_repair(self, legacy_digest):
        with self.factory() as session:
            task = session.get(ZoneAMigrationTask, self.task_id)
            if _is_replacement_task(task):
                version = session.get(ZoneADocumentVersion, task.version_id)
                self.digest = legacy_digest(version.parser_version, version.content_sha256)
                self.repair_protocol = "replacement-v1"

    def freeze_semantic_v3(self, pieces, generate_model, verify_model):
        execution = dict(EXECUTION_V3, repair=self.repair_protocol)
        if self.partial_quarantine_enabled:
            execution["partial_quarantine_enabled"] = True
        self._freeze(
            pieces,
            generate_model,
            verify_model,
            semantic=True,
            execution=execution,
        )

    def mark_batch_stage(self, number: int, stage: str) -> None:
        with self.factory.begin() as session:
            self.lock(session)
            batch = session.get(ZoneAMigrationBatch, (self.task_id, number))
            if batch is None:
                raise DualModelCallError(
                    stage="plan", code="CHECKPOINT_INCOMPLETE", message="分片记录缺失"
                )
            batch.stage = stage

    def redact_prior_receipts(
        self,
        redact_fn: Callable[[Record], Record],
        *,
        stage_prefix="extract",
        include_audited=False,
    ) -> None:
        audit_prefix = "audit_repair" if stage_prefix == "repair" else "audit"
        with self.factory() as session:
            audited_snapshot = (
                set()
                if include_audited
                else set(
                    session.scalars(
                        select(ZoneAMigrationCall.batch_number).where(
                            ZoneAMigrationCall.task_id == self.task_id,
                            ZoneAMigrationCall.state == "succeeded",
                            ZoneAMigrationCall.stage.like(f"{audit_prefix}%"),
                        )
                    )
                )
            )
        try:
            prepared = self._compute_redactions(redact_fn, stage_prefix, audited_snapshot)
            with self.factory.begin() as session:
                self.lock(session)
                audited = (
                    set()
                    if include_audited
                    else set(
                        session.scalars(
                            select(ZoneAMigrationCall.batch_number).where(
                                ZoneAMigrationCall.task_id == self.task_id,
                                ZoneAMigrationCall.state == "succeeded",
                                ZoneAMigrationCall.stage.like(f"{audit_prefix}%"),
                            )
                        )
                    )
                )
                self._redact_receipts(session, redact_fn, stage_prefix, audited, prepared=prepared)
        except DualModelCallError as exc:
            if not getattr(exc, "call_id", None):
                exc.call_id = self.last_observed_id or self.last_success_id
            raise

    def _redact_receipts(self, session, redact_fn, stage_prefix="", audited=(), *, prepared=None):
        call = ZoneAMigrationCall
        full_strict = self.strict_restrictions and not stage_prefix and not audited
        if full_strict:
            rows = session.execute(
                select(
                    call.call_id,
                    call.batch_number,
                    call.stage,
                    call.role,
                    call.model_name,
                    call.request_sha256,
                    call.state,
                    call.error_code,
                    call.response_json,
                ).where(call.task_id == self.task_id)
            ).all()
        else:
            rows = session.execute(
                select(
                    call.call_id,
                    call.batch_number,
                    call.stage,
                    call.role,
                    call.model_name,
                    call.request_sha256,
                    call.state,
                    call.error_code,
                    call.response_json,
                ).where(
                    call.task_id == self.task_id,
                    call.state == "succeeded",
                    call.stage.like(f"{stage_prefix}%"),
                )
            ).all()
        ledger_updates = {}
        full_expected = {} if full_strict else None
        live = set()
        for row in rows:
            live.add((row.call_id, row.state, row.error_code))
            if full_strict and row.state != "succeeded":
                if row.state == "sent":
                    raise DualModelCallError(
                        stage="redact",
                        code="CHECKPOINT_INCOMPLETE",
                        message="限制账本不完整",
                    )
                try:
                    old_meta = self._node_meta(row)
                except (ValueError, TypeError, KeyError) as exc:
                    raise DualModelCallError(
                        stage="redact",
                        code="CHECKPOINT_INCOMPLETE",
                        message="生成回执不完整",
                    ) from exc
                if row.state != "unknown" and not _is_unledgered_ledger_failure(row, old_meta):
                    full_expected.setdefault(row.batch_number or 1, {})[row.call_id] = [
                        row.stage,
                        old_meta["kind"],
                        old_meta["node_digest"],
                        old_meta.get("_blocked_sources"),
                        old_meta.get("_restriction_sha256"),
                        sha256(
                            (row.response_json or "").encode("utf-8", "surrogatepass")
                        ).hexdigest(),
                    ]
                continue
            if row.batch_number in audited:
                continue
            if not row.response_json:
                if self.strict_restrictions:
                    raise DualModelCallError(
                        stage=stage_prefix or "redact",
                        code="CHECKPOINT_INCOMPLETE",
                        message="生成回执不完整",
                    )
                continue
            if redact_fn is None:
                try:
                    decoded = json.loads(row.response_json)
                except ValueError as exc:
                    raise DualModelCallError(
                        stage="redact",
                        code="CHECKPOINT_INCOMPLETE",
                        message="生成回执不完整",
                    ) from exc
                if (
                    not isinstance(decoded, dict)
                    or decoded.get("_checkpoint") != CALL_V3
                    or decoded.get("kind") != "success"
                    or not isinstance(decoded.get("answer"), dict)
                ):
                    raise DualModelCallError(
                        stage="redact",
                        code="CHECKPOINT_INCOMPLETE",
                        message="生成回执不完整",
                    )
                is_v3 = True
                encoded = row.response_json
                updated = decoded
            else:
                cached = prepared.get(row.call_id) if prepared else None
                if cached is not None and cached[0] == row.response_json:
                    _, encoded, updated = cached
                    is_v3 = updated.get("_checkpoint") == CALL_V3
                else:
                    try:
                        decoded = json.loads(row.response_json)
                    except ValueError as exc:
                        raise DualModelCallError(
                            stage=stage_prefix or "redact",
                            code="CHECKPOINT_INCOMPLETE",
                            message="生成回执不完整",
                        ) from exc
                    if not isinstance(decoded, dict):
                        if self.strict_restrictions:
                            raise DualModelCallError(
                                stage=stage_prefix or "redact",
                                code="CHECKPOINT_INCOMPLETE",
                                message="生成回执不完整",
                            )
                        continue
                    is_v3 = decoded.get("_checkpoint") == CALL_V3
                    if is_v3:
                        if decoded.get("kind") != "success" or not isinstance(
                            decoded.get("answer"), dict
                        ):
                            raise DualModelCallError(
                                stage=stage_prefix or "redact",
                                code="CHECKPOINT_INCOMPLETE",
                                message="生成回执不完整",
                            )
                        try:
                            self._node_meta(row)
                        except ValueError as exc:
                            raise DualModelCallError(
                                stage=stage_prefix or "redact",
                                code="CHECKPOINT_INCOMPLETE",
                                message="生成回执不完整",
                            ) from exc
                        updated = dict(decoded, answer=redact_fn(decoded["answer"]))
                        if "_restriction_sha256" in updated:
                            updated["_restriction_sha256"] = _restriction_digest(updated)
                    elif self.strict_restrictions:
                        raise DualModelCallError(
                            stage=stage_prefix or "redact",
                            code="CHECKPOINT_INCOMPLETE",
                            message="生成回执不完整",
                        )
                    else:
                        updated = redact_fn(decoded)
                    encoded = json.dumps(updated, ensure_ascii=False, allow_nan=False)
            changed = encoded != row.response_json
            if is_v3 and (changed or self.strict_restrictions):
                try:
                    old_meta = self._node_meta(row)
                except (ValueError, TypeError, KeyError) as exc:
                    raise DualModelCallError(
                        stage=stage_prefix or "redact",
                        code="CHECKPOINT_INCOMPLETE",
                        message="限制账本不完整",
                    ) from exc
                expected_old = [
                    row.stage,
                    old_meta["kind"],
                    old_meta["node_digest"],
                    old_meta.get("_blocked_sources"),
                    old_meta.get("_restriction_sha256"),
                    sha256(row.response_json.encode("utf-8", "surrogatepass")).hexdigest(),
                ]
                if full_expected is not None:
                    full_expected.setdefault(row.batch_number or 1, {})[row.call_id] = expected_old
                ledger_updates.setdefault(row.batch_number or 1, {})[row.call_id] = (
                    expected_old,
                    updated.get("_restriction_sha256") if changed else None,
                    sha256(encoded.encode("utf-8", "surrogatepass")).hexdigest()
                    if changed
                    else None,
                    changed,
                )
            if changed:
                session.execute(
                    update(ZoneAMigrationCall)
                    .where(ZoneAMigrationCall.call_id == row.call_id)
                    .values(response_json=encoded)
                    .execution_options(synchronize_session=False)
                )
                if is_v3:
                    self._call_meta_cache.pop((row.call_id, row.state, row.error_code), None)
                    self._node_meta(
                        SimpleNamespace(
                            call_id=row.call_id,
                            batch_number=row.batch_number,
                            stage=row.stage,
                            role=row.role,
                            model_name=row.model_name,
                            request_sha256=row.request_sha256,
                            state=row.state,
                            error_code=row.error_code,
                            response_json=encoded,
                        )
                    )
        if full_strict and (self._call_meta_cache.keys() - live):
            raise DualModelCallError(
                stage="redact",
                code="CHECKPOINT_INCOMPLETE",
                message="生成回执不完整",
            )
        self._update_ledgers(session, ledger_updates, full_expected=full_expected)

    def _freeze(self, pieces, generate_model, verify_model, *, semantic, execution=None):
        def anchor(piece):
            data = piece.anchor()
            if execution:
                data["_execution"] = execution
            return data

        with self.factory.begin() as session:
            task = self.lock(session)
            task.status = "migrating"
            version = session.get(ZoneADocumentVersion, task.version_id)
            doc = session.get(ZoneADocument, task.doc_id, with_for_update=True)
            version.migration_status = "migrating"
            if doc.latest_version_id == task.version_id:
                doc.migration_status = "migrating"
            if task.batch_plan_sha256:
                try:
                    matches = len(pieces) == len(task.batches) and all(
                        row.number == n and json.loads(row.anchor_json) == anchor(pieces[n - 1])
                        for n, row in enumerate(task.batches, 1)
                    )
                except (TypeError, ValueError):
                    matches = False
                if not matches or (
                    semantic
                    and (task.generate_model, task.verify_model) != (generate_model, verify_model)
                ):
                    raise DualModelCallError(
                        stage="plan",
                        code="BATCH_PLAN_CHANGED" if execution else "CHECKPOINT_INCOMPLETE",
                        message="已冻结的分片记录不完整",
                    )
                return
            legacy = (
                task.generated_payload_json
                if (
                    not semantic
                    and len(pieces) == 1
                    and task.generate_model == generate_model
                    and "generated" in json.loads(task.completed_stages_json)
                )
                else None
            )
            task.batch_plan_sha256 = self.digest
            task.generate_model = generate_model
            task.verify_model = verify_model
            task.batches = [
                ZoneAMigrationBatch(
                    number=n,
                    anchor_json=json.dumps(anchor(piece)),
                    stage="generated" if legacy else "pending",
                    generated_json=legacy,
                )
                for n, piece in enumerate(pieces, 1)
            ]
            task.stage = "planned"
            task.completed_stages_json = json.dumps(["generated"] if legacy else [])

    def recover_limit(self, number: int, stage: str, replacement=None) -> None:
        """Fence the confirmed length receipt before issuing a new call ID."""
        with self.factory.begin() as session:
            task = self.lock(session)
            batch = session.get(ZoneAMigrationBatch, (self.task_id, number))
            if (
                not self.limited_call
                or task.outstanding_call_id != self.limited_call
                or batch.verified_json is not None
            ):
                raise Superseded
            if stage == "verify":
                if batch.stage != "verifying" or not batch.generated_json:
                    raise Superseded
                task.stage = batch.stage = "generated"
            else:
                if (
                    batch.stage != "generating"
                    or batch.generated_json
                    or len(task.batches) != 1
                    or task.generated_payload_json
                    or task.verification_payload_json
                    or json.loads(task.completed_stages_json)
                    or not replacement
                ):
                    raise Superseded
                _, pieces, digest = replacement
                batch.anchor_json = json.dumps(pieces[0].anchor())
                batch.stage = "pending"
                for n, piece in enumerate(pieces[1:], 2):
                    task.batches.append(
                        ZoneAMigrationBatch(
                            number=n, anchor_json=json.dumps(piece.anchor()), stage="pending"
                        )
                    )
                task.stage = "planned"
                task.batch_plan_sha256 = digest
            task.outstanding_call_id = None
        self.limited_call = None
        if replacement:
            self.digest = replacement[2]

    def _send(
        self, session, task, number, stage, role, model_name, request_sha256, *, reservation=None
    ):
        call_id = uuid4().hex
        task.outstanding_call_id = call_id
        task.updated_at = datetime.now(UTC)
        session.add(
            ZoneAMigrationCall(
                call_id=call_id,
                task_id=self.task_id,
                batch_number=number,
                stage=stage,
                role=role,
                model_name=model_name,
                request_sha256=request_sha256,
                state="sent",
                response_json=json.dumps(reservation) if reservation else None,
                created_at=task.updated_at,
                updated_at=task.updated_at,
            )
        )
        return call_id

    def _retry_call(
        self,
        session,
        task,
        call_id,
        number,
        stage,
        role,
        model_name,
        request_sha256,
        *,
        error,
        retry_marker=None,
    ):
        self._resolve(session, task, call_id, error=error, retry_marker=retry_marker)
        return self._send(session, task, number, stage, role, model_name, request_sha256)

    def _resolve(
        self, session, task, call_id, *, encoded=None, error=None, keep=False, retry_marker=None
    ):
        if task.outstanding_call_id != call_id:
            raise Superseded
        receipt = session.get(ZoneAMigrationCall, call_id)
        if not receipt or receipt.task_id != self.task_id or receipt.state != "sent":
            raise Superseded
        receipt.state = "succeeded" if error is None else "failed"
        if error == "MODEL_RESULT_UNKNOWN":
            receipt.state = "unknown"
        elif not keep:
            task.outstanding_call_id = None
        if error == "MIGRATION_MODEL_INVALID_JSON" and encoded is None:
            receipt.response_json = self._retry_marker()
        else:
            receipt.response_json = retry_marker if retry_marker is not None else encoded
        receipt.error_code = error
        receipt.updated_at = task.updated_at = datetime.now(UTC)
        self.last_observed_id = call_id
        return receipt

    def _node_meta(self, row):
        key = row.call_id, row.state, row.error_code
        body_hash = sha256((row.response_json or "").encode("utf-8", "surrogatepass")).hexdigest()
        signature = (
            row.batch_number,
            row.stage,
            row.role,
            row.model_name,
            row.request_sha256,
            body_hash,
        )
        cached = self._call_meta_cache.get(key)
        if cached is not None:
            previous, data = cached
            if signature != previous:
                raise ValueError("CHANGED_RECEIPT")
            return data
        data = _decode_node(
            row, row.response_json, self.attempt, strict_restrictions=self.strict_restrictions
        )
        if data["kind"] == "success" and not isinstance(data.pop("answer"), dict):
            raise ValueError("INVALID_ANSWER")
        self._call_meta_cache[key] = signature, data
        return data

    def repair_calls_used(self, number, *, before_plan=None):
        """Restore the packing budget at plan entry when replaying its own waves."""
        call = ZoneAMigrationCall
        with self.factory() as session:
            rows = session.execute(
                select(
                    call.call_id,
                    call.batch_number,
                    call.stage,
                    call.role,
                    call.model_name,
                    call.request_sha256,
                    call.state,
                    call.error_code,
                    call.response_json,
                )
                .where(
                    call.task_id == self.task_id,
                    call.batch_number == number,
                    call.stage.startswith("repair"),
                )
                .execution_options(yield_per=32)
            )
            used = 0
            for row in rows:
                try:
                    meta = self._node_meta(row)
                except (KeyError, TypeError, ValueError, IndexError, AttributeError) as exc:
                    raise DualModelCallError(
                        stage="repair", code="CHECKPOINT_INCOMPLETE", message="已保存的执行节点无效"
                    ) from exc
                if before_plan and before_plan.items() <= meta.items():
                    continue
                used += 1
            return used

    def lookup_node(
        self,
        session,
        task,
        number,
        stage,
        role,
        model,
        prepare_request,
        node_call,
        validate,
        tokens_state=None,
        blocked_state: set[str] | None = None,
        prior_retries: list | None = None,
        escalation_spec=None,
    ):
        pending = pending_reason = None
        if task.outstanding_call_id:
            raise Superseded
        call = ZoneAMigrationCall
        rows = session.execute(
            select(
                call.call_id,
                call.batch_number,
                call.stage,
                call.role,
                call.model_name,
                call.request_sha256,
                call.state,
                call.error_code,
                call.response_json,
            )
            .filter_by(task_id=self.task_id)
            .order_by(ZoneAMigrationCall.created_at, ZoneAMigrationCall.call_id)
            .execution_options(yield_per=32)
        )
        charges = _Reservations()
        found = None
        retries = {}
        json_retries = set()
        node_json_retries = set()
        retry_chain = []
        retry_reasons = {}
        latest_retry_reason = None
        expected_by_batch = {}
        live = set()
        has_later = has_descendants = False
        cur_rank = _stage_rank(stage)
        latest = None
        tracked_chain = self.strict_restrictions and stage.startswith(("extract", "repair"))
        reservation, check, _ = prepare_request()
        root, _, wave = reservation["root"].rpartition("_w")
        try:
            for row in rows:
                latest = row.call_id
                if row.state == "sent":
                    raise Superseded
                live.add((row.call_id, row.state, row.error_code))
                data = self._node_meta(row)
                if (
                    self.strict_restrictions
                    and row.state != "unknown"
                    and not _is_unledgered_ledger_failure(row, data)
                ):
                    body_hash = self._call_meta_cache[(row.call_id, row.state, row.error_code)][0][
                        5
                    ]
                    expected_by_batch.setdefault(row.batch_number or 1, {})[row.call_id] = [
                        row.stage,
                        data["kind"],
                        data["node_digest"],
                        data.get("_blocked_sources"),
                        data.get("_restriction_sha256"),
                        body_hash,
                    ]
                if (
                    data["kind"] == "validation_retry"
                    and row.error_code == "MIGRATION_MODEL_INVALID_JSON"
                ):
                    if data["task_attempt"] in json_retries:
                        raise ValueError
                    json_retries.add(data["task_attempt"])
                    node_json_retries.add((data["task_attempt"], data["node_digest"]))
                charges.charge(data["accounting"], row.stage, number and row.batch_number == number)
                same_tree = (data["root"], row.role) == (reservation["root"], role)
                same = same_tree and data["path"] == reservation["path"]
                row_rank = _stage_rank(row.stage)
                if same_tree and data["path"] > reservation["path"]:
                    has_later = True
                    has_descendants |= data["path"].startswith(reservation["path"])
                elif root and role == row.role:
                    other, _, index = data["root"].rpartition("_w")
                    if root == other and int(index) > int(wave):
                        has_later = True
                if (
                    cur_rank >= 0
                    and row_rank >= 0
                    and (
                        (row_rank == 6 and cur_rank < 6)
                        or (row_rank == 5 and cur_rank < 5)
                        or (cur_rank == 0 and row_rank >= 1)
                        or (number > 0 and row.batch_number == number and row_rank > cur_rank)
                        or (
                            cur_rank >= 1
                            and cur_rank < 5
                            and row_rank >= 1
                            and row_rank < 5
                            and 1 <= number < row.batch_number
                        )
                        or (cur_rank == 5 and row_rank == 5 and 1 <= number < row.batch_number)
                    )
                ):
                    has_later = True
                if (
                    not same
                    and data["node_digest"] != reservation["node_digest"]
                    and row.request_sha256 != reservation["request_sha256"]
                ):
                    continue
                fallback = data.get("tier") == "escalation"
                direct_repair = (
                    fallback
                    and not pending
                    and not retry_chain
                    and row.stage.startswith("repair")
                    and data.get("parent_call_id") == "direct_repair"
                    and escalation_spec is not None
                )
                if fallback != (bool(pending) or direct_repair):
                    raise ValueError("INVALID_PARENT")
                reason = retry_reasons.get(data["task_attempt"])
                if fallback:
                    try:
                        reservation, check, _ = prepare_request(
                            retry_reason=reason if direct_repair else pending_reason,
                            parent="direct_repair" if direct_repair else pending,
                        )
                    except DualModelCallError as exc:
                        raise ValueError("INVALID_ESCALATION_REQUEST") from exc
                    if not direct_repair:
                        pending = None
                else:
                    reservation, check, _ = _prepare_with_retry_reason(prepare_request, reason)
                if (
                    found
                    or not set(data.get("_blocked_sources", ())) <= node_call.allowed_sources
                    or row.request_sha256 != reservation["request_sha256"]
                    or (row.batch_number, row.stage, row.role, row.model_name)
                    != (number, stage, role, reservation["model"])
                    or any(
                        type(data[k]) is not type(v) or data[k] != v
                        for k, v in reservation.items()
                        if k not in ("kind", "task_attempt")
                    )
                ):
                    raise ValueError
                kind = data["kind"]
                if row.state == "unknown" and data["task_attempt"] < self.attempt:
                    continue
                if tracked_chain and data.get("_prior_retries") != retry_chain:
                    raise ValueError
                if kind == "success" and row.state == "succeeded" and row.error_code is None:
                    found = row, data
                elif row.state != "failed" or not row.error_code:
                    raise ValueError
                elif kind == "escalation_pending":
                    attempt = data["task_attempt"]
                    diag_reason = (
                        data["diagnostic"].get("reason")
                        if isinstance(data.get("diagnostic"), dict)
                        else None
                    )
                    if (
                        not escalation_spec
                        or data["escalation_model"] != escalation_spec.model
                        or data["escalation_fingerprint"] != escalation_spec.config_fingerprint
                        or data.get("_blocked_sources")
                        or data.get("_redaction_tokens")
                        or diag_reason in {"physical_leak", "sensitive_content"}
                        or (row.error_code == "MODEL_RESPONSE_INVALID" and not retries.get(attempt))
                        or (
                            row.error_code == "MIGRATION_MODEL_INVALID_JSON"
                            and (attempt, data["node_digest"]) not in node_json_retries
                        )
                    ):
                        raise ValueError("INVALID_ESCALATION_PARENT")
                    pending = row.call_id
                    retry_chain.append([pending, row.error_code, data["_restriction_sha256"]])
                    pending_reason = _repair_retry_reason(stage, row.error_code, data) or reason
                elif kind == "validation_retry":
                    if (
                        type(data["attempt"]) is not int
                        or data["attempt"] != 1
                        or ("invalid_response_retry_attempt" in data)
                        != (row.error_code == "MODEL_RESPONSE_INVALID")
                        or ("invalid_json_retry_attempt" in data)
                        != (row.error_code == "MIGRATION_MODEL_INVALID_JSON")
                    ):
                        raise ValueError
                    if row.error_code == "MODEL_RESPONSE_INVALID":
                        attempt = data["task_attempt"]
                        invalid = retries[attempt] = retries.get(attempt, 0) + 1
                        if (
                            type(data["invalid_response_retry_attempt"]) is not int
                            or data["invalid_response_retry_attempt"] != data["task_attempt"]
                            or invalid >= MAX_VALIDATION_ATTEMPTS_PER_NODE
                            or data["attempt"] != invalid
                        ):
                            raise ValueError
                    elif (
                        row.error_code != "MIGRATION_MODEL_INVALID_JSON"
                        or type(data["invalid_json_retry_attempt"]) is not int
                        or data["invalid_json_retry_attempt"] != data["task_attempt"]
                    ):
                        raise ValueError
                    reason = _repair_retry_reason(
                        stage, row.error_code, data, legacy=not self.strict_restrictions
                    )
                    if reason is not None:
                        latest_retry_reason = retry_reasons[data["task_attempt"]] = reason
                    if tracked_chain:
                        retry_chain.append(
                            [row.call_id, row.error_code, data["_restriction_sha256"]]
                        )
                elif kind == "split":
                    if (
                        data["reason"] != row.error_code
                        or not data["children"]
                        or canonical_bytes(data["children"])
                        != canonical_bytes(node_call.children())
                        or not (
                            (
                                row.error_code == "MIGRATION_MODEL_OUTPUT_LIMIT"
                                and data["capacity_reason"] in CAPACITY_REASONS
                            )
                            or (
                                row.error_code == "MODEL_RESPONSE_INVALID"
                                and (
                                    fallback
                                    or retries.get(data["task_attempt"], 0)
                                    == MAX_VALIDATION_ATTEMPTS_PER_NODE - 1
                                )
                                and data["capacity_reason"] is None
                            )
                        )
                    ):
                        raise ValueError
                    found = row, data
                elif kind == "terminal" and data["reason"] == row.error_code:
                    if (
                        (
                            row.error_code == "MODEL_RESPONSE_INVALID"
                            and (
                                (
                                    not fallback
                                    and retries.get(data["task_attempt"], 0)
                                    != MAX_VALIDATION_ATTEMPTS_PER_NODE - 1
                                )
                                or bool(node_call.children())
                            )
                        )
                        or (
                            row.error_code == "MIGRATION_MODEL_OUTPUT_LIMIT"
                            and data.get("capacity_reason") in CAPACITY_REASONS
                            and bool(node_call.children())
                        )
                        or (
                            row.error_code == "MIGRATION_MODEL_INVALID_JSON"
                            and (
                                (not fallback and data["task_attempt"] not in json_retries)
                                or type(data.get("invalid_json_retry_attempt")) is not int
                                or data["invalid_json_retry_attempt"] != data["task_attempt"]
                            )
                        )
                        or (
                            row.error_code != "MIGRATION_MODEL_INVALID_JSON"
                            and "invalid_json_retry_attempt" in data
                        )
                    ):
                        raise ValueError
                    if (
                        local_repair_failure(row.error_code, data)
                        or data["task_attempt"] == self.attempt
                        or row.error_code
                        in {
                            "MODEL_USAGE_OVERRUN",
                            "MIGRATION_BUDGET_EXHAUSTED",
                        }
                    ):
                        found = row, data
                else:
                    raise ValueError
                if blocked_state is not None:
                    blocked_state.update(data.get("_blocked_sources", ()))
                if tokens_state is not None:
                    for tokens in data.get("_redaction_tokens", ()):
                        if tokens not in tokens_state:
                            tokens_state.append(tokens)
            self.last_observed_id = latest
            if self.strict_restrictions:
                batch_numbers = set()
                for batch_number, verified_json in session.execute(
                    select(ZoneAMigrationBatch.number, ZoneAMigrationBatch.verified_json).filter_by(
                        task_id=self.task_id
                    )
                ):
                    batch_numbers.add(batch_number)
                    expected = expected_by_batch.get(batch_number, {})
                    if verified_json is None:
                        if expected:
                            raise ValueError("INVALID_LEDGER")
                        continue
                    ledger = json.loads(verified_json)
                    entries = ledger.get("_restriction_ledger")
                    if (
                        not isinstance(ledger, dict)
                        or set(ledger) != {"_restriction_ledger"}
                        or not isinstance(entries, dict)
                        or entries != expected
                    ):
                        raise ValueError("INVALID_LEDGER")
                if not expected_by_batch.keys() <= batch_numbers:
                    raise ValueError("INVALID_LEDGER")
            if found is None and pending:
                try:
                    prepare_request(retry_reason=pending_reason, parent=pending)
                except DualModelCallError as exc:
                    if exc.code != "MODEL_WINDOW_EXCEEDED" or self._call_meta_cache.keys() - live:
                        raise ValueError("INVALID_PENDING") from exc
                    if has_descendants and not node_call.children():
                        raise ValueError("MISSING_RECEIPT") from None
                    if has_later and not has_descendants and node_call.children():
                        raise ValueError("MISSING_RECEIPT") from None
                    raise
            elif found is None and (retry_chain or latest_retry_reason is not None):
                if self._call_meta_cache.keys() - live:
                    raise ValueError("MISSING_RECEIPT")
                try:
                    current_reason = retry_reasons.get(self.attempt)
                    _prepare_with_retry_reason(prepare_request, current_reason)
                    if (
                        latest_retry_reason is not None
                        and latest_retry_reason != current_reason
                        and (
                            has_descendants
                            or (
                                has_later
                                and stage.startswith("repair")
                                and not node_call.children()
                            )
                        )
                    ):
                        _prepare_with_retry_reason(prepare_request, latest_retry_reason)
                except DualModelCallError as exc:
                    if exc.code != "MODEL_WINDOW_EXCEEDED":
                        raise
                    if has_descendants and not node_call.children():
                        raise ValueError("MISSING_RECEIPT") from None
                    if has_later and not has_descendants and node_call.children():
                        raise ValueError("MISSING_RECEIPT") from None
                    raise
            kind = found[1]["kind"] if found else None
            if (
                self._call_meta_cache.keys() - live
                or (
                    has_later
                    and kind not in {"success", "split"}
                    and not (
                        kind == "terminal" and local_repair_failure(found[0].error_code, found[1])
                    )
                )
                or (has_descendants and kind != "split")
            ):
                raise ValueError("MISSING_RECEIPT")
            if found:
                row, data = found
                if data["kind"] == "split":
                    raise SplitNode
                if data["kind"] == "terminal":
                    error = DualModelCallError(
                        stage=stage, code=row.error_code, message="模型调用已终止"
                    )
                    error.call_id = row.call_id
                    raise error
                answer = json.loads(row.response_json)["answer"]
                return row.call_id, answer
        except (KeyError, TypeError, ValueError, IndexError, AttributeError) as exc:
            error = DualModelCallError(
                stage=stage, code="CHECKPOINT_INCOMPLETE", message="已保存的执行节点无效"
            )
            if prior := latest_migration_call(session, self.task_id):
                error.call_id = prior.call_id
            raise error from exc
        if prior_retries is not None:
            prior_retries[:] = retry_chain
        if pending:
            reservation, check, _ = prepare_request(retry_reason=pending_reason, parent=pending)
        else:
            direct_entry = None
            if (
                not retry_chain
                and stage.startswith("repair")
                and role == "primary"
                and escalation_spec
                and escalation_spec.stage1_task_cap > 0
                and self._can_escalate(
                    session,
                    {"node_digest": node_digest(self.digest, node_call.node)},
                    escalation_spec.stage1_task_cap,
                    None,
                )
            ):
                direct_entry = prepare_request(
                    defer_error=True,
                    retry_reason=retry_reasons.get(self.attempt),
                    parent="direct_repair",
                )
            if direct_entry is not None:
                reservation, check, _ = direct_entry
            else:
                reservation, check, _ = _prepare_with_retry_reason(
                    prepare_request, retry_reasons.get(self.attempt)
                )
        check()
        charges.charge(reservation["accounting"], stage, number)
        if not charges.fits(self.limits):
            error = DualModelCallError(
                stage=stage,
                code="MIGRATION_BUDGET_EXHAUSTED",
                message="迁移调用或累计预留预算已用尽",
            )
            error.call_id = latest
            raise error
        return None

    def confirm_split(self, node_call, exc, marker):
        if (
            exc.code == "MODEL_RESPONSE_INVALID"
            or (
                exc.code == "MIGRATION_MODEL_OUTPUT_LIMIT"
                and exc.capacity_reason in CAPACITY_REASONS
            )
        ) and (children := node_call.children()):
            marker.update(kind="split", children=children, capacity_reason=exc.capacity_reason)

    def _can_escalate(self, session, marker, cap, exc_code=None):
        pending = set()
        used = 0
        had_node_retry = False
        for cid, state, error_code, encoded in session.execute(
            select(
                ZoneAMigrationCall.call_id,
                ZoneAMigrationCall.state,
                ZoneAMigrationCall.error_code,
                ZoneAMigrationCall.response_json,
            )
            .filter_by(task_id=self.task_id)
            .order_by(ZoneAMigrationCall.created_at, ZoneAMigrationCall.call_id)
            .execution_options(yield_per=32)
        ):
            if not encoded:
                continue
            cached = self._call_meta_cache.get((cid, state, error_code))
            saved = cached[1] if cached is not None else json.loads(encoded)
            if (
                exc_code is not None
                and saved.get("kind") == "validation_retry"
                and error_code == exc_code
                and saved.get("task_attempt") == self.attempt
                and saved.get("node_digest") == marker["node_digest"]
            ):
                had_node_retry = True
            if saved.get("kind") == "escalation_pending":
                pending.add(cid)
            if saved.get("tier") == "escalation":
                pending.discard(saved["parent_call_id"])
                used += 1
                if (
                    saved["task_attempt"] == self.attempt
                    and saved["node_digest"] == marker["node_digest"]
                ):
                    return False
                if used >= cap:
                    return False
        if exc_code is not None and not had_node_retry:
            return False
        return used + len(pending) < cap

    def _retry_node(
        self,
        call_id,
        prior,
        exc,
        new_tokens=(),
        blocked_state: set[str] | None = None,
        prior_retries=(),
        *,
        escalation=None,
    ):
        if not isinstance(exc, DualModelCallError) or exc.code not in {
            "MODEL_RESPONSE_INVALID",
            "MIGRATION_MODEL_INVALID_JSON",
        }:
            return False
        with self.factory.begin() as session:
            task = self.lock(session)
            row = session.get(ZoneAMigrationCall, call_id)
            if task.outstanding_call_id != call_id or not row or row.state != "sent":
                raise Superseded
            marker = json.loads(row.response_json)
            if marker.get("tier") == "escalation":
                return False
            if escalation:
                if not self._can_escalate(session, marker, escalation.stage1_task_cap, exc.code):
                    return False
            elif exc.code == "MIGRATION_MODEL_INVALID_JSON":
                if self._retry_used(session):
                    return False
                marker.update(invalid_json_retry_attempt=self.attempt)
            else:
                previous = session.scalars(
                    select(ZoneAMigrationCall.response_json).filter_by(
                        task_id=self.task_id,
                        batch_number=row.batch_number,
                        stage=row.stage,
                        role=row.role,
                        error_code=exc.code,
                    )
                )
                if any(
                    data["task_attempt"] == self.attempt
                    and data["node_digest"] == marker["node_digest"]
                    for data in map(json.loads, previous)
                ):
                    return False
                marker.update(invalid_response_retry_attempt=self.attempt)
            _record_restrictions(
                marker,
                blocked_state,
                new_tokens,
                strict=self.strict_restrictions,
                prior_retries=prior_retries,
            )
            diagnostic = _diagnostic(exc)
            if escalation:
                marker.update(
                    kind="escalation_pending",
                    reason=exc.code,
                    diagnostic=diagnostic,
                    escalation_model=escalation.model,
                    escalation_fingerprint=escalation.config_fingerprint,
                )
            else:
                marker.update(
                    kind="validation_retry",
                    attempt=1,
                    reason=exc.code,
                    diagnostic=diagnostic,
                    error_types=[diagnostic["reason"]],
                )
            ledger_error = None
            if not self._ledger_valid(session, row.batch_number):
                ledger_error = self._resolve_ledger_failure(
                    session,
                    task,
                    call_id,
                    row.stage,
                    prior,
                    prior_retries=prior_retries,
                    blocked=blocked_state,
                    tokens=new_tokens,
                )
            else:
                receipt = self._resolve(
                    session, task, call_id, error=exc.code, encoded=json.dumps(marker)
                )
                self._record_ledger(session, row.batch_number, receipt, marker)
                self._node_meta(receipt)
                task.stage = prior
        if ledger_error is not None:
            raise ledger_error
        return True

    def invoke_node(
        self,
        number,
        stage,
        role,
        model,
        prepare_request,
        validate,
        sanitize,
        node_call,
        tokens_state=None,
        blocked_state: set[str] | None = None,
        prepare_escalation=None,
        escalation_spec=None,
    ):
        initial = len(tokens_state or ())
        prepared = {}
        children_ready = False
        children_cache = None

        def get_children():
            nonlocal children_ready, children_cache
            if not children_ready:
                children_cache = node_call.children()
                children_ready = True
            return children_cache

        def locked_children():
            if not children_ready:
                raise _NeedsPrewarm(children=True)
            return children_cache

        selected_reason = selected_parent = None

        def prepare(*, locked=False, defer_error=False, retry_reason=None, parent=None):
            nonlocal selected_reason, selected_parent
            if locked:
                selected_reason, selected_parent = retry_reason, parent
            count = len(tokens_state or ())
            cache_key = count, retry_reason, parent
            if cache_key not in prepared:
                if locked:
                    raise _NeedsPrewarm(tokens=tuple(tokens_state or ()))
                try:
                    digest, check, call, size = _prepare_with_retry_reason(
                        prepare_escalation if parent else prepare_request, retry_reason
                    )
                    esc = escalation_spec if parent else None
                    reservation = node_call.reservation(
                        self.digest, digest, self.attempt, size, escalation=esc, parent=parent
                    )
                    reservation.update(
                        stage=stage, role=role, model=esc.model if esc else model, batch=number
                    )
                    prepared[cache_key] = reservation, check, call
                except DualModelCallError as exc:
                    if not defer_error or exc.code != "MODEL_WINDOW_EXCEEDED":
                        raise
                    prepared[cache_key] = exc
            entry = prepared[cache_key]
            if isinstance(entry, DualModelCallError):
                if defer_error:
                    return None
                raise entry
            return entry

        def prewarm():
            with self.factory() as session:
                persisted = list(
                    session.execute(
                        select(
                            ZoneAMigrationCall.call_id,
                            ZoneAMigrationCall.state,
                            ZoneAMigrationCall.error_code,
                            ZoneAMigrationCall.response_json,
                        )
                        .filter_by(
                            task_id=self.task_id, batch_number=number, stage=stage, role=role
                        )
                        .order_by(ZoneAMigrationCall.created_at, ZoneAMigrationCall.call_id)
                    )
                )
            snapshot = list(tokens_state) if tokens_state is not None else None
            try:
                prepare(defer_error=True)
                reasons = {}
                for cid, row_state, row_error_code, encoded in persisted:
                    if row_state == "unknown" or not encoded:
                        continue
                    try:
                        data = json.loads(encoded)
                    except ValueError:
                        continue
                    if (
                        not isinstance(data, dict)
                        or data.get("root") != node_call.node.root_id
                        or data.get("path") != node_call.node.path
                    ):
                        continue
                    if data.get("kind") == "split" or (
                        data.get("kind") == "terminal"
                        and (
                            data.get("reason") == "MODEL_RESPONSE_INVALID"
                            or (
                                data.get("reason") == "MIGRATION_MODEL_OUTPUT_LIMIT"
                                and isinstance(data.get("capacity_reason"), str)
                                and data.get("capacity_reason") in CAPACITY_REASONS
                            )
                        )
                    ):
                        get_children()
                    if tokens_state is not None and data.get("kind") in (
                        "validation_retry",
                        "escalation_pending",
                        "terminal",
                    ):
                        raw_tokens = data.get("_redaction_tokens")
                        if isinstance(raw_tokens, list):
                            grew = False
                            for tok in raw_tokens:
                                if valid_redaction_tokens(tok) and tok not in tokens_state:
                                    tokens_state.append(tok)
                                    grew = True
                            if grew and prepare(defer_error=True) is None:
                                get_children()
                    if (
                        data.get("kind") == "escalation_pending"
                        and prepare_escalation
                        and type(data.get("task_attempt")) is int
                    ):
                        reason = _repair_retry_reason(stage, row_error_code, data) or reasons.get(
                            data.get("task_attempt")
                        )
                        if prepare(defer_error=True, retry_reason=reason, parent=cid) is None:
                            get_children()
                    if data.get("kind") == "validation_retry":
                        reason = _repair_retry_reason(
                            stage, row_error_code, data, legacy=not self.strict_restrictions
                        )
                        if reason is not None:
                            if type(data.get("task_attempt")) is int:
                                reasons[data["task_attempt"]] = reason
                            if prepare(defer_error=True, retry_reason=reason) is None:
                                get_children()
                if (
                    stage.startswith("repair")
                    and role == "primary"
                    and prepare_escalation
                    and escalation_spec
                ):
                    prepare(defer_error=True, parent="direct_repair")
            finally:
                if tokens_state is not None and snapshot is not None:
                    tokens_state[:] = snapshot

        locked_node_call = replace(node_call, children=locked_children)
        locked_prepare = partial(prepare, locked=True)
        prewarm()

        while True:
            selected_reason = selected_parent = None
            prepare(defer_error=True)
            if tokens_state is not None:
                del tokens_state[initial:]
            prepare(defer_error=True)
            prior_retries = []
            cached = None
            try:
                with self.factory.begin() as session:
                    task = self.lock(session)
                    cached = self.lookup_node(
                        session,
                        task,
                        number,
                        stage,
                        role,
                        model,
                        locked_prepare,
                        locked_node_call,
                        validate,
                        tokens_state,
                        blocked_state,
                        prior_retries,
                        escalation_spec if prepare_escalation else None,
                    )
                    if cached is None:
                        reservation, _, call = locked_prepare(
                            retry_reason=selected_reason, parent=selected_parent
                        )
                        prior = task.stage
                        task.stage = _active_stage(stage)
                        call_id = self._send(
                            session,
                            task,
                            number,
                            stage,
                            role,
                            reservation["model"],
                            reservation["request_sha256"],
                            reservation=reservation,
                        )
            except _NeedsPrewarm as miss:
                if miss.children:
                    get_children()
                else:
                    snapshot = list(tokens_state or ())
                    try:
                        if tokens_state is not None:
                            tokens_state[:] = miss.tokens
                        if (
                            prepare(
                                defer_error=True,
                                retry_reason=selected_reason,
                                parent=selected_parent,
                            )
                            is None
                        ):
                            get_children()
                    finally:
                        if tokens_state is not None:
                            tokens_state[:] = snapshot
                prewarm()
                continue
            if cached is not None:
                cached_id, answer = cached
                try:
                    validate(answer)
                except (KeyError, TypeError, ValueError, IndexError, AttributeError) as exc:
                    error = DualModelCallError(
                        stage=stage, code="CHECKPOINT_INCOMPLETE", message="已保存的执行节点无效"
                    )
                    error.call_id = self.last_observed_id or cached_id
                    raise error from exc
                self.last_success_id = cached_id
                return answer
            before = len(tokens_state or ())
            call_private = set()
            new_blocked = set()
            try:
                reply = call(call_id)
                try:
                    if not isinstance(reply, dict):
                        raise TypeError
                    if sanitize:
                        reply = sanitize(
                            reply,
                            rejected_values=call_private,
                            blocked_sources=new_blocked,
                            digest=reservation["node_digest"],
                        )
                    validate(reply)
                    marker = dict(reservation, kind="success", answer=reply)
                    _record_restrictions(
                        marker,
                        new_blocked,
                        strict=self.strict_restrictions,
                        prior_retries=prior_retries,
                    )
                    _validate_attribution(marker, strict_restrictions=self.strict_restrictions)
                    encoded = json.dumps(
                        marker,
                        ensure_ascii=False,
                        allow_nan=False,
                    )
                    encoded.encode("utf-8")
                    if new_blocked:
                        blocked_state.update(new_blocked)
                except (ValueError, TypeError, KeyError, IndexError) as exc:
                    raise DualModelCallError(
                        stage=stage, code="MODEL_RESPONSE_INVALID", message="模型响应不完整"
                    ) from exc
            except Superseded:
                raise
            except Exception as exc:
                new_tokens = []
                if tokens_state is not None:
                    del tokens_state[before:]
                    blocked_state.update(new_blocked)
                    if call_private and new_blocked:
                        salt = rejection_salt(
                            "marker", reservation["node_digest"], sorted(new_blocked)
                        )
                        tok = redaction_tokens(salt, call_private)
                        if valid_redaction_tokens(tok):
                            new_tokens = [tok]
                            if tok not in tokens_state:
                                tokens_state.extend(new_tokens)
                if (
                    selected_parent
                    and isinstance(exc, DualModelCallError)
                    and exc.code == "MIGRATION_MODEL_OUTPUT_LIMIT"
                    and exc.capacity_reason == "response_bytes"
                ):
                    exc.capacity_reason = "content_bytes"
                retry_args = (call_id, prior, exc, new_tokens, new_blocked, prior_retries)
                if self._retry_node(*retry_args):
                    continue
                if (
                    role == "primary"
                    and stage.startswith(("extract", "repair"))
                    and self.strict_restrictions
                    and prepare_escalation
                    and escalation_spec
                    and not selected_parent
                    and isinstance(exc, DualModelCallError)
                    and exc.code in {"MODEL_RESPONSE_INVALID", "MIGRATION_MODEL_INVALID_JSON"}
                    and not call_private
                    and not new_blocked
                ):
                    diag = _diagnostic(exc)
                    diag_reason = diag.get("reason")
                    next_reason = (
                        _repair_retry_reason(
                            stage,
                            exc.code,
                            {"diagnostic": diag},
                            legacy=not self.strict_restrictions,
                        )
                        or selected_reason
                    )
                    if (
                        diag_reason not in {"physical_leak", "sensitive_content"}
                        and prepare(defer_error=True, retry_reason=next_reason, parent=call_id)
                        is not None
                        and self._retry_node(*retry_args, escalation=escalation_spec)
                    ):
                        continue
                raise self._failure(
                    call_id,
                    stage,
                    exc,
                    prior_stage=prior,
                    diagnostics=True,
                    node_call=node_call,
                    new_tokens=new_tokens,
                    blocked_state=new_blocked,
                    prior_retries=prior_retries,
                ) from None
            ledger_error = None
            with self.factory.begin() as session:
                task = self.lock(session)
                if not self._ledger_valid(session, number):
                    marker_tokens = []
                    if new_blocked and call_private:
                        salt = rejection_salt(
                            "marker", reservation["node_digest"], sorted(new_blocked)
                        )
                        tok = redaction_tokens(salt, call_private)
                        if valid_redaction_tokens(tok):
                            marker_tokens = [tok]
                    ledger_error = self._resolve_ledger_failure(
                        session,
                        task,
                        call_id,
                        stage,
                        prior,
                        prior_retries=prior_retries,
                        blocked=new_blocked,
                        tokens=marker_tokens,
                    )
                else:
                    receipt = self._resolve(session, task, call_id, encoded=encoded)
                    self._record_ledger(session, number, receipt, marker)
                    self._node_meta(receipt)
                    task.stage = prior
            if ledger_error is not None:
                raise ledger_error
            self.last_success_id = call_id
            return reply

    def _failure(
        self,
        call_id,
        stage,
        exc,
        *,
        legacy=False,
        prior_stage=None,
        diagnostics=False,
        node_call=None,
        new_tokens=(),
        blocked_state: set[str] | None = None,
        prior_retries=(),
    ):
        if (
            not isinstance(exc, DualModelCallError)
            or exc.code == "MIGRATION_MODEL_UNREACHABLE"
            or "TIMEOUT" in exc.code
        ):
            exc = DualModelCallError(
                stage=stage,
                code="MODEL_RESULT_UNKNOWN",
                message="外部调用尚未确认，请核对网关记录后重试",
            )
        exc.call_id = call_id
        if legacy and exc.code == "MIGRATION_MODEL_OUTPUT_LIMIT":
            self.limited_call = call_id
        encoded = None
        if diagnostics and not legacy and exc.code != "MODEL_RESULT_UNKNOWN":
            payload = {"diagnostic": _diagnostic(exc)}
            if exc.code == "MIGRATION_MODEL_INVALID_JSON":
                payload["invalid_json_retry_attempt"] = self.attempt
            encoded = json.dumps(payload)
        if node_call and (
            exc.code == "MODEL_RESPONSE_INVALID"
            or (
                exc.code == "MIGRATION_MODEL_OUTPUT_LIMIT"
                and exc.capacity_reason in CAPACITY_REASONS
            )
        ):
            node_call.children()
        with self.factory.begin() as session:
            task = self.lock(session)
            if node_call:
                row = session.get(ZoneAMigrationCall, call_id)
                if task.outstanding_call_id != call_id or not row or row.state != "sent":
                    raise Superseded
                marker = json.loads(row.response_json)
                marker.update(
                    kind="sent" if exc.code == "MODEL_RESULT_UNKNOWN" else "terminal",
                    reason=exc.code,
                    capacity_reason=exc.capacity_reason,
                    **(json.loads(encoded) if encoded else {}),
                )
                if marker["kind"] == "terminal":
                    _record_restrictions(
                        marker,
                        blocked_state,
                        new_tokens,
                        strict=self.strict_restrictions,
                        prior_retries=prior_retries,
                    )
                    self.confirm_split(node_call, exc, marker)
                encoded = json.dumps(marker, allow_nan=False)
            if (
                node_call
                and marker["kind"] in ("terminal", "split")
                and not self._ledger_valid(session, row.batch_number)
            ):
                preserve_marker = (
                    marker["kind"] == "split"
                    or exc.code in {"MODEL_USAGE_OVERRUN", "MIGRATION_BUDGET_EXHAUSTED"}
                    or local_repair_failure(exc.code, marker)
                    or bool(blocked_state)
                    or bool(new_tokens)
                )
                if preserve_marker:
                    receipt = self._resolve(session, task, call_id, error=exc.code, encoded=encoded)
                    self._node_meta(receipt)
                    if prior_stage is not None:
                        task.stage = prior_stage
                    err = DualModelCallError(
                        stage=stage, code="CHECKPOINT_INCOMPLETE", message="限制账本不完整"
                    )
                    err.call_id = call_id
                    return err
                return self._resolve_ledger_failure(
                    session, task, call_id, stage, prior_stage, prior_retries=prior_retries
                )
            receipt = self._resolve(
                session, task, call_id, error=exc.code, keep=legacy, encoded=encoded
            )
            if node_call:
                if marker["kind"] in ("terminal", "split"):
                    self._record_ledger(session, receipt.batch_number, receipt, marker)
                self._node_meta(receipt)
            if prior_stage is not None:
                task.stage = prior_stage
        if node_call and marker["kind"] == "split":
            return SplitNode()
        return exc

    def invoke_call(
        self,
        number: int,
        stage: str,
        role: str,
        model_name: str,
        request_sha256: str,
        check_fn: Callable[[], None],
        call_fn: Callable[[str], Record],
        *,
        validate_fn=None,
        sanitize_fn: Callable[[Record], Record] | None = None,
        diagnostics=False,
        node_call: NodeCall | None = None,
        prepare_request=None,
        tokens_state=None,
        blocked_state: set[str] | None = None,
        prepare_escalation=None,
        escalation_spec=None,
    ) -> Record:
        if node_call:
            return self.invoke_node(
                number,
                stage,
                role,
                model_name,
                prepare_request,
                validate_fn,
                sanitize_fn,
                node_call,
                tokens_state,
                blocked_state,
                prepare_escalation,
                escalation_spec,
            )
        with self.factory.begin() as session:
            task = self.lock(session)
            calls = select(ZoneAMigrationCall).filter_by(task_id=self.task_id, batch_number=number)
            cached = session.scalar(
                calls.filter_by(
                    stage=stage, role=role, request_sha256=request_sha256, state="succeeded"
                )
            )
            if cached:
                try:
                    reply = json.loads(cached.response_json)
                    if not isinstance(reply, dict) or cached.model_name != model_name:
                        raise ValueError
                    if validate_fn:
                        validate_fn(reply)
                except (TypeError, ValueError, KeyError, IndexError) as exc:
                    error = DualModelCallError(
                        stage=stage, code="CHECKPOINT_INCOMPLETE", message="已保存的请求回执无效"
                    )
                    if prior := latest_migration_call(session, self.task_id):
                        error.call_id = prior.call_id
                    raise error from exc
                self.last_success_id = cached.call_id
                return reply
            if diagnostics and session.scalar(
                calls.filter_by(stage=stage, role=role, state="succeeded")
            ):
                raise DualModelCallError(
                    stage="plan",
                    code="BATCH_PLAN_CHANGED",
                    message="已冻结的请求摘要不符，请重新规划",
                )
            if task.outstanding_call_id or session.scalar(calls.filter_by(state="sent")):
                raise Superseded
            check_fn()
            prior_stage = task.stage
            task.stage = _active_stage(stage)
            call_id = self._send(session, task, number, stage, role, model_name, request_sha256)
        try:
            while True:
                try:
                    reply = call_fn(call_id)
                except DualModelCallError as error:
                    if error.code != "MIGRATION_MODEL_INVALID_JSON":
                        raise
                    with self.factory.begin() as session:
                        task = self.lock(session)
                        if self._retry_used(session):
                            raise
                        call_id = self._retry_call(
                            session,
                            task,
                            call_id,
                            number,
                            stage,
                            role,
                            model_name,
                            request_sha256,
                            error=error.code,
                        )
                    continue
                try:
                    if not isinstance(reply, dict):
                        raise TypeError
                    if sanitize_fn:
                        reply = sanitize_fn(reply)
                    if validate_fn:
                        validate_fn(reply)
                    encoded = json.dumps(reply, ensure_ascii=False, allow_nan=False)
                    break
                except (TypeError, ValueError, KeyError, IndexError) as exc:
                    with self.factory.begin() as session:
                        task = self.lock(session)
                        if self._validation_retry_used(
                            session, number, stage, role, request_sha256
                        ):
                            raise DualModelCallError(
                                stage=stage, code="MODEL_RESPONSE_INVALID", message="模型响应不完整"
                            ) from exc
                        marker = {"invalid_response_retry_attempt": self.attempt}
                        if diagnostics:
                            marker["diagnostic"] = {"reason": classify_validation_error(exc)}
                        call_id = self._retry_call(
                            session,
                            task,
                            call_id,
                            number,
                            stage,
                            role,
                            model_name,
                            request_sha256,
                            error="MODEL_RESPONSE_INVALID",
                            retry_marker=json.dumps(marker),
                        )
        except Superseded:
            raise
        except Exception as exc:
            raise self._failure(
                call_id, stage, exc, prior_stage=prior_stage, diagnostics=diagnostics
            ) from None
        with self.factory.begin() as session:
            task = self.lock(session)
            self._resolve(session, task, call_id, encoded=encoded)
            task.stage = prior_stage
        self.last_success_id = call_id
        return json.loads(encoded)

    def invoke(
        self,
        number: int,
        final: bool,
        stage: str,
        model: Model,
        payload: Record,
        call: Callable[[str], Record],
    ) -> Record:
        key = (self.task_id, number)
        generating = stage == "generate"
        active = "generating" if generating else "verifying"
        with self.factory.begin() as session:
            task = self.lock(session)
            batch = session.get(ZoneAMigrationBatch, key)
            result = batch.generated_json if generating else batch.verified_json
            if result is not None:
                return json.loads(result)
            if task.outstanding_call_id or batch.stage in {"generating", "verifying"}:
                raise Superseded
            try:
                request_hash = sha256(model.check(stage, payload)).hexdigest()
            except DualModelCallError as exc:
                if prior := latest_migration_call(session, self.task_id):
                    exc.call_id = prior.call_id
                raise
            task.stage = batch.stage = active
            call_id = self._send(session, task, number, stage, "", model.name, request_hash)

        try:
            try:
                reply = call(call_id)
            except DualModelCallError as error:
                if error.code != "MIGRATION_MODEL_INVALID_JSON":
                    raise
                with self.factory.begin() as session:
                    task = self.lock(session)
                    if self._retry_used(session):
                        raise
                    batch = session.get(ZoneAMigrationBatch, key)
                    if task.outstanding_call_id != call_id or batch.stage != active:
                        raise Superseded from error
                    call_id = self._retry_call(
                        session,
                        task,
                        call_id,
                        number,
                        stage,
                        "",
                        model.name,
                        request_hash,
                        error=error.code,
                    )
                reply = call(call_id)
            if not isinstance(reply, dict):
                raise DualModelCallError(
                    stage=stage, code="MODEL_RESPONSE_INVALID", message="模型响应不完整"
                )
            if generating and (
                reply.get("truncated")
                or any(
                    not isinstance(reply.get(field), list)
                    or not all(isinstance(value, dict) for value in reply[field])
                    for field in EMPTY
                )
            ):
                raise DualModelCallError(
                    stage=stage,
                    code="MODEL_RESPONSE_INCOMPLETE",
                    message="生成结果被截断或缺少必要列表",
                )
            field = "mentions" if generating else "verified_mentions"
            mentions = reply.get(field)
            if isinstance(mentions, list):
                mentions = [canonical_mention(item) for item in mentions]
                reply = dict(reply, **{field: mentions})
            if isinstance(mentions, list) and not all(map(valid_mention, mentions)):
                raise DualModelCallError(
                    stage=stage, code="INVALID_MENTION", message="提及缺少术语、陈述或有效分类"
                )
            encoded = json.dumps(reply, ensure_ascii=False, allow_nan=False)
        except Superseded:
            raise
        except Exception as exc:
            raise self._failure(call_id, stage, exc, legacy=True) from None

        with self.factory.begin() as session:
            task = self.lock(session)
            batch = session.get(ZoneAMigrationBatch, key)
            self._resolve(session, task, call_id, encoded=encoded)
            if generating:
                batch.generated_json = encoded
                task.stage = batch.stage = "generated"
                if final:
                    task.completed_stages_json = '["generated"]'
            else:
                batch.verified_json = encoded
                task.stage = batch.stage = "verified"
        return reply
