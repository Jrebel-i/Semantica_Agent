"""Zone B read-only verification and independent, digest-pinned import Job."""

import argparse
import errno
import json
import os
import shutil
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from sqlalchemy import select

from semantica_agent.modules.warehouse.models import DtbPullBatch, DtbPullConfig, ZoneBTableSnapshot
from semantica_agent.modules.warehouse.publication import VERSION, manifest_for

_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _canonical(manifest: dict) -> str:
    return json.dumps(
        manifest, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    )


def digest(manifest: dict) -> str:
    return sha256(_canonical(manifest).encode()).hexdigest()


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
        prefix = sha256(fqn.encode()).hexdigest()
        for name, key, payload in (
            ("ossie.yaml", "b1_sha256", table.b1_ossie_yaml),
            ("lineage.json", "b2_sha256", table.b2_lineage_json),
            ("etl_task.sql", "b3_sha256", table.b3_etl_sql),
        ):
            if not isinstance(payload, str) or sha256(payload.encode()).hexdigest() != entry.get(
                key
            ):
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
        _verify_at(parent, digest(manifest), files)


def publish(root: Path, manifest: dict, tables: list[ZoneBTableSnapshot]) -> str:
    """Only the importer calls this. A committed directory is always nonempty."""
    files = _files(manifest, tables)
    name = digest(manifest)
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


def main() -> None:
    from semantica_agent.config import Settings
    from semantica_agent.db.engine import create_db_engine, create_session_factory
    from semantica_agent.modules.projects.models import Project

    parser = argparse.ArgumentParser(description="Deliver a verified Zone B snapshot")
    parser.add_argument("project_id")
    parser.add_argument("batch_id")
    parser.add_argument("manifest_sha256")
    args = parser.parse_args()
    settings = Settings()
    engine = create_db_engine(settings.database_url)
    with create_session_factory(engine)() as session:
        project = session.get(Project, args.project_id)
        config = session.get(DtbPullConfig, args.project_id)
        batch = session.get(DtbPullBatch, args.batch_id)
        if (
            project is None
            or project.status != "active"
            or project.project_type != "warehouse"
            or config is None
            or batch is None
            or batch.project_id != args.project_id
            or batch.scope_hash != config.scope_hash
            or config.approved_scope_hash != config.scope_hash
            or batch.status != "succeeded"
            or batch.snapshot_status not in {"staged_readonly", "imported"}
            or not batch.manifest_json
            or batch.manifest_sha256 != args.manifest_sha256
        ):
            parser.error("No matching successful Zone B batch")
        manifest = json.loads(batch.manifest_json)
        tables = list(
            session.scalars(
                select(ZoneBTableSnapshot).where(
                    ZoneBTableSnapshot.batch_id == args.batch_id,
                    ZoneBTableSnapshot.project_id == args.project_id,
                )
            )
        )
        if manifest != manifest_for(batch, tables) or digest(manifest) != args.manifest_sha256:
            parser.error("Invalid Zone B manifest")
    checksum = publish(settings.resolved_zone_a_snapshot_root / "zone_b", manifest, tables)
    print(json.dumps({"batch_id": args.batch_id, "manifest_sha256": checksum}))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # Keep database parameters, connection settings and file contents out of Job logs.
        raise SystemExit(f"Zone B import failed ({type(exc).__name__})") from None
