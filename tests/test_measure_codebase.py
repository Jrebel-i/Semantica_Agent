"""Exercise the public report against a real Git tree and its uncommitted changes."""

import json
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "measure_codebase.py"


def test_report_counts_each_live_path_once(tmp_path: Path, monkeypatch):
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    def write(name, data):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def report():
        command = [sys.executable, SCRIPT, "--base", "HEAD"]
        rows = json.loads(subprocess.check_output(command, cwd=tmp_path))["counts"]
        for group in rows.values():
            for field, delta in group["delta"].items():
                assert delta == group["worktree"][field] - group["baseline"][field]
        for snapshot, totals in rows["total"].items():
            for field, total in totals.items():
                assert total == sum(
                    row[snapshot][field] for key, row in rows.items() if key != "total"
                )
        return rows

    git("init", "-q")
    write(".gitignore", b"*.tmp\n")
    write("backend/src/main.py", b"a\n \nb")
    write("web/contract/openapi.json", b"{}\n")
    write("backend/migrations/versions/v1.py", b"# preserved\n")
    write("tests/test_app.py", b"test\n")
    write("init/example.html", b"")
    git("add", ".")
    identity = ("-c", "user.name=Test", "-c", "user.email=t@example.invalid")
    git(*identity, "commit", "-qm", "base")
    original = report()
    assert original["total"]["baseline"]["files"] == 6
    assert all(not any(row["delta"].values()) for row in original.values())

    write("backend/src/main.py", b"staged\n")
    git("add", "backend/src/main.py")
    write("backend/src/main.py", b"live\n\n")
    (tmp_path / "tests/test_app.py").unlink()
    write("web/src/中文 file.test.ts", b"1\r\n2\r\n3")
    write("ignore.tmp", b"ignored\n")
    write("raw.bin", b"\x00\n")
    rows = report()
    assert rows["application"]["delta"]["lines"] == -1
    assert rows["application"]["delta"]["nonblank"] == -1
    assert rows["tests"]["delta"]["lines"] == 2
    assert rows["tests"]["delta"]["files"] == 0
    assert rows["generated"]["worktree"]["lines"] == 1
    assert rows["migrations_vendor"]["worktree"]["lines"] == 1
    assert rows["docs"]["worktree"]["files"] == 1
    assert rows["total"]["delta"]["binary"] == 1
    assert rows["total"]["delta"]["files"] == 1
    assert rows["total"]["delta"]["lines"] == 1
    assert rows["total"]["delta"]["nonblank"] == 1

    git("rm", "web/contract/openapi.json")
    git("mv", "backend/src/main.py", "main.py")
    moved = report()
    assert moved["application"]["worktree"]["files"] == 0
    assert moved["generated"]["delta"]["files"] == -1
    assert moved["other"]["worktree"]["lines"] == 3
