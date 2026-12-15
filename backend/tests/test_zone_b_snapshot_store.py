"""Zone B importer and immutable read-only delivery boundary."""

import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path

import pytest
import yaml
from test_zone_b_publication import BASE, pull
from test_zone_b_publication import warehouse as warehouse_fixture  # noqa: F401

from semantica_agent.modules.warehouse.models import DtbPullBatch, ZoneBTableSnapshot
from semantica_agent.modules.warehouse.parser import parse_zone_b_tables
from semantica_agent.modules.warehouse.snapshot_store import digest, publish, verify


@pytest.fixture
def candidate():
    [schema] = parse_zone_b_tables(
        raw_rows=[
            {
                "catalog_name": "hive",
                "database_name": "air_dw",
                "table_name": "orders",
                "column_name": "day_num",
                "data_type": "STRING",
                "seq_no": 10001,
                "column_comment": "分区日期",
            }
        ],
        whitelist=["hive"],
    )
    table = ZoneBTableSnapshot(
        project_id="p1",
        batch_id="b1",
        table_fqn=schema.table_fqn,
        b1_ossie_yaml=schema.b1_ossie_yaml,
        b1_sha256=schema.b1_sha256,
        b2_lineage_json="{}",
        b3_etl_sql="",
    )
    manifest = {
        "project_id": "p1",
        "batch_id": "b1",
        "scope_hash": "a" * 64,
        "version": "zone-b-v1",
        "total_count": 1,
        "tables": [
            {
                "table_fqn": table.table_fqn,
                "b1_sha256": schema.b1_sha256,
                "b2_sha256": sha256(b"{}").hexdigest(),
                "b3_sha256": sha256(b"").hexdigest(),
            }
        ],
    }
    return manifest, [table]


def test_concurrent_delivery_replays_exact_bytes(tmp_path, candidate):
    manifest, tables = candidate
    root = tmp_path / "zone_b"
    with pytest.raises(FileNotFoundError):
        verify(root, manifest, tables)
    assert not root.exists()
    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(lambda _: publish(root, manifest, tables), range(6)))
    files = root / digest(manifest)
    assert list(root.iterdir()) == [files]
    committed = files / "manifest.json"
    assert json.loads(committed.read_bytes()) == manifest
    assert sha256(committed.read_bytes()).hexdigest() == digest(dict(reversed(manifest.items())))
    inode = committed.stat().st_ino
    publish(root, manifest, tables)
    assert committed.stat().st_ino == inode
    assert next(files.glob("*.ossie.yaml")).read_text() == tables[0].b1_ossie_yaml
    verify(root, manifest, tables)


@pytest.mark.parametrize(
    "attr",
    ["b1_ossie_yaml", "b2_lineage_json", "b3_etl_sql", "project_id", "batch_id", "table_fqn"],
)
def test_staging_mismatch_has_no_side_effects(tmp_path, candidate, attr):
    manifest, tables = candidate
    setattr(tables[0], attr, "changed")
    with pytest.raises(ValueError):
        publish(tmp_path, manifest, tables)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "pattern", ["manifest.json", "*.ossie.yaml", "*lineage.json", "*etl_task.sql"]
)
def test_corrupt_files_never_replaced(tmp_path, candidate, pattern):
    manifest, tables = candidate
    publish(tmp_path, manifest, tables)
    path = next((tmp_path / digest(manifest)).glob(pattern))
    path.unlink()
    path.write_bytes(b"corrupt")
    for action in (verify, publish):
        with pytest.raises(ValueError):
            action(tmp_path, manifest, tables)
    assert path.read_bytes() == b"corrupt"


def test_reject_symlinks_even_to_valid_snapshots(tmp_path, candidate):
    manifest, tables = candidate
    root = tmp_path / "store"
    publish(root, manifest, tables)
    redirected = tmp_path / "other"
    redirected.symlink_to(root)
    for action in (verify, publish):
        with pytest.raises(ValueError):
            action(redirected, manifest, tables)
    path = root / digest(manifest) / "manifest.json"
    backup = tmp_path / "backup"
    path.rename(backup)
    path.symlink_to(backup)
    for action in (verify, publish):
        with pytest.raises(ValueError):
            action(root, manifest, tables)


def test_explicit_empty_snapshot_and_count_mismatch(tmp_path, candidate):
    manifest, _ = candidate
    manifest["tables"] = []
    with pytest.raises(ValueError):
        publish(tmp_path, manifest, [])
    manifest["total_count"] = 0
    publish(tmp_path, manifest, [])
    verify(tmp_path, manifest, [])


def test_job_write_mount_restricted_to_zone_b():
    k8s = Path(__file__).resolve().parents[2] / "deploy/k8s"
    job = yaml.safe_load((k8s / "zone-b-import-job.yaml").read_text())
    spec = job["spec"]["template"]["spec"]
    assert spec["automountServiceAccountToken"] is False
    [importer] = spec["containers"]
    assert importer["volumeMounts"] == [
        {"name": "zone-b", "subPath": "zone_b", "mountPath": "/snapshots/zone-a/zone_b"}
    ]
    assert "envFrom" not in importer
    for role in ("api", "worker"):
        deploy = yaml.safe_load((k8s / f"base/deployment-{role}.yaml").read_text())
        mounts = deploy["spec"]["template"]["spec"]["containers"][0]["volumeMounts"]
        assert next(m for m in mounts if m["mountPath"] == "/snapshots/zone-a")["readOnly"]


def test_interrupted_install_stays_invisible_then_retries(tmp_path, candidate, monkeypatch):
    manifest, tables = candidate

    def interrupt(*args, **kwargs):
        with pytest.raises(FileNotFoundError):
            verify(tmp_path, manifest, tables)
        raise OSError("simulated volume outage")

    with monkeypatch.context() as patched:
        patched.setattr("os.rename", interrupt)
        with pytest.raises(ValueError):
            publish(tmp_path, manifest, tables)
    assert not list(tmp_path.iterdir())
    publish(tmp_path, manifest, tables)
    verify(tmp_path, manifest, tables)


def test_cli_checks_pinned_batch_then_waits_for_confirmation(
    warehouse_fixture,  # noqa: F811
    tmp_path,
):
    client, _, sessions, root = warehouse_fixture
    batch = pull(client)
    batch_id, checksum = batch["batch_id"], batch["manifest_sha256"]
    assert checksum

    def run(project_id, expected):
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "semantica_agent.modules.warehouse.snapshot_store",
                project_id,
                batch_id,
                expected,
            ],
            env={
                "HOME": str(tmp_path),
                "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
                "SEMANTICA_DATABASE_URL": client.app.state.settings.database_url,
                "SEMANTICA_ZONE_A_SNAPSHOT_ROOT": str(root.parent),
            },
            cwd=tmp_path,
            capture_output=True,
            timeout=60,
        )

    assert run("another_project", checksum).returncode != 0
    assert run("proj_dw", "0" * 64).returncode != 0
    assert not root.exists()
    result = run("proj_dw", checksum)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"batch_id": batch_id, "manifest_sha256": checksum}
    with sessions() as session:
        row = session.get(DtbPullBatch, batch_id)
        assert row.snapshot_status == "staged_readonly"
        assert row.build_job_id is None
        assert json.loads((root / checksum / "manifest.json").read_bytes()) == json.loads(
            row.manifest_json
        )
    path = f"{BASE}/batches/{batch_id}/confirm-import"
    assert client.post(path).json()["data"]["snapshot_status"] == "imported"
