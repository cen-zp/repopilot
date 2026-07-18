from __future__ import annotations

from pathlib import Path

import pytest

from repopilot.repositories import RepositoryCatalog, RepositorySpec
from repopilot.security import SecurityError


IMAGE = "registry.example/repopilot-pytest@sha256:" + "a" * 64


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
            workspace_backend="user_path",  # type: ignore[arg-type]
        )
        RepositoryCatalog([registration])


def test_git_worktree_registration_requires_trust_and_full_commit(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()

    with pytest.raises(SecurityError, match="must be trusted"):
        RepositoryCatalog(
            [
                RepositorySpec(
                    "registered",
                    source,
                    workspace_backend="git_worktree",
                    pinned_commit="a" * 40,
                    container_image=IMAGE,
                )
            ]
        )

    with pytest.raises(SecurityError, match="full pinned commit"):
        RepositoryCatalog(
            [
                RepositorySpec(
                    "registered",
                    source,
                    workspace_backend="git_worktree",
                    trusted=True,
                    pinned_commit="main",
                    container_image=IMAGE,
                )
            ]
        )


def test_git_worktree_registration_accepts_sha1_or_sha256_commit_ids(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()

    for commit in ("a" * 40, "b" * 64):
        spec = RepositorySpec(
            "registered",
            source,
            workspace_backend="git_worktree",
            trusted=True,
            pinned_commit=commit,
            container_image=IMAGE,
        )
        assert RepositoryCatalog([spec]).resolve("registered") == spec


def test_admin_file_adds_only_strict_trusted_worktree_entries(tmp_path: Path) -> None:
    import json

    sample = tmp_path / "sample"
    source = tmp_path / "source"
    sample.mkdir()
    source.mkdir()
    admin_file = tmp_path / "repositories.json"
    admin_file.write_text(
        json.dumps(
            [
                {
                    "id": "admin_repo",
                    "source_path": str(source),
                    "workspace_backend": "git_worktree",
                    "trusted": True,
                    "pinned_commit": "b" * 40,
                    "container_image": "sha256:" + "c" * 64,
                    "test_argv": ["pytest", "-q"],
                }
            ]
        ),
        encoding="utf-8",
    )

    catalog = RepositoryCatalog.from_admin_file(sample, admin_file)

    assert [item.repository_id for item in catalog.registrations()] == [
        "sample_repo",
        "admin_repo",
    ]
    registration = catalog.resolve("admin_repo")
    assert registration.source_root == source
    assert registration.allowed_test_commands == frozenset({("pytest", "-q")})


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"source_path": "relative/repo"}, "source path must be absolute"),
        ({"workspace_backend": "copy"}, "trusted git worktree"),
        ({"trusted": False}, "trusted git worktree"),
        ({"pinned_commit": "main"}, "full pinned commit"),
        ({"container_image": "python:3.12"}, "container image digest"),
        ({"test_argv": ["sh", "-c", "pytest"]}, "whitelist"),
    ],
)
def test_admin_file_rejects_path_ref_image_and_command_injection(
    tmp_path: Path, override: dict[str, object], message: str
) -> None:
    import json

    sample = tmp_path / "sample"
    source = tmp_path / "source"
    sample.mkdir()
    source.mkdir()
    entry: dict[str, object] = {
        "id": "admin_repo",
        "source_path": str(source),
        "workspace_backend": "git_worktree",
        "trusted": True,
        "pinned_commit": "b" * 40,
        "container_image": IMAGE,
        "test_argv": ["pytest", "-q"],
    }
    entry.update(override)
    admin_file = tmp_path / "repositories.json"
    admin_file.write_text(json.dumps([entry]), encoding="utf-8")

    with pytest.raises(SecurityError, match=message):
        RepositoryCatalog.from_admin_file(sample, admin_file)


def test_admin_file_rejects_unknown_fields_and_symlink(tmp_path: Path) -> None:
    import json

    sample = tmp_path / "sample"
    source = tmp_path / "source"
    sample.mkdir()
    source.mkdir()
    admin_file = tmp_path / "repositories.json"
    admin_file.write_text(
        json.dumps(
            [
                {
                    "id": "admin_repo",
                    "source_path": str(source),
                    "workspace_backend": "git_worktree",
                    "trusted": True,
                    "pinned_commit": "b" * 40,
                    "container_image": IMAGE,
                    "test_argv": ["pytest"],
                    "host_command": "printenv",
                }
            ]
        ),
        encoding="utf-8",
    )
    with pytest.raises(SecurityError, match="invalid fields"):
        RepositoryCatalog.from_admin_file(sample, admin_file)

    link = tmp_path / "repositories-link.json"
    try:
        link.symlink_to(admin_file)
    except OSError:
        pytest.skip("symlinks are unavailable")
    with pytest.raises(SecurityError, match="symlink"):
        RepositoryCatalog.from_admin_file(sample, link)
