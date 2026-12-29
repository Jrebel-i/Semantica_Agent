"""Project Streamable HTTP. JSON responses only, no unsolicited server event stream."""

import hashlib
import json
import secrets
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm.exc import StaleDataError

from semantica_agent.core.errors import AppError
from semantica_agent.core.request_context import extract_bearer_token
from semantica_agent.db.engine import database_session
from semantica_agent.modules.workspace.service_accounts import verify_mcp_service_account_token

from . import turn
from .models import McpSession, TurnSession

router = APIRouter(include_in_schema=False)
VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
TOOLS = json.loads(Path(__file__).with_name("tools.json").read_text(encoding="utf8"))
BASE_TOOLS = TOOLS[:10]
EXTERNAL_CONTRIBUTION_TOOLS = {"submit_knowledge_correction", "submit_knowledge_supplement"}
EXTERNAL_STATUS_TOOL = "get_feedback_status"
INTERACTION_TOOL = "submit_completed_interaction"
EXTERNAL_INSTRUCTIONS = (
    "只用 tools/list 当前授权的工具。先 search_knowledge 核对已发布 C 区口径和获准 B 区物理信息。"
    "单次零命中先换词复查，权限不足、检索故障或取数受限不能证明知识缺失。"
    "用户明确纠正已有概念或指标用 submit_knowledge_correction，完整新定义查重后用 "
    "submit_knowledge_supplement，仅缺少必要定义或映射用 report_knowledge_gap。"
    "缺少关键条件先追问。先展示脱敏内容并取得用户明确确认，排除凭据、原始结果和完整聊天记录。"
    "无权时说明限制，不得借其他工具绕过。按实际回执告知编号和状态，登记不代表批准或上线。"
    "新纠错或补充使未执行计划失效，重新校验并请本人确认。已有 gap_id 则停止本轮 SQL，禁止重复登记。"
    "用 get_feedback_status 查本人进度。"
    "仅获单独授权及本人同意后才可用 submit_completed_interaction 回传已完成轮次。"
)


def available_tools(session, actor):
    from .feedback_context import enabled, upload_enabled

    if isinstance(actor, turn.TurnActor):
        return BASE_TOOLS
    hidden = set()
    if not enabled(session, actor):
        hidden.update(EXTERNAL_CONTRIBUTION_TOOLS)
    if not upload_enabled(session, actor):
        hidden.add(INTERACTION_TOOL)
    return [tool for tool in TOOLS if tool["name"] not in hidden]


def error(code, message, status=400, rid=None):
    response = JSONResponse(
        {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}},
        status_code=status,
    )
    response.rpc_failed = True
    return response


def result(rid, data, headers=None):
    return JSONResponse({"jsonrpc": "2.0", "id": rid, "result": data}, headers=headers)


def authenticate(request, project_id, scope="knowledge_read"):
    if project_id != project_id.strip() or len(request.headers.getlist("authorization")) != 1:
        raise AppError.unauthorized("MCP_SA_INVALID", "需要项目凭据")
    if turn.HEADER in request.headers:
        return turn.authorize(request, project_id, scope)
    return verify_mcp_service_account_token(
        request.app.state.engine,
        project_id=project_id,
        bearer_token=extract_bearer_token(request),
        required_scope=scope,
        required_permission="ask:chat",
    )


MAX_BODY = 65536
MAX_UPLOAD_BODY = 1024 * 1024


async def body(request: Request) -> bytes | None:
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > MAX_UPLOAD_BODY:
            return None
        raw.extend(chunk)
    return bytes(raw)


def unique_object(pairs):
    obj = dict(pairs)
    if len(pairs) != len(obj):
        raise ValueError("Duplicate JSON key")
    return obj


def initialize(session, actor, params, rid, request):
    requested = params.get("protocolVersion")
    client = params.get("clientInfo")
    if (
        not isinstance(requested, str)
        or not isinstance(params.get("capabilities"), dict)
        or not isinstance(client, dict)
        or not all(isinstance(client.get(k), str) for k in ("name", "version"))
    ):
        return error(-32602, "Invalid initialize params", 200, rid)
    version = requested if requested in VERSIONS else VERSIONS[0]
    token = secrets.token_urlsafe(32)
    common = dict(
        session_hash=hashlib.sha256(token.encode()).hexdigest(),
        user_id=actor.owner_user_id,
        project_id=actor.project_id,
        initialized=False,
        protocol=version,
        evidence={},
    )
    if isinstance(actor, turn.TurnActor):
        ctx = TurnSession(
            **common,
            run_id=actor.run_id,
            grant_hash=actor.grant_hash,
            release_id=actor.release_id,
            backend=actor.backend,
        )
        turn.check(session, request, ctx)
        from .evidence import USAGE

        previous = session.scalars(
            select(TurnSession).where(TurnSession.run_id == actor.run_id).with_for_update()
        ).all()
        for prior in previous:
            if prior.grant_hash == actor.grant_hash:
                if prior.protocol != "pending":
                    return error(-32002, "Session already initialized", 409, rid)
                prior.session_hash = ctx.session_hash
                prior.protocol = version
                ctx = prior
                continue
            # Reconnect or clarification in the same turn. Keep usage, never old grants.
            if USAGE in prior.evidence:
                ctx.evidence = {USAGE: prior.evidence[USAGE]}
            session.delete(prior)
    else:
        ctx = McpSession(**common, sa_id=actor.sa_id)
    session.add(ctx)
    try:
        session.commit()
    except IntegrityError:
        if isinstance(ctx, TurnSession):
            return error(-32002, "Session changed", 409, rid)
        raise
    return result(
        rid,
        dict(
            protocolVersion=version,
            capabilities={"tools": {}},
            serverInfo={"name": "semantica", "version": "1"},
            **({"instructions": EXTERNAL_INSTRUCTIONS} if isinstance(ctx, McpSession) else {}),
        ),
        {"Mcp-Session-Id": token},
    )


@router.api_route("/mcp/{project_id}", methods=["POST", "GET", "DELETE"])
def mcp(project_id: str, request: Request, raw: Annotated[bytes | None, Depends(body)]):
    # Both CLI and Web runner requests are server-side.
    if "origin" in request.headers:
        return error(-32600, "Origin denied", 403)
    try:
        actor = authenticate(request, project_id)
        response = dispatch(request, raw, actor)
        if getattr(response, "rpc_failed", False):
            request.state.observation.failed = True
        return response
    except AppError as exc:
        return error(-32001, exc.code, exc.status_code)
    except StaleDataError:
        return error(-32002, "Session changed, retry request", 409)


def dispatch(request, raw, actor):
    rid = method = None
    params = {}
    if request.method == "POST":
        if (
            request.headers.get("content-type", "").split(";")[0].strip().lower()
            != "application/json"
        ):
            return error(-32600, "Content-Type must be application/json", 415)
        accepted = {
            item.partition(";")[0].strip().lower()
            for header in request.headers.getlist("accept")
            for item in header.split(",")
        }
        if accepted and not accepted.intersection({"*/*", "application/*", "application/json"}):
            return error(-32600, "Client must accept JSON", 406)
        if raw is None or (
            len(raw) > MAX_BODY and not getattr(actor, "allow_interaction_upload", False)
        ):
            return error(-32600, "Request too large", 413)
        try:
            msg = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)
            # Reject non-finite numbers and invalid surrogate pairs before processing any fields.
            json.dumps(msg, ensure_ascii=False, allow_nan=False).encode()
        except (ValueError, RecursionError):
            return error(-32700, "Parse error")
        if (
            not isinstance(msg, dict)
            or msg.get("jsonrpc") != "2.0"
            or not isinstance(msg.get("method"), str)
        ):
            return error(-32600, "Invalid request")
        rid = msg.get("id")
        method = msg["method"]
        params = msg.get("params", {})
        if not isinstance(params, dict) or ("id" in msg and type(rid) not in (int, str)):
            return error(-32600, "Invalid request")
        if (rid is None) != method.startswith("notifications/"):
            return error(-32600, "Invalid request")
        if len(raw) > MAX_BODY and not (
            method == "tools/call" and params.get("name") == INTERACTION_TOOL
        ):
            return error(-32600, "Request too large", 413)
    sid = request.headers.get("mcp-session-id")
    with database_session(request.app.state.engine) as session:
        if method == "initialize" and sid is None:
            return initialize(session, actor, params, rid, request)
        if not sid or len(request.headers.getlist("mcp-session-id")) != 1:
            return error(-32600, "Session required")
        model = TurnSession if isinstance(actor, turn.TurnActor) else McpSession
        identity = (
            (TurnSession.run_id == actor.run_id, TurnSession.grant_hash == actor.grant_hash)
            if model is TurnSession
            else (McpSession.sa_id == actor.sa_id,)
        )
        session_hash = hashlib.sha256(sid.encode()).hexdigest()
        context = session.scalar(
            select(model).where(
                model.session_hash == session_hash,
                *identity,
                model.project_id == actor.project_id,
                model.user_id == actor.owner_user_id,
            )
        )
        if not context:
            return error(-32001, "Session not found", 404, rid)
        request.state.observation.bind("mcp", sid)
        if (
            len(request.headers.getlist("mcp-protocol-version")) > 1
            or request.headers.get("mcp-protocol-version", "2025-03-26") != context.protocol
        ):
            return error(-32600, "Unsupported protocol version")
        if request.method == "GET":
            return Response(status_code=405, headers={"Allow": "POST, DELETE"})
        if request.method == "DELETE":
            from semantica_agent.modules.query.execution import check_session_deletion
            from semantica_agent.modules.query.result_export import cleanup

            # Match search and clarification writes: session precedes the plan slot.
            context = session.get(
                model, context.session_hash, with_for_update=True, populate_existing=True
            )
            if not context:
                return error(-32001, "Session not found", 404, rid)
            files = (
                check_session_deletion(session, context.session_hash, cli=True)
                if model is McpSession
                else []
            )
            if model is TurnSession:
                from .evidence import USAGE

                context.grant_hash = "closed"
                context.evidence = {k: v for k, v in context.evidence.items() if k == USAGE}
            else:
                session.delete(context)
            session.commit()
            if files:
                cleanup(request.app.state.engine, request.app.state.settings, files)
            return Response(status_code=204)
        if rid is None:
            if method == "notifications/initialized":
                context.initialized = True
                session.commit()
            return Response(status_code=202)
        if method == "ping":
            return result(rid, {})
        if not context.initialized:
            return error(-32002, "Session not initialized", 200, rid)
        if method == "tools/list":
            return result(rid, {"tools": available_tools(session, actor)})
        if method == "tools/call":
            tool = next((t for t in TOOLS if t["name"] == params.get("name")), None)
            if not tool:
                return error(-32602, "Unknown tool", 200, rid)
            with request.state.observation.tool(tool["name"]) as status:
                response = call_tool(request, session, context, actor, rid, params, tool)
                status["failed"] = getattr(response, "rpc_failed", False)
                if status["failed"] and model is TurnSession:
                    # Early error returns bypass the success path's final turn check.
                    session.rollback()
                    authenticate(request, actor.project_id)
                return response
        return error(-32601, "Method not found", 200, rid)


def tool_result(rid, data, failed=False, notice=None):
    text = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
    content = [dict(type="text", text=text)]
    output = dict(content=content, isError=failed)
    if isinstance(data, dict):
        output["structuredContent"] = data
        content.append(dict(type="text", text=notice))
    response = result(rid, output)
    response.rpc_failed = failed or (isinstance(data, dict) and data.get("valid") is False)
    return response


def argument_error(tool, args):
    from jsonschema import Draft202012Validator

    schema = tool["inputSchema"]
    validator = Draft202012Validator(
        schema,
        format_checker=Draft202012Validator.FORMAT_CHECKER
        if tool["name"] in EXTERNAL_CONTRIBUTION_TOOLS or tool["name"] == INTERACTION_TOOL
        else None,
    )
    errors = validator.iter_errors(args)
    issue = next(errors, None)
    if not issue and not (args.keys() - schema["properties"].keys()):
        return None
    # The contract limits the pattern to supported assets. Distinguish a valid
    # ref of another kind only when that pattern is the sole violation.
    if (
        tool["name"] == "submit_knowledge_correction"
        and issue
        and issue.validator == "pattern"
        and list(issue.path) == ["target_entity_ref"]
        and next(errors, None) is None
    ):
        from semantica_agent.modules.distillation.feedback import checked

        try:
            checked(issue.instance, 160, identifier="ref")
        except AppError:
            return "INVALID_TOOL_ARGUMENTS"
        return "FEEDBACK_TARGET_UNSUPPORTED"
    return "INVALID_TOOL_ARGUMENTS"


def call_tool(request, session, context, actor, rid, params, tool):
    from semantica_agent.modules.builds.pg_retention import pin_release

    from . import evidence, metadata

    web = isinstance(context, TurnSession)
    name = tool["name"]
    args = params.get("arguments", {})
    contribution = name in EXTERNAL_CONTRIBUTION_TOOLS
    if web and tool not in BASE_TOOLS:
        return tool_result(rid, "TOOL_UNAVAILABLE", True)
    if code := argument_error(tool, args):
        return tool_result(rid, code, True)
    if name == INTERACTION_TOOL:
        from .feedback_context import upload_interaction

        try:
            data = upload_interaction(
                session, context, actor, args, request.state.observation.trace_id
            )
            session.commit()
        except AppError as exc:
            session.rollback()
            return tool_result(rid, exc.code, True)
        return tool_result(rid, data, notice="已接收本轮交互。客户端上报的 SQL 状态仅供核查。")
    if name == EXTERNAL_STATUS_TOOL:
        from semantica_agent.modules.distillation import feedback_receipts

        try:
            # JSON Schema also accepts integral numbers such as 1.0 for integer.
            if "limit" in args:
                args = dict(args, limit=int(args["limit"]))
            data = feedback_receipts.list_personal_mcp_receipts(
                session, project_id=context.project_id, user_id=context.user_id, **args
            )
        except AppError as exc:
            return tool_result(rid, exc.code, True)
        return tool_result(
            rid,
            data,
            notice="仅展示本人在当前项目的反馈。只有 adopted_effective 表示本人建议已生效。",
        )
    if contribution:
        from . import feedback_context

        if not feedback_context.enabled(session, actor):
            return tool_result(rid, "MCP_CONTRIBUTIONS_DISABLED", True)
    if actor.project_type == "knowledge_only" and (
        name
        in {
            "describe_tables",
            "trace_lineage",
            "sample_table_data",
            "validate_sql",
            "execute_query",
        }
        or (
            contribution
            and ("candidate_b_tables" in args or args.get("contribution_kind") == "mapping")
        )
        or (name == "lookup_dim_values" and ("table_fqn" in args or "column_name" in args))
    ):
        return tool_result(rid, "PROJECT_NO_WAREHOUSE_ZONE", True)
    gateway_read = (
        web
        and name == "read_knowledge_doc"
        and args["zone"] == "C"
        and any(item["zone"] == "C" for item in context.evidence.values())
    )
    if (
        name != "search_knowledge"
        and not gateway_read
        and (not context.searched_release or context.searched_release != context.release_id)
    ):
        return tool_result(rid, "SEARCH_REQUIRED · 请先在本会话调用 search_knowledge", True)
    if name == "execute_query":
        # A live turn cannot also be a completed, user-confirmed Web message.
        if web:
            return tool_result(
                rid, "QUERY_CONFIRMATION_REQUIRED · 请在工作台核对本轮 SQL 后本人确认", True
            )
        from semantica_agent.modules.query.cli_execution import execute

        session.rollback()
        try:
            payload = execute(request, actor.project_id, args)
            response = tool_result(
                rid, payload, notice="仅展示预览。请在原会话取回并核验工作区文件后分析。"
            )
            response.headers["Cache-Control"] = "no-store"
            return response
        except AppError as exc:
            if exc.code == "QUERY_TARGET_INVALID":
                return tool_result(rid, exc.code + " · " + exc.message, True)
            return tool_result(rid, exc.code + " · 请在原会话核对校验和本人确认状态", True)
    if name == "request_clarification":
        from .clarifications import submit

        try:
            data = (
                turn.clarify(request, session, context, args)
                if web
                else submit(request.app.state, session, context, args)
            )
            session.commit()
            return tool_result(
                rid,
                data,
                notice="请本人在工作台选择后继续。"
                if web
                else "请本人登录工作台处理，再于同一会话重放请求。",
            )
        except AppError as exc:
            session.rollback()
            return tool_result(rid, exc.code + " · 请核对本会话已检索的口径与出处", True)
    if name == "report_knowledge_gap" or contribution:
        from semantica_agent.modules.distillation.feedback import gap
        from semantica_agent.modules.query.plans import invalidate_cli

        try:
            # Capture the caller's pre-lock turn before waiting on Project/McpSession.
            original_revision = context.revision
            original_turn = (context.decision or {}).get("turn_id")
            session_hash = context.session_hash
            project_id = context.project_id
            user_id = context.user_id
            release_id = context.release_id
            searched_release = context.searched_release
            backend = context.backend
            verified_target = None
            if not web:
                from . import feedback_context, rate_limit

                rate_limit.gateway(request.app.state, user_id, contribution=contribution)
                if contribution and args.get("target_entity_ref"):
                    verified_target = feedback_context.preflight_target(
                        request.app.state, session, context, args["target_entity_ref"]
                    )
            args_digest = None
            if name == "report_knowledge_gap":
                args_digest = hashlib.sha256(
                    json.dumps(args, sort_keys=True, ensure_ascii=False).encode()
                ).hexdigest()
            if web:
                run = turn.check(session, request, context)
                from semantica_agent.modules.query.plans import QueryPlan, web_slot

                if session.get(QueryPlan, web_slot(run.session_id, run.message_id)):
                    return tool_result(rid, "QUERY_ALREADY_VALIDATED", True)
            else:
                from semantica_agent.modules.projects.models import Project

                project = session.get(
                    Project, project_id, with_for_update=True, populate_existing=True
                )
                if not project or project.status != "active":
                    return tool_result(rid, "MCP_SESSION_CHANGED", True)
            model = type(context)
            active = session.scalar(
                select(model)
                .execution_options(populate_existing=True)
                .where(
                    model.session_hash == session_hash,
                    model.release_id == release_id,
                    model.searched_release == searched_release,
                )
                .with_for_update()
            )
            if not active:
                return tool_result(rid, "MCP_SESSION_CHANGED", True)
            if not web:
                live_decision = active.decision or {}
                same_turn = (
                    active.revision == original_revision
                    and live_decision.get("turn_id") == original_turn
                )
                same_gap_replay = bool(
                    not contribution
                    and live_decision.get("gap_id")
                    and live_decision.get("gap_from_revision") == original_revision
                    and live_decision.get("gap_from_turn") == original_turn
                    and live_decision.get("gap_request_digest") == args_digest
                )
                if not (same_turn or same_gap_replay):
                    return tool_result(rid, "MCP_SESSION_CHANGED", True)
            if release_id:
                if backend != "postgresql":
                    return tool_result(rid, "MCP_SESSION_CHANGED", True)
                pin_release(
                    session,
                    user_id,
                    project_id,
                    release_id,
                    permission="ask:chat",
                )
            if contribution:
                data = feedback_context.contribute(
                    session,
                    active,
                    actor,
                    args,
                    settings=request.app.state.settings,
                    project=project,
                    verified_target=verified_target,
                )
                session.commit()
                return tool_result(rid, data, notice=data["user_facing_notice"])
            if web:
                data = gap(session, active, args)
            elif (active.decision or {}).get("gap_id"):
                if active.decision.get("gap_request_digest") != args_digest:
                    return tool_result(rid, "请新建 MCP 会话继续后续问题", True)
                data = feedback_context.receipt_data(
                    active.decision["gap_id"],
                    active.decision.get("confirmed_draft", False),
                    active.decision.get("gap_status", "open"),
                )
            else:
                data = feedback_context.report(session, active, args)
            if web:
                turn.finish_gap(session, run, data)
            elif not (active.decision or {}).get("gap_id"):
                invalidate_cli(session, active)
                active.decision = {
                    "gap_status": data["status"],
                    "gap_id": data["gap_id"],
                    # Replaying a confirmed choice returns its original receipt.
                    "confirmed_draft": bool(
                        active.active_clarification and data["auto_draft_triggered"]
                    ),
                    "gap_from_turn": original_turn,
                    "gap_from_revision": original_revision,
                    "gap_request_digest": args_digest,
                }
                active.active_clarification = None
            session.commit()
            return tool_result(rid, data, notice=data["user_facing_notice"])
        except AppError as exc:
            session.rollback()
            if contribution:
                code = "INVALID_TOOL_ARGUMENTS" if exc.code == "INVALID_FEEDBACK" else exc.code
                return tool_result(rid, code, True)
            return tool_result(rid, exc.code + " · 请先检索并提供脱敏缺口", True)
    if (
        name not in {"search_knowledge", "read_knowledge_doc", "validate_sql", "sample_table_data"}
        and name not in metadata.TOOLS
    ):
        return tool_result(rid, "TOOL_UNAVAILABLE", True)
    session.expunge(context)
    session.rollback()
    try:
        if name == "search_knowledge":
            data, notice = evidence.search(request.app.state, actor, context, args)
            from .clarifications import remember

            context.searched_release = context.release_id
            previous = context.decision
            extra = remember(request.app.state, context, data, actor.project_type, args["query"])
            if extra:
                notice += " " + extra
        elif name == "sample_table_data":
            from semantica_agent.core.request_context import get_request_id
            from semantica_agent.modules.query.sample import SampleOptions, sample

            table = args.pop("table_fqn")
            data = sample(
                request.app.state,
                context.project_id,
                context.user_id,
                table,
                SampleOptions(**args),
                get_request_id(request),
                lambda: authenticate(request, actor.project_id, "knowledge_and_query"),
                context,
            ).model_dump(mode="json")
            notice = "仅供本人核对，不构成完整统计或共享知识。"
        elif name == "validate_sql":
            from semantica_agent.modules.query.plans import cli_validation, require_active

            validate = turn.validation if web else cli_validation
            data, plan = validate(request.app.state, context, args)
            notice = data.get("reason") or "仅静态校验，未执行查询。计划绑定当前会话与发布。"
        elif name in metadata.TOOLS:
            data, notice = metadata.query(
                request.app.state, context, actor.project_type, name, args
            )
        else:
            notice = None
            data = evidence.read(request.app.state, context, args)
    except AppError as exc:
        if name == "validate_sql" and (context.decision or {}).get("reason"):
            return tool_result(rid, exc.code + " · " + context.decision["reason"], True)
        if name == "sample_table_data":
            return tool_result(rid, exc.code + " · 个人取样不可用", True)
        if exc.code in {"READ_BUDGET_EXCEEDED", "ANCHOR_REQUIRED", "YAML_LINES_FORBIDDEN"}:
            return tool_result(rid, exc.code + " · " + exc.message, True)
        return tool_result(rid, exc.code + " · 证据不可用，请核对条件或重新检索", True)
    except (ValueError, KeyError, TypeError, OSError, IndexError):
        return tool_result(rid, "EVIDENCE_UNAVAILABLE", True)
    if web:
        turn.check(session, request, context)
    else:
        authenticate(request, actor.project_id)
    if context.release_id:
        if context.backend != "postgresql":
            return tool_result(rid, "MCP_SESSION_CHANGED", True)
        pin_release(
            session, context.user_id, context.project_id, context.release_id, permission="ask:chat"
        )
    # Optimistic lock rejects a concurrent close or an incompatible first-search winner.
    context.revision += 1
    session.add(context)
    if not web and name == "search_knowledge" and previous != context.decision:
        from semantica_agent.modules.query.plans import invalidate_cli

        session.flush()
        invalidate_cli(session, context)
    business = False
    if name == "validate_sql":
        session.flush()
        require_active(session, plan)
        if web:
            from semantica_agent.modules.distillation.interaction_traces import record_web_sql

            record_web_sql(
                session, plan, args["sql"], "validated" if data["valid"] else "validation_failed"
            )
        else:
            from semantica_agent.modules.query.targets import KIND

            business = (plan.cli_request or {}).get("kind") == KIND
            session.add(plan)
    session.commit()
    if business:
        from semantica_agent.modules.query.cli_business import NOTICE

        data["reason"] = notice = NOTICE
    response = tool_result(rid, data, notice=notice)
    if name == "sample_table_data":
        response.headers["Cache-Control"] = "no-store"
    return response
