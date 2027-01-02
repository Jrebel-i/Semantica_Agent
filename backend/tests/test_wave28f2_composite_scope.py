"""Composite scopes need a frozen H1/H2 path and independent WHERE coverage."""

import pytest
from test_verified_variant_evidence import verified
from test_wave19f_variant_ownership import claim, variants

from semantica_agent.modules.distillation.evidence_identity import evidence_fingerprint
from semantica_agent.modules.distillation.native_plan import NativePlan
from semantica_agent.modules.distillation.sql_variant_admission import PinnedZoneBCatalog

TARGET = "指标甲"
TITLE = f"口径变体：{TARGET}"
LEAF = "时间语义"
NOTE = "- 本节沿用上层指定的时间过滤条件。"
FORMULA = "SUM(col_a)"
ROWS = ("| col_t >= 1 | 必须执行 |", "| col_t <= 2 | 必须执行 |")


def document(
    *,
    title=TITLE,
    section=f"## {LEAF}",
    scope=None,
    owner_scope=None,
    missing=(),
    rows=ROWS,
    note=NOTE,
    **changes,
):
    text = (
        f"# {title}\n## 计算表达式\n{FORMULA}\n## WHERE 过滤条件\n"
        f"| 条件 | 说明 |\n| --- | --- |\n{rows[0]}\n{rows[1]}\n{section}\n{NOTE}"
    )
    owner = claim("formula", FORMULA, 3, owner_scope or title)
    row_scope = "全部" if owner_scope == "全部" else "WHERE 过滤条件"
    filters = [
        claim("filter", row, line, row_scope)
        for line, row in enumerate(rows, 7)
        if line not in missing
    ]
    peer = claim(
        "filter", note, len(text.splitlines()), scope or f"{title}；{LEAF}", raw=NOTE, **changes
    )
    return text, [owner, *filters, peer]


@pytest.mark.parametrize(
    "title,separator,owner_scope",
    [
        (TITLE, "；", TITLE),
        (TARGET, "；", TARGET),
        (TITLE, " / ", "口径变体"),
        (TITLE, "; ", "计算表达式"),
        (TARGET, "/", "全部"),
    ],
)
def test_frozen_path_preserves_filter_evidence(title, separator, owner_scope):
    text, claims = document(title=title, scope=title + separator + LEAF, owner_scope=owner_scope)
    (candidate,) = variants(text, *claims)
    assert claims[-1] in candidate.peers
    assert not candidate.filter_mismatch
    assert candidate.evidence.required_filters == ["col_t >= 1", "col_t <= 2"]


@pytest.mark.parametrize(
    "missing,rows", [((7,), ROWS), ((8,), ROWS), ((7, 8), ROWS), ((8,), (ROWS[0], ROWS[0]))]
)
def test_inheritance_cannot_replace_any_where_occurrence(missing, rows):
    text, claims = document(missing=missing, rows=rows)
    (candidate,) = variants(text, *claims)
    assert claims[-1] in candidate.peers
    assert candidate.filter_mismatch
    catalog = PinnedZoneBCatalog.from_tables(
        [dict(table_fqn="cat_a.db_a.tbl_a", columns=["col_a", "col_t"])], b_snapshot_ref="v1"
    )
    plan = NativePlan({}, claims, True, zone_b_catalog=catalog, document_texts={("a", "v1"): text})
    plan.build()
    assert claims[0].blocker_code == "FILTER_EVIDENCE_MISMATCH"


@pytest.mark.parametrize(
    "changes",
    [
        dict(scope="口径变体：指标乙；时间语义"),
        dict(title="口径变体：指标乙"),
        dict(scope="指标甲；时间语义"),
        dict(title="指标乙"),
        dict(title="口径变体"),
        dict(title="仅限条件甲：指标甲"),
        dict(scope=f"{TITLE}；仅限条件甲"),
        dict(section="## 章节甲", scope=f"{TITLE}；章节甲"),
        dict(section="## 聚合方式"),
        dict(section="### 时间语义"),
        dict(section="## 公式\n### 时间语义"),
        dict(scope=f"{TITLE}；；{LEAF}"),
        dict(scope=f"{TITLE}；{LEAF}；仅限条件甲"),
        dict(target="指标乙"),
        dict(business_domain="域乙"),
        dict(effective_from="2026-01-01"),
        dict(effective_to="2026-01-01"),
        dict(note="- 本节沿用上层"),
    ],
)
def test_unproven_path_or_incompatible_peer_is_rejected(changes):
    text, claims = document(**changes)
    (candidate,) = variants(text, *claims)
    assert claims[-1] not in candidate.peers


@pytest.mark.parametrize(
    "damage", ["root", "leaf", "source", "link", "document", "formula", "repeated", "period"]
)
def test_every_heading_and_source_must_belong_to_one_owner(damage):
    text, claims = document()
    peer = claims[-1]
    if damage == "formula":
        text += "\n## 计算表达式\nSUM(col_b)"
        claims.append(claim("formula", "SUM(col_b)", 12, TITLE))
    if damage == "repeated":
        text += f"\n## 计算表达式\n{FORMULA}"
        claims[0].sources.extend(claim("formula", FORMULA, 12, TITLE).sources)
    if damage == "period":
        claims[0] = claim("formula", FORMULA, 3, TITLE, effective_to="2025-12-31")
        peer = claims[-1] = claim(
            "filter", NOTE, 10, f"{TITLE}；{LEAF}", effective_from="2026-01-01"
        )
    if damage == "document":
        peer.sources[0].anchor["version_id"] = "v2"
    if damage == "link":
        peer.sources[0].rules.clear()
    dropped = {"root": {1}, "leaf": {9}, "source": {10}}.get(damage, set())
    candidates = variants(text, *claims, dropped_lines=dropped)
    assert candidates and all(peer not in c.peers for c in candidates)


@pytest.mark.parametrize(
    "changes",
    [
        dict(conditions=["仅限条件甲"]),
        dict(exceptions=["仅限条件甲"]),
        dict(note="未经证实的结论", conditions=[NOTE]),
        dict(conditions=["不沿用上层指定的时间过滤条件。"]),
        dict(conditions=[NOTE, "仅限条件甲"]),
    ],
)
def test_composite_annotation_requires_every_claim_part(changes):
    text, claims = document(**changes)
    (candidate,) = variants(text, *claims)
    assert claims[-1] not in candidate.peers


@pytest.mark.parametrize("conditions", [[], ["继承外层 WHERE 的时间范围条件"]])
def test_composite_annotation_accepts_grounded_value(conditions):
    note = "时间过滤: 继承外层 WHERE 的时间范围条件"
    text = f"# {TITLE}\n## 计算表达式\n{FORMULA}\n## {LEAF}\n{note}"
    owner = claim("formula", FORMULA, 3, TITLE)
    peer = claim("filter", note, 5, f"{TITLE}；{LEAF}", conditions=conditions, exceptions=[])
    (candidate,) = variants(text, owner, peer)
    assert peer in candidate.peers


@pytest.mark.parametrize("line", [1, 2, 9])
def test_excluded_ancestry_prevents_ownership(line):
    text, claims = document()
    excluded = {TARGET: {("a", "v1", line, line)}}
    (candidate,) = variants(text, *claims, excluded_spans=excluded)
    assert claims[-1] not in candidate.peers


def test_matching_target_cannot_override_object_mismatch():
    text, claims = document()
    peer = verified(
        "filter",
        NOTE,
        10,
        target=TARGET,
        object="指标乙",
        business_domain="域甲",
        applicable_scope=f"{TITLE}；{LEAF}",
        unit="不适用",
    )
    (candidate,) = variants(text, *claims[:-1], peer)
    assert peer not in candidate.peers


def test_matching_document_cannot_override_project_mismatch():
    text, claims = document()
    source = claims[-1].sources[0]
    source.anchor["project_id"] = "project_b"
    source.fingerprint = evidence_fingerprint(source.anchor, NOTE)
    (candidate,) = variants(text, *claims)
    assert claims[-1] not in candidate.peers


@pytest.mark.parametrize(
    "suffix",
    ["；时间语义", "；；时间语义", "；时间语义；仅限条件甲", "；章节甲", ";;时间语义", "/章节甲"],
)
def test_identical_composite_scopes_cannot_replace_frozen_headings(suffix):
    scope = TITLE + suffix
    owner = claim("formula", FORMULA, 1, scope)
    peer = claim("filter", NOTE, 2, scope)
    (candidate,) = variants(f"{FORMULA}\n{NOTE}", owner, peer)
    assert peer not in candidate.peers


@pytest.mark.parametrize(
    "suffix", ["；聚合方式", "；时间语义", "；；时间语义", "；时间语义；仅限条件甲", "；章节甲"]
)
def test_composite_metadata_requires_frozen_headings(suffix):
    scope = TITLE + suffix
    owner = claim("formula", FORMULA, 1, scope)
    meta = claim("definition", "类型：SUM", 2, scope)
    (candidate,) = variants(f"{FORMULA}\n类型：SUM", owner, meta)
    assert meta not in candidate.metadata


def test_authenticated_composite_metadata_has_one_owner():
    text = f"# {TITLE}\n## 计算表达式\n{FORMULA}\n## 聚合方式\n类型：SUM"
    owner = claim("formula", FORMULA, 3, TITLE)
    meta = claim("definition", "类型：SUM", 5, f"{TITLE}；聚合方式")
    (candidate,) = variants(text, owner, meta)
    assert meta in candidate.metadata
