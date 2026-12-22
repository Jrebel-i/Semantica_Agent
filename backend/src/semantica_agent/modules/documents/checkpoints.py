"""Persist one stage at a time. No database locks are held over gateway calls."""

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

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


class Superseded(Exception):
    """The task was retried or completed while this worker was running."""


@dataclass
class Checkpoints:
    factory: sessionmaker
    task_id: str
    attempt: int
    digest: str
    limited_call: str | None = None
    retried_json: bool = False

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
            raise DualModelCallError(
                stage="plan",
                code="BATCH_PLAN_CHANGED",
                message="分片计划、模型或提示版本变化，请恢复原配置后重试",
            )
        return row

    def freeze(self, pieces: list[Piece], generate: Model, verify: Model) -> None:
        with self.factory.begin() as session:
            task = self.lock(session)
            task.status = "migrating"
            version = session.get(ZoneADocumentVersion, task.version_id)
            doc = session.get(ZoneADocument, task.doc_id, with_for_update=True)
            version.migration_status = "migrating"
            if doc.latest_version_id == task.version_id:
                doc.migration_status = "migrating"
            if task.batch_plan_sha256:
                if len(pieces) != len(task.batches) or any(
                    row.number != n or json.loads(row.anchor_json) != pieces[n - 1].anchor()
                    for n, row in enumerate(task.batches, 1)
                ):
                    raise DualModelCallError(
                        stage="plan", code="CHECKPOINT_INCOMPLETE", message="已冻结的分片记录不完整"
                    )
                return
            legacy = (
                task.generated_payload_json
                if (
                    len(pieces) == 1
                    and task.generate_model == generate.name
                    and "generated" in json.loads(task.completed_stages_json)
                )
                else None
            )
            task.batch_plan_sha256 = self.digest
            task.generate_model = generate.name
            task.verify_model = verify.name
            task.batches = [
                ZoneAMigrationBatch(
                    number=n,
                    anchor_json=json.dumps(piece.anchor()),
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

    def _resolve(self, session, task, call_id, *, encoded=None, error=None, keep=False):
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
        receipt.response_json = encoded
        receipt.error_code = error
        receipt.updated_at = task.updated_at = datetime.now(UTC)

    def _failure(self, call_id, stage, exc, *, legacy=False, prior_stage=None):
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
        if legacy and exc.code == "MIGRATION_MODEL_OUTPUT_LIMIT":
            self.limited_call = call_id
        with self.factory.begin() as session:
            task = self.lock(session)
            self._resolve(session, task, call_id, error=exc.code, keep=legacy)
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
                return json.loads(cached.response_json)
            if task.outstanding_call_id or session.scalar(calls.filter_by(state="sent")):
                raise Superseded
            check_fn()
            prior_stage = task.stage
            task.stage = "generating" if stage == "generate" else "verifying"
            call_id = self._send(session, task, number, stage, role, model_name, request_sha256)
        try:
            reply = call_fn(call_id)
            try:
                if not isinstance(reply, dict):
                    raise TypeError
                if validate_fn:
                    validate_fn(reply)
                encoded = json.dumps(reply, ensure_ascii=False, allow_nan=False)
            except (TypeError, ValueError, KeyError, IndexError) as exc:
                raise DualModelCallError(
                    stage=stage, code="MODEL_RESPONSE_INVALID", message="模型响应不完整"
                ) from exc
        except Superseded:
            raise
        except Exception as exc:
            raise self._failure(call_id, stage, exc, prior_stage=prior_stage) from None
        with self.factory.begin() as session:
            task = self.lock(session)
            self._resolve(session, task, call_id, encoded=encoded)
            task.stage = prior_stage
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
                # An overlapping worker might still commit this result. A lost
                # worker can only be replaced after explicit reconciliation.
                raise Superseded
            request_hash = sha256(model.check(stage, payload)).hexdigest()
            task.stage = batch.stage = active
            call_id = self._send(session, task, number, stage, "", model.name, request_hash)

        try:
            try:
                reply = call(call_id)
            except DualModelCallError as error:
                # A complete response with malformed JSON is a known receipt.
                # Allow one extra call across all pieces of this task attempt.
                if error.code != "MIGRATION_MODEL_INVALID_JSON" or self.retried_json:
                    raise
                with self.factory.begin() as session:
                    task = self.lock(session)
                    batch = session.get(ZoneAMigrationBatch, key)
                    if task.outstanding_call_id != call_id or batch.stage != active:
                        raise Superseded from error
                    self._resolve(session, task, call_id, error=error.code)
                    call_id = self._send(session, task, number, stage, "", model.name, request_hash)
                self.retried_json = True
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
