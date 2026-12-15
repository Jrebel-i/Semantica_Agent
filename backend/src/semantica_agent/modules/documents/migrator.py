"""Dual-model Zone A migration gateway client and independent verification audit."""

from __future__ import annotations

import hashlib
import http.client
import json
import re
import urllib.error
import urllib.request
from typing import Any, Protocol

from semantica_agent.modules.operations.healthcheck import scrub_secret_from_text

TRIAGE_CATEGORIES = frozenset(
    {"DEFINITIONAL", "SCENARIO_CONTEXT", "DISCUSSION_OR_TEMPORAL", "SKIP_DISTILL"}
)
MENTION_ROLES = frozenset(
    {"primary_def", "boundary_patch", "enum_dict", "formula", "context", "note"}
)
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)


class DualModelCallError(RuntimeError):
    """Structured stage-specific failure from Generate or Verify model calls."""

    def __init__(self, *, stage: str, code: str, message: str) -> None:
        super().__init__(message)
        self.stage = stage
        self.code = code
        self.message = message


class DualModelMigrationClient(Protocol):
    """Protocol implemented by HTTP Platform SK LLM client and deterministic test stubs."""

    def generate_structured_candidates(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        project_id: str,
        project_type: str,
        doc_id: str,
        version_id: str,
        filename: str,
        title: str,
        normalized_text: str,
        lines: list[dict[str, Any]],
        sections: list[dict[str, Any]],
        parser_warnings: list[dict[str, Any]],
        outbound_hints: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Extract line-anchored structured candidates and concept mentions."""
        ...

    def verify_structured_candidates(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        project_id: str,
        project_type: str,
        doc_id: str,
        version_id: str,
        filename: str,
        normalized_text: str,
        lines: list[dict[str, Any]],
        sections: list[dict[str, Any]],
        generated_payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Independently cross-check generated candidates against numbered original text."""
        ...


def _extract_json_object(raw_text: str, *, stage: str) -> dict[str, Any]:
    text = raw_text.strip()
    fence_m = _JSON_FENCE_RE.search(text)
    if fence_m:
        text = fence_m.group(1).strip()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise DualModelCallError(
            stage=stage,
            code="MIGRATION_MODEL_INVALID_JSON",
            message=f"Dual-model {stage} stage returned non-JSON output",
        ) from exc
    if not isinstance(parsed, dict):
        raise DualModelCallError(
            stage=stage,
            code="MIGRATION_MODEL_INVALID_JSON",
            message=f"Dual-model {stage} output must be a JSON object",
        )
    return parsed


class HttpPlatformDualModelClient:
    """OpenAI-compatible `/chat/completions` client exclusively using Platform SK."""

    def __init__(self, *, timeout_seconds: float = 30.0) -> None:
        self._timeout = timeout_seconds

    def _chat_completion_json(
        self,
        *,
        stage: str,
        base_url: str,
        api_key: str,
        model: str,
        system_prompt: str,
        user_payload: dict[str, Any],
    ) -> dict[str, Any]:
        endpoint = f"{base_url.rstrip('/')}/chat/completions"
        req_body = json.dumps(
            {
                "model": model,
                "temperature": 0,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
                ],
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            endpoint,
            data=req_body,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                raw_resp = resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            err_snippet = scrub_secret_from_text(
                exc.read().decode("utf-8", errors="replace")[:200],
                [api_key],
            )
            raise DualModelCallError(
                stage=stage,
                code="MIGRATION_MODEL_HTTP_ERROR",
                message=f"Platform model gateway HTTP {exc.code} in {stage}: {err_snippet}",
            ) from exc
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
            raise DualModelCallError(
                stage=stage,
                code="MIGRATION_MODEL_UNREACHABLE",
                message=f"Platform model gateway unreachable during {stage}: {type(exc).__name__}",
            ) from exc

        try:
            outer = json.loads(raw_resp)
            choice = outer["choices"][0]
            if choice.get("finish_reason") not in (None, "stop"):
                raise ValueError("Incomplete model output")
            content = str(choice["message"]["content"])
        except Exception as exc:
            raise DualModelCallError(
                stage=stage,
                code="MIGRATION_MODEL_INVALID_RESPONSE",
                message=f"Malformed completion envelope from Platform gateway during {stage}",
            ) from exc
        return _extract_json_object(content, stage=stage)

    def generate_structured_candidates(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        project_id: str,
        project_type: str,
        doc_id: str,
        version_id: str,
        filename: str,
        title: str,
        normalized_text: str,
        lines: list[dict[str, Any]],
        sections: list[dict[str, Any]],
        parser_warnings: list[dict[str, Any]],
        outbound_hints: list[dict[str, Any]],
    ) -> dict[str, Any]:
        sys_prompt = (
            "Extract line-anchored Zone A concept mentions and structured rule candidates. "
            "Return JSON with keys: candidates (list), mentions (list), pending_verification_items "
            "(list). Never fabricate table/column mappings not present verbatim in the text."
        )
        return self._chat_completion_json(
            stage="generate",
            base_url=base_url,
            api_key=api_key,
            model=model,
            system_prompt=sys_prompt,
            user_payload={
                "project_id": project_id,
                "project_type": project_type,
                "doc_id": doc_id,
                "version_id": version_id,
                "filename": filename,
                "title": title,
                "sections": sections,
                "lines": lines,
                "parser_warnings": parser_warnings,
                "outbound_hints": outbound_hints,
                "normalized_text": normalized_text,
            },
        )

    def verify_structured_candidates(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        project_id: str,
        project_type: str,
        doc_id: str,
        version_id: str,
        filename: str,
        normalized_text: str,
        lines: list[dict[str, Any]],
        sections: list[dict[str, Any]],
        generated_payload: dict[str, Any],
    ) -> dict[str, Any]:
        sys_prompt = (
            "Independently verify generated Zone A candidates and mentions against original lines. "
            "Detect omissions, negations, out-of-range lines, temporal ambiguity, and unconfirmed "
            "physical mappings. Return JSON keys: status ('ok'|'warning'), "
            "verification_diffs, pending_verification_items, verified_mentions."
        )
        return self._chat_completion_json(
            stage="verify",
            base_url=base_url,
            api_key=api_key,
            model=model,
            system_prompt=sys_prompt,
            user_payload={
                "project_id": project_id,
                "project_type": project_type,
                "doc_id": doc_id,
                "version_id": version_id,
                "filename": filename,
                "sections": sections,
                "lines": lines,
                "normalized_text": normalized_text,
                "generated_payload": generated_payload,
            },
        )


def _normalize_anchor(
    raw_item: dict[str, Any],
    *,
    max_line: int,
    valid_section_ids: set[str],
    default_section_id: str,
) -> tuple[str, int, int, list[str]]:
    errs: list[str] = []
    sec_id = str(raw_item.get("section_id") or default_section_id).strip()
    if valid_section_ids and sec_id not in valid_section_ids:
        errs.append(f"Unknown section_id '{sec_id}'")
        sec_id = default_section_id
    try:
        start_line = int(raw_item.get("start_line", 1))
        end_line = int(raw_item.get("end_line", start_line))
    except (TypeError, ValueError):
        errs.append("Non-integer start_line/end_line anchor")
        return sec_id, 1, max(1, min(1, max_line)), errs
    if max_line > 0 and (start_line < 1 or end_line > max_line or start_line > end_line):
        errs.append(
            f"Anchor [{start_line}, {end_line}] falls outside document lines [1, {max_line}]"
        )
        start_line = max(1, min(start_line, max_line))
        end_line = max(start_line, min(end_line, max_line))
    return sec_id, start_line, end_line, errs


def audit_dual_model_outputs(
    *,
    project_id: str,
    project_type: str,
    doc_id: str,
    version_id: str,
    content_sha256: str,
    parser_version: str,
    normalized_text: str,
    lines: list[dict[str, Any]],
    sections: list[dict[str, Any]],
    parser_warnings: list[dict[str, Any]],
    generated_payload: dict[str, Any],
    verification_payload: dict[str, Any],
) -> dict[str, Any]:
    """Deterministically enforce anchor bounds, no-fabricated-mappings, and review gating."""
    max_line = len(lines)
    valid_section_ids = {
        str(s.get("section_id")) for s in sections if isinstance(s, dict) and s.get("section_id")
    }
    default_sec = str(sections[0].get("section_id", "sec_1")) if sections else "sec_1"
    lower_source = normalized_text.lower()

    verification_diffs: list[dict[str, Any]] = [
        dict(d)
        for d in (verification_payload.get("verification_diffs") or [])
        if isinstance(d, dict)
    ]
    pending_items: list[dict[str, Any]] = []
    for raw_pending in [
        *(generated_payload.get("pending_verification_items") or []),
        *(verification_payload.get("pending_verification_items") or []),
    ]:
        if isinstance(raw_pending, dict):
            pending_items.append(dict(raw_pending))

    # Surface parser warnings (e.g. unclosed code fence) cleanly in diffs when present.
    for pw in parser_warnings:
        if isinstance(pw, dict):
            ln = int(pw.get("line_no") or 1)
            verification_diffs.append(
                {
                    "diff_id": f"diff_pw_{ln}",
                    "code": str(pw.get("code") or "PARSER_WARNING"),
                    "severity": "warning",
                    "section_id": default_sec,
                    "start_line": ln,
                    "end_line": ln,
                    "message": str(pw.get("message") or "Parser warning"),
                }
            )

    raw_candidates = [
        dict(c) for c in (generated_payload.get("candidates") or []) if isinstance(c, dict)
    ]
    sanitized_candidates: list[dict[str, Any]] = []
    for idx, cand in enumerate(raw_candidates):
        sec_id, start_line, end_line, anchor_errs = _normalize_anchor(
            cand,
            max_line=max_line,
            valid_section_ids=valid_section_ids,
            default_section_id=default_sec,
        )
        for err in anchor_errs:
            verification_diffs.append(
                {
                    "diff_id": f"diff_cand_anchor_{idx}",
                    "code": "ANCHOR_LINE_OUT_OF_RANGE",
                    "severity": "warning",
                    "section_id": sec_id,
                    "start_line": start_line,
                    "end_line": end_line,
                    "message": err,
                }
            )

        cand_copy = dict(cand)
        cand_copy["section_id"] = sec_id
        cand_copy["start_line"] = start_line
        cand_copy["end_line"] = end_line

        # Block any unconfirmed or pure-knowledge physical table/column/predicate mapping!
        unconfirmed_refs: list[str] = []
        for field_key in ("proposed_table_ref", "proposed_column", "proposed_predicate"):
            val = cand_copy.get(field_key)
            if isinstance(val, str) and val.strip():
                if project_type == "knowledge_only" or val.strip().lower() not in lower_source:
                    unconfirmed_refs.append(f"{field_key}={val.strip()}")

        if unconfirmed_refs:
            for k in ("proposed_table_ref", "proposed_column", "proposed_predicate"):
                cand_copy.pop(k, None)
            cand_copy["physical_mapping_blocked"] = True
            pending_items.append(
                {
                    "item_id": f"pend_map_{idx}",
                    "kind": "unconfirmed_physical_mapping",
                    "section_id": sec_id,
                    "start_line": start_line,
                    "end_line": end_line,
                    "reason": (
                        "Unconfirmed physical mapping stripped (cannot confirm in source "
                        f"or knowledge_only): {', '.join(unconfirmed_refs)}"
                    ),
                }
            )
            verification_diffs.append(
                {
                    "diff_id": f"diff_fab_{idx}",
                    "code": "FABRICATED_MAPPING_BLOCKED",
                    "severity": "warning",
                    "section_id": sec_id,
                    "start_line": start_line,
                    "end_line": end_line,
                    "message": (
                        "Blocked unconfirmed physical mapping from candidate snapshot: "
                        f"{', '.join(unconfirmed_refs)}"
                    ),
                }
            )

        sanitized_candidates.append(cand_copy)

    # Only independent verification can authorize a mention. Missing output is
    # not equivalent to an explicit empty result.
    raw_mentions = verification_payload.get("verified_mentions")
    required = ("verified_mentions", "verification_diffs", "pending_verification_items")
    if any(not isinstance(verification_payload.get(key), list) for key in required) or (
        verification_payload.get("truncated")
        or generated_payload.get("truncated")
        or not isinstance(generated_payload.get("candidates"), list)
        or not isinstance(generated_payload.get("mentions"), list)
        or not verification_payload.get("status")
    ):
        verification_diffs.append(
            dict(
                diff_id="incomplete_response",
                code="INCOMPLETE_RESPONSE",
                severity="warning",
                message="核验响应不完整，不能发布",
            )
        )
    if not isinstance(raw_mentions, list):
        raw_mentions = []

    verified_mentions: list[dict[str, Any]] = []
    for idx, m_raw in enumerate(raw_mentions):
        if not isinstance(m_raw, dict):
            continue
        sec_id, start_line, end_line, anchor_errs = _normalize_anchor(
            m_raw,
            max_line=max_line,
            valid_section_ids=valid_section_ids,
            default_section_id=default_sec,
        )
        for err in anchor_errs:
            verification_diffs.append(
                {
                    "diff_id": f"diff_ment_anchor_{idx}",
                    "code": "ANCHOR_LINE_OUT_OF_RANGE",
                    "severity": "warning",
                    "section_id": sec_id,
                    "start_line": start_line,
                    "end_line": end_line,
                    "message": err,
                }
            )

        triage = str(m_raw.get("triage_category") or "DEFINITIONAL").strip().upper()
        if triage not in TRIAGE_CATEGORIES:
            triage = "DEFINITIONAL"
        role = str(m_raw.get("mention_role") or "primary_def").strip()
        if role not in MENTION_ROLES:
            role = "note"
        eff_from = (
            str(m_raw["effective_from"]).strip()
            if m_raw.get("effective_from") not in (None, "")
            else None
        )
        eff_to = (
            str(m_raw["effective_to"]).strip()
            if m_raw.get("effective_to") not in (None, "")
            else None
        )
        scope = str(m_raw.get("applicable_scope") or "").strip()

        # Draft/temporal/discussion statements without unambiguous dates or scope raise warning.
        if triage == "DISCUSSION_OR_TEMPORAL" and not (eff_from and scope):
            verification_diffs.append(
                {
                    "diff_id": f"diff_temp_{idx}",
                    "code": "TEMPORAL_OR_SCOPE_AMBIGUOUS",
                    "severity": "warning",
                    "section_id": sec_id,
                    "start_line": start_line,
                    "end_line": end_line,
                    "message": (
                        "Discussion or temporal mention lacks unambiguous effective date/scope; "
                        "cannot overwrite active definitions"
                    ),
                }
            )

        normalized_term = str(m_raw.get("normalized_term") or "").strip()[:256]
        summary_claim = str(m_raw.get("summary_claim") or "").strip()
        unresolved_terms = [
            str(t).strip() for t in (m_raw.get("unresolved_terms") or []) if str(t).strip()
        ]
        claim_sha = hashlib.sha256(
            json.dumps(
                {
                    "section_id": sec_id,
                    "start_line": start_line,
                    "end_line": end_line,
                    "normalized_term": normalized_term,
                    "triage_category": triage,
                    "summary_claim": summary_claim,
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()

        verified_mentions.append(
            {
                "section_id": sec_id,
                "start_line": start_line,
                "end_line": end_line,
                "normalized_term": normalized_term,
                "triage_category": triage,
                "mention_role": role,
                "summary_claim": summary_claim,
                "unresolved_terms": unresolved_terms,
                "business_domain": str(m_raw.get("business_domain") or "").strip()[:128],
                "applicable_scope": scope[:128],
                "effective_from": eff_from,
                "effective_to": eff_to,
                "statement_type": str(m_raw.get("statement_type") or "").strip()[:64],
                # Self-declared authority is stripped by contract; only verified metadata counts.
                "source_authority": None,
                "matched_entity_ref": (
                    str(m_raw["matched_entity_ref"]).strip()[:256]
                    if m_raw.get("matched_entity_ref")
                    else None
                ),
                "claim_sha256": claim_sha,
            }
        )

    verify_status_raw = str(verification_payload.get("status") or "ok").strip().lower()
    has_warnings = (
        verify_status_raw != "ok" or len(verification_diffs) > 0 or len(pending_items) > 0
    )
    final_status = "verify_warning" if has_warnings else "migrating"

    manifest_payload = {
        "project_id": project_id,
        "doc_id": doc_id,
        "version_id": version_id,
        "content_sha256": content_sha256,
        "parser_version": parser_version,
        "candidates": sanitized_candidates,
        "mentions": verified_mentions,
    }
    manifest_sha256 = hashlib.sha256(
        json.dumps(manifest_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

    return {
        "final_status": final_status,
        "requires_human_review": True,
        "auto_committed": False,
        "candidates": sanitized_candidates,
        "verified_mentions": verified_mentions,
        "verification_diffs": verification_diffs,
        "pending_verification_items": pending_items,
        "candidate_manifest_sha256": manifest_sha256,
    }
