"""Canonicalize model response shapes without changing the stored receipts."""

import json
from typing import Any

Record = dict[str, Any]
ANCHOR = {"section_id", "start_line", "end_line"}


def direct_anchor(item: Record) -> Record:
    if "direct" not in item:
        return item
    nested = item["direct"]
    if isinstance(nested, bool):
        return item
    if not isinstance(nested, dict) or nested.keys() != ANCHOR or ANCHOR.intersection(item):
        # Never choose between different claims about the same evidence.
        return dict(item, section_id=None)
    return {k: v for k, v in item.items() if k != "direct"} | nested


def feedback(items: list, *, pending: bool = False) -> list[Record]:
    """Only collapse identical records. Never infer a location from free text."""
    out = []
    seen = set()
    field = "reason" if pending else "message"
    for value in items:
        entry = dict(value) if isinstance(value, dict) else {"detail": value}
        if not isinstance(entry.get(field), str) or not entry[field].strip():
            parts = [
                entry.get(k) for k in ("issue", "detail", "diff", "description", "note", "item")
            ]
            entry[field] = " · ".join(
                dict.fromkeys(p for p in parts if isinstance(p, str) and p.strip())
            ) or json.dumps(entry, ensure_ascii=False, sort_keys=True)
        if not pending and not entry.get("code"):
            entry["code"] = "MODEL_REVIEW"
        key = json.dumps(entry, sort_keys=True, ensure_ascii=False)
        if key not in seen:
            out.append(entry)
            seen.add(key)
    return out


# Bound into the frozen plan. The verifier still receives the unmodified source.
GUIDANCE = (
    "\n"
    "核对的是原文支持哪些事实。完整保留公式、符号、粒度、排除项、例外和真正冲突。\n"
    '每项定位字段平铺，例如 {"section_id":"sec_1","start_l'
    'ine":1,"end_line":2}，严禁 direct 或 anchor 嵌套'
    "。\n"
    "生成的 mentions 和 verified_mentions 按相同术语与行号一"
    "一对应，核验需独立逐条核对原文。\n"
    "仅将有原文依据的业务定义归为 DEFINITIONAL。以下规则同时适用于提取和核验"
    "。\n"
    "1. 标题、来源看板、查询次数、指纹、生成时间、自动解析和归一化风险声明、负责人及评"
    "审流程元数据保留在原文即可，若提取用 SKIP_DISTILL。元数据不完整不等于规"
    "则缺失，严禁将评审中内容升为正式定义。\n"
    "2. 多个筛选组合、可选维度、消歧顺序、时间筛选示例 <time> 作为 SCENA"
    "RIO_CONTEXT，保留时间字段、比较符、动态参数与适用条件。不得替用户选择变体"
    "、补值或把推断字段确认为物理映射。\n"
    "3. 变体概览表的省略式和 variant_NNN.md 链接是导航，只提取变体关系"
    "与选择规则。不要展开省略号或从概览构造 SQL。独立详情中的公式缺失仍须报告。\n"
    "4. 仅实际随时间变更或讨论中的规则用 DISCUSSION_OR_TEMPORAL"
    "。明确给出的日期和适用范围写入 effective_from、applicable_"
    "scope，不推测。\n"
    "5. 未解决的冲突 (conflicts)、缺失影响结果的条件、真实歧义和遗漏必须逐"
    "条报告，不能因上述分类省略。pending_verification_items 使"
    "用带 reason 和定位字段的对象。verification_diffs 使用带 "
    "message 和定位字段的对象。不要重复列出已满足的检查、导航元数据或正常的动态取"
    "值。无问题返回空列表。\n"
)


def canonical_mention(item: Any) -> Any:
    if not isinstance(item, dict) or "term" not in item:
        return item
    result = item.copy()
    term = result.pop("term")
    if "normalized_term" in result and result["normalized_term"] != term:
        result["normalized_term"] = None
    else:
        result["normalized_term"] = term
    return result


EXAMPLES = {
    "generate": (
        "\n严格输出如下 JSON 结构（数组可为空），替换示例值。每条 menti"
        "on 必须独立写全 normalized_term、summary_cla"
        "im、triage_category 以及三个定位字段，不能用 term、"
        "summary、category 替代，不用索引引用 candidates"
        '。\n{"candidates":[{"term":"术语","summar'
        'y":"陈述","section_id":"sec_1","start_l'
        'ine":1,"end_line":1}],"mentions":[{"n'
        'ormalized_term":"术语","summary_claim":'
        '"完整陈述","triage_category":"DEFINITIONA'
        'L","section_id":"sec_1","start_line":'
        '1,"end_line":1}],"pending_verificatio'
        'n_items":[]}'
    ),
    "verify": (
        "\n严格返回 JSON。verified_mentions 每条必须独立写全"
        " normalized_term、summary_claim、triage"
        "_category、section_id、start_line、end_l"
        "ine。status 只能为 ok 或 warning。不要把正常证据和一"
        '致性说明写入差异。完整示例（数组可为空，按实际内容替换）\n{"status'
        '":"ok","verified_mentions":[{"normali'
        'zed_term":"术语","summary_claim":"完整陈述"'
        ',"triage_category":"DEFINITIONAL","se'
        'ction_id":"sec_1","start_line":1,"end'
        '_line":1}],"verification_diffs":[],"p'
        'ending_verification_items":[],"covere'
        'd_ranges":[{"start_line":1,"end_line"'
        ':1,"start_offset":null,"end_offset":n'
        'ull}],"boundary_status":"ok"}'
    ),
}
