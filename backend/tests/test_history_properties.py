"""S17 regressions spanning admission, approval, publication and consumption."""

from itertools import permutations, product

from native_adp_helpers import (
    MAPPING,
    ONTOLOGY,
    REVIEW,
    ZONE,
    build_release,
    commit_adp,
    data,
    native_files,
    prepare,
)
from test_cross_doc_migration import audit_statements, narrative
from test_evidence_only_release import approve, read, run, workbench
from test_native_knowledge_topics import bind, commit, propose, topic
from test_native_knowledge_topics import sources as sources
from test_native_scenarios_pending import files, root, tree
from test_native_scoped_metrics import AIRPORT, ARRIVE, DEPART, extension, roles
from test_ossie_export import URL
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.modules.builds.impacts import active_blocks
from semantica_agent.modules.distillation.semantic_extract import validate_extract
from semantica_agent.modules.semantics.mapping_types import build_assets
from semantica_agent.modules.semantics.native import validate_tree
from semantica_agent.modules.semantics.validator import validate_zone_c_document


def test_invalid_names_are_rejected_identically_before_any_write(warehouse):
    """#120 B5/N1. Tag failures on each native layer must be ordinary validation errors."""
    client = warehouse[0]
    files = native_files()
    for entry, token in product(
        files, ("!!bool abc", "!!timestamp abc", '!!int ""', "!!map [foo]")
    ):
        raw = entry["yaml_content"].splitlines()
        pos = next(i for i, line in enumerate(raw) if line.startswith("name:"))
        raw[pos] = f"name: {token}"
        body = dict(file_path=entry["file_path"], yaml_content="\n".join(raw))
        result = validate_zone_c_document(**body)
        assert not result.valid and result.issues[0].code == "SEMANTIC_INVALID_YAML"
        batch = [dict(f, **body) if f is entry else f for f in files]
        for route, payload in (("/validate", body), ("/validate-batch", {"files": batch})):
            report = data(client.post(ZONE + route, json=payload))
            assert not report["valid"] and report["issues"][0]["code"] == result.issues[0].code
        rejected = client.post(REVIEW + "/proposals", json=dict(title="批次", files=batch))
        assert rejected.status_code == 422 and rejected.json()["code"] == result.issues[0].code
        issue = rejected.json()["data"]["issues"][0]
        assert (issue["file_path"], issue["path"]) == (entry["file_path"], "$")
        page = data(client.get(ZONE + "/files"))
        assert page["current_head"] is None and page["items"]["total"] == 0
        assert data(client.get(REVIEW + "/items"))["total"] == 0


def test_binding_roles_are_independent_of_both_mapping_orders():
    """#121. An arrival and a departure use the same concept, not the same field."""
    docs = roles()
    mapping = docs[MAPPING]
    expected = build_assets(docs)
    for ref, name in ((DEPART, "departure"), (ARRIVE, "arrival")):
        asset = expected[ref]
        assert asset.payload["concept_ref"] == AIRPORT
        assert asset.field == asset.payload["role_alias"] == name
    for concepts, bindings in product(
        permutations(mapping["concept_mappings"]), permutations(extension(mapping)["bindings"])
    ):
        mapping["concept_mappings"] = list(concepts)
        extension(mapping)["bindings"] = list(bindings)
        assert not list(validate_tree(docs, "warehouse"))
        assert build_assets(docs) == expected


def test_rule_and_pending_metric_scopes_survive_reindexing_without_becoming_subtypes(warehouse):
    """e15ea9a and #122 B6. Index widths must not truncate free-form business scope."""
    client = warehouse[0]
    prepare(warehouse)
    docs = tree()
    ontology = root(docs[ONTOLOGY])
    pending = ontology["pending_metrics"]
    ontology["rules"] = rules = []
    for metric, length, width in zip(pending, (31, 32, 257), (1, 255, 256), strict=True):
        metric["scope"] = "票" * length
        rules.append(
            dict(
                ref=f"rule:air__scope_{length}",
                display_name="规" * width,
                scope=metric["scope"],
                description="核对订单编号",
                concept_refs=["concept:air__order_code"],
            )
        )
    commit_adp(client, files(docs))
    for item in rules + pending:
        page = data(client.get(ZONE + "/entities", params=dict(entity_ref=item["ref"])))
        entity = page["selected_entity"]
        assert entity["display_name"] == item["display_name"]
        assert entity["structured_payload"]["scope"] == item["scope"]
        assert entity["sub_type"] == ("pending_binding" if item in pending else None)


def test_pending_metric_cycles_and_missing_members_block_their_dependants(warehouse):
    """#122, #126. Compare editor and runtime handling with explicit path traversal."""
    docs = tree()
    pending = root(docs[ONTOLOGY])["pending_metrics"]
    refs = [item["ref"] for item in pending]
    with warehouse[2]() as db:
        for parents in product([None, *refs, "metric:air__missing"], repeat=len(refs)):
            dependencies = dict(zip(refs, parents, strict=True))
            blocked = set()
            evidence = {}
            for item in pending:
                ref = node = item["ref"]
                seen = set()
                while node in dependencies and node not in seen:
                    seen.add(node)
                    node = dependencies[node]
                if node is not None:
                    blocked.add(ref)
                item["depends_on_metrics"] = [dependencies[ref]] if dependencies[ref] else []
                evidence[ref] = dict(sources=[], payload=item)
            view = dict(project_id="proj_dw", c_commit="review", b_version="b", evidence=evidence)
            assert set(active_blocks(db, view, {})) == blocked, parents
            assert bool(list(validate_tree(docs, "warehouse"))) == bool(blocked), parents
            if not blocked:
                assets = build_assets(docs)
                assert not any(assets[ref].sql_eligible for ref in refs)


def test_replaced_evidence_never_reopens_an_older_base(warehouse, sources):
    """#124. Old workbench previews stay invalid across multiple evidence-only approvals."""
    client = warehouse[0]
    first, *updates = [sources(name) for name in ("初版", "修订", "复审", "归档")]
    commit(client, propose(client, [topic()], bind([first])))
    rid = build_release(client)
    versions = []
    for replacement in updates:
        for stale in versions:
            response = client.post(REVIEW + "/proposals", json=workbench(stale, replacement))
            assert (
                response.status_code == 409 and response.json()["code"] == "EVIDENCE_BASE_CHANGED"
            )
        current = read(client, rid)
        versions.append(current)
        draft = data(client.post(REVIEW + "/proposals", json=workbench(current, replacement)))
        approve(client, draft)
        rid = run(client)
        assert read(client, rid)["evidence_manifest"][0]["proposal_id"] == draft["proposal_id"]
        for version in versions:
            old = read(client, version["release_id"])
            assert old["evidence_base_sha256"] is None
            assert old["evidence_manifest"] == version["evidence_manifest"]


def test_each_distinct_statement_at_one_anchor_requires_its_own_verification():
    """#125 B2. Neither ordering nor duplicate mentions can compensate for omissions."""
    claims = ["订单按原价结算。", "订单按月入账。", "订单以出票日为准。"]
    items = [
        dict(
            normalized_term="订单",
            summary_claim=claim,
            section_id="sec_1",
            start_line=1,
            end_line=1,
            triage_category="DEFINITIONAL",
        )
        for claim in claims
    ]
    for order in product(range(len(items)), repeat=len(items)):
        audit = audit_statements("".join(claims), items, [items[i] for i in order])
        codes = {item["code"] for item in audit["verification_diffs"]}
        assert ("MISSING_STATEMENT" in codes) == (len(set(order)) != len(items)), order


def test_qualified_statements_cannot_be_reclassified_as_prose():
    """#125 B1. Preserve conditions through both document and synthesis admission."""
    for text, kind in product(
        ("退款不予结算。", "仅本月有效。", "本月起执行。", "Excluded orders are never settled."),
        ("skip", "process", "reference"),
    ):
        source, answer = narrative(text, kind)
        mention = source["mentions"][0]
        if kind == "skip":
            mention.update(triage_category="SKIP_DISTILL", mention_role="note")
        assert validate_extract("ADP", [source], answer)[1]
        item = dict(
            mention,
            normalized_term="订单",
            summary_claim=text,
            section_id="sec_1",
            start_line=1,
            end_line=1,
            business_domain="机票",
            applicable_scope="订单",
        )
        audit = audit_statements(text, [item], [item])
        assert "RESTRICTED_STATEMENT" in {x["code"] for x in audit["verification_diffs"]}


def test_export_preview_binds_the_download_to_the_selected_scope(warehouse):
    """#130. Try every ordered pair of scope selections against a real local release."""
    client = warehouse[0]
    prepare(warehouse)
    commit_adp(client, native_files())
    release = build_release(client)
    pins = {}
    for scope in ("bundle", "ontology", "semantic", "mapping"):
        response = client.get(URL, params=dict(release_id=release, scope=scope, preview=True))
        assert data(response)["export_scope"] == scope
        pins[scope] = response.headers["X-Archive-SHA256"]
    for scope, preview in product(pins, repeat=2):
        params = dict(scope=scope, release_id=release, expected_sha256=pins[preview])
        response = client.get(URL, params=params)
        if scope == preview:
            assert response.is_success and response.headers["content-type"] == "application/zip"
        else:
            assert response.status_code == 409 and response.json()["code"] == "EXPORT_CHANGED"
