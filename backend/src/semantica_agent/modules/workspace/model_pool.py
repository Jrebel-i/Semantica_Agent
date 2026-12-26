"""Per-user LiteLLM discovery and explicit selections scoped to a verified runner."""

import json
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session, load_only

from semantica_agent.config import Settings
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import (
    begin_read_snapshot,
    begin_sqlite_write,
    create_session_factory,
    database_session,
)
from semantica_agent.modules.credentials.models import Credential
from semantica_agent.modules.credentials.usecases import (
    PURPOSE_USER_LITELLM_SK,
    _validate_approved_gateway,
    resolve_credential_secret,
)
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import (
    SessionData,
    _format_utc,
    _utc_now,
    record_actor_audit,
)
from semantica_agent.modules.operations.models import AgentRunner
from semantica_agent.modules.operations.runners import (
    _is_runner_selectable,
    active_build,
    allowed,
    list_ready_runners_and_capabilities,
)

from .model_gateway import ModelGateway, ModelGatewayError
from .models import PersonalModelBinding, PersonalModelCatalog


class SetModelBinding(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent_id: str = Field(min_length=1, max_length=64)
    model_ids: list[str] | None = Field(max_length=1000)


class PersonalModel(BaseModel):
    model_id: str
    vision_supported: bool
    thinking_levels: list[str]


class PersonalRunnerPool(BaseModel):
    agent_id: str
    display_name: str
    protocol_family: str
    mode: Literal["inherit", "empty", "custom"]
    model_ids: list[str] | None
    selected_model_ids: list[str]
    models: list[PersonalModel]


class PersonalModelPool(BaseModel):
    bound: bool
    synced_at_utc: str | None
    sync_error: str | None
    runners: list[PersonalRunnerPool]


def _credential_query(user_id: str):
    return (
        select(Credential)
        .filter_by(owner_type="user", owner_id=user_id, purpose=PURPOSE_USER_LITELLM_SK)
        .options(load_only(Credential.metadata_json))
    )


def _credential(session: Session, user_id: str, *, lock: bool = False):
    query = _credential_query(user_id)
    if lock and not begin_sqlite_write(session):
        query = query.with_for_update()
    return session.scalar(query)


def _binding_ref(row: Credential) -> str:
    # Rewrapping the key during encryption rotation preserves this marker.
    return json.loads(row.metadata_json).get("binding_ref", row.credential_id)


def _catalog(row: Credential | None, catalog: PersonalModelCatalog | None, settings: Settings):
    if row is None or catalog is None:
        return None, None
    metadata = json.loads(row.metadata_json)
    url = metadata.get("base_url") or settings.default_litellm_base_url
    if url not in settings.parsed_approved_litellm_base_urls or catalog.binding_ref != metadata.get(
        "binding_ref", row.credential_id
    ):
        return None, None
    return catalog, url


def _stale():
    return AppError.conflict("MODEL_SYNC_STALE", "个人密钥或同步任务已变化，请刷新模型列表")


def sync_personal_models(
    engine: Engine,
    settings: Settings,
    gateway: ModelGateway,
    *,
    actor: SessionData,
    request_id: str,
) -> PersonalModelPool:
    require_permission(actor, "personal:workspace")
    uid = actor.user.user_id
    auth = resolve_credential_secret(
        engine, settings, owner_type="user", owner_id=uid, purpose=PURPOSE_USER_LITELLM_SK
    )
    url = _validate_approved_gateway(
        str(auth.metadata.get("base_url") or settings.default_litellm_base_url), settings
    )
    marker = auth.metadata.get("binding_ref", auth.credential_id)
    sync_id = uuid4().hex
    factory = create_session_factory(engine)
    with factory.begin() as session:
        row = _credential(session, uid, lock=True)
        if not row or row.credential_id != auth.credential_id or _binding_ref(row) != marker:
            raise _stale()
        catalog = session.get(PersonalModelCatalog, row.credential_id)
        if not catalog:
            catalog = PersonalModelCatalog(credential_id=row.credential_id, binding_ref=marker)
            session.add(catalog)
        elif catalog.binding_ref != marker:
            catalog.binding_ref = marker
            catalog.models_json = "{}"
            catalog.synced_at = None
            catalog.sync_failed = False
        catalog.sync_id = sync_id

    try:
        models = gateway.list_models(base_url=url, api_key=auth.secret)
    except ModelGatewayError:
        models = None

    with factory.begin() as session:
        row = _credential(session, uid, lock=True)
        catalog, _ = _catalog(
            row, session.get(PersonalModelCatalog, row.credential_id) if row else None, settings
        )
        if not catalog or catalog.sync_id != sync_id:
            raise _stale()
        catalog.sync_failed = models is None
        if models is not None:
            catalog.models_json = json.dumps(models)
            catalog.synced_at = _utc_now(None)
        record_actor_audit(
            session,
            actor,
            request_id=request_id,
            action="personal_models_synced",
            outcome="failed" if models is None else "success",
            now=_utc_now(None),
        )
    if models is None:
        raise AppError(
            status_code=502,
            code="MODEL_SYNC_FAILED",
            message="模型同步失败，已保留上次结果和个人选择",
        )
    return personal_models(engine, settings, actor=actor)


def personal_models(
    engine: Engine,
    settings: Settings,
    *,
    actor: SessionData,
    selection=None,
    registry_session: Session | None = None,
) -> PersonalModelPool:
    require_permission(actor, "personal:workspace")
    ready, caps = list_ready_runners_and_capabilities(
        engine, settings, selection=selection, registry_session=registry_session
    )
    uid = actor.user.user_id
    with database_session(engine) as session:
        # A resync followed by a change of preference must not select a model from the old catalog.
        begin_read_snapshot(session)
        query = (
            _credential_query(uid).add_columns(PersonalModelCatalog).outerjoin(PersonalModelCatalog)
        )
        cred, catalog = session.execute(query).one_or_none() or (None, None)
        catalog, url = _catalog(cred, catalog, settings)
        choices = select(PersonalModelBinding).filter_by(user_id=uid)
        if selection is not None:
            choices = choices.where(PersonalModelBinding.agent_id.in_(r.agent_id for r in ready))
        bindings = {r.agent_id: json.loads(r.model_ids_json) for r in session.scalars(choices)}
    models = json.loads(catalog.models_json) if catalog else {}
    if selection is not None:
        # Chat and evaluation validate one model against the same catalog and saved choices.
        models = {selection.model_id: models.get(selection.model_id, ())}
    fresh = {
        c.model_id: c
        for c in caps
        if not c.snapshot_stale
        and c.gateway_base_url == url
        and c.probe_status in {"ok", "partial"}
    }
    runners = []
    for runner in ready:
        saved = bindings.get(runner.agent_id)
        options = {}
        for key, protocols in models.items():
            if runner.protocol_family not in protocols:
                continue
            cap = fresh.get(key)
            options[key] = PersonalModel(
                model_id=key,
                vision_supported=bool(cap and cap.vision_supported),
                thinking_levels=cap.thinking_levels
                if cap and cap.thinking_status == "supported"
                else [],
            )
        chosen = runner.default_models if saved is None else saved
        runners.append(
            PersonalRunnerPool(
                agent_id=runner.agent_id,
                display_name=runner.display_name,
                protocol_family=runner.protocol_family,
                mode="inherit" if saved is None else "custom" if saved else "empty",
                model_ids=saved,
                selected_model_ids=[key for key in chosen if key in options],
                models=list(options.values()),
            )
        )
    return PersonalModelPool(
        bound=cred is not None,
        synced_at_utc=_format_utc(catalog.synced_at) if catalog and catalog.synced_at else None,
        sync_error="模型同步失败，已保留上次结果和个人选择"
        if catalog and catalog.sync_failed
        else None,
        runners=runners,
    )


def save_binding(
    engine: Engine,
    settings: Settings,
    change: SetModelBinding,
    *,
    actor: SessionData,
    request_id: str,
) -> PersonalModelPool:
    require_permission(actor, "personal:workspace")
    uid = actor.user.user_id
    ids = change.model_ids
    with create_session_factory(engine).begin() as session:
        cred = _credential(session, uid, lock=True)
        runner = session.get(AgentRunner, change.agent_id, with_for_update=True)
        if (
            not runner
            or not _is_runner_selectable(runner)
            or not allowed(settings, runner.agent_id, active_build(runner))
        ):
            raise AppError.invalid("RUNNER_NOT_READY", "运行器尚未就绪或已停用")
        existing = session.get(PersonalModelBinding, (uid, change.agent_id))
        if ids:
            if not cred:
                raise AppError.precondition_failed(
                    "CREDENTIAL_MISSING_USER_LITELLM_SK", "请先绑定个人模型密钥"
                )
            catalog, _ = _catalog(
                cred, session.get(PersonalModelCatalog, cred.credential_id), settings
            )
            models = json.loads(catalog.models_json) if catalog else {}
            # Retain a previously saved ID during a temporary loss of access.
            # personal_models still intersects every saved choice with the current catalog.
            saved = set(json.loads(existing.model_ids_json)) if existing else set()
            selected = set(ids)
            if len(ids) != len(selected) or any(
                runner.protocol_family not in models.get(key, []) for key in selected - saved
            ):
                raise AppError.invalid(
                    "MODEL_NOT_AVAILABLE", "所选模型重复、未授权或与运行器不兼容，请刷新"
                )
        if ids is None:
            if existing:
                session.delete(existing)
        elif existing:
            existing.model_ids_json = json.dumps(ids)
        else:
            session.add(
                PersonalModelBinding(
                    user_id=uid, agent_id=change.agent_id, model_ids_json=json.dumps(ids)
                )
            )
        record_actor_audit(
            session,
            actor,
            request_id=request_id,
            action="personal_models_selected",
            outcome="success",
            now=_utc_now(None),
        )
    return personal_models(engine, settings, actor=actor)
