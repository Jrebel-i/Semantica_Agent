"""Measure offline tooling. Use the same --fixture-root for both implementations."""

import argparse
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from bench_common import measure


def benchmark(root, fixture, tmp, samples, plan_only):
    # The selector discovers tests relative to its own file. Keep that test tree,
    # the changed file list and the Git diff fixed across versions.
    selector = tmp / "scripts/test_changes.py"
    selector.parent.mkdir()
    shutil.copyfile(root / "scripts/test_changes.py", selector)
    for name in ("backend", "web"):
        (tmp / name).symlink_to(fixture / name, target_is_directory=True)
    if plan_only:
        git_dir = subprocess.check_output(
            ["git", "rev-parse", "--absolute-git-dir"], cwd=fixture, text=True
        ).strip()
        env = dict(os.environ, GIT_DIR=git_dir, GIT_WORK_TREE=str(fixture))

        def cli_plan():
            return subprocess.check_output(
                [sys.executable, str(selector), "--plan"], cwd=fixture, env=env
            )

        measure("plan_cli", cli_plan, samples=samples)
        return
    select = runpy.run_path(str(selector))["select_tests"]
    corpus = runpy.run_path(str(root / "scripts/synthesis_corpus.py"))
    modules = fixture / "backend/src/semantica_agent/modules"

    def summary(result):
        return (
            sorted(result.backend),
            sorted(result.web),
            result.all_backend,
            result.all_web,
            result.contract,
            sorted(result.reasons),
        )

    cases = {
        "query": [modules / "query/plans.py"],
        "distillation": (modules / "distillation").glob("*.py"),
        "web": (p for p in (fixture / "web/src").rglob("*.ts*") if ".test." not in p.name),
        "modules": modules.rglob("*.py"),
    }
    for name, files in cases.items():
        paths = sorted(p.relative_to(fixture).as_posix() for p in files)
        measure(
            f"select_{name}_{len(paths)}",
            lambda paths=paths: select(paths),
            samples=samples,
            result=summary,
        )

    refs = ["example.invalid/app@sha256:" + "a" * 64, "example.invalid/runner@sha256:" + "b" * 64]

    def validate_images():
        # One release validates both returned references during build and again when rendering.
        return subprocess.check_output(
            [
                "bash",
                "-c",
                'source "$0"; for ref; do validate_image_digest "$ref"; echo "$ref"; done',
                str(root / "deploy/scripts/lib.sh"),
                *refs,
                *refs,
            ],
            env={"PATH": os.environ["PATH"], "PYTHON_BIN": sys.executable},
            text=True,
        )

    measure("validate_release_images_4", validate_images, samples=samples)

    batch = tmp / "batch"
    runpy.run_path(str(fixture / "scripts/synthesis_corpus.py"))["freeze"](batch)
    measure("verify_corpus_1000", lambda: corpus["verify"](batch), samples=samples)

    def render():
        subprocess.run(
            ["bash", str(root / "deploy/scripts/render-manifests.sh")],
            env={
                "PATH": os.environ["PATH"],
                "PYTHON_BIN": sys.executable,
                "REPO_ROOT": str(fixture),
                "OUT_DIR": str(tmp),
                "APP_NAMESPACE": "bench",
                "TEST_DOMAIN": "bench.example.invalid",
                "APP_VERSION": "0.1.0",
                "GIT_SHA": "abcdef0",
                "RUN_ID": "bench-1",
                "APP_IMAGE_DIGEST": refs[0],
                "RUNNER_IMAGE_DIGEST": refs[1],
            },
            check=True,
        )
        return (tmp / "manifests.sha256").read_bytes()

    measure("render_manifests", render, samples=samples)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--fixture-root", type=Path)
    parser.add_argument("--repeat", type=int, default=5)
    parser.add_argument("--plan-only", action="store_true", help="Include startup and Git scans")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as folder:
        benchmark(
            args.root.resolve(),
            (args.fixture_root or args.root).resolve(),
            Path(folder),
            args.repeat,
            args.plan_only,
        )
