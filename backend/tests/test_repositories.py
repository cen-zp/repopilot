from __future__ import annotations

from pathlib import Path

import pytest

from repopilot.repositories import RepositoryCatalog, RepositorySpec
from repopilot.security import SecurityError


def test_catalog_resolves_only_registered_repository_ids(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    catalog = RepositoryCatalog([RepositorySpec("registered", source)])

    assert catalog.resolve("registered").source_root == source
    with pytest.raises(SecurityError, match="not registered"):
        catalog.resolve("../../user-repository")


def test_registration_rejects_symlinked_repository_content(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("private", encoding="utf-8")
    try:
        (source / "linked.txt").symlink_to(outside)
    except OSError:
        pytest.skip("symlinks are unavailable on this platform")

    with pytest.raises(SecurityError, match="must not contain symlinks"):
        RepositoryCatalog([RepositorySpec("registered", source)])


def test_registration_rejects_duplicate_ids(tmp_path: Path) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()

    with pytest.raises(SecurityError, match="more than once"):
        RepositoryCatalog(
            [RepositorySpec("registered", first), RepositorySpec("registered", second)]
        )


def test_registration_rejects_unenabled_workspace_backend(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()

    with pytest.raises(SecurityError, match="backend is not enabled"):
        registration = RepositorySpec(
            "registered",
            source,
            workspace_backend="git_worktree",  # type: ignore[arg-type]
        )
        RepositoryCatalog([registration])
