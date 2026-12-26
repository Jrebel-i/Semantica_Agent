"""Isolated infrastructure health probe protocol, HTTP client, and secret scrubbing."""

from __future__ import annotations

import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from http.client import HTTPException
from typing import Any, Literal, Protocol
from urllib.parse import urlparse
from uuid import uuid4

from semantica_agent.modules.builds.index_http import probe_embedding
from semantica_agent.modules.operations.probing import _elapsed_ms, _is_timeout_error

InfraHealthStatus = Literal["unconfigured", "healthy", "degraded", "unhealthy", "unknown"]


@dataclass(frozen=True, slots=True)
class InfraProbeResult:
    """Measured health outcome and cleanup evidence for an isolated infra probe."""

    ok: bool
    status: InfraHealthStatus
    latency_ms: int | None = None
    message: str | None = None
    test_resource_id: str | None = None
    cleaned_up: bool = True


def scrub_secret_from_text(text: str | None, secret: str | None) -> str | None:
    """Redact any accidental secret echo before persisting or returning diagnostics."""
    if text is None:
        return None
    if secret and secret.strip():
        return text.replace(secret.strip(), "[REDACTED]")
    return text


class InfraHealthChecker(Protocol):
    """Protocol implemented by live HTTP and deterministic test health checkers."""

    def probe_service(
        self,
        *,
        service_id: str,
        endpoint: str,
        params: dict[str, Any],
        secret: str | None,
    ) -> InfraProbeResult:
        """Probe an infrastructure endpoint using an isolated test resource and clean up."""
        ...


class HttpInfraHealthChecker:
    """Real HTTP/HTTPS probe client with isolated resource cleanup."""

    def __init__(self, *, timeout_seconds: float = 5.0, test_mode: bool = False) -> None:
        self._test_mode = test_mode
        self._timeout = timeout_seconds

    def probe_service(
        self,
        *,
        service_id: str,
        endpoint: str,
        params: dict[str, Any],
        secret: str | None,
    ) -> InfraProbeResult:
        probe_id = f"test_hc_{service_id}_{uuid4().hex[:8]}"
        scheme = urlparse(endpoint).scheme.lower()
        start = time.monotonic()
        if scheme not in {"http", "https"} or service_id not in {"embedding", "rerank", "langfuse"}:
            return InfraProbeResult(
                ok=False, status="unhealthy", message="Unsupported probe target"
            )

        def finish(status: InfraHealthStatus, message: str | None = None) -> InfraProbeResult:
            return InfraProbeResult(
                ok=status == "healthy",
                status=status,
                latency_ms=_elapsed_ms(start),
                message=message,
                test_resource_id=probe_id,
            )

        if service_id == "langfuse":
            from .traces import export

            try:
                export(endpoint, secret, [], timeout=self._timeout, test_mode=self._test_mode)
            except (ValueError, TypeError, AttributeError, OSError, HTTPException):
                return finish("unhealthy", "Langfuse OTLP 探测失败")
            return finish("healthy")
        if service_id == "embedding":
            try:
                probe_embedding(endpoint, params, secret, self._timeout)
            except (HTTPException, OSError):
                return finish("unhealthy", "向量服务连接失败或超时")
            except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
                return finish("unhealthy", "无法核验向量服务返回的模型版本、维度或向量值")
            return finish("healthy")
        headers = {
            "Accept": "application/json",
            "X-Semantica-Probe-Resource": probe_id,
        }
        if secret and secret.strip():
            headers["Authorization"] = f"Bearer {secret.strip()}"
        req = urllib.request.Request(endpoint, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                resp.read(256)
                status = "healthy" if 200 <= int(resp.status) < 400 else "unhealthy"
                return finish(status, f"HTTP {resp.status}")
        except urllib.error.HTTPError as exc:
            message = f"HTTP {exc.code}: {exc.reason}"
        except (urllib.error.URLError, OSError) as exc:
            if _is_timeout_error(exc):
                return finish("unknown", "Health probe timed out; status unknown")
            message = f"Connection failed: {exc}"
        return finish("unhealthy", scrub_secret_from_text(message, secret))
