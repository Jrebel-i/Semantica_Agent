"""Display-only ticket projections. Reject uncertain inputs without echoing their text."""

import re
import unicodedata
from hashlib import sha256

from sqlglot import exp
from sqlglot.errors import SqlglotError

from semantica_agent.core.errors import AppError
from semantica_agent.modules.documents.parser import ParsedLine, scan_sensitive_content
from semantica_agent.modules.query.syntax import parse_readonly

_MASK = "[已脱敏]"
_TABLE_REF = re.compile(
    r"(?<![a-z0-9_.])[a-z_][a-z0-9_]*\.[a-z_][a-z0-9_]*\.[a-z_][a-z0-9_]*(?![a-z0-9_.])"
)
_NON_ALNUM = re.compile(r"[\W_]+")
_PHONE = re.compile(r"\+?(?:\d[ -]?){6,}\d[xX]?")
_CONTACT = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}|" + _PHONE.pattern)
_SECRET = re.compile(
    r"(?i)sda_sa_|bearer|authorization|cookie|passwd|password|pwd|token|secret|credential|"
    r"(?:api|access|private|client|dev|pull)[_ -]?key|"
    r"(?<![a-z0-9])(?:sk|ghp|ak)[_-]|akia[A-Z0-9]{16}|密钥|秘钥|口令|密码|凭证|凭据|验证码"
)
_HOST = re.compile(r"(?i)[a-z0-9一-龥-]+\.(?:[a-z]{2,}|中国)")
_UNSAFE = re.compile(
    r"(?i)附件|上传文件|下载链接|工作目录|attachment|data:|file:|"
    r"https?:|www\.|"
    r"\.(?:csv|png|md|txt|xlsx?|zip|parquet|pdf|json|jpe?g|docx?|pptx?|tsv|yaml)|"
    r"(?:\d+\.){3}\d+|[\\/@`|={}\[\]<>]|[a-z0-9_-]{24,}|"
    r"(?<![a-z])(?:select|insert|update|delete|drop|create|merge|truncate)(?![a-z])|"
    r"姓名|工号|证件号|身份证|住址|收货地址|联系人|银行卡号|护照号|微信号|"
    r"收件人|持卡人|收货人|委托人|结果行|明细行|"
    r"(?:name|user[_ -]?id|account|address|phone|email)\s*:|"
    r"\d{2,}_\d{2,}_\d{2,}|"
    r"(?:会员|订单|客户|员工|用户)(?:编号|号|ID)\s*[:为是]?\s*[a-z0-9]|"
    r"(?:账号|帐号|手机号|电话|邮箱|地址|客户|用户|员工|乘客)\s*[:为是]|"
    r"(?:^|查询|查|关于|给|看|员工|客户|用户|乘客)\s*[张王李赵陈刘孙周吴黄林徐杨]"
    r"[一-龥]{1,2}(?:的|先生|女士|[,，:]|$)"
)


def _unsafe() -> AppError:
    return AppError.invalid("TICKET_UNSAFE", "该内容无法安全收录为工单")


def _mask_contacts(value: str) -> str:
    # Without @ the email alternative can only backtrack through every identifier prefix.
    return (_CONTACT if "@" in value else _PHONE).sub(_MASK, value)


def _redact(text: str, limit: int) -> str:
    if not isinstance(text, str) or not text.isprintable() or not 0 < len(text.strip()) <= limit:
        raise _unsafe()
    original = text.strip()
    normalized = unicodedata.normalize("NFKC", original)
    if (
        _SECRET.search(normalized)
        or scan_sensitive_content([ParsedLine(1, normalized, "ticket")])
        or normalized.count(":") >= 2
        or (
            normalized.count(",") >= 2
            and ("?" not in normalized or re.search(r",\s*\d", normalized))
        )
    ):
        raise _unsafe()
    masked = _mask_contacts(normalized)
    check = masked.replace(_MASK, "")
    if (
        not re.search(r"[一-龥a-zA-Z]", check)
        or _UNSAFE.search(check)
        or _HOST.search(check)
        or len(masked) > limit
    ):
        raise _unsafe()
    return original if masked == normalized else masked


def question(text: str) -> str:
    return _redact(text, 512)


def label(text: str) -> str:
    return _redact(text, 160)


def _mask_sql_node(node):
    if isinstance(node, (exp.Literal, exp.Boolean, exp.Null)):
        return exp.Placeholder()
    if isinstance(node, exp.Identifier):
        name = node.name
        # Identifiers cannot be treated as literal values: aliases can recur in
        # joins, grouping, subqueries and CTE references. Deny suspicious names.
        if (
            not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]{0,127}", name)
            or _SECRET.search(name)
            or re.search(
                r"(?i)\d{6,}|\d{2,}_\d{2,}_\d{2,}|[a-z0-9]{20,}|"
                r"(?:^|_)(?:email|phone|mobile|idcard)(?:_|$)",
                name,
            )
        ):
            raise _unsafe()
    return node


def sql(text: str, dialect: str) -> str:
    """Mask literals in an S09-validated plan. Placeholders are display-only, never executable."""
    try:
        tree = parse_readonly(text, dialect)
        redacted = tree.transform(_mask_sql_node)
        return "【仅展示】" + redacted.sql(dialect=dialect.lower(), comments=False)
    except (SqlglotError, ValueError, TypeError, RecursionError, OverflowError):
        raise _unsafe() from None


def variant_key(text: str) -> str:
    """Align source questions with masked examples before candidate selection."""
    value = unicodedata.normalize("NFKC", text).casefold()
    value = _mask_contacts(value)
    if "." in value:
        value = _TABLE_REF.sub("引用表", value)
    normalized = _NON_ALNUM.sub("", value)
    return sha256(normalized.encode()).hexdigest()
