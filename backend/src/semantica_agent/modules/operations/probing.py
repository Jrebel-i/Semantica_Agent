"""Isolated runner startup/handshake verification and LiteLLM capability probe clients."""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Literal, Protocol

RunnerProtocolFamily = Literal["pi_rpc", "anthropic_claude", "openai_codex"]
RunnerReadinessStatus = Literal["unverified", "ready", "failed", "unknown"]
RunnerCandidateStatus = Literal["unverified", "pending_verification", "ready", "failed", "unknown"]
CapabilitySupportStatus = Literal["supported", "unsupported", "unknown"]
ModelProbeStatus = Literal["ok", "partial", "timeout", "error"]
ThinkingLevel = Literal["off", "low", "medium", "high"]

THINKING_LEVELS: tuple[ThinkingLevel, ...] = ("off", "low", "medium", "high")

# Fixed non-sensitive capability probe fixtures (never carry business/user prompt content).
SAFE_VISION_PNG_DATA_URL = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
)
SAFE_VISION_PROMPT = "Reply with OK if you can read this 1x1 test image."
SAFE_THINKING_PROMPT = "Reply with OK."

_BEARER_TOKEN_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._:/+=-]{4,}", re.IGNORECASE)
_SK_PREFIX_RE = re.compile(r"\bsk-[A-Za-z0-9._-]{6,}")
_API_KEY_KV_RE = re.compile(r"(api[_-]?key\s*[:=]\s*)\S+", re.IGNORECASE)


def scrub_secrets_from_text(text: str | None, *secrets: str | None) -> str | None:
    """Redact explicit secrets and common credential patterns before returning or persisting."""
    if text is None:
        return None
    cleaned = text
    for secret in secrets:
        if secret and secret.strip():
            cleaned = cleaned.replace(secret.strip(), "[REDACTED]")
    cleaned = _BEARER_TOKEN_RE.sub(r"\1[REDACTED]", cleaned)
    cleaned = _SK_PREFIX_RE.sub("[REDACTED]", cleaned)
    cleaned = _API_KEY_KV_RE.sub(r"\1[REDACTED]", cleaned)
    return cleaned


def _is_timeout_error(exc: BaseException) -> bool:
    return isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError)


def _elapsed_ms(start: float) -> int:
    return max(1, int((time.monotonic() - start) * 1000))


def _post_json(
    url: str,
    payload: dict[str, Any],
    *,
    headers: dict[str, str],
    timeout_seconds: float,
) -> tuple[int, str]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
        raw = resp.read(8192).decode("utf-8", errors="replace")
        return int(resp.status), raw


@dataclass(frozen=True, slots=True)
class RunnerVerificationResult:
    """Result from isolated runner container startup and protocol handshake verification."""

    ok: bool
    status: RunnerReadinessStatus
    startup_ok: bool
    handshake_ok: bool
    protocol_capabilities: dict[str, Any]
    latency_ms: int | None = None
    diagnostic: str | None = None


def _failed_runner(diagnostic, latency_ms=None, *, status="failed") -> RunnerVerificationResult:
    return RunnerVerificationResult(
        ok=False,
        status=status,
        startup_ok=False,
        handshake_ok=False,
        protocol_capabilities={},
        latency_ms=latency_ms,
        diagnostic=diagnostic,
    )


class AgentRunnerVerifier(Protocol):
    """Protocol implemented by container/HTTP verifiers and deterministic test doubles."""

    def verify_runner(
        self,
        *,
        agent_id: str,
        npm_package: str,
        pinned_version: str,
        protocol_family: RunnerProtocolFamily,
        image_digest: str,
    ) -> RunnerVerificationResult:
        """Verify image startup and protocol handshake for an agent runner candidate."""
        ...


class HttpAgentRunnerVerifier:
    """HTTP verifier contacting an isolated cluster runner smoke-test endpoint."""

    def __init__(self, *, verify_url: str | None = None, timeout_seconds: float = 10.0) -> None:
        self._verify_url = verify_url.strip() if verify_url and verify_url.strip() else None
        self._timeout = timeout_seconds

    def verify_runner(
        self,
        *,
        agent_id: str,
        npm_package: str,
        pinned_version: str,
        protocol_family: RunnerProtocolFamily,
        image_digest: str,
    ) -> RunnerVerificationResult:
        if not self._verify_url:
            return _failed_runner(
                "Runner startup and handshake verification endpoint is not configured"
            )

        start = time.monotonic()
        payload = {
            "agent_id": agent_id,
            "npm_package": npm_package,
            "pinned_version": pinned_version,
            "protocol_family": protocol_family,
            "image_digest": image_digest,
        }
        try:
            status_code, raw = _post_json(
                self._verify_url,
                payload,
                headers={"Content-Type": "application/json", "Accept": "application/json"},
                timeout_seconds=self._timeout,
            )
            elapsed = _elapsed_ms(start)
            parsed: dict[str, Any] = {}
            if raw:
                decoded = json.loads(raw)
                if isinstance(decoded, dict):
                    parsed = decoded
            startup_ok = parsed.get("startup_ok") is True
            handshake_ok = parsed.get("handshake_ok") is True
            raw_caps = parsed.get("protocol_capabilities")
            caps = raw_caps if isinstance(raw_caps, dict) else {}
            diag = scrub_secrets_from_text(
                str(parsed.get("diagnostic")) if parsed.get("diagnostic") else None
            )
            ok = 200 <= status_code < 300 and startup_ok and handshake_ok
            fallback = (
                "Startup and protocol handshake verified"
                if ok
                else f"Runner verification rejected (HTTP {status_code})"
            )
            return RunnerVerificationResult(
                ok=ok,
                status="ready" if ok else "failed",
                startup_ok=startup_ok,
                handshake_ok=handshake_ok,
                protocol_capabilities=caps,
                latency_ms=elapsed,
                diagnostic=diag or fallback,
            )
        except urllib.error.HTTPError as exc:
            err_body = exc.read(1024).decode("utf-8", errors="replace")
            msg = scrub_secrets_from_text(f"HTTP {exc.code}: {err_body or exc.reason}")
            return _failed_runner(msg, _elapsed_ms(start))
        except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
            if _is_timeout_error(exc):
                return _failed_runner(
                    "Runner startup/handshake verification timed out; readiness unknown",
                    _elapsed_ms(start),
                    status="unknown",
                )
            msg = scrub_secrets_from_text(f"Runner verifier error: {exc}")
            return _failed_runner(msg, _elapsed_ms(start))


@dataclass(frozen=True, slots=True)
class ModelProbeResult:
    """Measured LiteLLM model capability result for vision and thinking levels."""

    vision_status: CapabilitySupportStatus
    thinking_status: CapabilitySupportStatus
    thinking_levels: list[ThinkingLevel]
    probe_status: ModelProbeStatus
    latency_ms: int | None = None
    diagnostic: str | None = None


class ModelCapabilityProber(Protocol):
    """Protocol implemented by live LiteLLM HTTP prober and deterministic test doubles."""

    def probe_model(
        self,
        *,
        base_url: str,
        api_key: str,
        model_id: str,
    ) -> ModelProbeResult:
        """Probe vision input and thinking level capabilities with fixed non-sensitive inputs."""
        ...


class HttpLiteLlmModelProber:
    """Real LiteLLM OpenAI-compatible HTTP prober using fixed non-sensitive test messages."""

    def __init__(self, *, timeout_seconds: float = 8.0) -> None:
        self._timeout = timeout_seconds

    def _call_chat(
        self,
        *,
        endpoint: str,
        api_key: str,
        payload: dict[str, Any],
    ) -> tuple[Literal["ok", "unsupported", "timeout", "error"], str | None]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": f"Bearer {api_key}",
        }
        try:
            status_code, _ = _post_json(
                endpoint,
                payload,
                headers=headers,
                timeout_seconds=self._timeout,
            )
            if 200 <= status_code < 300:
                return "ok", None
            return "error", f"HTTP {status_code}"
        except urllib.error.HTTPError as exc:
            err_body = exc.read(1024).decode("utf-8", errors="replace")
            msg = scrub_secrets_from_text(
                f"HTTP {exc.code}: {err_body or exc.reason}",
                api_key,
            )
            if exc.code in {400, 422}:
                return "unsupported", msg
            return "error", msg
        except (urllib.error.URLError, OSError) as exc:
            if _is_timeout_error(exc):
                return "timeout", "Probe request timed out"
            msg = scrub_secrets_from_text(f"Probe transport error: {exc}", api_key)
            return "error", msg

    def probe_model(
        self,
        *,
        base_url: str,
        api_key: str,
        model_id: str,
    ) -> ModelProbeResult:
        endpoint = f"{base_url.rstrip('/')}/chat/completions"
        start = time.monotonic()
        diagnostics: list[str] = []

        # 1. Vision probe using fixed 1x1 non-sensitive PNG data URL
        vision_payload = {
            "model": model_id,
            "max_tokens": 8,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": SAFE_VISION_PROMPT},
                        {"type": "image_url", "image_url": {"url": SAFE_VISION_PNG_DATA_URL}},
                    ],
                }
            ],
        }
        v_kind, v_diag = self._call_chat(endpoint=endpoint, api_key=api_key, payload=vision_payload)
        timed_out = v_kind == "timeout"
        if v_kind == "ok":
            vision_status: CapabilitySupportStatus = "supported"
        elif v_kind == "unsupported":
            vision_status = "unsupported"
        else:
            vision_status = "unknown"
            if v_diag:
                diagnostics.append(f"vision={v_diag}")

        # 2. Thinking level probe ("off" baseline + "low", "medium", "high")
        supported_levels: list[ThinkingLevel] = []
        thinking_error = False

        for level in THINKING_LEVELS:
            t_payload: dict[str, Any] = {
                "model": model_id,
                "max_tokens": 8,
                "messages": [{"role": "user", "content": SAFE_THINKING_PROMPT}],
            }
            if level != "off":
                t_payload["reasoning_effort"] = level
            t_kind, t_diag = self._call_chat(endpoint=endpoint, api_key=api_key, payload=t_payload)
            if t_kind == "ok":
                supported_levels.append(level)
            elif t_kind != "unsupported":
                thinking_error = True
                if t_diag:
                    diagnostics.append(f"thinking[{level}]={t_diag}")
                if t_kind == "timeout":
                    timed_out = True
                    break

        if thinking_error or not supported_levels:
            thinking_status: CapabilitySupportStatus = "unknown"
            supported_levels = []
        elif supported_levels == ["off"]:
            thinking_status = "unsupported"
        else:
            thinking_status = "supported"

        if timed_out:
            probe_status: ModelProbeStatus = "timeout"
        elif vision_status != "unknown" and thinking_status != "unknown":
            probe_status = "ok"
        elif vision_status != "unknown" or thinking_status != "unknown":
            probe_status = "partial"
        else:
            probe_status = "error"

        merged_diag = "; ".join(diagnostics) if diagnostics else None
        return ModelProbeResult(
            vision_status=vision_status,
            thinking_status=thinking_status,
            thinking_levels=supported_levels,
            probe_status=probe_status,
            latency_ms=_elapsed_ms(start),
            diagnostic=scrub_secrets_from_text(merged_diag, api_key),
        )
