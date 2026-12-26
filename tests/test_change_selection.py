"""Regression cases for the local change-based test runner."""

import ast
import sys
from itertools import permutations, product
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from test_changes import BENCHMARKS, select_tests


def test_warehouse_slices_both_sides():
    plan = select_tests(
        [
            "backend/src/semantica_agent/modules/warehouse/scheduler.py",
            "backend/migrations/versions/0025_zone_b_publication.py",
            "web/src/lib/warehouseApi.ts",
            "web/src/api/schema.generated.ts",
        ]
    )
    assert {
        "tests/test_dtb_schedule.py",
        "tests/test_migrations.py",
        "tests/test_zone_b_lineage.py",
    } <= plan.backend
    assert "tests/test_auth.py" not in plan.backend
    assert "src/components/DtbPullFlow.test.tsx" in plan.web
    assert "src/components/AuthFlow.test.tsx" not in plan.web
    assert plan.contract and plan.parallel
    assert "scripts/contract-aliases.test.mjs" in plan.web


def test_shared_or_unmapped_files_expand_only_their_side():
    assert select_tests(["web/src/App.tsx"]).all_web
    assert select_tests(["web/src/components/NewThing.tsx"]).all_web
    assert select_tests(["backend/src/semantica_agent/db/engine.py"]).all_backend
    assert not select_tests(["web/src/App.tsx"]).all_backend
    assert not select_tests(["backend/src/semantica_agent/app.py", "web/src/App.tsx"]).parallel


def test_changed_test_providers_select_only_their_transitive_consumers(tmp_path, monkeypatch):
    import os

    import test_changes

    tests = tmp_path / "backend/tests"
    tests.mkdir(parents=True)
    monkeypatch.setattr(test_changes, "ROOT", tmp_path)
    monkeypatch.setattr(test_changes, "BACK", tests.parent)

    def write(name, text):
        path = tests / (name + ".py")
        path.write_text(text, encoding="utf-8")
        return path

    write("test_a", "from test_c import value")
    write("test_x", "")
    bridge = write("bridge", "def fixture():\n    import os, test_a as helper")
    write("test_b", "from bridge import (\n    fixture as setup,\n)")
    write("test_c", "from .test_b import setup")
    write(
        "test_unrelated",
        '# note: import test_a\n"""\nimport test_a\n"""\nfrom ext import test_a',
    )
    original = bridge.stat()
    a, x = "backend/tests/test_a.py", "backend/tests/test_x.py"
    plan = select_tests([a])
    assert not plan.all_backend and plan.backend == backend_cases("a b c")
    write("test_added", "from tests import (test_b as first, test_x)")
    for paths in permutations([a, x]):
        assert select_tests(paths * 2).backend == backend_cases("a b c x added")
    write("bridge", "def fixture():\n    import os, test_x as helper")
    os.utime(bridge, ns=(original.st_atime_ns, original.st_mtime_ns))
    assert select_tests([a]).backend == backend_cases("a")
    assert select_tests([x]).backend == backend_cases("a b c x added")
    bridge.write_bytes(b"# coding: latin-1\n# \xe9\nimport test_a")
    assert select_tests([a]).backend == backend_cases("a b c added")
    for source in (b"# \xff", b"# coding: base64", "import test_ａ".encode()):
        bridge.write_bytes(source)
        assert select_tests([a]).backend == backend_cases("a b c added")
    bridge.unlink()
    assert select_tests([x]).backend == backend_cases("x added")
    (tests / "test_x.py").unlink()
    assert select_tests([x]).all_backend


def test_fixture_edits_include_users_of_shared_helpers():
    for name, cases in (
        ("migration_delivery", "governance_rework s17_integration stage2_semantic_v2"),
        ("stage1_obligation_repair", "semantic_migration_properties wave_c_stage1 stage1_p04_p05"),
        ("document_snapshots", "native_knowledge_topics distillation_scans migration_delivery"),
    ):
        plan = select_tests([f"backend/tests/test_{name}.py"])
        assert not plan.all_backend
        assert backend_cases(f"{name} {cases}") <= plan.backend


def test_docs_and_specific_tests():
    assert not select_tests(["docs/README.md"]).web
    assert select_tests(["backend/tests/test_auth.py"]).backend == {"tests/test_auth.py"}
    assert select_tests(["web/src/lib/routes.test.ts"]).web == {"src/lib/routes.test.ts"}


def test_native_runs_import_repo_scripts_and_current_source(tmp_path, monkeypatch):
    """#99. Reusing dependencies must never pin yesterday's source or hide root scripts."""
    import os
    from types import SimpleNamespace

    import test_changes

    repo = tmp_path / "checkout"
    back = repo / "backend"
    for folder in (repo / "scripts", repo / "tests", back / "src", back / "migrations"):
        folder.mkdir(parents=True)
    for name in ("uv.lock", "alembic.ini"):
        (back / name).touch()
    (repo / "scripts" / "synthesis_corpus.py").write_text("count = 1000")
    (repo / "tests" / "test_corpus.py").write_text(
        "def test_inputs():\n"
        "    import current\n"
        "    from scripts.synthesis_corpus import count\n"
        "    assert current.count == count\n"
    )
    monkeypatch.setattr(test_changes, "ROOT", repo)
    monkeypatch.setattr(test_changes, "BACK", back)
    monkeypatch.setenv("HOME", str(tmp_path))
    # Reuse the test interpreter in place of an offline dependency install.
    uv = tmp_path / "uv"
    uv.write_text('#!/bin/sh\nln -sfn "$TEST_VENV" "$UV_PROJECT_ENVIRONMENT"\n')
    uv.chmod(0o700)
    (tmp_path / ".cache/semantica-checks").mkdir(parents=True)
    monkeypatch.setenv("TEST_VENV", sys.prefix)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    plan = select_tests(["scripts/synthesis_corpus.py"])
    args = SimpleNamespace(native=True, build=False, serial=False)
    for folder, count, status in (("first", 1000, 0), ("second", 5, 1)):
        (back / "src" / "current.py").write_text(f"count = {count}")
        assert test_changes.run(plan, tmp_path / folder, args) == status


@pytest.mark.parametrize(
    "entry",
    [
        "web/scripts/generate-ossie-contract.mjs",
        "web/package.json",
        "web/contract/openapi.json",
        "web/src/api/schema.generated.ts",
        "backend/src/semantica_agent/modules/system/router.py",
    ],
)
def test_native_contract_reads_the_same_ossie_files_as_the_backend(tmp_path, monkeypatch, entry):
    import os
    from types import SimpleNamespace

    import test_changes

    plan = select_tests([entry])
    assert plan.contract and (test_changes.ROOT / entry).is_file()
    vendor = Path("backend/src/semantica_agent/_vendor/ossie/README.md")
    original = (test_changes.ROOT / vendor).read_bytes()
    checkout = tmp_path / "checkout"
    source = checkout / vendor
    source.parent.mkdir(parents=True)
    (checkout / "backend/migrations").mkdir()
    (checkout / "backend/alembic.ini").touch()
    monkeypatch.setattr(test_changes, "ROOT", checkout)
    monkeypatch.setattr(test_changes, "BACK", checkout / "backend")
    monkeypatch.setattr(
        test_changes, "native_tools", lambda tmp, need: (Path(sys.prefix), tmp / "web")
    )

    def run(command, *, cwd, **kwargs):
        if "-c" in command:
            package = Path(kwargs["env"]["PYTHONPATH"].split(os.pathsep)[0])
            exported.append((package / vendor.relative_to("backend/src")).read_bytes())
            Path(command[-1]).write_bytes(b"schema")
        if command == ["pnpm", "check:contract"]:
            checked.append((cwd.parent / vendor).read_bytes())
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(test_changes.subprocess, "run", run)
    args = SimpleNamespace(native=True, build=False, serial=True)
    # Reuse the plan after equal-length edits with identical mtimes and a restoration.
    for index, data in enumerate((original, original + b"A", original + b"B", original)):
        source.write_bytes(data)
        os.utime(source, (1800000000, 1800000000))
        work = tmp_path / f"run {index}"
        (work / "web/contract").mkdir(parents=True)
        (work / "web/contract/openapi.json").write_bytes(b"schema")
        monkeypatch.chdir(work)
        checked, exported = [], []
        assert test_changes.run(plan, work, args) == 0
        assert checked == [(test_changes.ROOT / vendor).read_bytes()]
        assert exported == checked == [data]


@pytest.mark.parametrize("serial,back,web", list(product((False, True), (0, 2), (0, 1))))
def test_parallel_failure_is_propagated(tmp_path, monkeypatch, serial, back, web):
    from threading import Barrier
    from types import SimpleNamespace

    import test_changes

    rendezvous = Barrier(2, timeout=10)
    seen = []

    def fake_run(command, **kwargs):
        seen.append(command)
        if not serial:
            rendezvous.wait()
        return SimpleNamespace(returncode=web if "vitest" in command else back)

    monkeypatch.setattr(test_changes.subprocess, "run", fake_run)
    plan = select_tests(["backend/tests/test_auth.py", "web/src/lib/routes.test.ts"])
    args = SimpleNamespace(native=False, build=False, serial=serial)
    assert test_changes.run(plan, tmp_path, args) == int(bool(back or web))
    assert len(seen) == 2
    assert any("../tests/test_agents_size.py" in cmd for cmd in seen)


def test_selection_is_a_union_and_sees_new_tests(monkeypatch, tmp_path):
    """#99. Permutations and repeated changes cannot displace a selected consumer."""
    import test_changes

    back, web = tmp_path / "backend", tmp_path / "web"
    monkeypatch.setattr(test_changes, "BACK", back)
    monkeypatch.setattr(test_changes, "WEB", web)
    (back / "tests").mkdir(parents=True)
    (web / "src/components").mkdir(parents=True)
    (back / "tests/test_query_plans.py").touch()
    (web / "src/components/ZoneADocuments.test.tsx").touch()
    changes = [
        "backend/src/semantica_agent/modules/query/plans.py",
        "backend/migrations/versions/new.py",
        "web/src/components/ZoneADocuments.tsx",
    ]
    previous = select_tests(changes)
    (back / "tests/test_query_new.py").touch()
    (web / "src/components/ZoneANew.test.tsx").touch()
    for paths in permutations(changes):
        plan = select_tests(paths * 2)
        assert plan.backend == previous.backend | {"tests/test_query_new.py"}
        assert plan.web == previous.web | {"src/components/ZoneANew.test.tsx"}
        assert plan.parallel and not plan.contract


def test_only_generated_contract_expands_frontend():
    plan = select_tests(["web/contract/openapi.json"])
    assert plan.contract and plan.all_web and not plan.parallel


@pytest.mark.parametrize(
    "path",
    [
        "package.json",
        "pnpm-lock.yaml",
        "scripts/check-contract.mjs",
        "scripts/contract-aliases.mjs",
        "scripts/contract-aliases.test.mjs",
        "scripts/generate-ossie-contract.mjs",
    ],
)
def test_contract_tooling_checks_generation_even_with_local_web_targets(path):
    plan = select_tests(["web/" + path, "web/src/components/ChatSessions.tsx"])
    assert plan.contract and plan.all_web and not plan.parallel


@pytest.mark.parametrize(
    "path",
    [
        "package.json",
        "pnpm-lock.yaml",
        "scripts/check-typecheck.mjs",
        "tsconfig.json",
        "tsconfig.app.json",
        "tsconfig.node.json",
    ],
)
def test_project_config_includes_typecheck_regression(path):
    plan = select_tests(["web/" + path, "web/src/lib/routes.test.ts"])
    assert plan.typecheck and plan.all_web
    assert not select_tests(["web/src/lib/routes.test.ts"]).typecheck


@pytest.mark.parametrize("status", [0, 1])
def test_full_check_propagates_the_project_typecheck_gate(tmp_path, monkeypatch, status):
    """#112. Passing the build alone cannot show that both TypeScript projects detect errors."""
    from types import SimpleNamespace

    import test_changes

    calls = []

    def check(command, **kwargs):
        if command[0] == "pnpm":
            calls.append(command[1])
        elif "-c" in command:
            Path(command[-1]).write_bytes(b"schema")
        return SimpleNamespace(returncode=status if "check:typecheck" in command else 0)

    (tmp_path / "contract").mkdir()
    (tmp_path / "contract/openapi.json").write_bytes(b"schema")
    monkeypatch.setattr(test_changes, "WEB", tmp_path)
    monkeypatch.setattr(test_changes, "changed_paths", lambda base: [])
    monkeypatch.setattr(test_changes.subprocess, "run", check)
    monkeypatch.setattr(sys, "argv", ["test_changes.py", "--full", "--build"])
    assert test_changes.main() == status
    assert calls == ["check:contract", "check:typecheck"] + ([] if status else ["build", "vitest"])


def imported_names(path):
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            parent = node.module if isinstance(node, ast.ImportFrom) else None
            for alias in node.names:
                yield f"{parent}.{alias.name}" if parent else alias.name


def test_property_tests_follow_every_direct_module_import(tmp_path, monkeypatch):
    """Select every direct import and the whole subject module for cross-module properties."""
    import test_changes

    # Mirror names once so hundreds of independent plans do not rescan a mounted checkout.
    tests = Path(__file__).resolve().parents[1] / "backend/tests"
    monkeypatch.setattr(test_changes, "BACK", tmp_path)
    (tmp_path / "tests").mkdir()
    consumers = {}
    for path in tests.glob("test_*.py"):
        (tmp_path / "tests" / path.name).touch()
        module_wide = path.name.endswith("_properties.py") or path.stem in {
            "test_invariant_proofs",
            "test_locked_fence",
            "test_pagination",
            "test_system_access",
            "test_operations_seed_pg",
            "test_operations_audit_pg",
            "test_model_policy",
            "test_synthesis_queries",
            "test_eval_reports",
        }
        for name in imported_names(path):
            if name.startswith("semantica_agent.modules."):
                _, _, module, *parts = name.split(".")
                stem = parts[0] if parts else "__init__"
                subject = f"modules/{module}/{stem}.py"
                if module_wide:
                    consumers.setdefault(f"modules/{module}/usecases.py", set()).add(
                        f"tests/{path.name}"
                    )
            elif name == "semantica_agent.request_budget" or name.startswith(
                "semantica_agent.request_budget."
            ):
                subject = "request_budget.py"
            else:
                continue
            consumers.setdefault(subject, set()).add(f"tests/{path.name}")
    # The largest individual slice was 78 of 220 files. Detect accidental suite-wide expansion.
    suite_size = len(list((tmp_path / "tests").iterdir()))
    for subject, cases in consumers.items():
        plan = select_tests([f"backend/src/semantica_agent/{subject}"])
        assert plan.all_backend or cases <= plan.backend, (subject, cases - plan.backend)
        if not plan.all_backend:
            assert len(plan.backend) <= suite_size * 0.4, subject
    model = select_tests(["backend/src/semantica_agent/modules/projects/models.py"])
    policy = select_tests(["backend/src/semantica_agent/modules/projects/usecases.py"])
    assert "tests/test_native_adp.py" in model.backend - policy.backend
    assert backend_cases("documents semantics locked_fence") <= policy.backend
    sandbox = select_tests(["backend/src/semantica_agent/modules/chat/sandbox.py"])
    journal = select_tests(["backend/src/semantica_agent/modules/chat/journal.py"])
    assert backend_cases("release_pipeline session_manager") <= sandbox.backend - journal.backend


def test_cross_module_properties_follow_their_sources(monkeypatch, tmp_path):
    import test_changes

    monkeypatch.setattr(test_changes, "BACK", tmp_path)
    (tmp_path / "tests").mkdir()
    owners = {
        "system": "pagination",
        "jobs": "job_properties locked_fence invariant_proofs eval_properties pagination",
        "builds": (
            "locked_fence publication_properties history_properties invariant_proofs "
            "eval_properties pagination operations_properties"
        ),
        "documents": (
            "publication_properties document_publication_properties history_properties "
            "semantic_migration_properties invariant_proofs pagination audit_properties "
            "synthesis_recovery_properties locked_fence"
        ),
        "semantics": "publication_properties history_properties invariant_proofs locked_fence",
        "projects": (
            "publication_properties iam_properties operations_properties invariant_proofs locked_fence"
        ),
        "query": "locked_fence query_properties eval_properties invariant_proofs",
        "warehouse": "query_properties history_properties invariant_proofs locked_fence",
        "distillation": (
            "audit_properties document_publication_properties semantic_migration_properties "
            "history_properties invariant_proofs pagination query_properties locked_fence "
            "synthesis_recovery_properties"
        ),
        "evaluation": "eval_properties invariant_proofs query_properties",
        "chat": "operations_properties eval_properties invariant_proofs workspace_properties",
        "operations": "operations_properties eval_properties invariant_proofs",
        "workspace": "workspace_properties",
    }
    for case in backend_cases(" ".join(owners.values())):
        (tmp_path / case).touch()
    for module, cases in owners.items():
        plan = select_tests([f"backend/src/semantica_agent/modules/{module}/usecases.py"])
        assert plan.backend == backend_cases(cases)
    iam = select_tests(["backend/src/semantica_agent/modules/iam/rbac_usecases.py"])
    assert iam.all_backend or backend_cases("locked_fence iam_properties") <= iam.backend
    monkeypatch.setattr(test_changes, "WEB", tmp_path)
    history = "src/components/HistoryProperties.test.tsx"
    (tmp_path / history).parent.mkdir(parents=True)
    (tmp_path / history).touch()
    assert history in select_tests(["web/src/components/MigrationReview.tsx"]).web
    rbac = "src/lib/rbac.test.ts"
    (tmp_path / rbac).parent.mkdir()
    (tmp_path / rbac).touch()
    assert rbac in select_tests(["web/src/lib/rbac.ts"]).web
    manager = select_tests(["deploy/runner/manager/server.py"])
    assert backend_cases("session_manager release_pipeline") <= manager.backend


def backend_cases(names):
    return {f"tests/test_{name}.py" for name in names.split()}


def test_snapshot_and_migration_consumers():
    # Damage discovered while retrying a query or reading its files must remain visible.
    readers = backend_cases("cli_execution query_worker withdrawal_disable_propagation")
    for source in ("builds/policy", "builds/impacts", "builds/visibility", "distillation/models"):
        plan = select_tests([f"backend/src/semantica_agent/modules/{source}.py"])
        assert not plan.all_backend
        assert readers <= plan.backend, source
    for module in ("system", "builds", "evaluation", "workspace", "chat", "operations"):
        plan = select_tests([f"backend/src/semantica_agent/modules/{module}/usecases.py"])
        assert not plan.all_backend
        assert "tests/test_operations_audit_pg.py" in plan.backend, module
    for revision, related in (
        ("0001_foundation_bootstrap", ""),
        ("0999_future_or_deleted", ""),
        ("0063_service_account_pages", "workspace_properties service_accounts"),
        ("0064_user_directory", "iam_properties pagination rbac"),
    ):
        plan = select_tests([f"backend/migrations/versions/{revision}.py"])
        assert not plan.all_backend
        assert backend_cases("migrations postgres_projects " + related) <= plan.backend


def test_database_schema_edits_check_both_migration_backends():
    import test_changes

    guards = backend_cases("migrations postgres_projects")
    root = test_changes.ROOT
    modules = root / test_changes.MODULES
    for path in modules.rglob("*.py"):
        if b"__tablename__" in path.read_bytes():
            plan = select_tests([path.relative_to(root).as_posix()])
            assert plan.all_backend == (path.parent.name in {"credentials", "iam"}), path
            assert plan.all_backend or guards <= plan.backend, path
    for path in (
        "backend/alembic.ini",
        "backend/migrations/env.py",
        "backend/src/semantica_agent/db/migrate.py",
    ):
        assert select_tests([path]).all_backend
    for path in (
        "distillation/semantic_extract.py",
        "documents/semantic_migration.py",
        "query/syntax.py",
    ):
        plan = select_tests([test_changes.MODULES + path])
        assert not plan.all_backend and guards.isdisjoint(plan.backend), path


def test_benchmark_edits_select_regressions_without_running_the_benchmarks():
    scripts = Path(__file__).resolve().parents[1] / "scripts"
    subjects = {
        "admin": "eval_properties operations_properties operations_audit system_access",
        "audit": "audit_properties semantic_audit_core",
        "chat": "chat_context chat_runs chat_sessions workspace_properties",
        "document_tree": "documents document_snapshots document_publication_properties locked_fence",
        "evaluation": "eval_reports eval_queries eval_properties eval_rejection eval_runs",
        "mcp": "mcp_properties iam_properties workspace workspace_properties",
        "migration": (
            "document_migration_properties semantic_migration_properties "
            "stage2_wave_b synthesis_recovery_properties wave_c_stage2"
        ),
        "operations": "iam_properties job_properties jobs rbac synthesis_queries",
        "proposals": (
            "distillation_review distillation_workflow_properties multifile_revision_freeze "
            "review_batch scenario_drafts synthesis_checkpoints synthesis_preview "
            "withdrawal_disable_propagation"
        ),
        "query": "query_properties query_execution query_execution_pg query_results query_worker",
        "release": "release_pipeline probes_and_version",
        "repair": (
            "audit_properties semantic_migration_properties semantic_wire_v3 "
            "stage1_obligation_repair stage1_p04_p05 stage1_wave_b wave_c_stage1"
        ),
        "retrieval": (
            "builds retrieval_properties publication_properties lineage_regressions "
            "dtb_schedule dtb_pull semantics join_proofs mapping_ledger remap_pg "
            "native_knowledge_topics single_asset_topic_read withdrawal_disable_propagation"
        ),
        "startup": "migrations postgres_projects probes_and_version system_access",
        "synthesis": (
            "distillation_workflow_properties synthesis_recovery_properties publication_properties "
            "synthesis_worker wave_d4_discovery wave_f_stage2_quarantine_barrier "
            "sql_variant_integration native_scenarios_pending zone_b_publication"
        ),
        "tooling": "release_pipeline",
        "variants": "sql_variant_admission sql_variant_integration",
    }
    names = {p.stem.removeprefix("bench_") for p in scripts.glob("bench_*.py")}
    assert names == BENCHMARKS.keys()
    names.remove("common")
    assert names == subjects.keys()
    common = select_tests(["scripts/bench_common.py"])
    assert not common.all_backend and all("bench_" not in p for p in common.backend)
    selected = set()
    for name in sorted(names):
        cases = subjects[name]
        source = scripts / f"bench_{name}.py"
        fixtures = {
            f"tests/{module.split('.')[0]}.py"
            for module in imported_names(source)
            if module.startswith("test_")
        }
        plan = select_tests([f"scripts/{source.name}"])
        assert not plan.all_backend and not plan.all_web
        expected = backend_cases(cases) | fixtures | {"../tests"}
        assert expected <= plan.backend <= common.backend, name
        assert plan.backend == backend_cases(BENCHMARKS[name]) | {"../tests"}, name
        selected.update(plan.backend)
    assert common.backend == selected


def test_direct_web_consumers_and_benchmark_selection(tmp_path, monkeypatch):
    import test_changes

    web = test_changes.WEB
    monkeypatch.setattr(test_changes, "WEB", tmp_path)
    for test in (web / "src").rglob("*.test.ts*"):
        mirror = tmp_path / test.relative_to(web)
        mirror.parent.mkdir(parents=True, exist_ok=True)
        mirror.touch()
    components = {
        "components/MigrationReview.tsx": "MigrationReview HistoryProperties",
        "components/ZoneCSemanticsPanel.tsx": "ScenarioValidation ScenarioCatalog SemanticExtensions",
        "components/MappingEditor.tsx": "ScenarioCatalog",
        "components/SystemRecords.tsx": "SystemRecords SystemEventsPanel SystemJobsPanel",
        "components/PersonalDeleteDialog.tsx": "PersonalWorkspaceFlow",
        "components/RbacManagementPanel.tsx": "rbac RbacFlow",
        "components/ChatSessions.tsx": "TicketFlow",
        "components/zoneAMarkdown.ts": "zoneAMarkdown",
        "components/zoneATree.ts": "zoneATree",
        "lib/chatRun.ts": "TicketFlow",
        "lib/projectsApi.ts": "feedbackScan rbac",
        "lib/authApi.ts": "rbac",
        "lib/jobsApi.ts": "apiClient",
        "lib/systemApi.ts": "apiClient systemApi SystemRecords",
    }
    for source, cases in components.items():
        plan = select_tests(["web/src/" + source])
        assert not plan.all_web and not plan.all_backend
        assert set(cases.split()) <= {Path(p).name.split(".")[0] for p in plan.web}, source
    for file in (
        "bench-projects.mjs",
        "bench-sse.mjs",
        "bench-workbench.py",
        "build-meta.test.mjs",
    ):
        assert select_tests(["web/scripts/" + file]).all_web
    assert "../tests" in select_tests(["docs/bug-properties.md"]).backend


def check_consumers(module, component, backend, flow, *, library=None, contract=False):
    plan = select_tests(
        [
            f"backend/src/semantica_agent/modules/{module}.py",
            f"web/src/components/{component}",
        ]
    )
    assert plan.parallel and not plan.all_web and not plan.all_backend
    assert plan.contract == contract
    assert backend_cases(backend) <= plan.backend
    assert f"src/components/{flow}.test.tsx" in plan.web
    if library:
        assert f"src/lib/{library}.test.ts" in plan.web


def test_builds_include_worker_and_workbench_consumers():
    check_consumers("builds/worker", "BuildPanel.tsx", "jobs builds", "BuildFlow")
    jobs = select_tests(["backend/src/semantica_agent/modules/jobs/business.py"])
    assert "tests/test_builds.py" in jobs.backend


def test_projects_include_pg_and_legacy_checks():
    plan = select_tests(["backend/src/semantica_agent/modules/projects/pg_scope.py"])
    assert not plan.all_backend
    assert backend_cases("projects project_pg postgres_projects migrations") <= plan.backend


def test_query_changes_cover_consumers_without_expanding_both_suites():
    root = "backend/src/semantica_agent/modules/"
    plan = select_tests([root + "query/syntax.py", root + "mcp/router.py"])
    assert not plan.all_backend and not plan.all_web
    assert backend_cases("query_syntax project_mcp pg_mcp join_proofs") <= plan.backend
    assert "tests/test_query_syntax.py" in select_tests([root + "mcp/router.py"]).backend
    assert "tests/test_auth.py" not in plan.backend
    assert plan.contract and plan.parallel
    assert "src/components/ChatSessionsFlow.test.tsx" in plan.web
    assert select_tests([root + "mcp/router.py", "web/src/App.tsx"]).all_web


def test_chat_context_and_recovery_hooks_keep_targeted_parallel_checks():
    for name in ("useAttachments.ts", "useChatRuns.ts", "ChatTranscript.tsx"):
        plan = select_tests(["web/src/components/" + name, "web/contract/openapi.json"])
        assert plan.parallel and not plan.all_web
        assert {
            "scripts/contract-aliases.test.mjs",
            "src/components/ChatSessionsFlow.test.tsx",
            "src/lib/chatRun.test.ts",
            "src/lib/sseParser.test.ts",
        } <= plan.web


def test_feedback_consumers_and_contract():
    check_consumers(
        "distillation/feedback_router",
        "FeedbackPanel.tsx",
        "investigation feedback_pg frozen_sources feedback",
        "FeedbackPanel",
        contract=True,
    )


def test_ticket_changes_cover_recall_and_chat():
    check_consumers(
        "evaluation/recall", "TicketVote.tsx", "tickets ticket_recall chat_pg", "TicketFlow"
    )


def test_runner_bridges_follow_chat_changes():
    plan = select_tests(["backend/src/semantica_agent/modules/chat/sandbox.py"])
    for name in ("runner_turns", "cli_bridge", "codex_cli", "claude_cli"):
        assert f"tests/test_{name}.py" in plan.backend


def test_clarification_flows_cover_cli_and_chat():
    for path in ("mcp/evidence.py", "chat/choices.py", "query/plans.py"):
        plan = select_tests(["backend/src/semantica_agent/modules/" + path])
        assert backend_cases("cli_clarifications chat_clarifications chat_choices") <= plan.backend
    plan = select_tests(["web/src/components/ClarificationCard.tsx"])
    assert "src/components/ChatSessionsFlow.test.tsx" in plan.web


def test_scan_consumers_and_contract():
    check_consumers(
        "distillation/scans",
        "FeedbackScan.tsx",
        "distillation_scans conversation_sources chat_pg sql_history",
        "FeedbackScan",
        library="feedbackScan",
        contract=True,
    )


def test_eval_cases_cover_review_and_promotion():
    check_consumers(
        "evaluation/case_router",
        "GoldForm.tsx",
        "eval_cases eval_gold tickets chat_pg",
        "CasePanel",
        library="caseGold",
        contract=True,
    )


def test_query_confirmation_uses_jobs_and_message_card():
    check_consumers(
        "query/execution",
        "useMessageQuery.ts",
        "query_execution query_execution_pg jobs query_worker confirmation_scope",
        "QueryCard",
        library="queryPlan",
    )


def test_batch_review_covers_regeneration_and_delivery():
    check_consumers(
        "distillation/batch",
        "ReviewBatch.tsx",
        "review_batch review_preview regeneration alignment zone_c_git_commit jobs",
        "ReviewBatch",
    )


def test_personal_result_files_cover_gateway_preview_and_ownership():
    check_consumers(
        "warehouse/gateway",
        "QueryResultView.tsx",
        "query_results result_input query_worker",
        "QueryCard",
        library="queryPreview",
    )


def test_cli_execution_selects_plans_mcp_and_browser():
    check_consumers(
        "query/cli_execution",
        "CliPlans.tsx",
        "cli_execution query_plans project_mcp query_worker",
        "QueryCard",
        contract=True,
    )


def test_analysis_selects_sandbox_full_results_and_previews():
    check_consumers(
        "chat/analysis",
        "QueryResultView.tsx",
        "result_analysis analyze_result chat_sandbox query_results",
        "QueryCard",
        contract=True,
    )


def test_audit_filters_cover_their_writers_and_settings():
    check_consumers(
        "operations/audit",
        "AuditPanel.tsx",
        "operations_audit rbac query_execution query_results",
        "PlatformAdminFlow",
        contract=True,
    )


def test_turn_tool_parity_and_sdk():
    plan = select_tests(["backend/src/semantica_agent/modules/mcp/turn.py"])
    assert backend_cases("mcp_sdk mcp_turn mcp_validation_parity") <= plan.backend
    assert "tests/test_mcp_sdk.py" in select_tests(["backend/tests/mcp_sdk_client.py"]).backend


def test_evaluation_runs_cover_dispatch_confirmation_and_report():
    check_consumers(
        "evaluation/run_worker",
        "EvaluationReport.tsx",
        "eval_runs eval_queries jobs query_worker pg_retention",
        "EvaluationFlow",
    )


def test_shared_budget_checks_cross_module_consumers():
    plan = select_tests(["backend/src/semantica_agent/request_budget.py"])
    assert plan.parallel and plan.contract
    assert (
        backend_cases("document_batches budget_ledger investigation paged_tools operations_admin")
        <= plan.backend
    )
    assert {
        "src/components/FeedbackPanel.test.tsx",
        "src/components/PlatformAdminFlow.test.tsx",
    } <= plan.web


def test_synthesis_evidence_includes_approval_and_source_authorization():
    plan = select_tests(["backend/src/semantica_agent/modules/distillation/synthesis_router.py"])
    assert plan.contract
    assert (
        backend_cases(
            "evidence_ledger evidence_sources migration_delivery synthesis_tasks "
            "synthesis_router synthesis_pg synthesis_checkpoints synthesis_control "
            "synthesis_worker synthesis_preview synthesis_draft semantic_pipeline "
            "semantic_extract semantic_reduce synthesis_candidate multifile_revision_freeze "
            "review_batch"
        )
        <= plan.backend
    )


def test_migration_components_select_workflow_regression():
    for module in ("MigrationEvidence.tsx", "useMigration.ts", "KnowledgeMigration.tsx"):
        plan = select_tests([f"web/src/components/{module}"])
        assert "src/components/KnowledgeMigration.test.tsx" in plan.web
