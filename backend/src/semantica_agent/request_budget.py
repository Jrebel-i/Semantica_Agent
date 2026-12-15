"""Preflight the exact serialized model request with operator-provided limits."""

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
