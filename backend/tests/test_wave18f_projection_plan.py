"""Frozen equivalent definitions and private observations through NativePlan."""

import pytest
from test_verified_variant_evidence import evidence_fingerprint, verified

from semantica_agent.modules.distillation.native_plan import NativePlan
from semantica_agent.modules.distillation.sql_variant_admission import PinnedZoneBCatalog

PAIR = ("a", "v1")
TARGET = "指标甲"
REFERENCE = "db_a.tbl_a.col_a"
DESCRIPTION = "甲项适用于乙项，丙项除外"
HEADING = "## 甲项分布（甲类组合 = 乙项不固定，丙项需验证）"
ROW = "| col_k | col_k = 'X' | 4 | 100.0% |"


def claim(kind, text, line, **changes):
    return verified(kind, text, line, target=changes.pop("target", TARGET), object="甲项",
                    business_domain="甲类", unit="不适用", **changes)


def merged(text, *references, stale=False, unlinked=False, project="demo", excerpts=(), **changes):
    lines = [f"| 甲项 | 对应 {ref} |" for ref in references] + [*excerpts, text]
    peers = [claim("definition", text, n, raw=line, **changes)
             for n, line in enumerate(lines, 1)]
    peer = peers[-1]
    peer.sources = [p.sources[0] for p in peers]
    if project != "demo":
        source = peer.sources[0]
        source.anchor["project_id"] = project
        if project:
            source.fingerprint = evidence_fingerprint(source.anchor, lines[0])
    if unlinked:
        peer.sources[0].rules[0]["status"] = "PENDING"
    if stale:
        lines[0] += "乙"
    plan = NativePlan({}, [peer], True, document_texts={PAIR: "\n".join(lines)},
                      restricted_identifiers={"db_a.tbl_a", "col_a", "col_r"})
    plan.build()
    assert peer.statement.assertion == text
    return plan


@pytest.mark.parametrize(
    "ref", ["db_a.tbl_a", "col_a", REFERENCE, "tbl_a . col_a", "db_a．tbl_a．col_a"]
)
def test_equivalent_attribution_preserves_qualifications(ref):
    plan = merged(f"{DESCRIPTION}，对应 {ref}", REFERENCE, conditions=["仅限甲"],
                  exceptions=["排除乙"], applicable_scope="甲组")
    assert plan.docs and not plan.review_blockers
    payload = plan.assets[plan.claims[0].ref].payload
    assert payload["description"] == DESCRIPTION
    assert payload["conditions"] == ["仅限甲"] and payload["exceptions"] == ["排除乙"]
    assert "甲组" in str(plan.docs)
    assert all(token not in str(plan.docs) for token in (*REFERENCE.split("."), "="))


def test_merged_ordinary_prose_does_not_require_physical_attribution():
    plan = merged(DESCRIPTION, excerpts=["甲项说明"])
    assert plan.docs and not plan.review_blockers
    assert plan.assets[plan.claims[0].ref].payload["description"] == DESCRIPTION


def test_inline_attribution_retains_the_entire_sentence():
    plan = merged("甲项来自 `db_a.tbl_a`，仅限乙项，丙项除外", REFERENCE)
    assert not plan.review_blockers
    payload = plan.assets[plan.claims[0].ref].payload
    assert payload["description"] == "甲项来自 来源表，仅限乙项，丙项除外"
    assert "tbl_a" not in str(plan.docs)


@pytest.mark.parametrize("text,refs,changes", [
    ("甲项说明，来自 amount", ["db_a.tbl_a.amount", "db_b.tbl_b.amount"], {}),
    ("甲项说明，来自 amount", [], {"excerpts": ["来自 db_a.tbl_a.amount"], "unlinked": True}),
    ("甲项说明，来自 amount", ["db_a.tbl_a.amount"], {"stale": True}),
    ("甲项说明，来自 amount", ["db_a.tbl_a.amount"], {"unlinked": True}),
    ("甲项说明，来自 amount", ["db_a.tbl_a.amount"], {"project": "other"}),
    ("甲项说明，来自 amount", ["db_a.tbl_a.amount"], {"project": ""}),
    (
        "甲项说明，来自 amount",
        [],
        {"excerpts": ["甲项说明，来源于 db_a.tbl_a.amount"], "unlinked": True},
    ),
    (
        "甲项说明，来自 amount",
        [],
        {"excerpts": ["甲项说明，来源于 db_a.tbl_a.amount"], "stale": True},
    ),
    (
        "甲项说明，来自 amount",
        [],
        {"excerpts": ["甲项说明，来源于 db_a.tbl_a.amount"], "project": "other"},
    ),
    ("甲项说明，来自 other&#46; col_a", [REFERENCE], {}),
    ("甲项说明，来自 ｘcol_a", [REFERENCE], {}),
    ("甲项说明，来自 col_a１", [REFERENCE], {}),
    ("甲项说明 col_a[1]", [REFERENCE], {}),
    ("甲项说明 col_a XOR 1", [REFERENCE], {}),
    ("甲项说明 col_a AT TIME ZONE 'UTC'", [REFERENCE], {}),
    ("甲项说明，来自 other . col_a", [REFERENCE], {}),
    ("甲项说明，来自 other．col_a", [REFERENCE], {}),
    ("甲项说明，来自 col_a . x", [REFERENCE], {}),
    ("甲项说明 col_a::int", [REFERENCE], {}),
    ("甲项说明 col_a & 1", [REFERENCE], {}),
    ("甲项说明 col_a DIV 2", [REFERENCE], {}),
    ("甲项说明，对应 col_a", [REFERENCE], {"unlinked": True}),
    ("甲项说明 col_a IN ('X')", [REFERENCE], {}),
    ("甲项说明 col_a + 1", [REFERENCE], {}),
    ("甲项说明，对应 col_a", [REFERENCE, "db_b.tbl_b.col_a"], {}),
    ("甲项说明，对应 col_a", [REFERENCE], {"stale": True}),
    ("甲项说明，对应 col_a", ["db_a.tbl_a.col_b"], {}),
    ("甲项说明 col_z，对应 col_a", [REFERENCE], {}),
    ("甲项说明 col_a = 'X'，对应 db_a.tbl_a", [REFERENCE], {}),
    ("甲项说明，对应 col_a", [REFERENCE], {"exceptions": ["col_r"]}),
])
def test_equivalent_proof_fails_closed(text, refs, changes):
    plan = merged(text, *refs, **changes)
    assert not plan.docs and plan.claims[0].blocker_code == "BUSINESS_RULE_UNSUPPORTED"


@pytest.mark.parametrize("heading", ["## 生效期限", "## 数据权限说明", "## 数据更新频率"])
def test_standalone_business_heading_remains_public(heading):
    plan = merged(heading)
    assert plan.docs and not plan.review_blockers
    assert plan.assets[plan.claims[0].ref].payload["description"] == heading


@pytest.mark.parametrize("heading", ["## 数据权限说明", "## 生效期限"])
def test_unrelated_heading_beside_observation_table_remains_public(heading):
    plan = observations(heading=heading, omit="row", grain=True)
    assert plan.docs and not plan.review_blockers
    assert plan.assets[plan.claims[0].ref].kind == "metric"
    assert plan.assets[plan.claims[-1].ref].payload["description"] == heading


def observations(*, heading=HEADING, row=ROW, owner=True, rival=False, kind="definition",
                 stale=False, omit=None, grain=False, heading_kind="definition", **changes):
    lines = []
    claims = []
    if owner:
        lines.extend(["SUM(col_a)", "table: db_a.tbl_a"])
        claims.extend([claim("formula", lines[0], 1), claim("definition", lines[1], 2)])
    if grain:
        lines.append("grain: row_id")
        claims.append(claim("definition", "row_id", len(lines), raw=lines[-1], grain="row_id"))
    if rival:
        lines.append("AVG(col_a)")
        claims.append(claim("formula", lines[-1], len(lines), target="指标乙"))
    lines.extend([heading, "| 甲 | 乙 | 丙 | 丁 |", "|---|---|---|---|", row])
    claims.extend([claim(heading_kind, heading, len(lines) - 3),
                   claim(kind, row, len(lines), **changes)])
    if omit == "heading":
        del claims[-2]
    if omit == "row":
        del claims[-1]
    if stale:
        lines[-1] = row.replace("'X'", "'Y'")
    catalog = PinnedZoneBCatalog.from_tables(
        [dict(table_fqn="cat_a.db_a.tbl_a", columns=["col_a", "col_k", "row_id"],
              grain_candidates=["row_id"])],
        b_snapshot_ref="pin", project_id="demo",
    )
    plan = NativePlan({}, claims, True, zone_b_catalog=catalog,
                      document_texts={PAIR: "\n".join(lines)})
    plan.build()
    return plan


@pytest.mark.parametrize("kind", ["definition", "boundary", "filter"])
def test_distribution_is_only_private_evidence(kind):
    plan = observations(kind=kind)
    assert not plan.review_blockers and plan.docs
    assert {c.ref for c in plan.claims} == {plan.claims[0].ref}
    assert plan.assets[plan.claims[0].ref].kind == "pending_metric"
    assert all(token not in str(plan.docs) for token in ("col_", "tbl_a", "db_a", "=", "100.0%"))


@pytest.mark.parametrize("omit", ["heading", "row"])
@pytest.mark.parametrize("heading", [HEADING, "# 甲项分布"])
def test_distribution_evidence_can_be_verified_independently(omit, heading):
    plan = observations(omit=omit, heading=heading)
    assert plan.docs and not plan.review_blockers
    assert plan.claims[-1].ref == plan.claims[0].ref


@pytest.mark.parametrize("heading", ["a = b", "## 甲项分布（col_k = 'X'）"])
def test_heading_alone_cannot_hide_restrictions(heading):
    plan = observations(omit="row", heading=heading)
    assert plan.claims[-1].blocker_code == "BUSINESS_RULE_UNSUPPORTED"


@pytest.mark.parametrize(
    "heading", ["## 仅限甲组", "## 务必去掉甲组后的分布", "## 应先去掉作废记录再统计分布"]
)
def test_filter_heading_above_observations_never_drops_mandatory_filter(heading):
    plan = observations(heading=heading, grain=True, heading_kind="filter", kind="filter")
    assert plan.review_blockers
    assert plan.assets.get(plan.claims[0].ref) is None or (
        plan.assets[plan.claims[0].ref].kind != "metric"
    )


@pytest.mark.parametrize(
    "note", ["多值组合 = 口径不固定", "不固定", "需验证", "待核实", "仅参考", "非固定"]
)
def test_nonbinding_distribution_notes_are_private(note):
    plan = observations(heading=f"## 甲项分布（{note}）")
    assert plan.docs and not plan.review_blockers
    assert plan.claims[-2].ref == plan.claims[0].ref


def test_descriptive_distribution_with_proven_grain_is_executable():
    plan = observations(grain=True, heading_kind="filter", kind="filter")
    assert not plan.review_blockers
    assert plan.assets[plan.claims[0].ref].kind == "metric"


@pytest.mark.parametrize("assignment", ["必用筛选 = 甲组", "适用范围 = 甲组"])
@pytest.mark.parametrize("grain", [False, True])
def test_distribution_cannot_absorb_binding_assignment(assignment, grain):
    plan = observations(heading=f"## 甲项分布（{assignment}）", grain=grain,
                        heading_kind="filter" if grain else "definition",
                        kind="filter" if grain else "definition")
    assert plan.claims[-2].blocker_code in {"BUSINESS_RULE_UNSUPPORTED", "PUBLIC_TEXT_UNSAFE"}
    assert plan.review_blockers and not plan.claims[-1].ref


@pytest.mark.parametrize("changes", [
    {"omit": "row", "row": ROW + "\n" + ROW.replace("col_k", "col_z")},
    {"omit": "row", "row": ROW + "\n" + ROW.replace("col_k", "col_z").lstrip("| ")},
    {"omit": "row", "row": ROW.replace("col_k", "col_z")},
    {"omit": "heading", "exceptions": ["排除甲项"]},
    {"omit": "heading", "heading": "## 乙项"},
    {"omit": "heading", "row": ROW.replace("'X'", "'X' OR col_a = 1")},
    {"owner": False}, {"rival": True}, {"stale": True},
    {"row": ROW.replace("col_k", "col_z")},
    {"row": ROW.replace("col_k =", "col_a =")},
    {"row": ROW.replace("100.0%", "101%")},
    {"heading": "a = b"}, {"heading": "## 仅限甲组"},
    {"heading": "## 甲项分布（仅限甲组 = 乙项）"},
    {"heading": "## 甲项分布（col_k = 'X'）"},
    {"conditions": ["仅限甲组"]},
])
def test_distribution_requires_frozen_unique_owner_and_pure_metadata(changes):
    plan = observations(**changes)
    assert plan.review_blockers and not plan.claims[-1].ref
    assert all(token not in str(plan.docs) for token in ("col_k", "col_z", "="))
