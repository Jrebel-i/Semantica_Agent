"""Compare a Git baseline and the current tree, including non-ignored new files.

Run from the repository root. Count LF-delimited physical lines, including a
final unterminated line. Nonblank counts include comments. Files containing
NUL contribute bytes and file counts only. Deltas are worktree minus baseline.
"""

import argparse
import json
import os
import subprocess
from collections import Counter, defaultdict
from io import BytesIO
from pathlib import Path


def category(name):
    if ".generated." in name or name in (
        "web/contract/openapi.json",
        "backend/uv.lock",
        "web/pnpm-lock.yaml",
    ):
        return "generated"
    if name.startswith("init/") or name.endswith(".md"):
        return "docs"
    test_dirs = ("tests/", "backend/tests/", "web/src/test/")
    if name.startswith(test_dirs) or ".test." in name:
        return "tests"
    if name.startswith(("backend/migrations/", "backend/src/semantica_agent/_vendor/")):
        return "migrations_vendor"
    if name.startswith(("backend/src/", "web/src/")):
        return "application"
    return "other"


def git(*args, data=None):
    return subprocess.check_output(["git", *args], input=data)


def baseline(revision):
    # Read the actual blobs in one process, independent of checkout filters.
    entries = []
    for item in git("ls-tree", "-rz", revision).split(b"\0")[:-1]:
        meta, name = item.split(b"\t", 1)
        entries.append((os.fsdecode(name), meta.split()[2]))
    objects = b"".join(oid + b"\n" for _, oid in entries)
    stream = BytesIO(git("cat-file", "--batch", data=objects))
    for name, oid in entries:
        header = stream.readline().split()
        if len(header) != 3 or header[:2] != [oid, b"blob"]:
            raise ValueError(f"Missing or unsupported Git object for {name}")
        raw = stream.read(int(header[2]))
        if stream.read(1) != b"\n":
            raise ValueError(f"Incomplete Git object for {name}")
        yield name, raw


def worktree():
    deleted = set(git("ls-files", "--deleted", "-z").split(b"\0"))
    files = git("ls-files", "--cached", "--others", "--exclude-standard", "-z")
    for name in sorted(set(files.split(b"\0")[:-1]) - deleted):
        filename = os.fsdecode(name)
        path = Path(filename)
        raw = os.fsencode(os.readlink(path)) if path.is_symlink() else path.read_bytes()
        yield filename, raw


def count(files):
    empty = Counter(files=0, bytes=0, binary=0, lines=0, nonblank=0)
    groups = defaultdict(empty.copy)
    total = groups["total"]
    for name, raw in files:
        binary = b"\0" in raw
        lines = [] if binary else raw.split(b"\n")
        if lines and not lines[-1]:
            lines.pop()
        row = {
            "files": 1,
            "bytes": len(raw),
            "binary": int(binary),
            "lines": len(lines),
            "nonblank": sum(bool(line.strip()) for line in lines),
        }
        groups[category(name)].update(row)
        total.update(row)
    return groups


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="HEAD")
    args = parser.parse_args()
    if git("rev-parse", "--show-prefix").strip():
        parser.error("run from the repository root")
    target = f"{args.base}^{{commit}}"
    sha = git("rev-parse", "--verify", "--end-of-options", target).decode().strip()
    before, after = count(baseline(sha)), count(worktree())
    counts = {}
    for key in sorted(before.keys() | after.keys()):
        delta = after[key].copy()
        delta.subtract(before[key])
        counts[key] = {"baseline": before[key], "worktree": after[key], "delta": delta}
    print(json.dumps({"base": sha, "counts": counts}, indent=2))
