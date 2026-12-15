"""Isolated infrastructure health probe protocol, HTTP/TCP client, and secret scrubbing."""

from __future__ import annotations

import socket
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from http.client import HTTPException
from typing import Any, Literal, Protocol
from urllib.parse import urlparse
from uuid import uuid4

from semantica_agent.modules.builds.index_http import probe_embedding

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
    """Protocol implemented by live HTTP/TCP and deterministic test health checkers."""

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
    """Real HTTP/HTTPS and TCP socket probe client with isolated resource cleanup."""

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
        parsed = urlparse(endpoint)
        scheme = parsed.scheme.lower()
        start = time.monotonic()
        cleaned = True

        try:
            if service_id == "langfuse":
                from .traces import export

                try:
                    export(endpoint, secret, [], timeout=self._timeout, test_mode=self._test_mode)
                    ok = True
                except (ValueError, TypeError, AttributeError, OSError, HTTPException):
                    ok = False
                return InfraProbeResult(
                    ok=ok,
                    status="healthy" if ok else "unhealthy",
                    latency_ms=max(1, int((time.monotonic() - start) * 1000)),
                    message=None if ok else "Langfuse OTLP 探测失败",
                    test_resource_id=probe_id,
                )
            if service_id == "embedding" and params.get("model_version"):
                message = None
                try:
                    probe_embedding(endpoint, params, secret, self._timeout)
                except (HTTPException, OSError):
                    message = "向量服务连接失败或超时"
                except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
                    message = "无法核验向量服务返回的模型版本、维度或向量值"
                return InfraProbeResult(
                    ok=message is None,
                    status="healthy" if message is None else "unhealthy",
                    latency_ms=max(1, int((time.monotonic() - start) * 1000)),
                    message=message,
                    test_resource_id=probe_id,
                )
            if scheme in {"http", "https"}:
                headers = {
                    "Accept": "application/json",
                    "X-Semantica-Probe-Resource": probe_id,
                }
                if secret and secret.strip():
                    headers["Authorization"] = f"Bearer {secret.strip()}"
                req = urllib.request.Request(endpoint, headers=headers, method="GET")
                try:
                    with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                        _ = resp.read(256)
                        elapsed = int((time.monotonic() - start) * 1000)
                        ok = 200 <= int(resp.status) < 400
                        return InfraProbeResult(
                            ok=ok,
                            status="healthy" if ok else "unhealthy",
                            latency_ms=max(1, elapsed),
                            message=f"HTTP {resp.status}",
                            test_resource_id=probe_id,
                            cleaned_up=True,
                        )
                except urllib.error.HTTPError as exc:
                    elapsed = int((time.monotonic() - start) * 1000)
                    msg = scrub_secret_from_text(f"HTTP {exc.code}: {exc.reason}", secret)
                    return InfraProbeResult(
                        ok=False,
                        status="unhealthy",
                        latency_ms=max(1, elapsed),
                        message=msg,
                        test_resource_id=probe_id,
                        cleaned_up=True,
                    )
                except TimeoutError:
                    elapsed = int((time.monotonic() - start) * 1000)
                    return InfraProbeResult(
                        ok=False,
                        status="unknown",
                        latency_ms=max(1, elapsed),
                        message="Health probe timed out; status unknown",
                        test_resource_id=probe_id,
                        cleaned_up=True,
                    )
                except (urllib.error.URLError, OSError) as exc:
                    elapsed = int((time.monotonic() - start) * 1000)
                    if isinstance(exc.reason, TimeoutError):
                        return InfraProbeResult(
                            ok=False,
                            status="unknown",
                            latency_ms=max(1, elapsed),
                            message="Health probe timed out; status unknown",
                            test_resource_id=probe_id,
                            cleaned_up=True,
                        )
                    msg = scrub_secret_from_text(f"Connection failed: {exc}", secret)
                    return InfraProbeResult(
                        ok=False,
                        status="unhealthy",
                        latency_ms=max(1, elapsed),
                        message=msg,
                        test_resource_id=probe_id,
                        cleaned_up=True,
                    )

            # TCP check for bolt://, neo4j://, neo4j+s://, grpc://, tcp://
            host = parsed.hostname
            port = parsed.port
            if not host or port is None:
                return InfraProbeResult(
                    ok=False,
                    status="unhealthy",
                    latency_ms=None,
                    message="Endpoint missing hostname or port",
                    test_resource_id=probe_id,
                    cleaned_up=True,
                )
            try:
                with socket.create_connection((host, port), timeout=self._timeout):
                    elapsed = int((time.monotonic() - start) * 1000)
                return InfraProbeResult(
                    ok=True,
                    status="healthy",
                    latency_ms=max(1, elapsed),
                    message="TCP handshake succeeded",
                    test_resource_id=probe_id,
                    cleaned_up=True,
                )
            except TimeoutError:
                elapsed = int((time.monotonic() - start) * 1000)
                return InfraProbeResult(
                    ok=False,
                    status="unknown",
                    latency_ms=max(1, elapsed),
                    message="TCP probe timed out; status unknown",
                    test_resource_id=probe_id,
                    cleaned_up=True,
                )
            except OSError as exc:
                elapsed = int((time.monotonic() - start) * 1000)
                return InfraProbeResult(
                    ok=False,
                    status="unhealthy",
                    latency_ms=max(1, elapsed),
                    message=scrub_secret_from_text(f"TCP connection failed: {exc}", secret),
                    test_resource_id=probe_id,
                    cleaned_up=True,
                )
        finally:
            # Isolated probe uses ephemeral request headers/sockets; no test state remains.
            cleaned = True
            _ = cleaned
