"""Frozen synthetic evidence for CASE annotations and combined filter claims."""

import html
import re
import unicodedata

import pytest
from test_verified_variant_evidence import verified

from semantica_agent.modules.distillation.evidence_identity import Narrative, semantic_fingerprint
from semantica_agent.modules.distillation.native_plan import NativePlan
from semantica_agent.modules.distillation.public_projection import exposes_identifier
from semantica_agent.modules.distillation.sql_variant_admission import PinnedZoneBCatalog
from semantica_agent.modules.semantics.native import validate_tree

PAIR = ("a", "v1")
TABLE = "cat_a.db_a.tbl_a"
COLUMNS = ["col_k", "col_v", "col_t", "col_g"]
TEST = "col_k IN ('X', 'Y')"
FORMULA = f"SUM(CASE WHEN {TEST} THEN col_v ELSE 0 END)"
HEADING = "## Time semantics"
DEPENDENCY = "- Dependency field: `col_t`"
PROSE = "沿用甲段指定的区间"
FILTER = f"{HEADING}\n{DEPENDENCY}\n- {PROSE}"


def build(
    formula=FORMULA,
    conditions=(),
    exceptions=(),
    *,
    formula_fields=None,
    combined=None,
    grain=True,
    raw=None,
    dropped=(),
    rival=False,
    extras=False,
    explicit=False,
    split=False,
    owner=True,
    **changes,
):
    lines = []
    claims = []

    def add(kind, text, excerpt=None, target="metric_x", **fields):
        fields.setdefault("unit", "不适用")
        claims.append(verified(kind, text, len(lines) + 1, raw=excerpt, target=target, **fields))
        lines.extend((excerpt or text).splitlines())

    if owner:
        add(
            "formula",
            formula,
            conditions=list(conditions),
            exceptions=list(exceptions),
            **(formula_fields or {}),
        )
        add("definition", f"table: {TABLE}")
    if grain and owner:
        lines.append("## 物理粒度")
        add("definition", "col_g", grain="col_g")
    if rival:
        add("formula", "AVG(col_v)", target="metric_y")
    if combined:
        if not combined.startswith("#"):
            lines.append(HEADING)
        start = len(lines) + 1
        add(
            "filter",
            combined,
            raw,
            conditions=changes.pop("filter_conditions", [PROSE]),
            exceptions=changes.pop("filter_exceptions", []),
            **({"applicable_scope": "Time semantics"} | changes),
        )
        if split:
            first, rest = combined.split("\n", 1)
            original = claims[-1].sources[0]
            claims[-1].sources = []
            for i, excerpt in enumerate((first, rest)):
                source = verified("filter", combined, start + i, raw=excerpt).sources[0]
                source.rules = original.rules.copy()
                claims[-1].sources.append(source)
        if explicit:
            claims[-1].mapping_evidence = [dict(proposed_table_ref=TABLE, proposed_column="col_t")]
    if extras:
        add("definition", "甲项 | 甲项的定义，对应 db_a.tbl_a.col_k", target="甲项", object="甲项")
        claims[-1].mapping_evidence = [dict(proposed_table_ref=TABLE, proposed_column="col_k")]
        add("definition", "先标注甲段，再核对乙段。", target="乙项")
        peer = claims[-1]
        peer.statement = Narrative(
            statement_type="process",
            target="乙项",
            business_domain=peer.statement.business_domain,
            applicable_scope="全部",
            assertion=peer.statement.assertion,
        )
        peer.sources[0].rules = [dict(fingerprint=semantic_fingerprint(peer.statement))]
    catalog = PinnedZoneBCatalog.from_tables(
        [dict(table_fqn=TABLE, columns=COLUMNS, grain_candidates=["col_g"])],
        b_snapshot_ref="pin",
        project_id="demo",
    )
    plan = NativePlan(
        {},
        claims,
        True,
        zone_b_catalog=catalog,
        document_texts={PAIR: "\n".join(lines)},
        dropped_filter_lines={PAIR: set(dropped)},
    )
    plan.build()
    return plan


def assert_public(plan):
    assert not list(validate_tree(plan.docs, "warehouse"))
    public = []
    for path, doc in plan.docs.items():
        if path.startswith(("ontology/", "knowledge/")):
            public.append(doc)
        elif path.startswith("semantic_models/"):
            assert not exposes_identifier(doc, (*COLUMNS, *TABLE.split(".")))
            # S17.2 requires source, logical fields, grain and executable expression.sql.
            for dataset in doc["datasets"]:
                for metric in dataset["metrics"]:
                    public.append({k: v for k, v in metric.items() if k != "expression"})

    def scalars(value):
        if isinstance(value, str):
            text = unicodedata.normalize("NFKC", html.unescape(value)).casefold()
            text = re.sub(r"/\*.*?\*/|<!--.*?-->", " ", text, flags=re.S)
            yield " ".join(re.sub(r"[*`~]", "", text.replace("\\", "")).split())
        elif isinstance(value, (list, dict)):
            for child in value.values() if isinstance(value, dict) else value:
                yield from scalars(child)

    for text in scalars(public):
        assert not any(token in text for token in (*COLUMNS, *TABLE.split("."), "dependency field"))
        assert not re.search(r"\b(?:case when|then|else|in\s*\()", text.replace("_", ""), re.ASCII)


@pytest.mark.parametrize("negative", [False, True])
def test_case_materializes(negative):
    formula = FORMULA.replace("WHEN ", "WHEN NOT ") if negative else FORMULA
    conditions = [f"NOT {TEST} THEN col_v", "ELSE 0"] if negative else [TEST]
    plan = build(
        formula, conditions, [TEST if negative else "ELSE 0"], combined=FILTER, extras=True
    )
    assert not plan.review_blockers
    assert {path.split("/")[0] for path in plan.docs} == {
        "semantic_models",
        "ontology",
        "knowledge",
        "mappings",
    }
    assert plan.claims[0].ref in plan.physical
    assert plan.claims[0].statement.conditions == conditions
    (model,) = [doc for path, doc in plan.docs.items() if path.startswith("semantic_models/")]
    sql = model["datasets"][0]["metrics"][0]["expression"]["sql"]
    assert sql in {formula, formula.replace("NOT col_k IN", "col_k NOT IN")}
    assert_public(plan)


def test_pending_case_never_supplements_topic_with_sql():
    plan = build(
        conditions=[TEST],
        exceptions=["ELSE 0"],
        grain=False,
        combined=FILTER,
        applicable_scope="全部",
    )
    assert not plan.review_blockers and not plan.physical
    assert plan.claims[0].destination == "pending_metrics"
    assert any(PROSE in doc.get("markdown", "") for doc in plan.docs.values())
    assert_public(plan)


@pytest.mark.parametrize(
    "formula,conditions,exceptions",
    [
        (FORMULA, [TEST, "另附甲项"], ["ELSE 0"]),
        (FORMULA, [TEST, "条件不成立时取0 /* z = 1 */"], ["条件不成立时取0 /* z = 1 */"]),
        (FORMULA, ["col_k IN ('X',,'Y')"], []),
        (FORMULA, ["col_k IN (, 'X', 'Y')"], []),
        (FORMULA, ["col_k IN ('X', 'Y', )"], []),
        (FORMULA, [TEST + ";"], []),
        (FORMULA, [TEST + " -- comment"], []),
        (FORMULA, [TEST, "col_z = 1"], ["ELSE 0"]),
        (FORMULA, [TEST.replace("'Y'", "'Z'")], []),
        (FORMULA, ["NOT " + TEST], []),
        (FORMULA, [TEST + " THEN col_t"], []),
        (FORMULA, [TEST], ["ELSE 1"]),
        (FORMULA, [TEST], [TEST]),
        (FORMULA, [TEST], ["ELSE 0", "col_z = 1"]),
        ("SUM(col_v)", ["col_k = 1"], []),
        ("SUM(col_v)", [], ["ELSE 0"]),
        ("SUM(col_v)", ["`ELSE 0`"], []),
        (FORMULA.replace("ELSE 0", "WHEN col_k = 'Z' THEN col_v ELSE 0"), [TEST], ["ELSE 0"]),
    ],
)
@pytest.mark.parametrize("grain", [True, False])
def test_unproved_annotations_block(formula, conditions, exceptions, grain):
    plan = build(formula, conditions, exceptions, grain=grain)
    assert any(
        b["code"] == "PUBLIC_TEXT_UNSAFE" and b["location"] == "restrictions"
        for b in plan.review_blockers
    )
    assert not plan.docs and not plan.physical


@pytest.mark.parametrize(
    "conditions,exceptions",
    [
        (["另附甲项"], []),
        ([], ["另附甲项"]),
        (["仅统计甲组;排除乙项"], []),
    ],
)
@pytest.mark.parametrize("grain", [True, False])
def test_pure_prose_restrictions_on_case_formula_remain_pending(conditions, exceptions, grain):
    plan = build(FORMULA, conditions, exceptions, grain=grain)
    assert not plan.review_blockers and not plan.physical
    assert plan.claims[0].destination == "pending_metrics"
    assert plan.assets[plan.claims[0].ref].payload.get("knowledge_refs")
    assert_public(plan)


@pytest.mark.parametrize(
    "formula",
    [
        f"ROUND({FORMULA}, 2)",
        FORMULA.replace("ELSE 0", "WHEN col_k = 'Z' THEN col_v ELSE 0"),
    ],
)
def test_unannotated_round_and_multi_branch_case_still_admit(formula):
    plan = build(formula)
    assert not plan.review_blockers
    assert plan.claims[0].ref in plan.physical
    assert_public(plan)


@pytest.mark.parametrize("heading", [HEADING, "## Summary\n### Time semantics", ""])
def test_combined_filter_preserves_prose(heading):
    text = FILTER.replace(HEADING, heading).strip() + "\n- 乙段保留"
    plan = build("SUM(col_v)", combined=text, filter_exceptions=["乙段保留"])
    assert not plan.review_blockers
    assert plan.claims[-1].statement.assertion == text
    assert "col_t" in plan.restricted_identifiers
    (ontology,) = [doc for path, doc in plan.docs.items() if path.startswith("ontology/")]
    (rule,) = ontology["annotations"]["semantica"]["rules"]
    assert rule["description"] == PROSE + "\n乙段保留"
    assert rule["conditions"] == [PROSE]
    assert not plan.physical
    assert rule["exceptions"] == ["乙段保留"]
    assert_public(plan)


@pytest.mark.parametrize(
    "changes",
    [
        dict(combined=FILTER.replace("col_t", "col_z")),
        dict(combined=FILTER.replace(HEADING, "## 仅限甲组"), applicable_scope="仅限甲组"),
        dict(combined=FILTER + "\n## Summary"),
        dict(combined=FILTER + "\n" + DEPENDENCY),
        dict(combined=FILTER.replace(PROSE, "col_v")),
        dict(combined=FILTER.replace(PROSE, "col_t")),
        dict(combined=FILTER.replace(PROSE, "甲段 ELSE 0")),
        dict(combined=FILTER.replace(PROSE, "甲段 col_z")),
        dict(combined=FILTER.replace(PROSE, "z = 1")),
        dict(combined=FILTER.replace(PROSE, "SUM(col_v)")),
        dict(combined=FILTER.replace(PROSE, "tbl_a")),
        dict(filter_conditions=["col_t"]),
        dict(filter_exceptions=["z = 1"]),
        dict(owner=False),
        dict(split=True),
        dict(filter_exceptions=["ELSE 0"]),
        dict(applicable_scope="Summary"),
        dict(raw=FILTER.replace("col_t", "col_v")),
        dict(explicit=True),
        dict(rival=True),
        dict(dropped=[5]),
        dict(dropped=[6]),
        dict(dropped=[7]),
    ],
)
def test_unproved_filter_blocks(changes):
    plan = build("SUM(col_v)", **({"combined": FILTER} | changes))
    assert plan.claims[-1].blocker_code == "BUSINESS_RULE_UNSUPPORTED"
    assert not plan.physical and not plan.bindings
    assert "col_t" not in str(plan.docs)


@pytest.mark.parametrize("grain", [True, False])
@pytest.mark.parametrize(
    "formula,fields",
    [
        (FORMULA, {"assertion": "另附说明 " + FORMULA}),
        (FORMULA + " /* z = 1 */", {}),
        (FORMULA + "; SELECT 1", {}),
    ],
)
def test_annotations_require_exact_formula(formula, fields, grain):
    plan = build(formula, [TEST], ["ELSE 0"], formula_fields=fields, grain=grain)
    assert plan.review_blockers and not plan.docs and not plan.physical


@pytest.mark.parametrize("grain", [True, False])
@pytest.mark.parametrize(
    "fragment",
    [
        "THEN 1",
        "THEN 1 END",
        "WHEN TRUE THEN 1",
        "ELSE'X'",
        "ELSE/**/0",
        "ELSE\u00a00",
        "**ＥＬＳＥ** 0",
        "CASE `WHEN`",
    ],
)
def test_public_branch_fragments_block(fragment, grain):
    plan = build("SUM(col_v)", [fragment], grain=grain)
    assert plan.review_blockers and not plan.physical and not plan.docs
    plan = build(FORMULA, [fragment], grain=grain)
    assert plan.review_blockers and not plan.physical and not plan.docs
    plan = build("SUM(col_v)", formula_fields={"applicable_scope": fragment}, grain=grain)
    assert plan.review_blockers and not plan.physical and not plan.docs
    combined = FILTER.replace(PROSE, fragment)
    plan = build("SUM(col_v)", combined=combined, filter_conditions=[fragment], grain=grain)
    assert plan.review_blockers and not plan.physical and not plan.docs


@pytest.mark.parametrize("grain", [True, False])
def test_combined_filter_blocks_sql_comments(grain):
    text = "仅统计甲组 /* 备注 */"
    plan = build(
        "SUM(col_v)",
        combined=FILTER.replace(PROSE, text),
        filter_conditions=[text],
        grain=grain,
    )
    assert plan.claims[-1].blocker_code == "BUSINESS_RULE_UNSUPPORTED"
    assert not plan.physical and not plan.bindings
    assert "/*" not in str(plan.docs)


@pytest.mark.parametrize("grain", [True, False])
@pytest.mark.parametrize(
    "field",
    [
        "object",
        "applicable_scope",
        "display_label",
        "assertion",
        "unit",
        "precision",
        "grain",
    ],
)
def test_formula_public_scalars_block(field, grain):
    plan = build("SUM(col_v)", formula_fields={field: "ELSE 0"}, grain=grain)
    assert plan.review_blockers and not plan.physical and not plan.docs


@pytest.mark.parametrize("grain", [True, False])
@pytest.mark.parametrize("scope", ["全部", "Time semantics"])
@pytest.mark.parametrize(
    "changes",
    [
        dict(combined=FILTER.replace(HEADING, "## 仅限甲渠道")),
        dict(combined=FILTER.replace("col_t", "col_z")),
        dict(combined=FILTER + "\n- Dependency field: `col_v`"),
        dict(rival=True),
        dict(split=True),
        dict(dropped=True),
        dict(raw=FILTER.replace(DEPENDENCY, DEPENDENCY + "\n")),
        dict(raw=FILTER.replace(DEPENDENCY, DEPENDENCY + "\n- 仅限甲组")),
        dict(raw=FILTER + "\n- Dependency field: `col_v`"),
        dict(raw=FILTER + "\n- z = 1"),
        dict(raw=FILTER + "\n- 仅限甲组"),
        dict(filter_conditions=[PROSE, "仅限甲组"]),
        dict(filter_exceptions=["排除乙项"]),
        dict(filter_exceptions=["ELSE 0"]),
        dict(object="ELSE 0"),
    ],
)
def test_combined_filter_requires_complete_proof(scope, changes, grain):
    options = {"combined": FILTER, "applicable_scope": scope} | changes
    if options.get("dropped"):
        options["dropped"] = [6 if grain else 4]
    plan = build("SUM(col_v)", grain=grain, **options)
    assert plan.claims[-1].blocker_code == "BUSINESS_RULE_UNSUPPORTED"
    assert not plan.physical and not plan.bindings
    assert_public(plan)


@pytest.mark.parametrize("grain", [True, False])
@pytest.mark.parametrize("scope", ["全部", "Time semantics"])
@pytest.mark.parametrize(
    "text", ["必须仅统计甲组", "仅限甲组", "排除乙项", "不得包含乙项", "甲组参与统计"]
)
def test_combined_restriction_prevents_execution(text, scope, grain):
    plan = build(
        "SUM(col_v)",
        combined=FILTER.replace(PROSE, text),
        grain=grain,
        applicable_scope=scope,
        filter_conditions=[text],
    )
    assert not plan.physical and not plan.review_blockers
    assert plan.claims[0].destination == "pending_metrics"
    assert any(text in doc.get("markdown", "") for doc in plan.docs.values())
    assert_public(plan)


@pytest.mark.parametrize("scope", ["全部", "Time semantics"])
def test_grounded_exception_alone_prevents_execution(scope):
    plan = build(
        "SUM(col_v)",
        combined=FILTER,
        applicable_scope=scope,
        filter_conditions=[],
        filter_exceptions=[PROSE],
    )
    assert not plan.physical and plan.claims[0].destination == "pending_metrics"
    assert_public(plan)


@pytest.mark.parametrize(
    "text,cond",
    [
        ("时间过滤: 继承外层查询的时间范围条件", "时间过滤: 继承外层查询的时间范围条件"),
        ("时间过滤: 继承外层 WHERE 的时间范围条件", "时间过滤: 继承外层 WHERE 的时间范围条件"),
        ("时间过滤: 继承外层 WHERE 的时间范围条件", "继承外层 WHERE 的时间范围条件"),
    ],
)
def test_passive_time_inheritance_allows_execution(text, cond):
    plan = build("SUM(col_v)", combined=FILTER.replace(PROSE, text), filter_conditions=[cond])
    assert not plan.review_blockers and plan.physical
    assert_public(plan)
