"""Wave 22-E disclosure and frozen component evidence."""

from types import SimpleNamespace

import pytest
from sqlalchemy import select
from test_sql_variant_integration import sources as sources
from test_sql_variant_integration import warehouse as warehouse
from test_wave20e_draft_and_composite import statement
from test_wave21h_draft_and_disclosure import PARENT, PARTS, merged, plan, release

from semantica_agent.core.errors import AppError
from semantica_agent.modules.distillation import synthesis_draft as draft
from semantica_agent.modules.distillation import synthesis_router as router
from semantica_agent.modules.distillation.evidence_identity import (
    evidence_fingerprint,
    semantic_fingerprint,
)
from semantica_agent.modules.distillation.public_projection import _restricted, project_public_prose
from semantica_agent.modules.distillation.sql_variant_admission import PinnedZoneBCatalog
from semantica_agent.modules.distillation.synthesis_records import (
    BatchRecord,
    digest,
    extract_attempt_restricted_identifiers,
)


@pytest.mark.parametrize("stage", ["extract", "repair"])
def test_failed_receipts_replay_without_prose(warehouse, sources, stage):
    prose = ["的", "仅", "数据范围", "快照范围"]
    names = ["A", "F", "abc", "a_b", "a.b", "a.b.c", "_a0"]
    attempts = [dict(restricted_identifiers=prose + names + ['"x"', "`y`"])]
    expected = set(names) | {"x", "y"}
    assert extract_attempt_restricted_identifiers(attempts) == expected
    text = "甲的快照范围仅包含乙的数据范围。"
    assert not _restricted(text, prose)
    rule, peer = statement("甲", assertion=text), statement("乙")
    context = release(warehouse, rule, peer)
    with warehouse[2].begin() as db:
        run = merged(db, context, stage, rule)
        sibling = merged(db, context, stage, peer)
        sibling.phase = "blocked"
        db.add(
            BatchRecord(
                run_id=sibling.run_id,
                stage=stage,
                ordinal=1,
                inputs=[],
                digest=digest(attempts),
                state="failed",
                result={},
                attempts=attempts,
            )
        )
        db.flush()
        restricted = router._run_restricted(db, [run.run_id])
        assert expected <= restricted and not restricted.intersection(prose)
        assert all(_restricted(value, restricted) for value in expected)
        assert not _restricted(text, restricted)
        plan(warehouse, db, run)
        assert run.proposal_id, run.blocker
        draft.check_routes(db, db.get(draft.DistillationProposal, run.proposal_id), [run])


def test_inferred_word_exception_requires_opaque_code_and_no_stronger_proof(warehouse, sources):
    code = "AAA-BBB-XYZ-001"
    rule = statement("甲", assertion=f"甲的编号为 {code}。")
    peer = statement("乙", assertion="| xyz | ✅ | — | — |")
    context = release(warehouse, rule, peer)
    with warehouse[2].begin() as db:
        run = merged(db, context, "proof", rule)
        sibling = merged(db, context, "proof", peer)
        sibling.phase = "blocked"
        db.flush()
        catalog = PinnedZoneBCatalog.from_session(db, run.project_id, run.frozen["b_snapshot_ref"])
        column = next(c for t in catalog.tables for c in t.columns if c.isalpha())
        row = db.scalar(select(draft.Evidence).filter_by(run_id=sibling.run_id))
        declaration = statement("乙", assertion=f"{peer.assertion}\n| {column} | ✅ | — | — |")
        row.rules = [dict(row.rules[0], rule=declaration.model_dump())]
        db.flush()
        preview = router._run_restricted(db, router._planning_run_ids(db, run))
        planning = router._run_restricted(db, [run.run_id], catalog=catalog)
        assert preview == planning
        for restricted in (preview, planning):
            assert {"xyz", column} <= restricted
            assert project_public_prose(
                rule.assertion,
                source_text=rule.assertion,
                restricted_identifiers=restricted,
                strict_sql=False,
            )
            for text in (
                f"AAA-{column.upper()}-001",
                f"{code} xyz",
                "`XYZ`",
                "a.xyz",
                "AAA-xyz-001",
                f"`{code}`",
                "AAA-XYZ",
            ):
                assert _restricted(text, restricted), text
        row.mentions = [dict(physical_candidates=[dict(proposed_column="XYZ")])]
        db.flush()
        assert _restricted(code, router._run_restricted(db, [run.run_id]))
        row.mentions = []
        db.add(
            BatchRecord(
                run_id=sibling.run_id,
                stage="extract",
                ordinal=1,
                inputs=[],
                digest=digest(code),
                state="failed",
                result={},
                attempts=[dict(restricted_identifiers=["xyz"])],
            )
        )
        db.flush()
        assert _restricted(code, router._run_restricted(db, [run.run_id]))


@pytest.mark.parametrize(
    "title",
    [
        "角色",
        "业务角色",
        "定位",
        "核心定位",
        "说明",
        "组件说明",
        "组成项说明",
        "role",
        "description",
    ],
)
def test_signed_full_row_proves_role_but_not_middle_code(title):
    row = "| [乙](./乙.md) | AAA-001 | 乙的核心定位 |"
    lines = [f"| 组成项 | 编号 | {title} |", "|---|---|---|", row]
    anchor = dict(
        project_id="p", doc_id="d", version_id="v", parser_version="1", section_id="s",
        start_line=3, end_line=3,
    )
    source = SimpleNamespace(anchor=anchor, fingerprint=evidence_fingerprint(anchor, row))
    assert draft._component_role(statement("乙", assertion=row), source, lines)
    assert not draft._component_role(statement("乙", assertion="AAA-001"), source, lines)


@pytest.mark.parametrize(
    "assertion", [None, "乙的核心定位", "乙：乙的核心定位", "乙的业务角色是乙的核心定位"]
)
def test_linked_role_rechecked_at_approval(warehouse, sources, assertion):
    code = "AAA-BBB-001" if assertion is None else "AAA-001"
    excerpt = f"| [乙](./乙.md) | {code} | 乙的核心定位 |"
    rules = [PARENT, statement("乙", assertion=excerpt), *PARTS[1:]]
    header = "| 组件 | 编号 | 定位 |\n|---|---|---|\n"
    context = release(warehouse, *rules, header=header)
    with warehouse[2].begin() as db:
        runs = [merged(db, context, "linked", rule) for rule in rules]
        if assertion:
            row = db.scalar(select(draft.Evidence).filter_by(run_id=runs[1].run_id))
            cell = statement("乙", assertion=assertion)
            row.rules = [
                dict(row.rules[0], rule=cell.model_dump(), fingerprint=semantic_fingerprint(cell))
            ]
            db.flush()
        plan(warehouse, db, runs[0])
        assert runs[0].proposal_id, [r.blocker for r in runs]
        proposal = db.get(draft.DistillationProposal, runs[0].proposal_id)
        draft.check_routes(db, proposal, runs)
        doc = db.get(draft.ZoneADocumentVersion, context[2])
        doc.normalized_text = doc.normalized_text.replace("| 定位 |", "| 编号 |")
        db.flush()
        with pytest.raises(AppError):
            draft.check_routes(db, proposal, runs)


@pytest.mark.parametrize(
    "label, middle, header, separator",
    [
        ("[乙](./乙.md)", "乙不是甲的组成部分", "role", "---"),
        ("[乙](./乙.md)", "[乙](./乙.md)不是甲的组成部分", "role", "---"),
        ("[乙](./乙.md)", "乙不是[甲](./甲.md)的组成部分", "role", "---"),
        ("[丙](./乙.md)", "AAA-001", "定位", "---"),
        ("[乙]()", "AAA-001", "定位", "---"),
        ("乙", "AAA-001", "编号", "---"),
        ("乙", "AAA-001", "description", "--"),
    ],
)
def test_unproven_linked_role_blocks_composition(
    warehouse, sources, label, middle, header, separator
):
    excerpt = f"| {label} | {middle} | 角色一 |"
    rules = [PARENT, statement("乙", assertion=excerpt), *PARTS[1:]]
    table = f"| 组件 | 编号 | {header} |\n|---|---|{separator}|\n"
    context = release(warehouse, *rules, header=table)
    with warehouse[2].begin() as db:
        runs = [merged(db, context, "negative", rule) for rule in rules]
        row = db.scalar(select(draft.Evidence).filter_by(run_id=runs[1].run_id))
        cell = statement("乙", assertion="角色一")
        row.rules = [
            dict(row.rules[0], rule=cell.model_dump(), fingerprint=semantic_fingerprint(cell))
        ]
        db.flush()
        plan(warehouse, db, runs[0])
        assert runs[0].blocker_code == "UNRESOLVED_REFERENCE"


def test_w22e_r1_review_regressions(warehouse, sources):
    from semantica_agent.modules.distillation.public_projection import (
        InferredDimension,
        _restricted,
        physical_restrictions,
        project_public_prose,
    )

    # B1: Quoted and unquoted harvested ASCII hyphen/space identifiers survive round-trip & match.
    kept = physical_restrictions(
        ['"a-b"', "`c-d`", '"col a"', "a-b", "col a", "col_t", "的", "仅", "数据范围"]
    )
    assert kept == {"a-b", "c-d", "col a", "col_t"}
    assert physical_restrictions(kept) == kept
    assert _restricted("字段 a-b 说明", kept)
    assert _restricted('字段 "col a" 用于统计。', kept)
    assert not _restricted("正常中文数据范围说明", kept)

    # B3: HTML-encoded backticks or dots cannot bypass InferredDimension document-code protection.
    inferred = {InferredDimension("xyz")}
    assert not _restricted("AAA-XYZ-001", inferred)
    assert _restricted("`AAA-XYZ-001`", inferred)
    assert _restricted("&#96;AAA-XYZ-001&#96;", inferred)
    assert _restricted("a.AAA-XYZ-001", inferred)
    assert _restricted("a&#46;AAA-XYZ-001", inferred)
    assert (
        project_public_prose(
            "&#96;AAA-XYZ-001&#96;",
            source_text="&#96;AAA-XYZ-001&#96;",
            restricted_identifiers=inferred,
            strict_sql=False,
        )
        is None
    )
    assert (
        project_public_prose(
            "a&#46;AAA-XYZ-001",
            source_text="a&#46;AAA-XYZ-001",
            restricted_identifiers=inferred,
            strict_sql=False,
        )
        is None
    )

    # B4: Sibling ancestor traversal yields value+type parity across planning/preview/approval.
    rule = statement("甲", assertion="甲的编号为 ZZZ-ABC-001。")
    peer = statement("乙", assertion="| abc | ✅ | — | — |")
    context = release(warehouse, rule, peer)
    with warehouse[2].begin() as db:
        run = merged(db, context, "b4parity", rule)
        prev_sibling = merged(db, context, "b4parity", peer)
        prev_sibling.phase = "blocked"
        db.flush()
        db.add(
            BatchRecord(
                run_id=prev_sibling.run_id,
                stage="extract",
                ordinal=1,
                inputs=[],
                digest=digest("b4parity"),
                state="failed",
                result={},
                attempts=[dict(restricted_identifiers=["abc"])],
            )
        )
        sibling = merged(db, context, "b4parity", peer)
        sibling.phase = "blocked"
        sibling.previous_id = prev_sibling.run_id
        db.flush()
        planning_set = router._run_restricted(db, [run.run_id])
        preview_set = router._run_restricted(db, [run.run_id, sibling.run_id])
        assert {(str(v), type(v)) for v in planning_set} == {
            (str(v), type(v)) for v in preview_set
        }
        assert _restricted("ZZZ-ABC-001", planning_set)
        assert _restricted("ZZZ-ABC-001", preview_set)

    # B5: Partial excerpt (piped or outer-pipe-less) cannot impersonate column 0 component.
    from semantica_agent.modules.distillation.evidence_identity import evidence_fingerprint

    for row_line, partial_excerpt in (
        ("| 丙 | [乙](./乙.md) | 业务角色：角色一 |", "| [乙](./乙.md) | 业务角色：角色一 |"),
        ("丙 | [乙](./乙.md) | 业务角色：角色一", "| [乙](./乙.md) | 业务角色：角色一"),
    ):
        table_lines = ["| 组件 | 编号 | 定位 |", "|---|---|---|", row_line]
        anchor = {
            "project_id": "p1",
            "doc_id": "d1",
            "version_id": "v1",
            "parser_version": "v1",
            "section_id": "s1",
            "start_line": 3,
            "end_line": 3,
            "start_offset": row_line.index(partial_excerpt),
            "end_offset": len(row_line),
        }
        dep = statement("乙", assertion=partial_excerpt)
        src = type(
            "Src",
            (),
            {
                "anchor": anchor,
                "fingerprint": evidence_fingerprint(anchor, partial_excerpt),
            },
        )()
        assert not draft._component_role(dep, src, table_lines)

