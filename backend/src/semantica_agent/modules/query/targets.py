"""Execution purpose is derived from authenticated turns, never from SQL or tool flags."""

import json
import re

from sqlalchemy import select

from semantica_agent.modules.builds.policy import digest
from semantica_agent.modules.chat.models import ChatRun
from semantica_agent.modules.mcp.models import McpSession

from .live_schema import (
    blocked_reason,
    catalog_from_manifest,
    referenced_tables_for_refs,
    upstream_refs,
)

KIND = "business_purpose"
UNKNOWN = "请先由本人澄清业务指标或另起独立物理核查，当前仅检查 SQL。"
_IDENTIFIER = r"[A-Za-z_][A-Za-z_0-9]*"
_PHYSICAL_FILTER_HEADER = re.compile(r"(?:(?:条件|筛选|过滤)\s*[:：]|(?i:WHERE)(?=\s|$))\s*")
_PHYSICAL_FILTER_SPLIT = re.compile(r"[;；\n|]+")


def _has_physical_filter_body(tail):
    for segment in _PHYSICAL_FILTER_SPLIT.split(tail):
        body = segment.strip()
        while body and (header := _PHYSICAL_FILTER_HEADER.match(body)):
            body = body[header.end() :].strip()
        if body:
            return True
    return False


def physical_scope(question, *, allow_filters=True):
    text = question.strip().replace("\r\n", "\n").replace("\r", "\n")
    tail_pattern = (
        r"(?:[ \t]*(?:[;；\n|]\s*(?P<delim_tail>.*)"
        r"|(?:[,，][ \t]*|[ \t]+)(?P<prefix_tail>(?:条件|筛选|过滤)\s*[:：].*|(?i:WHERE)\s+.*)))?"
        if allow_filters
        else ""
    )
    match = re.fullmatch(
        rf"独立物理核查\s+({_IDENTIFIER}\.{_IDENTIFIER}\.{_IDENTIFIER})\s+"
        rf"({_IDENTIFIER}(?:\s*[,，]\s*{_IDENTIFIER})*){tail_pattern}",
        text,
        re.DOTALL,
    )
    if not match:
        return None
    if allow_filters:
        tail = match.group("delim_tail")
        if tail is None:
            tail = match.group("prefix_tail")
        if tail is not None and not _has_physical_filter_body(tail):
            return None
    return dict(table=match[1], columns=sorted(set(re.split(r"\s*[,，]\s*", match[2]))))


def turn_scope(plan):
    """A Web or evaluation plan belongs to one message at a specific release."""
    return (
        ChatRun.session_id == plan.chat_session,
        ChatRun.message_id == plan.message_id,
        ChatRun.project_id == plan.project_id,
        ChatRun.user_id == plan.user_id,
        ChatRun.release_id == plan.release_id,
    )


def purpose(db, plan, *, now=None):
    from .cli_plans import rollback_marker

    targets = sorted(r for r in plan.selected_refs if r.startswith("metric:"))
    scope = None
    if plan.mcp_session:
        ctx = db.get(McpSession, plan.mcp_session)
        # Search words on an SA connection are not the owner's original question.
        # Only the workbench can resolve an issued business clarification.
        if not ctx:
            return None
        if (plan.cli_request or {}).get("kind") == KIND:
            from .cli_business import confirmed_origin

            origin = confirmed_origin(db, ctx, plan, now=now)
            if not origin:
                return None
        elif ctx.active_clarification:
            origin = [ctx.sa_id, ctx.active_clarification, (ctx.decision or {}).get("turn_id")]
        else:
            from .cli_physical import declared

            if targets or not (physical := declared(db, ctx, plan, now=now)):
                return None
            scope, origin = physical
    else:
        run = db.scalar(select(ChatRun).where(*turn_scope(plan)))
        if not run:
            return None
        if run.clarification:
            from semantica_agent.modules.chat.clarifications import selected

            if (
                not run.clarification.get("selected")
                or sorted(selected(run.clarification)["selected_refs"]) != plan.selected_refs
            ):
                return None
        elif not run.is_evaluation and not plan.selected_refs:
            scope = physical_scope(run.content)
        origin = [run.run_id, run.content, (run.clarification or {}).get("selected")]
    if not targets and not scope:
        return None
    binding = [
        plan.user_id,
        plan.project_id,
        plan.slot,
        plan.chat_session,
        plan.message_id,
        plan.mcp_session,
        plan.release_id,
        plan.selected_refs,
        origin,
        rollback_marker(db, plan.project_id),
    ]
    return dict(
        request_type="business_metric" if targets else "physical_check",
        target_refs=targets,
        physical_scope=scope,
        origin_digest=digest(json.dumps(binding)),
    )


def refusal(view, refs):
    messages = []
    pending = {n["id"] for n in view.get("graph", []) if n.get("kind") == "pending_metric"}
    for ref in sorted(refs):
        if reason := blocked_reason(view, ref):
            messages.append(f"{ref} 已禁用 · {reason}")
        elif ref in pending:
            messages.append(ref + " 待绑定，不能取数")
        elif ref.startswith("metric:") and ref not in view["evidence"]:
            messages.append(ref + " 缺少可执行依据")
    return "；".join(messages)


def _valid_names(values):
    return (
        isinstance(values, list)
        and bool(values)
        and all(isinstance(v, str) and v.strip() == v and v for v in values)
        and len(set(values)) == len(values)
    )


_SHA256 = re.compile(r"[0-9a-f]{64}")


def _valid_proof_identity(proof):
    def digest64(key):
        value = proof.get(key)
        return isinstance(value, str) and bool(_SHA256.fullmatch(value))

    def present(key):
        value = proof.get(key)
        return isinstance(value, str) and bool(value.strip())

    if not digest64("schema_core_hash") or not digest64("grain_digest"):
        return False
    version = proof.get("version")
    if proof.get("source") == "verified_declaration":
        return present("declaration_id") and type(version) is int and version > 0
    return (
        proof.get("source") == "verified_b1"
        and proof.get("declaration_id") is None
        and version is None
    )


def relevant_grain_proofs(view, refs):
    proofs = view.get("grain_proofs", {})
    if not isinstance(proofs, dict):
        return proofs
    if not proofs:
        return {}
    known = set(view["evidence"]) | {node["id"] for node in view.get("graph", [])}
    for name, proof in proofs.items():
        if (
            not isinstance(name, str)
            or not name.strip()
            or not isinstance(proof, dict)
            or proof.get("table_fqn") != name
            or not _valid_proof_identity(proof)
            or not _valid_names(proof.get("columns"))
            or not _valid_names(proof.get("affected_refs"))
            or any(
                ref != "table:" + name and ref not in known for ref in proof["affected_refs"]
            )
        ):
            return proofs
    tables = set()
    for ref in refs:
        item = view["evidence"][ref]
        tables.add(item.get("table_ref") or item["payload"].get("table_ref"))
        tables.update(s[6:] for s in item.get("sources", []) if s.startswith("table:"))
    # Preserve ambiguous coverage in both digests instead of silently dropping evidence.
    for name, proof in proofs.items():
        if (name in tables) != any(ref in refs for ref in proof["affected_refs"]):
            return proofs
    return {name: proofs[name] for name in tables if name in proofs}


def dependencies(
    view, refs, *, live_schema=None, release_id: str | None = None,
    published_digest: str | None = None,
):
    """Include upstream business dependencies even when the formula is flattened."""
    schema = live_schema or catalog_from_manifest(view)
    evidence = view.get("evidence", {})
    proof = {}
    refs = set(refs)
    todo = list(refs)
    while todo:
        ref = todo.pop()
        if ref in proof:
            continue
        if reason := blocked_reason(view, ref):
            raise ValueError(f"{ref} 已禁用 · {reason}")
        if ref.startswith("table:"):
            continue
        item = evidence[ref]
        proof[ref] = item
        todo.extend(upstream_refs(item))
    tables = referenced_tables_for_refs(view, refs | proof.keys())
    for table in tables:
        if reason := blocked_reason(view, "table:" + table):
            raise ValueError(f"table:{table} 已禁用 · {reason}")
    payload = dict(
        release_id=view.get("release_id") if release_id is None else release_id,
        published_digest=(
            view.get("published_digest") if published_digest is None else published_digest
        ),
        c_commit=view.get("c_commit"), evidence=proof, batch_id=schema.batch_id,
        schema_digest=schema.digest_for(tables),
    )
    return digest(json.dumps(payload, sort_keys=True, ensure_ascii=False))
