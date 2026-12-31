"""Wave 7H regression tests for metric edges and process evidence."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_wave6e_settlement import PAIR, item, narrative

from semantica_agent.modules.distillation import synthesis_draft as draft
from semantica_agent.modules.distillation import topic_evidence as evidence
from semantica_agent.modules.distillation.evidence_identity import semantic_fingerprint
from semantica_agent.modules.distillation.metric_admission import AdmissionOutcome
from semantica_agent.modules.distillation.native_plan import NativePlan, PlanBlocker
from semantica_agent.modules.semantics.topics import parse_topic, sha


def formula_plan(equations):
    claims = [
        item("formula", text, i, text.replace("＝", "=").split("=", 1)[0].strip())
        for i, text in enumerate(equations, 1)
    ]
    return NativePlan({}, claims, True, document_texts={PAIR: "\n".join(equations)})


@pytest.mark.parametrize(
    "equation",
    [
        "Total = Subtotal + Correction",
        "Rate = BaseRate * 2",
        "GMV = NetGMV + Tax",
        "利润 = 订单利润 + 采购后返",
        "利润＝订单利润＋1",
        "Total = Net Total + Adjustment",
    ],
)
def test_longer_operands_are_not_self_references(equation):
    plan = formula_plan([equation])
    plan.build()
    assert not plan.review_blockers
    assert plan.unassigned[plan.claims[0].ref]["depends_on_metrics"] == []


@pytest.mark.parametrize(
    "equations",
    [
        ["A = Ａ + 1"],
        ["Net Total = Net  Total + 1"],
        ["A = Ｂ + 1", "B = A + 1"],
        ["Ａ = B + 1", "B = A + 1"],
        *[[f"Total = 1 + Total{end}"] for end in "。.；;"],
        ["Total = Total + 1"],
        ["Total = ${Total} * 2"],
        ["利润 = 利润 + 1"],
        ["A = B + 1", "B = A + 1"],
        ["A = B + 1", "B = C + 1", "C = A + 1"],
    ],
)
def test_resolved_cycles_are_blocked(equations):
    plan = formula_plan(equations)
    with pytest.raises(PlanBlocker) as exc:
        plan.build()
    assert exc.value.code == "DEPENDENCY_CYCLE"
    assert not plan.docs and not plan.unassigned


def process_plan(text, docs=None):
    claim = narrative("process", text)
    claim.sources[0].anchor["end_line"] = len(text.splitlines())
    plan = NativePlan(docs or {}, [claim], True, document_texts={PAIR: text})
    plan.build()
    return plan


@pytest.mark.parametrize("prefix", ["", "## Step 1\n"])
def test_paragraphs_bind_in_source_order_and_reuse(prefix):
    parts = ["Open the form.", "Submit the form.", "Open the form.", "- First\n- Second"]
    text = prefix + "\n\n".join(parts)
    plan = process_plan(text)
    assert [b.content_sha256 for b in plan.bindings] == list(map(sha, parts))
    assert [b.section_anchor for b in plan.bindings] == ["p1", "p2", "p3", "p4"]
    assert all(b.source_evidence_refs == list(plan.claims[0].spans()) for b in plan.bindings)
    assert process_plan(text, plan.docs).claims[0].destination == "reuse"


def test_owned_metric_cycle_is_rejected_before_publication():
    plan = formula_plan(["A = B + 1", "B = A + 1"])
    plan.claims.append(item("definition", "Level describes a group", 3))
    with pytest.raises(PlanBlocker) as exc:
        plan.build()
    assert exc.value.code == "DEPENDENCY_CYCLE"
    assert not plan.docs


def test_assignment_with_top_level_comparison():
    plan = formula_plan(["Output = Initial >= Minimum"])
    metrics = {name: name for name in ("output", "initial", "minimum")}
    assert plan.dependencies(plan.claims[0].statement, metrics) == ["initial", "minimum"]


def test_only_resolved_whole_peers_are_dependencies():
    plan = formula_plan(
        ["Total = Subtotal + Correction", "Subtotal = Input + 1", "Sub = Input + 2"]
    )
    plan.build()
    total, subtotal, _ = plan.claims
    assert plan.unassigned[total.ref]["depends_on_metrics"] == [subtotal.ref]


@pytest.mark.parametrize(
    "name, operand",
    [
        ("Rate", "BaseRate"),
        ("利润", "订单利润"),
        ("Total", "Net Total"),
        ("a_b", "a_b_c"),
    ],
)
def test_blocker_closure_respects_whole_operands(name, operand):
    plan = formula_plan(
        [
            f"{name} = X + 1",
            f"Safe = {operand} + 1",
            f"Direct = ${{{name}}} + 1",
            "Next = Direct + 2",
        ]
    )
    plan.claims[0].route("conflict", "", "conflicting source")
    plan._isolate_blocked([])
    assert plan.blocked_targets == {name, "Direct", "Next"}


@pytest.mark.parametrize("blocked", ["total", "t.total"])
def test_qualified_operand_isolation(blocked):
    plan = formula_plan([f"{blocked} = X + 1", "Direct = ABS(t.total)", "Next = Direct + 2"])
    plan.claims[0].route("conflict", "", "conflicting source")
    plan._isolate_blocked([])
    expected = {blocked, "Direct", "Next"} if blocked == "t.total" else {blocked}
    assert plan.blocked_targets == expected


def test_verified_physical_operand_does_not_propagate_business_blocker():
    plan = formula_plan(["t.total = X + 1", "Direct = ABS(t.total)", "Next = Direct + 2"])
    blocked, direct, _ = plan.claims
    blocked.route("conflict", "", "conflicting source")
    candidate = SimpleNamespace(claim=direct, claims=[direct])
    decision = SimpleNamespace(outcome=AdmissionOutcome.EXECUTABLE)
    plan._isolate_blocked([(candidate, None, decision)])
    assert plan.blocked_targets == {"t.total"}


def test_normalized_metric_lookup_preserves_original_ref():
    plan = formula_plan(["Output = Net Total + 1", "Ｎet  Total = Input + 1"])
    plan.build()
    output, net = plan.claims
    assert plan.unassigned[output.ref]["depends_on_metrics"] == [net.ref]


def test_reversing_existing_steps_requires_reconciliation():
    initial = process_plan("Open.\n\nSubmit.")
    with pytest.raises(PlanBlocker) as exc:
        process_plan("Submit.\n\nOpen.", initial.docs)
    assert exc.value.code == "EVIDENCE_MISSING"


def test_cycle_through_persisted_pending_metric():
    initial = formula_plan(["A = B + 1", "B = Input + 1"])
    initial.claims.append(item("definition", "Level describes a group", 3))
    initial.build()
    _, owner = initial.owner("Group")
    pending = owner["annotations"]["semantica"]["pending_metrics"]
    pending[:] = [entry for entry in pending if entry["display_name"] == "A"]
    update = formula_plan(["B = A + 1"])
    plan = NativePlan(initial.docs, update.claims, True, document_texts=update.document_texts)
    with pytest.raises(PlanBlocker) as exc:
        plan.build()
    assert exc.value.code == "DEPENDENCY_CYCLE"


def test_delimiters_and_literal_boundaries():
    plan = formula_plan(["Output = IF((Net Total >= 1), ${a_b}, 订单利润) + 'Total'"])
    rule = plan.claims[0].statement
    metrics = {
        name: name for name in ("output", "net total", "total", "a_b", "订单利润", "利润", "if")
    }
    assert plan.dependencies(rule, metrics) == ["a_b", "net total", "订单利润"]


def test_existing_repeated_text_keeps_the_source_for_each_heading():
    first = narrative("process", "## First\nReview.", 1)
    second = narrative("process", "## Second\nReview.", 4)
    first.sources[0].anchor["end_line"] = 2
    second.sources[0].anchor["end_line"] = 5
    initial = NativePlan({}, [first, second], True)
    initial.build()
    (path,) = initial.docs
    prior = parse_topic(path, "# Level\n\n## Second\nReview.\n\n## First\nReview.\n")
    plan = NativePlan({path: prior}, [first, second], True)
    assert plan.build() == []
    assert first.paragraph == first.ref + "#p2"
    assert second.paragraph == second.ref + "#p1"


def test_direct_topic_call_records_paragraphs():
    claim = narrative("process", "Open.")
    plan = NativePlan({}, [claim], True)
    ref = plan.topic("Group", [claim], "steps")
    assert claim.paragraph == ref + "#p1"


def test_incremental_insert_requires_reconciliation():
    initial = process_plan("Open.\n\nSubmit.")
    with pytest.raises(PlanBlocker) as exc:
        process_plan("Open.\n\nReview.\n\nSubmit.", initial.docs)
    assert exc.value.code == "EVIDENCE_MISSING"
    assert "顺序" in str(exc.value)


def test_unheaded_assertion_cannot_inherit_another_assertions_heading():
    first = narrative("process", "## Step\nOpen.")
    first.sources[0].anchor["end_line"] = 2
    last = narrative("process", "Submit.", 4)
    with pytest.raises(PlanBlocker) as exc:
        NativePlan({}, [first, last], True).build()
    assert exc.value.code == "EVIDENCE_MISSING"


def test_multiline_append_and_manual_protection():
    first = process_plan("Open.\n\nSubmit.")
    (path,) = first.docs
    extended = process_plan("Open.\n\nSubmit.\n\nClose.", first.docs)
    assert extended.docs[path]["markdown"] == "# Level\n\nOpen.\n\nSubmit.\n\nClose.\n"
    manual = {path: parse_topic(path, "# Level\n\nOpen.\n\nEdited.\n")}
    with pytest.raises(PlanBlocker) as exc:
        process_plan("Open.\n\nSubmit.", manual)
    assert exc.value.code == "EVIDENCE_MISSING"
    assert "Edited." in manual[path]["markdown"]


def test_each_child_inherits_only_its_source_and_owner_partition():
    owner = item("definition", "Level describes a group", 1)
    first = narrative("process", "Start.\n\nContinue.", 2)
    first.sources[0].anchor["end_line"] = 4
    last = narrative("process", "Finish.", 5)
    separate = narrative("process", "Start.\n\nContinue.")
    separate.sources[0].anchor.update(doc_id="other", end_line=3)
    plan = NativePlan({}, [last, separate, owner, first], True)
    plan.build()
    assert first.topic_owners == last.topic_owners and first.topic_owners
    assert not separate.topic_owners and separate.ref != first.ref
    local = [b for b in plan.bindings if b.knowledge_ref == first.ref]
    assert [b.source_evidence_refs for b in local] == [
        list(c.spans()) for c in (first, first, last)
    ]
    assert last.paragraph == first.ref + "#p3"


def test_later_unsafe_block_cannot_be_published():
    with pytest.raises(ValueError):
        process_plan("Open.\n\n<script>alert(1)</script>")


def approval_fixture(monkeypatch, plan):
    (claim,) = plan.claims
    key = semantic_fingerprint(claim.statement)
    row = SimpleNamespace(
        anchor=claim.sources[0].anchor,
        status="MERGED",
        rules=[dict(fingerprint=key, rule=claim.statement.model_dump())],
    )
    db = Mock()
    db.scalars.return_value = [row]
    db.scalar.return_value = SimpleNamespace(evidence_items_json="[]", evidence_refs_json="[]")
    runs = [SimpleNamespace(run_id="run", version=1)]
    proposal = SimpleNamespace(project_id="demo", proposal_id="p", current_revision=1)
    monkeypatch.setattr(draft, "_record", Mock())
    draft._record_routes(db, runs, {key: claim}, "user", plan)
    (path,) = plan.docs
    topics = [dict(b.model_dump(), needs_rebind=False) for b in plan.bindings]
    files = (
        [
            dict(
                file_path=path,
                layer="knowledge",
                operation="create",
                yaml_content=plan.docs[path]["markdown"],
            )
        ]
        if topics
        else []
    )
    baseline = {p: SimpleNamespace(structured_doc=d) for p, d in plan.before.items()}
    monkeypatch.setattr(draft, "_load_baseline_file_records", Mock(return_value=baseline))
    monkeypatch.setattr(draft, "publication_closed", Mock(return_value=True))
    monkeypatch.setattr(draft, "reviewed_files", Mock(return_value=(files,)))
    monkeypatch.setattr(
        draft, "verify_review_evidence", Mock(return_value=dict(topic_evidence=topics))
    )
    return lambda: draft.check_routes(db, proposal, runs), row.rules[0], topics, files


@pytest.mark.parametrize("text", ["Open.", "Open.\n\nSubmit.", "## Step\nOpen.\n\nOpen."])
def test_process_approval_and_reuse(monkeypatch, text):
    plan = process_plan(text)
    for current in (plan, process_plan(text, plan.docs)):
        approve, link, _, _ = approval_fixture(monkeypatch, current)
        assert link["paragraph"] == current.claims[0].ref + "#p1"
        approve()


@pytest.mark.parametrize(
    "original, edited, allowed",
    [
        ("Open.\n\nSubmit.", "Submit.\n\nOpen.", False),
        ("Open.\n\nSubmit.", "Intro.\n\nOpen.\n\nNote.\n\nSubmit.\n\nEnd.", True),
        ("Open.\n\nSubmit.\n\nOpen.", "Intro.\n\nOpen.\n\nSubmit.\n\nOpen.", True),
        ("## Step\nOpen.", "## Other\nOpen.", False),
        ("## Step\nOpen.", "Intro.\n\n## Step\nOpen.", True),
    ],
)
def test_explicitly_rebound_process_approval(monkeypatch, original, edited, allowed):
    plan = process_plan(original)
    approve, link, topics, files = approval_fixture(monkeypatch, plan)
    assert link["paragraph"] == plan.claims[0].ref + "#p1"
    assert link["paragraph_sha256"] == sha("Open.")
    snapshot = dict(
        parser_version="1",
        lines=[
            dict(line_no=i, section_id="steps", text=text)
            for i, text in enumerate(original.splitlines(), 1)
        ],
    )
    monkeypatch.setattr(evidence, "_active", lambda *_: [(*PAIR, sha(original))])
    monkeypatch.setattr(evidence, "prepared_payload", lambda *_: snapshot)
    file = files[0]
    file["yaml_content"] = f"# Level\n\n{edited}\n"
    doc = parse_topic(file["file_path"], file["yaml_content"])
    bindings = [
        evidence.TopicBinding(
            knowledge_ref=doc["ref"],
            section_anchor=section["section_anchor"],
            content_sha256=section["content_sha256"],
            source_evidence_refs=list(plan.claims[0].spans()),
        )
        for section in doc["sections"]
    ]
    impact = {}
    revision = SimpleNamespace(project_id="demo", revision=1)
    evidence.freeze_topics(None, "demo", files, impact, bindings, 1)
    evidence.verify_topics(None, revision, files, impact)
    topics[:] = impact["topic_evidence"]
    if allowed:
        approve()
    else:
        with pytest.raises(draft.AppError):
            approve()


def test_unique_children_can_relocate_only_with_matching_bindings(monkeypatch):
    plan = process_plan("## Step\nOpen.\n\nSubmit.")
    approve, _, topics, files = approval_fixture(monkeypatch, plan)
    files[0]["yaml_content"] = "# Level\n\nIntro.\n\n## Step\nOpen.\n\nSubmit.\n"
    with pytest.raises(draft.AppError):
        approve()
    topics[0]["section_anchor"] = "p2"
    topics[1]["section_anchor"] = "p3"
    topics.append(dict(topics[0], section_anchor="p1", content_sha256=sha("Intro.")))
    approve()
    files[0]["yaml_content"] = files[0]["yaml_content"].replace("Step", "Other")
    with pytest.raises(draft.AppError):
        approve()


def test_approval_requires_all_repeated_occurrences_and_bindings(monkeypatch):
    plan = process_plan("## Step\nOpen.\n\nSubmit.\n\nOpen.")
    approve, link, topics, files = approval_fixture(monkeypatch, plan)
    approve()
    original = deepcopy(topics)
    for change in (
        dict(needs_rebind=True),
        dict(section_anchor="p1"),
        dict(content_sha256=sha("Other")),
        dict(source_evidence_refs=[dict(topics[-1]["source_evidence_refs"][0], doc_id="other")]),
    ):
        topics[-1].update(change)
        with pytest.raises(draft.AppError):
            approve()
        topics[:] = deepcopy(original)
    topics.pop()
    with pytest.raises(draft.AppError):
        approve()
    topics[:] = original
    file = files.pop()
    with pytest.raises(draft.AppError):
        approve()
    files.append(file)
    link["process_paragraphs"].pop()
    with pytest.raises(draft.AppError):
        approve()


def test_single_body_h1_assertion_retains_heading_verification(monkeypatch):
    plan = process_plan("# Internal only\n\nOpen.")
    approve, link, topics, files = approval_fixture(monkeypatch, plan)
    assert "process_paragraphs" in link and "process_identity" in link
    approve()
    files[0]["yaml_content"] = files[0]["yaml_content"].replace("# Internal only", "# All users")
    with pytest.raises(draft.AppError):
        approve()
