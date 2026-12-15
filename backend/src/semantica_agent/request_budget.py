"""Preflight the exact serialized model request with operator-provided limits."""

from hashlib import sha256

from pydantic import BaseModel, ConfigDict, PositiveInt


class BudgetError(ValueError):
    """The complete request, response allowance and safety margin cannot fit."""


class ModelBudget(BaseModel):
    """Conservative UTF-8 byte upper bound for byte-fallback model tokenizers.

    Configure only for deployments where this bound and the gateway framing
    allowance (margin) are trusted. No fallback based on a model name.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)
    window: PositiveInt
    output: PositiveInt
    margin: PositiveInt

    def check(self, request: bytes) -> int:
        if len(request) + self.output + self.margin > self.window:
            raise BudgetError("完整请求、输出预留和安全余量超过模型窗口")
        return len(request)

    target_input: PositiveInt = 40_000

    @property
    def output_reserve(self) -> int:
        return min(8_000, self.output)

    @property
    def input_limit(self) -> int:
        return max(
            0, min(self.target_input, 64_000, self.window - self.output_reserve - self.margin)
        )

    @property
    def version(self) -> str:
        policy = f"s16-v1:utf8_bytes:{self.input_limit}:{self.output_reserve}:"
        return sha256((policy + self.model_dump_json()).encode()).hexdigest()

    def check_synthesis(self, request: bytes) -> int:
        if not request or len(request) > self.input_limit:
            raise BudgetError("本轮完整请求超出后台模型可用输入")
        return len(request)
