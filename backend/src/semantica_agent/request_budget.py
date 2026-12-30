"""Preflight the exact serialized model request with operator-provided limits."""

from hashlib import sha256
from typing import Literal

from pydantic import BaseModel, ConfigDict, PositiveInt, model_serializer, model_validator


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
    synthesis_output: PositiveInt | None = None
    synthesis_response_bytes: PositiveInt | None = None
    synthesis_reduce_bytes: PositiveInt | None = None
    audit_output: PositiveInt | None = None
    audit_response_bytes: PositiveInt | None = None
    audit_target_input: PositiveInt | None = None
    omit_temperature: bool = False
    structured_output_mode: Literal[
        "json_schema", "forced_tool", "json_object", "prompt"
    ] | None = None

    @model_serializer(mode="wrap")
    def _serialize_budget(self, handler):
        data = handler(self)
        if isinstance(data, dict) and data.get("structured_output_mode") is None:
            data.pop("structured_output_mode", None)
        return data

    @model_validator(mode="after")
    def validate_synthesis_limits(self):
        if self.synthesis_output is not None and self.synthesis_output > self.output:
            raise ValueError("synthesis_output cannot exceed output")
        if self.synthesis_output is not None and self.synthesis_output > 32_000:
            raise ValueError("synthesis_output exceeds the attempt limit")
        if self.synthesis_response_bytes is not None and self.synthesis_response_bytes > 1_048_576:
            raise ValueError("synthesis_response_bytes exceeds the memory limit")
        if self.synthesis_reduce_bytes is not None and self.synthesis_reduce_bytes > 64_000:
            raise ValueError("synthesis_reduce_bytes exceeds the request limit")
        if self.audit_output is not None and self.audit_output > min(self.output, 32_000):
            raise ValueError("audit_output exceeds the output limit")
        if self.audit_response_bytes is not None and self.audit_response_bytes > 1_048_576:
            raise ValueError("audit_response_bytes exceeds the memory limit")
        if self.audit_target_input is not None and self.audit_target_input > 64_000:
            raise ValueError("audit_target_input exceeds the request limit")
        return self

    @property
    def configured_audit(self) -> bool:
        return any(
            v is not None
            for v in (self.audit_output, self.audit_response_bytes, self.audit_target_input)
        )

    @property
    def audit_output_reserve(self) -> int:
        return min(self.output, self.audit_output or self.output_reserve)

    @property
    def audit_response_byte_limit(self) -> int:
        return self.audit_response_bytes or self.response_byte_limit

    @property
    def audit_input_limit(self) -> int:
        return max(
            0,
            min(
                self.audit_target_input or self.target_input,
                64_000,
                self.window - self.audit_output_reserve - self.margin,
            ),
        )

    @property
    def configured_synthesis(self) -> bool:
        return any(
            value is not None
            for value in (
                self.synthesis_output,
                self.synthesis_response_bytes,
                self.synthesis_reduce_bytes,
            )
        )

    @property
    def output_reserve(self) -> int:
        return min(self.output, self.synthesis_output or 8_000)

    @property
    def response_byte_limit(self) -> int:
        return self.synthesis_response_bytes or 65_536

    @property
    def reduce_payload_limit(self) -> int:
        return self.synthesis_reduce_bytes or 12_000

    @property
    def input_limit(self) -> int:
        return max(
            0, min(self.target_input, 64_000, self.window - self.output_reserve - self.margin)
        )

    @property
    def version(self) -> str:
        fields = {"window", "output", "margin", "target_input"}
        if self.omit_temperature:
            fields.add("omit_temperature")
        if self.structured_output_mode is not None:
            fields.add("structured_output_mode")
        if self.configured_audit:
            policy = (
                f"s16-v3:utf8_bytes:{self.input_limit}:{self.output_reserve}:"
                f"{self.response_byte_limit}:{self.reduce_payload_limit}:"
                f"{self.audit_input_limit}:{self.audit_output_reserve}:{self.audit_response_byte_limit}:"
            )
            dump = self.model_dump_json(
                exclude={
                    field
                    for field, value in (
                        ("omit_temperature", self.omit_temperature),
                        ("structured_output_mode", self.structured_output_mode),
                    )
                    if not value
                }
            )
            return sha256((policy + dump).encode()).hexdigest()
        if self.configured_synthesis:
            fields.update(
                {"synthesis_output", "synthesis_response_bytes", "synthesis_reduce_bytes"}
            )
            policy = (
                f"s16-v2:utf8_bytes:{self.input_limit}:{self.output_reserve}:"
                f"{self.response_byte_limit}:{self.reduce_payload_limit}:"
            )
        else:
            policy = f"s16-v1:utf8_bytes:{self.input_limit}:{self.output_reserve}:"
        return sha256((policy + self.model_dump_json(include=fields)).encode()).hexdigest()

    @property
    def audit_output_limit(self) -> int:
        return self.audit_output_reserve

    def check_audit(self, request: bytes) -> int:
        if not request or len(request) > self.audit_input_limit:
            raise BudgetError("本轮完整请求超出核验模型可用输入")
        return len(request)

    def check_synthesis(self, request: bytes) -> int:
        if not request or len(request) > self.input_limit:
            raise BudgetError("本轮完整请求超出后台模型可用输入")
        return len(request)

    def capacity_for(self, *, stage_family: str, wire_limit: int, disable_thinking: bool = False):
        from semantica_agent.semantic_audit.planning import (
            Capacity,
            default_reasoning_reserve,
        )

        if stage_family in ("stage1_extract", "stage1_repair"):
            input_bytes = max(0, self.window - self.output - self.margin)
            output_tokens = self.output
            content_bytes = self.response_byte_limit
        elif stage_family in (
            "stage1_inventory",
            "stage1_audit",
            "cross_piece_audit",
            "stage2_inventory",
            "stage2_audit",
        ):
            input_bytes = self.audit_input_limit
            output_tokens = self.audit_output_reserve
            content_bytes = self.audit_response_byte_limit
        elif stage_family in ("stage2_extract", "stage2_repair"):
            input_bytes = self.input_limit
            output_tokens = self.output_reserve
            content_bytes = self.response_byte_limit
        else:
            raise ValueError("UNKNOWN_STAGE_FAMILY")
        return Capacity(
            input_bytes=input_bytes,
            output_tokens=output_tokens,
            content_bytes=content_bytes,
            wire_bytes=wire_limit,
            reasoning_tokens=default_reasoning_reserve(
                output_tokens, disable_thinking=disable_thinking
            ),
        )
