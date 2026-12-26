"""S12 gold data is a review input. It cannot authorize a query or an evaluation."""

import re
import unicodedata
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlglot.errors import SqlglotError

from semantica_agent.core.errors import AppError
from semantica_agent.modules.documents.parser import ParsedLine, scan_sensitive_content
from semantica_agent.modules.query.offline import check_tokens
from semantica_agent.modules.query.syntax import parse_readonly

from .sanitize import _SECRET

_Item = Annotated[str, Field(min_length=1, max_length=200, pattern=r"^[^\r\n]+$")]

_PHYSICAL = re.compile(
    r"(?i)(?<![a-z0-9_])(?:select|delete|insert|update|drop|alter|truncate)(?![a-z0-9_])|"
    r"(?<![a-z0-9_])(?:b|b_zone|mapping|table|column|dataset|field|binding|join)\s*[:/]|"
    r"(?<![a-z0-9_])(?:[a-z_][a-z0-9_]*\s*\.\s*){2}[a-z_][a-z0-9_]*"
)


_SENSITIVE = re.compile(
    r"(?i)@|(?:https?|file|data)\s*:|(?:\d[ -]?){10}\d|"
    r"身份证|银行卡号|证件号|护照号|工号|手机号|姓名|住址|收货地址|联系人|"
    r"(?:账号|用户|客户|订单|员工|会员|乘客)(?:编号|号|id)?\s*[:=]|"
    r"(?:^|[^a-z0-9])(?:email|phone|mobile|idcard)(?:$|[^a-z0-9])"
)


def numeric_document(ref: str) -> bool:
    # S04 takes 14 hex digits of a UUID4. Long digit runs resemble phone numbers.
    return bool(re.fullmatch(r"doc_[0-9a-f]{12}4[0-9a-f]", ref) and _SENSITIVE.search(ref))


def _check_text(value: str, project_type: str) -> None:
    text = unicodedata.normalize("NFKC", value)
    if (
        _SECRET.search(text)
        or _SENSITIVE.search(text)
        or scan_sensitive_content([ParsedLine(1, text, "gold")])
        or any(not c.isprintable() and c not in "\n\r\t" for c in text)
    ):
        raise ValueError("题目含敏感或无法安全保存的内容")
    if project_type == "knowledge_only" and _PHYSICAL.search(re.sub(r"[`\"]", "", text)):
        raise ValueError("纯知识题不能引用物理表或映射")


class Comparison(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, str_strip_whitespace=True, hide_input_in_errors=True
    )

    ordered: bool
    tolerance: float = Field(ge=0, le=1)
    columns: list[_Item] = Field(min_length=1, max_length=32)


def _readonly(sql: str, dialect: str) -> None:
    # Disallow command fallback before parsing. Its warnings can include submitted text.
    try:
        check_tokens(sql, dialect)
        parse_readonly(sql, dialect)
        return
    except (AppError, ValueError, SqlglotError, RecursionError, OverflowError):
        pass
    raise ValueError("金标 SQL 必须为受支持的单条只读查询")


class Gold(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, str_strip_whitespace=True, hide_input_in_errors=True
    )

    question: str = Field(min_length=1, max_length=512)
    expected_answer: str = Field(default="", max_length=2000)
    references: list[_Item] = Field(default_factory=list, max_length=32)
    clarifications: list[_Item] = Field(default_factory=list, max_length=32)
    dialect: Literal["Doris", "Presto"] | None = None
    gold_sql: str | None = Field(default=None, min_length=1, max_length=8000)
    comparison: Comparison | None = None

    def validate_scope(
        self,
        project_type: str,
        *,
        approve: bool = False,
        document_ids: frozenset[str] = frozenset(),
    ) -> None:
        if project_type not in ("knowledge_only", "warehouse"):
            raise ValueError("未知项目类型")
        for value in (self.question, self.expected_answer, *self.clarifications):
            _check_text(value, project_type)
        for ref in self.references:
            if ref not in document_ids or not numeric_document(ref):
                _check_text(ref, project_type)
        if approve and not (self.expected_answer or self.references):
            raise ValueError("审定前须填写预期答案或引用")
        if self.gold_sql is not None or self.dialect is not None or self.comparison is not None:
            if project_type != "warehouse":
                raise ValueError("纯知识题不能包含 SQL、方言或比较规则")
            if self.gold_sql is None or self.dialect is None or self.comparison is None:
                raise ValueError("请同时填写金标 SQL、方言和比较规则")
            for value in (self.gold_sql, *self.comparison.columns):
                _check_text(value, project_type)
            _readonly(self.gold_sql, self.dialect)
