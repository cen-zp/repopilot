from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .security import SecurityError


WorkspaceBackend = Literal["copy"]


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

    def validate(self) -> "RepositorySpec":
        root = self.source_root.resolve()
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", self.repository_id):
            raise SecurityError("repository id is invalid")
        if self.workspace_backend != "copy":
            raise SecurityError("repository workspace backend is not enabled")
        if not root.is_dir():
            raise SecurityError("registered repository is missing")
        if self.source_root.is_symlink():
            raise SecurityError("registered repository root must not be a symlink")
        if any(path.is_symlink() for path in root.rglob("*")):
            raise SecurityError("registered repository must not contain symlinks")
        if not self.allowed_test_commands:
            raise SecurityError("registered repository has no controlled test command")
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

    def resolve(self, repository_id: str) -> RepositorySpec:
        try:
            return self._registrations[repository_id]
        except KeyError as exc:
            raise SecurityError("repository is not registered") from exc
