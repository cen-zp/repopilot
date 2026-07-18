from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from repopilot.repositories import RepositorySpec
from repopilot.security import SecurityError
from repopilot.workspaces import GitWorktreeManager


def git(repository: Path, *arguments: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repository), *arguments],
        shell=False,
        check=check,
        capture_output=True,
        text=True,
    )


def commit_repository(tmp_path: Path, files: dict[str, str]) -> tuple[Path, str]:
    repository = tmp_path / "source"
    repository.mkdir()
    git(repository, "init", "-q")
    for relative, content in files.items():
        target = repository / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    git(repository, "add", ".")
    git(
        repository,
        "-c",
        "user.name=RepoPilot Test",
        "-c",
        "user.email=repopilot@example.invalid",
        "commit",
        "-qm",
        "fixture",
    )
    return repository, git(repository, "rev-parse", "HEAD").stdout.strip()


def worktree_spec(repository: Path, commit: str) -> RepositorySpec:
    return RepositorySpec(
        repository_id="fixture",
        source_root=repository,
        workspace_backend="git_worktree",
        trusted=True,
        pinned_commit=commit,
        container_image="repopilot-test@sha256:" + "a" * 64,
    )


def test_creates_detached_pinned_worktree_without_running_hooks(tmp_path: Path) -> None:
    repository, commit = commit_repository(tmp_path, {"app.py": "VALUE = 1\n"})
    marker = tmp_path / "hook-ran"
    hook = repository / ".git" / "hooks" / "post-checkout"
    hook.write_text(f"#!/bin/sh\ntouch '{marker}'\n", encoding="utf-8")
    hook.chmod(0o755)
    manager = GitWorktreeManager(tmp_path / "data")

    record = manager.create("run-001", worktree_spec(repository, commit))
    target = tmp_path / "data" / "worktrees" / "run-001"

    assert record.status == "ready"
    assert Path(record.target) == target
    assert (target / "app.py").read_text(encoding="utf-8") == "VALUE = 1\n"
    assert git(target, "rev-parse", "HEAD").stdout.strip() == commit
    assert git(target, "symbolic-ref", "-q", "HEAD", check=False).returncode == 1
    assert not marker.exists()

    cleaned = manager.cleanup("run-001", worktree_spec(repository, commit))
    assert cleaned.status == "cleaned"
    assert not target.exists()


def test_reconcile_recovers_interrupted_creation_and_reports_missing(
    tmp_path: Path,
) -> None:
    repository, commit = commit_repository(tmp_path, {"app.py": "VALUE = 1\n"})
    spec = worktree_spec(repository, commit)
    manager = GitWorktreeManager(tmp_path / "data")
    manager.create("run-002", spec)
    state_path = tmp_path / "data" / "worktrees" / ".state" / "run-002.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["status"] = "creating"
    state_path.write_text(json.dumps(state), encoding="utf-8")

    records = manager.reconcile([spec])
    assert len(records) == 1
    assert records[0].status == "ready"

    manager.cleanup("run-002", spec)
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["status"] = "ready"
    state_path.write_text(json.dumps(state), encoding="utf-8")
    assert manager.reconcile([spec])[0].status == "missing"


def test_create_recovers_interrupted_creation_idempotently(tmp_path: Path) -> None:
    repository, commit = commit_repository(tmp_path, {"app.py": "VALUE = 1\n"})
    spec = worktree_spec(repository, commit)
    manager = GitWorktreeManager(tmp_path / "data")
    original = manager.create("run-recover", spec)
    state_path = tmp_path / "data" / "worktrees" / ".state" / "run-recover.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["status"] = "creating"
    state_path.write_text(json.dumps(state), encoding="utf-8")

    recovered = manager.create("run-recover", spec)

    assert recovered.status == "ready"
    assert recovered.target == original.target
    persisted = json.loads(state_path.read_text(encoding="utf-8"))
    assert persisted["status"] == "ready"
    worktrees = git(repository, "worktree", "list", "--porcelain").stdout
    assert worktrees.count(str(Path(original.target))) == 1


def test_create_fails_closed_when_interrupted_target_is_not_registered_worktree(
    tmp_path: Path,
) -> None:
    repository, commit = commit_repository(tmp_path, {"app.py": "VALUE = 1\n"})
    spec = worktree_spec(repository, commit)
    manager = GitWorktreeManager(tmp_path / "data")
    target = tmp_path / "data" / "worktrees" / "run-impostor"
    target.parent.mkdir(parents=True)
    git(tmp_path, "clone", "-q", str(repository), str(target))
    git(target, "checkout", "--detach", "-q", commit)
    manager._write_record(manager._record("run-impostor", spec, target, "creating"))

    with pytest.raises(SecurityError, match="not a worktree of the registered repository"):
        manager.create("run-impostor", spec)

    state_path = target.parent / ".state" / "run-impostor.json"
    persisted = json.loads(state_path.read_text(encoding="utf-8"))
    assert persisted["status"] == "error"
    assert target.exists()


def test_create_fails_closed_when_interrupted_worktree_head_changed(
    tmp_path: Path,
) -> None:
    repository, pinned_commit = commit_repository(tmp_path, {"app.py": "VALUE = 1\n"})
    (repository / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    git(repository, "add", "app.py")
    git(
        repository,
        "-c",
        "user.name=RepoPilot Test",
        "-c",
        "user.email=repopilot@example.invalid",
        "commit",
        "-qm",
        "second fixture",
    )
    other_commit = git(repository, "rev-parse", "HEAD").stdout.strip()
    spec = worktree_spec(repository, pinned_commit)
    manager = GitWorktreeManager(tmp_path / "data")
    target = tmp_path / "data" / "worktrees" / "run-wrong-head"
    manager.create("run-wrong-head", spec)
    git(target, "checkout", "--detach", "-q", other_commit)
    state_path = target.parent / ".state" / "run-wrong-head.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["status"] = "creating"
    state_path.write_text(json.dumps(state), encoding="utf-8")

    with pytest.raises(SecurityError, match="does not match pinned commit"):
        manager.create("run-wrong-head", spec)

    persisted = json.loads(state_path.read_text(encoding="utf-8"))
    assert persisted["status"] == "error"
    assert git(target, "rev-parse", "HEAD").stdout.strip() == other_commit


def test_reconcile_reports_untracked_workspace_without_deleting_it(tmp_path: Path) -> None:
    manager = GitWorktreeManager(tmp_path / "data")
    orphan = tmp_path / "data" / "worktrees" / "unexpected"
    orphan.mkdir(parents=True)

    records = manager.reconcile([])

    assert [(record.run_id, record.status) for record in records] == [
        ("unexpected", "orphaned")
    ]
    assert orphan.exists()


@pytest.mark.parametrize(
    ("files", "message"),
    [
        ({".gitmodules": "[submodule \"x\"]\n"}, "must not contain .gitmodules"),
        ({".gitattributes": "*.txt filter=unsafe\n"}, "must not contain .gitattributes"),
        ({"nested/.GitModules": "unsafe\n"}, "must not contain .gitmodules"),
        ({".GITATTRIBUTES/payload.txt": "unsafe\n"}, "must not contain .gitattributes"),
        ({"one.txt": "1", "two.txt": "2"}, "file-count limit"),
        ({"large.txt": "12345"}, "byte-size limit"),
    ],
)
def test_rejects_unsafe_or_oversized_pinned_trees(
    tmp_path: Path, files: dict[str, str], message: str
) -> None:
    repository, commit = commit_repository(tmp_path, files)
    manager = GitWorktreeManager(
        tmp_path / "data",
        max_files=1,
        max_bytes=4,
    )

    with pytest.raises(SecurityError, match=message):
        manager.create("run-limited", worktree_spec(repository, commit))

    assert not (tmp_path / "data" / "worktrees" / "run-limited").exists()


def test_rejects_symlink_in_pinned_tree(tmp_path: Path) -> None:
    repository, _ = commit_repository(tmp_path, {"target.txt": "safe"})
    link = repository / "linked.txt"
    try:
        os.symlink("target.txt", link)
    except OSError:
        pytest.skip("symlinks are unavailable on this platform")
    git(repository, "add", "linked.txt")
    git(
        repository,
        "-c",
        "user.name=RepoPilot Test",
        "-c",
        "user.email=repopilot@example.invalid",
        "commit",
        "-qm",
        "symlink fixture",
    )
    commit = git(repository, "rev-parse", "HEAD").stdout.strip()
    manager = GitWorktreeManager(tmp_path / "data")

    with pytest.raises(SecurityError, match="must not contain symlinks"):
        manager.create("run-symlink", worktree_spec(repository, commit))


def test_rejects_smudge_filter_before_checkout(tmp_path: Path) -> None:
    repository, commit = commit_repository(
        tmp_path,
        {
            ".gitattributes": "*.txt filter=evil\n",
            "payload.txt": "content\n",
        },
    )
    marker = tmp_path / "smudge-filter-ran"
    smudge = tmp_path / "smudge.sh"
    smudge.write_text(f"#!/bin/sh\ntouch '{marker}'\ncat\n", encoding="utf-8")
    smudge.chmod(0o755)
    git(repository, "config", "filter.evil.smudge", str(smudge))
    manager = GitWorktreeManager(tmp_path / "data")

    with pytest.raises(SecurityError, match="must not contain .gitattributes"):
        manager.create("run-filter", worktree_spec(repository, commit))

    assert not marker.exists()
    assert not (tmp_path / "data" / "worktrees" / "run-filter").exists()


def test_rejects_nonempty_common_dir_attributes(tmp_path: Path) -> None:
    repository, commit = commit_repository(tmp_path, {"payload.txt": "content\n"})
    attributes = repository / ".git" / "info" / "attributes"
    attributes.write_text("*.txt filter=unsafe\n", encoding="utf-8")
    manager = GitWorktreeManager(tmp_path / "data")

    with pytest.raises(SecurityError, match="info/attributes must be empty"):
        manager.create("run-info-attributes", worktree_spec(repository, commit))


def test_same_git_common_dir_uses_one_lock_for_different_catalog_ids(
    tmp_path: Path,
) -> None:
    repository, commit = commit_repository(tmp_path, {"app.py": "safe\n"})
    manager = GitWorktreeManager(tmp_path / "data")
    first = worktree_spec(repository, commit)
    second = RepositorySpec(
        repository_id="same_source",
        source_root=repository,
        workspace_backend="git_worktree",
        trusted=True,
        pinned_commit=commit,
        container_image="repopilot-test@sha256:" + "a" * 64,
    )

    manager.create("run-first", first)
    manager.cleanup("run-first", first)
    manager.create("run-second", second)
    manager.cleanup("run-second", second)

    locks = list((tmp_path / "data" / "worktrees" / ".locks").glob("*.lock"))
    assert len(locks) == 1
    assert first.repository_id not in locks[0].name
    assert second.repository_id not in locks[0].name


def test_create_failure_rolls_back_worktree_and_admin_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, commit = commit_repository(tmp_path, {"app.py": "safe\n"})
    manager = GitWorktreeManager(tmp_path / "data")
    spec = worktree_spec(repository, commit)
    target = tmp_path / "data" / "worktrees" / "run-rollback"
    original_git = manager._git

    def fail_head_check(path: Path, arguments: list[str]) -> str:
        if path == target and arguments == ["rev-parse", "HEAD"]:
            raise SecurityError("injected verification failure")
        return original_git(path, arguments)

    monkeypatch.setattr(manager, "_git", fail_head_check)

    with pytest.raises(SecurityError, match="injected verification failure"):
        manager.create("run-rollback", spec)

    assert not target.exists()
    assert str(target) not in git(repository, "worktree", "list", "--porcelain").stdout


def test_cleanup_prunes_missing_worktree_admin_entry(tmp_path: Path) -> None:
    repository, commit = commit_repository(tmp_path, {"app.py": "safe\n"})
    manager = GitWorktreeManager(tmp_path / "data")
    spec = worktree_spec(repository, commit)
    target = tmp_path / "data" / "worktrees" / "run-missing"
    manager.create("run-missing", spec)
    shutil.rmtree(target)

    record = manager.cleanup("run-missing", spec)

    assert record.status == "cleaned"
    assert str(target) not in git(repository, "worktree", "list", "--porcelain").stdout


def test_cleanup_refuses_mismatched_durable_state(tmp_path: Path) -> None:
    repository, commit = commit_repository(tmp_path, {"app.py": "safe\n"})
    manager = GitWorktreeManager(tmp_path / "data")
    spec = worktree_spec(repository, commit)
    target = tmp_path / "data" / "worktrees" / "run-state"
    manager.create("run-state", spec)
    state_path = target.parent / ".state" / "run-state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["pinned_commit"] = "f" * 40
    state_path.write_text(json.dumps(state), encoding="utf-8")

    with pytest.raises(SecurityError, match="commit does not match"):
        manager.cleanup("run-state", spec)

    assert target.exists()


def test_rejects_untrusted_unpinned_or_path_like_inputs(tmp_path: Path) -> None:
    repository, commit = commit_repository(tmp_path, {"app.py": "safe\n"})
    manager = GitWorktreeManager(tmp_path / "data")

    with pytest.raises(SecurityError, match="not registered for Git worktrees"):
        manager.create("run-copy", RepositorySpec("fixture", repository))
    with pytest.raises(SecurityError, match="run id is invalid"):
        manager.create("../../escape", worktree_spec(repository, commit))
    with pytest.raises(SecurityError, match="full pinned commit"):
        manager.create(
            "run-ref",
            RepositorySpec(
                "fixture",
                repository,
                workspace_backend="git_worktree",
                trusted=True,
                pinned_commit="main",
            ),
        )


def test_controlled_git_commands_disable_fsmonitor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands: list[list[str]] = []

    def capture_run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", capture_run)
    manager = GitWorktreeManager(tmp_path / "data")

    manager._git(tmp_path, ["status", "--porcelain"])

    option_index = commands[0].index("core.fsmonitor=false")
    assert commands[0][option_index - 1 : option_index + 1] == [
        "-c",
        "core.fsmonitor=false",
    ]
