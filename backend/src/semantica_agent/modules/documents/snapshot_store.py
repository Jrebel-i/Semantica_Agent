"""Immutable Zone A snapshot files. Only the independent importer calls publish."""

import argparse
import hashlib
import json
import os
import re
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4


@contextmanager
def _directory(root: Path, digest: str, *, create: bool = False) -> Iterator[int]:
    if not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("Invalid snapshot digest")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        if create:
            root.mkdir(parents=True, exist_ok=True)
        parent = os.open(root, flags)
        try:
            if create:
                try:
                    os.mkdir(digest, 0o750, dir_fd=parent)
                except FileExistsError:
                    pass
                os.fsync(parent)
            directory = os.open(digest, flags, dir_fd=parent)
        finally:
            os.close(parent)
        try:
            yield directory
        finally:
            os.close(directory)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise ValueError("Snapshot storage unavailable") from exc


def _read(directory: int, name: str) -> bytes:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("Unexpected snapshot file type")
        return stream.read()


def _install(directory: int, name: str, data: bytes) -> None:
    # Atomic, no replacement even for overlapping retries. A partial temporary
    # file is never readable by snapshot name.
    temp = f".{uuid4().hex}"
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o440, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(fd)
        try:
            os.link(temp, name, src_dir_fd=directory, dst_dir_fd=directory)
        except FileExistsError:
            if _read(directory, name) != data:
                raise ValueError("Existing snapshot does not match candidate") from None
    finally:
        os.unlink(temp, dir_fd=directory)
    os.fsync(directory)


def _manifest(payload: bytes, digest: str, project_id: str | None = None) -> bytes:
    candidate = json.loads(payload)
    owner = candidate.get("project_id") if isinstance(candidate, dict) else None
    if not isinstance(owner, str) or not owner or (project_id is not None and owner != project_id):
        raise ValueError("Invalid snapshot project")
    return json.dumps({"project_id": owner, "sha256": digest}).encode()


def read_snapshot(root: Path, project_id: str, digest: str) -> bytes:
    """Only a committed snapshot for this project and digest can be served."""
    with _directory(root, digest) as directory:
        manifest = _read(directory, "manifest.json")
        payload = _read(directory, "payload.json")
    if hashlib.sha256(payload).hexdigest() != digest:
        raise ValueError("Corrupt snapshot payload")
    if manifest != _manifest(payload, digest, project_id):
        raise ValueError("Corrupt snapshot manifest")
    return payload


def publish(root: Path, payload: bytes) -> str:
    digest = hashlib.sha256(payload).hexdigest()
    manifest = _manifest(payload, digest)
    with _directory(root, digest, create=True) as directory:
        try:
            committed = _read(directory, "manifest.json")
        except FileNotFoundError:
            _install(directory, "payload.json", payload)
            _install(directory, "manifest.json", manifest)
        else:
            if committed != manifest or _read(directory, "payload.json") != payload:
                raise ValueError("Existing snapshot does not match candidate")
    return digest


def main() -> None:
    parser = argparse.ArgumentParser(description="Publish one verified Zone A candidate")
    parser.add_argument("project_id")
    parser.add_argument("task_id")
    parser.add_argument("manifest_sha256")
    args = parser.parse_args()

    from semantica_agent.config import Settings
    from semantica_agent.db.engine import create_db_engine, create_session_factory
    from semantica_agent.modules.documents.models import ZoneAMigrationTask
    from semantica_agent.modules.documents.snapshots import candidate_bytes

    settings = Settings()
    engine = create_db_engine(settings.database_url)
    with create_session_factory(engine)() as session:
        task = session.get(ZoneAMigrationTask, args.task_id)
        if (
            task is None
            or task.project_id != args.project_id
            or task.stage != "staged_candidate"
            or task.status != "migrating"
            or task.candidate_manifest_sha256 != args.manifest_sha256
        ):
            parser.error("No matching staged candidate")
        payload = candidate_bytes(session, args.project_id, args.task_id, verify_batches=False)
    if hashlib.sha256(payload).hexdigest() != args.manifest_sha256:
        parser.error("Candidate digest mismatch")
    _manifest(payload, args.manifest_sha256, args.project_id)
    digest = publish(settings.resolved_zone_a_snapshot_root, payload)
    print(json.dumps({"task_id": args.task_id, "manifest_sha256": digest}))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # Settings and DB errors may include secret values or query parameters.
        raise SystemExit(f"Snapshot import failed ({type(exc).__name__})") from None
