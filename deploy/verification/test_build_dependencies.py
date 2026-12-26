"""#76. Offline build checks for cached dependencies on Linux.

Run with python deploy/verification/test_build_dependencies.py. Requires pnpm
and uv caches (override the pnpm store with SEMANTICA_TEST_PNPM_STORE) and
Python 3.12. No Docker, remote cache or npm runner package is exercised.
"""

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[2]


def test_frozen_web_dependencies_across_sources_and_releases():
    with TemporaryDirectory() as tmp:
        web = Path(tmp)
        for name in ("package.json", "pnpm-lock.yaml"):
            shutil.copy2(ROOT / "web" / name, web)
        install = ["pnpm", "install", "--offline", "--frozen-lockfile"]
        if store := os.getenv("SEMANTICA_TEST_PNPM_STORE"):
            install.extend(["--store-dir", store])
        subprocess.run(install, cwd=web, check=True)

        # Exercise the real Vite metadata plugin with a tiny varying entry point.
        for name in ("vite.config.ts", "index.html"):
            shutil.copy2(ROOT / "web" / name, web)
        (web / "src").mkdir()
        bundles = []
        for revision, title in (("a", "old"), ("b", "old"), ("b", "new")):
            (web / "src/main.tsx").write_text(
                f'import React from "react"; document.title = "{title}" + React.version;'
            )
            env = dict(
                os.environ, SEMANTICA_GIT_SHA=revision, SEMANTICA_BUILD_ID=revision
            )
            subprocess.run(
                ["pnpm", "exec", "vite", "build"], cwd=web, env=env, check=True
            )
            meta = json.loads((web / "dist/build-meta.json").read_text())
            assert meta["git_sha"] == meta["build_id"] == revision
            bundles.append(meta["bundle_hash"])
        assert bundles[0] == bundles[1] != bundles[2]


def _probe_runner(pin, script):
    import runpy

    import pyarrow as pa
    import pyarrow.parquet as pq

    assert "pyarrow==" + pa.__version__ == pin
    runpy.run_path(script)
    column = Path(script).stem
    pq.write_table(pa.table({column: [1, None, 3]}), "result.parquet")
    summary = runpy.run_path("analyze_result.py")["_summarize"]("result.parquet", 3)
    assert [(c["name"], c["sum"], c["nulls"]) for c in summary] == [(column, "4", 1)]


def test_runner_wheel_across_agents():
    dockerfile = (ROOT / "deploy/runner/Dockerfile").read_text()
    (pin,) = re.findall(r"\bpyarrow==[0-9.]+", dockerfile)
    install = ["uv", "pip", "install", "--offline", "--only-binary", ":all:"]
    with TemporaryDirectory() as tmp:
        runner = Path(tmp)
        python = runner / ".venv/bin/python"
        subprocess.run(
            ["uv", "venv", "--offline", "--python", "3.12"], cwd=runner, check=True
        )
        subprocess.run(
            [*install, "--python", python, pin],
            cwd=runner,
            check=True,
        )
        source = ROOT / "backend/src/semantica_agent/modules/chat"
        shutil.copy2(source / "analyze_result.py", runner)
        for script in ("pi_runner.py", "claude_cli.py", "codex_cli.py"):
            shutil.copy2(source / script, runner)
            subprocess.run(
                [python, "-I", Path(__file__).resolve(), "--probe", pin, script],
                cwd=runner,
                check=True,
            )


if __name__ == "__main__":
    if sys.argv[1:2] == ["--probe"]:
        _probe_runner(*sys.argv[2:])
    else:
        test_runner_wheel_across_agents()
        test_frozen_web_dependencies_across_sources_and_releases()
