"""Properties of S12 evaluated through review, recall and scoring boundaries."""

import unicodedata
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from itertools import permutations, product
from types import SimpleNamespace

import pytest
from hypothesis import example, given
from hypothesis import strategies as st
from sqlalchemy import insert, select
from sqlalchemy.orm import Session
from test_chat_runs import setup
from test_chat_sessions import chat as chat
from test_chat_sessions import data
from test_eval_cases import GOLD, URL
from test_eval_runs import ROOT, START, approve
from test_eval_scoring import reviewed_result
from test_tickets import ROOT as TICKETS
from test_tickets import prepare

from semantica_agent.core.envelope import PaginatedData
from semantica_agent.core.errors import AppError
from semantica_agent.modules.builds.views import read_release
from semantica_agent.modules.evaluation import sanitize
from semantica_agent.modules.evaluation.case_router import EvalCasePage
from semantica_agent.modules.evaluation.cases import CaseRevision, select_enabled
from semantica_agent.modules.evaluation.gold import Gold
from semantica_agent.modules.evaluation.models import Recall, Ticket
from semantica_agent.modules.evaluation.recall import EvaluationExclusions, similar_tickets
from semantica_agent.modules.evaluation.sanitize import variant_key
from semantica_agent.modules.evaluation.scoring import compare, score
from semantica_agent.modules.jobs.models import BackgroundJob


@given(st.integers(0, 10**40), st.integers(1, 100))
@example(0, 1)
@example(2**63 + 1, 2)
def test_page_metadata_preserves_exact_counts_and_case_release(total, size):
    values = list(range(min(size, total)))
    first = PaginatedData[int].page_of(values, total, 1, size)
    count = -(-total // size)
    assert first.model_dump() == dict(
        items=values, total=total, page=1, page_size=size, total_pages=count
    )
    last = EvalCasePage.page_of([], total, count + 1, size, current_release_id="published")
    assert type(last) is EvalCasePage
    assert last.model_dump() == dict(
        first.model_dump(), items=[], page=count + 1, current_release_id="published"
    )


@given(
    st.sampled_from(("APP", "app", "ＡＰＰ", "ａPp")),
    st.sampled_from((" ", "  ", "", "　")),
    st.integers(1_000_000, 9_999_999),
)
def test_ticket_exclusions_survive_display_redaction(app, space, number):
    """#56. An approved projection and its source always have the same exclusion key."""
    question = f"统计 {app}{space}订单 hive.demo.orders 联系 {number}"
    rules = EvaluationExclusions(frozenset({"source"}), frozenset({question}))
    assert rules.excludes("source", "完全不同的题目")
    assert rules.excludes("copy", "统计 app 订单 引用表 联系 [已脱敏]？")
    assert not rules.excludes("copy", "统计 app 退款订单 引用表 联系 [已脱敏]？")


@given(
    st.lists(
        st.one_of(
            st.text(max_size=16),
            st.sampled_from(("hive.demo.orders", "a＠b.cn", "１２３４５６７", "_", "+12 345-678X")),
        ),
        max_size=18,
    )
)
@example(["订单 ", "a" * 480, " 123-4567"])
def test_ticket_keys_preserve_the_full_unicode_projection(parts):
    """Compare the optimized branches with the original unconditional display rules."""
    raw = "".join(parts)
    normalized = unicodedata.normalize("NFKC", raw).casefold()
    masked = sanitize._CONTACT.sub("[已脱敏]", normalized)
    assert sanitize._mask_contacts(normalized) == masked
    projected = sanitize._TABLE_REF.sub("引用表", masked)
    expected = "".join(c for c in projected if c.isalnum())
    assert variant_key(raw) == sha256(expected.encode()).hexdigest()


def test_ticket_character_filter_agrees_with_isalnum_on_every_code_point():
    for char in map(chr, range(0x110000)):
        assert (sanitize._NON_ALNUM.fullmatch(char) is None) == char.isalnum()


def test_evaluation_recall_needs_nonempty_exclusions_and_rechecks_approval(chat):
    """#56. An incomplete evaluation context never falls through to ordinary ticket recall."""
    client, _, vote = prepare(chat)
    key = data(client.post(vote))["ticket_id"]
    url = f"{TICKETS}/{key}"
    state = client.app.state
    with Session(state.engine) as db:
        ticket = db.get(Ticket, key)
    context = SimpleNamespace(user_id=ticket.voter_id, is_evaluation=True)
    view = read_release(state.engine, state.settings, ticket.project_id, user_id=context.user_id)
    empty = frozenset()
    unrelated = frozenset({"另一道题"})
    for action in ("pending", "approved", "removed"):
        if action == "approved":
            data(client.post(url + "/approve"))
        elif action == "removed":
            data(client.delete(url))
        for context.evaluation, permitted in (
            (None, False),
            ({}, False),
            (EvaluationExclusions(empty, empty), False),
            (EvaluationExclusions(frozenset({key}), unrelated), False),
            (EvaluationExclusions(empty, frozenset({ticket.question + "？"})), False),
            (EvaluationExclusions(empty, unrelated), True),
        ):
            found = similar_tickets(state.engine, context, view, ticket.question, 1)
            expected = [key] if permitted and action == "approved" else []
            assert [r["ticket_id"] for r in found] == expected


def test_excluded_variants_cannot_exhaust_the_ticket_candidate_window(chat):
    """#56. The oldest eligible ticket survives even when 101 newer variants match."""
    client, _, vote = prepare(chat)
    key = data(client.post(vote))["ticket_id"]
    data(client.post(f"{TICKETS}/{key}/approve"))
    state = client.app.state
    with Session(state.engine) as db:
        ticket = db.get(Ticket, key)
    view = read_release(state.engine, state.settings, ticket.project_id, user_id=ticket.voter_id)
    variants = frozenset({ticket.question + " APP"})
    context = SimpleNamespace(
        user_id=ticket.voter_id,
        is_evaluation=True,
        evaluation=EvaluationExclusions(frozenset(), variants),
    )
    previous = 0
    for count in (1, 99, 100, 101, 120):
        rows = [
            dict(
                ticket_id=f"copy-{i}",
                project_id=ticket.project_id,
                release_id=ticket.release_id,
                backend=ticket.backend,
                references=ticket.references,
                clarification="",
                created_at=datetime.now(UTC),
                question=ticket.question + (" ＡＰＰ？", " app", " App!")[i % 3],
            )
            for i in range(previous, count)
        ]
        with Session(state.engine) as db, db.begin():
            db.execute(
                insert(Ticket),
                [
                    dict(
                        r,
                        message_id=r["ticket_id"],
                        status="approved",
                        tables=[],
                        voter_id=ticket.voter_id,
                        voter=ticket.voter,
                    )
                    for r in rows
                ],
            )
            db.execute(
                insert(Recall), [dict(r, variant_key=variant_key(r["question"])) for r in rows]
            )
        previous = count
        found = similar_tickets(state.engine, context, view, ticket.question, 1)
        assert [r["ticket_id"] for r in found] == [key], count


def test_bad_rows_leave_preview_and_import_equally_empty(chat):
    """#60. An invalid row at any position rejects the whole batch without echoing input."""
    client, _ = chat
    for field, index in product(("references", "clarifications"), range(3)):
        items = [GOLD] * 3
        items[index] = dict(GOLD, **{field: ["口径一\n口径二"]})
        for preview in (True, False):
            result = client.post(URL, json=dict(preview=preview, items=items))
            report = data(result)
            assert report["valid_count"] == 2 and not report["items"]
            assert [error["row"] for error in report["errors"]] == [index + 1]
            assert "口径一" not in result.text
            assert data(client.get(URL))["total"] == 0


def test_case_search_pages_cover_each_matching_latest_revision_once(chat):
    """#60. Literal search and status filtering precede the page cut."""
    client, _ = chat
    inputs = [
        dict(GOLD, question=f"票价 {term} {i}") for i, term in enumerate(["10%_"] * 7 + ["100"])
    ]
    rows = data(client.post(URL, json=dict(preview=False, items=inputs)))["items"]
    for index in (0, 1, 2):
        path = f"{URL}/{rows[index]['case_id']}"
        rows[index] = data(client.put(path, json=dict(expected_revision=1, action="approve")))
        if index == 0:
            rows[index] = data(
                client.put(path, json=dict(expected_revision=2, action="edit", gold=GOLD))
            )
    for status in (None, "pending_review", "approved"):
        query = dict(keyword="10%_")
        if status:
            query["status"] = status
        expected = [
            row
            for row in rows
            if "10%_" in row["gold"]["question"] and (not status or row["status"] == status)
        ]
        expected.sort(key=lambda row: row["case_id"])
        expected.sort(key=lambda row: datetime.fromisoformat(row["updated_at"]), reverse=True)
        for size in (1, 3, 10):
            pages = (len(expected) + size - 1) // size
            found = []
            for page in range(1, pages + 2):
                batch = data(client.get(URL, params=dict(query, page=page, page_size=size)))
                assert batch["total"] == len(expected) and batch["total_pages"] == pages
                found.extend(batch["items"])
            assert found == expected


def test_only_current_approved_revisions_can_be_selected_or_enqueued(chat):
    """#60 and #141. Scope and latest revision precede status filtering and idempotency."""
    client, pi, _ = setup(chat)
    keys = [approve(client, dict(GOLD, question=f"有效订单 {i}"))["case_id"] for i in range(3)]
    release = data(client.get(URL))["current_release_id"]
    revisions = dict.fromkeys(keys, 2)
    for key, action in zip(keys[:2], ("edit", "disable"), strict=True):
        body = dict(action=action, expected_revision=2)
        if action == "edit":
            body["gold"] = GOLD
        data(client.put(URL + "/" + key, json=body))
    with Session(client.app.state.engine) as db:
        for flags in product((False, True), repeat=len(keys)):
            ids = [key for key, use in zip(keys, flags, strict=True) if use]
            if ids == keys[-1:]:
                assert [r.case_id for r in select_enabled(db, "kb_gamma", ids)] == ids
            else:
                with pytest.raises(AppError) as error:
                    select_enabled(db, "kb_gamma", ids)
                assert error.value.code == "INVALID_CASE"
    page = data(client.get(URL, params=dict(keyword="有效订单", page_size=1, status="approved")))
    assert page["total"] == 1 and page["items"][0]["case_id"] == keys[2]
    request = dict(START, expected_case_revisions=revisions, expected_release_id=release)
    assert client.post(ROOT, json=request).status_code == 409
    for key, action in zip(keys[:2], ("approve", "enable"), strict=True):
        data(client.put(URL + "/" + key, json=dict(action=action, expected_revision=3)))
        revisions[key] = 4
    runs = set()
    for order in permutations(keys):
        request["expected_case_revisions"] = {k: revisions[k] for k in order}
        report = data(client.post(ROOT, json=request))
        assert {r["case_id"]: r["revision"] for r in report["items"]} == revisions
        runs.add(report["run_id"])
    assert len(runs) == 1 and not pi.requests
    with Session(client.app.state.engine) as db:
        jobs = db.scalars(select(BackgroundJob).filter_by(kind="evaluation.case")).all()
        assert len(jobs) == len(keys)


def test_all_enabled_never_silently_truncates_an_oversized_batch(chat):
    """#141. An extra approval invalidates a full confirmation, even at the batch limit."""
    client, pi, _ = setup(chat)
    engine = client.app.state.engine
    now = datetime.now(UTC)
    cases = [
        dict(
            case_id=f"case-{i:03}",
            revision=1,
            project_id="kb_gamma",
            actor_id="reviewer",
            status="approved",
            gold=GOLD,
            created_at=now,
            updated_at=now,
        )
        for i in range(140)
    ]
    confirmed = {row["case_id"]: 1 for row in cases[:100]}
    previous = 0
    for total in (101, 140):
        with Session(engine) as db, db.begin():
            db.execute(insert(CaseRevision), cases[previous:total])
            assert len(select_enabled(db, "kb_gamma", None)) == total
        previous = total
        for fields, status, code in (
            ({}, 422, "INVALID_CASE"),
            (dict(expected_case_revisions=confirmed), 409, "EVAL_SNAPSHOT_CHANGED"),
        ):
            result = client.post(ROOT, json=START | fields)
            assert (result.status_code, result.json()["code"]) == (status, code)
        assert data(client.get(ROOT))["total"] == 0
    with Session(engine) as db:
        assert not db.scalar(select(BackgroundJob).filter_by(kind="evaluation.case"))
    payload = dict(START, case_ids=list(confirmed), expected_case_revisions=confirmed)
    report = data(client.post(ROOT, json=payload))
    assert {r["case_id"]: r["revision"] for r in report["items"]} == confirmed
    assert not pi.requests


@given(
    st.lists(st.sampled_from(("", "#p1", "#p2", "#p3")), max_size=10),
    st.integers(1, 10),
)
def test_topic_credit_consumes_only_its_actual_rank(anchors, k):
    """#127. A section satisfies its parent, without occupying a second rank."""
    topic = "knowledge:air__settlement"
    refs = [topic + suffix for suffix in anchors]
    expected = [topic, topic + "#p1", topic + "#p2", "knowledge:air__other"]
    gold = Gold(question="结算口径", references=expected + expected)
    result = score(gold, refs=refs, choices=[], answer="", k=k)
    missed = [ref for ref in expected if ref not in refs[:k] and (ref != topic or not refs)]
    assert result["missing_refs"] == missed
    assert result["recall"] == (len(expected) - len(missed)) / len(expected)


@given(
    st.lists(st.tuples(*(st.integers(-3, 3) for _ in range(4))), max_size=5),
    st.integers(0, 80),
)
@example([(0, 0, 0, 2), (1, 2, 1, 0)], 80)
def test_unordered_decimal_matching_agrees_with_exact_integer_bijection(pairs, precision):
    """#68. Changing decimal scale preserves absolute-tolerance matching and multiplicity."""
    columns = ["x", "y"]
    gold = reviewed_result(columns, tolerance=float(f"1e-{precision}"))
    left = [(x, y) for x, y, _, _ in pairs]
    right = [(u, v) for _, _, u, v in pairs]

    def scaled(rows):
        return [
            dict(x=Decimal(x).scaleb(-precision), y=Decimal(y).scaleb(-precision)) for x, y in rows
        ]

    possible = any(
        all(
            abs(x - u) <= 1 and abs(y - v) <= 1
            for (x, y), (u, v) in zip(left, ordered, strict=True)
        )
        for ordered in permutations(right)
    )
    assert compare(gold, columns, scaled(left), columns, scaled(right)) is possible


def test_decimal_bijection_accepts_the_endpoint_but_not_one_extra_unit_at_full_scale():
    """Exercise both signs and the smallest difference at the largest accepted magnitude."""
    cols = ["x", "y"]
    gold = reviewed_result(cols, tolerance=1)
    high = 10**512
    tail = "." + "0" * 511
    edge, outside = f"{high + 1}{tail}1", f"{high + 1}{tail}2"
    for sign, partner in (("", 0), ("-", 2)):
        x = Decimal(f"{sign}{high}{tail}1")
        expected = [dict(x=x, y=0), dict(x=x, y=2)]
        # Sorting alone mismatches y, so the two-dimensional search must resolve it.
        for value in (str(high + 1), edge, outside):
            actual = [dict(x=x, y=2 - partner), dict(x=Decimal(sign + value), y=partner)]
            assert compare(gold, cols, expected, cols, actual) is (value != outside)


def test_bounded_revision_keys_match_latest_heads_across_review_histories(chat):
    now = datetime.now(UTC)
    history, expected = [], []
    states = ("pending_review", "disabled", "approved")
    for i, statuses in enumerate(product(states, repeat=3)):
        key = f"history-{i:02d}"
        if statuses[-1] == "approved":
            expected.append((key, 3))
        for rev, status in enumerate((*statuses, "approved"), 1):
            history.append(
                dict(
                    project_id="kb_gamma" if rev <= 3 else "dw_alpha",
                    case_id=key,
                    revision=rev,
                    status=status,
                    actor_id="reviewer",
                    gold=GOLD,
                    created_at=now,
                    updated_at=now,
                )
            )
    with Session(chat[0].app.state.engine) as db:
        db.execute(insert(CaseRevision), history)

        def keys(ids, limit):
            rows = select_enabled(db, "kb_gamma", ids, batch_limit=limit)
            return [(row.case_id, row.revision) for row in rows]

        for limit in (1, len(expected) - 1, len(expected), 100):
            assert keys(None, limit) == expected[: limit + 1]
        selected = [key for key, _ in reversed(expected)]
        for ids in (selected, selected[:1]):
            assert keys(ids, 100) == keys(ids, None)
        for ids in (["history-00"], ["history-01", *selected]):
            with pytest.raises(AppError) as error:
                keys(ids, 100)
            assert error.value.code == "INVALID_CASE"


@pytest.mark.parametrize("missing", ("binding", "runner", "defaults"))
def test_evaluation_bootstraps_the_registry_inside_its_own_transaction(chat, missing):
    from sqlalchemy import delete, event
    from test_personal_model_pool import KEY, POOL

    from semantica_agent.modules.evaluation.runs import Batch
    from semantica_agent.modules.operations.models import AgentRunner, PlatformModelConfig

    client, _, _ = setup(chat)
    approve(client, GOLD)
    if missing == "binding":
        data(client.delete(KEY))
    engine = client.app.state.engine
    with Session(engine) as db, db.begin():
        db.execute(delete(PlatformModelConfig))
        clear = delete(AgentRunner)
        if missing == "defaults":
            clear = clear.where(AgentRunner.agent_id != "pi")
        db.execute(clear)

    def no_wait(connection, record):
        # The outer evaluation transaction owns the SQLite writer until this request returns.
        connection.execute("PRAGMA busy_timeout=250")

    event.listen(engine, "connect", no_wait)
    try:
        response = client.post(ROOT, json=START)
    finally:
        event.remove(engine, "connect", no_wait)
    with Session(engine) as db:
        if missing == "defaults":
            run_id = data(response)["run_id"]
            assert db.scalar(select(Batch.run_id)) == run_id
            assert db.get(PlatformModelConfig, "default") and db.get(AgentRunner, "claude")
        else:
            expected = (
                (412, "CREDENTIAL_MISSING_USER_LITELLM_SK")
                if missing == "binding"
                else (422, "MODEL_NOT_AVAILABLE")
            )
            assert (response.status_code, response.json()["code"]) == expected
            assert not db.get(PlatformModelConfig, "default") and not db.get(AgentRunner, "claude")
            assert not db.scalar(select(Batch.run_id))
            assert not db.scalar(select(BackgroundJob.job_id).filter_by(kind="evaluation.case"))

    # Independent personal and admin reads commit their own initialization.
    models = data(client.get(POOL))
    assert models["bound"] is (missing != "binding")
    with Session(engine) as db:
        assert db.get(AgentRunner, "claude") and db.get(PlatformModelConfig, "default")
    assert data(client.get("/api/v1/admin/platform-sk"))["version"] == 1


def test_each_interleaving_transfers_a_ticket_once_to_each_destination(chat):
    """#56, #60. Independent deliveries cannot approve a case or restore removed recall."""
    from test_chat_runs import BODY, events

    from semantica_agent.modules.evaluation.models import Transfer

    client, _, path = setup(chat)
    fields = {"promote-to-eval": "case_id", "send-to-evolution": "evolution_id"}
    for i, order in enumerate(sorted(set(permutations(list(fields) * 2)))):
        message = events(
            client.post(path + "/messages", json=dict(BODY, client_request_id=str(i)))
        )[0]
        vote = f"{path}/messages/{message['message_id']}/upvote-ticket"
        receipt = data(client.post(vote))
        assert data(client.post(vote)) == receipt
        key = receipt["ticket_id"]
        url = f"{TICKETS}/{key}"
        data(client.post(url + "/approve"))
        seen = {}
        for action in order:
            item = data(client.post(f"{url}/{action}"))
            field = fields[action]
            assert item[field]
            seen.setdefault(field, item[field])
            assert all(item[k] == seen.get(k) for k in fields.values())
        data(client.delete(url))
        assert client.post(vote).status_code == 409
        with Session(client.app.state.engine) as db:
            transfers = db.scalars(select(Transfer).filter_by(ticket_id=key)).all()
            assert len(transfers) == 2
            assert {t.kind: t.transfer_id for t in transfers} == {
                "evaluation": seen["case_id"],
                "evolution": seen["evolution_id"],
            }
            case = db.scalars(select(CaseRevision).filter_by(ticket_id=key)).one()
            assert case.case_id == seen["case_id"] and case.status == "pending_review"
            assert not select_enabled(db, case.project_id, None)
            assert not db.get(Recall, key)


def test_review_table_preserves_every_prior_revision_and_rejects_stale_changes(chat):
    """#60. Enumerate all states, actions, revision offsets and gold presence."""
    from typing import get_args

    from semantica_agent.modules.evaluation.cases import Change, Status, change

    allowed = {
        "pending_review": {"approve": "approved", "edit": "pending_review"},
        "approved": {"disable": "disabled", "edit": "pending_review"},
        "disabled": {"enable": "approved", "edit": "pending_review"},
    }
    actions = get_args(Change.model_fields["action"].annotation)
    assert set(allowed) == set(get_args(Status))
    assert set(actions) == {"edit", "approve", "disable", "enable"}
    project = SimpleNamespace(project_id="kb_gamma", project_type="knowledge_only")
    old = Gold(**GOLD)
    new = Gold(question="退票如何定义", expected_answer="已退票")
    now = datetime.now(UTC)
    with Session(chat[0].app.state.engine) as db:
        for i, (start, action, rev, body) in enumerate(
            product(allowed, actions, (1, 2, 3), (None, new))
        ):
            key = f"case-{i}"
            reviewer = None if start == "pending_review" else "prior"
            db.add(
                CaseRevision(
                    project_id=project.project_id,
                    case_id=key,
                    revision=2,
                    status=start,
                    actor_id="author",
                    gold=old.model_dump(),
                    created_at=now,
                    updated_at=now,
                    reviewer_id=reviewer,
                    reviewed_at=now if reviewer else None,
                )
            )
            db.flush()
            expected = [(2, start, old.model_dump(), "author", reviewer)]
            target = allowed[start].get(action)
            request = Change(action=action, expected_revision=rev, gold=body)
            conflict = rev != 2 or not target
            if conflict or (body is not None) != (action == "edit"):
                with pytest.raises(AppError) as err:
                    change(db, project, "current", key, request)
                assert err.value.code == ("CASE_CHANGED" if conflict else "INVALID_CASE")
            else:
                change(db, project, "current", key, request)
                reviewer = {"approve": "current", "edit": None}.get(action, reviewer)
                expected.append((3, target, (body or old).model_dump(), "current", reviewer))
            db.flush()
            r = CaseRevision
            history = db.execute(
                select(r.revision, r.status, r.gold, r.actor_id, r.reviewer_id)
                .where(r.case_id == key)
                .order_by(r.revision)
            ).all()
            assert history == expected, (start, action, rev, body is not None)


def test_ticket_review_table_controls_recall_and_both_transfers(chat):
    """#56. Each operation starts from a real pending, approved or removed ticket."""
    from typing import get_args

    from semantica_agent.modules.evaluation.models import Status, Transfer
    from semantica_agent.modules.evaluation.tickets import review

    allowed = {
        "pending": {"approve": "approved", "remove": "removed"},
        "approved": {
            "approve": "approved",
            "remove": "removed",
            "evaluation": "approved",
            "evolution": "approved",
        },
        "removed": {"remove": "removed"},
    }
    assert set(allowed) == set(get_args(Status))
    client, _, vote = prepare(chat)
    key = data(client.post(vote))["ticket_id"]
    with Session(client.app.state.engine) as db:
        row = db.get(Ticket, key)

        def act(operation):
            review(db, row.voter_id, row.project_id, key, operation)
            db.flush()

        for start, action in product(allowed, allowed["approved"]):
            savepoint = db.begin_nested()
            if start != "pending":
                act("approve")
            if start == "removed":
                act("remove")
            assert row.status == start
            if action in allowed[start]:
                act(action)
            else:
                with pytest.raises(AppError) as err:
                    act(action)
                assert err.value.code == "TICKET_CONFLICT"
            db.flush()
            expected = allowed[start].get(action, start)
            assert row.status == expected
            assert bool(db.get(Recall, key)) is (expected == "approved")
            transfers = db.scalars(select(Transfer.kind).filter_by(ticket_id=key)).all()
            assert transfers == (
                [action] if start == "approved" and action in ("evaluation", "evolution") else []
            )
            assert bool(row.case_id) is ("evaluation" in transfers)
            assert bool(row.evolution_id) is ("evolution" in transfers)
            assert bool(db.scalar(select(CaseRevision).filter_by(ticket_id=key))) is bool(
                row.case_id
            )
            savepoint.rollback()


@given(st.integers(0, 3), st.integers(0, 99_999_999_999))
@example(3, 0)
def test_verified_numeric_documents_only_exempt_exact_references(offset, number):
    from test_eval_gold import BASE, SQL

    # Enumerate placements of an 11-digit run within the UUID4 prefix.
    digits = list("a" * 14)
    digits[offset : offset + 11] = f"{number:011}"
    digits[12] = "4"
    ref = "doc_" + "".join(digits)
    case = dict(**BASE, **SQL, references=[ref])
    known = frozenset({ref})
    Gold(**case).validate_scope("warehouse", document_ids=known, approve=True)
    with pytest.raises(ValueError):
        Gold(**case).validate_scope("warehouse")
    for patch in (
        dict(question=ref),
        dict(expected_answer=ref),
        dict(clarifications=[ref]),
        dict(gold_sql=f"SELECT '{ref}' FROM hive.demo.sales"),
        dict(comparison=dict(SQL["comparison"], columns=[ref])),
    ):
        with pytest.raises(ValueError):
            Gold(**(case | patch)).validate_scope("warehouse", document_ids=known)
