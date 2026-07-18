from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Iterator, Literal

from .repositories import RepositorySpec
from .security import SecurityError


WorkspaceStatus = Literal[
    "creating", "ready", "cleaning", "cleaned", "error", "missing", "orphaned"
]


@dataclass(frozen=True, slots=True)
class WorkspaceRecord:
    run_id: str
    repository_id: str
    target: str
    pinned_commit: str
    status: WorkspaceStatus
    updated_at: str
    detail: str | None = None


class GitWorktreeManager:
    """Create trusted, commit-pinned Git worktrees under one controlled root.

    This class only provides filesystem isolation. It intentionally does not
    claim to be a process or network sandbox.
    """

    def __init__(
        self,
        data_dir: Path,
        *,
        max_files: int = 10_000,
        max_bytes: int = 100 * 1024 * 1024,
        git_timeout_seconds: float = 30.0,
    ) -> None:
        if max_files < 1 or max_bytes < 1 or git_timeout_seconds <= 0:
            raise ValueError("workspace limits must be positive")
        self.root = data_dir.resolve() / "worktrees"
        self.state_root = self.root / ".state"
        self.lock_root = self.root / ".locks"
        self.max_files = max_files
        self.max_bytes = max_bytes
        self.git_timeout_seconds = git_timeout_seconds

    def path(self, run_id: str) -> Path:
        """Return the manager-owned path for a validated run identifier.

        Callers use this path only after :meth:`create` succeeds. Keeping target
        derivation here prevents the workflow layer from duplicating or
        weakening the traversal checks.
        """

        return self._target(run_id)

    def create(self, run_id: str, repository: RepositorySpec) -> WorkspaceRecord:
        repository = self._require_worktree_repository(repository)
        target = self._target(run_id)
        pinned_commit = repository.pinned_commit
        assert pinned_commit is not None

        with self._repository_lock(repository):
            existing = self._load_record(run_id)
            if existing is not None:
                self._validate_record(existing, target, repository)
                if existing.status == "creating" and (
                    target.is_symlink() or target.exists()
                ):
                    try:
                        self._inspect_pinned_tree(repository)
                        self._validate_interrupted_worktree(
                            target, repository, pinned_commit
                        )
                    except Exception as exc:
                        self._write_record(
                            replace(
                                existing,
                                status="error",
                                updated_at=self._now(),
                                detail=self._safe_detail(exc),
                            )
                        )
                        raise
                    recovered = replace(
                        existing,
                        status="ready",
                        updated_at=self._now(),
                        detail=None,
                    )
                    self._write_record(recovered)
                    return recovered
            if target.is_symlink() or target.exists():
                raise SecurityError("controlled worktree target already exists")
            record = self._record(run_id, repository, target, "creating")
            self._write_record(record)
            try:
                self._inspect_pinned_tree(repository)
                target.parent.mkdir(parents=True, exist_ok=True)
                self._git(
                    repository.source_root,
                    ["worktree", "add", "--detach", str(target), pinned_commit],
                )
                if target.is_symlink() or not target.is_dir():
                    raise SecurityError("Git did not create a regular worktree directory")
                actual_commit = self._git(target, ["rev-parse", "HEAD"]).strip().lower()
                if actual_commit != pinned_commit.lower():
                    raise SecurityError("created worktree does not match pinned commit")
                record = replace(record, status="ready", updated_at=self._now())
                self._write_record(record)
                return record
            except Exception as exc:
                rollback_error = self._rollback_create(repository, target)
                detail = self._safe_detail(exc)
                if rollback_error:
                    detail = f"{detail}; rollback: {rollback_error}"[:500]
                self._write_record(
                    replace(
                        record,
                        status="error",
                        updated_at=self._now(),
                        detail=detail,
                    )
                )
                raise

    def cleanup(self, run_id: str, repository: RepositorySpec) -> WorkspaceRecord:
        repository = self._require_worktree_repository(repository)
        target = self._target(run_id)
        if target.is_symlink():
            raise SecurityError("controlled worktree target must not be a symlink")

        with self._repository_lock(repository):
            existing = self._load_record(run_id)
            if existing is not None:
                self._validate_record(existing, target, repository)
            record = self._record(run_id, repository, target, "cleaning")
            self._write_record(record)
            try:
                if target.exists():
                    self._git(
                        repository.source_root,
                        ["worktree", "remove", "--force", str(target)],
                    )
                if target.exists():
                    # Git should normally remove the directory. This fallback is
                    # still bounded to the manager-owned, non-symlink target.
                    shutil.rmtree(target)
                self._git(
                    repository.source_root,
                    ["worktree", "prune", "--expire", "now"],
                )
                record = replace(record, status="cleaned", updated_at=self._now())
                self._write_record(record)
                return record
            except Exception as exc:
                self._write_record(
                    replace(
                        record,
                        status="error",
                        updated_at=self._now(),
                        detail=self._safe_detail(exc),
                    )
                )
                raise

    def reconcile(
        self, repositories: list[RepositorySpec]
    ) -> list[WorkspaceRecord]:
        """Reconcile durable intent with disk after an interrupted process.

        Reconciliation is deliberately read-only: it reports missing or orphaned
        workspaces and promotes a valid interrupted creation to ``ready``.
        """

        registrations = {
            item.repository_id: self._require_worktree_repository(item)
            for item in repositories
        }
        records: list[WorkspaceRecord] = []
        known_targets: set[Path] = set()
        if self.state_root.exists():
            for state_path in sorted(self.state_root.glob("*.json")):
                record = self._read_record(state_path)
                target = self._target(record.run_id)
                known_targets.add(target)
                repository = registrations.get(record.repository_id)
                record_written = False
                try:
                    if state_path.stem != record.run_id:
                        raise SecurityError("workspace state filename does not match run id")
                    self._validate_record(record, target, repository)
                    if repository is None:
                        reconciled = self._reconcile_record(record, target, None)
                    else:
                        with self._repository_lock(repository):
                            reconciled = self._reconcile_record(
                                record, target, repository
                            )
                            if reconciled != record:
                                self._write_record(reconciled)
                                record_written = True
                except SecurityError as exc:
                    reconciled = replace(
                        record,
                        status="error",
                        updated_at=self._now(),
                        detail=self._safe_detail(exc),
                    )
                    if repository is not None and state_path.stem == record.run_id:
                        try:
                            with self._repository_lock(repository):
                                self._write_record(reconciled)
                                record_written = True
                        except SecurityError:
                            pass
                if (
                    not record_written
                    and reconciled != record
                    and state_path.stem == record.run_id
                    and repository is None
                ):
                    self._write_record(reconciled)
                records.append(reconciled)

        if self.root.exists():
            for candidate in sorted(self.root.iterdir()):
                if candidate.name.startswith(".") or candidate in known_targets:
                    continue
                if not candidate.is_dir() or candidate.is_symlink():
                    continue
                records.append(
                    WorkspaceRecord(
                        run_id=candidate.name,
                        repository_id="",
                        target=str(candidate),
                        pinned_commit="",
                        status="orphaned",
                        updated_at=self._now(),
                        detail="workspace directory has no durable state record",
                    )
                )
        return records

    def _reconcile_record(
        self,
        record: WorkspaceRecord,
        target: Path,
        repository: RepositorySpec | None,
    ) -> WorkspaceRecord:
        if target.is_symlink():
            return replace(
                record,
                status="error",
                updated_at=self._now(),
                detail="controlled worktree target became a symlink",
            )
        if record.status in {"cleaning", "cleaned"} and not target.exists():
            return replace(record, status="cleaned", updated_at=self._now(), detail=None)
        if not target.is_dir():
            return replace(
                record,
                status="missing",
                updated_at=self._now(),
                detail="recorded worktree directory is missing",
            )
        if repository is None:
            return replace(
                record,
                status="orphaned",
                updated_at=self._now(),
                detail="repository registration is unavailable",
            )
        try:
            actual_commit = self._git(target, ["rev-parse", "HEAD"]).strip().lower()
        except SecurityError as exc:
            return replace(
                record,
                status="error",
                updated_at=self._now(),
                detail=self._safe_detail(exc),
            )
        if actual_commit != record.pinned_commit.lower():
            return replace(
                record,
                status="error",
                updated_at=self._now(),
                detail="worktree HEAD no longer matches pinned commit",
            )
        return replace(record, status="ready", updated_at=self._now(), detail=None)

    def _inspect_pinned_tree(self, repository: RepositorySpec) -> None:
        pinned_commit = repository.pinned_commit
        assert pinned_commit is not None
        resolved_commit = self._git(
            repository.source_root, ["rev-parse", "--verify", f"{pinned_commit}^{{commit}}"]
        ).strip()
        if resolved_commit.lower() != pinned_commit.lower():
            raise SecurityError("registered pinned commit does not resolve exactly")

        common_attributes = self._common_dir(repository) / "info" / "attributes"
        if common_attributes.is_symlink() or (
            common_attributes.exists()
            and (
                not common_attributes.is_file()
                or common_attributes.stat().st_size > 0
            )
        ):
            raise SecurityError("Git common-dir info/attributes must be empty")

        output = self._git_bytes(
            repository.source_root,
            ["ls-tree", "-r", "-l", "-z", pinned_commit],
        )
        file_count = 0
        total_bytes = 0
        for entry in output.split(b"\0"):
            if not entry:
                continue
            try:
                header, raw_path = entry.split(b"\t", 1)
                mode, object_type, _object_id, raw_size = header.split(b" ", 3)
                path = raw_path.decode("utf-8", errors="strict")
            except (ValueError, UnicodeDecodeError) as exc:
                raise SecurityError("pinned Git tree contains an invalid entry") from exc
            pure_path = PurePosixPath(path)
            if pure_path.is_absolute() or ".." in pure_path.parts:
                raise SecurityError("pinned Git tree contains an unsafe path")
            if mode == b"120000":
                raise SecurityError("pinned Git tree must not contain symlinks")
            casefolded_parts = {part.casefold() for part in pure_path.parts}
            if ".gitmodules" in casefolded_parts:
                raise SecurityError("pinned Git tree must not contain .gitmodules")
            if ".gitattributes" in casefolded_parts:
                raise SecurityError("pinned Git tree must not contain .gitattributes")
            if object_type != b"blob" or raw_size == b"-":
                raise SecurityError("pinned Git tree contains an unsupported object")
            try:
                size = int(raw_size)
            except ValueError as exc:
                raise SecurityError("pinned Git tree contains an invalid blob size") from exc
            file_count += 1
            total_bytes += size
            if file_count > self.max_files:
                raise SecurityError("pinned Git tree exceeds the file-count limit")
            if total_bytes > self.max_bytes:
                raise SecurityError("pinned Git tree exceeds the byte-size limit")

    def _require_worktree_repository(self, repository: RepositorySpec) -> RepositorySpec:
        repository.validate()
        if repository.workspace_backend != "git_worktree":
            raise SecurityError("repository is not registered for Git worktrees")
        if not repository.trusted or repository.pinned_commit is None:
            raise SecurityError("Git worktree repository registration is incomplete")
        return repository

    def _validate_interrupted_worktree(
        self,
        target: Path,
        repository: RepositorySpec,
        pinned_commit: str,
    ) -> None:
        """Validate a worktree left after Git succeeded but state promotion crashed."""

        if target.is_symlink() or not target.is_dir():
            raise SecurityError("interrupted worktree target is not a regular directory")

        top_level = Path(
            self._git(target, ["rev-parse", "--show-toplevel"]).strip()
        ).resolve()
        if top_level != target.resolve():
            raise SecurityError("interrupted worktree root does not match controlled target")

        target_common_raw = self._git(
            target, ["rev-parse", "--git-common-dir"]
        ).strip()
        target_common = Path(target_common_raw)
        if not target_common.is_absolute():
            target_common = target.resolve() / target_common
        if target_common.resolve() != self._common_dir(repository):
            raise SecurityError("interrupted target is not a worktree of the registered repository")

        actual_commit = self._git(target, ["rev-parse", "HEAD"]).strip().lower()
        if actual_commit != pinned_commit.lower():
            raise SecurityError("interrupted worktree does not match pinned commit")
        if self._git(target, ["rev-parse", "--abbrev-ref", "HEAD"]).strip() != "HEAD":
            raise SecurityError("interrupted worktree is not detached")

    def _target(self, run_id: str) -> Path:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", run_id):
            raise SecurityError("run id is invalid for a controlled worktree")
        target = self.root / run_id
        if target.parent != self.root:
            raise SecurityError("controlled worktree target escaped its root")
        return target

    @contextmanager
    def _repository_lock(self, repository: RepositorySpec) -> Iterator[None]:
        self.lock_root.mkdir(parents=True, exist_ok=True)
        common_dir = self._common_dir(repository)
        lock_key = hashlib.sha256(str(common_dir).encode("utf-8")).hexdigest()
        lock_path = self.lock_root / f"{lock_key}.lock"
        descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)

    def _git(self, repository: Path, arguments: list[str]) -> str:
        return self._run_git(repository, arguments, text=True)

    def _git_bytes(self, repository: Path, arguments: list[str]) -> bytes:
        return self._run_git(repository, arguments, text=False)

    def _run_git(
        self, repository: Path, arguments: list[str], *, text: bool
    ) -> str | bytes:
        command = [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.attributesFile=/dev/null",
            "-c",
            "core.fsmonitor=false",
            "-C",
            str(repository.resolve()),
            *arguments,
        ]
        environment = {
            "PATH": os.defpath,
            "HOME": "/dev/null",
            "LC_ALL": "C",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ASKPASS": "/usr/bin/false",
            "SSH_ASKPASS": "/usr/bin/false",
        }
        try:
            result = subprocess.run(
                command,
                shell=False,
                check=False,
                capture_output=True,
                text=text,
                env=environment,
                timeout=self.git_timeout_seconds,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SecurityError("controlled Git command could not complete") from exc
        if result.returncode != 0:
            stderr = result.stderr
            if isinstance(stderr, bytes):
                stderr = stderr.decode("utf-8", errors="replace")
            detail = stderr.strip()[:500] or "unknown Git error"
            raise SecurityError(f"controlled Git command failed: {detail}")
        return result.stdout

    def _record(
        self,
        run_id: str,
        repository: RepositorySpec,
        target: Path,
        status: WorkspaceStatus,
    ) -> WorkspaceRecord:
        return WorkspaceRecord(
            run_id=run_id,
            repository_id=repository.repository_id,
            target=str(target),
            pinned_commit=repository.pinned_commit or "",
            status=status,
            updated_at=self._now(),
        )

    def _write_record(self, record: WorkspaceRecord) -> None:
        self.state_root.mkdir(parents=True, exist_ok=True)
        state_path = self.state_root / f"{record.run_id}.json"
        temporary_path = self.state_root / f".{record.run_id}.tmp"
        temporary_path.write_text(
            json.dumps(asdict(record), ensure_ascii=False, sort_keys=True),
            encoding="utf-8",
        )
        os.replace(temporary_path, state_path)

    def _read_record(self, state_path: Path) -> WorkspaceRecord:
        try:
            content = json.loads(state_path.read_text(encoding="utf-8"))
            return WorkspaceRecord(**content)
        except (OSError, ValueError, TypeError) as exc:
            raise SecurityError("workspace state record is invalid") from exc

    def _load_record(self, run_id: str) -> WorkspaceRecord | None:
        state_path = self.state_root / f"{run_id}.json"
        if not state_path.exists():
            return None
        return self._read_record(state_path)

    def _validate_record(
        self,
        record: WorkspaceRecord,
        target: Path,
        repository: RepositorySpec | None,
    ) -> None:
        if record.target != str(target):
            raise SecurityError("workspace state target does not match controlled target")
        if repository is None:
            return
        if record.repository_id != repository.repository_id:
            raise SecurityError("workspace state repository does not match registration")
        pinned_commit = repository.pinned_commit or ""
        if record.pinned_commit.lower() != pinned_commit.lower():
            raise SecurityError("workspace state commit does not match registration")

    def _common_dir(self, repository: RepositorySpec) -> Path:
        raw_path = self._git(repository.source_root, ["rev-parse", "--git-common-dir"])
        common_dir = Path(raw_path.strip())
        if not common_dir.is_absolute():
            common_dir = repository.source_root.resolve() / common_dir
        if common_dir.is_symlink():
            raise SecurityError("registered repository has no regular Git common-dir")
        common_dir = common_dir.resolve()
        if not common_dir.is_dir():
            raise SecurityError("registered repository has no regular Git common-dir")
        return common_dir

    def _rollback_create(
        self, repository: RepositorySpec, target: Path
    ) -> str | None:
        errors: list[str] = []
        try:
            self._git(
                repository.source_root,
                ["worktree", "remove", "--force", str(target)],
            )
        except SecurityError as exc:
            errors.append(self._safe_detail(exc))
        if target.exists() and not target.is_symlink():
            try:
                shutil.rmtree(target)
            except OSError as exc:
                errors.append(self._safe_detail(exc))
        try:
            self._git(
                repository.source_root,
                ["worktree", "prune", "--expire", "now"],
            )
        except SecurityError as exc:
            errors.append(self._safe_detail(exc))
        return "; ".join(errors)[:500] or None

    @staticmethod
    def _safe_detail(exc: Exception) -> str:
        return str(exc).replace("\n", " ")[:500]

    @staticmethod
    def _now() -> str:
        return datetime.now(UTC).isoformat()
