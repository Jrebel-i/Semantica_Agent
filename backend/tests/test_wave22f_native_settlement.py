"""Wave 22-F settlement from synthetic, fingerprinted evidence."""

import pytest
from test_wave6e_settlement import narrative
from test_wave19g_native_projection import HEADER, PAIR, ROOT, claim
from test_wave20g_native_projection import standalone

from semantica_agent.modules.distillation.native_plan import NativePlan, PlanBlocker
from semantica_agent.modules.distillation.sql_variant_admission import PinnedZoneBCatalog
from semantica_agent.modules.semantics.native import validate_tree

TABLE = ".".join(f"t_{n}" for n in range(2))
FIELD, VALUE = (f"c_{n}" for n in range(2))
HIDDEN = "x" * 3
CATALOG = PinnedZoneBCatalog.from_tables(
    [
        dict(
            table_fqn=f"cat.{TABLE}",
            project_id="demo",
            batch_id="pin",
            columns=[
                dict(column_name=FIELD, column_comment="属性甲"),
                dict(column_name=VALUE, column_comment="属性乙"),
                HIDDEN,
            ],
        )
    ],
    project_id="demo",
    b_snapshot_ref="pin",
)
ROW = f"| {FIELD} | ✅ | GROUP BY | — |"
GROUP = f"{HEADER}\n|---|---|---|---|\n{ROW}"
METADATA = {"fingerprint": "fp_abc123", "variant_id": "001", "命名来源": "LLM 命名"}


OBLIGATIONS = [
    "乙项不在统计范围内",
    "甲项为空则使用乙项",
    "自2025年起执行",
    "甲项除以乙项",
    "结果四舍五入到两位小数",
    "甲项取最大值",
    "甲项按月汇总",
]


def assert_unsupported(plan, index=-1, *, independent_peer=None):
    peer = plan.claims[index]
    assert peer.destination == "review_blocker"
    assert peer.blocker_code == "BUSINESS_RULE_UNSUPPORTED"
    assert not peer.ref
    if independent_peer is None:
        assert not plan.docs
    else:
        assert plan.docs and plan.claims[independent_peer].ref in plan.assets
        assert peer.statement.assertion not in str(plan.docs)


def settle(lines, claims, *, before=None, dropped=(), catalog=CATALOG):
    plan = NativePlan(
        before or {},
        claims,
        True,
        zone_b_catalog=catalog,
        document_texts={PAIR: "\n".join(lines)},
        dropped_filter_lines={PAIR: set(dropped)},
    )
    plan.build()
    return plan


def variant(
    group=GROUP, *, raw=None, dropped=(), before=None, preceding="", following="",
    label=None, catalog=CATALOG,
):
    lines = [f"# {ROOT}", f"SUM({VALUE})", f"table: {TABLE}"]
    peers = [claim("formula", lines[1], 2), claim("definition", lines[2], 3)]
    for key, value in METADATA.items():
        lines.append(f"- {key}: `{value}`")
        peers.append(claim("definition", lines[-1], len(lines), object=key))
    lines.append("时间过滤：继承外层 WHERE 的时间范围条件")
    peers.append(claim("filter", lines[-1], len(lines)))
    if label:
        lines.append(f"| {FIELD} | {label} |")
        peers.append(claim("definition", lines[-1], len(lines)))
        lines.append("")
    if preceding:
        lines.append(preceding)
    peers.append(claim("definition", group, len(lines) + 1, raw=raw, object=FIELD))
    lines.extend((raw or group).splitlines())
    if following:
        lines.append(following)
    return settle(lines, peers, before=before, dropped=dropped, catalog=catalog)


def test_pending_variant_with_structural_metadata_and_multiline_grouping():
    plan = variant()
    assert not plan.review_blockers, plan.review_blockers
    assert plan.claims[0].destination == "pending_metrics"
    assert all(c.destination == "skip" and not c.ref for c in plan.claims[2:5])
    assert plan.assets[plan.claims[-1].ref].payload["description"] == "可按属性甲分组。"
    assert any(p.startswith("knowledge/") and p.endswith(".md") for p in plan.docs)
    assert not list(validate_tree(plan.docs, "warehouse"))
    for token in (*METADATA, "fp_abc123", "LLM 命名", TABLE, FIELD, VALUE):
        assert token not in str(plan.docs)
    replay = variant(before=plan.docs)
    assert replay.docs == plan.docs and not replay.review_blockers
    assert replay.claims[-1].destination == "reuse"
    assert replay.claims[0].destination == "reuse"


@pytest.mark.parametrize(
    "options",
    [
        dict(group=GROUP + "\n" + ROW),
        dict(raw=GROUP + "\n" + ROW),
        dict(raw=GROUP.replace("限制", "条件")),
        dict(group=GROUP.replace("限制", "条件")),
        dict(raw=ROW),
        dict(dropped=[9]),
        dict(preceding=ROW),
        dict(following=ROW),
        dict(following=ROW.replace("✅", "❌")),
    ],
)
def test_grouping_must_cover_exact_verified_header_and_one_row(options):
    assert_unsupported(variant(**options))


def test_multiline_group_requires_pinned_label_even_with_dictionary():
    label = claim("definition", f"| {FIELD} | 属性甲 |", 1)
    group = claim("definition", GROUP, 3)
    assert_unsupported(settle([label.statement.assertion, "", GROUP], [label, group], catalog=None))
    assert_unsupported(variant(label="属性甲", catalog=None))
    assert_unsupported(variant(label="另一属性"))
    assert variant(label="属性甲").claims[-1].destination == "rule"


@pytest.mark.parametrize(
    "key",
    ["命名来源", "解析方式", "生成方式", "来源看板", "extraction_origin", "confidence", "置信度"],
)
def test_short_metadata_requires_a_substantive_peer(key):
    def metadata(line):
        return claim("definition", f"{key}: `LLM 命名`", line, object=key)

    assert_unsupported(standalone(metadata(1)))
    plan = standalone(claim("definition", "甲项属性", 1), metadata(2))
    assert plan.docs and plan.claims[-1].destination == "skip"


@pytest.mark.parametrize(
    "field", ["target", "applicable_scope", "display_label", "business_domain", "object"]
)
def test_other_provenance_fields_cannot_skip(field):
    changes = {"object": "fingerprint", field: "variant_id"}
    peer = claim("definition", "fingerprint: fp_abc123", 2, **changes)
    plan = standalone(claim("definition", "甲项属性", 1), peer)
    assert_unsupported(plan, independent_peer=0 if field in ("target", "business_domain") else None)


@pytest.mark.parametrize("obj", ["fingerprint 甲项", "`fingerprint`", "variant_id"])
def test_object_repetition_must_be_exact(obj):
    peer = claim("definition", "fingerprint: fp_abc123", 2, object=obj)
    assert_unsupported(standalone(claim("definition", "甲项属性", 1), peer))


@pytest.mark.parametrize("key,obj", [("confidence", "CONFIDENCE"), ("CONFIDENCE", "confidence")])
def test_assignment_object_preserves_key_case(key, obj):
    peer = claim("definition", f"{key}: 高", 2, object=obj)
    assert_unsupported(standalone(claim("definition", "甲项属性", 1), peer))


@pytest.mark.parametrize(
    "value",
    ["甲" * 25, "甲 WHERE 乙", "SUM(甲)", "甲+乙", "甲；仅限乙", "仅限甲", "排除甲", "必须甲",
     "甲项包含乙项", "甲项属于乙项", *OBLIGATIONS],
)
def test_non_metadata_value_blocks(value):
    peer = claim("definition", f"命名来源: `{value}`", 2, object="命名来源")
    assert_unsupported(standalone(claim("definition", "甲项属性", 1), peer))


@pytest.mark.parametrize(
    "value",
    ["LLM 命名", "规则解析", "人工维护", "高", "中", "低", "0.95", "manual", "auto", "看板甲"],
)
def test_label_accepts_equivalent_frozen_assignment(value):
    raw = f"- 命名来源: `{value}`"
    peer = claim("definition", f"命名来源：{value}", 2, object="命名来源", raw=raw)
    plan = settle(["甲项定义", raw], [claim("definition", "甲项定义", 1), peer])
    assert plan.docs and peer.destination == "skip"


def test_label_rejects_trailing_frozen_clause():
    raw = "- 命名来源: `LLM 命名`；仅限甲"
    peer = claim("definition", "命名来源：LLM 命名", 2, object="命名来源", raw=raw)
    assert_unsupported(settle(["甲项定义", raw], [claim("definition", "甲项定义", 1), peer]))


def test_confidence_in_prose_is_not_metadata():
    peer = claim("definition", "甲项的置信度较高", 1)
    plan = standalone(peer)
    assert peer.destination == "rule" and peer.statement.assertion in str(plan.docs)


def dictionary(
    *,
    heading="字段分类速查",
    prefix="表：",
    scope=None,
    detail="甲项说明",
    other=None,
    dropped=(),
    before=None,
):
    lines = [f"# {prefix}{TABLE}", f"## {heading}", "| 分类 | 代表字段 | 说明 |", "|---|---|---|"]
    peers = []
    if dropped:
        lines.append(f"| 乙类 | {VALUE} | 乙项说明 |")
    lines.append(f"| 甲类 | `{FIELD}`、`{VALUE}` | {detail} |")
    peers.append(
        claim("definition", lines[-1], len(lines), applicable_scope=scope or f"{TABLE} {heading}")
    )
    if other:
        lines.append(f"| 乙类 | {VALUE} | 乙项说明 |" if other == "definition" else f"SUM({VALUE})")
        if other == "competing":
            peers.append(
                claim("formula", lines[-1], len(lines), object="乙项", applicable_scope="乙类")
            )
        else:
            peers.append(claim(other, lines[-1], len(lines), target="乙项"))
    return settle(lines, peers, dropped=dropped, before=before)


@pytest.mark.parametrize(
    "heading", ["字段分类速查", "字段速查", "字段清单", "字段列表", "字段总览"]
)
@pytest.mark.parametrize("prefix,scope", [("表：", None), ("", TABLE)])
def test_pinned_dictionary_projects_only_structural_scope(heading, prefix, scope):
    plan = dictionary(heading=heading, prefix=prefix, scope=scope)
    peer = plan.claims[0]
    assert peer.destination == "rule" and TABLE in peer.statement.applicable_scope
    assert heading in plan.assets[peer.ref].payload["scope"]
    assert all(token not in str(plan.docs) for token in (TABLE, FIELD, VALUE))
    assert not list(validate_tree(plan.docs, "warehouse"))
    replay = dictionary(heading=heading, prefix=prefix, scope=scope, before=plan.docs)
    assert replay.claims[0].destination == "reuse" and replay.docs == plan.docs


@pytest.mark.parametrize(
    "options",
    [
        dict(prefix="x"),
        dict(detail=f"{HIDDEN.upper()}说明"),
        dict(dropped=[5]),
        dict(dropped=[1]),
        dict(other="definition"),
        dict(other="formula"),
        dict(other="competing"),
        dict(scope="仅限乙项"),
        dict(scope=f"{TABLE} 仅限甲项"),
    ],
)
def test_unproved_or_unsafe_dictionary_does_not_project(options):
    plan = dictionary(**options)
    assert_unsupported(plan, 0, independent_peer=1 if options.get("other") == "formula" else None)
    assert "甲项说明" not in str(plan.docs)


@pytest.mark.parametrize("count", [1, 2])
def test_duplicate_unmatched_definitions_never_prove_ownership(count):
    peers = [claim("definition", "甲项定义", n, object="甲项") for n in range(1, count + 1)]
    expired = claim("definition", "乙项定义", count + 1, object="乙项", effective_to="2024-12-31")
    boundary = claim("boundary", "仅限丙项", count + 2, object="丙项", applicable_scope="丙类",
                     effective_from="2025-01-01")
    with pytest.raises(PlanBlocker) as error:
        standalone(*peers, expired, boundary)
    assert error.value.code == "OWNER_AMBIGUOUS"


def test_shared_scope_with_unique_canonical_definition():
    boundary = claim("boundary", "仅限丙项", 3, object="丙项")
    first = claim("definition", "甲项定义", 1, object=boundary.statement.target)
    second = claim("definition", "乙项定义", 2, object="乙项")
    plan = standalone(first, second, boundary)
    assert (
        plan.assets[boundary.ref].payload["concept_refs"]
        == plan.assets[first.ref].payload["concept_refs"]
    )
    replay = settle([c.statement.assertion for c in plan.claims], plan.claims, before=plan.docs)
    assert all(c.destination == "reuse" for c in replay.claims)
    with pytest.raises(PlanBlocker) as error:
        standalone(claim("definition", "甲项定义", 1), second, boundary)
    assert error.value.code == "OWNER_AMBIGUOUS"


def companions(*, distinct=False, before=None):
    text = "甲项标识，乙项说明"
    first = claim("definition", "甲项标识", 1, raw=text)
    second = claim(
        "definition", "乙项说明", 1, raw=text, object="乙项" if distinct else first.statement.object
    )
    link = narrative("reference", text, target=first.statement.target)
    link.statement = link.statement.model_copy(
        update={
            "business_domain": first.statement.business_domain,
            "applicable_scope": first.statement.applicable_scope,
        }
    )
    return settle([text], [first, second, link], before=before)


def test_same_anchor_resolves_only_one_shared_concept():
    plan = companions()
    first, second, link = plan.claims
    assert first.ref != second.ref and link.destination == "reference"
    assert plan.assets[first.ref].payload["concept_refs"] == [link.ref]
    assert companions(before=plan.docs).claims[-1].ref == link.ref
    with pytest.raises(PlanBlocker) as error:
        companions(distinct=True)
    assert error.value.code == "DEPENDENCY_AMBIGUOUS"


@pytest.mark.parametrize(
    "caption", ["治理", "变体", "口径", "命名", "背景", "使用", "解读", "展示", "补充"]
)
def test_verified_caption_reuses_associated_topic(caption):
    lines = ["甲项定义", f"{caption}说明：甲项与乙项的名称来自不同版本。"]

    def run(before=None):
        return settle(
            lines, [claim("definition", lines[0], 1), claim("boundary", lines[1], 2)], before=before
        )

    plan = run()
    owner, note = plan.claims
    assert (
        note.destination == "topic"
        and note.topic_owners == plan.assets[owner.ref].payload["concept_refs"]
    )
    assert lines[1] in plan.assets[note.ref].payload["markdown"]
    assert not list(validate_tree(plan.docs, "warehouse"))
    replay = run(plan.docs)
    assert replay.docs == plan.docs and all(c.destination == "reuse" for c in replay.claims)


@pytest.mark.parametrize(
    "body",
    ["仅限甲项", "剔除乙项", "必须指定甲项", "不得采用乙项", "若为甲项则采用乙项", *OBLIGATIONS],
)
def test_normative_caption_stays_structured(body):
    note = claim("boundary", f"补充说明：{body}。", 2)
    plan = standalone(claim("definition", "甲项定义", 1), note)
    assert note.destination == "rule" and not plan.bindings


@pytest.mark.parametrize(
    "changes",
    [
        dict(conditions=["甲项"]),
        dict(exceptions=["乙项"]),
        dict(effective_from="2025-01-01"),
        dict(raw="补充说明：甲项说明。"),
    ],
)
def test_qualified_or_unverified_note_stays_structured(changes):
    text = "展示说明：甲项与乙项的名称来自不同版本。"
    note = claim("boundary", text, 2, **changes)
    plan = settle(
        ["甲项定义", changes.get("raw", text)], [claim("definition", "甲项定义", 1), note]
    )
    assert note.destination == "rule" and not plan.bindings
