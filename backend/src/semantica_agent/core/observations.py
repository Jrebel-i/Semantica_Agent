"""Create OTLP spans at request and tool boundaries without recording their payloads."""

from contextlib import contextmanager
from hashlib import sha256
from time import monotonic_ns, time_ns
from uuid import uuid4


def _attr(key, value):
    return {"key": key, "value": {"stringValue": value}}


class Observation:
    def __init__(self, queue, request_id):
        self.queue = queue
        self.request_id = request_id
        self.trace_id = uuid4().hex
        self.root_id = uuid4().hex[:16]
        self.session = None
        self.failed = False
        self.start = monotonic_ns()
        self.epoch = time_ns()

    def bind(self, kind, identifier):
        self.session = sha256(f"{kind}:{identifier}".encode()).hexdigest()

    def finish(self, route, outcome):
        self._record(route, self.start, "error" if self.failed else outcome, False)

    @contextmanager
    def tool(self, name):
        started = monotonic_ns()
        result = {"failed": False}
        try:
            yield result
        except BaseException:
            result["failed"] = True
            raise
        finally:
            if result["failed"]:
                self.failed = True
            self._record(name, started, "error" if result["failed"] else "ok", True)

    def _record(self, name, started, outcome, child):
        elapsed = monotonic_ns() - started
        start = self.epoch + started - self.start
        attrs = [
            _attr("langfuse.trace.metadata.request_id", self.request_id),
            _attr("langfuse.observation.type", "tool" if child else "span"),
            _attr("langfuse.observation.metadata.outcome", outcome),
            _attr("langfuse.observation.metadata.duration_ms", str(elapsed // 1_000_000)),
        ]
        if self.session:
            attrs.append(_attr("session.id", self.session))
        span = dict(
            traceId=self.trace_id,
            spanId=uuid4().hex[:16] if child else self.root_id,
            name=name,
            startTimeUnixNano=str(start),
            endTimeUnixNano=str(start + elapsed),
            attributes=attrs,
            status={"code": 1 if outcome == "ok" else 2},
        )
        if child:
            span["parentSpanId"] = self.root_id
        self.queue.record(span)
