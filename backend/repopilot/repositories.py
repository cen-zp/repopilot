from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from .container_runner import is_pinned_container_image
from .security import SecurityError, validate_controlled_command


WorkspaceBackend = Literal["copy", "git_worktree"]


@dataclass(frozen=True, slots=True)
class RepositorySpec:
    """A server-owned repository registration.

    Public requests select ``repository_id`` only. They never supply a source
    path, workspace root, revision, or command allowlist.
    """

    repository_id: str
    source_root: Path
    workspace_backend: WorkspaceBackend = "copy"
    allowed_test_commands: frozenset[tuple[str, ...]] = frozenset(
        {("pytest",), ("pytest", "-q")}
    )
    trusted: bool = False
    pinned_commit: str | None = None
    container_image: str | None = None

    def validate(self) -> "RepositorySpec":
        root = self.source_root.resolve()
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", self.repository_id):
            raise SecurityError("repository id is invalid")
        if self.workspace_backend not in {"copy", "git_worktree"}:
            raise SecurityError("repository workspace backend is not enabled")
        if not root.is_dir():
            raise SecurityError("registered repository is missing")
        if self.source_root.is_symlink():
            raise SecurityError("registered repository root must not be a symlink")
        if self.workspace_backend == "git_worktree":
            if not self.trusted:
                raise SecurityError("git worktree repository must be trusted")
            if not self.pinned_commit or not re.fullmatch(
                r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})", self.pinned_commit
            ):
                raise SecurityError("git worktree repository requires a full pinned commit")
            if not self.container_image or not is_pinned_container_image(
                self.container_image
            ):
                raise SecurityError(
                    "git worktree repository requires an immutable container image digest"
                )
        elif any(path.is_symlink() for path in root.rglob("*")):
            raise SecurityError("registered repository must not contain symlinks")
        if not self.allowed_test_commands:
            raise SecurityError("registered repository has no controlled test command")
        for command in self.allowed_test_commands:
            validate_controlled_command(list(command))
        return self


class RepositoryCatalog:
    """Resolve an API repository id to an immutable server registration."""

    def __init__(self, registrations: list[RepositorySpec]):
        self._registrations: dict[str, RepositorySpec] = {}
        for registration in registrations:
            registration.validate()
            if registration.repository_id in self._registrations:
                raise SecurityError("repository id is registered more than once")
            self._registrations[registration.repository_id] = registration

    @classmethod
    def bundled(cls, sample_repo: Path) -> "RepositoryCatalog":
        return cls([RepositorySpec(repository_id="sample_repo", source_root=sample_repo)])

    @classmethod
    def from_admin_file(
        cls, sample_repo: Path, admin_file: Path | None
    ) -> "RepositoryCatalog":
        registrations = [
            RepositorySpec(repository_id="sample_repo", source_root=sample_repo)
        ]
        if admin_file is None:
            return cls(registrations)
        registrations.extend(_load_admin_registrations(admin_file))
        return cls(registrations)

    def resolve(self, repository_id: str) -> RepositorySpec:
        try:
            return self._registrations[repository_id]
        except KeyError as exc:
            raise SecurityError("repository is not registered") from exc

    def registrations(self) -> tuple[RepositorySpec, ...]:
        return tuple(self._registrations.values())


_ADMIN_FIELDS = frozenset(
    {
        "id",
        "source_path",
        "workspace_backend",
        "trusted",
        "pinned_commit",
        "container_image",
        "test_argv",
    }
)


def _load_admin_registrations(admin_file: Path) -> list[RepositorySpec]:
    if admin_file.is_symlink() or not admin_file.is_file():
        raise SecurityError("administrator repository file is missing or is a symlink")
    try:
        payload = json.loads(admin_file.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise SecurityError("administrator repository file is not valid JSON") from exc
    if not isinstance(payload, list):
        raise SecurityError("administrator repository file must contain a JSON array")
    return [_parse_admin_registration(item) for item in payload]


def _parse_admin_registration(item: Any) -> RepositorySpec:
    if not isinstance(item, dict) or set(item) != _ADMIN_FIELDS:
        raise SecurityError("administrator repository entry has invalid fields")
    if item["workspace_backend"] != "git_worktree" or item["trusted"] is not True:
        raise SecurityError("administrator repository must be a trusted git worktree")
    source_path = item["source_path"]
    if not isinstance(source_path, str) or not Path(source_path).is_absolute():
        raise SecurityError("administrator repository source path must be absolute")
    test_argv = item["test_argv"]
    if (
        not isinstance(test_argv, list)
        or not test_argv
        or any(not isinstance(argument, str) or not argument for argument in test_argv)
    ):
        raise SecurityError("administrator repository test argv is invalid")
    command = validate_controlled_command(test_argv)
    for field in ("id", "pinned_commit", "container_image"):
        if not isinstance(item[field], str):
            raise SecurityError(f"administrator repository {field} is invalid")
    return RepositorySpec(
        repository_id=item["id"],
        source_root=Path(source_path),
        workspace_backend="git_worktree",
        allowed_test_commands=frozenset({command}),
        trusted=True,
        pinned_commit=item["pinned_commit"],
        container_image=item["container_image"],
    )
