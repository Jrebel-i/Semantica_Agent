"""FastAPI application factory for Semantica DataAgent modular monolith."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy.exc import SQLAlchemyError

from semantica_agent.config import Settings, get_settings
from semantica_agent.core.envelope import make_envelope
from semantica_agent.core.errors import AppError, register_exception_handlers
from semantica_agent.core.request_context import (
    get_request_id,
    get_trace_id,
    register_request_context_middleware,
)
from semantica_agent.db.engine import create_db_engine
from semantica_agent.db.migrate import get_expected_migration_head
from semantica_agent.modules.builds.router import router as builds_router
from semantica_agent.modules.chat.analysis import router as analysis_router
from semantica_agent.modules.chat.cli_contributions import router as cli_contributions_router
from semantica_agent.modules.chat.grants import router as grant_router
from semantica_agent.modules.chat.router import router as chat_router
from semantica_agent.modules.chat.router import share_router
from semantica_agent.modules.credentials.router import router as credentials_router
from semantica_agent.modules.distillation import alignment, batch, regeneration
from semantica_agent.modules.distillation.evolution.governance_router import (
    router as governance_router,
)
from semantica_agent.modules.distillation.feedback_router import router as feedback_router
from semantica_agent.modules.distillation.router import router as distillation_router
from semantica_agent.modules.distillation.scans import router as scan_router
from semantica_agent.modules.distillation.synthesis_router import router as synthesis_router
from semantica_agent.modules.distillation.synthesis_task_router import (
    router as synthesis_task_router,
)
from semantica_agent.modules.documents.migrator import HttpPlatformDualModelClient
from semantica_agent.modules.documents.router import router as documents_router
from semantica_agent.modules.evaluation.case_router import router as case_router
from semantica_agent.modules.evaluation.router import router as ticket_router
from semantica_agent.modules.evaluation.run_router import router as evaluation_run_router
from semantica_agent.modules.iam.dingtalk import HttpDingTalkClient
from semantica_agent.modules.iam.router import router as iam_router
from semantica_agent.modules.iam.usecases import ensure_builtin_roles
from semantica_agent.modules.jobs.router import router as jobs_router
from semantica_agent.modules.mcp.clarifications import router as cli_clarifications_router
from semantica_agent.modules.mcp.router import router as mcp_router
from semantica_agent.modules.operations.healthcheck import HttpInfraHealthChecker
from semantica_agent.modules.operations.probing import (
    HttpAgentRunnerVerifier,
    HttpLiteLlmModelProber,
)
from semantica_agent.modules.operations.router import router as operations_router
from semantica_agent.modules.operations.traces import TraceQueue
from semantica_agent.modules.projects.router import router as projects_router
from semantica_agent.modules.query.cli_execution import router as cli_plan_router
from semantica_agent.modules.query.cli_physical import router as cli_physical_router
from semantica_agent.modules.query.result_export import router as result_router
from semantica_agent.modules.retrieval.router import router as retrieval_router
from semantica_agent.modules.semantics.router import router as semantics_router
from semantica_agent.modules.system.router import router as system_router
from semantica_agent.modules.system.usecases import check_readiness, ensure_bootstrap_state
from semantica_agent.modules.warehouse.gateway import HttpDtbGatewayClient
from semantica_agent.modules.warehouse.router import router as warehouse_router
from semantica_agent.modules.workspace.model_gateway import ModelGateway
from semantica_agent.modules.workspace.router import router as workspace_router

logger = logging.getLogger("semantica_agent.app")


def _safe_static_file(static_dir: Path, relative_path: str) -> Path | None:
    """Resolve a static file inside static_dir, preventing path traversal."""
    root = static_dir.resolve()
    candidate = (root / relative_path).resolve()
    if not candidate.is_relative_to(root):
        return None
    if candidate.is_file():
        return candidate
    return None


def _register_api_and_mcp_fallbacks(app: FastAPI) -> None:
    """Ensure unknown /api/* and /mcp/* routes always return JSON ApiEnvelope 404."""

    @app.api_route(
        "/api/{rest:path}",
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"],
        include_in_schema=False,
    )
    def api_not_found(rest: str) -> None:
        raise AppError.not_found("NOT_FOUND", f"API endpoint '/api/{rest}' not found")

    @app.api_route(
        "/mcp/{rest:path}",
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"],
        include_in_schema=False,
    )
    def mcp_not_found(rest: str) -> None:
        raise AppError.not_found("NOT_FOUND", f"MCP endpoint '/mcp/{rest}' not found")


def _register_static_spa_routes(app: FastAPI, static_dir: Path | None) -> None:
    """Serve built Vite assets and SPA deep links when static_dir is available."""
    if static_dir is None or not static_dir.is_dir():

        @app.get("/", include_in_schema=False)
        def root_without_static(request: Request) -> JSONResponse:
            envelope = make_envelope(
                code="OK",
                message="Semantica DataAgent API is running (static frontend not configured)",
                request_id=get_request_id(request),
                trace_id=get_trace_id(request),
                data={"build_id": request.app.state.build_id},
            )
            return JSONResponse(status_code=200, content=envelope.model_dump(mode="json"))

        return

    @app.get("/assets/{file_path:path}", include_in_schema=False)
    def serve_built_asset(file_path: str) -> FileResponse:
        asset = _safe_static_file(static_dir, f"assets/{file_path}")
        if asset is None:
            raise HTTPException(status_code=404, detail="Static asset not found")
        return FileResponse(asset)

    @app.get("/build-meta.json", include_in_schema=False)
    def serve_build_meta() -> FileResponse:
        manifest = _safe_static_file(static_dir, "build-meta.json")
        if manifest is None:
            raise HTTPException(status_code=404, detail="Build manifest not found")
        return FileResponse(
            manifest,
            media_type="application/json",
            headers={"Cache-Control": "no-cache"},
        )

    @app.api_route("/{full_path:path}", methods=["GET", "HEAD"], include_in_schema=False)
    def serve_spa_deeplink(full_path: str) -> FileResponse:
        if full_path:
            static_file = _safe_static_file(static_dir, full_path)
            if static_file is not None:
                return FileResponse(static_file)
        index_html = _safe_static_file(static_dir, "index.html")
        if index_html is None:
            raise HTTPException(status_code=404, detail="Frontend index.html not found")
        return FileResponse(
            index_html,
            media_type="text/html",
            headers={"Cache-Control": "no-cache"},
        )


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create and configure the FastAPI application instance."""
    resolved_settings = settings or get_settings()
    expected_head = get_expected_migration_head(resolved_settings.migrations_dir)

    @asynccontextmanager
    async def lifespan(app_instance: FastAPI) -> AsyncIterator[None]:
        engine = create_db_engine(resolved_settings.database_url)
        engine.update_execution_options(zone_a_root=resolved_settings.resolved_zone_a_snapshot_root)
        app_instance.state.engine = engine
        if resolved_settings.chat_sandbox:
            from semantica_agent.modules.chat.sandbox import for_gateway

            app_instance.state.chat_sandbox = for_gateway(
                engine, **resolved_settings.chat_sandbox.model_dump()
            )
        try:
            readiness = check_readiness(
                engine,
                expected_head,
                resolved_settings.database_url,
            )
            if readiness.checks.migrations == "ok" or readiness.checks.migrations == "missing":
                ensure_bootstrap_state(engine, resolved_settings)
                ensure_builtin_roles(engine)
        except SQLAlchemyError:
            logger.warning("Database unavailable during startup; readiness probe will report 503")
        cleanup = None
        if resolved_settings.chat_sandbox:
            cleanup = asyncio.create_task(app_instance.state.chat_sandbox.maintain())
        app_instance.state.traces = TraceQueue(app_instance.state)
        app_instance.state.traces.start()
        try:
            yield
        finally:
            await asyncio.to_thread(app_instance.state.traces.close)
            if cleanup:
                cleanup.cancel()
                with suppress(asyncio.CancelledError):
                    await cleanup
            engine.dispose()

    app = FastAPI(
        title="Semantica DataAgent API",
        version=resolved_settings.app_version,
        lifespan=lifespan,
    )
    app.state.settings = resolved_settings
    app.state.expected_migration_head = expected_head
    app.state.dingtalk_client = HttpDingTalkClient(resolved_settings)
    app.state.dtb_gateway_client = HttpDtbGatewayClient(resolved_settings)
    app.state.infra_health_checker = HttpInfraHealthChecker(
        test_mode=resolved_settings.app_env == "test"
    )
    app.state.agent_runner_verifier = HttpAgentRunnerVerifier(
        verify_url=resolved_settings.runner_verifier_url
    )
    app.state.model_capability_prober = HttpLiteLlmModelProber()
    app.state.personal_model_gateway = ModelGateway()
    app.state.zone_a_migration_client = HttpPlatformDualModelClient(
        timeout_seconds=resolved_settings.zone_a_migration_timeout_seconds
    )

    register_request_context_middleware(app, resolved_settings.resolved_build_id)
    register_exception_handlers(app)
    app.include_router(system_router)
    app.include_router(jobs_router)
    app.include_router(iam_router)
    app.include_router(projects_router)
    app.include_router(credentials_router)
    app.include_router(documents_router)
    app.include_router(semantics_router)
    app.include_router(builds_router)
    app.include_router(retrieval_router)
    app.include_router(mcp_router)
    app.include_router(cli_clarifications_router)
    app.include_router(cli_contributions_router)
    app.include_router(chat_router)
    app.include_router(analysis_router)
    app.include_router(share_router)
    app.include_router(cli_plan_router)
    app.include_router(cli_physical_router)
    app.include_router(result_router)
    app.include_router(grant_router)
    app.include_router(warehouse_router)
    app.include_router(operations_router)
    app.include_router(distillation_router)
    app.include_router(governance_router)
    app.include_router(synthesis_router)
    app.include_router(synthesis_task_router)
    app.include_router(alignment.router)
    app.include_router(batch.router)
    app.include_router(regeneration.router)
    app.include_router(feedback_router)
    app.include_router(scan_router)
    app.include_router(ticket_router)
    app.include_router(case_router)
    app.include_router(evaluation_run_router)
    app.include_router(workspace_router)
    _register_api_and_mcp_fallbacks(app)
    _register_static_spa_routes(app, resolved_settings.static_dir)

    return app
