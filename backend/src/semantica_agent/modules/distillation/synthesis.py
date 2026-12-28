"""Exact S16 request preflight and one shared input allowance per group of reads."""

import json
from contextlib import contextmanager
from dataclasses import replace
from threading import Lock

from semantica_agent.core.structured_output import (
    StructuredOutputProfile,
    prepare_structured_request,
)
from semantica_agent.modules.operations.model_policy import (
    check_output_budget_split,
    stage_thinking_policy,
)
from semantica_agent.request_budget import BudgetError, ModelBudget


class InvalidResponse(ValueError):
    """The gateway returned a payload that failed validation."""


class OutputCapacityError(InvalidResponse):
    def __init__(self, reason: str):
        if reason not in ("finish_length", "content_bytes", "wire_bytes"):
            raise ValueError("INVALID_CAPACITY_REASON")
        self.reason = reason
        super().__init__("MODEL_OUTPUT_CAPACITY")


class ResponseBudgetError(BudgetError, InvalidResponse):
    """A received response exceeded its reserved budget."""


class PreDispatchError(BudgetError):
    """A request failed deterministic preflight or reservation before dispatch."""


def configured(model):
    return getattr(model, "protocol", "openai_chat") != "openai_chat" or any(
        getattr(model, k, None)
        for k in (
            "structured_output_profile",
            "supports_disable_thinking",
            "adaptive_thinking",
            "use_max_completion_tokens",
        )
    )


def stage_family(stage):
    if stage.startswith("inv_"):
        return "inventory"
    if stage.startswith("audit_"):
        return "audit"
    if stage.startswith("red_audit_"):
        return "reduce"
    return stage


def stage_options(model, stage, *, profile=None, visible=0):
    policy = stage_thinking_policy(model, stage_family(stage), stage2=True, profile=profile)
    try:
        check_output_budget_split(
            visible, policy.reasoning_reserve, policy.authorized_output_tokens
        )
    except ValueError as exc:
        raise BudgetError("预计输出超过模型容量") from exc
    protocol = getattr(model, "protocol", "openai_chat")
    return dict(
        protocol=protocol,
        anthropic_version=getattr(model, "anthropic_version", None),
        auth_mode=getattr(model, "auth_mode", "bearer"),
        profile=policy.structured_output_profile
        or StructuredOutputProfile(
            preferred_mode="prompt" if protocol != "openai_chat" else "json_object",
            schema_name="semantic",
            schema_version="v3",
        ),
        thinking_mode=policy.thinking_mode,
        reasoning_effort=policy.reasoning_effort,
        use_max_completion_tokens=protocol == "openai_chat" and policy.use_max_completion_tokens,
    )


def prepare(
    window: ModelBudget,
    model: str,
    system: str,
    data: dict,
    *,
    disable_thinking=False,
    audit=False,
    profile=None,
    model_cls=None,
    protocol="openai_chat",
    thinking_mode=None,
    reasoning_effort=None,
    use_max_completion_tokens=False,
    anthropic_version=None,
    auth_mode=None,
):
    legacy = (
        profile is None
        and protocol == "openai_chat"
        and not (thinking_mode or reasoning_effort or use_max_completion_tokens)
    )
    prepared, decoder = prepare_structured_request(
        protocol=protocol,
        model=model,
        system_prompt=system,
        user_content=json.dumps(data, ensure_ascii=False),
        max_output_tokens=window.audit_output_reserve if audit else window.output_reserve,
        profile=profile
        or StructuredOutputProfile(
            preferred_mode="json_object" if protocol == "openai_chat" else "prompt",
            schema_name="semantic",
            schema_version="v3",
        ),
        model_cls=model_cls,
        temperature=0,
        disable_thinking=disable_thinking,
        thinking_mode=thinking_mode,
        reasoning_effort=reasoning_effort,
        use_max_completion_tokens=use_max_completion_tokens,
        anthropic_version=anthropic_version,
        auth_mode=auth_mode,
    )
    if legacy or (window.omit_temperature and protocol == "openai_chat"):
        body = json.loads(prepared.body_bytes)
        if window.omit_temperature:
            body.pop("temperature", None)
        if legacy:
            body["messages"] = body.pop("messages")
            if "thinking" in body:
                body["thinking"] = body.pop("thinking")
        prepared = replace(
            prepared,
            body_bytes=json.dumps(
                body, ensure_ascii=False, **({} if legacy else {"separators": (",", ":")})
            ).encode(),
        )
    if audit:
        if len(prepared.body_bytes) > window.audit_input_limit:
            raise BudgetError("审计请求超出后台模型可用输入")
    else:
        window.check_synthesis(prepared.body_bytes)
    return prepared, decoder


def serialize(window: ModelBudget, model: str, system: str, data: dict, **options) -> bytes:
    return prepare(window, model, system, data, **options)[0].body_bytes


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
        self.last_model_actual = {}
        self._unsent = set()

    def mark_unsent(self) -> None:
        key = getattr(self, "_model_key", None)
        if key:
            self._unsent.add(key)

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
    def model(
        self,
        n,
        inputs,
        outputs,
        timeout,
        batches=0,
        *,
        fail_version=None,
        admit=None,
        wait_concurrency=False,
    ):
        key = f"{self.job_id}/model/{n}"
        self._model_key = key
        self._actual = {}
        self.last_model_actual = {}
        self._unsent.discard(key)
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
                    fail_version=fail_version,
                    admit=admit,
                    wait_concurrency=wait_concurrency,
                ),
            )
        budget_failed = False
        try:
            yield timeout
        except OutputCapacityError:
            if self.ledger:
                try:
                    self.ledger.left()
                except (BudgetError, TimeoutError) as deadline:
                    budget_failed = True
                    raise ResponseBudgetError(str(deadline)) from deadline
            raise
        except PreDispatchError:
            budget_failed = True
            self._unsent.add(key)
            raise
        except BudgetError:
            budget_failed = True
            raise
        finally:
            actual = self._actual.pop(key, {})
            self.last_model_actual = dict(actual)
            unsent = key in self._unsent
            self._unsent.discard(key)
            if self.ledger:
                if unsent and not actual:
                    void_fn = getattr(self.ledger, "void_unsent", None)
                    if void_fn is not None:
                        if fail_version is None:
                            void_fn(key)
                        else:
                            void_fn(key, fail_version=fail_version if budget_failed else None)
                else:
                    try:
                        if fail_version is None:
                            self.ledger.settle(key, **actual)
                        else:
                            self.ledger.settle(
                                key, **actual, fail_version=fail_version if budget_failed else None
                            )
                    except BudgetError:
                        if actual:
                            self._actual[key] = actual
                        raise

    def account(self, response, inputs, outputs):
        if not isinstance(response, Answer):
            return
        from .budget_ledger import _MAX_AMOUNT

        used = response.usage.get("prompt_tokens")
        generated = response.usage.get("completion_tokens")
        in_int = type(used) is int and used > 0
        out_int = type(generated) is int and generated > 0
        in_rep = in_int and used <= _MAX_AMOUNT
        out_rep = out_int and generated <= _MAX_AMOUNT
        in_over = in_int and used > inputs
        out_over = out_int and generated > outputs
        unbounded = (in_over and not in_rep) or (out_over and not out_rep)
        if in_rep and out_rep:
            self._actual[self._model_key] = dict(input_tokens=used, output_tokens=generated)
        elif in_over or out_over:
            known_in = used if in_over and in_rep else None
            known_out = generated if out_over and out_rep else None
            settlement: dict = {}
            if known_in is not None:
                settlement["input_tokens"] = known_in
            if known_out is not None:
                settlement["output_tokens"] = known_out
            if known_in is not None or known_out is not None:
                settlement["allow_partial_overrun"] = True
            if unbounded:
                settlement["force_overrun"] = True
            self._actual[self._model_key] = settlement
        if in_over or out_over:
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
