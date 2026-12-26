"""Run with PYTHONPATH=backend/src against either checkout. No gateway or database."""

import argparse
from types import SimpleNamespace

from bench_common import measure
from semantica_agent.modules.distillation.evidence_identity import Rule, semantic_fingerprint
from semantica_agent.modules.distillation.native_plan import Claim, NativePlan
from semantica_agent.modules.distillation.sql_variant_admission import (
    PinnedTableProof,
    PinnedZoneBCatalog,
    SqlVariantEvidence,
    prove_sql_variant,
)
from semantica_agent.modules.distillation.sql_variant_plan import (
    VariantRow,
    document_variants,
    supported_dimensions,
    variant_siblings,
)
from semantica_agent.modules.distillation.statement_identity import same_metric
from semantica_agent.modules.semantics.mapping_types import MappingAsset
from semantica_agent.modules.semantics.native import validate_tree

FORMULA = "SUM(CASE WHEN Category IN ('A', 'B') THEN Amount ELSE 0 END)"


def structured_claim(index, table):
    rule = Rule(
        target=f"合计{index}",
        business_domain="统计",
        object="事件",
        applicable_scope="全部",
        effective_from=None,
        effective_to=None,
        statement_type="formula",
        assertion=FORMULA,
        formula=FORMULA,
        unit="元",
        precision="不适用",
        grain="不适用",
        conditions=[],
        exceptions=[],
    )
    item = dict(
        candidate_id=f"r{index}",
        formula=FORMULA,
        formula_span=FORMULA,
        source_tables=[table],
        grain_columns=["EventID"],
        dimensions=["Category"],
    )
    source = SimpleNamespace(
        anchor=dict(
            project_id="p", doc_id="d", version_id="v1", start_line=index + 1, end_line=index + 1
        ),
        rules=[dict(fingerprint=semantic_fingerprint(rule), physical_evidence=[item])],
    )
    return Claim(rule, [source])


def mappings(fields):
    assets = {}
    for name in fields:
        concept = f"concept:demo__{name}"
        for kind, payload in (
            ("concept", dict(ontology="demo")),
            ("binding", dict(ontology="demo", fields=[f"events.{name}"], concept_ref=concept)),
        ):
            ref = f"{kind}:demo__{name}"
            assets[ref] = MappingAsset(
                ref=ref,
                name=name,
                kind=kind,
                file_path="demo",
                yaml_content="",
                payload=payload,
                dataset="demo.events" if kind == "binding" else None,
            )
    return assets


def renamed_concepts(size, repeat):
    """Reattach up to 16 renamed boundaries to a frozen tree with one rule per concept."""

    def definition(i):
        return Rule(
            target=f"订单品类{i}",
            display_label=f"原分类{i}",
            business_domain="交易",
            object="交易品类",
            applicable_scope="订单范围",
            effective_from=None,
            effective_to=None,
            statement_type="definition",
            assertion=f"订单范围内的交易品类{i}指有效记录。",
            formula=None,
            unit="不适用",
            precision="不适用",
            grain="不适用",
            conditions=[],
            exceptions=[],
        )

    definitions = [definition(i) for i in range(size)]
    frozen = NativePlan({}, [Claim(r) for r in definitions], False)
    frozen.build()
    assert not list(validate_tree(frozen.docs, "knowledge_only"))
    boundaries = [
        r.model_copy(
            update=dict(
                display_label=f"业务分类{i}",
                statement_type="boundary",
                applicable_scope="活跃订单",
                assertion=f"品类{i}排除取消订单。",
            )
        )
        for i, r in enumerate(definitions[:16])
    ]

    def plan():
        current = NativePlan(frozen.docs, [Claim(r) for r in boundaries], False)
        current.build()
        return current

    def result(current):
        assert len(current.owner("交易")[1]["ontology"]) == size
        assert all(c.destination == "rule" for c in current.claims)
        return current.docs, [c.ref for c in current.claims]

    measure(f"variants_renamed_concepts_{size}", plan, samples=repeat, result=result)


def run(size, repeat):
    def sample(name, action, result=None, batch=1):
        return measure(
            f"variants_{name}_{size}", action, samples=repeat, result=result, batch=batch
        )

    columns = ["EventID", "Amount", "Category", "DayKey"]
    rows = [
        dict(table_fqn=f"hive.dw.events_{i}", columns=columns, grain_candidates=["EventID"])
        for i in range(size)
    ]
    target = rows[-1]["table_fqn"]
    for catalog in ("hive", "lake"):
        rows.append(dict(table_fqn=f"{catalog}.dw.shared", columns=columns))
    rows.append(dict(table_fqn="hive.dw.hidden", query_policy="lineage_only"))

    def pin():
        return PinnedZoneBCatalog.from_tables(rows, b_snapshot_ref="b")

    def cold():
        snapshot = pin()
        return snapshot, snapshot.resolve_table(target)

    sample("pin_and_resolve", cold, lambda pair: [v.model_dump() for v in pair])
    snapshot = pin()
    refs = [target.upper(), target[5:], "dw.shared", "dw.hidden", "dw.missing"]
    sample(
        "resolve",
        lambda: [snapshot.resolve_table(r) for r in refs],
        lambda matches: [m.model_dump() for m in matches],
        batch=max(1, 128 // size),
    )
    fields = [f"col{i}" for i in range(size)]
    wide = PinnedTableProof(table_fqn=target, columns=[f.upper() for f in fields])
    sample(
        "column_casing",
        lambda: [wide.exact_column_name(f) for f in fields],
        batch=max(1, 128 // size),
    )
    assets = mappings(fields)
    dimensions = sample(
        "dimensions",
        lambda: supported_dimensions(assets, "demo", "events", fields),
        batch=max(1, 128 // size),
    )
    assert dimensions == [f"concept:demo__{f}" for f in fields]

    evidence = SqlVariantEvidence(
        domain="统计",
        metric_name="合计",
        formula=FORMULA,
        source_table=target,
        grain_columns=["EventID"],
        dimension_columns=["Category"],
        required_filters=["DayKey > 0"],
        logical_field_map={"Amount": "total", "Category": "kind"},
    )
    missing = evidence.model_copy(
        update=dict(source_table="dw.missing", source_tables=["dw.missing"])
    )
    for name, value in (("prove", evidence), ("missing", missing)):
        proof = sample(
            name, lambda item=value: prove_sql_variant(item, snapshot), lambda p: p.model_dump()
        )
        assert (proof["admitted"] is not None) == (name == "prove")
    claims = [structured_claim(i, target) for i in range(size)]
    sample(
        "document",
        lambda: document_variants(claims, "", {}, {}),
        lambda result: [(c.ambiguous, c.evidence.model_dump()) for c in result[0]],
    )
    owners, _ = document_variants(claims, "", {}, {})
    targets = {c.statement.target.casefold() for c in claims}
    peers, filters = [], []
    for i, claim in enumerate(claims):
        text = f"Category = '{i}'"
        filters.append(VariantRow(i + 1, [text], predicate=text, filter_kind="required"))
        update = dict(statement_type="filter", assertion=f"| {text} |", formula=None)
        peers.append(Claim(claim.statement.model_copy(update=update), claim.sources))
    sample(
        "siblings",
        lambda: list(variant_siblings(peers, owners, targets, filters)),
        lambda rows: [(row.line, owner.claim.statement.target) for _, row, (owner,) in rows],
    )

    def plan():
        claim = structured_claim(0, target)
        candidate = NativePlan({}, [claim], True, zone_b_catalog=snapshot)
        candidate.build()
        assert claim.destination == "metric"
        return candidate.docs

    sample("native_plan", plan)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeat", type=int, default=5)
    parser.add_argument("--size", type=int, nargs="+", default=[1, 64, 1024])
    parser.add_argument(
        "--concepts", action="store_true", help="Run only cross-document concept binding."
    )
    args = parser.parse_args()
    if min(args.size) < 1 or args.repeat < 1:
        parser.error("size and repeat must be positive")
    if args.concepts:
        for n in args.size:
            renamed_concepts(n, args.repeat)
        raise SystemExit(0)
    rule = structured_claim(0, "hive.dw.events").statement
    payload = dict(unit=rule.unit, description=FORMULA + "\nscope", expression=dict(sql=FORMULA))
    metric = SimpleNamespace(dataset="demo.events", payload=payload)
    same = measure(
        "variants_identity",
        lambda: same_metric(rule, metric, "scope", {}),
        samples=args.repeat,
        batch=8,
    )
    assert same
    for n in args.size:
        run(n, args.repeat)
