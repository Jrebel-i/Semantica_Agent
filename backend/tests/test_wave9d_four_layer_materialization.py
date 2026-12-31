"""Wave 9D. Frozen evidence, four native layers and one reviewed release."""

import json

import pytest
import yaml
from native_adp_helpers import REVIEW, ZONE, build_release, data
from test_native_knowledge_topics import commit, decide
from test_native_knowledge_topics import sources as sources
from test_project_mcp import account, call, initialize
from test_sql_variant_integration import _publish_release
from test_wave6e_settlement import PAIR, TABLE, batch, item, narrative
from test_zone_b_publication import warehouse as warehouse
from test_zone_c_git_commit import _git_count

from semantica_agent.modules.distillation.evidence_identity import (
    evidence_fingerprint,
    semantic_fingerprint,
)
from semantica_agent.modules.distillation.evidence_ledger import Evidence, create
from semantica_agent.modules.distillation.models import DistillationProposal
from semantica_agent.modules.distillation.native_plan import NativePlan, PlanBlocker
from semantica_agent.modules.distillation.sql_variant_admission import PinnedZoneBCatalog
from semantica_agent.modules.distillation.synthesis_draft import check_routes, materialize
from semantica_agent.modules.distillation.topic_evidence import SourceSpan
from semantica_agent.modules.documents.models import ZoneADocumentVersion
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.semantics.ledger import analyze
from semantica_agent.modules.semantics.native import validate_tree

FORMULA = "SUM(raw_value)"
PREDICATE = "raw_time >= STR_TO_TIME('<time>', '%Y-%m-%d %H:%M:%S')"
EXAMPLE = f"| {PREDICATE} | example |"
REQUIRED = "| raw_level > 3 | mandatory |"
COLUMNS = ["row_key", "raw_value", "raw_time", "raw_level"]


def variant(rows, *, missing=(), grain=True):
    claims = []
    lines = []
    for kind, value in [
        ("formula", FORMULA),
        ("definition", f"table: {TABLE}"),
        ("definition", "grain: row_key"),
        ("definition", "Time: `raw_time`"),
        ("definition", "Level: `raw_level`"),
    ]:
        lines.append(value)
        claims.append(item(kind, value, len(lines), "Total"))
    lines.extend(["## WHERE", "| 条件 | 说明 |", "| --- | --- |"])
    for index, row in enumerate(rows):
        lines.append(row)
        if index not in missing:
            claims.append(item("filter", row, len(lines), "Total"))
    catalog = PinnedZoneBCatalog.from_tables(
        [dict(table_fqn=TABLE, columns=COLUMNS, grain_candidates=["row_key"] if grain else [])],
        b_snapshot_ref="frozen",
    )
    return NativePlan(
        {}, claims, True, zone_b_catalog=catalog, document_texts={PAIR: "\n".join(lines)}
    )


def test_separate_verified_roles_preserve_coordinates_and_only_compile_mandatory():
    plan = variant([EXAMPLE, REQUIRED])
    plan.build()
    metric = plan.claims[0]
    assert metric.destination == "metric", metric.reason
    assert plan.assets[metric.ref].payload["required_filters"] == ["raw_level > 3"]
    assert {(f.kind, f.spans[0].start_line) for f in metric.delivered_facts} == {
        ("example", 9),
        ("required", 10),
    }
    assert not any(path.startswith("mappings/") for path in plan.docs)


@pytest.mark.parametrize("missing", [(), (1,), (0,)])
def test_missing_or_conflicting_roles_block(missing):
    plan = variant(["| raw_level > 3 | example |", REQUIRED], missing=missing)
    plan.build()
    assert plan.claims[0].blocker_code == "FILTER_EVIDENCE_MISMATCH"
    assert not plan.docs


@pytest.mark.parametrize("quarantined", ["source", "link"])
def test_quarantine_cannot_supply_mandatory_coverage(quarantined):
    plan = variant([EXAMPLE, REQUIRED])
    source = plan.claims[-1].sources[0]
    if quarantined == "source":
        source.status = "QUARANTINED"
    else:
        source.rules[0]["status"] = "QUARANTINED"
    plan.build()
    assert plan.claims[0].blocker_code == "FILTER_EVIDENCE_MISMATCH"
    assert not plan.docs


@pytest.mark.parametrize("role", ["REQUIRED", "EXPLORATORY"])
def test_formula_receipt_cannot_reclassify_an_example(role):
    plan = variant([EXAMPLE])
    receipt = dict(
        candidate_id="metric",
        formula=FORMULA,
        formula_span=FORMULA,
        filters=[dict(kind=role, expression=PREDICATE, source_span="L9")],
    )
    plan.claims[0] = item(
        "formula", FORMULA, target="Total", raw=plan.document_texts[PAIR], items=[receipt]
    )
    plan.build()
    assert plan.claims[0].blocker_code == "FILTER_EVIDENCE_MISMATCH"
    assert not plan.docs


@pytest.mark.parametrize("kind", ["process", "definition"])
def test_explicit_name_resolves_topic_or_same_source_companion(kind):
    owner = narrative(kind) if kind == "process" else item(kind, "Level describes a group")
    link = narrative("reference", "See Level", target="Index", metric_names=["Level"])
    plan = NativePlan({}, [owner, link], True)
    plan.build()
    assert (link.destination, link.ref) == ("reference", owner.ref)


@pytest.mark.parametrize("names,detail", [(["Lev"], "absent"), (["Level", "Time"], "ambiguous")])
def test_unsettled_link_keeps_public_blocker(names, detail):
    link = narrative("reference", target="Index", metric_names=names, line=3)
    plan = NativePlan(
        {}, [narrative("process"), narrative("process", target="Time", line=2), link], True
    )
    with pytest.raises(PlanBlocker) as error:
        plan.build()
    assert error.value.code == "DEPENDENCY_AMBIGUOUS"
    assert error.value.reference_resolution == detail
    assert not plan.docs


def test_verified_inline_example_requires_complete_annotation():
    line = f"WHERE {PREDICATE} (example)"
    plan = variant([line])
    plan.build()
    metric = plan.claims[0]
    assert metric.destination == "metric", metric.reason
    assert not plan.assets[metric.ref].payload.get("required_filters")
    (fact,) = metric.delivered_facts
    assert (fact.kind, fact.predicate, fact.spans[0].start_line) == ("example", PREDICATE, 9)
    for damaged in (variant([line], missing=(0,)), variant([line + " AND raw_level > 3"])):
        damaged.build()
        assert damaged.claims[0].blocker_code == "FILTER_EVIDENCE_MISMATCH"
        assert not damaged.docs


@pytest.mark.parametrize("changes", [{"proposed_column": "missing"}, {"b_column_verified": False}])
def test_unproven_binding_rolls_back_all_layers(changes):
    plan = batch((("row_key",),), labels=("Level",), **changes)
    with pytest.raises(PlanBlocker) as blocked:
        plan.build()
    assert blocked.value.code == "MAPPING_UNPROVEN"
    assert not plan.docs and not plan.physical


def test_missing_grain_and_uncompiled_constraint_never_execute():
    for plan in (variant([EXAMPLE, REQUIRED], grain=False), variant([EXAMPLE, REQUIRED])):
        if plan.zone_b_catalog.tables[0].grain_candidates:
            plan.claims[0] = item(
                "formula", FORMULA, target="Total", conditions=["Only confirmed rows"]
            )
        plan.build()
        metric = plan.claims[0]
        assert metric.destination == "pending_metrics", metric.reason
        assert not plan.assets[metric.ref].sql_eligible
        assert not plan.physical and not any(p.startswith("semantic_models/") for p in plan.docs)


def test_contested_predicate_is_not_assigned_by_visit_order():
    plan = variant([REQUIRED])
    plan.document_texts[PAIR] += "\n## Details\nAVG(raw_value)"
    plan.claims.extend(
        [item("formula", "AVG(raw_value)", 11, "Mean"), item("filter", REQUIRED, 9, "Mean")]
    )
    plan.build()
    assert plan.claims[0].blocker_code == "AMBIGUOUS_SIBLING_OWNER"
    assert not plan.docs


def test_exact_metric_name_follows_only_its_scoped_knowledge_reference():
    plan = batch(scope="regional", labels=("Level",), mapping=False)
    plan.claims[0] = item(
        "formula",
        FORMULA,
        target="Total",
        applicable_scope="regional",
        exceptions=["Only visible values"],
    )
    plan.build()
    metric = plan.assets[plan.claims[0].ref]
    (topic,) = metric.payload["knowledge_refs"]
    link = narrative("reference", target="Index", metric_names=["Total"], line=10)
    with pytest.raises(PlanBlocker) as blocked:
        NativePlan(plan.docs, [link], True).build()
    assert blocked.value.reference_resolution == "absent"
    link.statement = link.statement.model_copy(update={"applicable_scope": "regional"})
    NativePlan(plan.docs, [link], True).build()
    assert link.ref == topic["ref"]


def test_codex_round1_counterexamples_all_fail_closed():
    # 1. Conflicting mandatory+optional Chinese labels ("可选，必填" / "可选，必需") must block.
    for note in ("可选，必填", "可选，必需", "mandatory; example"):
        plan = variant([f"| raw_level > 3 | {note} |"])
        plan.build()
        assert plan.review_blockers and not plan.physical, note

    # 2. Missing line coordinate in frozen document_lines must not execute a mandatory filter.
    plan = variant([EXAMPLE, REQUIRED])
    plan.document_lines = {
        PAIR: {
            n: SourceSpan(doc_id="a", version_id="v1", start_line=n, end_line=n)
            for n in range(1, 11)
            if n != 10
        }
    }
    plan.build()
    assert plan.review_blockers and not plan.physical

    # 3. A REQUIRED formula receipt pointing at an inline (example) line must not execute it.
    plan = variant(["raw_level > 3 (example)"])
    receipt = dict(
        candidate_id="r1",
        formula=FORMULA,
        formula_span=FORMULA,
        source_tables=[TABLE],
        grain_columns=["row_key"],
        dimensions=[],
        filters=[
            dict(
                kind="REQUIRED",
                expression="raw_level > 3",
                source_span="raw_level > 3 (example)",
            )
        ],
    )
    plan.claims[0] = item(
        "formula", FORMULA, target="Total", raw=plan.document_texts[PAIR], items=[receipt]
    )
    plan.claims = [c for c in plan.claims if c.statement.statement_type != "filter"]
    plan.build()
    assert not plan.physical or "raw_level > 3" not in (plan.physical[0].required_filters or [])

    # 4. metric_names containing any unresolved name must fail closed (never drop "Missing").
    plan = batch(scope="regional", labels=("Level",), mapping=False)
    plan.claims[0] = item(
        "formula", FORMULA, target="Total", applicable_scope="regional", exceptions=["Only visible"]
    )
    plan.build()
    partial_missing = narrative(
        "reference", target="Index", metric_names=["Total", "Missing"], line=10
    )
    partial_missing.statement = partial_missing.statement.model_copy(
        update={"applicable_scope": "regional"}
    )
    with pytest.raises(PlanBlocker) as blocked:
        NativePlan(plan.docs, [partial_missing], True).build()
    assert blocked.value.code == "DEPENDENCY_AMBIGUOUS"

    # 5. Cross-domain topic and conflicting project/release same-batch topic must not resolve.
    other_topic_docs = {
        "knowledge/other/guide.md": {
            "path": "knowledge/other/guide.md",
            "title": "Guide",
            "markdown": "# Guide\n\nDetails\n",
            "ref": "knowledge:other__guide",
            "layer": "knowledge",
        }
    }
    cross_domain = narrative("reference", target="Guide", line=10)
    cross_domain.statement = cross_domain.statement.model_copy(update={"business_domain": "demo"})
    with pytest.raises(PlanBlocker):
        NativePlan(other_topic_docs, [cross_domain], True).build()

    proc_other_proj = narrative("process", target="Guide", line=1)
    proc_other_proj.statement = proc_other_proj.statement.model_copy(
        update={"business_domain": "demo"}
    )
    proc_other_proj.sources[0].anchor["project_id"] = "proj_a"
    ref_other_proj = narrative("reference", target="Guide", line=2)
    ref_other_proj.statement = ref_other_proj.statement.model_copy(
        update={"business_domain": "demo"}
    )
    ref_other_proj.sources[0].anchor["project_id"] = "proj_b"
    with pytest.raises(PlanBlocker):
        NativePlan({}, [proc_other_proj, ref_other_proj], True).build()

    # 6. Explicit unverified b_column_verified (False/None) must fail closed.
    bad_map = batch(labels=("Level",), proposed_column="raw_time")
    for ev in bad_map.claims[-2].mapping_evidence:
        ev["b_column_verified"] = None
    with pytest.raises(PlanBlocker) as blocked_map:
        bad_map.build()
    assert blocked_map.value.code == "MAPPING_UNPROVEN"


PROCEDURE = "Check the level before recording the result."
DEFINITION = "Level describes a group."
FQN = "hive.demo.records"


def _merge(db, run, doc, statement, excerpt, *, binding=False):
    line = doc.normalized_text.splitlines().index(excerpt) + 1
    anchor = dict(
        project_id=run.project_id,
        doc_id=doc.doc_id,
        version_id=doc.version_id,
        parser_version=doc.parser_version,
        section_id=json.loads(doc.lines_json)[line - 1]["section_id"],
        start_line=line,
        end_line=line,
    )
    key = semantic_fingerprint(statement)
    mention = dict(mention_id=key)
    if binding:
        mention["physical_candidates"] = [
            dict(proposed_table_ref=FQN, proposed_column="raw_level", b_column_verified=True)
        ]
    link = dict(
        rule=statement.model_dump(),
        fingerprint=key,
        mention_ids=[key],
        status="MERGED",
        reason="verified",
        physical_evidence=[],
        destination={"formula": "metric_candidate", "process": "topic"}.get(
            statement.statement_type, "rule"
        ),
    )
    db.add(
        Evidence(
            run_id=run.run_id,
            fingerprint=evidence_fingerprint(anchor, excerpt),
            anchor=anchor,
            mentions=[mention],
            status="MERGED",
            required=True,
            reason="verified",
            rules=[link],
        )
    )


def test_four_layers_share_approval_commit_release_and_mcp_view(warehouse, sources):
    client, gateway, factory, _ = warehouse
    gateway.tables_rows = [
        dict(
            gateway.tables_rows[0],
            table_id=1,
            database_name="demo",
            table_name="records",
            column_name=name,
            seq_no=i,
            grain="row_key",
            partition_column_list="raw_time",
            data_type="BIGINT" if name == "raw_value" else "VARCHAR",
        )
        for i, name in enumerate(COLUMNS, 1)
    ]
    declarations = [f"table: {FQN}", "grain: row_key", "Time: `raw_time`", "Level: `raw_level`"]
    required = "| raw_level = 'A' | mandatory |"
    binding = f"{DEFINITION} Level maps to {FQN}.raw_level."
    document = "\n".join(
        [
            binding,
            PROCEDURE,
            *declarations,
            "## WHERE",
            "| 条件 | 说明 |",
            "| --- | --- |",
            EXAMPLE,
            required,
        ]
    )
    frozen, user, version = _publish_release(warehouse, document, FORMULA)
    with factory.begin() as db:
        doc = db.get(ZoneADocumentVersion, version)
        total, level = runs = [
            create(
                db, user_id=user, task_id="layers", frozen=frozen, target=name, source="migration"
            )
            for name in ("Total", "Level")
        ]
        for run in runs:
            run.phase = "merged"
        for kind, text in [
            ("formula", FORMULA),
            *(("definition", d) for d in declarations),
            ("filter", EXAMPLE),
            ("filter", required),
        ]:
            _merge(db, total, doc, item(kind, text, target="Total").statement, text)
        _merge(db, level, doc, item("definition", DEFINITION).statement, binding, binding=True)
        _merge(db, level, doc, narrative("process", PROCEDURE).statement, PROCEDURE)
        materialize(db, total, settings=client.app.state.settings, user_id=user)
        pid = total.proposal_id
        assert pid and level.proposal_id == pid, [run.blocker for run in runs]
        check_routes(db, db.get(DistillationProposal, pid), runs)
    proposal = data(client.get(f"{REVIEW}/items/{pid}"))
    docs = {f["file_path"]: f["structured_doc"] for f in proposal["files"]}
    assert {p.split("/")[0] for p in docs} == {
        "ontology",
        "semantic_models",
        "mappings",
        "knowledge",
    }
    assert not list(validate_tree(docs, "warehouse"))
    with factory() as db:
        assets = analyze(
            db,
            db.get(Project, "proj_dw"),
            docs,
            frozen["b_snapshot_ref"],
            current_tree=False,
            include_yaml=False,
        )
    (metric,) = [a for a in assets.values() if a.kind == "metric"]
    assert metric.sql_eligible and metric.payload["required_filters"] == ["raw_level = 'A'"]
    (mapping,) = [d for p, d in docs.items() if p.startswith("mappings/")]
    (bound,) = mapping["nonportable_extensions"][0]["data"]["bindings"]
    assert bound["fields"][0].endswith(".raw_level")
    denied = decide(client, proposal, None)
    assert denied.status_code == 409 and denied.json()["code"] == "TOPIC_DISCLOSURE_REQUIRED"
    assert not data(client.get(f"{REVIEW}/items/{pid}"))["decisions"]
    commit(client, proposal)
    assert _git_count(client.app.state.settings.resolved_zone_c_git_root / "proj_dw") == 1
    release = build_release(client)
    published = data(client.get(ZONE + "/published", params={"release_id": release}))
    assert {metric.ref, bound["ref"], bound["concept_ref"]} <= {
        a["entity_ref"] for a in published["items"]
    }
    url = "/mcp/proj_dw"
    headers = initialize(client, account(client, project="proj_dw")[0], url)
    for ref in (metric.ref, bound["ref"], bound["concept_ref"]):
        result = call(client, headers, url=url, query=ref, zones=["C"])
        hit = next(h for h in result["structuredContent"]["c_zone_hits"] if h["entity_ref"] == ref)
        read = call(
            client,
            headers,
            "read_knowledge_doc",
            url,
            zone="C",
            path=hit["source_path"],
            anchor=ref,
        )
        assert not read["isError"]
        body = yaml.safe_load(read["content"][0]["text"])
        assert body["ref"] == ref
        if ref == metric.ref:
            assert body["expression"]["sql"] == FORMULA
        elif ref == bound["ref"]:
            assert body["fields"] == bound["fields"]
        else:
            (link,) = body["references"]
            topic = call(
                client,
                headers,
                "read_knowledge_doc",
                url,
                zone="C",
                path=link["source_path"],
                anchor=link["anchor"],
            )
            assert not topic["isError"] and PROCEDURE in str(topic["content"])
