"""S04/S14 immutable handoff between publisher and read-only consumers."""

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from test_document_snapshots import ZONE, stage
from test_document_snapshots import kb as kb_fixture  # noqa: F401

from semantica_agent.modules.documents.snapshot_store import publish, read_snapshot

PAYLOAD = json.dumps({"project_id": "p1", "version_id": "v1", "mentions": []}).encode()
DIGEST = hashlib.sha256(PAYLOAD).hexdigest()
K8S = Path(__file__).resolve().parents[2] / "deploy/k8s"


def test_publication_verifies_existing_bytes_and_commits_last(tmp_path: Path) -> None:
    root = tmp_path / "snapshots"
    assert publish(root, PAYLOAD) == DIGEST
    assert read_snapshot(root, "p1", DIGEST) == PAYLOAD
    with pytest.raises(ValueError):
        read_snapshot(root, "p2", DIGEST)

    manifest = root / DIGEST / "manifest.json"
    payload = root / DIGEST / "payload.json"
    manifest.unlink()
    with pytest.raises(FileNotFoundError):
        read_snapshot(root, "p1", DIGEST)
    inode = payload.stat().st_ino
    assert publish(root, PAYLOAD) == DIGEST
    assert payload.stat().st_ino == inode
    assert read_snapshot(root, "p1", DIGEST) == PAYLOAD


@pytest.mark.parametrize("filename", ["payload.json", "manifest.json"])
def test_corrupt_snapshot_is_never_served_or_overwritten(tmp_path: Path, filename: str) -> None:
    publish(tmp_path, PAYLOAD)
    target = tmp_path / DIGEST / filename
    target.unlink()
    target.write_bytes(b"corrupt")
    with pytest.raises(ValueError):
        read_snapshot(tmp_path, "p1", DIGEST)
    with pytest.raises(ValueError):
        publish(tmp_path, PAYLOAD)
    assert target.read_bytes() == b"corrupt"


def test_missing_snapshot_does_not_create_directories(tmp_path: Path) -> None:
    root = tmp_path / "missing"
    with pytest.raises(FileNotFoundError):
        read_snapshot(root, "p1", DIGEST)
    assert not root.exists()


@pytest.mark.parametrize("digest", ["../escape", "/tmp", "A" * 64, "f" * 63])
def test_rejects_unsafe_digest(tmp_path: Path, digest: str) -> None:
    with pytest.raises(ValueError):
        read_snapshot(tmp_path, "p1", digest)


def test_rejects_redirected_snapshot(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    publish(outside, PAYLOAD)
    (tmp_path / DIGEST).symlink_to(outside / DIGEST)
    with pytest.raises(ValueError):
        read_snapshot(tmp_path, "p1", DIGEST)
    with pytest.raises(ValueError):
        publish(tmp_path, PAYLOAD)


@pytest.mark.parametrize("role", ["api", "worker"])
def test_application_mount_is_read_only(role: str) -> None:
    obj = yaml.safe_load((K8S / f"base/deployment-{role}.yaml").read_text())
    app = obj["spec"]["template"]["spec"]["containers"][0]
    mounts = {m["mountPath"]: m.get("readOnly", False) for m in app["volumeMounts"]}
    assert mounts.get("/snapshots/zone-a") is True


def test_dedicated_importer_is_the_only_writable_mount() -> None:
    overlay = yaml.safe_load((K8S / "overlays/zone-a/kustomization.yaml").read_text())
    patch = yaml.safe_load(overlay["patches"][0]["patch"])
    volume = patch["spec"]["template"]["spec"]["volumes"][0]
    claim = volume["persistentVolumeClaim"]
    assert claim["readOnly"] is True
    job = yaml.safe_load((K8S / "zone-a-import-job.yaml").read_text())
    spec = job["spec"]["template"]["spec"]
    assert spec["serviceAccountName"] == "semantica-zone-a-importer"
    assert spec["volumes"][0]["persistentVolumeClaim"] == {"claimName": claim["claimName"]}
    importer = spec["containers"][0]
    assert importer["volumeMounts"] == [{"name": "zone-a", "mountPath": "/snapshots/zone-a"}]
    assert "envFrom" not in importer


def test_importer_cli_requires_staged_digest_before_confirmation(
    kb_fixture,  # noqa: F811
    tmp_path: Path,
) -> None:
    client, settings = kb_fixture
    task = stage(client)
    args = [
        sys.executable,
        "-m",
        "semantica_agent.modules.documents.snapshot_store",
        task["project_id"],
        task["task_id"],
    ]
    root = settings.resolved_zone_a_snapshot_root
    env = {
        "HOME": str(tmp_path),
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        "SEMANTICA_DATABASE_URL": settings.database_url,
        "SEMANTICA_ZONE_A_SNAPSHOT_ROOT": str(root),
    }
    result = subprocess.run(
        [*args, "0" * 64], cwd=tmp_path, env=env, capture_output=True, timeout=60
    )
    assert result.returncode != 0
    assert not root.exists()
    digest = task["candidate_manifest_sha256"]
    result = subprocess.run([*args, digest], cwd=tmp_path, env=env, capture_output=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"task_id": task["task_id"], "manifest_sha256": digest}
    assert json.loads(read_snapshot(root, task["project_id"], digest))["doc_id"] == task["doc_id"]
    detail = client.get(ZONE + "/documents/" + task["doc_id"]).json()["data"]
    assert detail["published_version_id"] is None
    url = f"{ZONE}/migration-tasks/{task['task_id']}/confirm"
    assert client.post(url, json={"manifest_sha256": digest}).json()["data"]["status"] == "synced"


def test_committed_payload_cannot_be_recreated_or_redirected(tmp_path: Path) -> None:
    publish(tmp_path, PAYLOAD)
    payload = tmp_path / DIGEST / "payload.json"
    backup = tmp_path / "backup"
    payload.rename(backup)
    with pytest.raises(FileNotFoundError):
        publish(tmp_path, PAYLOAD)
    assert not payload.exists()
    payload.symlink_to(backup)
    with pytest.raises(ValueError):
        read_snapshot(tmp_path, "p1", DIGEST)
    with pytest.raises(ValueError):
        publish(tmp_path, PAYLOAD)
