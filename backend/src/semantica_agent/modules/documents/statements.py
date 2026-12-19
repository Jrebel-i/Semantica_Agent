"""Common S04/S16 guards for statements that cannot be silently discarded."""

import re
import unicodedata

STATEMENT_ROLES = {
    "definition": "primary_def",
    "formula": "formula",
    "exception": "boundary_patch",
    "boundary": "boundary_patch",
    "enum": "enum_dict",
    "filter": "primary_def",
    "process": "context",
    "scenario": "context",
    "reference": "context",
    "skip": "note",
}

_THRESHOLDS = re.compile(r"([<>]=?|[≤≥≠]|!=|==)\s*([+-]?(?:\d+(?:\.\d+)?|\.\d+)%?)")
QUALIFIERS = re.compile(
    r"不(?!同(?:日期|时间|阶段|地点|部门|场景|系统|渠道))(?:计入|含|包括|适用|得|能|再|纳入|允许|参与|计算|超过|低于|高于|是|予)?|"
    r"非(?:测试单|会员|订单)?|无需|排除|除外|禁止|仅限|否|勿|无|未|除|禁|仅|只|但|限|例外|特殊|豁免|"
    r"必须|若|条件|否则|另有|有效|生效|失效|废止|适用|截至|截止|开始|起算|起执行|起实施|自[^。；\n]{1,32}起|"
    r"期间|临时|暂|试行|扣减|纳入|大于|小于|等于|计入|方可|至多|至少|高于|低于|超过|须|免单|"
    r"即日起|日起|周起|月起|季起|季度起|年起|起(?:按|执行|实施|生效|实行|适用|计|算|停|止|改|切换)|"
    r"一旦|倘若|如果|除非|应当|方能|当[^。；\n]{1,64}时|严禁|始终|直到|"
    r"以内|以上|以下|满足|满|每|\d{4}[-年/]\d{1,2}(?:[-月/]\d{1,2})?|"
    r"\b(?:no|not|cannot|never|except\w*|exclud\w*|unless|without|only|if|but|until|before|after|"
    r"since|effective|valid|must|per|subject to)\b|n't\b",
    re.I,
)
CAVEAT = re.compile(
    QUALIFIERS.pattern
    + r"|其他|其它|草案|历史|讨论|变更|更新|定义|公式|口径|枚举|边界|[0-9%％=<>≤≥≠]|"
    r"\b(?:enum|boundary|temporal|discussion|filter|draft|definition|formula)\b",
    re.I,
)
CITATION = re.compile(
    r"见|参照|参考|依据|按照|同上|同下|如上|如下|引用|附表|附件|详述|第.{1,16}[条节章]|《|https?://|\]\(|\b(?:see|refer\w*)\b",
    re.I,
)


def statement_type(item):
    # Pre-contract S04 receipts used the localized definition label.
    value = item.get("statement_type")
    if value is None:
        return ""
    value = str(value).strip()
    return "definition" if value == "定义" else value


def preserves_qualifiers(original, summary):
    folded = summary.casefold()
    return all(signal.casefold() in folded for signal in QUALIFIERS.findall(original)) and set(
        _THRESHOLDS.findall(original)
    ).issubset(_THRESHOLDS.findall(summary))


def restricted(text, *, reference=False, process=False):
    text = unicodedata.normalize("NFKC", text).strip()
    if process:
        text = re.sub(r"^\s*\d+[.)、]\s+", "", text, flags=re.M)
    return not text or bool(CAVEAT.search(text)) or (not reference and bool(CITATION.search(text)))


def statement_key(item):
    return (
        str(item.get("start_line")),
        str(item.get("end_line")),
        item["normalized_term"].strip(),
        str(item.get("section_id")),
        str(item.get("start_offset")),
        str(item.get("end_offset")),
        " ".join(item["summary_claim"].split()),
        str(item.get("business_domain") or "").strip(),
        str(item.get("applicable_scope") or "").strip(),
        str(item.get("effective_from") or "").strip(),
        str(item.get("effective_to") or "").strip(),
    )
