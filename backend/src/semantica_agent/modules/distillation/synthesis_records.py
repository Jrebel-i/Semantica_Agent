"""S16 durable operations and the last trusted result of each immutable model input."""

import logging
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from functools import cache
from hashlib import sha256
from itertools import batched
from typing import Literal
from uuid import uuid4

from sqlalchemy import JSON, ForeignKey, String, UniqueConstraint, bindparam, select, text
from sqlalchemy.orm import Mapped, load_only, mapped_column

from semantica_agent.core import llm_protocol
from semantica_agent.core.errors import AppError
from semantica_agent.core.structured_output import ProtocolErrorInfo
from semantica_agent.db.base import Base
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.documents.migrator import ProtocolRejectedError
from semantica_agent.modules.iam.usecases import _as_utc, _utc_now
from semantica_agent.request_budget import BudgetError
from semantica_agent.semantic_audit import planning
from semantica_agent.semantic_audit.diagnostics import (
    classify_validation_error,
    format_diagnostic_fields,
)

from . import budget_ledger, semantic_extract, semantic_reduce, synthesis
from .evidence_identity import Rule, parse_statement
from .evidence_ledger import Run, invalid
from .evidence_sources import reauthorize
from .public_projection import physical_restrictions
from .semantic_batches import (
    InvalidResponse,
    PolicyRejectionResponse,
    PreDispatchAppError,
    PreDispatchError,
    ResponseBudgetError,
    encoded,
    request_id,
)
from .synthesis import OutputCapacityError

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CallOutcome:
    kind: Literal["verified", "split", "terminal_invalid"]
    result: dict | None = None
    cached: bool = False
    reason: str | None = None
    node_digest: str | None = None
    children: tuple[dict, ...] = ()


@dataclass(frozen=True)
class NodeCallSpec:
    call: dict
    node: planning.RequestNode
    plan_digest: str
    harvest: Callable[[object], set[str]] | None = None
    retry_request: Callable[[object, str], bytes | None] | None = None

    def __post_init__(self):
        if (
            self.node.depth != len(self.node.path)
            or set(self.node.path) - {"L", "R"}
            or self.call["inputs"] != [item.source_id for item in self.node.owned]
        ):
            raise invalid()

    @property
    def node_digest(self):
        return planning.node_digest(self.plan_digest, self.node)

    @property
    def split_children(self):
        node = self.node
        halves = planning.bisect_items(node.owned)
        position = int("1" + node.path.replace("L", "0").replace("R", "1"), 2)
        if (
            not halves
            or node.depth >= planning.MAX_SPLIT_DEPTH
            or 2 * position + 1 > planning.MAX_TREE_NODES
        ):
            return ()
        planning.verify_subdivision_disjoint(node.owned, *halves)
        return tuple(
            dict(path=node.path + side, inputs=[item.source_id for item in half])
            for side, half in zip("LR", halves, strict=True)
        )


def _continues_escalation(attempts, index):
    if index == 0:
        return False
    parent, attempt = attempts[index - 1 : index + 1]
    return (
        attempt.get("tier") == "escalation"
        and parent.get("outcome") == "escalate_validation"
        and parent.get("request") == attempt.get("parent_request")
        and parent.get("escalation_fingerprint") == attempt.get("escalation_fingerprint")
    )


def _continues_validation_retry(attempts, index):
    if index == 0:
        return False
    attempt = attempts[index]
    parent = _validation_parent(attempts, index)
    if parent is None:
        return False
    if "validation_parent" in attempt and attempt["validation_parent"] != parent["request"]:
        return False
    return (
        attempt.get("tier") is None
        and attempt.get("outcome") != "retry_validation"
        and isinstance(parent.get("request"), str)
        and bool(parent["request"].strip())
    )


def _validation_parent(attempts, index):
    # Protocol rejections and acknowledged unknown sends have no validation result.
    # Walk through both, even when reconciliation advanced the execution version.
    while index:
        previous = attempts[index - 1]
        if "validation_parent" not in previous or not (
            previous.get("reconciled") or previous.get("outcome") == "protocol_rejected"
        ):
            break
        index -= 1
    if index and attempts[index - 1].get("outcome") == "retry_validation":
        parent = attempts[index - 1]
        if (
            not parent.get("budget_error")
            and not parent.get("reconciled")
            and parent.get("request")
        ):
            return parent
    return None


def _continues_protocol(attempts, index):
    return (
        index > 0
        and attempts[index - 1].get("version") == attempts[index].get("version")
        and attempts[index - 1].get("outcome") == "protocol_rejected"
        and attempts[index].get("protocol_parent") == attempts[index - 1].get("request")
    )


def _extract_validation_digest(parent, checksum):
    # Reconciliation and proof checks have receipts but no model or serialized request.
    return digest(
        [parent["request"], parent.get("request_sha256"), parent.get("error_reason"), checksum]
    )


def _repair_validation_digest(parent, checksum, record_digest, candidate_digest):
    return digest(
        ["repair", record_digest, candidate_digest, _extract_validation_digest(parent, checksum)]
    )


def _validate_repair_parents(row, attempts, *, enabled):
    # A pending rejection has no correction receipt yet. Bind it before replay.
    for entry in attempts:
        if not isinstance(entry, dict):
            raise invalid()
        if entry.get("outcome") != "retry_validation":
            continue
        if not enabled and "candidate_digest" not in entry:
            continue  # Historical repair requests carried no candidate binding.
        if (
            not row
            or row.role != "primary"
            or row.repair_round != 1
            or "tier" in entry
            or not row.candidate_digest
            or entry.get("candidate_digest") != row.candidate_digest
        ):
            raise invalid()


def _validate_protocol_chain(attempts, stage, *, formula_corrections=False):
    parent = None
    for index, entry in enumerate(attempts):
        if not isinstance(entry, dict):
            raise invalid()
        if parent and (entry.get("version"), entry.get("tier")) != (
            parent["version"],
            parent.get("tier"),
        ):
            parent = None
        checksum = entry.get("escalation_request_sha256" if "tier" in entry else "request_sha256")
        if "candidate_digest" in entry and stage != "repair":
            raise invalid()
        if "validation_digest" in entry and (
            stage not in ("extract", "repair") or "validation_parent" not in entry
        ):
            raise invalid()
        if "validation_parent" in entry:
            validation = _validation_parent(attempts, index)
            if (
                stage not in ("inv_1", "inv_2", "extract", "repair")
                or not validation
                or (stage in ("extract", "repair") and not entry.get("validation_digest"))
                or entry["validation_parent"] != validation["request"]
                or "tier" in entry
                or entry.get("outcome") == "retry_validation"
                or entry.get("count_map_batch") is not False
                or not checksum
            ):
                raise invalid()
            if stage == "repair" and (
                not validation.get("candidate_digest")
                or entry.get("candidate_digest") != validation["candidate_digest"]
                or not validation.get("request_sha256")
                or checksum == validation["request_sha256"]
                or validation.get("count_map_batch") is not False
                or validation.get("fenced_dispatch") is not True
                or entry.get("fenced_dispatch") is not True
            ):
                raise invalid()
        elif parent and checksum != parent["fallback_sha256"]:
            raise invalid()
        elif stage == "extract" and formula_corrections:
            validation = _validation_parent(attempts, index)
            if validation and validation.get("error_reason") == "physical_formula_mismatch":
                raise invalid()
        elif stage == "repair" and index and "tier" not in entry:
            validation = _validation_parent(attempts, index)
            if validation:
                from .semantic_verify import _REPAIR_CORRECTIONS

                reason = validation.get("error_reason")
                if (
                    "candidate_digest" in validation
                    and isinstance(reason, str)
                    and reason in _REPAIR_CORRECTIONS
                ) or (
                    validation.get("version") == entry.get("version")
                    and checksum != validation.get("request_sha256")
                ):
                    raise invalid()
        if parent and attempts[index - 1] is parent:
            if (
                not _continues_protocol(attempts, index)
                or entry.get("count_map_batch") is not False
            ):
                raise invalid()
        elif "protocol_parent" in entry:
            raise invalid()
        if entry.get("outcome") == "protocol_rejected":
            if (
                parent
                or not entry.get("request")
                or not entry.get("fenced_dispatch")
                or entry.get("budget_error")
                or entry.get("reconciled")
                or not ProtocolErrorInfo(
                    "unsupported_parameter", entry.get("parameter")
                ).downgrade_eligible
                or not entry.get("fallback_sha256")
                or type(entry.get("version")) is not int
                or not checksum
                or entry["fallback_sha256"] == checksum
            ):
                raise invalid()
            parent = entry
    return parent


def _charged_attempts(stage, attempts):
    """A replay has the same map charges during recovery and per-node validation."""
    _validate_protocol_chain(attempts, stage)
    seen = set()
    for index, entry in enumerate(attempts):
        if not isinstance(entry, dict) or "job" not in entry:
            raise invalid()
        owner = entry["job"]
        if owner is not None and (not isinstance(owner, str) or not owner.strip()):
            raise invalid()
        if owner is None and "request" not in entry:
            yield entry, None
            continue
        counted = entry.get("count_map_batch", True if stage == "map" else None)
        if type(counted) is not bool:
            raise invalid()
        if stage == "extract":
            version = entry.get("version")
            if type(version) is not int or (
                version not in seen
                and not counted
                and not _continues_escalation(attempts, index)
                and not _continues_validation_retry(attempts, index)
                and not _continues_protocol(attempts, index)
            ):
                raise invalid()
            seen.add(version)
        yield entry, counted


def _recorded_outcome(row, spec):
    extract_attempt_restricted_identifiers(row.attempts)
    if not row.attempts:
        if row.state == "rejected":
            raise invalid()
        return None
    if row.stage == "repair":
        _validate_repair_parents(row, row.attempts, enabled=bool(spec and spec.retry_request))
    for attempt, counted in _charged_attempts(row.stage, row.attempts):
        if counted is None:
            if (
                len(row.attempts) != 1
                or row.request_ids
                or "version" in attempt
                or "restricted_identifiers" not in attempt
            ):
                raise invalid()
            if row.state == "verified" and set(attempt) == {"job", "restricted_identifiers"}:
                return None
            if attempt.get("outcome") != "split":
                raise invalid()
        elif (
            not isinstance(attempt.get("request"), str)
            or not attempt["request"].strip()
            or type(attempt.get("version")) is not int
            or attempt.get("fenced_dispatch") is not True
            or "count_map_batch" not in attempt
        ):
            raise invalid()
    marker = row.attempts[-1]
    kind = marker.get("outcome")
    if kind in ("escalate_validation", "protocol_rejected"):
        if (
            row.state != "rejected"
            or row.result != {}
            or row.checksum != digest({})
            or marker.get("budget_error")
            or marker.get("reconciled")
            or "children" in marker
        ):
            raise invalid()
        return None
    if kind not in ("split", "terminal_invalid"):
        if (
            row.state == "rejected"
            and not marker.get("budget_error")
            and not marker.get("reconciled")
        ):
            if kind is None:
                raise invalid()
            same_ver = sum(
                1
                for a in row.attempts
                if a.get("version") == marker.get("version")
                and a.get("outcome") != "protocol_rejected"
                and not a.get("reconciled")
                and not a.get("budget_error")
            )
            if same_ver >= planning.MAX_VALIDATION_ATTEMPTS_PER_NODE or str(
                marker.get("error_reason", "")
            ).startswith("output_limit:"):
                raise invalid()
        if (
            kind not in (None, "retry_validation")
            or "children" in marker
            or "node_digest" in marker
        ):
            raise invalid()
        return None
    children = spec.split_children
    if (
        row.state != "rejected"
        or (kind == "split") != bool(children)
        or row.result != {}
        or row.checksum != digest({})
        or marker.get("node_digest") != spec.node_digest
        or marker.get("children", []) != list(children)
        or marker.get("reason")
        not in ("finish_length", "wire_bytes", "content_bytes", "invalid_response")
        or marker.get("budget_error")
        or row.inputs != [item.source_id for item in spec.node.owned]
    ):
        raise invalid()
    return CallOutcome(
        kind,
        cached=True,
        reason=marker["reason"],
        node_digest=spec.node_digest,
        children=children,
    )


class Operation(Base):
    __tablename__ = "distillation_synthesis_operations"
    __table_args__ = (UniqueConstraint("run_id", "user_id", "key"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: uuid4().hex)
    run_id: Mapped[str] = mapped_column(ForeignKey("distillation_synthesis_runs.run_id"))
    user_id: Mapped[str] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(32))
    key: Mapped[str] = mapped_column(String(128))
    expected_version: Mapped[int]
    retry_uncertain: Mapped[bool] = mapped_column(default=False)
    result: Mapped[dict] = mapped_column(JSON)


class BatchRecord(Base):
    __tablename__ = "distillation_map_batches"
    run_id: Mapped[str] = mapped_column(
        ForeignKey("distillation_synthesis_runs.run_id"), primary_key=True
    )
    stage: Mapped[str] = mapped_column(String(16), primary_key=True)
    digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    ordinal: Mapped[int]
    inputs: Mapped[list] = mapped_column(JSON)
    state: Mapped[str] = mapped_column(String(16))
    result: Mapped[dict] = mapped_column(JSON, default=dict)
    checksum: Mapped[str] = mapped_column(String(64), default="")
    group_digest: Mapped[str] = mapped_column(String(64), default="", server_default="")
    candidate_digest: Mapped[str] = mapped_column(String(64), default="", server_default="")
    protocol_version: Mapped[str] = mapped_column(
        String(32), default="legacy", server_default="legacy"
    )
    role: Mapped[str] = mapped_column(String(32), default="", server_default="")
    repair_round: Mapped[int] = mapped_column(default=0, server_default="0")
    request_ids: Mapped[list[str]] = mapped_column(JSON, default=list, server_default="[]")
    attempts: Mapped[list] = mapped_column(JSON, default=list)
    usage: Mapped[dict] = mapped_column(JSON, default=dict)


def uncertain(receipts=()):
    return AppError(
        status_code=409,
        code="SYNTHESIS_USAGE_UNCERTAIN",
        data={"unconfirmed_request_ids": [key for key, _ in receipts]} if receipts else None,
        message="有请求未确认落盘，请先核对网关用量。重试可能重复计费",
    )


def has_sent_batches(db, run_id: str) -> bool:
    return (
        db.scalar(select(BatchRecord.digest).filter_by(run_id=run_id, state="sent").limit(1))
        is not None
    )


_PROGRESS = (
    select(BatchRecord.state, BatchRecord.attempts)
    .where(BatchRecord.run_id == bindparam("rid"))
    .execution_options(yield_per=32)
)
# Discard only arrays of objects that cannot mention the job. A JSON escape can
# hide any part of the ID, and PostgreSQL cannot expand a JSON string containing
# an escaped NUL. Keep all escaped or malformed records for the original check.
_PG_PROGRESS = _PROGRESS.where(
    text("""
        CASE WHEN strpos(CAST(attempts AS text), chr(92)) > 0 THEN TRUE
             WHEN strpos(CAST(attempts AS text), :jid) > 0 THEN TRUE
             WHEN json_typeof(attempts) = 'array' THEN EXISTS (
                 SELECT FROM json_array_elements(attempts) AS item
                 WHERE json_typeof(item) <> 'object'
             )
             ELSE TRUE END
    """)
)


def has_durable_job_progress(db, run_id: str, job_id: str) -> bool:
    stmt, params = _PROGRESS, {"rid": run_id}
    if (
        db.get_bind().dialect.name == "postgresql"
        and isinstance(job_id, str)
        and "\x00" not in job_id
    ):
        stmt, params["jid"] = _PG_PROGRESS, job_id
    with db.execute(stmt, params) as rows:
        return any(
            attempt.get("job") == job_id
            and (state == "verified" or attempt.get("outcome") == "split")
            for state, attempts in rows
            for attempt in attempts or ()
        )


def budget_failure_kind(db, run: Run) -> str | None:
    version = run.version
    failures = db.execute(
        select(BatchRecord.attempts, BatchRecord.usage).where(
            BatchRecord.run_id == run.run_id,
            BatchRecord.state.in_(("rejected", "retry")),
        )
    )
    kind = None
    for attempts, usage in failures:
        if any(a.get("budget_error") and a.get("version") == version for a in attempts):
            return "response"
        if (usage or {}).get("pre_dispatch_budget_version") == version:
            kind = "pre_dispatch"
    if budget_ledger.concept_failed_version(db, run.project_id, run.task_id, run.run_id) == version:
        return "pre_dispatch"
    return kind


def extract_attempt_restricted_identifiers(attempts, *, strict: bool = True) -> set[str]:
    if not isinstance(attempts, list):
        if strict:
            raise invalid()
        return set()
    found = set()
    for att in attempts:
        if not isinstance(att, dict):
            if strict:
                raise invalid()
            continue
        if "restricted_identifiers" in att:
            raw_ids = att["restricted_identifiers"]
            if not isinstance(raw_ids, list) or not all(
                isinstance(x, str) and x.strip() for x in raw_ids
            ):
                if strict:
                    raise invalid()
                continue
            found.update(physical_restrictions(raw_ids))
    return found


def _same_lineage(parent, run):
    return (
        parent is not None
        and parent.project_id == run.project_id
        and parent.target == run.target
        and parent.proposal_id == run.proposal_id
        and parent.source == run.source
        and parent.frozen == run.frozen
    )


def eligible_ancestor_run_ids(db, run: Run) -> list[str]:
    ancestor_ids = []
    seen = set()
    cur = run
    while cur is not None and cur.run_id not in seen:
        seen.add(cur.run_id)
        ancestor_ids.append(cur.run_id)
        if not cur.previous_id:
            break
        parent = db.get(Run, cur.previous_id)
        if not _same_lineage(parent, run):
            break
        cur = parent
    return ancestor_ids


def _raise_budget_failure(kind: str) -> None:
    if kind == "response":
        raise ResponseBudgetError("模型响应超过配置的字节上限")
    raise PreDispatchError("预检或预算预留不足")


def _expected_request_ids(run_id: str, stage: str, token: str) -> list[str]:
    stages = ("map", "verify") if stage == "map" else (stage,)
    return [request_id(run_id, token, s) for s in stages]


def _restored_unsent_request_ids(run_id: str, stage: str, state: str, attempts: list) -> list[str]:
    if state == "retry" and attempts:
        last = attempts[-1]
        if isinstance(last, dict) and last.get("reconciled"):
            token = last.get("request")
            if isinstance(token, str) and token.strip():
                return _expected_request_ids(run_id, stage, token)
    return []


_PINNED_KEYS = ("pinned_policy_digest", "pinned_models")


def _execution_config(config):
    return {k: v for k, v in config.items() if k not in _PINNED_KEYS}


def _same_execution_config(left, right):
    if not isinstance(left, dict) or not isinstance(right, dict):
        return False
    return _execution_config(left) == _execution_config(right)


def _has_valid_inheritance_provenance(db, run: Run, stage: str, record_digest: str) -> bool:
    if not run.previous_id:
        return False
    cur = run
    seen = {run.run_id}
    while cur.previous_id and cur.previous_id not in seen:
        parent = db.get(Run, cur.previous_id)
        if not _same_lineage(parent, run) or not _same_execution_config(parent.config, run.config):
            return False
        seen.add(parent.run_id)
        prior = db.get(BatchRecord, (parent.run_id, stage, record_digest))
        if prior is not None and prior.state == "verified":
            if prior.request_ids or (
                prior.attempts
                and any(isinstance(a, dict) and "request" in a for a in prior.attempts)
            ):
                _validate_record_receipts(
                    db,
                    parent,
                    prior.stage,
                    prior.digest,
                    prior.state,
                    prior.request_ids,
                    prior.attempts,
                )
                return True
        cur = parent
    return False


def _validate_record_receipts(
    db, run: Run, stage: str, record_digest: str, state: str, request_ids, attempts
) -> int:
    if stage == "map_plan":
        if attempts or request_ids:
            raise invalid()
        return 0
    if not isinstance(attempts, list) or not isinstance(request_ids, list):
        raise invalid()
    _validate_protocol_chain(
        attempts,
        stage,
        formula_corrections=bool((run.config or {}).get("extract_formula_corrections")),
    )
    if stage == "repair":
        row = db.get(BatchRecord, (run.run_id, stage, record_digest))
        _validate_repair_parents(
            row, attempts, enabled=bool((run.config or {}).get("repair_corrections"))
        )
    used = 0
    pending_parent = None
    seen_tokens = set()
    for index, attempt in enumerate(attempts):
        if not isinstance(attempt, dict):
            raise invalid()
        token = attempt.get("request")
        if token is not None:
            if not isinstance(token, str) or not token.strip() or token in seen_tokens:
                raise invalid()
            seen_tokens.add(token)
            if "request_sha256" in attempt and attempt.get("request_id") != request_id(
                run.run_id, token, stage
            ):
                raise invalid()
        if stage in ("extract", "repair") and "validation_parent" in attempt:
            parent = _validation_parent(attempts, index)
            if not (run.config or {}).get(f"{stage}_corrections") or not parent or not token:
                raise invalid()
            checksum = attempt["request_sha256"]
            if stage == "repair":
                from .semantic_verify import _REPAIR_CORRECTIONS

                if (
                    not isinstance(parent.get("error_reason"), str)
                    or parent["error_reason"] not in _REPAIR_CORRECTIONS
                    or run.config["repair_corrections"] != digest(_REPAIR_CORRECTIONS)
                ):
                    raise invalid()
                expected = _repair_validation_digest(
                    parent, checksum, record_digest, row.candidate_digest
                )
            else:
                if parent.get("error_reason") == "physical_formula_mismatch":
                    from .semantic_verify import _EXTRACT_FORMULA_CORRECTIONS

                    if run.config.get("extract_formula_corrections") != digest(
                        _EXTRACT_FORMULA_CORRECTIONS
                    ) or checksum == parent.get("request_sha256"):
                        raise invalid()
                expected = _extract_validation_digest(parent, checksum)
            if attempt["validation_digest"] != expected:
                raise invalid()
        if pending_parent is not None:
            if not _continues_escalation(attempts, index):
                raise invalid()
            used += 1
            pending_parent = None
        elif (
            stage == "repair"
            and attempt.get("tier") == "escalation"
            and attempt.get("parent_request") == "direct_repair"
            and not any(a.get("version") == attempt.get("version") for a in attempts[:index])
        ):
            used += 1
        elif attempt.get("tier") == "escalation" and _continues_protocol(attempts, index):
            used += 1
        elif "tier" in attempt or "parent_request" in attempt:
            raise invalid()
        if (
            attempt.get("outcome") == "retry_validation"
            and index > 0
            and attempts[index - 1].get("outcome") == "retry_validation"
        ):
            raise invalid()
        if attempt.get("outcome") == "escalate_validation":
            if not token or attempt.get("budget_error") or attempt.get("reconciled"):
                raise invalid()
            pending_parent = attempt
    if pending_parent is not None:
        if state != "rejected":
            raise invalid()
        used += 1
    last = attempts[-1] if attempts else {}
    token = last.get("request")
    fenced = last.get("fenced_dispatch") is True
    if state == "verified":
        if not seen_tokens and not request_ids:
            if not _has_valid_inheritance_provenance(db, run, stage, record_digest):
                raise invalid()
            return used
        if last.get("outcome") is not None or last.get("budget_error") or last.get("reconciled"):
            raise invalid()
    elif state == "rejected":
        if not attempts:
            raise invalid()
        if not request_ids:
            if seen_tokens and last.get("outcome") in {"split", "terminal_invalid"}:
                raise invalid()
            return used
    elif state == "retry":
        if not request_ids:
            if last.get("reconciled") and fenced:
                raise invalid()
            return used
        if not last.get("reconciled"):
            raise invalid()
    elif state == "sent":
        if not token:
            raise invalid()
        if not fenced:
            return used
    else:
        raise invalid()
    # Every remaining case requires the complete set of IDs for the last local send.
    if not token or request_ids != _expected_request_ids(run.run_id, stage, token):
        raise invalid()
    return used


def verified_request_ids(db, run, row, model):
    """Automatic approval requires local dispatch, even for reusable checkpoints."""
    if row.state != "verified" or not row.request_ids or not row.attempts:
        raise invalid()
    _validate_record_receipts(
        db, run, row.stage, row.digest, row.state, row.request_ids, row.attempts
    )
    for attempt in row.attempts:
        if (
            attempt.get("fenced_dispatch") is not True
            or attempt.get("model") != model
            or not attempt.get("request")
            or attempt.get("request_id") != request_id(run.run_id, attempt["request"], row.stage)
        ):
            raise invalid()
    return [attempt["request_id"] for attempt in row.attempts]


def _is_provably_unsent(
    record: BatchRecord, receipt_ids: set[str], run_id: str | None = None
) -> bool:
    if not (
        record.attempts
        and record.attempts[-1].get("fenced_dispatch") is True
        and record.request_ids
    ):
        return False
    token = record.attempts[-1].get("request")
    if not isinstance(token, str) or not token.strip():
        return False
    expected = _expected_request_ids(run_id or record.run_id, record.stage, token)
    if record.request_ids != expected:
        return False
    return receipt_ids.isdisjoint(expected)


def _sent_records(db, run):
    return db.scalars(
        select(BatchRecord)
        .filter_by(run_id=run.run_id, state="sent")
        .options(load_only(BatchRecord.state, BatchRecord.request_ids, BatchRecord.attempts))
    ).all()


def _receipt_keys(run, records):
    for row in records:
        keys = list(row.request_ids or [])
        if row.attempts and isinstance(row.attempts[-1], dict):
            token = row.attempts[-1].get("request")
            if isinstance(token, str) and token.strip():
                derived = _expected_request_ids(run.run_id, row.stage, token)
                for key in derived:
                    if key not in keys:
                        keys.append(key)
        yield from keys


def _sent_receipts(db, run: Run, records):
    from .budget_ledger import _Reservation

    if not records:
        return
    # _expire may already have changed a loaded status in this non-autoflush transaction.
    stmt = (
        select(_Reservation)
        .filter_by(project_id=run.project_id, task_id=run.task_id)
        .options(load_only(_Reservation.status))
    )
    for keys in batched(_receipt_keys(run, records), 500):
        ids = [f"{key}/model/1" for key in keys]
        rows = db.scalars(stmt.where(_Reservation.request_id.in_(ids)))
        statuses = {row.request_id: row.status for row in rows}
        for key, rid in zip(keys, ids, strict=True):
            if rid in statuses:
                yield key, statuses[rid]


def _refresh_iam(db) -> None:
    from semantica_agent.modules.iam.models import IamRole, IamUser
    from semantica_agent.modules.projects.models import ProjectMember

    for obj in list(db.identity_map.values()):
        if isinstance(obj, (IamRole, IamUser, ProjectMember)):
            db.expire(obj)


def uncertain_summary(db, run: Run) -> tuple[int, list[str]]:
    records = _sent_records(db, run)
    request_ids = [key for key, _ in _sent_receipts(db, run, records)]
    receipt_ids = set(request_ids)
    uncertain = sum(not _is_provably_unsent(record, receipt_ids) for record in records)
    return uncertain, request_ids


def unconfirmed_request_ids(db, run_id):
    return uncertain_summary(db, db.get(Run, run_id))[1]


def preload_registered_call(db, *, run) -> None:
    from .synthesis_locks import prepare

    prior = db.scalar(select(Run).filter_by(run_id=run.run_id, project_id=run.project_id))
    if prior is None:
        return
    ids = {prior.proposal_id} if prior.proposal_id else set()
    prepare(db, prior.project_id, ids)


def _check_platform_snapshot(db, policy) -> None:
    if policy is None:
        return
    from semantica_agent.modules.credentials.models import Credential
    from semantica_agent.modules.credentials.usecases import PURPOSE_PLATFORM_LLM_SK
    from semantica_agent.modules.operations.models import PlatformModelConfig

    cfg = db.get(PlatformModelConfig, "default", populate_existing=True)
    if cfg is None or cfg.version != policy.config_version:
        raise BudgetError("平台模型配置已变化")
    expected_first = policy.verifiers[0].model if policy.verifiers else ""
    expected_second = policy.verifiers[1].model if len(policy.verifiers) > 1 else ""
    actual_first = cfg.default_verify_model or ""
    actual_second = cfg.secondary_verify_model or ""
    if (
        (cfg.base_url or "").strip().rstrip("/") != policy.base_url.strip().rstrip("/")
        or (cfg.default_distill_model or "") != policy.primary.model
        or (actual_first or cfg.default_distill_model or "") != expected_first
        or (policy.protocol_version == "semantic_v2" and actual_second != expected_second)
    ):
        raise BudgetError("平台模型配置已变化")
    cred_row = db.scalar(
        select(Credential)
        .where(
            Credential.owner_type == "platform",
            Credential.owner_id == "platform",
            Credential.purpose == PURPOSE_PLATFORM_LLM_SK,
        )
        .execution_options(populate_existing=True)
    )
    if cred_row is None:
        raise BudgetError("平台模型配置已变化")
    if policy.credential_fingerprint:
        live_fp = sha256(
            f"{cred_row.credential_id}:{cred_row.version}:{cred_row.ciphertext_b64}".encode()
        ).hexdigest()
        if live_fp != policy.credential_fingerprint:
            raise BudgetError("平台模型配置已变化")


def call_admitter(
    *,
    run,
    job,
    key,
    token,
    req_id,
    settings=None,
    check_pause=False,
    policy=None,
    check_policy=None,
):
    def admit(db):
        return admit_registered_call(
            db,
            run=run,
            job=job,
            key=key,
            token=token,
            req_id=req_id,
            settings=settings,
            check_pause=check_pause,
            policy=policy,
        )

    if settings is not None:
        admit.preload = lambda db: preload_registered_call(db, run=run)
    if check_policy is not None:
        admit.check_policy = check_policy
    return admit


def admit_registered_call(
    db, *, run, job, key, token, req_id, settings=None, check_pause=False, policy=None
):
    from semantica_agent.modules.documents.snapshots import has_preloaded_evidence

    from .synthesis_locks import lock_run
    from .synthesis_worker import _lost, pause_requested, require_active_lease

    already_preloaded = has_preloaded_evidence(db, run.project_id)
    live_run = lock_run(
        db, run.run_id, pid=run.project_id, preflight=settings is not None and not already_preloaded
    )
    if (
        live_run is None
        or live_run.version != run.version
        or (job is not None and live_run.phase != "queued")
    ):
        raise _lost() if job else invalid()
    lease_row = require_active_lease(db, job, live_run)[0] if job is not None else None
    if check_pause and job is not None and pause_requested(db, live_run):
        raise _AdmitPauseRequested()
    _check_platform_snapshot(db, policy)
    user_id = (job.user_id if job else live_run.user_id) if settings is not None else None
    if settings is not None:
        reauthorize(db, user_id=user_id, frozen=live_run.frozen, settings=settings)
        verify_run_origin(db, live_run, user_id)
    rec = (
        db.get(BatchRecord, key, with_for_update=True, populate_existing=True)
        if key is not None
        else None
    )
    if (
        rec is None
        or rec.state != "sent"
        or not rec.attempts
        or rec.attempts[-1].get("request") != token
        or req_id not in (rec.request_ids or [])
    ):
        raise _lost() if job else invalid()
    kind = budget_failure_kind(db, live_run)
    if kind is not None:
        _raise_budget_failure(kind)
    if lease_row is None and settings is None and policy is None:
        return None

    def recheck(now):
        if lease_row is not None and (
            not lease_row.lease_until or _as_utc(lease_row.lease_until) <= now
        ):
            raise _lost()
        _check_platform_snapshot(db, policy)
        if settings is not None:
            _refresh_iam(db)
            reauthorize(db, user_id=user_id, frozen=live_run.frozen, settings=settings)
            if lease_row is not None and (
                not lease_row.lease_until
                or _as_utc(lease_row.lease_until) <= budget_ledger._utc_now()
            ):
                raise _lost()

    recheck.lease_until = (
        _as_utc(lease_row.lease_until)
        if lease_row is not None and lease_row.lease_until is not None
        else None
    )
    recheck.on_lease_lost = _lost
    return recheck


def pending_requests(db, run):
    yield from _sent_receipts(db, run, _sent_records(db, run))


def reconcile(db, run, *, ack, bounded: bool = False):
    task_key = (run.project_id, run.task_id)
    if db.get_bind().dialect.name != "sqlite":
        use_timeout = bounded and budget_ledger._ADMIT_LOCK_TIMEOUT_MS > 0
        if use_timeout:
            db.execute(
                text("SELECT set_config('lock_timeout', :timeout, true)"),
                {"timeout": f"{budget_ledger._ADMIT_LOCK_TIMEOUT_MS}ms"},
            )
        db.execute(
            text("SELECT pg_advisory_xact_lock(hashtext('s11-budget'), hashtext(:key))"),
            {"key": repr(task_key)},
        )
        if use_timeout:
            db.execute(text("SELECT set_config('lock_timeout', '0', true)"))
    budget_ledger._expire(db, task_key, _utc_now())
    records = _sent_records(db, run)
    for record in records:
        _validate_record_receipts(
            db, run, record.stage, record.digest, record.state, record.request_ids, record.attempts
        )
    receipts = list(_sent_receipts(db, run, records))
    if any(status == "reserved" for _, status in receipts):
        raise uncertain(receipts)
    receipt_ids = {key for key, _ in receipts}
    for record in records:
        if _is_provably_unsent(record, receipt_ids, run.run_id):
            record.attempts = record.attempts[:-1]
            pending = record.attempts and record.attempts[-1].get("outcome") in {
                "escalate_validation",
                "retry_validation",
                "protocol_rejected",
            }
            record.state = "rejected" if pending or _version_attempts(record, run) else "retry"
            record.request_ids = _restored_unsent_request_ids(
                run.run_id, record.stage, record.state, record.attempts
            )
            continue
        if not ack:
            raise uncertain(receipts)
        record.state = "retry"
        if record.attempts:
            record.attempts = [
                *record.attempts[:-1],
                {**record.attempts[-1], "reconciled": True},
            ]
    db.flush()


def digest(value):
    return sha256(encoded(value)).hexdigest()


@cache
def _protocol_digests(prompts, schemas):
    """Only the fixed prompt strings and wire classes are shared between runs."""
    return digest(prompts), digest([schema.model_json_schema() for schema in schemas])


def configuration(
    models,
    *,
    policy=None,
    settings=None,
    partition_caps="default",
    reducer_revision=semantic_reduce.REDUCER_REVISION,
):
    modern = policy and policy.protocol_version == "semantic_v2"
    if modern:
        from semantica_agent.semantic_audit.wire import GROUNDING_VERSION

        from . import semantic_verify, semantic_wire

        prompts = tuple(semantic_verify.PROMPTS)
        if any(semantic_verify.inventory_prompt(m) != prompts[1] for m in models[1:]):
            prompts += (semantic_verify.STRICT_INVENTORY,)
        prompt, schema = _protocol_digests(prompts, tuple(semantic_verify.SCHEMAS))
    else:
        prompt, schema = _protocol_digests(
            (semantic_extract.MAP_SYSTEM, semantic_reduce._SYSTEM),
            (semantic_extract.BatchSemanticExtract, Rule),
        )
    config = dict(
        models=[
            dict(
                model=m.model,
                version=m.version,
                budget=m.window.version,
                **(
                    {
                        "protocol": m.protocol,
                        "anthropic_version": m.anthropic_version,
                        "auth_mode": m.auth_mode,
                        "thinking": {
                            family: asdict(synthesis.stage_thinking_policy(m, family, stage2=True))
                            for family in (
                                "extract",
                                "repair",
                                "inventory",
                                "audit",
                                "verify",
                                "reduce",
                            )
                        },
                    }
                    if synthesis.configured(m)
                    else {}
                ),
                **({"disable_thinking": True} if getattr(m, "disable_thinking", False) else {}),
            )
            for m in models
        ],
        prompt=prompt,
        rules=semantic_verify.RULES_V3 if modern else "semantic-v9",
        schema=schema,
    )
    if modern:
        config.update(
            inventory_corrections=digest(semantic_verify._INVENTORY_CORRECTIONS),
            repair_corrections=digest(semantic_verify._REPAIR_CORRECTIONS),
            repair_mention_constraints=digest(
                [semantic_wire.MENTION_CONSTRAINTS, "singleton_valid_example"]
            ),
            behavior_revision=semantic_verify.STAGE2_BEHAVIOR_REVISION,
            planner=planning.PLANNER_VERSION,
            calibration={
                ("primary" if i == 0 else f"verifier_{i}"): {
                    stage: semantic_verify.calibration(model, stage).signature()
                    for stage in (("extract", "repair") if i == 0 else ("inventory", "audit"))
                }
                for i, model in enumerate(models)
            },
            protocol=semantic_verify.PROTOCOL_V3,
            grounding=GROUNDING_VERSION,
            policy_digest=policy.policy_digest,
        )
        corrections = getattr(semantic_verify, "_EXTRACT_CORRECTIONS", None)
        if corrections is not None:
            config["extract_corrections"] = digest(corrections)
            config["extract_formula_corrections"] = digest(
                semantic_verify._EXTRACT_FORMULA_CORRECTIONS
            )
            config["target_guidance"] = digest(
                [semantic_verify._TARGET_GUIDANCE, semantic_verify._MENTION_GUIDANCE]
            )
        if policy.escalation:
            config["escalation"] = policy.escalation.config_fingerprint
            if policy.escalation.structured_output_profile:
                config["escalation_output"] = asdict(policy.escalation.structured_output_profile)
        if partition_caps == "default":
            config["partition_caps"] = dict(semantic_verify.DEFAULT_PARTITION_CAPS)
        elif partition_caps is not None:
            config["partition_caps"] = dict(partition_caps)
    if settings is not None and settings.stage2_partial_quarantine_enabled is True:
        config["partial_quarantine_enabled"] = True
    if reducer_revision is not None:
        config["reducer_revision"] = reducer_revision
        config["reducer_limits"] = dict(semantic_reduce.REDUCER_LIMITS)
    return config


def authorize(db, run, settings, job):
    if job:
        from .synthesis_worker import _lease_seconds, guard

        guard(db, job, run, lease_seconds=_lease_seconds(settings))
    user_id = job.user_id if job else run.user_id
    reauthorize(db, user_id=user_id, frozen=run.frozen, settings=settings)
    verify_run_origin(db, run, user_id)
    return user_id


def verify_run_origin(db, run, user_id, *, latest=False):
    if run.source != "migration":
        from .models import DistillationProposal
        from .regeneration_sources import verify_link

        proposal = db.get(DistillationProposal, run.proposal_id)
        if (
            not proposal
            or proposal.project_id != run.project_id
            or proposal.source != run.source
            or proposal.current_revision != run.revision
        ):
            raise invalid()
        verify_link(
            db, proposal, run.frozen, user_id, provenance_only=latest or bool(run.previous_id)
        )


def _version_attempts(row, run):
    return sum(
        1
        for a in row.attempts
        if a.get("version") == run.version
        and not a.get("reconciled")
        and a.get("outcome") != "protocol_rejected"
    )


class _ParallelPauseDefer(Exception):
    pass


class _AdmitPauseRequested(Exception):
    pass


class _ParallelValidationFailure(Exception):
    def __init__(self, original):
        super().__init__(original)
        self.original = original


class StaleExecutionConfig(BudgetError):
    def __init__(self):
        super().__init__("执行配置已过期，请重新分析")


class StaleMapPlan(StaleExecutionConfig):
    pass


def _validate_cached_result(result, validate, *, require_extract=False):
    try:
        if validate is not None:
            validate(result)
        elif require_extract:
            from . import semantic_verify

            parsed = semantic_verify.BatchSemanticExtractV2.model_validate(result)
            semantic_verify._batch_restricted(parsed)
    except (TypeError, ValueError, KeyError, IndexError) as exc:
        raise invalid() from exc


class Journal:
    """Reconcile missing receipts before retrying a model request."""

    def __init__(self, calls, job):
        self.factory = create_session_factory(calls.engine)
        self.calls = calls
        self.job = job
        from . import semantic_verify

        self.config = configuration(calls.models, policy=calls.policy, settings=calls.settings)
        self.partition_caps = dict(semantic_verify.DEFAULT_PARTITION_CAPS)
        self.remaining = calls.settings.synthesis_map_batches_per_job
        self.progressed = False
        self.on_pause = None
        self.active = None
        self.ordinal = 0
        self.max_parallel = budget_ledger._CONCEPT.concurrency
        from threading import Event, Lock

        self._state_lock = Lock()

        from sqlalchemy.exc import DBAPIError

        attempts = budget_ledger._ADMIT_MAX_ATTEMPTS if job is not None else 1
        retry_wait = Event()
        for attempt in range(attempts):
            try:
                with self.factory.begin() as db:
                    run = self.lock(db, check_config=False)
                    stages = set(
                        db.scalars(
                            select(BatchRecord.stage).filter_by(run_id=run.run_id).distinct()
                        )
                    )
                    existing_config = dict(run.config or {})
                    pinned = {
                        key: existing_config.pop(key)
                        for key in ("pinned_policy_digest", "pinned_models")
                        if key in existing_config
                    }
                    if any(
                        (calls.run.config or {}).get(key) != (run.config or {}).get(key)
                        for key in ("pinned_policy_digest", "pinned_models")
                    ):
                        raise StaleExecutionConfig()
                    if existing_config == {"partial_quarantine_enabled": True}:
                        if self.config.get("partial_quarantine_enabled") is not True:
                            raise StaleExecutionConfig()
                        existing_config = {}
                    if not existing_config and stages:
                        raise StaleExecutionConfig()
                    reducer_revision = semantic_reduce.REDUCER_REVISION
                    existing_reducer = existing_config.get("reducer_revision")
                    if existing_config and existing_reducer in (
                        None,
                        *semantic_reduce.TILED_REVISIONS,
                    ):
                        reducer_revision = existing_reducer
                        if not calls.policy or calls.policy.protocol_version != "semantic_v2":
                            self.config = configuration(
                                calls.models,
                                policy=calls.policy,
                                settings=calls.settings,
                                reducer_revision=reducer_revision,
                            )
                    if calls.policy and calls.policy.protocol_version == "semantic_v2":
                        if existing_config:
                            raw_caps = existing_config.get("partition_caps")
                            if "partition_caps" in existing_config:
                                if not (
                                    isinstance(raw_caps, dict)
                                    and set(raw_caps) == set(semantic_verify.DEFAULT_PARTITION_CAPS)
                                    and all(type(v) is int and v >= 1 for v in raw_caps.values())
                                ):
                                    raise StaleExecutionConfig()
                            self.partition_caps = dict(
                                raw_caps or semantic_verify.LEGACY_PARTITION_CAPS
                            )
                            self.config = configuration(
                                calls.models,
                                policy=calls.policy,
                                settings=calls.settings,
                                partition_caps=raw_caps,
                                reducer_revision=reducer_revision,
                            )
                            if "target_guidance" not in existing_config:
                                self.config.pop("target_guidance", None)
                            for capability in (
                                "repair_mention_constraints",
                                "extract_formula_corrections",
                            ):
                                if capability not in existing_config:
                                    self.config.pop(capability, None)
                            if "repair_corrections" not in existing_config:
                                self.config.pop("repair_corrections", None)
                            if "extract_corrections" not in existing_config:
                                self.config.pop("extract_corrections", None)
                            if "inventory_corrections" not in existing_config:
                                self.config.pop("inventory_corrections")
                            # Keep historical blind request bytes and checkpoint identities.
                            if existing_config.get("prompt") != self.config[
                                "prompt"
                            ] and existing_config.get("prompt") == digest(semantic_verify.PROMPTS):
                                self.inventory_prompt = semantic_verify.PROMPTS[1]
                                self.config["prompt"] = existing_config["prompt"]
                            if (
                                stages
                                and "map_plan" not in stages
                                and (
                                    "planner" not in existing_config
                                    or "calibration" not in existing_config
                                )
                            ):
                                raise StaleMapPlan()
                            existing_config = {
                                "planner": self.config["planner"],
                                "calibration": self.config["calibration"],
                                **existing_config,
                            }
                            if not stages:
                                for field in ("behavior_revision", "rules"):
                                    existing_config[field] = self.config[field]
                    if reducer_revision is None and "reducer_revision" in existing_config:
                        self.config["reducer_revision"] = None
                    if existing_config and existing_config != self.config:
                        raise StaleExecutionConfig()
                    reconcile(db, run, ack=False, bounded=job is not None)
                    self._budget_failed = budget_failure_kind(db, run)
                    concept_scope = db.get(
                        budget_ledger._Scope,
                        (run.project_id, run.task_id, run.run_id, ""),
                    )
                    task_scope = db.get(
                        budget_ledger._Scope,
                        (run.project_id, run.task_id, "", ""),
                    )
                    concept_limit = (
                        concept_scope.limits["concurrency"]
                        if concept_scope
                        else budget_ledger._CONCEPT.concurrency
                    )
                    task_limit = (
                        task_scope.limits["concurrency"]
                        if task_scope
                        else budget_ledger._TASK.concurrency
                    )
                    wave_cap = (
                        min(2, task_limit)
                        if task_scope is not None and task_limit <= 4
                        else budget_ledger._CONCEPT.concurrency
                    )
                    self.max_parallel = max(1, min(wave_cap, concept_limit, task_limit))
                    self.config.update(pinned)
                    run.config = self.config
                    calls.run.config = self.config
                    calls.usage = run.usage
                    if job:
                        rows = db.execute(
                            select(BatchRecord.stage, BatchRecord.attempts).where(
                                BatchRecord.run_id == run.run_id,
                                BatchRecord.stage.in_(("map", "extract")),
                            )
                        )
                        for stage, attempts in rows:
                            for entry, counted in _charged_attempts(stage, attempts):
                                if counted and entry["job"] == job.job_id:
                                    self.remaining -= 1
                    break
            except DBAPIError as exc:
                if (
                    job is not None
                    and getattr(getattr(exc, "orig", None), "sqlstate", None) == "55P03"
                ):
                    if attempt + 1 < attempts:
                        retry_wait.wait(budget_ledger._ADMIT_RETRY_DELAY)
                        continue
                    raise TimeoutError("Budget lock wait exceeded") from exc
                raise

    def lock(self, db, *, check_config: bool = True):
        expected = self.calls.run
        from semantica_agent.modules.documents.snapshots import (
            bind_preloaded_evidence,
            capture_preloaded_evidence,
            has_preloaded_evidence,
        )

        from .synthesis_locks import lock_run

        already_preloaded = has_preloaded_evidence(db, expected.project_id)
        if db.get_bind().dialect.name == "sqlite" and not already_preloaded:
            with self.factory() as pre_db:
                preload_registered_call(pre_db, run=expected)
                preloaded = capture_preloaded_evidence(pre_db)
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            bind_preloaded_evidence(db, preloaded)
            already_preloaded = preloaded is not None
        run = lock_run(db, expected.run_id, preflight=not already_preloaded)
        if not run or run.version != expected.version or run.phase != expected.phase:
            raise invalid()
        authorize(db, run, self.calls.settings, self.job)
        if check_config and run.config != self.config:
            raise StaleExecutionConfig()
        return run

    def _pause(self, db, run):
        from .synthesis_worker import pause_at_checkpoint

        if not pause_at_checkpoint(db, self.job, run):
            return False
        if self.on_pause:
            self.on_pause(db, run)
        return True

    def load_or_save_map_plan(self, roots=None):
        with self.factory.begin() as db:
            run = self.lock(db)
            key = digest(
                [run.frozen, _execution_config(self.config), run.target, planning.PLANNER_VERSION]
            )
            rows = list(
                db.scalars(select(BatchRecord).filter_by(run_id=run.run_id, stage="map_plan"))
            )
            if len(rows) > 1:
                raise invalid()
            if not rows and roots is None:
                if (
                    "planner" in self.config
                    and db.scalar(
                        select(BatchRecord.digest)
                        .filter_by(run_id=run.run_id, stage="extract", protocol_version="verify-v3")
                        .limit(1)
                    )
                    is not None
                ):
                    raise invalid()
                return None
            if rows:
                row = rows[0]
                if (
                    row.digest != key
                    or row.state != "verified"
                    or row.protocol_version != "verify-v3"
                    or row.role != ""
                    or row.repair_round != 0
                    or row.attempts != []
                    or row.request_ids != []
                    or not isinstance(row.result, dict)
                    or row.checksum != digest(row.result)
                    or row.result.get("version") != planning.PLANNER_VERSION
                    or (roots is not None and roots != row.result.get("roots"))
                ):
                    raise invalid()
                roots = row.result.get("roots")
            if not isinstance(roots, list):
                raise invalid()
            inputs = []
            for root in roots:
                if (
                    not isinstance(root, dict)
                    or not isinstance(root.get("inputs"), list)
                    or not root["inputs"]
                    or not all(isinstance(k, str) and k for k in root["inputs"])
                    or not isinstance(root.get("request_sha256"), str)
                    or root.get("root_id") != digest([root["inputs"], root["request_sha256"]])
                ):
                    raise invalid()
                inputs.extend(root["inputs"])
            if len(set(inputs)) != len(inputs) or (rows and row.inputs != inputs):
                raise invalid()
            if not rows:
                result = dict(version=planning.PLANNER_VERSION, roots=roots)
                db.add(
                    BatchRecord(
                        run_id=run.run_id,
                        stage="map_plan",
                        digest=key,
                        ordinal=0,
                        inputs=inputs,
                        state="verified",
                        protocol_version="verify-v3",
                        role="",
                        repair_round=0,
                        attempts=[],
                        request_ids=[],
                        result=result,
                        checksum=digest(result),
                    )
                )
            return roots

    def _run_escalation_count(self, db, run, *, limit=None):
        used = 0
        rows = db.execute(
            select(
                BatchRecord.stage,
                BatchRecord.digest,
                BatchRecord.state,
                BatchRecord.request_ids,
                BatchRecord.attempts,
            )
            .filter_by(run_id=run.run_id)
            .execution_options(yield_per=32)
        )
        for stage, rec_digest, state, request_ids, attempts in rows:
            used += _validate_record_receipts(
                db, run, stage, rec_digest, state, request_ids, attempts
            )
            if limit is not None and used >= limit:
                return used
        return used

    def begin(self, stage, requests, inputs):
        key = (
            self.calls.run.run_id,
            stage,
            digest(
                [
                    self.calls.run.frozen,
                    _execution_config(self.config),
                    [sha256(r).hexdigest() for r in requests],
                ]
            ),
        )
        token = uuid4().hex
        ids = _expected_request_ids(key[0], stage, token)
        cached, _ = self._begin(key, inputs, token, ids, stage == "map")
        if cached is None:
            self.active = (key, token)
            self.calls.token = token
            self.calls.active_key = key
            self.calls.dispatched = False
        return cached

    def _begin(
        self,
        key,
        inputs,
        token,
        ids,
        count_map_batch,
        *,
        validation_retry=False,
        retry_error=None,
        _parallel=False,
        validate_prior=None,
        can_inherit: Callable[[dict], bool] | None = None,
        node_spec=None,
        escalation_body=None,
        protocol_attempt=None,
        **metadata,
    ):
        stage = key[1]
        dispatch = {}
        wire_fields = {}
        esc = self.calls.policy.escalation if escalation_body else None
        cached_result = None
        with self.factory.begin() as db:
            run = self.lock(db)
            with self._state_lock:
                self.ordinal += 1
                ordinal = self.ordinal
            row = db.get(BatchRecord, key)
            if not row:
                batch = dict(stage=stage, digest=key[2], ordinal=ordinal, inputs=inputs, **metadata)
            if not row and run.previous_id:
                parent = db.get(Run, run.previous_id)
                if _same_lineage(parent, run) and _same_execution_config(
                    parent.config, self.config
                ):
                    prior = db.get(BatchRecord, (parent.run_id, stage, key[2]))
                    matches = (
                        prior
                        and prior.inputs == inputs
                        and all(getattr(prior, k) == v for k, v in metadata.items())
                    )
                    split = None
                    reusable = prior and (
                        prior.state == "verified"
                        or (
                            prior.state == "rejected"
                            and prior.attempts
                            and prior.attempts[-1].get("outcome") == "split"
                        )
                    )
                    if reusable and matches and protocol_attempt:
                        protocol_attempt(prior)
                    if reusable and node_spec:
                        if not matches:
                            raise invalid()
                        self._validate_tiers(db, parent, prior, esc, escalation_body)
                        split = _recorded_outcome(prior, node_spec)
                    if split and split.kind == "split":
                        inherited = dict(
                            outcome="split",
                            reason=split.reason,
                            children=list(split.children),
                            node_digest=split.node_digest,
                            job=None,
                            restricted_identifiers=sorted(
                                extract_attempt_restricted_identifiers(prior.attempts)
                            ),
                        )
                        db.add(
                            BatchRecord(
                                run_id=run.run_id,
                                state="rejected",
                                result={},
                                checksum=digest({}),
                                attempts=[inherited],
                                **batch,
                            )
                        )
                        return split, False
                    if matches and prior.state == "verified":
                        if digest(prior.result) != prior.checksum:
                            raise invalid()
                        extract = stage in ("extract", "repair")
                        prior_ids = (
                            extract_attempt_restricted_identifiers(prior.attempts)
                            if extract
                            else set()
                        )
                        _validate_cached_result(
                            prior.result, validate_prior, require_extract=extract
                        )
                        inherited_attempts = (
                            [{"job": None, "restricted_identifiers": sorted(prior_ids)}]
                            if prior_ids
                            else []
                        )
                        if (
                            prior.run_id == run.run_id
                            or can_inherit is None
                            or can_inherit(prior.result)
                        ):
                            db.add(
                                BatchRecord(
                                    run_id=run.run_id,
                                    state="verified",
                                    result=prior.result,
                                    checksum=prior.checksum,
                                    attempts=inherited_attempts,
                                    **batch,
                                )
                            )
                            return prior.result, False
            if row:
                if row.inputs != inputs or any(getattr(row, k) != v for k, v in metadata.items()):
                    raise invalid()
                if protocol_attempt:
                    wire_fields = protocol_attempt(row)
                    if "validation_parent" in wire_fields:
                        # Reconciled corrections still belong to the original map batch.
                        count_map_batch = False
                    if (
                        "protocol_parent" in wire_fields
                        and row.attempts[-1].get("outcome") == "protocol_rejected"
                    ):
                        count_map_batch = False
                        if wire_fields.get("tier") == "escalation":
                            if (
                                self._run_escalation_count(db, run, limit=esc.stage2_run_cap)
                                >= esc.stage2_run_cap
                            ):
                                raise InvalidResponse("Escalation limit reached")
                            dispatch = wire_fields
                if node_spec:
                    self._validate_tiers(db, run, row, esc, escalation_body)
                outcome = _recorded_outcome(row, node_spec) if node_spec else None
                if row.state == "verified" or (outcome and outcome.kind == "split"):
                    if self.job and any(a.get("job") == self.job.job_id for a in row.attempts):
                        with self._state_lock:
                            self.progressed = True
                if outcome:
                    return outcome, False
                if row.state == "verified":
                    if digest(row.result) != row.checksum:
                        raise invalid()
                    cached_result = row.result
            if cached_result is None:
                with self._state_lock:
                    budget_failed = self._budget_failed
                if budget_failed:
                    if retry_error is not None:
                        if _parallel:
                            raise _ParallelValidationFailure(retry_error) from retry_error
                        raise retry_error
                    _raise_budget_failure(budget_failed)
                if self.job:
                    from .synthesis_worker import (
                        Paused,
                        check_next_batch,
                        pause_requested,
                    )

                    if pause_requested(db, run):
                        if _parallel:
                            if retry_error is not None:
                                raise _ParallelValidationFailure(retry_error) from retry_error
                            raise _ParallelPauseDefer()
                        if self._pause(db, run):
                            db.commit()
                            raise Paused
                        if retry_error is not None:
                            raise retry_error
                        check_next_batch(db, self.job, run)
                if row:
                    if row.state == "sent":
                        raise uncertain()
                    if (
                        node_spec
                        and row.attempts
                        and row.attempts[-1].get("outcome") == "retry_validation"
                    ):
                        count_map_batch = False
                    if validation_retry and row.state == "rejected":
                        if any(
                            a.get("budget_error")
                            for a in row.attempts
                            if a.get("version") == run.version
                        ):
                            with self._state_lock:
                                self._budget_failed = "response"
                            raise ResponseBudgetError("模型响应超过配置的字节上限")
                        attempts = _version_attempts(row, run)
                        if node_spec and row.attempts[-1].get("outcome") == "escalate_validation":
                            if (
                                not esc
                                or self._run_escalation_count(db, run, limit=esc.stage2_run_cap + 1)
                                > esc.stage2_run_cap
                            ):
                                raise invalid()
                            count_map_batch = False
                            dispatch = self._fallback_fields(
                                esc, escalation_body(), row.attempts[-1]
                            )
                        elif attempts >= 2 and not dispatch:
                            raise InvalidResponse("模型响应未通过校验")
                        if attempts == 1:
                            count_map_batch = False
                else:
                    if protocol_attempt:
                        wire_fields = protocol_attempt(None)
                    row = BatchRecord(run_id=key[0], attempts=[], **batch)
                    db.add(row)
                if (
                    not dispatch
                    and node_spec
                    and stage == "repair"
                    and metadata.get("role") == "primary"
                    and esc
                    and not any(a.get("version") == run.version for a in row.attempts)
                    and self._run_escalation_count(db, run, limit=esc.stage2_run_cap)
                    < esc.stage2_run_cap
                    and escalation_body() is not None
                ):
                    count_map_batch = False
                    dispatch = self._fallback_fields(
                        esc, escalation_body(), {"request": "direct_repair"}
                    )
                if count_map_batch:
                    with self._state_lock:
                        if self.remaining <= 0:
                            raise BatchLimit
                        self.remaining -= 1
                row.state = "sent"
                row.request_ids = ids
                row.attempts = [
                    *row.attempts,
                    dict(
                        job=self.job.job_id if self.job else None,
                        generation=self.job.attempt if self.job else 0,
                        version=run.version,
                        request=token,
                        count_map_batch=count_map_batch,
                        fenced_dispatch=True,
                        **(dispatch or wire_fields),
                        **(dict(request_id=ids[0]) if wire_fields and not dispatch else {}),
                    ),
                ]
        if cached_result is not None:
            _validate_cached_result(cached_result, validate_prior)
            return cached_result, False
        return "escalate" if dispatch else None, count_map_batch

    @staticmethod
    def _fallback_fields(esc, request, parent):
        return dict(
            tier="escalation",
            model=esc.model,
            protocol=esc.protocol,
            escalation_request_sha256=sha256(request).hexdigest(),
            parent_request=parent["request"],
            escalation_fingerprint=esc.config_fingerprint,
            input_upper=len(request),
            output_reserved=esc.window.output_reserve,
        )

    def _validate_tiers(self, db, run, row, esc, escalation_body):
        _validate_record_receipts(
            db, run, row.stage, row.digest, row.state, row.request_ids, row.attempts
        )
        parent = None
        versions = set()
        for index, attempt in enumerate(row.attempts):
            if attempt.get("tier") == "escalation" and _continues_protocol(row.attempts, index):
                if (
                    not esc
                    or not esc.structured_output_profile
                    or attempt.get("version") not in versions
                ):
                    raise invalid()
                continue
            if (
                not parent
                and attempt.get("tier") == "escalation"
                and row.stage == "repair"
                and attempt.get("parent_request") == "direct_repair"
            ):
                parent = {"request": "direct_repair"}
            if parent:
                if not esc or escalation_body() is None:
                    raise invalid()
                expected = self._fallback_fields(esc, escalation_body(), parent)
                if (
                    not expected.items() <= attempt.items()
                    or attempt.get("count_map_batch") is not False
                    or attempt.get("version") in versions
                ):
                    raise invalid()
                versions.add(attempt.get("version"))
                parent = None
            if attempt.get("outcome") == "escalate_validation":
                if (
                    not esc
                    or escalation_body() is None
                    or index == 0
                    or (
                        row.attempts[index - 1].get("outcome") != "retry_validation"
                        and sum(
                            1
                            for a in row.attempts[: index + 1]
                            if a.get("version") == attempt.get("version")
                            and not a.get("reconciled")
                            and not a.get("budget_error")
                        )
                        < planning.MAX_VALIDATION_ATTEMPTS_PER_NODE
                    )
                    or attempt.get("escalation_model") != esc.model
                    or attempt.get("escalation_fingerprint") != esc.config_fingerprint
                    or attempt.get("version") in versions
                ):
                    raise invalid()
                parent = attempt

    def _abort_unsent(
        self,
        key,
        token,
        *,
        count_map_batch=False,
        validation_retry=False,
        mark_budget_failed=True,
    ):
        if not validation_retry:
            self.calls.active_key = None
        with self.factory.begin() as db:
            run = self.lock(db)
            if mark_budget_failed:
                with self._state_lock:
                    self._budget_failed = self._budget_failed or "pre_dispatch"
            row = db.get(BatchRecord, key)
            if not row or row.state != "sent" or not row.attempts:
                return
            if row.attempts[-1]["request"] != token:
                return
            row.state = (
                "rejected"
                if validation_retry
                and (
                    row.attempts[-1].get("tier") == "escalation"
                    or _version_attempts(row, run) > 1
                    or (
                        len(row.attempts) > 1
                        and row.attempts[-2].get("outcome")
                        in ("retry_validation", "protocol_rejected")
                    )
                )
                else "retry"
            )
            row.attempts = row.attempts[:-1]
            row.request_ids = _restored_unsent_request_ids(
                run.run_id, row.stage, row.state, row.attempts
            )
            if mark_budget_failed:
                row.usage = {**(row.usage or {}), "pre_dispatch_budget_version": run.version}
            if count_map_batch:
                with self._state_lock:
                    self.remaining += 1

    def complete(self, result, *, valid):
        self.calls.active_key = None
        self._complete(*self.active, result, valid=valid, pause=True)
        self.active = None

    def _complete(
        self,
        key,
        token,
        result,
        *,
        valid,
        pause,
        allow_retry=True,
        grounded=None,
        error_reason=None,
        error_subtype=None,
        metrics=None,
        node_spec=None,
        capacity_reason=None,
        sensitive=False,
        escalation_body=None,
        protocol_failure=None,
    ):
        from .synthesis_worker import (
            Paused,
            check_guard_lease,
            pause_requested,
        )

        self.calls.check()
        with self.factory.begin() as db:
            run = self.lock(db)
            with self.calls._usage_lock:
                usage = dict(self.calls.usage)
            row = db.get(BatchRecord, key)
            if row.state != "sent" or row.attempts[-1]["request"] != token:
                raise invalid()
            row.state = "verified" if valid else "rejected"
            with self._state_lock:
                if not valid and not allow_retry:
                    self._budget_failed = "response"
                budget_failed = self._budget_failed
            attempt_patch = {}
            outcome = None
            exhausted = (
                node_spec
                and not valid
                and allow_retry
                and (
                    capacity_reason
                    or row.attempts[-1].get("tier") == "escalation"
                    or "validation_parent" in row.attempts[-1]
                    or (
                        _continues_protocol(row.attempts, len(row.attempts) - 1)
                        and "validation_parent" in row.attempts[-2]
                    )
                    or (
                        len(row.attempts) > 1
                        and row.attempts[-2].get("outcome") == "retry_validation"
                    )
                    or _version_attempts(row, run) >= planning.MAX_VALIDATION_ATTEMPTS_PER_NODE
                )
            )
            esc = self.calls.policy.escalation if exhausted else None
            escalate = bool(
                esc
                and escalation_body
                and capacity_reason is None
                and not sensitive
                and error_reason not in {"physical_leak", "sensitive_content"}
                and not budget_failed
                and row.role == "primary"
                and row.stage in {"extract", "repair"}
                and not any(
                    a.get("tier") == "escalation" and a.get("version") == run.version
                    for a in row.attempts
                )
                and self._run_escalation_count(db, run, limit=esc.stage2_run_cap)
                < esc.stage2_run_cap
                and escalation_body() is not None
            )
            if protocol_failure:
                attempt_patch.update(protocol_failure)
                escalate = False
            elif escalate:
                attempt_patch.update(
                    outcome="escalate_validation",
                    escalation_model=esc.model,
                    escalation_fingerprint=esc.config_fingerprint,
                )
            elif exhausted:
                children = node_spec.split_children
                reason = capacity_reason or "invalid_response"
                outcome = CallOutcome(
                    "split" if children else "terminal_invalid",
                    reason=reason,
                    node_digest=node_spec.node_digest,
                    children=children,
                )
                attempt_patch.update(
                    outcome=outcome.kind, reason=reason, node_digest=outcome.node_digest
                )
                if children:
                    attempt_patch["children"] = list(children)
            elif node_spec and not valid and allow_retry:
                attempt_patch["outcome"] = "retry_validation"
            if metrics:
                attempt_patch["usage"] = dict(metrics)
            if not valid and error_reason is not None:
                attempt_patch["error_reason"] = error_reason
                if error_subtype:
                    attempt_patch["error_subtype"] = error_subtype
            if not valid and not allow_retry:
                attempt_patch["budget_error"] = True
            if grounded:
                attempt_patch["restricted_identifiers"] = sorted(
                    value
                    for value in physical_restrictions(grounded)
                    if not self.calls.policy.escalation or self.calls.policy.key not in value
                )
            if attempt_patch:
                row.attempts = [*row.attempts[:-1], {**row.attempts[-1], **attempt_patch}]
            row.result = result if valid else {}
            row.checksum = digest(row.result)
            run.usage = row.usage = usage
            pause_pending = bool(self.job and pause_requested(db, run))
            paused = pause and pause_pending and self._pause(db, run)
            can_retry = (
                not valid
                and allow_retry
                and not budget_failed
                and not paused
                and not pause_pending
                and _version_attempts(row, run) == 1
            )
            if self.job:
                db.flush()
                check_guard_lease(db, self.job)
        if valid or (outcome and outcome.kind == "split"):
            with self._state_lock:
                self.progressed = True
        if paused:
            raise Paused
        if escalate:
            return False if pause_pending else "escalate"
        return outcome or can_retry

    def run_node(self, spec: NodeCallSpec, *, _parallel=False) -> CallOutcome:
        result = self.run_call(**spec.call, node_spec=spec, _parallel=_parallel)
        if isinstance(result, CallOutcome):
            return result
        answer, cached = result
        return CallOutcome("verified", result=answer, cached=cached, node_digest=spec.node_digest)

    def run_call(
        self,
        stage,
        request_bytes,
        inputs,
        *,
        model_spec,
        group_digest="",
        candidate_digest="",
        protocol_version="semantic_v2",
        role="",
        repair_round=0,
        count_map_batch=False,
        validate=None,
        validate_cached=None,
        can_inherit: Callable[[dict], bool] | None = None,
        grounded_collector=None,
        _parallel=False,
        node_spec=None,
        predicted_visible=0,
        prediction_inputs=None,
    ):
        run = self.calls.run
        self.calls.preflight_request(model_spec, stage, request_bytes)
        metadata = dict(
            group_digest=group_digest,
            candidate_digest=candidate_digest,
            protocol_version=protocol_version,
            role=role,
            repair_round=repair_round,
        )
        key = (
            run.run_id,
            stage,
            digest(
                [
                    run.frozen,
                    _execution_config(self.config),
                    stage,
                    protocol_version,
                    role,
                    repair_round,
                    group_digest,
                    candidate_digest,
                    sha256(request_bytes).hexdigest(),
                    # A supplement reopens all required evidence. Inventory remains blind.
                    *(
                        [self.supplement_id]
                        if getattr(self, "supplement_id", None) and stage not in ("inv_1", "inv_2")
                        else []
                    ),
                    *(
                        [node_spec.node_digest]
                        if node_spec and (node_spec.node.path or "planner" in self.config)
                        else []
                    ),
                ]
            ),
        )

        esc = self.calls.policy.escalation if node_spec else None
        if not (
            esc and esc.stage2_run_cap and role == "primary" and stage in {"extract", "repair"}
        ):
            esc = None

        @cache
        def escalation_packet():
            from .semantic_verify import Stage2ExtractWireV3

            info = llm_protocol.inspect_request(model_spec.protocol, request_bytes)
            try:
                packet, _ = esc.prepare_semantic(
                    info["system_prompt"],
                    info["user_content"],
                    esc.window.output_reserve,
                    Stage2ExtractWireV3,
                )
                esc.window.check_synthesis(packet.body_bytes)
            except ValueError:
                # Optional provider projection or input budget is incompatible.
                return None
            return packet

        def escalation_body():
            packet = escalation_packet()
            return packet.body_bytes if packet else None

        active_model, active_body = model_spec, request_bytes
        original_hash = sha256(request_bytes).hexdigest()
        profile = getattr(model_spec, "structured_output_profile", None)
        active_esc, active_esc_body = esc, None
        prepared_fallbacks = {}
        prediction = prediction_inputs if prediction_inputs is not None else predicted_visible

        retry_request = node_spec.retry_request if node_spec else None

        # Older unconfigured inventory receipts could include an ID without a wire hash.
        legacy_inventory = stage in ("inv_1", "inv_2") and not synthesis.configured(model_spec)

        formula_corrections = stage == "extract" and bool(
            self.config.get("extract_formula_corrections")
        )

        def corrected_body(model, previous):
            if not retry_request or not previous:
                return None
            try:
                return retry_request(model, previous.get("error_reason", ""))
            except BudgetError:
                if stage == "repair" or (
                    formula_corrections
                    and previous.get("error_reason") == "physical_formula_mismatch"
                ):
                    raise
                return None

        def downgrade(info, escalated, body):
            from .semantic_verify import escalation_fallback
            from .semantic_verify import fallback_request as prepare_fallback

            key = (info.parameter, escalated, body)
            if key not in prepared_fallbacks:
                prepared_fallbacks[key] = (
                    escalation_fallback(
                        model_spec, stage, esc, escalation_packet(), info, prediction
                    )
                    if escalated
                    else prepare_fallback(model_spec, stage, body, info, prediction)
                )
            return prepared_fallbacks[key]

        def protocol_attempt(row):
            nonlocal active_model, active_body, active_esc, active_esc_body
            attempts = row.attempts if row else []
            if stage == "repair":
                _validate_repair_parents(row, attempts, enabled=bool(retry_request))
            parent = _validate_protocol_chain(
                attempts, stage, formula_corrections=formula_corrections
            )
            # The original request identifies the node. Each send binds its own wire bytes.
            expected = original_hash
            replay_model, replay_body = model_spec, request_bytes
            fallback = fields = None
            version = None
            for index, entry in enumerate(attempts):
                if entry.get("version") != version:
                    version = entry.get("version")
                    expected = original_hash
                    replay_model, replay_body = model_spec, request_bytes
                escalated = entry.get("tier") == "escalation"
                body = replay_body
                checksum = expected
                if "validation_parent" in entry:
                    body = corrected_body(replay_model, _validation_parent(attempts, index))
                    if body is None:
                        raise invalid()
                    checksum = sha256(body).hexdigest()
                if (
                    not escalated
                    and "request" in entry
                    and entry.get("request_sha256") != checksum
                    and not (legacy_inventory and "request_sha256" not in entry)
                ):
                    raise invalid()
                if entry.get("outcome") != "protocol_rejected":
                    continue
                if not (
                    esc and esc.structured_output_profile and escalation_packet()
                    if escalated
                    else profile
                ):
                    raise invalid()
                fallback = downgrade(
                    ProtocolErrorInfo("unsupported_parameter", entry["parameter"]), escalated, body
                )
                if not fallback or sha256(fallback[1]).hexdigest() != entry["fallback_sha256"]:
                    raise invalid()
                if escalated:
                    if not entry.get("parent_request"):
                        raise invalid()
                    fields = self._fallback_fields(
                        esc, fallback[1], {"request": entry["parent_request"]}
                    )
                    fields["protocol_parent"] = entry["request"]
                    if (
                        index + 1 < len(attempts)
                        and attempts[index + 1].get("version") == version
                        and not fields.items() <= attempts[index + 1].items()
                    ):
                        raise invalid()
                else:
                    expected = entry["fallback_sha256"]
                    replay_model = replace(model_spec, structured_output_profile=fallback[0])
                    replay_body = fallback[1]
            if attempts and attempts[-1].get("outcome") == "protocol_stop":
                raise InvalidResponse("Protocol rejected")
            if not parent or parent["version"] != run.version:
                active_model, active_body = model_spec, request_bytes
                active_esc, active_esc_body = esc, None
                fields = dict(request_sha256=original_hash)
            elif parent.get("tier") == "escalation":
                if not fields or not fallback:
                    raise invalid()
                active_esc = replace(esc, structured_output_profile=fallback[0])
                active_esc_body = fallback[1]
                return fields
            else:
                active_model, active_body = replay_model, replay_body
                fields = dict(request_sha256=parent["fallback_sha256"])
                if attempts[-1] is parent:
                    fields["protocol_parent"] = parent["request"]
            if retry_request:
                if stage == "repair":
                    fields["candidate_digest"] = candidate_digest
                validation = _validation_parent(attempts, len(attempts))
                correction = corrected_body(active_model, validation)
                if correction is not None:
                    active_body = correction
                    fields.update(
                        request_sha256=sha256(correction).hexdigest(),
                        validation_parent=validation["request"],
                    )
                    if stage == "repair":
                        fields["validation_digest"] = _repair_validation_digest(
                            validation, fields["request_sha256"], key[2], candidate_digest
                        )
                    elif stage == "extract":
                        fields["validation_digest"] = _extract_validation_digest(
                            validation, fields["request_sha256"]
                        )
            return fields

        retry_error = None
        while True:
            token = uuid4().hex
            req_id = request_id(run.run_id, token, stage)
            admit = call_admitter(
                run=run,
                job=self.job,
                key=key,
                token=token,
                req_id=req_id,
                settings=self.calls.settings,
                check_pause=True,
                policy=self.calls.policy,
                check_policy=self.calls.check_policy,
            )
            validate_prior = (
                validate_cached
                if validate_cached is not None
                else (
                    (lambda ans: validate(ans, set()))
                    if grounded_collector is not None
                    else validate
                )
                if validate is not None
                else None
            )
            cached, count_map_batch = self._begin(
                key,
                inputs,
                token,
                [req_id],
                count_map_batch,
                validation_retry=True,
                retry_error=retry_error,
                _parallel=_parallel,
                validate_prior=validate_prior,
                can_inherit=can_inherit,
                node_spec=node_spec,
                escalation_body=escalation_body if esc else None,
                protocol_attempt=protocol_attempt
                if retry_request
                or synthesis.configured(model_spec)
                or (esc and esc.structured_output_profile)
                else None,
                **metadata,
            )
            dispatch = cached == "escalate" and esc is not None
            if isinstance(cached, CallOutcome):
                return cached
            if cached is not None and not dispatch:
                return cached, True
            received = False
            metrics = {}
            attempt_grounded = set()
            if dispatch and active_esc_body is None:
                active_esc_body = escalation_body()
            options = {"escalation": active_esc} if dispatch else {}
            if node_spec:
                options["split_capacity"] = True
                if node_spec.harvest:
                    options["harvest"] = lambda answer, found=attempt_grounded: found.update(
                        physical_restrictions(node_spec.harvest(answer))
                    )
            from .synthesis_worker import Paused

            try:
                result, received = self.calls.invoke_request(
                    active_model if not dispatch else model_spec,
                    stage,
                    active_esc_body if dispatch else active_body,
                    key=req_id,
                    batches=int(count_map_batch),
                    admit=admit,
                    metrics=metrics,
                    **options,
                )
                if validate:
                    if grounded_collector is not None:
                        validated = validate(result, attempt_grounded)
                    else:
                        validated = validate(result)
                    if validated is not None:
                        result = validated
            except ProtocolRejectedError as exc:
                failure = dict(outcome="protocol_stop")
                try:
                    if (dispatch and esc.structured_output_profile and active_esc is esc) or (
                        not dispatch and profile and active_model is model_spec
                    ):
                        fallback = downgrade(exc.info, dispatch, active_body)
                        if fallback and fallback[1] != (
                            active_esc_body if dispatch else active_body
                        ):
                            self.calls.preflight_request(
                                model_spec
                                if dispatch
                                else replace(model_spec, structured_output_profile=fallback[0]),
                                stage,
                                fallback[1],
                                escalation=replace(esc, structured_output_profile=fallback[0])
                                if dispatch
                                else None,
                            )
                            failure = dict(
                                outcome="protocol_rejected",
                                parameter=exc.info.parameter,
                                fallback_sha256=sha256(fallback[1]).hexdigest(),
                            )
                finally:
                    self._complete(
                        key, token, {}, valid=False, pause=not _parallel, protocol_failure=failure
                    )
                if failure["outcome"] == "protocol_stop":
                    raise InvalidResponse("Protocol rejected") from None
                count_map_batch = False
                continue
            except _AdmitPauseRequested:
                self._abort_unsent(
                    key,
                    token,
                    count_map_batch=count_map_batch,
                    validation_retry=True,
                    mark_budget_failed=False,
                )
                if _parallel:
                    if retry_error is not None:
                        raise _ParallelValidationFailure(retry_error) from retry_error
                    raise _ParallelPauseDefer() from None
                from .synthesis_worker import check_next_batch

                with self.factory.begin() as db:
                    live = self.lock(db)
                    paused = self._pause(db, live)
                    if not paused and retry_error is None:
                        check_next_batch(db, self.job, live)
                if paused:
                    raise Paused from None
                if retry_error is not None:
                    raise retry_error from None
                continue
            except PreDispatchError:
                self._abort_unsent(
                    key, token, count_map_batch=count_map_batch, validation_retry=True
                )
                raise
            except PreDispatchAppError as exc:
                self._abort_unsent(
                    key,
                    token,
                    count_map_batch=count_map_batch,
                    validation_retry=True,
                    mark_budget_failed=False,
                )
                raise exc.original from None
            except (TypeError, ValueError, KeyError, IndexError, InvalidResponse) as exc:
                if dispatch and received and node_spec.harvest:
                    attempt_grounded.update(node_spec.harvest(result))
                attempt_grounded = physical_restrictions(attempt_grounded)
                is_budget = isinstance(exc, BudgetError)
                if attempt_grounded and grounded_collector is not None:
                    grounded_collector(attempt_grounded)
                if received or isinstance(exc, InvalidResponse):
                    from .semantic_wire import MentionValidationError

                    error_reason = classify_validation_error(exc)
                    error_subtype = exc.subtype if isinstance(exc, MentionValidationError) else None
                    payload = dict(
                        run_id=run.run_id,
                        stage=stage,
                        role=role,
                        model=esc.model if dispatch else model_spec.model,
                        error_reason=error_reason,
                        **metrics,
                    )
                    logger.warning(
                        "Semantic model attempt rejected %s",
                        format_diagnostic_fields(payload),
                        extra=payload,
                    )
                    can_retry = self._complete(
                        key,
                        token,
                        {},
                        valid=False,
                        error_reason=error_reason,
                        error_subtype=error_subtype,
                        pause=not _parallel and not is_budget,
                        allow_retry=not is_budget,
                        grounded=attempt_grounded or None,
                        metrics=metrics,
                        node_spec=node_spec,
                        sensitive=isinstance(exc, PolicyRejectionResponse),
                        escalation_body=escalation_body if esc else None,
                        capacity_reason=exc.reason
                        if isinstance(exc, OutputCapacityError)
                        else None,
                    )
                    if isinstance(can_retry, CallOutcome):
                        return can_retry
                    if can_retry:
                        retry_error = exc
                        count_map_batch = False
                        continue
                    if _parallel and not is_budget:
                        raise _ParallelValidationFailure(exc) from exc
                raise
            attempt_grounded = physical_restrictions(attempt_grounded)
            if attempt_grounded and grounded_collector is not None:
                grounded_collector(attempt_grounded)
            self._complete(
                key,
                token,
                result,
                valid=True,
                pause=not _parallel,
                grounded=attempt_grounded or None,
                metrics=metrics,
            )
            return result, False

    def run_nodes_parallel(self, specs: list[NodeCallSpec]) -> list[CallOutcome]:
        return self._wave([dict(spec=s) for s in specs], self.run_node)

    def run_calls_parallel(self, specs):
        return self._wave(specs, self.run_call)

    def _wave(self, specs, invoke):
        workers = min(len(specs), max(1, getattr(self, "max_parallel", 2)))
        if workers <= 1:
            return [invoke(**spec) for spec in specs]
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(invoke, **spec, _parallel=True) for spec in specs]
        results = []
        validation_error = None
        pause_deferred = False
        fatal_errors = []
        for future in futures:
            error = future.exception()
            if error is None:
                results.append(future.result())
            elif isinstance(error, _ParallelPauseDefer):
                pause_deferred = True
            elif isinstance(error, _ParallelValidationFailure):
                if validation_error is None:
                    validation_error = error.original
            else:
                fatal_errors.append(error)
        if fatal_errors:
            for error in fatal_errors:
                if isinstance(error, AppError) and error.code != "SYNTHESIS_USAGE_UNCERTAIN":
                    raise error
            for kind in (ResponseBudgetError, BudgetError, TimeoutError, AppError):
                for error in fatal_errors:
                    if isinstance(error, kind):
                        raise error
            raise fatal_errors[0]
        if self.job:
            from .synthesis_worker import Paused

            with self.factory.begin() as db:
                paused = self._pause(db, self.lock(db))
            if paused:
                raise Paused
        if pause_deferred:
            raise uncertain()
        if validation_error is not None:
            raise validation_error
        return results

    @contextmanager
    def _legacy_attempt(self, *, map_batch):
        try:
            yield
        except PreDispatchError:
            # A legacy map can already have sent its first request before verification fails.
            if not map_batch or not self.calls.dispatched:
                self._abort_unsent(*self.active, count_map_batch=map_batch)
                self.active = None
            raise
        except PreDispatchAppError as exc:
            if not self.calls.dispatched:
                self._abort_unsent(
                    *self.active, count_map_batch=map_batch, mark_budget_failed=False
                )
                self.active = None
            raise exc.original from None
        except (TypeError, ValueError, KeyError, IndexError, InvalidResponse):
            if self.calls.received:
                self.complete({}, valid=False)
            raise
        finally:
            self.calls.active_key = None

    def extract(self, batch, extract):
        self.calls.preflight_request(self.calls.models[0], "map", batch.generate)
        self.calls.preflight_request(self.calls.models[1], "verify", batch.verify)
        cached = self.begin("map", [batch.generate, batch.verify], [s["id"] for s in batch.sources])
        if cached is not None:
            return {k: [parse_statement(v) for v in values] for k, values in cached.items()}, {}
        with self._legacy_attempt(map_batch=True):
            rules, issues = extract(batch, self.calls.run.target, self.calls)
        data = {k: [v.model_dump() for v in values] for k, values in rules.items()}
        self.complete(data, valid=not issues)
        return rules, issues

    def reduce(self, stage, request):
        import json

        self.calls.preflight_request(self.calls.models[0], stage, request)
        keys = list(json.loads(json.loads(request)["messages"][1]["content"])["rules"])
        cached = self.begin(stage, [request], keys)
        if cached is not None:
            return cached
        with self._legacy_attempt(map_batch=False):
            result = self.calls(stage, request)
        self.complete(result, valid=result == {"review": []})
        return result


class BatchLimit(Exception):
    pass
