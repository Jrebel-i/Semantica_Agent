"""Persist one stage at a time. No database locks are held over gateway calls."""

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from semantica_agent.semantic_audit.diagnostics import (
    classify_validation_error,
    extract_usage_metrics,
)
from semantica_agent.semantic_audit.wire import GROUNDING_VERSION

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
    planner="fixed-v1",
    repair="replacement-v1",
)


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

    def redact_prior_receipts(self, redact_fn: Callable[[Record], Record]) -> None:
        with self.factory.begin() as session:
            self.lock(session)
            audited = set(
                session.scalars(
                    select(ZoneAMigrationCall.batch_number).where(
                        ZoneAMigrationCall.task_id == self.task_id,
                        ZoneAMigrationCall.state == "succeeded",
                        ZoneAMigrationCall.stage.like("audit%"),
                    )
                )
            )
            rows = session.scalars(
                select(ZoneAMigrationCall).where(
                    ZoneAMigrationCall.task_id == self.task_id,
                    ZoneAMigrationCall.state == "succeeded",
                    ZoneAMigrationCall.stage == "extract",
                )
            )
            for row in rows:
                if row.batch_number in audited or not row.response_json:
                    continue
                decoded = json.loads(row.response_json)
                if not isinstance(decoded, dict):
                    continue
                updated = redact_fn(decoded)
                encoded = json.dumps(updated, ensure_ascii=False, allow_nan=False)
                if encoded != row.response_json:
                    row.response_json = encoded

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

    def _send(self, session, task, number, stage, role, model_name, request_sha256):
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

    def _failure(self, call_id, stage, exc, *, legacy=False, prior_stage=None, diagnostics=False):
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
            cause = exc.__cause__ if exc.code == "MODEL_RESPONSE_INVALID" else None
            diagnostic = {"reason": classify_validation_error(cause or exc)}
            if isinstance(exc.diagnostic, dict) and isinstance(
                usage := exc.diagnostic.get("usage"), dict
            ):
                diagnostic["usage"] = extract_usage_metrics(
                    usage,
                    finish_reason=usage.get("finish_reason"),
                    content_bytes=usage.get("content_bytes"),
                    wire_bytes=usage.get("wire_bytes"),
                )
            payload = {"diagnostic": diagnostic}
            if exc.code == "MIGRATION_MODEL_INVALID_JSON":
                payload["invalid_json_retry_attempt"] = self.attempt
            encoded = json.dumps(payload)
        with self.factory.begin() as session:
            task = self.lock(session)
            self._resolve(session, task, call_id, error=exc.code, keep=legacy, encoded=encoded)
            if prior_stage is not None:
                task.stage = prior_stage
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
    ) -> Record:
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
            task.stage = "generating" if stage in {"generate", "extract", "repair"} else "verifying"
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
