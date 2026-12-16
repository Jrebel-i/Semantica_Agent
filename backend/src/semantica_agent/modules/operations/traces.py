"""Bounded, best-effort delivery of allowlisted OTLP observations to Langfuse."""

import base64
import http.client
import json
import re
from contextlib import closing
from queue import Empty, Full, Queue
from threading import Lock, Thread
from time import monotonic
from urllib.parse import urlsplit

from sqlalchemy import and_, select

from semantica_agent.db.engine import create_session_factory, get_sqlite_file_path
from semantica_agent.modules.credentials.crypto import decrypt_secret
from semantica_agent.modules.credentials.models import Credential

from .models import InfraService


def _queued_by_langfuse(receipt):
    """Langfuse 3.227.1 returns the newly queued BullMQ job, not an OTLP count."""
    match receipt:
        case {
            "name": "otel-ingestion-job",
            "queueQualifiedName": "bull:otel-ingestion-queue",
            "id": str(job_id),
            "data": {
                "name": "otel-ingestion-job",
                "id": str(event_id),
                "timestamp": str(event_time),
                "payload": dict(),
                **extra_data,
            },
            "opts": dict(),
            "timestamp": int(timestamp),
            "returnvalue": None,
            "stacktrace": None,
            **state,
        }:
            return (
                not extra_data
                and bool(event_id and event_time)
                and bool(re.fullmatch(r"[1-9][0-9]*", job_id))
                and type(timestamp) is int
                and timestamp > 0
                and state.keys()
                == {"progress", "priority", "attemptsStarted", "attemptsMade", "stalledCounter"}
                and all(type(value) is int and value == 0 for value in state.values())
            )
        case _:
            return False


def export(endpoint, secret, spans, *, test_mode=False, timeout=2):
    site = urlsplit(endpoint)
    if (
        (
            site.scheme != "https"
            and not (test_mode and site.scheme == "http" and site.hostname in {"127.0.0.1", "::1"})
        )
        or site.username is not None
        or site.query
        or site.fragment
    ):
        raise ValueError
    if not secret or not re.fullmatch(r"[a-zA-Z0-9._-]+:[a-zA-Z0-9._-]+", secret):
        raise ValueError
    auth = base64.b64encode(secret.encode()).decode()
    headers = {"Content-Type": "application/json", "Authorization": "Basic " + auth}
    path = site.path.rstrip("/") + "/api/public/otel/v1/traces"
    data = {"resourceSpans": [{"scopeSpans": [{"spans": spans}]}]}
    connection = (
        http.client.HTTPSConnection if site.scheme == "https" else http.client.HTTPConnection
    )
    with closing(connection(site.hostname, site.port, timeout=timeout)) as client:
        client.request("POST", path, body=json.dumps(data), headers=headers)
        with client.getresponse() as response:
            if response.status != 200:
                raise ValueError
            body = response.read(8193)
            if len(body) > 8192 or response.length not in (None, 0):
                raise ValueError
            result = json.loads(body)
            if _queued_by_langfuse(result):
                return 0
            if not isinstance(result, dict) or set(result) - {"partialSuccess"}:
                raise ValueError
            partial = result.get("partialSuccess", {})
            rejected = str(partial.get("rejectedSpans", 0))
            if not rejected.isdecimal() or not 0 <= int(rejected) <= len(spans):
                raise ValueError
            return int(rejected)


def _deliver(state, spans):
    from .usecases import (
        PURPOSE_PLATFORM_INFRA_SECRET,
        _infra_credential_owner_id,
        validate_infra_endpoint,
    )

    # Read the target and its encrypted credential in a single consistent snapshot.
    stmt = (
        select(InfraService, Credential)
        .join(
            Credential,
            and_(
                Credential.owner_type == "platform",
                Credential.owner_id == _infra_credential_owner_id("langfuse"),
                Credential.purpose == PURPOSE_PLATFORM_INFRA_SECRET,
            ),
        )
        .where(InfraService.service_id == "langfuse", InfraService.endpoint != "")
    )
    path = get_sqlite_file_path(state.settings.database_url)
    if path and not path.is_file():
        raise OSError
    with create_session_factory(state.engine)() as db:
        pair = db.execute(stmt).one_or_none()
    if not pair:
        return None
    service, credential = pair
    endpoint = validate_infra_endpoint("langfuse", service.endpoint, state.settings)
    secret = decrypt_secret(
        settings=state.settings,
        owner_type=credential.owner_type,
        owner_id=credential.owner_id,
        purpose=credential.purpose,
        key_version=credential.key_version,
        nonce_b64=credential.nonce_b64,
        ciphertext_b64=credential.ciphertext_b64,
    )
    return export(endpoint, secret, spans, test_mode=state.settings.app_env == "test")


class TraceQueue:
    def __init__(self, state, capacity=256):
        if capacity <= 0:
            raise ValueError
        self._state = state
        self._queue = Queue(maxsize=capacity)
        self._thread = Thread(target=self._run, daemon=True)
        self._lock = Lock()
        self._dropped = 0
        self._closed = False
        self._generation = 0
        self._disabled_until = 0.0

    def refresh(self):
        """Invalidate negative discovery cached before a successful admin update."""
        with self._lock:
            self._generation += 1
            self._disabled_until = 0.0

    @property
    def dropped(self):
        with self._lock:
            return self._dropped

    def start(self):
        self._thread.start()

    def record(self, span):
        with self._lock:
            if self._disabled_until > monotonic():
                return
            if not self._closed:
                try:
                    self._queue.put_nowait(span)
                    return
                except Full:
                    pass
            self._dropped += 1

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                self._queue.put_nowait(None)
            except Full:
                pass
        self._thread.join(timeout=2.5)

    def _run(self):
        while True:
            first = self._queue.get()
            if first is None:
                return
            spans = [first]
            while len(spans) < 32:
                try:
                    item = self._queue.get_nowait()
                except Empty:
                    break
                if item is None:
                    break
                spans.append(item)
            with self._lock:
                generation = self._generation
                if self._disabled_until > monotonic():
                    if self._closed and self._queue.empty():
                        return
                    continue
            try:
                dropped = _deliver(self._state, spans)
            except Exception:
                # Never log transport/parser exceptions, which can contain an upstream echo.
                dropped = len(spans)
            with self._lock:
                if dropped is None:
                    # Re-discover changes made by other API instances on the next probe.
                    if self._generation == generation:
                        self._disabled_until = monotonic() + 15
                else:
                    self._dropped += dropped
                if self._closed and self._queue.empty():
                    return
