"""Select local regression checks from working-tree changes. See scripts/README.md."""

import argparse
import hashlib
import os
import shutil
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACK = ROOT / "backend"
WEB = ROOT / "web"

# Include consumers with behavior that a direct import graph would miss (HTTP, jobs, etc.).
BACKEND = {
    "projects": "operations_audit* projects project_pg postgres_projects pg_* migrations auth rbac build* retrieval*",
    "query": "mcp_validation_parity operations_audit result_analysis analyze_result cli_execution* result_input confirmation_scope jobs sql_history eval_* cli_clarifications chat_clarifications chat_choices sample_* query_* project_mcp pg_mcp join_proofs chat_sessions",
    "mcp": (
        "mcp_* cli_execution* cli_clarifications chat_clarifications chat_choices ticket* feedback* query_* project_mcp mcp_metadata pg_mcp pg_retention service_accounts "
        "retrieval* build_sources spa_deeplinks"
    ),
    "retrieval": "project_mcp pg_* retrieval* build* snapshot_*",
    "builds": (
        "eval_runs paged_tools frozen_sources evidence_sources synthesis_router "
        "mcp_metadata join_proofs pg_* postgres_projects retrieval* ossie_export "
        "query_results alignment regeneration review_* build* jobs migrations zone_b_publication zone_c_git_commit snapshot_*"
    ),
    "warehouse": (
        "result_input query_results query_worker sample_* query_sample mcp_metadata pg_mcp dtb_* zone_b_* "
        "lineage_regressions mapping_* multifile_revision_freeze build*"
    ),
    "documents": (
        "evidence_sources synthesis_router document* snapshot_* snapshot_store multifile_revision_freeze "
        "zone_c_git_commit build*"
    ),
    "semantics": (
        "review_* alignment join_proofs ossie_export semantics mapping_* zone_c_git_commit "
        "multifile_revision_freeze snapshot_approval build*"
    ),
    "distillation": (
        "semantic_* migration_delivery multifile_revision_freeze synthesis_* evidence_* budget_ledger paged_tools alignment regeneration review_* jobs scenario_review feedback* conversation_sources sql_history chat_pg frozen_sources investigation join_proofs distillation_* "
        "multifile_revision_freeze zone_c_git_commit "
        "mapping_ledger build*"
    ),
    "chat": "eval_runs eval_rejection mcp_turn mcp_validation_parity result_analysis analyze_result query_results query_execution* confirmation_scope cli_clarifications runner_turns claude_cli codex_cli cli_bridge chat* ticket* feedback* personal_* model_gateway migrations",
    "evaluation": "eval_* jobs query_execution query_worker pg_retention ticket* chat_runs chat_pg project_mcp pg_mcp query_plans migrations",
    "workspace": "chat* workspace personal_* model_gateway service_accounts credentials",
    "operations": "traces rbac query_execution query_results runner_turns operations_* agent_runners_* personal_model_pool synthesis_budget document_migration build*",
    "jobs": "jobs eval_runs eval_queries review_* regeneration query_worker query_execution* feedback* document_migration zone_c_git_commit system_events build*",
    "system": "system_events probes_and_version spa_deeplinks",
}
# Component and API prefixes -> test name prefixes.
FRONTEND = {
    "retrieval": "RetrievalFlow RbacFlow WorkbenchShell",
    "build": "BuildFlow DtbPull WorkbenchShell RbacFlow",
    "dtbpull warehouse zoneb": "DtbPull ZoneB MappingLedger",
    "zonea documents knowledgemigration migration usemigration": "ZoneA DistillationMultifile KnowledgeMigration",
    "zonec semantics mapping": "ZoneC MappingLedger DistillationGit semanticsApi",
    "distillation joinevidence feedback reviewbatch reviewregenerate alignmentreview": "KnowledgeMigration ReviewBatch FeedbackPanel FeedbackScan feedbackScan Distillation MappingLedger",
    "evaluation case goldform ticket": "EvaluationFlow CasePanel caseGold TicketFlow ChatSessionsFlow chatRun WorkbenchShell",
    "cliplans query usemessagequery chat usechat useattachments clarification cliclarification": (
        "QueryCard queryPlan queryPreview ChatSessionsFlow Personal WorkbenchShell chatRun sseParser "
        "apiClient"
    ),
    "personal usepersonal workspace askmodel credentials": "ChatSessionsFlow Personal AgentRunners",
    "audit agentrunners platformadmin platformmodel operations": "audit AgentRunners PlatformAdmin PersonalSettings",
    "projects": "Projects WorkbenchShell",
    "system jobs": "System",
    "dingtalk login auth iam rbac": "DingTalk Auth Rbac WorkbenchShell",
}
CONTRACT = {"web/contract/openapi.json", "web/src/api/schema.generated.ts"}


@dataclass
class Plan:
    backend: set[str] = field(default_factory=set)
    web: set[str] = field(default_factory=set)
    all_backend: bool = False
    all_web: bool = False
    contract: bool = False
    reasons: set[str] = field(default_factory=set)

    @property
    def parallel(self):
        return bool(self.web) and not (self.all_backend or self.all_web)


def select_tests(paths):
    plan = Plan()
    for name in paths:
        path = Path(name)
        if name in CONTRACT:
            plan.contract = True
        elif name == "backend/src/semantica_agent/request_budget.py":
            plan.reasons.add("后台模型窗口和请求预算")
            plan.backend.update(f"tests/test_{key}.py" for key in (
                "synthesis_budget", "budget_ledger", "paged_tools", "investigation", "feedback",
                "operations_admin", "document_batches", "document_migration",
            ))
            plan.web.update({"src/components/PlatformAdminFlow.test.tsx", "src/components/FeedbackPanel.test.tsx"})
            plan.contract = True
        elif name=="backend/tests/mcp_sdk_client.py":
            plan.backend.add("tests/test_mcp_sdk.py")
        elif name.startswith("backend/tests/test_") and (ROOT / path).is_file():
            plan.reasons.add("改动的后端用例")
            plan.backend.add(str(path.relative_to("backend")))
        elif (
            name.startswith("web/src/")
            and ".test." in path.name
            and (ROOT / path).is_file()
        ):
            plan.reasons.add("改动的前端用例")
            plan.web.add(str(path.relative_to("web")))
        elif name.startswith("backend/migrations/versions/"):
            plan.backend.add("tests/test_migrations.py")
            plan.reasons.add("数据库迁移")
        elif name.startswith("backend/"):
            module = (
                path.parts[4]
                if name.startswith("backend/src/semantica_agent/modules/")
                else ""
            )
            if module not in BACKEND:
                plan.all_backend = True
                plan.reasons.add(f"后端公共或未映射路径 {name}")
            else:
                plan.reasons.add(f"后端 {module} 和相关消费者")
                for pattern in BACKEND[module].split():
                    plan.backend.update(
                        str(f.relative_to(BACK))
                        for f in (BACK / "tests").glob(f"test_{pattern}.py")
                    )
            if path.name in {"router.py", "audit.py", "cli_plans.py", "analysis.py", "cli_execution.py", "result_export.py", "scans.py", "app.py", "openapi_export.py"} or path.name.endswith("_router.py"):
                plan.contract = True
                if module in {"query", "mcp"}:
                    plan.web.update({
                        "src/components/ChatSessionsFlow.test.tsx",
                        "src/components/WorkbenchShell.test.tsx",
                    })
        elif name.startswith("web/"):
            for prefixes, targets in FRONTEND.items():
                if name.startswith(
                    ("web/src/components/", "web/src/lib/")
                ) and path.stem.lower().startswith(tuple(prefixes.split())):
                    plan.reasons.add(f"前端 {targets}")
                    plan.web.update(
                        str(f.relative_to(WEB))
                        for f in (WEB / "src").rglob("*.test.ts*")
                        if f.stem.startswith(tuple(targets.split()))
                    )
                    break
            else:
                plan.all_web = True
                plan.reasons.add(f"前端公共或未映射路径 {name}")
        elif name.startswith("deploy/"):
            plan.backend.add("tests/test_release_pipeline.py")
            plan.reasons.add("部署")
        elif name.startswith("init/c_zone/") and path.suffix in {".yml", ".yaml"}:
            plan.reasons.add("C 区结构化样例")
            plan.backend.update(
                {"tests/test_semantics.py", "tests/test_zone_c_git_commit.py"}
            )
        elif name.startswith(("scripts/", "tests/")):
            plan.reasons.add("仓库脚本及守护测试")
            plan.backend.add("../tests")
    if plan.contract:
        plan.reasons.add("API 契约")
    if plan.contract and not plan.web:
        plan.all_web = True
    return plan


def changed_paths(base):
    def git(*args):
        data = subprocess.check_output(["git", *args], cwd=ROOT)
        return [os.fsdecode(item) for item in data.split(b"\0") if item]

    return git("diff", "--no-renames", "--name-only", "-z", base, "--") + git(
        "ls-files", "--others", "--exclude-standard", "-z"
    )


def native_tools(tmp, need_web):
    """Keep dependency trees off Windows mounts. Never reuse a previous source snapshot."""
    cache = Path.home() / ".cache" / "semantica-checks"
    # Different checkouts may use different locked Python packages.
    lock = hashlib.sha256((BACK / "uv.lock").read_bytes()).hexdigest()
    venv = cache / lock
    subprocess.run(
        ["uv", "sync", "--offline", "--frozen", "--no-install-project"],
        cwd=BACK,
        env={**os.environ, "UV_PROJECT_ENVIRONMENT": str(venv)},
        check=True,
    )
    if not need_web:
        return venv, WEB
    web = tmp / "web"
    shutil.copytree(
        WEB,
        web,
        ignore=shutil.ignore_patterns("node_modules", "dist", ".env*", "*.tsbuildinfo"),
    )
    key = hashlib.sha256()
    for file in ("package.json", "pnpm-lock.yaml"):
        key.update((web / file).read_bytes())
    for command in ("pnpm", "node"):
        key.update(subprocess.check_output([command, "--version"], cwd=WEB))
    deps = cache / key.hexdigest()
    if not (deps / "ready").exists():
        deps.mkdir(parents=True, exist_ok=True)
        for file in ("package.json", "pnpm-lock.yaml"):
            shutil.copy2(web / file, deps / file)
        store = subprocess.check_output(
            ["pnpm", "store", "path"], cwd=WEB, text=True
        ).strip()
        subprocess.run(
            [
                "pnpm",
                "install",
                "--offline",
                "--store-dir",
                store,
                "--frozen-lockfile",
                "--ignore-scripts",
            ],
            cwd=deps,
            check=True,
        )
        (deps / "ready").touch()
    (web / "node_modules").symlink_to(deps / "node_modules", target_is_directory=True)
    return venv, web


def run(plan, tmp, args):
    need_web = plan.all_web or plan.web or plan.contract or args.build
    venv, web = native_tools(tmp, need_web) if args.native else (BACK / ".venv", WEB)
    source = BACK / "src"
    overrides = []
    if args.native and (plan.all_backend or plan.backend or plan.contract):
        # Keep migration discovery and Python imports together. Tests stay in the checkout.
        for folder in ("src", "migrations"):
            shutil.copytree(
                BACK / folder,
                tmp / folder,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )
        shutil.copy2(BACK / "alembic.ini", tmp / "alembic.ini")
        source = tmp / "src"
        overrides = ["-o", "pythonpath="]
    home = tmp / "home"
    home.mkdir()
    env = {
        **os.environ,
        "HOME": str(home),
        "PYTHONPATH": str(source),
        "PATH": str(venv / "bin") + os.pathsep + os.environ["PATH"],
    }

    def check(cmd, cwd, job_env):
        print("+", " ".join(cmd), flush=True)
        return subprocess.run(cmd, cwd=cwd, env=job_env, check=False).returncode

    def backend():
        targets = ["tests/", "../tests"] if plan.all_backend else sorted(plan.backend)
        if "../tests" not in targets:
            targets.append("../tests/test_agents_size.py")
        return check(
            [str(venv / "bin/python"), "-m", "pytest", "-q", *overrides, *targets],
            BACK,
            env,
        )

    def frontend():
        if not need_web:
            return 0
        if plan.contract and check(["pnpm", "check:contract"], web, os.environ):
            return 1
        if args.build and check(["pnpm", "build"], web, os.environ):
            return 1
        return check(
            [
                "pnpm",
                "vitest",
                "run",
                "--minWorkers=1",
                "--maxWorkers=4",
                *([] if plan.all_web else sorted(plan.web)),
            ],
            web,
            os.environ,
        )

    if plan.contract:
        output = tmp / "openapi.json"
        if check(
            [
                str(venv / "bin/python"),
                "-c",
                "from semantica_agent.openapi_export import main; main()",
                str(output),
            ],
            BACK,
            env,
        ):
            return 1
        if output.read_bytes() != (web / "contract/openapi.json").read_bytes():
            raise SystemExit("OpenAPI 导出与已保存契约不一致")
    if plan.parallel and not args.serial:
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda task: task(), [backend, frontend]))
    else:
        results = [backend(), frontend()]
    return int(any(results))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base", default="HEAD", help="compare the working tree against this revision"
    )
    parser.add_argument("--plan", action="store_true", help="print selection only")
    parser.add_argument("--serial", action="store_true")
    parser.add_argument(
        "--native",
        action="store_true",
        help="use Linux-local offline dependencies and temporary web copy",
    )
    parser.add_argument(
        "--build", action="store_true", help="include production web build"
    )
    parser.add_argument(
        "--full", action="store_true", help="run both complete suites serially"
    )
    args = parser.parse_args()
    plan = select_tests(changed_paths(args.base))
    if args.full:
        plan.all_backend = plan.all_web = plan.contract = True
        plan.reasons.add("显式全量")
    print("依据", ", ".join(sorted(plan.reasons)) or "仅仓库守护", flush=True)
    print(
        "后端",
        "全量" if plan.all_backend else sorted(plan.backend),
        "含 AGENTS 大小守护",
    )
    print("前端", "全量" if plan.all_web else sorted(plan.web), "契约", plan.contract)
    print("局部并行" if plan.parallel and not args.serial else "串行", flush=True)
    if args.plan:
        return 0
    start = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="semantica-checks-") as folder:
        result = run(plan, Path(folder), args)
    print(f"耗时 {time.monotonic() - start:.1f} 秒")
    return result


if __name__ == "__main__":
    raise SystemExit(main())
