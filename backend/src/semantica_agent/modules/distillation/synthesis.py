"""Exact S16 request preflight and one shared input allowance per group of reads."""

import json
from contextlib import contextmanager
from threading import Lock

from semantica_agent.request_budget import BudgetError, ModelBudget


class InvalidResponse(ValueError):
    """The gateway returned a payload that failed validation."""


class ResponseBudgetError(BudgetError, InvalidResponse):
    """A received response exceeded its reserved budget."""


class PreDispatchError(BudgetError):
    """A request failed deterministic preflight or reservation before dispatch."""


def serialize(
    window: ModelBudget,
    model: str,
    system: str,
    data: dict,
    *,
    disable_thinking: bool = False,
    audit: bool = False,
) -> bytes:
    body = dict(
        model=model,
        temperature=0,
        max_tokens=window.audit_output_reserve if audit else window.output_reserve,
        messages=[
            dict(role="system", content=system),
            dict(role="user", content=json.dumps(data, ensure_ascii=False)),
        ],
    )
    if disable_thinking:
        body["thinking"] = {"type": "disabled"}
    request = json.dumps(body, ensure_ascii=False).encode()
    if audit:
        if len(request) > window.audit_input_limit:
            raise BudgetError("审计请求超出后台模型可用输入")
    else:
        window.check_synthesis(request)
    return request


class Round:
    """Hold simultaneous tool allowances before reading. Only unused space returns."""

    def __init__(self, window: ModelBudget, *, loaded: int, mandatory: int = 0, growth: int = 0):
        parts = (loaded, mandatory, growth)
        if any(type(n) is not int or n < 0 for n in parts):
            raise BudgetError("预留无效")
        self._remaining = window.input_limit - sum(parts)
        self._lock = Lock()
        self._grants: dict[str, int | None] = {}

    def reserve(self, key: str, limit: int) -> int:
        with self._lock:
            if not key or key in self._grants or type(limit) is not int or limit <= 0:
                raise BudgetError("重复或无效的工具预留")
            size = min(self._remaining, limit)
            if size <= 0:
                raise BudgetError("本轮没有剩余的工具输入空间")
            self._remaining -= size
            self._grants[key] = size
            return size

    def consume(self, key: str, actual: int) -> None:
        with self._lock:
            size = self._grants.get(key)
            if size is None or type(actual) is not int or not 0 <= actual <= size:
                raise BudgetError("工具结果超出本轮预留或重复结算")
            self._grants[key] = None
            self._remaining += size - actual


class Answer(dict):
    """Usage comes from the gateway envelope, never from generated JSON."""

    def __init__(self, content, usage):
        super().__init__(content)
        self.usage = usage


class Attempt:
    def __init__(self, job_id, ledger):
        self.job_id = job_id
        self.ledger = ledger
        self._actual = {}

    @contextmanager
    def tool(self, n):
        key = f"{self.job_id}/tool/{n}"
        if self.ledger:
            self.ledger.reserve(key, calls=1)
        try:
            yield
        finally:
            if self.ledger:
                self.ledger.settle(key, input_tokens=0, output_tokens=0)

    @contextmanager
    def model(self, n, inputs, outputs, timeout, *, batches=0):
        key = f"{self.job_id}/model/{n}"
        self._actual = {}
        if self.ledger:
            timeout = min(
                timeout,
                self.ledger.reserve(
                    key,
                    rounds=1,
                    batches=batches,
                    input_tokens=inputs,
                    output_tokens=outputs,
                    timeout=timeout,
                ),
            )
        try:
            yield timeout
        finally:
            if self.ledger:
                self.ledger.settle(key, **self._actual)

    def account(self, response, inputs, outputs):
        if not isinstance(response, Answer):
            return
        used = response.usage.get("prompt_tokens")
        generated = response.usage.get("completion_tokens")
        if type(used) is int and type(generated) is int and used > 0 and generated > 0:
            self._actual = dict(input_tokens=used, output_tokens=generated)
            if used > inputs or generated > outputs:
                raise BudgetError("网关用量超出核准的计数上界")

    def summary(self, model, window):
        if not self.ledger:
            return None
        usage = self.ledger.snapshot()["attempt"]
        return dict(
            model=model,
            window=window.window,
            input_limit=window.input_limit,
            output_reserve=window.output_reserve,
            version=window.version,
            **{
                k: usage[k]
                for k in (
                    "input_tokens",
                    "output_tokens",
                    "unknown",
                    "rounds",
                    "calls",
                    "elapsed_ms",
                )
            },
        )
