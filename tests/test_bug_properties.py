"""The inventory must distinguish missing coverage from obsolete test names."""

import re
from itertools import product

from scripts.check_bug_properties import ENTRIES, ROOT, audit


def test_repository_index_matches_current_test_names_without_git_metadata():
    doc = (ROOT / "docs/bug-properties.md").read_text(encoding="utf-8")
    counts, errors = audit(ROOT, doc.splitlines())
    assert not errors, errors
    assert counts["已映射"] and not counts["缺口"]
    # Index continuity alone cannot detect dropping the last audited defect.
    assert counts["缺陷属性"] == counts["独立缺陷"] >= 333
    assert set(range(1, 143)) <= {int(n) for n in re.findall(r"#(\d+)\b", doc)}
    assert all(counts[entry] for entry in ENTRIES)


def test_distinct_defects_do_not_count_tests_ports_or_supporting_evidence(tmp_path):
    (tmp_path / "test_contract.py").write_text("def test_v(): pass")
    target = "`test_contract.py::test_v`"
    for mask in range(1, 1 << len(ENTRIES)):
        entries = [entry for i, entry in enumerate(ENTRIES) if mask & (1 << i)]
        surface = "、".join(entries)
        rows = [
            f"| `ab12345`<br>D001 | {surface} | A | 已映射 | {target} |",
            f"| `ab12345`<br>D002 | {surface} | B | 部分 | {target} |",
            f"| `ab12345` | 补充 | C | 已映射 | {target} |",
        ]
        counts, errors = audit(tmp_path, rows, {"ab12345": "fix: two cases"})
        assert not errors
        assert counts["独立缺陷"] == 2 and counts["缺陷属性"] == counts["属性"] == 1
        assert [counts[entry] for entry in ENTRIES] == [
            int(entry in entries) for entry in ENTRIES
        ]


def test_malformed_or_repeated_defect_ids_and_entries_are_rejected(tmp_path):
    base = "| `ab12345`<br>D001 | 工作台 | A | 缺口 | — |"
    for change, replacement in (
        ("D001", "D003"),
        ("D001", "D1"),
        ("D001", "D001<br>D002"),
        ("工作台", "工作台、工作台"),
        ("工作台", "未知"),
        ("ab12345", "5cfc21b"),
    ):
        history = {"ab12345": "fix: one", "5cfc21b": "baseline"}
        assert audit(tmp_path, [base.replace(change, replacement)], history)[1]
    history = {"ab12345": "fix: one"}
    assert not audit(tmp_path, [base], history)[1]
    assert audit(tmp_path, [base, base], history)[1]


def test_archives_and_shallow_clones_do_not_require_missing_history(
    tmp_path, monkeypatch
):
    from scripts.check_bug_properties import git_history

    assert git_history(tmp_path, "HEAD") == (None, set())
    (tmp_path / ".git").mkdir()

    def shallow(args, **kwargs):
        assert args == ["git", "rev-parse", "--is-shallow-repository"]
        return "true\n"

    monkeypatch.setattr("subprocess.check_output", shallow)
    assert git_history(tmp_path, "HEAD") == (None, set())


def test_historical_sources_include_non_fix_titles_but_not_arbitrary_new_features(
    tmp_path,
):
    history = {"123abcd": "feat: baseline", "badc0de": "feat: later"}
    for required in (set(), {"123abcd"}):
        _, errors = audit(tmp_path, [], history, required)
        assert len(errors) == len(required)
        assert all("123abcd" in error for error in errors)


def test_every_combination_of_indexed_fixes_and_live_targets(tmp_path):
    path = tmp_path / "backend/tests/test_inventory.py"
    path.parent.mkdir(parents=True)
    history = {
        "abc1234": "fix: first",
        "def5678": "修复: second",
        "aaaaaaa": "feat: third",
    }
    for indexed, live in product(range(4), repeat=2):
        lines, code = [], []
        for n, sha in enumerate(list(history)[:2]):
            name = f"test_case_{n}"
            if indexed & (1 << n):
                lines.append(
                    f"| `{sha}` | 业务 | 规则 | 已映射 | `backend/tests/test_inventory.py::{name}` |"
                )
            if live & (1 << n):
                code.append(f"def {name}(): pass")
        path.write_text("\n".join(code))
        counts, errors = audit(tmp_path, lines, history)
        assert counts["已映射"] == indexed.bit_count()
        assert len(errors) == 2 - (indexed & live).bit_count(), (lines, code, errors)


def test_missing_proof_is_not_silently_counted_as_covered(tmp_path):
    history = {"ab12345": "fix(ui): stale view"}
    for state in ("缺口", "部分", "已映射"):
        row = f"| `ab12345` #112 | 工作台 | 修订 | {state} | — |"
        counts, errors = audit(tmp_path, [row], history)
        assert bool(errors) == (state != "缺口")
        assert counts[state] == 1


def test_examples_and_source_checks_cannot_replace_behavior_properties(tmp_path):
    (tmp_path / "test_contract.py").write_text("def test_v(): pass")
    for state, prefix in product(("已映射", "仅静态"), ("", "静态 ", "示例 ")):
        row = f"| `ab12345` | 镜像 | 规则 | {state} | {prefix}`test_contract.py::test_v` |"
        _, errors = audit(tmp_path, [row], {"ab12345": "fix: deployment"})
        assert bool(errors) == (prefix != {"已映射": "", "仅静态": "静态 "}[state])


def test_malformed_or_duplicate_evidence_cannot_upgrade_coverage(tmp_path):
    (tmp_path / "test_contract.py").write_text("def test_v(): pass")
    ref = "`test_contract.py::test_v`"
    for target in (
        "示例" + ref,
        "静态  " + ref,
        "typo " + ref,
        ref + "<br>静态 " + ref,
    ):
        row = f"| `ab12345` | 镜像 | 规则 | 已映射 | {target} |"
        _, errors = audit(tmp_path, [row], {"ab12345": "fix: deployment"})
        assert errors, target


def test_shared_targets_count_once_and_keep_their_classification(tmp_path):
    (tmp_path / "test_contract.py").write_text("def test_v(): pass")
    ref = "`test_contract.py::test_v`"
    for kind in ("", "静态 ", "示例 "):
        rows = [
            f"| `ab12345` | 镜像 | 条件 | 已映射 | {ref} |",
            f"| `def5678` | 发布 | 另一条件 | 部分 | {kind}{ref} |",
        ]
        counts, errors = audit(
            tmp_path, rows, {"ab12345": "feat: first", "def5678": "feat: second"}
        )
        assert counts["属性"] == 1
        assert bool(errors) == bool(kind)


def test_each_regression_needs_its_own_issue_under_the_correct_commit(tmp_path):
    history = {
        "fa2d5d4": "feat: restore",
        "c5ed02e": "feat: approval",
        "f78f691": "feat: SQL",
    }
    rows = [
        f"| `{sha}` #{num}<br>D{num - 85:03d} | 业务 | 规则 | 缺口 | — |"
        for num, sha in enumerate(
            ["fa2d5d4"] * 3 + ["f78f691"] + ["c5ed02e"] * 5 + ["f78f691"] * 4,
            start=86,
        )
    ]
    assert not audit(tmp_path, rows, history)[1]
    for i in range(len(rows)):
        incomplete = rows.copy()
        incomplete[i] = rows[i].replace(f"#{86 + i}", "")
        errors = audit(tmp_path, incomplete, history)[1]
        assert len(errors) == 1 and errors[0].endswith(f"#{86 + i}")
    combined = rows[0].replace("#86", "#86 #87")
    assert audit(tmp_path, [combined, *rows[2:]], history)[1]


def test_known_regressions_cannot_be_downgraded_to_supporting_examples(tmp_path):
    for sha, issue in zip(
        (
            "597070e",
            "c0b51aa",
            "f7f4dc8",
            "5006cce",
            "44ae364",
            "0bc6727",
            "19d6eb4",
            "c4df3bc",
            "2e5b9d8",
        ),
        range(110, 119),
        strict=True,
    ):
        history = {sha: "perf: regression"}
        row = f"| `{sha}` #{issue}<br>D001 | 业务 | 规则 | 缺口 | — |"
        assert not audit(tmp_path, [row], history)[1]
        for marker in (f"#{issue}", "<br>D001"):
            assert audit(tmp_path, [row.replace(marker, "")], history)[1]
    row = "| `123abcd` | 交付 | 守护 | 缺口 | — |"
    assert audit(tmp_path, [row], {"123abcd": "fix: release"}, {"123abcd"})[1]


def test_web_titles_must_belong_to_executable_cases(tmp_path):
    path = tmp_path / "page.test.ts"
    row = "| `ab12345` | 工作台 | 修订 | 已映射 | `page.test.ts::choice %s` |"
    for call in ("it", "test", "it.each([1, 2])", "test.each([\n1, 2,\n])"):
        for prefix in ("", "// ", "const message = "):
            path.write_text(f"{prefix}{call}('choice %s', () => {{}})")
            errors = audit(tmp_path, [row], {"ab12345": "fix: stale choice"})[1]
            assert bool(errors) == bool(prefix)
