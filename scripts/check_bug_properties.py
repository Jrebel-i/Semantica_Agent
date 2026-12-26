"""Check the historical index against Git subjects and test names. No test is executed."""

import argparse
import ast
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASELINE = "5cfc21b"
FIX = re.compile(r"^(?:fix(?:\([^)]*\))?|修复)\s*[:：]", re.IGNORECASE)
STATES = ("已映射", "部分", "仅静态", "缺口", "已替代")
ENTRIES = ("工作台", "HTTP", "CLI", "MCP", "后台", "业务", "持久层", "交付")
REGRESSIONS = {
    "fa2d5d4": (86, 87, 88),
    "f78f691": (89, 95, 96, 97, 98),
    "c5ed02e": (90, 91, 92, 93, 94),
    "597070e": (110,),
    "c0b51aa": (111,),
    "f7f4dc8": (112,),
    "5006cce": (113,),
    "44ae364": (114,),
    "0bc6727": (115,),
    "19d6eb4": (116,),
    "c4df3bc": (117,),
    "2e5b9d8": (118,),
}
VITEST = re.compile(
    r"""^\s*(?:it|test)(?:\.each\([\s\S]*?\))?\s*\(\s*(["'`])([^\n]+?)\1\s*,""",
    re.MULTILINE,
)


def target_names(path, file):
    if path == "web/scripts/check-typecheck.mjs":
        return {""}
    text = file.read_text(encoding="utf-8")
    if file.suffix == ".py":
        return {
            node.name
            for node in ast.parse(text).body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and (
                (
                    (
                        file.name.startswith("test_")
                        or path == "deploy/verification/scenario_current.py"
                    )
                    and node.name.startswith("test_")
                )
                or (path == "web/scripts/bench-workbench.py" and node.name == "check_shell")
            )
        }
    return {name for _, name in VITEST.findall(text)} if ".test." in path else set()


def git_history(root, through):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=root, text=True).strip()

    if not (root / ".git").exists() or git("rev-parse", "--is-shallow-repository") == "true":
        return None, set()
    log = git("log", "--format=%H%x09%s", "--end-of-options", through, "--")
    # The fixed baseline indexes code origins independently of later fix subjects.
    origins = git(
        "log",
        "--no-merges",
        "--format=%H",
        BASELINE,
        "--",
        "backend",
        "web",
        "scripts",
        "tests",
        "deploy/scripts",
        "deploy/runner",
        "deploy/app",
        "deploy/k8s",
        "deploy/postgres",
        "deploy/verification/*.py",
    )
    return {line[:7]: line.partition("\t")[2] for line in log.splitlines()}, {
        line[:7] for line in origins.splitlines()
    }


def audit(root, lines, history=None, origins=()):
    """Validate the index in a source archive, optionally checking the full Git history."""
    counts, errors, seen, sources = Counter(), [], set(), {}
    targets, defects, defect_commits = {}, set(), set()
    pending = {
        (sha, issue)
        for sha, issues in REGRESSIONS.items()
        if history is None or sha in history
        for issue in issues
    }
    for n, line in enumerate(lines, 1):
        if not line.startswith("| `"):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) != 5 or cells[3] not in STATES:
            errors.append(f"{n}: invalid columns or state")
            continue
        source, surface, rule, state, tests = cells
        counts[state] += 1
        source, marker, identifier = source.partition("<br>")
        if marker:
            entries = surface.split("、")
            if (
                not re.fullmatch(r"D[0-9]{3}", identifier)
                or identifier in defects
                or BASELINE in source
                or set(entries).difference(ENTRIES)
                or len(set(entries)) != len(entries)
            ):
                errors.append(f"{n}: invalid defect or entries {identifier} {surface}")
            defects.add(identifier)
            counts["独立缺陷"] += 1
            if state == "已映射":
                counts["缺陷属性"] += 1
                counts.update(entries)
        commits = re.findall(r"`([a-f0-9]{7})`", source)
        if marker:
            defect_commits.update(commits)
        if (
            not commits
            or not surface
            or not rule
            or (history is not None and set(commits) - history.keys())
        ):
            errors.append(f"{n}: unknown source or empty rule {source}")
        seen.update(commits)
        issues = set(map(int, re.findall(r"#(\d+)\b", source)))
        matched = {
            (sha, issue) for sha in commits for issue in REGRESSIONS.get(sha, ()) if issue in issues
        }
        if len(matched) > 1:
            errors.append(f"{n}: each regression issue needs a separate row")
        if marker:
            pending -= matched
        refs = re.findall(r"(?:(示例|静态) )?`([^`]+)`", tests)
        canonical = "<br>".join(f"{kind} `{ref}`".strip() for kind, ref in refs) or "—"
        if tests != canonical or len({ref for _, ref in refs}) != len(refs):
            errors.append(f"{n}: malformed or duplicate target")
        kinds = {kind or "属性" for kind, _ in refs}
        if (
            (state == "已映射" and "属性" not in kinds)
            or (state == "仅静态" and kinds != {"静态"})
            or (state == "部分" and not refs)
            or (state in {"缺口", "已替代"} and refs)
        ):
            errors.append(f"{n}: status disagrees with targets")
        for kind, ref in refs:
            path, _, name = ref.partition("::")
            if path not in sources:
                file = root / path
                if not file.resolve().is_relative_to(root) or not file.is_file():
                    errors.append(f"{n}: missing test file {path}")
                    continue
                sources[path] = target_names(path, file)
            if name not in sources[path]:
                errors.append(f"{n}: missing test {ref}")
            elif targets.setdefault(ref, kind or "属性") != (kind or "属性"):
                errors.append(f"{n}: conflicting test classification {ref}")
    for sha, issue in sorted(pending):
        errors.append(f"unindexed {sha} #{issue}")
    if defects != {f"D{i:03d}" for i in range(1, len(defects) + 1)}:
        errors.append("missing defect identifier")
    for sha, subject in (history or {}).items():
        if sha not in seen and (sha in origins or FIX.match(subject)):
            errors.append(f"unindexed {sha} {subject}")
        elif sha in origins and FIX.match(subject) and sha not in defect_commits:
            errors.append(f"missing defect for {sha} {subject}")
    counts.update(targets.values())
    return counts, errors


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--through", default=BASELINE, help="last commit in the scope of the audit")
    parser.add_argument(
        "--strict",
        action="store_true",
        help="require a property per defect and reject missing, partial or static-only coverage",
    )
    args = parser.parse_args()
    history, origins = git_history(ROOT, args.through)
    if history is None:
        print("源代码归档或浅克隆，未校验 Git 历史。")
    else:
        fixes = sum(bool(FIX.match(subject)) for subject in history.values())
        print(f"源提交 {len(origins)} · 明确修复标题 {fixes} · 可达提交 {len(history)}")
    doc = (ROOT / "docs/bug-properties.md").read_text(encoding="utf-8")
    counts, errors = audit(ROOT, doc.splitlines(), history, origins)
    print(" · ".join(f"{state} {counts[state]}" for state in STATES))
    print(f"独立历史缺陷 {counts['独立缺陷']} · 已映射行为属性 {counts['缺陷属性']}")
    print("跨入口可重叠", " · ".join(f"{name} {counts[name]}" for name in ENTRIES))
    print(
        "去重定位",
        " · ".join(f"{kind} {counts[kind]}" for kind in ("属性", "示例", "静态")),
    )
    for error in errors:
        print(error, file=sys.stderr)
    unfinished = any(counts[key] for key in ("部分", "仅静态", "缺口")) or (
        counts["缺陷属性"] != counts["独立缺陷"]
    )
    sys.exit(int(bool(errors or (args.strict and unfinished))))
