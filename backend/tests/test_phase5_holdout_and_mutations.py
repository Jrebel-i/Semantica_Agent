"""Phase 5. Frozen synthetic evidence and local model replies, real semantic gates."""

import json
import re
from collections import Counter
from dataclasses import asdict, dataclass
from hashlib import sha256
from itertools import pairwise, permutations
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session
from stage2_wire_fixtures import WireGateway, source_text
from test_document_snapshots import ZONE, confirm, stage
from test_document_snapshots import kb as kb
from test_evidence_sources import scope
from test_semantic_pipeline import reply
from test_semantic_reduce import claim
from test_stage1_semantic_v2 import BUDGET, MODELS, compact_extract, fixture_spans, second
from test_stage1_semantic_v2 import env as env

from semantica_agent.modules.distillation import semantic_pipeline, semantic_verify
from semantica_agent.modules.distillation.evidence_identity import semantic_fingerprint
from semantica_agent.modules.distillation.evidence_ledger import Evidence, discover
from semantica_agent.modules.distillation.semantic_reduce import reduce_rules_v2
from semantica_agent.modules.documents.models import (
    ZoneAConceptMention,
    ZoneADocument,
    ZoneADocumentVersion,
    ZoneAMigrationTask,
)
from semantica_agent.modules.documents.parser import PARSER_VERSION, parse_document_bytes
from semantica_agent.modules.documents.semantic_extraction import Stage1ExtractResponse
from semantica_agent.modules.documents.semantic_migration import (
    prepare_plan,
    run_stage1_semantic_v3,
)
from semantica_agent.modules.documents.semantic_spans import group_spans
from semantica_agent.modules.documents.snapshots import candidate_bytes
from semantica_agent.modules.operations.model_policy import ModelSpec, ResolvedModelPolicy
from semantica_agent.modules.operations.models import PlatformModelConfig
from semantica_agent.semantic_audit.grounding import validate_public_content


@dataclass(frozen=True)
class Fact:
    quote: str
    summary: str
    route: str = "definition"
    conditions: tuple[str, ...] = ()
    exceptions: tuple[str, ...] = ()
    interval: tuple[str, str] | None = None
    kind: str = ""


@dataclass(frozen=True)
class Doc:
    layout: str
    term: str
    markdown: str
    facts: tuple[Fact, ...]


# Each row describes a different business decision, including its own exclusions.
CASES = (
    (
        "实收额",
        "付款额减去退款额",
        "仅限已结账订单",
        "排除测试单",
        "元",
        "Closing the till? 用付款额减去退款额。",
    ),
    (
        "备货量",
        "预售量加上安全库存",
        "仅限常温商品",
        "排除赠品",
        "件",
        "Stock planning 从预售量加上安全库存开始。",
    ),
    (
        "配送时长",
        "签收时间减去出库时间",
        "仅限同城配送",
        "排除改约件",
        "分钟",
        "签收时间减去出库时间就是 delivery time。",
    ),
    (
        "回访率",
        "回访人数除以到店人数",
        "仅限预约访客",
        "排除员工",
        "百分点",
        "For follow-up, 先算回访人数除以到店人数。",
    ),
    (
        "包材费",
        "箱数乘以单箱成本",
        "仅限大件包裹",
        "排除周转箱",
        "元",
        "包装预算怎么算？箱数乘以单箱成本，按 batch 核对。",
    ),
    (
        "可售座位",
        "总座位减去锁定座位",
        "仅限公开场次",
        "排除维修区",
        "席",
        "Box office 提醒，余票按总座位减去锁定座位。",
    ),
    (
        "应付工时",
        "打卡时长减去休息时长",
        "仅限夜班",
        "排除培训",
        "小时",
        "夜间 payroll 沿用打卡时长减去休息时长。",
    ),
    (
        "清仓折让",
        "原价减去成交价",
        "仅限尾货",
        "排除样品",
        "元",
        "原价减去成交价，记作 markdown allowance。",
    ),
    (
        "补发件数",
        "破损件加上缺件",
        "仅限已签收包裹",
        "排除拒收件",
        "件",
        "补寄清单里的 replacement count 取破损件加上缺件。",
    ),
    (
        "续订率",
        "续订人数除以到期人数",
        "仅限年度订阅",
        "排除试用期",
        "百分点",
        "Renewals 看续订人数除以到期人数，按月回看。",
    ),
    (
        "仓储费",
        "占用天数乘以日租",
        "仅限冷库",
        "排除检修日",
        "元",
        "Cold storage 按占用天数乘以日租计费。",
    ),
    (
        "可用积分",
        "累计积分减去已兑积分",
        "仅限正式会员",
        "排除冻结积分",
        "分",
        "兑换页面展示累计积分减去已兑积分，单位 points。",
    ),
    (
        "场均销量",
        "销量除以场次",
        "仅限直播场次",
        "排除彩排",
        "件",
        "复盘时先看 units per show，即销量除以场次。",
    ),
    (
        "净重",
        "毛重减去皮重",
        "仅限散装货物",
        "排除托盘",
        "千克",
        "Weighing note，毛重减去皮重才是入账重量。",
    ),
    (
        "结余课时",
        "购入课时减去已上课时",
        "仅限付费课程",
        "排除试听课",
        "课时",
        "购入课时减去已上课时，供 tutor 排课。",
    ),
    (
        "服务费",
        "成交额乘以费率",
        "仅限线上交易",
        "排除撤单",
        "元",
        "渠道对账时，fee 取成交额乘以费率。",
    ),
    (
        "售后量",
        "换货单加上退货单",
        "仅限已受理申请",
        "排除重复申请",
        "单",
        "Support 每日汇总换货单加上退货单。",
    ),
    (
        "到货率",
        "到货箱数除以发货箱数",
        "仅限整车运输",
        "排除中转箱",
        "百分点",
        "到货箱数除以发货箱数用于 inbound review。",
    ),
    (
        "结算里程",
        "终点读数减去起点读数",
        "仅限载客行程",
        "排除调度距离",
        "公里",
        "里程核销用终点读数减去起点读数，trip 结束后登记。",
    ),
    (
        "领料成本",
        "领料量乘以批次单价",
        "仅限生产领料",
        "排除退料",
        "元",
        "Cost sheet 以领料量乘以批次单价为准。",
    ),
)

WORKFLOW = (
    ("process", "打开交班簿，登记收银员。\n交给值班经理签字。"),
    ("scenario", "晨会看板展示备货量。"),
    ("reference", "参阅《骑手交接手册》。"),
    ("skip", "*排版示意*"),
    ("process", "- 折叠纸箱\n  - 封口\n  - 贴运输标签"),
    ("scenario", "票务周会围绕可售座位展开。"),
    ("reference", "See the shift handbook."),
    ("skip", "**目录页眉**"),
    ("process", "1. 拆包拍照\n2. 上传照片\n3. 关闭工单"),
    ("scenario", "续订率出现在留存复盘页。"),
    ("reference", "冷库图例见附录。"),
    ("skip", "**编辑留白**"),
    ("process", "开播 → 演示商品 → 收播归档"),
    ("scenario", "入库验收页展示净重。"),
    ("reference", "《课务指南》附有排课样例。"),
    ("skip", "_校样尾注_"),
    ("process", "Receive the parcel.\nLog the return.\nSend a receipt."),
    ("scenario", "到货率用于车队例会。"),
    ("reference", "里程表样张参见司机手册。"),
    ("skip", "— 分隔页 —"),
)


def table(header, rows, i):
    edge = "|" if i % 3 else ""
    sep = (" | ", "|", "  |  ")[i % 3]

    def line(cells):
        return edge + sep.join(cells) + edge

    return "\n".join(
        map(
            line,
            [header, [(":---", "---:", ":---:")[(j + i) % 3] for j in range(len(header))], *rows],
        )
    )


def documents():
    for i, (term, calc, cond, exc, unit, prose) in enumerate(CASES):

        def doc(layout, text, *facts, term=term):
            return Doc(layout, term, text, facts)

        rule = Fact(calc, calc, "formula")
        scope = Fact(cond, cond, "filter", (cond,))
        exclusion = Fact(exc, exc, "exception", exceptions=(exc,))
        paragraphs = [prose, cond + "。", exc + "。"]
        paragraphs = paragraphs[i % 3 :] + paragraphs[: i % 3]
        text = ("\n\n", " ", "\n", "\n\n  ")[i % 4].join(paragraphs)
        yield doc("prose", text, rule, scope, exclusion)

        fields = [("指标", f"{term}（{unit}）"), ("算法", calc), ("适用", cond), ("例外", exc)]
        fields = fields[i % 4 :] + fields[: i % 4]
        if i % 2:
            header, values = zip(*fields, strict=True)
            card = table(header, [values], i)
        else:
            card = table(("属性", "业务说明"), fields, i)
        yield doc(
            "card", card, Fact(calc, f"{term}按{calc}，单位为{unit}", "formula", (cond,), (exc,))
        )

        threshold = f"{i * 3 + 2}.{i % 10}5 {unit}"
        bound = ("不低于", "不超过", "至少", "至多")[i % 4]
        phrase = f"{term}{bound} {threshold}"
        narrative = (
            f"{prose} 若{phrase}，交由专员复核。",
            f"当{phrase}时转交复核。{prose}",
            f"复核条件为 **{phrase}**。\n{prose}",
            f"{prose}（复核门槛为{phrase}）",
            f"> {prose}\n> {phrase}时请复核。",
        )[i % 5]
        yield doc(
            "inline",
            narrative,
            Fact(calc, calc, "formula"),
            Fact(phrase, phrase + "时复核", "boundary", (phrase,)),
        )

        outer, inner = (("1.", "-"), ("*", "1."), ("1)", "+"), ("-", "*"), ("+", "1)"))[i % 5]
        details = [cond, exc] if i % 2 else [exc, cond]
        nested = f"{outer} {term}按{calc}\n    {inner} {details[0]}"
        nested += f"，但{details[1]}" if i % 3 == 0 else f"\n    {inner} {details[1]}"
        yield doc(
            "nested",
            nested,
            Fact(calc, f"{outer} {calc}", "formula"),
            Fact(cond, f"{inner} {cond}", "filter", (cond,)),
            Fact(exc, f"{inner} {exc}", "exception", exceptions=(exc,)),
        )

        headings = ("§1 定义", "§2 范围", "§3 登记", "§4 优先例外")
        action = ("经办人填报，主管复核。", "结账后归档。", "交接时附上明细。", "登记人签字留存。")[
            i % 4
        ]
        definition = f"{term}指{calc}"
        override = f"本条优先于§1，{exc}"
        bodies = [definition + "。", cond, action, override + "。"]
        sections = [
            f"{'#' * (1 + (i + j) % 3)} {h}{'·' * 130}\n{b}"
            for j, (h, b) in enumerate(zip(headings, bodies, strict=True))
        ]
        yield doc(
            "override",
            "\n\n".join(sections),
            *(Fact(h, h, "reference") for h in headings),
            Fact(definition, definition, kind="FORMULA"),
            scope,
            Fact(action, action, "process"),
            Fact(override, override, "exception", exceptions=(exc,)),
        )

        aggregate, meaning = [
            ("SUM", "合计"),
            ("AVG", "均值"),
            ("MAX", "最大值"),
            ("MIN", "最小值"),
        ][i % 4]
        expr = f"{aggregate}(metric_value)"
        query = (
            f"SELECT {expr}\nFROM retail_sales",
            f"READ retail_sales\nRETURN {expr}",
            f"SELECT\n  {expr} AS result\nFROM retail_sales",
            f"FROM retail_sales\nCOMPUTE {expr}",
            f"SELECT {expr} FROM retail_sales",
        )[i % 5]
        fence = "```" if i % 3 else "~~~"
        language = "pseudo-sql" if i % 5 in (1, 3) else "sql"
        block = f"{fence}{language}\n{query}\n{fence}"
        intro = f"{term}按{calc}。{cond}，{exc}。"
        sql = "\n\n".join([intro, block] if i % 2 else [block, intro])
        yield doc("fences", sql, rule, scope, exclusion, Fact(expr, term + meaning, "formula"))

        year = 2020 + i % 6
        periods = [(f"{year}-01-01", f"{year}-06-30"), (f"{year}-07-01", f"{year}-12-31")]
        if i % 3 == 0:
            periods.append((f"{year + 1}-01-01", f"{year + 1}-03-31"))
        rows, facts = [], []
        for j, (start, end) in enumerate(periods):
            dates = (" to ", " 至 ", " through ", " — ")[i % 4].join((start, end))
            cap = f"{term}不超过 {10 + i + j * 5} {unit}"
            rows.append([dates, cap] if i % 2 else [cap, dates])
            facts.append(Fact(dates, cap, "boundary", (cap,), interval=(start, end), kind="PERIOD"))
        header = ("生效期间", "复核上限") if i % 2 else ("复核上限", "生效期间")
        yield doc("periods", table(header, rows, i), *facts)

        code = ("FIN-REV-001", "FIN-ORDER-FEE-001", "UTF-8", "ISO-8601")[i % 4]
        label = (term + "收入类", term + "费用类", "文本编码", "日期格式")[i % 4]
        pairs = [(code, label), (f"OPS-METRIC-{i + 1:03}", term)]
        dictionary = (
            table(("代码", "分类"), pairs, i)
            if i % 5 == 0
            else "\n".join(
                ("- `{}` → {}", "{} 表示 {}", "* **{}** · {}", "> {} 对应 {}")[i % 4].format(*p)
                for p in pairs
            )
        )
        yield doc("dictionary", dictionary, *(Fact(k, f"{k} 表示{v}", "enum") for k, v in pairs))

        percent = f"{i + 1}.25%"
        op, words = ((">=", "不低于"), ("<=", "不超过"), ("!=", "不等于"))[i % 3]
        cutoff = f"{op} {percent}"
        membership, public = ("NOT IN", "不属于") if i % 2 else ("IN", "属于")
        values = f"{i + 1}, {i + 3}"
        predicate = f"status {membership} ({values})"
        limits = [f"{term}波动幅度 {cutoff}", predicate]
        if i % 4 >= 2:
            limits.reverse()
        question = ("\n", "；", "\n\n", " AND ", "\n- ")[i % 5].join(limits)
        limit = f"波动幅度{words} {percent}"
        status = f"状态{public} {i + 1} 或 {i + 3}"
        yield doc(
            "filters",
            question,
            Fact(cutoff, limit, "boundary", (limit,)),
            Fact(predicate, status, "filter", (status,)),
        )
        route, workflow = WORKFLOW[i]
        yield doc("workflow", workflow, Fact(workflow, workflow, route))


CORPUS = tuple(documents())
ROLES = ("verifier_1", "verifier_2")
SPECS = tuple(
    ModelSpec(role, name, BUDGET, False, 65536)
    for role, name in zip(("primary", *ROLES), MODELS, strict=True)
)
POLICY = ResolvedModelPolicy(
    "",
    1,
    "",
    SPECS[0],
    SPECS[1:],
    2,
    "semantic_v2",
    sha256(json.dumps(MODELS).encode()).hexdigest(),
)
ADVISORIES = (
    "WORDING_VARIATION",
    "LABEL_VARIATION",
    "EQUIVALENT_DECOMPOSITION",
    "REDUNDANT_STATEMENT",
)
ROUTES = dict(
    definition="primary_def",
    enum="enum_dict",
    formula="formula",
    boundary="boundary_patch",
    exception="boundary_patch",
    filter="primary_def",
    process="context",
    scenario="context",
    reference="context",
    skip="note",
)


def evidence(doc, span):
    return [(f"m{i}", fact) for i, fact in enumerate(doc.facts) if fact.quote in span["text"]]


class Replies:
    """Inventories see only source spans. Never derive obligations from proposed claims."""

    def __init__(self, doc):
        self.doc = doc
        self.cross = set()

    def extract(self, spans):
        mentions, coverage = [], []
        for span in spans:
            anchor = {k: span[k] for k in ("start_line", "end_line", "start_offset", "end_offset")}
            ids = []
            for mid, f in evidence(self.doc, span):
                ids.append(mid)
                role = ROUTES[f.route]
                category = {"context": "SCENARIO_CONTEXT", "note": "SKIP_DISTILL"}.get(
                    role, "DEFINITIONAL"
                )
                dates = {}
                if f.interval:
                    category = "DISCUSSION_OR_TEMPORAL"
                    dates = dict(
                        effective_from=f.interval[0],
                        effective_to=f.interval[1],
                        applicable_scope=self.doc.term,
                    )
                    # Anchor each revision to its own row, even in a shared table span.
                    line = span["start_line"] + next(
                        j for j, text in enumerate(span["text"].splitlines()) if f.quote in text
                    )
                    mention_anchor = dict(anchor, start_line=line, end_line=line)
                else:
                    mention_anchor = anchor
                mentions.append(
                    dict(
                        **mention_anchor,
                        **dates,
                        mention_id=mid,
                        section_id=span["section_id"],
                        normalized_term=self.doc.term,
                        statement_type=f.route,
                        mention_role=role,
                        triage_category=category,
                        summary_claim=f.summary,
                        conditions=list(f.conditions),
                        exceptions=list(f.exceptions),
                    )
                )
            assert ids, span
            coverage.append(
                dict(
                    **anchor, source_id=span["source_id"], disposition="EXTRACTED", mention_ids=ids
                )
            )
        return dict(mentions=mentions, candidates=[], source_coverage=coverage)

    def inventory(self, span, model):
        items = []
        for mid, f in evidence(self.doc, span):
            kind = f.kind or dict(
                enum="CLASSIFICATION", process="FACT", scenario="FACT", skip="FACT"
            ).get(f.route, f.route.upper())
            items.append(
                dict(
                    id=f"{model}:{mid}",
                    kind=kind,
                    source_span=f.quote,
                    polarity="EXCLUDED" if kind == "EXCEPTION" else "REQUIRED",
                )
            )
            if model == MODELS[2]:
                for k, values in [("CONDITION", f.conditions), ("EXCEPTION", f.exceptions)]:
                    for value in values:
                        if value in span["text"] and value != f.quote:
                            items.append(
                                dict(
                                    id=f"{model}:{len(items)}:{mid}",
                                    kind=k,
                                    source_span=value,
                                    polarity="REQUIRED",
                                )
                            )
        return dict(source_id=span["source_id"], obligations=items)

    def call_semantic_stage(self, *, stage, payload, model, **kwargs):
        if stage.startswith("cross_piece_audit"):
            pieces = payload["pieces"]
            if self.doc.layout == "override":
                assert len(pieces) > 1
                assert any(
                    m["type"] == "definition" for s in pieces[0]["sources"] for m in s["claims"]
                )
                assert any(
                    "优先于§1" in m["claim"] and m.get("exceptions")
                    for s in pieces[-1]["sources"]
                    for m in s["claims"]
                )
            self.cross.add(model)
            return dict(verdict="PASS")
        spans = fixture_spans(payload)
        if stage == "repair":
            return dict(
                patches=[
                    dict(source_id=t["source_id"], target_ids=[t["id"]]) for t in payload["targets"]
                ]
            )
        if stage == "extract":
            return compact_extract(self.extract(spans))
        if stage.startswith("inventory"):
            assert set(payload) == {"sources", "context"}
            inventories = []
            for span in spans:
                row = self.inventory(span, model)
                for item in row["obligations"]:
                    item.pop("id")
                    quote = item.pop("source_span")
                    start = span["start_line"] + span["text"][: span["text"].index(quote)].count(
                        "\n"
                    )
                    item["evidence"] = dict(lines=[start, start + quote.count("\n")])
                    if quote != span["text"]:
                        item["value_or_operator"] = quote
                inventories.append(row)
            return dict(inventories=inventories)
        verdicts = []
        for row, span in zip(payload["sources"], spans, strict=True):
            ids = {mid: f"m{i}" for i, (mid, _) in enumerate(evidence(self.doc, span), 1)}
            dispositions = []
            for item, original in zip(
                row["own_inventory"], self.inventory(span, model)["obligations"], strict=True
            ):
                dispositions.append(
                    dict(
                        obligation_id=item["id"],
                        disposition="COVERED",
                        claim_ids=[ids[original["id"].split(":")[-1]]],
                    )
                )
            notes = ADVISORIES[::2] if model == MODELS[1] else ADVISORIES[1::2]
            paraphrase = "Same business limits" if model == MODELS[1] else "业务含义一致"
            verdicts.append(
                dict(
                    source_id=row["id"],
                    verdict="PASS",
                    dispositions=dispositions,
                    defects=[dict(code=c, detail=paraphrase) for c in notes],
                )
            )
        return dict(verdicts=verdicts)


class MemoryCalls:
    def freeze_semantic_v3(self, pieces, primary, verifiers):
        assert primary == MODELS[0] and verifiers.split(",") == list(MODELS[1:])
        self.stages = {}

    def invoke_call(
        self,
        number,
        stage,
        role,
        model,
        digest,
        check,
        call,
        *,
        validate_fn,
        diagnostics,
        sanitize_fn=None,
    ):
        check()
        raw = call(digest)
        validate_fn(sanitize_fn(raw) if sanitize_fn else raw)

    def mark_batch_stage(self, number, stage):
        self.stages[number] = stage


def plan(doc, project="knowledge_only", *, legacy=False):
    raw = doc.markdown.encode()
    parsed = parse_document_bytes(
        filename="holdout.md", raw_bytes=raw, max_upload_bytes=65536, max_uncompressed_bytes=65536
    )
    lines = [asdict(r) for r in parsed.lines]
    sections = [asdict(s) for s in parsed.sections]
    settings = SimpleNamespace(zone_a_max_batch_bytes=1024 if doc.layout == "override" else None)
    digest = sha256(raw).hexdigest()
    pieces, signature = prepare_plan(
        settings,
        POLICY,
        lines,
        sections,
        PARSER_VERSION,
        digest,
        project,
        legacy_replacement=legacy,
    )
    return pieces, signature, lines, sections, parsed.parser_warnings


def execute(doc, replies=None):
    prepared = plan(doc)
    pieces, _, lines, _, warnings = prepared
    calls = MemoryCalls()
    replies = replies or Replies(doc)
    generated, audit, _, _, _ = run_stage1_semantic_v3(
        calls, replies, POLICY, pieces, "knowledge_only", lines, warnings, version_id="fixture"
    )
    return prepared, generated, audit, calls.stages, replies.cross


def digest(data, *, ascii_only=False):
    return sha256(
        json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=ascii_only).encode()
    ).hexdigest()


def projection(full):
    # Claim hashes use escaped JSON. Receipt hashes use canonical UTF-8 instead.
    fields = (
        "section_id",
        "start_line",
        "end_line",
        "start_offset",
        "end_offset",
        "normalized_term",
        "triage_category",
        "summary_claim",
    )
    result = {k: v for k, v in full.items() if k not in ("mention_id", "conditions", "exceptions")}
    result.update(
        source_authority=None, claim_sha256=digest({k: full[k] for k in fields}, ascii_only=True)
    )
    return result


def assert_receipt(doc, audit, spans=None):
    assert audit["final_status"] == "migrating", audit["verification_diffs"]
    assert not audit["verification_diffs"] and not audit["pending_verification_items"]
    receipt = audit["semantic_audit"]
    assert receipt["protocol"] == "stage1-semantic-v3" and receipt["quorum_required"] == 2
    assert not receipt["repair_attempted"] and not receipt["defects_by_source"]
    assert set(receipt["verifier_verdicts"]) == set(ROLES)
    if spans is None:
        spans = [s for n, p in enumerate(plan(doc)[0], 1) for s in group_spans(p, n)]
    assert [c["source_id"] for c in receipt["source_coverage"]] == [s.source_id for s in spans]
    sources = {s.source_id for s in spans}
    oracle = Replies(doc)
    for verifier in POLICY.verifiers:
        votes = receipt["verifier_verdicts"][verifier.role]
        assert all(v["verdict"] == "PASS" for v in votes.values())
        assert {v["source_id"] for v in votes.values() if v["dispositions"]} == sources
        for span in spans:
            vote = votes[span.source_id]
            assert vote["source_id"] == span.source_id
            obligations = oracle.inventory(span.wire(), verifier.model)["obligations"]
            links = vote["dispositions"]
            assert obligations and all(d["disposition"] == "COVERED" for d in links)
            coverage = next(
                r for r in receipt["source_coverage"] if r["source_id"] == span.source_id
            )
            mids = dict(
                zip(
                    (mid for mid, _ in evidence(doc, span.wire())),
                    coverage["mention_ids"],
                    strict=True,
                )
            )
            assert len({d["obligation_id"] for d in links}) == len(obligations)
            assert [d["claim_ids"] for d in links] == [
                [mids[item["id"].split(":")[-1]]] for item in obligations
            ]
    notes = receipt["advisory_notes"]
    assert all(n["severity"] == "ADVISORY" and n["quote"] is None for n in notes)
    assert Counter((n["source_id"], n["code"]) for n in notes) == Counter(
        (s, c) for s in sources for c in ADVISORIES
    )
    mentions = receipt["mentions_full"]
    assert len(mentions) == len(doc.facts)
    assert len({m["mention_id"] for m in mentions}) == len(doc.facts)
    ordered = [f for span in spans for _, f in evidence(doc, span.wire())]
    for m, fact in zip(mentions, ordered, strict=True):
        assert m["summary_claim"] == fact.summary and m["normalized_term"] == doc.term
        assert (m["statement_type"], m["mention_role"]) == (fact.route, ROUTES[fact.route])
        assert m["conditions"] == list(fact.conditions) and m["exceptions"] == list(fact.exceptions)
        assert (m["effective_from"], m["effective_to"]) == (fact.interval or (None, None))
        if fact.interval:
            assert m["start_line"] == m["end_line"]
            assert fact.summary in doc.markdown.splitlines()[m["start_line"] - 1]
        assert fact.quote in "\n".join(
            doc.markdown.splitlines()[m["start_line"] - 1 : m["end_line"]]
        )
    assert audit["verified_mentions"] == [projection(m) for m in mentions]
    public = [
        mentions,
        audit["verified_mentions"],
        audit["candidates"],
        audit["business_questions"],
        notes,
    ]
    assert not validate_public_content(
        public, restricted_identifiers=["retail_sales", "metric_value"]
    )
    return receipt


def assert_snapshot(data, audit):
    snapshot = json.loads(data)
    receipt = audit["semantic_audit"]
    assert snapshot["semantic_mentions"] == receipt["mentions_full"]
    assert snapshot["semantic_audit_receipt_sha256"] == digest(receipt)
    assert sha256(data).hexdigest() == digest(snapshot)


def memory_snapshot(doc, prepared, audit):
    # Supply ORM rows in memory for the bulk benchmark. HTTP cases use real sessions.
    _, _, lines, sections, warnings = prepared
    ids = dict(project_id="project", doc_id="doc", version_id="version")
    task = ZoneAMigrationTask(
        **ids,
        task_id="task",
        stage="staged_candidate",
        verification_payload_json=json.dumps(audit),
        completed_stages_json=json.dumps(["generated", "verified"]),
        generate_model=MODELS[0],
        verify_model=",".join(MODELS[1:]),
    )
    version = ZoneADocumentVersion(
        **ids,
        version_number=1,
        content_sha256=sha256(doc.markdown.encode()).hexdigest(),
        parser_version=PARSER_VERSION,
        normalized_text=doc.markdown,
        sections_json=json.dumps(sections),
        lines_json=json.dumps(lines),
        outbound_hints_json="[]",
        parser_warnings_json=json.dumps(warnings),
    )
    rows = []
    for i, item in enumerate(audit["verified_mentions"]):
        fields = item.copy()
        fields["unresolved_terms_json"] = json.dumps(fields.pop("unresolved_terms"))
        rows.append(
            ZoneAConceptMention(**ids, **fields, mention_id=str(i), parser_version=PARSER_VERSION)
        )
    db = SimpleNamespace(
        get=lambda model, key: {ZoneAMigrationTask: task, ZoneADocumentVersion: version}[model],
        scalars=lambda query: rows,
    )
    data = candidate_bytes(db, "project", "task")
    assert_snapshot(data, audit)
    return sha256(data).hexdigest()


def test_holdout_composition():
    assert len(CORPUS) == len({d.markdown for d in CORPUS}) == 200
    assert len({d.layout for d in CORPUS}) == 10
    assert set(Counter(d.layout for d in CORPUS).values()) == {20}
    assert all("#" not in d.markdown for d in CORPUS if d.layout == "prose")
    assert {d.facts[0].route for d in CORPUS if d.layout == "workflow"} == {
        "process",
        "scenario",
        "reference",
        "skip",
    }
    for doc in CORPUS:
        periods = [f.interval for f in doc.facts if f.interval]
        assert all(a <= b for a, b in periods) and all(a[1] < b[0] for a, b in pairwise(periods))


@pytest.mark.parametrize(
    "doc", CORPUS, ids=[f"{d.layout}-{i // 10 + 1:02}" for i, d in enumerate(CORPUS)]
)
def test_holdout(doc):
    prepared, generated, audit, stages, cross = execute(doc)
    rerun, repeated_generated, repeated, repeated_stages, repeated_cross = execute(doc)
    assert prepared == rerun and stages == repeated_stages and cross == repeated_cross
    pieces = prepared[0]
    assert stages == dict.fromkeys(range(1, len(pieces) + 1), "verified")
    if doc.layout == "override":
        assert len(pieces) > 1 and cross == set(MODELS[1:])
    spans = [s for n, p in enumerate(pieces, 1) for s in group_spans(p, n)]
    expected = [(n, t) for n, t in enumerate(doc.markdown.splitlines(), 1) if t.strip()]
    assert [
        (r["line_no"], r["text"]) for s in spans for r in s.lines if r["text"].strip()
    ] == expected
    assert len({s.source_id for s in spans}) == len(spans)
    receipt = assert_receipt(doc, audit, spans)
    assert generated["mentions"] == receipt["mentions_full"]
    assert repeated_generated == generated
    assert repeated == audit
    assert digest(repeated["semantic_audit"]) == digest(receipt)
    assert memory_snapshot(doc, prepared, audit) == memory_snapshot(doc, rerun, repeated)


def test_http_confirm_all_ten_archetypes(env):
    client, settings, _ = env
    assert isinstance(client, TestClient)
    second(client)
    synced = set()
    for doc in CORPUS[:10]:
        settings.zone_a_max_batch_bytes = 1024 if doc.layout == "override" else None
        replies = Replies(doc)
        client.app.state.zone_a_migration_client = replies
        response = client.post(
            ZONE + "/documents",
            files={"files": (doc.layout + ".md", doc.markdown.encode(), "text/markdown")},
        )
        assert response.status_code == 200, response.text
        tid = response.json()["data"]["items"][0]["task_id"]
        run = client.post(f"{ZONE}/migration-tasks/{tid}/run")
        assert run.status_code == 200, run.text
        task = run.json()["data"]
        assert task["stage"] == "staged_candidate", (doc.layout, run.text)
        with Session(client.app.state.engine) as db:
            audit = json.loads(db.get(ZoneAMigrationTask, tid).verification_payload_json)
            data = candidate_bytes(db, task["project_id"], tid)
        assert_receipt(doc, audit)
        assert_snapshot(data, audit)
        assert sha256(data).hexdigest() == task["candidate_manifest_sha256"]
        if doc.layout == "override":
            assert replies.cross == set(MODELS[1:])
        assert confirm(client, settings, task)["status"] == "synced"
        with Session(client.app.state.engine) as db:
            persisted = db.get(ZoneAMigrationTask, tid)
            assert (persisted.status, persisted.stage) == ("synced", "import_confirmed")
            document = db.get(ZoneADocument, persisted.doc_id)
            version = db.get(ZoneADocumentVersion, persisted.version_id)
            assert document.migration_status == version.migration_status == "synced"
            assert document.published_version_id == document.latest_version_id == version.version_id
            assert (
                version.snapshot_sha256
                == persisted.candidate_manifest_sha256
                == sha256(data).hexdigest()
            )
            fields = (
                "normalized_term",
                "statement_type",
                "triage_category",
                "start_line",
                "end_line",
                "summary_claim",
            )
            rows = db.execute(
                select(*(getattr(ZoneAConceptMention, k) for k in fields)).filter_by(
                    version_id=version.version_id
                )
            ).all()
            assert rows and Counter(rows) == Counter(
                tuple(m[k] for k in fields) for m in audit["verified_mentions"]
            )
            assert candidate_bytes(db, task["project_id"], tid) == data
        synced.add(doc.layout)
    assert len(synced) == 10


@pytest.mark.parametrize("mutation", ["missing", "duplicate", "wrong_owner"])
def test_invalid_span_ownership_is_rejected(mutation):
    doc = Doc(
        "paragraphs",
        "实收额",
        "仅限会员\n\n排除退款",
        (Fact("仅限会员", "仅限会员"), Fact("排除退款", "排除退款")),
    )
    pieces, *_ = plan(doc)
    spans = group_spans(pieces[0], 1)
    pieces[0].lines[-1]["section_id"] = "other"
    spans = group_spans(pieces[0], 1)
    response = Stage1ExtractResponse.model_validate(Replies(doc).extract([s.wire() for s in spans]))
    response.validate_sources(spans)
    rows = response.source_coverage
    if mutation == "missing":
        rows.pop()
    elif mutation == "duplicate":
        rows.append(rows[0])
    else:
        rows[0].mention_ids, rows[1].mention_ids = rows[1].mention_ids, rows[0].mention_ids
    with pytest.raises(ValueError):
        response.validate_sources(spans)


def single(fact):
    return Doc("mutation", "订单资格", fact.quote, (fact,))


@pytest.mark.parametrize(
    "source,rewrite",
    [
        *permutations((">= 100", "不低于 100", "at least 100.0"), 2),
        *permutations(("<= 50", "不超过 50"), 2),
    ],
)
def test_equivalent_bounds(source, rewrite):
    fact = Fact(source, rewrite, "boundary", kind="BOUNDARY")
    _, _, audit, stages, _ = execute(single(fact))
    assert stages == {1: "verified"} and audit["final_status"] == "migrating"
    assert not audit["verification_diffs"] and not audit["semantic_audit"]["repair_attempted"]
    assert audit["verified_mentions"][0]["summary_claim"] == rewrite


@pytest.mark.parametrize("kind,route", [("DEFINITION", "boundary"), ("BOUNDARY", "definition")])
def test_equivalent_label_keeps_every_restriction(kind, route):
    text = "Only active members qualify. Exclude refunds."
    fact = Fact(
        text,
        "Active members qualify",
        route,
        ("Only active members",),
        ("Exclude refunds",),
        kind=kind,
    )
    doc = single(fact)
    _, _, audit, _, _ = execute(doc)
    assert_receipt(doc, audit)


@pytest.mark.parametrize("code", ["FIN-ORDER-FEE-001", "FIN-REV-001", "UTF-8", "ISO-8601"])
def test_public_business_codes(code):
    assert validate_public_content([code]) == []


DRIFT = "FORMULA_OR_UNIT_DRIFT"
NEGATION = "NEGATION_INVERSION"
OMISSION = "CONDITION_OMISSION"
MISSING = "MISSING_OBLIGATION"
CLASSIFICATION = "CLASSIFICATION_LOSS"


@pytest.mark.parametrize(
    "kind,source,rewrite,route,code",
    [
        ("NEGATION", "Not eligible", "Eligible", "definition", NEGATION),
        ("NEGATION", "不计入退款", "计入退款", "definition", NEGATION),
        ("EXCEPTION", "Orders except refunds", "Orders", "definition", NEGATION),
        ("EXCEPTION", "Exclude refunds", "Include refunds", "definition", NEGATION),
        (
            "CONDITION",
            "Only active customers qualify",
            "Only customers qualify",
            "definition",
            OMISSION,
        ),
        ("CONDITION", "仅限会员享受", "用户享受", "definition", OMISSION),
        ("FILTER", "仅统计有效记录", "仅统计记录", "filter", OMISSION),
        ("BOUNDARY", ">= 100", "> 100", "boundary", DRIFT),
        ("BOUNDARY", "<= 50", "< 50", "boundary", DRIFT),
        ("BOUNDARY", ">= 100 元", ">= 1000 元", "boundary", DRIFT),
        ("UNIT", "5%", "5", "definition", MISSING),
        ("UNIT", "收取 0.25%", "收取 2.5%", "definition", MISSING),
        ("FORMULA", "price × quantity", "price + quantity", "formula", DRIFT),
        ("FORMULA", "revenue - cost", "(cost) - (revenue)", "formula", DRIFT),
        ("FORMULA", "profit / sales", "sales / profit", "formula", DRIFT),
        ("FORMULA", "AVG(price)", "SUM(price)", "formula", DRIFT),
        ("FILTER", "status NOT IN (1, 2)", "status IN (1, 2)", "filter", NEGATION),
        ("FILTER", "status IN (1, 2)", "status NOT IN (1, 2)", "filter", NEGATION),
        ("PERIOD", "2025-01-01 to 2025-06-30", "全年", "definition", "TEMPORAL_DRIFT"),
        ("FORMULA", "price × quantity", "Review orders", "process", CLASSIFICATION),
        ("EXCEPTION", "Exclude refunds", "Layout", "skip", CLASSIFICATION),
        ("FORMULA", "AVG(price)", "Formatting", "skip", CLASSIFICATION),
        ("EXCEPTION", "排除退款", "办理退款", "process", CLASSIFICATION),
    ],
)
def test_two_pass_votes_cannot_mask_corruption(kind, source, rewrite, route, code):
    exceptions = ("other",) if rewrite == "Include refunds" else ()
    doc = single(Fact(source, rewrite, route, exceptions=exceptions, kind=kind))
    _, _, audit, stages, _ = execute(doc)
    assert stages == {1: "verify_warning"} and audit["final_status"] == "verify_warning"
    assert not audit["verified_mentions"]
    receipt = audit["semantic_audit"]
    assert receipt["repair_attempted"]
    for role in ROLES:
        vote = receipt["verifier_verdicts"][role]["p1_s1"]
        assert vote["verdict"] == "PASS" and vote["dispositions"][0]["disposition"] == "COVERED"
    assert code in {d["code"] for d in audit["verification_diffs"]}


@pytest.mark.parametrize(
    "source,claim",
    [
        ("Only active customers qualify", "Customers qualify"),
        ("仅限会员享受", "用户享受"),
        ("仅统计有效记录", "仅统计记录"),
    ],
)
def test_blind_verifier_blocks_omitted_condition_without_literal(source, claim):
    class Blind(Replies):
        def call_semantic_stage(self, *, stage, model, payload, **kwargs):
            data = super().call_semantic_stage(stage=stage, model=model, payload=payload, **kwargs)
            if stage.startswith("inventory"):
                assert "claims" not in payload["sources"][0]
                assert "value_or_operator" not in data["inventories"][0]["obligations"][0]
            if stage.startswith("audit") and model == MODELS[2]:
                data["verdicts"][0].update(
                    verdict="FAIL_BLOCKING",
                    dispositions=[
                        dict(obligation_id="o1", disposition="DISTORTED", claim_ids=["m1"])
                    ],
                )
            return data

    doc = single(Fact(source, claim, kind="CONDITION"))
    _, _, audit, _, _ = execute(doc, Blind(doc))
    assert audit["final_status"] == "verify_warning" and not audit["verified_mentions"]
    assert {d["code"] for d in audit["verification_diffs"]} == {OMISSION}


@pytest.mark.parametrize("source", ["AVG(price)", "仅限会员"])
def test_blind_inventory_blocks_unjustified_skip(source):
    class Skip(Replies):
        def call_semantic_stage(self, *, stage, **kwargs):
            data = super().call_semantic_stage(stage=stage, **kwargs)
            if stage.startswith("audit"):
                data["verdicts"][0].update(
                    verdict="FAIL_BLOCKING",
                    dispositions=[dict(obligation_id="o1", disposition="MISSING")],
                )
            return data

        def extract(self, spans):
            data = super().extract(spans)
            data["mentions"].clear()
            data["source_coverage"][0].update(
                mention_ids=[], disposition="SKIPPED_NON_SEMANTIC", skip_reason="formatting"
            )
            return data

    doc = single(Fact(source, "Layout", "skip"))
    _, _, audit, _, _ = execute(doc, Skip(doc))
    assert audit["final_status"] == "verify_warning" and not audit["verified_mentions"]
    assert {d["code"] for d in audit["verification_diffs"]} == {MISSING}


def test_stage1_all_required():
    class Dissent(Replies):
        def call_semantic_stage(self, *, stage, model, **kwargs):
            data = super().call_semantic_stage(stage=stage, model=model, **kwargs)
            if stage.startswith("audit") and model == MODELS[2]:
                data["verdicts"][0].update(verdict="FAIL_BLOCKING", defects=[])
            return data

    doc = single(Fact("Paid orders", "Paid orders"))
    _, _, audit, _, _ = execute(doc, Dissent(doc))
    votes = audit["semantic_audit"]["verifier_verdicts"]
    assert [votes[r]["p1_s1"]["verdict"] for r in ROLES] == ["PASS", "FAIL_BLOCKING"]
    assert audit["final_status"] == "verify_warning" and not audit["verified_mentions"]
    assert not audit["semantic_audit"]["repair_attempted"]


SCIENTIFIC_ONLY = ("= 10e3", "= 10E+3", "= 10.5e-2")


@pytest.mark.parametrize("protocol", ["obligation-patch-v1", "replacement-v1"])
@pytest.mark.parametrize(
    "project,first,second_line,field,value",
    [
        ("warehouse", "gross_sales_amount", "net", "proposed_column", "sales_amount"),
        ("warehouse", "retail_sales_archive", "net", "proposed_table_ref", "retail_sales"),
        ("warehouse", "gross", "sales_amount", "proposed_column", "sales_amount"),
        ("warehouse", "gross", "= 10", "proposed_predicate", "= 10"),
        *(
            ("warehouse", expr, "net", "proposed_predicate", "= 10")
            for expr in (">= 10", "= 10.5", *SCIENTIFIC_ONLY, "= 10e3 and 25")
        ),
        ("knowledge_only", "sales_amount", "net", "proposed_column", "sales_amount"),
        ("knowledge_only", "retail_sales", "net", "proposed_table_ref", "retail_sales"),
        ("knowledge_only", "= 10", "net", "proposed_predicate", "= 10"),
    ],
)
def test_block_mapping_and_question_without_echo(
    project, first, second_line, field, value, protocol
):
    class Smuggle(Replies):
        def extract(self, spans):
            data = super().extract(spans)
            data["candidates"] = [
                dict(
                    candidate_id="c",
                    section_id=spans[0]["section_id"],
                    start_line=1,
                    end_line=1,
                    term="销售额",
                    summary="确认收款",
                    **{field: value},
                )
            ]
            data["business_questions"] = [
                dict(
                    question_id="q",
                    category="definition",
                    question="采用哪种口径？",
                    impact=f"核对 {value}",
                    left_line=1,
                    left_quote="Gross",
                    right_line=3,
                    right_quote="Net",
                )
            ]
            return data

    doc = Doc(
        "mapping",
        "销售额",
        f"Gross {first}\n\nNet {second_line}",
        (Fact("Gross", "毛额"), Fact("Net", "净额")),
    )
    legacy = protocol == "replacement-v1"
    calls = MemoryCalls()
    calls.repair_protocol = protocol
    pieces, _, lines, _, warnings = plan(doc, project, legacy=legacy)
    generated, audit, *_ = run_stage1_semantic_v3(
        calls, Smuggle(doc), POLICY, pieces, project, lines, warnings, version_id="fixture"
    )
    assert audit["final_status"] == "verify_warning"
    expected = ["FABRICATED_MAPPING_BLOCKED"] * 2
    # S04 Wave C (40b171e, cbacdd8) excludes scientific notation from numeric facts.
    # The frozen replacement protocol still counts its digits. Both reject the partial predicate.
    if field == "proposed_predicate" and (legacy or first not in SCIENTIFIC_ONLY):
        expected.append(MISSING)
    assert [d["code"] for d in audit["verification_diffs"]] == expected
    assert not audit["business_questions"] and not generated["business_questions"]
    (candidate,) = audit["candidates"]
    assert candidate["physical_mapping_blocked"] and not any(
        k.startswith("proposed_") for k in candidate
    )
    assert value.casefold() not in json.dumps([generated, audit], ensure_ascii=False).casefold()


@dataclass(frozen=True)
class Stage2Case:
    source: str
    rewrite: str
    kind: str
    error: str = ""
    repaired: str = ""


EQUIVALENT = (
    Stage2Case(">= 100", "不低于 100", "CONDITION"),
    Stage2Case("<= 50", "不超过 50", "CONDITION"),
    Stage2Case("排除退款", "退款除外", "EXCEPTION"),
)
MUTATIONS = (
    Stage2Case(">= 100", "> 100", "FORMULA", DRIFT),
    Stage2Case("<= 50", "< 50", "FORMULA", DRIFT),
    Stage2Case(">= 2.50%", ">= 2.50", "FORMULA", DRIFT),
    Stage2Case("AVG(price)", "SUM(price)", "FORMULA", DRIFT),
    Stage2Case("status NOT IN (1, 2)", "status IN (1, 2)", "FORMULA", NEGATION),
    Stage2Case("2025-01-01 to 2025-06-30", "全年", "PERIOD", "TEMPORAL_DRIFT"),
    Stage2Case("仅限会员", "仅限访客", "CONDITION", OMISSION),
    Stage2Case("排除退款", "排除样品", "EXCEPTION", "EXCEPTION_OMISSION"),
    Stage2Case("仅限预售", "仅限预售", "CONDITION", MISSING),
    Stage2Case("仅限现货", "仅限现货", "CONDITION", "FAIL_BLOCKING"),
)
PHYSICAL = Stage2Case("SUM(SampleAmount)", "SUM(SampleAmount)", "FORMULA")
CROSS_BATCH = (
    Stage2Case("仅限订单金额", "仅限订单金额 SampleAmount", "CONDITION", "PHYSICAL_LEAK"),
    PHYSICAL,
)
REPAIR = Stage2Case("仅限会员", "仅限访客", "CONDITION", OMISSION, "仅限会员")


class Stage2Gateway(WireGateway):
    def __init__(self, cases, verifiers, unsafe=None):
        self.cases = {c.source: c for c in cases}
        self.verifiers = verifiers
        self.unsafe = unsafe
        self.calls = []
        self.latest_rules = {}

    def respond(self, *, request, model, **kwargs):
        system, user = json.loads(request)["messages"]
        payload = json.loads(user["content"])
        # Identify the stage from the supplied data independently of the instructions.
        extract, inventory, audit, repair, relation = semantic_verify.PROMPTS
        if "pairs" in payload:
            expected = relation, "ReduceRelationResponse"
        elif "defects" in payload:
            expected = repair, "Stage2ExtractWireV3"
        elif "own_inventory" in payload["sources"][0]:
            expected = audit, "AuditWireV3"
        elif "mentions" in payload["sources"][0]:
            expected = extract, "Stage2ExtractWireV3"
        else:
            expected = inventory, "InventoryWireV3"
        prompt, schema = system["content"].rsplit("\n", 1)
        assert system["role"] == "system"
        assert (prompt, json.loads(schema)["title"]) == expected
        if "ReduceRelationResponse" in system["content"]:
            return dict(
                relations=[
                    dict(left_id=a, right_id=b, relation="COMPLEMENTARY")
                    for a, b in payload["pairs"]
                ]
            )
        sources = [dict(s, text=source_text(s)) for s in payload["sources"]]
        if "InventoryWireV3" in system["content"]:
            assert set(payload) == {"target", "sources"}
            # These fixtures contain only one line per source. Check every literal
            # against the original text, independently of the production index.
            for raw in payload["sources"]:
                ((line, text),) = raw["rows"]
                tokens = re.finditer(r"[<>]=|\d{4}-\d{2}-\d{2}|\d+(?:\.\d+)?%?", text)
                literals = [
                    [f"l{i}", line, token.start(), token.end(), token[0]]
                    for i, token in enumerate(tokens, 1)
                ]
                expected_keys = {"id", "rows"}
                if literals:
                    expected_keys.add("literals")
                if "readonly_context" in raw:
                    expected_keys.add("readonly_context")
                    assert set(raw["readonly_context"]) <= {"heading_path", "table_header"}
                    assert raw["readonly_context"].get("heading_path")
                assert set(raw) == expected_keys
                assert raw.get("literals", []) == literals
            self.calls.extend((s["text"], "inventory", model) for s in sources)
            return dict(
                inventories=[
                    dict(source_id=s["id"], obligations=[self.obligation(s, model)])
                    for s in sources
                ]
            )
        if "AuditWireV3" in system["content"]:
            votes = []
            for s in sources:
                self.calls.append((s["text"], "audit", model))
                (claim,) = s["claims"]
                assert claim["rule"] == self.latest_rules[s["id"]]
                (item,) = s["own_inventory"]
                assert item == dict(self.obligation(s, model), id="o1")
                error = self.cases[s["text"]].error
                dissent = error in (MISSING, "FAIL_BLOCKING") and model == self.verifiers[1]
                missing = dissent and error == MISSING
                votes.append(
                    dict(
                        source_id=s["id"],
                        verdict="FAIL_BLOCKING" if dissent else "PASS",
                        dispositions=[
                            dict(
                                obligation_id=item["id"],
                                disposition="MISSING" if missing else "COVERED",
                                claim_ids=[] if missing else [claim["id"]],
                            )
                        ],
                    )
                )
            return dict(verdicts=votes)
        assert "Stage2ExtractWireV3" in system["content"]
        repairing = "defects" in payload
        data = reply(dict(payload, sources=sources))
        data["physical_evidence"] = []
        for s, claim_row in zip(sources, data["core_definitions"], strict=True):
            case = self.cases[s["text"]]
            self.calls.append((case.source, "repair" if repairing else "extract", model))
            if repairing:
                assert case.error in {d["code"] for d in payload["defects"][s["id"]]}
            text = case.repaired if repairing and case.repaired else case.rewrite
            claim_row["mention_ids"] = [m["mention_id"] for m in s["mentions"]]
            rule = claim_row["rule"]
            rule.update(
                target=payload["target"], statement_type="boundary", assertion=text, exceptions=[]
            )
            if case.kind == "FORMULA":
                rule.update(statement_type="formula", formula=text, assertion="按订单金额汇总")
                data["formulas_and_grains"].append(claim_row)
            else:
                data["exceptions_and_boundaries"].append(claim_row)
            if case == PHYSICAL:
                data["physical_evidence"].append(
                    dict(
                        candidate_id=claim_row["id"],
                        formula=text,
                        formula_span=text,
                        source_tables=[],
                        grain_columns=[],
                        dimensions=[],
                        filters=[],
                    )
                )
                if self.unsafe:
                    rule["conditions"] = [self.unsafe]
            self.latest_rules[s["id"]] = {k: v for k, v in rule.items() if v not in (None, [], "")}
        data["core_definitions"] = []
        return data

    def obligation(self, source, model):
        case = self.cases[source["text"]]
        return dict(
            applies_to=model,
            evidence=dict(lines=[source["rows"][0][0], source["rows"][-1][0]]),
            kind=case.kind,
            polarity="EXCLUDED" if case.kind == "EXCEPTION" else "REQUIRED",
        )


def test_stage2_semantic_v2_holdout(kb):
    client, settings = kb
    engine = client.app.state.engine
    settings.stage2_verification_protocol = "semantic_v2"
    with Session(engine) as db, db.begin():
        config = db.get(PlatformModelConfig, "default")
        config.secondary_verify_model = MODELS[2]
        primary = config.default_distill_model
        verifiers = (config.default_verify_model, config.secondary_verify_model)
        settings.platform_model_budgets[verifiers[1]] = settings.platform_model_budgets[
            verifiers[0]
        ]

    groups = {
        "订单门槛": EQUIVALENT,
        "订单变异": MUTATIONS,
        "订单修复": (REPAIR, EQUIVALENT[1]),
        "订单金额": (PHYSICAL,),
        "跨批金额": CROSS_BATCH,
    }
    lines = [(target, case.source) for target, cases in groups.items() for case in cases]
    fake = client.app.state.zone_a_migration_client
    generate = fake.generate_structured_candidates

    def candidates(**kwargs):
        data = generate(**kwargs)
        template = data["mentions"][0]
        data["mentions"] = [
            dict(
                template,
                normalized_term=target,
                summary_claim=text,
                unresolved_terms=[],
                start_line=i,
                end_line=i,
            )
            for i, (target, text) in enumerate(lines, 3)
        ]
        return data

    fake.generate_structured_candidates = candidates
    confirm(client, settings, stage(client, "\n" + "\n".join(text for _, text in lines)))
    params = scope(client)

    def analyze(target, task_id, unsafe=None):
        run = discover(**params, target=target, task_id=task_id)
        gateway = Stage2Gateway(groups[target], verifiers, unsafe)
        done = semantic_pipeline.analyze(engine, settings, run.run_id, client=gateway)
        with Session(engine) as db:
            rows = list(db.scalars(select(Evidence).filter_by(run_id=run.run_id)))
            assert len(rows) == len(groups[target])
            return done, gateway.calls, {lines[r.anchor["start_line"] - 3][1]: r for r in rows}

    for i, (target, cases) in enumerate(groups.items()):
        if cases == CROSS_BATCH:
            # Force separate extractions. Only the later formula identifies the private column.
            settings.platform_model_budgets[primary] = settings.platform_model_budgets[
                primary
            ].model_copy(update={"output": 1800, "synthesis_response_bytes": 2000})
        done, calls, rows = analyze(target, f"holdout-{i}")
        blocked = any(c.error and not c.repaired for c in cases)
        assert done.phase == ("blocked" if blocked else "merged"), (
            done.blocker,
            [(r.reason, r.rules) for r in rows.values()],
            calls,
        )
        expected = Counter()
        for case in cases:
            row = rows[case.source]
            repair = case.error not in ("", MISSING, "FAIL_BLOCKING", "PHYSICAL_LEAK")
            expected[case.source, "extract", primary] = 1
            if repair:
                expected[case.source, "repair", primary] = 1
            for verifier in verifiers:
                expected[case.source, "inventory", verifier] = 1
                expected[case.source, "audit", verifier] = 1 + repair
            if case.error and not case.repaired:
                assert row.status == "PENDING" and not row.rules and case.error in row.reason, (
                    row.reason
                )
            else:
                assert row.status == "MERGED"
                (link,) = row.rules
                assert link["mention_ids"] == [m["mention_id"] for m in row.mentions]
                rule = link["rule"]
                assert rule["formula" if case.kind == "FORMULA" else "assertion"] == (
                    case.repaired or case.rewrite
                )
                if case == PHYSICAL:
                    assert link["physical_evidence"][0]["formula"] == case.source
                    assert (
                        "sampleamount"
                        not in json.dumps(
                            {k: v for k, v in rule.items() if k != "formula"}
                        ).casefold()
                    )
        assert Counter(calls) == expected

    for i, unsafe in enumerate(
        ("db.orders_fact", "SUM(amount)", "col_a >= 10", "A-1", "docs/a.md", "Review SAMPLEAMOUNT")
    ):
        done, calls, rows = analyze("订单金额", f"leak-{i}", unsafe)
        row = rows[PHYSICAL.source]
        assert calls == [(PHYSICAL.source, "extract", primary)] * 2
        assert done.phase == "blocked" and row.status == "PENDING" and not row.rules
        assert unsafe not in row.reason and unsafe not in (done.blocker or "")


@pytest.mark.parametrize("relation", ["COMPLEMENTARY", "CONTRADICTORY"])
def test_stage2_relation_split(relation):
    # CONTRADICTORY belongs to the reduce protocol, not the audit defect enum.
    class Journal:
        calls = SimpleNamespace(models=SPECS)
        votes = {}

        def run_call(self, *, request_bytes, validate, role, **kwargs):
            body = json.loads(request_bytes)
            prompt, _ = body["messages"][0]["content"].rsplit("\n", 1)
            assert prompt == semantic_verify.PROMPTS[-1]
            payload = json.loads(body["messages"][-1]["content"])
            self.votes[role] = relation if role == "verifier_2" else "EQUIVALENT"
            answer = dict(
                relations=[
                    dict(left_id=a, right_id=b, relation=self.votes[role])
                    for a, b in payload["pairs"]
                ]
            )
            return validate(answer), None

        def run_calls_parallel(self, specs):
            return [self.run_call(**spec) for spec in specs]

    journal = Journal()
    left = claim(assertion="按订单实收，排除退款", exceptions=["排除退款"])
    right = claim(assertion="按订单实收，仅限已结账订单", conditions=["仅限已结账订单"])
    rules, blocked = reduce_rules_v2({"left": [left], "right": [right]}, journal=journal)
    assert journal.votes == {
        "primary": "EQUIVALENT",
        "verifier_1": "EQUIVALENT",
        "verifier_2": relation,
    }
    if relation == "CONTRADICTORY":
        assert set(blocked) == {"left", "right"}
    else:
        assert not blocked
        assert rules == {semantic_fingerprint(r): r for r in (left, right)}
        assert len(rules) == 2 and not validate_public_content(
            [r.model_dump() for r in rules.values()]
        )
