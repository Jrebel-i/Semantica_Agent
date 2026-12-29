"""Zone B read-only verification and independent, digest-pinned import Job."""

import argparse
import errno
import json
import os
import shutil
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from semantica_agent.config import Settings
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_db_engine, create_session_factory
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.warehouse.models import DtbPullBatch, DtbPullConfig, ZoneBTableSnapshot
from semantica_agent.modules.warehouse.publication import (
    VERSION,
    WITHOUT_EXPORTS,
    checked_manifest,
    pending_batches,
    text_sha256,
)

_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _canonical(manifest: dict) -> str:
    return json.dumps(
        manifest, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    )


def digest(manifest: dict) -> str:
    return text_sha256(_canonical(manifest))


def _files(manifest: dict, tables: list[ZoneBTableSnapshot]) -> dict[str, str]:
    entries = manifest.get("tables")
    if (
        manifest.get("version") != VERSION
        or not manifest.get("project_id")
        or not manifest.get("batch_id")
        or not manifest.get("scope_hash")
        or not isinstance(entries, list)
        or len(entries) != len(tables)
        or manifest.get("total_count") != len(tables)
    ):
        raise ValueError("Invalid Zone B manifest")
    remaining = {table.table_fqn: table for table in tables}
    files = {"manifest.json": _canonical(manifest)}
    for entry in entries:
        fqn = entry.get("table_fqn") if isinstance(entry, dict) else None
        table = remaining.pop(fqn, None) if isinstance(fqn, str) else None
        if (
            table is None
            or table.project_id != manifest["project_id"]
            or table.batch_id != manifest["batch_id"]
            or table.b1_sha256 != entry.get("b1_sha256")
        ):
            raise ValueError("Mismatched Zone B table")
        # Never use external identifiers as filesystem paths.
        prefix = text_sha256(fqn)
        for name, key, payload in (
            ("ossie.yaml", "b1_sha256", table.b1_ossie_yaml),
            ("lineage.json", "b2_sha256", table.b2_lineage_json),
            ("etl_task.sql", "b3_sha256", table.b3_etl_sql),
        ):
            if not isinstance(payload, str) or text_sha256(payload) != entry.get(key):
                raise ValueError("Zone B payload digest mismatch")
            files[f"{prefix}.{name}"] = payload
    return files


@contextmanager
def _root(path: Path, *, create: bool) -> Iterator[int]:
    # Traverse relative to open descriptors so an ancestor cannot redirect an import.
    if ".." in path.parts:
        raise ValueError("Unsafe Zone B root")
    fd = os.open(path.anchor or ".", _DIRECTORY)
    try:
        for part in path.relative_to(path.anchor or ".").parts:
            try:
                child = os.open(part, _DIRECTORY, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(part, 0o750, dir_fd=fd)
                except FileExistsError:
                    pass
                else:
                    os.fsync(fd)
                child = os.open(part, _DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise ValueError("Zone B storage unavailable") from exc
    finally:
        os.close(fd)


def _check(directory: int, files: dict[str, str]) -> None:
    if set(os.listdir(directory)) != files.keys():
        raise ValueError("Zone B file set mismatch")
    for name, text in files.items():
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            expected = text.encode()
            if not stat.S_ISREG(os.fstat(fd).st_mode) or stream.read(len(expected) + 1) != expected:
                raise ValueError("Zone B file mismatch")


def _verify_at(parent: int, name: str, files: dict[str, str]) -> None:
    directory = os.open(name, _DIRECTORY, dir_fd=parent)
    try:
        _check(directory, files)
    finally:
        os.close(directory)


def verify(root: Path, manifest: dict, tables: list[ZoneBTableSnapshot]) -> None:
    """Only inspect the exact, fully delivered batch. Never create a missing directory."""
    files = _files(manifest, tables)
    with _root(root, create=False) as parent:
        _verify_at(parent, text_sha256(files["manifest.json"]), files)


def publish(root: Path, manifest: dict, tables: list[ZoneBTableSnapshot]) -> str:
    """Only the importer calls this. A committed directory is always nonempty."""
    files = _files(manifest, tables)
    name = text_sha256(files["manifest.json"])
    with _root(root, create=True) as parent:
        try:
            os.stat(name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            _verify_at(parent, name, files)
            return name

        temp = f".{uuid4().hex}"
        os.mkdir(temp, 0o750, dir_fd=parent)
        try:
            directory = os.open(temp, _DIRECTORY, dir_fd=parent)
            try:
                for filename, text in files.items():
                    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
                    fd = os.open(filename, flags, 0o440, dir_fd=directory)
                    with os.fdopen(fd, "wb") as stream:
                        stream.write(text.encode())
                        stream.flush()
                        os.fsync(fd)
                _check(directory, files)
                os.fsync(directory)
            finally:
                os.close(directory)
            try:
                os.rename(temp, name, src_dir_fd=parent, dst_dir_fd=parent)
            except OSError as exc:
                # POSIX refuses to replace the winner's nonempty committed directory.
                if exc.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                    raise
                _verify_at(parent, name, files)
            else:
                temp = ""
        finally:
            if temp:
                shutil.rmtree(temp, dir_fd=parent)
        os.fsync(parent)
    return name


def _deliver(engine, settings, project_id, batch_id, expected, *, automatic=False):
    with create_session_factory(engine)() as session:
        project = session.get(Project, project_id)
        config = session.get(DtbPullConfig, project_id)
        batch = session.get(DtbPullBatch, batch_id, options=WITHOUT_EXPORTS)
        if (
            not project
            or project.status != "active"
            or project.project_type != "warehouse"
            or not config
            or not batch
            or batch.project_id != project_id
            or batch.manifest_sha256 != expected
            or (
                automatic
                and (
                    not config.auto_deliver_and_publish
                    or batch.snapshot_status != "staged_readonly"
                )
            )
        ):
            raise ValueError("No matching successful Zone B batch")
        manifest, tables = checked_manifest(session, config, batch)
    checksum = publish(settings.resolved_zone_a_snapshot_root / "zone_b", manifest, tables)
    return {"batch_id": batch_id, "manifest_sha256": checksum}


def deliver_pending(engine, settings) -> list[dict]:
    with create_session_factory(engine)() as session:
        candidates = session.execute(pending_batches()).all()
    delivered = []
    failed = []
    for pid, bid, _, checksum in candidates:
        try:
            delivered.append(_deliver(engine, settings, pid, bid, checksum, automatic=True))
        except (AppError, ValueError, OSError):
            failed.append(bid)
    if failed:
        raise ValueError(f"Zone B import failed for {len(failed)} batches")
    return delivered


def main() -> None:
    parser = argparse.ArgumentParser(description="Deliver a verified Zone B snapshot")
    parser.add_argument("--sync-pending", action="store_true")
    parser.add_argument("project_id", nargs="?")
    parser.add_argument("batch_id", nargs="?")
    parser.add_argument("manifest_sha256", nargs="?")
    args = parser.parse_args()
    single = (args.project_id, args.batch_id, args.manifest_sha256)
    if (args.sync_pending and any(single)) or (not args.sync_pending and not all(single)):
        parser.error("Expected --sync-pending or PROJECT_ID BATCH_ID MANIFEST_SHA256")
    settings = Settings()
    engine = create_db_engine(settings.database_url)
    try:
        result = (
            deliver_pending(engine, settings)
            if args.sync_pending
            else _deliver(engine, settings, *single)
        )
        print(json.dumps(result))
    except (AppError, ValueError):
        parser.error("No matching verified Zone B batch")
    finally:
        engine.dispose()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # Keep database parameters, connection settings and file contents out of Job logs.
        raise SystemExit(f"Zone B import failed ({type(exc).__name__})") from None
