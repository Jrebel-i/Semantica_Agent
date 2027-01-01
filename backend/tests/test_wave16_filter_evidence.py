"""Frozen line ownership and execution boundaries for structured variants."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_verified_variant_evidence import verified

from semantica_agent.modules.distillation import synthesis_draft as draft
from semantica_agent.modules.distillation.evidence_identity import (
    evidence_fingerprint,
    statement_data,
)
from semantica_agent.modules.distillation.sql_variant_admission import (
    PinnedZoneBCatalog,
    prove_sql_variant,
)
from semantica_agent.modules.distillation.sql_variant_plan import document_variants
from semantica_agent.modules.distillation.topic_evidence import SourceSpan

TARGET = "metric_alpha"
FORMULA = "SUM(col_a)"
ROOT = f"# {TARGET}\n## 计算表达式\n{FORMULA}"
WHERE = "WHERE 过滤条件"
TIME = "ts_col <= STR_TO_TIME('<time>', '%Y-%m-%d %H:%M:%S')"
DEFAULT = "grp_col = 'V1'"
EXAMPLE_ROW = f"| {TIME} | 时间筛选(值仅示例) |"
DEFAULT_ROW = f"| {DEFAULT} | 业务默认筛选(≥90%固定) |"
DOC = f"{ROOT}\n## {WHERE}\n| 条件 | 说明 |\n|---|---|\n{EXAMPLE_ROW}\n{DEFAULT_ROW}"
BODY = "- 类型: `sum`\n- 聚合: `SUM(...)`"
NOTE = "- 本节沿用上层指定的时间过滤条件。"


def evidence(kind, assertion, line, scope=TARGET, **changes):
    return verified(
        kind,
        assertion,
        line,
        target=TARGET,
        object=TARGET,
        business_domain="domain_alpha",
        applicable_scope=scope,
        unit=changes.pop("unit", "不适用"),
        **changes,
    )


def plan(text, *claims, version="v1"):
    lines = {
        n: SourceSpan(doc_id="a", version_id=version, start_line=n, end_line=n)
        for n, _ in enumerate(text.splitlines(), 1)
    }
    return document_variants(list(claims), text, lines, {})[0]


def owner(**changes):
    return evidence("formula", FORMULA, 3, **changes)


def example(**changes):
    return evidence("filter", EXAMPLE_ROW, 7, WHERE, conditions=[TIME, "值仅示例"], **changes)


def mandatory():
    return evidence("filter", DEFAULT_ROW, 8, WHERE, conditions=[DEFAULT, "≥90%固定"])


@pytest.mark.parametrize("receipt", [False, True])
def test_mixed_rows_keep_roles_predicates_and_coordinates(receipt):
    items = [dict(candidate_id="f", formula=FORMULA, formula_span=FORMULA)] if receipt else []
    peer = example(items=items)
    required = mandatory()
    (candidate,) = plan(DOC, owner(items=items), peer, required)
    assert not candidate.filter_mismatch
    assert candidate.peers == [peer, required]
    illustrative, default = candidate.filter_facts
    assert illustrative.kind == "example" and illustrative.needs_prose
    assert illustrative.is_placeholder and not illustrative.executable
    assert illustrative.predicate == TIME and illustrative.operator == "<="
    assert illustrative.spans == tuple(peer.spans())
    assert default.kind == "default_freq" and default.executable
    assert default.spans == tuple(required.spans())
    assert candidate.evidence.required_filters == candidate.evidence.filter_predicates == [DEFAULT]


@pytest.mark.parametrize("line", [7, 8])
def test_each_missing_row_blocks_even_with_inherited_filter(line):
    text = DOC + "\n## 时间语义\n" + NOTE
    note = evidence("filter", NOTE, 10, "时间语义")
    (candidate,) = plan(text, owner(), mandatory() if line == 7 else example(), note)
    assert note in candidate.peers
    assert candidate.filter_mismatch


@pytest.mark.parametrize(
    "line,conditions",
    [
        (7, [TIME.replace("<=", "<"), "值仅示例"]),
        (7, [TIME.replace("<time>", "V1"), "值仅示例"]),
        (7, [TIME, "必须"]),
        (8, ["grp_col = 'V2'", "≥90%固定"]),
        (8, [DEFAULT, "≥80%固定"]),
    ],
)
def test_exact_assertion_cannot_override_changed_conditions(line, conditions):
    bad = evidence("filter", DOC.splitlines()[line - 1], line, conditions=conditions)
    (candidate,) = plan(DOC, owner(), bad, mandatory() if line == 7 else example())
    assert candidate.filter_mismatch and bad not in candidate.peers


@pytest.mark.parametrize(
    "assertion",
    ["grp_col = 'V2'", DEFAULT_ROW.replace("V1", "V2"), "| grp_col = 'V2' |",
     "grp_col = 'V2' (值仅示例)", "unknown: grp_col = 'V2'"],
)
def test_changed_mandatory_assertion_cannot_borrow_correct_conditions(assertion):
    bad = evidence(
        "filter", assertion, 8, WHERE, raw=DEFAULT_ROW, conditions=[DEFAULT, "≥90%固定"]
    )
    (candidate,) = plan(DOC, owner(), example(), bad)
    assert candidate.filter_mismatch and not candidate.evidence.required_filters


@pytest.mark.parametrize(
    "row,predicate",
    [(DEFAULT, DEFAULT), (f"| {DEFAULT} |", DEFAULT), (DEFAULT_ROW, DEFAULT),
     (f"{TIME} (值仅示例)", TIME), (TIME, TIME), (f"| {TIME} |", TIME)],
)
def test_each_predicate_surface_checks_conditions(row, predicate):
    text = f"{ROOT}\n## {WHERE}\n{row}"
    changed = predicate.replace("V1", "V2").replace("<=", "<")
    for condition in (predicate, changed):
        peer = evidence("filter", row, 5, WHERE, conditions=[condition])
        (candidate,) = plan(text, owner(), peer)
        assert candidate.filter_mismatch == (condition == changed)
        assert (peer in candidate.peers) == (condition == predicate)


@pytest.mark.parametrize("kind", ["EXAMPLE", "REQUIRED"])
def test_formula_receipt_must_prove_the_same_role(kind):
    item = dict(
        candidate_id="f",
        formula=FORMULA,
        formula_span=FORMULA,
        filters=[dict(kind=kind, expression=TIME, source_span="L7")],
    )
    formula = owner(raw="\n".join(DOC.splitlines()[2:7]), items=[item])
    (candidate,) = plan(DOC, formula, evidence("filter", DEFAULT_ROW, 8))
    assert candidate.filter_mismatch == (kind == "REQUIRED")
    assert candidate.evidence.filter_predicates == [DEFAULT]
    if kind == "EXAMPLE":
        fact = next(f for f in candidate.filter_facts if f.kind == "example")
        assert fact.is_placeholder and not fact.executable and fact.spans[0].start_line == 7


@pytest.mark.parametrize(
    "title,row",
    [
        ("涉及表", "- `db.tbl_a`"),
        ("涉及字段", "| col_a | db.tbl_a | — |"),
        ("维度可拆解性", "| col_a | ✅ | GROUP BY | — |"),
    ],
)
def test_physical_peers_under_their_own_headings(title, row):
    text = f"{ROOT}\n### {title}\n{row}"
    peer = evidence("definition", row, 5, title)
    (candidate,) = plan(text, owner(), peer)
    assert candidate.peers == [peer]


@pytest.mark.parametrize("prefix", ["", "## Summary\n", "## 分布（A = B）\nZ\n"])
def test_shorthand_including_heading_and_inherited_note_attach(prefix):
    heading = "## 聚合方式\n"
    text = f"{ROOT}\n{prefix}{heading}{BODY}\n### 时间语义\n{NOTE}"
    first = 4 + prefix.count("\n")
    meta = evidence("definition", BODY, first, "聚合方式", raw=heading + BODY)
    note = evidence("filter", NOTE, first + 4, "时间语义")
    (candidate,) = plan(text, owner(), meta, note)
    assert candidate.metadata == [meta]
    assert candidate.peers == [note]
    assert not candidate.evidence.filter_predicates


@pytest.mark.parametrize("damage", ["source", "link", "hash", "domain", "period"])
def test_unverified_or_incompatible_example_leaves_a_gap(damage):
    peer = example()
    source = peer.sources[0]
    if damage == "source":
        source.status = "QUARANTINED"
    elif damage == "link":
        source.rules[0]["status"] = "PENDING"
    elif damage == "hash":
        source.fingerprint = "0" * 64
    elif damage == "domain":
        peer = verified(
            "filter",
            EXAMPLE_ROW,
            7,
            target=TARGET,
            applicable_scope=WHERE,
            business_domain="domain_beta",
        )
    else:
        peer = example(effective_from="2026-01-02")
    (candidate,) = plan(DOC, owner(effective_to="2026-01-01"), mandatory(), peer)
    assert candidate.filter_mismatch and peer not in candidate.peers


def test_version_isolation_with_valid_second_version_coordinates():
    text = f"{ROOT}\n## {WHERE}\n{DEFAULT_ROW}"
    peer = evidence("filter", DEFAULT_ROW, 5, WHERE)
    second = owner()
    for claim, excerpt in [(peer, DEFAULT_ROW), (second, FORMULA)]:
        source = claim.sources[0]
        source.anchor["version_id"] = "v2"
        source.fingerprint = evidence_fingerprint(source.anchor, excerpt)
    (valid,) = plan(text, second, peer, version="v2")
    assert valid.peers == [peer] and not valid.filter_mismatch
    (mixed,) = plan(text, owner(), peer, version="v2")
    assert not mixed.peers and mixed.filter_mismatch


def test_required_placeholder_cannot_pass_sql_admission():
    row = f"| {TIME} | 必须 |"
    text = DOC.replace(EXAMPLE_ROW, row)
    (candidate,) = plan(text, owner(), evidence("filter", row, 7, WHERE), mandatory())
    assert not candidate.filter_mismatch
    assert candidate.filter_facts[0].missing_condition_label
    table = "db.tbl_a"
    catalog = PinnedZoneBCatalog.from_tables(
        [
            dict(
                table_fqn="hive." + table,
                grain_candidates=["key_col"],
                columns=["key_col", "col_a", "ts_col", "grp_col"],
            )
        ],
        b_snapshot_ref="snapshot",
    )
    physical = candidate.evidence.model_copy(
        update={
            "source_table": table,
            "source_tables": [table],
            "grain_columns": ["key_col"],
        }
    )
    proof = prove_sql_variant(physical, catalog)
    assert not proof.is_admitted
    assert any(blocker.code == "FILTER_REJECTED" for blocker in proof.blockers)


@pytest.mark.parametrize(
    "barrier", ["## only X", "## 不适用", "## x >= y", "## WHERE x", "# other"]
)
@pytest.mark.parametrize("aggregate", [False, True])
def test_intervening_scope_blocks_both_paths(barrier, aggregate):
    title, row = ("聚合方式", BODY) if aggregate else ("时间语义", NOTE)
    peer = evidence("definition" if aggregate else "filter", row, 6, title)
    (candidate,) = plan(f"{ROOT}\n{barrier}\n### {title}\n{row}", owner(), peer)
    assert not candidate.peers and not candidate.metadata


@pytest.mark.parametrize(
    "title,scope",
    [("Other", "Summary"), ("only X", "only X"), ("x ≤ y", "x ≤ y"), ("WHERE x", "WHERE x")],
)
def test_title_must_be_exact_and_unqualified(title, scope):
    peer = evidence("filter", NOTE, 5, scope)
    (candidate,) = plan(f"{ROOT}\n## {title}\n{NOTE}", owner(), peer)
    assert not candidate.peers


@pytest.mark.parametrize("prefix", ["```\n## Summary\n```", "## Summary\n\n### Other"])
def test_fenced_or_superseded_title_cannot_govern_peer(prefix):
    peer = evidence("filter", NOTE, 7, "Summary")
    (candidate,) = plan(f"{ROOT}\n{prefix}\n{NOTE}", owner(), peer)
    assert not candidate.peers


@pytest.mark.parametrize("barrier", ["Scope Beta", "Excludes X", "Filters", "JOIN t"])
@pytest.mark.parametrize("side", ["formula", "peer"])
@pytest.mark.parametrize("parent", [False, True])
@pytest.mark.parametrize("aggregate", [False, True])
def test_unknown_governing_headings_block_ownership(barrier, side, parent, aggregate):
    title, row = ("Aggregation", BODY) if aggregate else (WHERE, DEFAULT_ROW)

    def section(which, label):
        if side != which:
            return f"## {label}"
        return f"## {barrier}" + (f"\n### {label}" if parent else "")

    text = f"# {TARGET}\n{section('formula', 'Formula')}\n{FORMULA}\n"
    text += f"{section('peer', title)}\n{row}"
    scope = barrier if side == "peer" and not parent else title
    peer = evidence("definition" if aggregate else "filter", row, 5 + parent, scope)
    formula = evidence("formula", FORMULA, 3 + (parent and side == "formula"))
    (candidate,) = plan(text, formula, peer)
    assert not candidate.peers and not candidate.metadata
    assert not candidate.evidence.required_filters


@pytest.mark.parametrize("section", [f"# {TARGET}", "## Scope Beta", "## Calculation"])
def test_all_equivalent_formula_occurrences_must_share_scope(section):
    text = f"{ROOT}\n## 聚合方式\n{BODY}\n## 时间语义\n{NOTE}\n{section}\n{FORMULA}"
    meta = evidence("definition", BODY, 5, "聚合方式")
    peer = evidence("filter", NOTE, 8, "时间语义")
    (candidate,) = plan(text, owner(), evidence("formula", FORMULA, 10), meta, peer)
    assert len(candidate.corroborating) == 1
    assert bool(candidate.peers) == bool(candidate.metadata) == (section == "## Calculation")


def test_closed_sibling_with_expression_does_not_govern_later_h2_sections():
    text = f"{ROOT}\n## A = B\nC\n## 时间语义\n{NOTE}\n## 聚合方式\n{BODY}"
    note = evidence("filter", NOTE, 7, "时间语义")
    meta = evidence("definition", BODY, 9, "聚合方式")
    (candidate,) = plan(text, owner(), note, meta)
    assert candidate.peers == [note] and candidate.metadata == [meta]


@pytest.mark.parametrize(
    "case",
    [
        "valid",
        "qualified",
        "barrier",
        "competing",
        "second_root",
        "hash",
        "unit",
        "period",
        "method",
    ],
)
def test_check_routes_replays_heading_ownership(monkeypatch, case):
    section = "Scope Beta" if case == "barrier" else "Formula"
    body = BODY.replace("sum", "avg").replace("SUM", "AVG") if case == "method" else BODY
    text = f"# {TARGET}\n## {section}\n{FORMULA}\n## 聚合方式\n{body}"
    meta = evidence(
        "definition", body, 4, "聚合方式", raw="## 聚合方式\n" + body,
        unit="unit_b" if case == "unit" else "不适用",
    )
    formula_owner = owner(
        effective_from="2026-01-02" if case == "period" else None,
        **(dict(conditions=["仅计入有效记录"]) if case == "qualified" else {}),
    )
    claims = [formula_owner, meta]
    if case in ("competing", "second_root"):
        title = f"# {TARGET}" if case == "second_root" else "## Formula"
        expression = FORMULA if case == "second_root" else "SUM(col_b)"
        text += f"\n{title}\n{expression}"
        claims.append(evidence("formula", expression, 8))
    if case == "hash":
        claims[0].sources[0].fingerprint = "0" * 64

    metric = SimpleNamespace(
        kind="metric", ref="metric:a", dataset="a", payload={"expression": FORMULA}
    )
    dataset = SimpleNamespace(
        kind="dataset", payload={"source": "db.tbl_a", "grain": [], "fields": {}}
    )
    assets = {metric.ref: metric, "dataset:a": dataset}
    anchors = []
    for claim in claims:
        row = claim.sources[0]
        link = row.rules[0]
        link.update(
            rule=statement_data(claim.statement), destination="metric", target_ref=metric.ref,
            physical_identity=draft._physical_identity(assets, metric),
            asset_identity=draft.asset_identity(metric),
        )
        if claim is meta:
            link["shorthand_identity"] = draft._shorthand_identity(row, link)
        anchors.append(dict(row.anchor, source_type="zone_a", target_ref=metric.ref))
    revision = SimpleNamespace(
        evidence_items_json=json.dumps(anchors), evidence_refs_json="[]", b_snapshot_ref="b"
    )
    proposal = SimpleNamespace(project_id="demo", proposal_id="p", current_revision=1)
    db = Mock()
    db.scalar.side_effect = [revision, text]
    db.scalars.return_value = [claim.sources[0] for claim in claims]
    db.get.return_value.project_type = "warehouse"
    for name, result in {
        "_load_baseline_file_records": {}, "verify_review_evidence": {},
        "publication_closed": True, "reviewed_files": ([],), "build_assets": assets,
        "_task_targets": [], "_formula_dependencies": [],
        "analyze": {metric.ref: SimpleNamespace(sql_eligible=True)},
    }.items():
        monkeypatch.setattr(draft, name, Mock(return_value=result))
    if case in ("valid", "qualified"):
        draft.check_routes(db, proposal, [])
    else:
        with pytest.raises(draft.AppError, match="来源、规则或执行版本尚未核实"):
            draft.check_routes(db, proposal, [])


def test_competing_formulas_prevent_heading_inference():
    text = f"{ROOT}\nSUM(col_b)\n## 聚合方式\n{BODY}\n## 时间语义\n{NOTE}"
    candidates = plan(
        text,
        owner(),
        evidence("formula", "SUM(col_b)", 4),
        evidence("definition", BODY, 6, "聚合方式"),
        evidence("filter", NOTE, 9, "时间语义"),
    )
    assert len(candidates) == 2
    assert all(not c.peers and not c.metadata for c in candidates)
