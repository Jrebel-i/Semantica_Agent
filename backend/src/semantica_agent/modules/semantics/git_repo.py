"""Isolated local Git repository adapter for atomic Zone C semantic commits (#36)."""

from __future__ import annotations

import fcntl
import hashlib
import os
import subprocess
import tempfile
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from io import BytesIO
from itertools import batched
from pathlib import Path
from urllib.parse import unquote, urlparse

from semantica_agent.core.errors import AppError
from semantica_agent.modules.semantics.validator import validate_zone_c_path

_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.Lock] = {}


def _get_thread_lock(key: str) -> threading.Lock:
    with _LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _THREAD_LOCKS[key] = lock
        return lock


def resolve_project_git_repo(
    project_id: str,
    *,
    git_repo_url: str = "",
    zone_c_git_root: Path | None = None,
    database_url: str = "",
) -> Path:
    """Resolve an isolated local filesystem directory for the project's Zone C Git repo."""
    raw_url = (git_repo_url or "").strip()
    if raw_url.startswith("file://"):
        parsed = urlparse(raw_url)
        raw_path = unquote(parsed.path)
        candidate = Path(raw_path)
        if ".." in candidate.parts:
            raise AppError.invalid(
                "GIT_REPO_CONFIG_INVALID", "Invalid project git_repo_url path traversal"
            )
        return candidate.resolve()

    if zone_c_git_root is not None:
        return (zone_c_git_root.expanduser().resolve() / project_id).resolve()

    db = (database_url or "").strip()
    if db.startswith("sqlite:///") and not db.startswith("sqlite:///:memory:"):
        raw_db_path = db.removeprefix("sqlite:///").split("?", 1)[0]
        if raw_db_path and raw_db_path != ":memory:":
            return (Path(raw_db_path).resolve().parent / ".zone_c_git" / project_id).resolve()

    return (Path.cwd() / ".zone_c_git" / project_id).resolve()


@dataclass(frozen=True, slots=True)
class GitCommitInspection:
    """Structured inspection of a real Git HEAD commit and its Zone C file digests."""

    commit_sha: str
    parent_sha: str | None
    subject: str
    trailers: dict[str, str]
    changed_files: dict[str, str]
    has_non_zone_c_changes: bool


class ZoneCGitAdapter:
    """Execute serialized, deterministic Git operations inside an isolated project repo."""

    def __init__(self, repo_dir: Path) -> None:
        self.repo_dir = repo_dir.resolve()

    def _base_env(self) -> dict[str, str]:
        env = os.environ.copy()
        env["GIT_CONFIG_GLOBAL"] = "/dev/null"
        env["GIT_CONFIG_SYSTEM"] = "/dev/null"
        env["GIT_TERMINAL_PROMPT"] = "0"
        return env

    def _run_git(
        self,
        args: list[str],
        *,
        check: bool = True,
        binary: bool = False,
        stdin: bytes | None = None,
        index: str | None = None,
        author_name: str = "Semantica Bot",
        author_email: str = "semantica-bot@local.invalid",
    ) -> subprocess.CompletedProcess[bytes] | subprocess.CompletedProcess[str]:
        cmd = [
            "git",
            "-C",
            str(self.repo_dir),
            "-c",
            f"user.name={author_name}",
            "-c",
            f"user.email={author_email}",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "core.autocrlf=false",
            "-c",
            "core.quotepath=false",
            *args,
        ]
        res = subprocess.run(
            cmd,
            env={**self._base_env(), **({"GIT_INDEX_FILE": index} if index else {})},
            input=stdin,
            capture_output=True,
            text=not binary,
            check=False,
        )
        if check and res.returncode != 0:
            err_text = (
                res.stderr.decode("utf-8", errors="replace")
                if isinstance(res.stderr, bytes)
                else res.stderr
            )
            raise AppError(
                status_code=500,
                code="GIT_COMMIT_FAILED",
                message=f"Git operation {' '.join(args[:2])} failed: {err_text.strip()}",
            )
        return res

    @contextmanager
    def project_lock(self) -> Iterator[None]:
        """Serialize all Git & Zone C commit transitions per project across threads/processes."""
        self.repo_dir.parent.mkdir(parents=True, exist_ok=True)
        lock_file = self.repo_dir.parent / f".{self.repo_dir.name}.lock"
        tlock = _get_thread_lock(str(self.repo_dir))
        with tlock:
            with lock_file.open("a+", encoding="utf-8") as fh:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    def ensure_repo(self) -> None:
        """Ensure isolated local Git repository exists with `main` default branch."""
        self.repo_dir.mkdir(parents=True, exist_ok=True)
        if (self.repo_dir / ".git").exists():
            return
        res = subprocess.run(
            ["git", "init", "-b", "main", str(self.repo_dir)],
            env=self._base_env(),
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            subprocess.run(
                ["git", "init", str(self.repo_dir)],
                env=self._base_env(),
                capture_output=True,
                text=True,
                check=True,
            )

    def get_head_sha(self) -> str | None:
        """Return 40-char HEAD SHA if at least one commit exists, else None."""
        if not (self.repo_dir / ".git").exists():
            return None
        res = self._run_git(["rev-parse", "--verify", "HEAD"], check=False)
        if res.returncode != 0:
            return None
        sha = str(res.stdout).strip()
        return sha or None

    def get_file_content_at_head(self, file_path: str) -> str | None:
        """Read normalized `c_zone/<file_path>` UTF-8 content at current HEAD, if present."""
        norm = validate_zone_c_path(file_path)
        if self.get_head_sha() is None:
            return None
        res = self._run_git(["show", f"HEAD:c_zone/{norm}"], check=False, binary=True)
        if res.returncode != 0:
            return None
        raw = res.stdout if isinstance(res.stdout, bytes) else str(res.stdout).encode("utf-8")
        return raw.decode("utf-8")

    def _blobs(self, objects: dict[str, bytes]) -> Iterator[tuple[str, bytes]]:
        """Read pinned objects by ID. Only an explicit deletion has an empty ID."""
        for group in batched(objects.items(), 512):
            result = self._run_git(
                ["cat-file", "--batch", "--buffer"],
                binary=True,
                stdin=b"".join(oid + b"\n" for _, oid in group if oid),
            )
            stream = BytesIO(result.stdout)
            for path, oid in group:
                if not oid:
                    yield path, b""
                    continue
                header = stream.readline().split()
                if len(header) == 3 and header[:2] == [oid, b"blob"] and header[2].isdigit():
                    content = stream.read(int(header[2]))
                    if stream.read(1) == b"\n":
                        yield path, content
                        continue
                # cat-file can report a missing object with exit status zero.
                raise AppError.conflict("GIT_COMMIT_FAILED", "Git 内容不完整")
            if stream.read(1):
                raise AppError.conflict("GIT_COMMIT_FAILED", "Git 内容不匹配")

    def inspect_head_commit(self) -> GitCommitInspection | None:
        """Inspect HEAD commit parent, Semantica trailers, and changed `c_zone/` file digests."""
        head_sha = self.get_head_sha()
        if head_sha is None:
            return None

        parent_res = self._run_git(["rev-parse", "--verify", f"{head_sha}^"], check=False)
        parent_sha = str(parent_res.stdout).strip() if parent_res.returncode == 0 else None

        msg_res = self._run_git(["show", "-s", "--format=%s%n%b", head_sha], check=True)
        msg_lines = str(msg_res.stdout).splitlines()
        subject = msg_lines[0].strip() if msg_lines else ""
        trailers: dict[str, str] = {}
        for line in msg_lines[1:]:
            if line.startswith("Semantica-") and ":" in line:
                key, val = line.split(":", 1)
                trailers[key.strip()] = val.strip()

        diff_res = self._run_git(
            [
                "diff-tree",
                "--no-renames",
                "--no-commit-id",
                "--raw",
                "--no-abbrev",
                "-r",
                "-z",
                "--root",
                head_sha,
            ],
            check=True,
            binary=True,
        )
        objects = {}
        has_non_zone_c = False
        tokens = diff_res.stdout.split(b"\0")
        if tokens.pop() or len(tokens) % 2:
            raise AppError.conflict("GIT_COMMIT_FAILED", "Git 变更不完整")
        for metadata, raw_path in batched(tokens, 2):
            _, _, _, oid, status = metadata.split()
            path = raw_path.decode()
            if not path.startswith("c_zone/") or status not in {b"A", b"M", b"D"}:
                has_non_zone_c = True
                continue
            rel_path = validate_zone_c_path(path.removeprefix("c_zone/"))
            objects[rel_path] = b"" if status == b"D" else oid

        return GitCommitInspection(
            commit_sha=head_sha,
            parent_sha=parent_sha,
            subject=subject,
            trailers=trailers,
            changed_files={p: hashlib.sha256(data).hexdigest() for p, data in self._blobs(objects)},
            has_non_zone_c_changes=has_non_zone_c,
        )

    def _safe_target_path(self, file_path: str) -> Path:
        norm = validate_zone_c_path(file_path)
        c_zone_root = (self.repo_dir / "c_zone").resolve()
        c_zone_root.mkdir(parents=True, exist_ok=True)
        target = (c_zone_root / norm).resolve()
        if not target.is_relative_to(c_zone_root):
            raise AppError.invalid(
                "SEMANTIC_INVALID_PATH", f"Zone C path '{file_path}' escapes repository boundary"
            )
        cur = c_zone_root
        for part in Path(norm).parts:
            cur = cur / part
            if cur.is_symlink():
                raise AppError.invalid(
                    "SEMANTIC_INVALID_PATH",
                    f"Symlink component rejected in Zone C path '{file_path}'",
                )
        target.parent.mkdir(parents=True, exist_ok=True)
        return target

    def has_verified_parent(self, parent, reviewed, baseline):
        if not parent:
            return not baseline and reviewed == "empty_tree"
        if (
            reviewed != "empty_tree"
            and self._run_git(
                ["merge-base", "--is-ancestor", reviewed, parent], check=False
            ).returncode
        ):
            return False
        return self.read_tree(parent) == baseline

    def commit_files_atomically(
        self,
        *,
        files: list[tuple[str, str | None]],
        expected_head: str | None = None,
        commit_message: str,
        trailers: dict[str, str],
        author_name: str = "Semantica Bot",
        author_email: str = "semantica-bot@local.invalid",
    ) -> tuple[str, str | None]:
        """Write all files under `c_zone/` and create one atomic Git commit."""
        if not files:
            raise AppError.invalid(
                "DISTILL_EMPTY_FILES", "Atomic Git commit requires at least one file"
            )
        self.ensure_repo()
        parent_sha = self.get_head_sha()

        clean_subj = " ".join(commit_message.strip().splitlines()) or "Zone C semantic update"
        msg_lines = [clean_subj, ""]
        for key, val in trailers.items():
            msg_lines.append(f"{key}: {val}")
        full_msg = "\n".join(msg_lines)

        if expected_head and expected_head != (parent_sha or "empty_tree"):
            raise AppError.conflict("BASE_COMMIT_STALE", "Git 基准已变化")
        # An isolated index excludes files left staged by an interrupted worker.
        with tempfile.TemporaryDirectory(dir=self.repo_dir / ".git") as temp:
            index = str(Path(temp) / "index")
            self._run_git(["read-tree", parent_sha or "--empty"], index=index)
            staged = []
            for n, (file_path, content) in enumerate(files):
                target = self._safe_target_path(file_path)
                source = None
                if content is not None:
                    source = Path(temp) / str(n)
                    source.write_bytes(content.encode())
                staged.append(("c_zone/" + file_path, target, source))

            # Only generated temporary names are line-delimited. Approved paths
            # stay literal, NUL-delimited and scoped to this isolated index.
            sources = [s for _, _, s in staged if s is not None]
            result = self._run_git(
                ["hash-object", "-w", "--stdin-paths"],
                binary=True,
                stdin=b"".join(os.fsencode(s.relative_to(self.repo_dir)) + b"\n" for s in sources),
            )
            blobs = dict(zip(sources, result.stdout.splitlines(), strict=True))
            records = [
                (b"100644 " + blobs[s] if s else b"0 " + b"0" * 40) + b"\t" + path.encode() + b"\0"
                for path, _, s in staged
            ]
            self._run_git(
                ["update-index", "-z", "--index-info"],
                index=index,
                binary=True,
                stdin=b"".join(records),
            )
            tree = str(self._run_git(["write-tree"], index=index).stdout).strip()
            parents = ["-p", parent_sha] if parent_sha else []
            result = self._run_git(
                ["commit-tree", tree, *parents, "-m", full_msg],
                author_name=author_name,
                author_email=author_email,
            )
            new_sha = str(result.stdout).strip()
            if self._run_git(
                ["update-ref", "HEAD", new_sha, parent_sha or "0" * 40], check=False
            ).returncode:
                raise AppError.conflict("BASE_COMMIT_STALE", "Git 基准已变化")
            for _, target, source in staged:
                if source is None:
                    target.unlink(missing_ok=True)
                else:
                    source.replace(target)
            paths = [":(literal)" + path for path, _, _ in staged]
            self._run_git(["reset", "-q", new_sha, "--", *paths])
        return new_sha, parent_sha

    def read_tree(self, commit_sha: str) -> dict[str, str]:
        """Read only the caller's project-ledger commit, never the working directory."""
        listing = self._run_git(["ls-tree", "-r", "-z", commit_sha, "--", "c_zone/"], binary=True)
        objects = {}
        for entry in listing.stdout.split(b"\0"):
            if not entry:
                continue
            header, raw_path = entry.split(b"\t", 1)
            mode, kind, oid = header.split()
            if mode != b"100644" or kind != b"blob":
                raise AppError.conflict("SEMANTIC_INVALID_PATH", "非法资产类型")
            path = validate_zone_c_path(raw_path.decode().removeprefix("c_zone/"))
            objects[path] = oid
        return {path: data.decode() for path, data in self._blobs(objects)}
