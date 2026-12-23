"""Persist one stage at a time. No database locks are held over gateway calls."""

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from hashlib import sha256
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from semantica_agent.config import Settings
from semantica_agent.semantic_audit.diagnostics import (
    classify_validation_error,
    extract_usage_metrics,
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

STAGE1_PROTOCOL_V2 = "stage1-semantic-v2"
STAGE1_PROTOCOL_V3 = "stage1-semantic-v3"
ROUTE_VERSION = "statement-route-v1"

EXECUTION_V3 = dict(
    protocol=STAGE1_PROTOCOL_V3,
    grounding=GROUNDING_VERSION,
    route=ROUTE_VERSION,
    planner=PLANNER_VERSION,
    repair="replacement-v1",
)


CALL_V3 = "stage1-call-v3"
CAPACITY_REASONS = {"finish_length", "content_bytes", "wire_bytes"}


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
    if stage.startswith("audit_repair"):
        return 4
    if stage.startswith("audit"):
        return 2
    if stage.startswith("repair"):
        return 3
    if stage.startswith("cross_piece_audit"):
        return 5
    return -1


@dataclass(frozen=True)
class NodeCall:
    node: RequestNode
    input_upper: int
    output_reserved: int
    children: Callable[[], list[dict]]

    def reservation(self, plan, request_sha256, attempt):
        return dict(
            _checkpoint=CALL_V3,
            kind="sent",
            node_digest=node_digest(plan, self.node),
            root=self.node.root_id,
            path=self.node.path,
            depth=self.node.depth,
            request_sha256=request_sha256,
            task_attempt=attempt,
            accounting=dict(input_upper=self.input_upper, output_reserved=self.output_reserved),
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


def _decode_node(row, encoded, attempt):
    data = json.loads(encoded)
    if (
        not isinstance(data, dict)
        or data.get("_checkpoint") != CALL_V3
        or data["request_sha256"] != row.request_sha256
        or not isinstance(data["path"], str)
        or type(data["depth"]) is not int
        or data["depth"] != len(data["path"])
        or data["depth"] > MAX_SPLIT_DEPTH
        or set(data["path"]) - {"L", "R"}
        or type(data["task_attempt"]) is not int
        or data["task_attempt"] > attempt
        or not isinstance(data["accounting"], dict)
        or data["role"] != row.role
        or data["model"] != row.model_name
        or data["stage"] != row.stage
        or data["batch"] != row.batch_number
        or (data["kind"] == "split") != ("children" in data)
        or (data["kind"] == "success") != (row.state == "succeeded")
        or (data["kind"] == "success") != ("answer" in data)
    ):
        raise ValueError("INVALID_CHECKPOINT")
    return data


class SplitNode(Exception):
    """A confirmed, committed subdivision that must be traversed on every replay."""


class Superseded(Exception):
    """The task was retried or completed while this worker was running."""


def latest_migration_call(session: Session, task_id: str) -> ZoneAMigrationCall | None:
    return session.scalar(
        select(ZoneAMigrationCall)
        .filter_by(task_id=task_id)
        .order_by(ZoneAMigrationCall.created_at.desc(), ZoneAMigrationCall.call_id.desc())
        .limit(1)
    )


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
    _call_meta_cache: dict = field(default_factory=dict, init=False, repr=False)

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

    def freeze_semantic_v3(self, pieces, generate_model, verify_model):
        self._freeze(pieces, generate_model, verify_model, semantic=True, execution=EXECUTION_V3)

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
            rows = session.scalars(
                select(ZoneAMigrationCall).where(
                    ZoneAMigrationCall.task_id == self.task_id,
                    ZoneAMigrationCall.state == "succeeded",
                    ZoneAMigrationCall.stage.like(f"{stage_prefix}%"),
                )
            )
            for row in rows:
                if row.batch_number in audited or not row.response_json:
                    continue
                decoded = json.loads(row.response_json)
                if not isinstance(decoded, dict):
                    continue
                if decoded.get("_checkpoint") == CALL_V3:
                    if decoded.get("kind") != "success" or not isinstance(
                        decoded.get("answer"), dict
                    ):
                        raise DualModelCallError(
                            stage=stage_prefix,
                            code="CHECKPOINT_INCOMPLETE",
                            message="生成回执不完整",
                        )
                    updated = dict(decoded, answer=redact_fn(decoded["answer"]))
                else:
                    updated = redact_fn(decoded)
                encoded = json.dumps(updated, ensure_ascii=False, allow_nan=False)
                if encoded != row.response_json:
                    row.response_json = encoded
                    if decoded.get("_checkpoint") == CALL_V3:
                        self._call_meta_cache.pop((row.call_id, row.state, row.error_code), None)
                        self._node_meta(row)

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
        signature = (
            row.batch_number,
            row.stage,
            row.role,
            row.model_name,
            row.request_sha256,
            sha256(row.response_json.encode()).digest(),
        )
        cached = self._call_meta_cache.get(key)
        if cached is not None:
            previous, data = cached
            if signature != previous:
                raise ValueError("CHANGED_RECEIPT")
            return data
        data = _decode_node(row, row.response_json, self.attempt)
        if data["kind"] == "success" and not isinstance(data.pop("answer"), dict):
            raise ValueError("INVALID_ANSWER")
        self._call_meta_cache[key] = signature, data
        return data

    def lookup_node(
        self, session, task, number, stage, role, model, reservation, node_call, validate, check
    ):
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
        live = set()
        has_later = has_descendants = False
        root, _, wave = reservation["root"].rpartition("_w")
        cur_rank = _stage_rank(stage)
        latest = None
        try:
            for row in rows:
                latest = row.call_id
                if row.state == "sent":
                    raise Superseded
                live.add((row.call_id, row.state, row.error_code))
                data = self._node_meta(row)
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
                        (row_rank == 5 and cur_rank < 5)
                        or (cur_rank == 0 and row_rank >= 1)
                        or (number > 0 and row.batch_number == number and row_rank > cur_rank)
                        or (
                            cur_rank >= 1
                            and cur_rank < 5
                            and row_rank >= 1
                            and row_rank < 5
                            and 1 <= number < row.batch_number
                        )
                    )
                ):
                    has_later = True
                if (
                    not same
                    and data["node_digest"] != reservation["node_digest"]
                    and row.request_sha256 != reservation["request_sha256"]
                ):
                    continue
                if (
                    found
                    or (row.batch_number, row.stage, row.role, row.model_name)
                    != (number, stage, role, model)
                    or any(
                        data[k] != v
                        for k, v in reservation.items()
                        if k not in ("kind", "task_attempt")
                    )
                ):
                    raise ValueError
                kind = data["kind"]
                if row.state == "unknown" and data["task_attempt"] < self.attempt:
                    continue
                if kind == "success" and row.state == "succeeded" and row.error_code is None:
                    found = row, data
                elif row.state != "failed" or not row.error_code:
                    raise ValueError
                elif kind == "validation_retry":
                    if row.error_code == "MODEL_RESPONSE_INVALID":
                        attempt = data["task_attempt"]
                        invalid = retries[attempt] = retries.get(attempt, 0) + 1
                        if (
                            data["invalid_response_retry_attempt"] != data["task_attempt"]
                            or invalid >= MAX_VALIDATION_ATTEMPTS_PER_NODE
                            or data["attempt"] != invalid
                        ):
                            raise ValueError
                    elif (
                        row.error_code != "MIGRATION_MODEL_INVALID_JSON"
                        or data["invalid_json_retry_attempt"] != data["task_attempt"]
                    ):
                        raise ValueError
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
                                and retries.get(data["task_attempt"], 0)
                                == MAX_VALIDATION_ATTEMPTS_PER_NODE - 1
                                and data["capacity_reason"] is None
                            )
                        )
                    ):
                        raise ValueError
                    found = row, data
                elif kind == "terminal" and data["reason"] == row.error_code:
                    if data["task_attempt"] == self.attempt or row.error_code in {
                        "MODEL_USAGE_OVERRUN",
                        "MIGRATION_BUDGET_EXHAUSTED",
                    }:
                        found = row, data
                else:
                    raise ValueError
            self.last_observed_id = latest
            kind = found[1]["kind"] if found else None
            if (
                self._call_meta_cache.keys() - live
                or (has_later and kind not in {"success", "split"})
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
                validate(answer)
                self.last_success_id = row.call_id
                return answer
        except (KeyError, TypeError, ValueError, IndexError, AttributeError) as exc:
            error = DualModelCallError(
                stage=stage, code="CHECKPOINT_INCOMPLETE", message="已保存的执行节点无效"
            )
            if prior := latest_migration_call(session, self.task_id):
                error.call_id = prior.call_id
            raise error from exc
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

    def _retry_node(self, call_id, prior, exc):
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
            if exc.code == "MIGRATION_MODEL_INVALID_JSON":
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
            diagnostic = _diagnostic(exc)
            marker.update(
                kind="validation_retry",
                attempt=1,
                reason=exc.code,
                diagnostic=diagnostic,
                error_types=[diagnostic["reason"]],
            )
            receipt = self._resolve(
                session, task, call_id, error=exc.code, encoded=json.dumps(marker)
            )
            self._node_meta(receipt)
            task.stage = prior
        return True

    def invoke_node(
        self, number, stage, role, model, request_sha256, check, call, validate, sanitize, node_call
    ):
        reservation = node_call.reservation(self.digest, request_sha256, self.attempt)
        reservation.update(stage=stage, role=role, model=model, batch=number)
        while True:
            with self.factory.begin() as session:
                task = self.lock(session)
                cached = self.lookup_node(
                    session,
                    task,
                    number,
                    stage,
                    role,
                    model,
                    reservation,
                    node_call,
                    validate,
                    check,
                )
                if cached is not None:
                    return cached
                prior = task.stage
                task.stage = _active_stage(stage)
                call_id = self._send(
                    session,
                    task,
                    number,
                    stage,
                    role,
                    model,
                    request_sha256,
                    reservation=reservation,
                )
            try:
                reply = call(call_id)
                try:
                    if not isinstance(reply, dict):
                        raise TypeError
                    if sanitize:
                        reply = sanitize(reply)
                    validate(reply)
                    encoded = json.dumps(
                        dict(reservation, kind="success", answer=reply),
                        ensure_ascii=False,
                        allow_nan=False,
                    )
                except (ValueError, TypeError, KeyError, IndexError) as exc:
                    raise DualModelCallError(
                        stage=stage, code="MODEL_RESPONSE_INVALID", message="模型响应不完整"
                    ) from exc
            except Superseded:
                raise
            except Exception as exc:
                if self._retry_node(call_id, prior, exc):
                    continue
                raise self._failure(
                    call_id, stage, exc, prior_stage=prior, diagnostics=True, node_call=node_call
                ) from None
            with self.factory.begin() as session:
                task = self.lock(session)
                receipt = self._resolve(session, task, call_id, encoded=encoded)
                self._node_meta(receipt)
                task.stage = prior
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
        with self.factory.begin() as session:
            task = self.lock(session)
            if node_call:
                row = session.get(ZoneAMigrationCall, call_id)
                marker = json.loads(row.response_json)
                marker.update(
                    kind="terminal",
                    reason=exc.code,
                    capacity_reason=exc.capacity_reason,
                    **(json.loads(encoded) if encoded else {}),
                )
                self.confirm_split(node_call, exc, marker)
                encoded = json.dumps(marker, allow_nan=False)
            receipt = self._resolve(
                session, task, call_id, error=exc.code, keep=legacy, encoded=encoded
            )
            if node_call:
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
    ) -> Record:
        if node_call:
            return self.invoke_node(
                number,
                stage,
                role,
                model_name,
                request_sha256,
                check_fn,
                call_fn,
                validate_fn,
                sanitize_fn,
                node_call,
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
