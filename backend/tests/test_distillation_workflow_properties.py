"""S11 and S16 regressions at the service, HTTP, and persistent ledger boundaries."""

from datetime import UTC, datetime
from itertools import combinations, product
from operator import ge, gt, le, lt

import pytest
import test_pg_store as store
import z3
from native_adp_helpers import native_files
from sqlalchemy import event, select
from sqlalchemy.orm import Session
from test_budget_ledger import engine as engine
from test_build_sources import prepare_warehouse
from test_distillation_scans import window
from test_document_snapshots import kb as kb
from test_evidence_identity import ANCHOR, TEXT
from test_invariant_proofs import prove
from test_join_proofs import release
from test_query_mapping import SALES
from test_review_batch import ROOT, decision, detail
from test_synthesis_router import published as published
from test_synthesis_tasks import TASKS, ok
from test_wave_f_reduce_and_preview import Journal, rule
from test_zone_b_publication import warehouse as warehouse
from test_zone_c_git_commit import ITEMS
from test_zone_c_git_commit import manual_revision as manual_revision

from semantica_agent.modules.distillation import evidence_ledger as ledger
from semantica_agent.modules.distillation.evidence_identity import classify, evidence_fingerprint
from semantica_agent.modules.distillation.feedback import Feedback
from semantica_agent.modules.distillation.semantic_reduce import (
    _bucket_proven_conflicts,
    _disjoint,
    _groups,
    _overlap_pairs,
    reduce_rules_v2,
)

sandbox_pg = store.sandbox_pg
stores = store.stores


def test_history_counts_only_distinct_new_sources_and_never_keeps_literals(warehouse):
    # #59 3d9732d. Duplicating an old or a new row never reaches the threshold.
    client, _, factory, _ = warehouse
    prepare_warehouse(warehouse)
    release(warehouse)
    params = dict(**window(), min_frequency=3)
    url = "/api/v1/distillation/proj_dw/coldstart/scan"

    def scan(*ids):
        records = [
            dict(
                occurred_at=datetime.now(UTC).isoformat(),
                dialect="Doris",
                source_id=f"req-{i}",
                sql=f"SELECT SUM(net_sales_amt) AS custom_name_{i} "
                f"FROM {SALES} WHERE os_type='private-{i}'",
            )
            for i in ids
        ]
        response = client.post(url, json=dict(params, records=records))
        assert all(t not in response.text for t in ("custom_name_", "private-", "SELECT SUM"))
        return ok(response)

    for count in (1, 2, 4):
        report = scan(*([1, 2] * count))
        assert (report["queued"], report["skipped"], report["deduplicated"]) == (
            0,
            2,
            2 * count - 2,
        )
    assert scan(1, 2, 1, 3)["queued"] == 1
    for fresh in ([], [4], [4, 5]):
        report = scan(3, 2, 1, *fresh, *fresh)
        assert (report["queued"], report["skipped"]) == (0, len(fresh))
    with factory() as db:
        item = db.scalars(select(Feedback).filter_by(channel="coldstart")).one()
        assert item.trigger_count == 3
        assert all(t not in str(item.details) for t in ("custom_name_", "private-", "SELECT SUM"))


def test_history_frequency_uses_half_open_instants_regardless_of_offset(warehouse):
    # #59. Jan 1 to Mar 31 spans exactly 90 days in a leap year.
    client = warehouse[0]
    prepare_warehouse(warehouse)
    release(warehouse)
    url = "/api/v1/distillation/proj_dw/coldstart/scan"
    starts = ("2024-01-01T00:00:00Z", "2023-12-31T16:00:00-08:00")
    ends = ("2024-03-31T00:00:00Z", "2024-03-31T08:00:00+08:00")
    records = [
        dict(
            source_id=key,
            occurred_at=instant,
            dialect="Doris",
            sql=f"SELECT SUM(net_sales_amt) FROM {SALES} WHERE os_type='sample'",
        )
        for key, instant in (
            ("before", "2024-01-01T07:59:59.999999+08:00"),
            ("first", starts[0]),
            ("first", starts[1]),
            ("last", "2024-03-30T15:59:59.999999-08:00"),
            ("after", ends[1]),
        )
    ]
    body = dict(
        authorized=True, limit=1, records=records, min_frequency=3, start=starts[1], end=ends[1]
    )
    for start, end in product(starts, ends):
        report = ok(client.post(url, json=dict(body, start=start, end=end)))
        assert (report["scanned"], report["deduplicated"], report["queued"]) == (3, 1, 0)
    for change in (dict(start="2024-01-01T00:00:00"), dict(end="2024-03-31T00:00:00.000001Z")):
        assert client.post(url, json=dict(body, **change)).status_code == 422
    assert ok(client.post(url, json=dict(body, min_frequency=2)))["queued"] == 1


@store.pytestmark
@pytest.mark.parametrize("view", ("queue", "detail"))
def test_review_keeps_one_snapshot_during_draft_edit(sandbox_pg, stores, view):
    client = sandbox_pg[0]
    engine = client.app.state.engine
    root = f"/api/v1/distillation/{stores[0]}"
    proposal = dict(title="初稿", files=[native_files()[0]])
    saved = ok(client.post(root + "/proposals", json=proposal))
    item = f"{root}/items/{saved['proposal_id']}"
    path = item if view == "detail" else root + "/items?keyword=初稿"
    before = ok(client.get(path))
    changed = False

    def edit(conn, cursor, sql, params, context, many):
        nonlocal changed
        if not changed and "FROM distillation_proposals" in sql:
            changed = True
            result = ok(client.patch(item + "/draft", json=dict(expected_revision=1, title="定稿")))
            assert result["current_revision"] == 2

    event.listen(engine, "after_cursor_execute", edit)
    try:
        during = ok(client.get(path))
    finally:
        event.remove(engine, "after_cursor_execute", edit)
    after = ok(client.get(path))
    assert changed and before != after
    assert during == before


@store.pytestmark
@pytest.mark.parametrize(
    "first,second",
    [
        *product(("edit", "reopen"), ("edit", "reject", "approve")),
        ("reject", "reopen"),
        ("approve", "reopen"),
    ],
)
def test_review_response_ends_at_its_own_write(sandbox_pg, stores, monkeypatch, first, second):
    # #94. The next editor can commit before this request returns. Even timestamps may tie.
    from semantica_agent.modules.distillation import usecases

    now = datetime.now(UTC)
    monkeypatch.setattr(usecases, "_utc_now", lambda value=None: now)
    client = sandbox_pg[0]
    root = f"/api/v1/distillation/{stores[0]}"
    draft = ok(client.post(root + "/proposals", json=dict(title="起稿", files=[native_files()[0]])))
    path = f"{root}/items/{draft['proposal_id']}"

    def write(action, revision):
        body = dict(expected_revision=revision)
        if action == "edit":
            return ok(client.patch(path + "/draft", json=dict(body, title=f"编辑 {revision}")))
        if action == "reopen":
            return ok(client.post(path + "/reopen", json=body))
        body.update(
            action=action, comment="复核", expected_manifest_sha256=draft["manifest_sha256"]
        )
        return ok(client.post(path + "/decide", json=body))

    if first == "reopen":
        write("reject", 1)
    revision = 2 if first in ("edit", "reopen") else 1
    later = []
    pending = iter([second])

    def follow_up(db):
        if db.get_bind() is client.app.state.engine and (action := next(pending, None)):
            later.append(write(action, revision))

    event.listen(Session, "after_commit", follow_up)
    try:
        response = write(first, 1)
    finally:
        event.remove(Session, "after_commit", follow_up)
    current = ok(client.get(path))
    assert later == [current]
    assert response["current_revision"] == revision
    assert response["revisions"] == current["revisions"][:revision]
    status = {"approve": "approved", "reject": "rejected"}
    for item, action in ((response, first), (current, second)):
        assert item["status"] == status.get(action, "pending_review")
        assert bool(item["commit_job_id"]) == (action == "approve")
    initial = ["reject"] if first == "reopen" else []
    expected = initial + ([] if first == "edit" else [first])
    assert [d["action"] for d in response["decisions"]] == expected
    if second != "edit":
        expected.append(second)
    assert [d["action"] for d in current["decisions"]] == expected


@store.pytestmark
def test_failed_review_response_keeps_damage_but_no_approval_or_commit(sandbox_pg, monkeypatch):
    from test_postgres_projects import _damaged_release

    from semantica_agent.core.errors import AppError
    from semantica_agent.modules.builds.impacts import entries, impacts
    from semantica_agent.modules.distillation import usecases
    from semantica_agent.modules.jobs.models import BackgroundJob
    from semantica_agent.modules.semantics.models import ZoneCCommitRun

    pid = "review_rollback"
    engine, view, ref = _damaged_release(sandbox_pg, pid, "release_rollback")
    client = sandbox_pg[0]
    root = f"/api/v1/distillation/{pid}"
    draft = ok(client.post(root + "/proposals", json=dict(title="回滚", files=[native_files()[0]])))
    path = f"{root}/items/{draft['proposal_id']}"

    def failed_delivery(session, *args, **kwargs):
        impacts(session, view, {ref: [("evidence_damaged", "s")]})
        raise AppError.conflict("STALE_DELIVERY", "发布状态已变更")

    with monkeypatch.context() as patch:
        patch.setattr(usecases, "revision_delivery", failed_delivery)
        payload = decision(draft)
        payload.pop("proposal_id")
        failed = client.post(path + "/decide", json=payload)
    assert failed.status_code == 409 and failed.json()["code"] == "STALE_DELIVERY"
    assert ok(client.get(path)) == draft
    with Session(engine) as db:
        assert not db.scalar(select(BackgroundJob).filter_by(project_id=pid, kind="zone_c_commit"))
        assert not db.scalar(select(ZoneCCommitRun).filter_by(project_id=pid))
        (damage,) = entries(db, view).values()
        assert damage["cause_code"] == "evidence_damaged" and damage["ref"] == ref


def test_queue_and_history_match_each_persisted_review_revision(manual_revision):
    client, _, draft = manual_revision
    pid = draft["proposal_id"]
    path = f"{ITEMS}/{pid}"
    saved = [detail(client, draft)]
    for reason in ("保留首轮证据", "复核口径"):
        change = dict(expected_revision=len(saved), decision_rationale=reason)
        written = ok(client.patch(path + "/draft", json=change))
        current = detail(client, draft)
        assert current == written and current["decision_rationale"] == reason
        (card,) = ok(client.get(ITEMS, params={"keyword": pid}))["items"]
        assert card == {k: current[k] for k in card}
        saved.append(current)
    assert [r["revision"] for r in current["revisions"]] == [1, 2, 3]
    for snapshot, record in zip(saved, current["revisions"], strict=True):
        revision = ok(client.get(f"{path}/revisions/{record['revision']}"))
        assert record == snapshot["revisions"][-1]
        expected = snapshot | record  # created_at belongs to the revision.
        assert revision == {k: expected[k] for k in revision}


def test_required_items_remain_mandatory_under_every_proper_subset(manual_revision):
    # #62 a019195. Removing and downgrading a required row are equally invalid.
    client, _, draft = manual_revision
    path = f"{ITEMS}/{draft['proposal_id']}/draft"
    pending = [dict(item_id=f"q{i}", description=f"核对证据{i}") for i in range(3)]
    saved = ok(client.patch(path, json=dict(expected_revision=1, pending_items=pending)))
    revision = saved["current_revision"]
    for size in range(len(pending)):
        for kept in combinations(pending, size):
            downgraded = [dict(r, required=r in kept) for r in pending]
            for changes in (list(kept), downgraded):
                body = dict(expected_revision=revision, pending_items=changes)
                assert client.patch(path, json=body).status_code == 409
    assert detail(client, draft)["current_revision"] == revision
    result = ok(client.post(ROOT + "/batch-decision", json=dict(items=[decision(saved)])))
    assert not result["items"][0]["ok"]


@pytest.mark.parametrize("first", ("approve", "reject"))
def test_a_revision_has_at_most_one_decision_across_all_batch_orders(manual_revision, first):
    # #62 a019195 / #75 7d46c12. Same-revision opposite decisions cannot both succeed.
    client, _, draft = manual_revision
    approve = decision(detail(client, draft))
    actions = {"approve": approve, "reject": dict(approve, action="reject", comment="缺少原文")}

    def decide(*order):
        return client.post(ROOT + "/batch-decision", json=dict(items=[actions[k] for k in order]))

    for order in product(actions, repeat=2):
        assert decide(*order).status_code == 422
    assert ok(decide(first))["items"][0]["ok"]
    initial = detail(client, draft)
    for action in actions:
        assert not ok(decide(action))["items"][0]["ok"]
        current = detail(client, draft)
        assert current["commit_job_id"] == initial["commit_job_id"]
        assert [d["action"] for d in current["decisions"]] == [first]


def test_physical_evidence_never_merges_projects_or_excludes_a_negation():
    # #81 a463055. The same context with a new mention ID is the same physical source.
    keys = set()
    for values in product(("1", "2"), repeat=5):
        scope = dict(
            zip(
                ("project_id", "doc_id", "version_id", "parser_version", "section_id"),
                values,
                strict=True,
            )
        )
        for pos in (0, 2):
            row = dict(ANCHOR, **scope, start_offset=pos, end_offset=pos + len(TEXT))
            key = evidence_fingerprint(row, TEXT)
            assert key not in keys and key == evidence_fingerprint(
                dict(row, mention_id="other"), TEXT
            )
            keys.add(key)
            with pytest.raises(ValueError):
                evidence_fingerprint(dict(row, end_offset=row["end_offset"] + 1), TEXT)
    for kind, role, field, restriction in product(
        ("SKIP_DISTILL", "SCENARIO_CONTEXT"),
        ("note", "context"),
        ("summary_claim", "applicable_scope", "text"),
        ("不包括赠票", "仅限会员", "x <= 0", "unless approved"),
    ):
        item = dict(
            triage_category=kind,
            mention_role=role,
            business_domain="财务",
            applicable_scope="境内",
            summary_claim="报表展示",
            normalized_term="净额",
        )
        assert classify(item, "报表展示")[0] == "EXCLUDED"
        fields = dict(item, text="报表展示")
        fields[field] = restriction
        text = fields.pop("text")
        assert classify(fields, text)[0] == "PENDING"


def test_coverage_counts_physical_locations_regardless_of_mention_or_rule_multiplicity(engine):
    # #81 and Wave F. One rule can cover several mentions, quarantine retains each mention.
    statuses = ("MERGED", "VERIFIED", "PENDING", "CONFLICTED", "EXCLUDED", "QUARANTINED")
    with Session(engine) as db, db.begin():
        for i, states in enumerate(product(statuses, repeat=3)):
            run = ledger.create(
                db,
                user_id="u",
                task_id=f"t{i}",
                target="订单",
                source="migration",
                frozen={"project_id": "p"},
            )
            isolated = [j for j, state in enumerate(states, 1) if state == "QUARANTINED"]
            if isolated:
                run.config = {"partial_quarantine_enabled": True}
            for j, status in enumerate(states):
                mentions = [dict(mention_id=f"m{n}") for n in range(j + 1)]
                link = dict(
                    fingerprint="shared",
                    status=status,
                    reason="已复核",
                    destination="rule",
                    target_ref="rule:demo__advisory",
                    asset_identity="a" * 64,
                    rule=dict(statement_type="definition"),
                    mention_ids=[m["mention_id"] for m in mentions],
                )
                db.add(
                    ledger.Evidence(
                        run_id=run.run_id,
                        fingerprint=str(j),
                        anchor={},
                        mentions=mentions,
                        status=status,
                        required=status != "EXCLUDED",
                        reason="核对",
                        rules=[link] if status == "MERGED" else [],
                    )
                )
            result = ledger.coverage(db, run.run_id)
            n = 3 - states.count("EXCLUDED")
            merged = states.count("MERGED")
            assert (result["raw_mentions"], result["unique_rules"], result["denominator"]) == (
                6,
                int(merged > 0),
                n,
            )
            assert result["merge_rate"] == (merged / n if n else None)
            assert result["verification_rate"] == (
                (merged + states.count("VERIFIED")) / n if n else None
            )
            assert result["quarantined_count"] == len(isolated)
            assert result["quarantined_statements"] == sum(isolated)
            assert result["routed_statements"] == merged
            assert result["required_statements"] == merged + sum(
                j for j, state in enumerate(states, 1) if state not in ("MERGED", "EXCLUDED")
            )
            assert result["blocked"] == (not merged or merged + len(isolated) != n)
            if isolated:
                run.config = {}
                assert ledger.coverage(db, run.run_id)["blocked"]


def test_numeric_conflict_is_exact_for_symbolic_decimal_endpoints():
    # Scale all finite decimals to integers. Doubling also represents every midpoint.
    a, b, c, d = z3.Ints("a b c d")

    def check(lowers, uppers):
        bounds = [("金额", op, x) for op, x in lowers + uppers]
        # One-sided constraints on unrelated fields cannot empty this interval.
        bounds += [("数量", ">", c), ("税率", "<", d)]
        feasible = z3.And(
            *(
                2 * x + int(lo == ">") <= 2 * y - int(hi == "<")
                for (lo, x), (hi, y) in product(lowers, uppers)
            )
        )
        prove(lambda: z3.Xor(_disjoint(bounds), feasible))

    for lo, hi in product((">", ">=", "≥"), ("<", "<=", "≤")):
        check([(lo, a)], [(hi, b)])
    for lo1, lo2, hi1, hi2 in product((">", ">="), (">", ">="), ("<", "<="), ("<", "<=")):
        check([(lo1, a), (lo2, b)], [(hi1, c), (hi2, d)])


def test_large_group_buckets_mark_exactly_the_rules_in_an_incompatible_pair():
    # 52c023c. Three endpoints require at most three distinct ordered values.
    signs = {">": gt, ">=": ge, "≥": ge, "<": lt, "<=": le, "≤": le}
    cases = [
        (rule(assertion=f"金额{op}{bound}"), {x for x in range(-3, 4) if compare(x, 2 * bound)})
        for (op, compare), bound in product(signs.items(), (-1, 0, 1))
    ]
    for sample in product(cases, repeat=3):
        rules, points = zip(*sample, strict=True)
        conflicts = set()
        for i, j in combinations(range(3), 2):
            if points[i].isdisjoint(points[j]):
                conflicts.update((i, j))
        for tiled in (False, True):
            assert _bucket_proven_conflicts(range(3), rules, tiled=tiled) == conflicts


def test_validity_groups_cover_exactly_the_connected_intervals_and_overlap_pairs():
    # #82 52dbac1. Six dates realize every ordering of the endpoints of three rules.
    dates = [None, *(f"{y:04d}-01-01" for y in range(1, 6)), "9999-12-31"]
    intervals = [
        rule(effective_from=a, effective_to=b)
        for a, b in product(dates, repeat=2)
        if not a or not b or a <= b
    ]
    for rules in product(intervals, repeat=3):
        order = sorted(range(3), key=lambda k: rules[k].effective_from or "")
        expected = [
            (a, b)
            for a, b in combinations(order, 2)
            if max(rules[k].effective_from or "0001-01-01" for k in (a, b))
            <= min(rules[k].effective_to or "9999-12-31" for k in (a, b))
        ]
        groups = list(_groups(order, rules))
        assert [k for group in groups for k in group] == order
        assert [pair for group in groups for pair in _overlap_pairs(group, rules)] == expected
        # A graph on three vertices with >= 2 distinct edges is connected.
        assert len(groups) == max(1, 3 - len(expected))


@pytest.mark.parametrize("legacy", [False, True])
def test_numeric_conflict_needs_empty_intersection_in_the_same_validity_interval(legacy):
    # #82 52dbac1 / e402ce9. Integer endpoints with midpoint witnesses over the reals.
    for lower, upper, left, right in product(
        (">", ">=", "≥"), ("<", "<=", "≤"), (-1, 0, 1), (-1, 0, 1)
    ):
        journal = Journal(legacy=legacy)
        rows = {
            "a": [rule(assertion=f"金额{lower}{left}")],
            "b": [rule(assertion=f"金额{upper}{right}")],
        }
        feasible = any(
            (v > left or (v == left and lower != ">"))
            and (v < right or (v == right and upper != "<"))
            for v in (-1, -0.5, 0, 0.5, 1)
        )
        _, blocked = reduce_rules_v2(rows, journal=journal)
        assert set(blocked) == (set() if feasible else {"a", "b"})
        assert bool(journal.requests) == feasible
    for day in ("2025-01-01", "2025-01-02", "2025-01-03"):
        journal = Journal(legacy=legacy)
        rows = {
            "a": [rule(assertion="金额>10", effective_to="2025-01-02")],
            "b": [rule(assertion="金额<5", effective_from=day)],
        }
        assert not reduce_rules_v2(rows, journal=journal)[1]
        assert bool(journal.requests) == (day <= "2025-01-02")


@pytest.mark.parametrize("selection", [(0,), (1,), (1, 0)])
def test_discovery_scope_never_narrows_evidence_or_allows_changed_replay(published, selection):
    # #84 5d6f29b. Replaying a frozen request is safe only in its original scope.
    client, docs, _, _ = published
    scope = dict(mode="selected", doc_ids=[docs[i]["doc_id"] for i in selection])
    preview = ok(client.post(TASKS + "/preview", json=scope))
    assert (preview["target_documents"], preview["evidence_documents"]) == (len(selection), 2)
    body = dict(scope, preview_digest=preview["preview_digest"], idempotency_key="scope")
    task = ok(client.post(TASKS, json=body))
    assert ok(client.post(TASKS, json=body)) == task
    assert client.post(TASKS, json=dict(body, mode="full", doc_ids=[])).status_code == 409
    (child,) = ok(client.get(TASKS + "/" + task["task_id"]))["items"]
    assert child["coverage"]["denominator"] == 2
    assert ok(client.get(TASKS))["total"] == 1
