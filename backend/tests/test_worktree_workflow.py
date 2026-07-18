from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from repopilot.config import Settings
from repopilot.container_runner import ContainerUnavailableError, DockerContainerExecutor
from repopilot.db import Database
from repopilot.providers import DemoProvider
from repopilot.repositories import RepositoryCatalog, RepositorySpec
from repopilot.runtime import build_runtime
from repopilot.schemas import ApprovalCheckpoint
from repopilot.security import CommandResult
from repopilot.workflow import WorkflowEngine
from repopilot.workspaces import GitWorktreeManager


IMAGE = "repopilot-test@sha256:" + "a" * 64


def git(repository: Path, *arguments: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repository), *arguments],
        shell=False,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def committed_repository(tmp_path: Path) -> tuple[Path, str]:
    source = tmp_path / "source"
    source.mkdir()
    (source / "calculator.py").write_text(
        "def add(left: float, right: float) -> float:\n    return left + right\n",
        encoding="utf-8",
    )
    (source / "test_calculator.py").write_text(
        "from calculator import add\n\n\ndef test_add() -> None:\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    git(source, "init", "-q")
    git(source, "add", ".")
    git(
        source,
        "-c",
        "user.name=RepoPilot Test",
        "-c",
        "user.email=repopilot@example.invalid",
        "commit",
        "-qm",
        "fixture",
    )
    return source, git(source, "rev-parse", "HEAD")


def repository_spec(source: Path, commit: str) -> RepositorySpec:
    return RepositorySpec(
        repository_id="fixture",
        source_root=source,
        workspace_backend="git_worktree",
        allowed_test_commands=frozenset({("pytest", "-q")}),
        trusted=True,
        pinned_commit=commit,
        container_image=IMAGE,
    )


def settings_for(tmp_path: Path, sample_repo: Path) -> Settings:
    return Settings(
        backend_dir=Path(__file__).resolve().parents[1],
        sample_repo=sample_repo,
        data_dir=tmp_path / "data",
        database_path=tmp_path / "data" / "test.db",
        worker_enabled=False,
        test_timeout_seconds=2,
        agent_timeout_seconds=2,
    )


def test_default_container_executor_receives_admin_docker_path(
    tmp_path: Path,
) -> None:
    source, commit = committed_repository(tmp_path)
    settings = settings_for(tmp_path, source)
    settings.docker_path = tmp_path / "approved-docker"
    db = Database(settings.database_path)
    db.init()
    engine = WorkflowEngine(
        db,
        settings,
        DemoProvider(),
        RepositoryCatalog([repository_spec(source, commit)]),
    )

    executor = engine._build_container_executor(repository_spec(source, commit))

    assert isinstance(executor, DockerContainerExecutor)
    assert executor._configured_docker_path == settings.docker_path


class CapturingDemoProvider(DemoProvider):
    def __init__(self) -> None:
        self.developer_paths: list[Path] = []
        self.developer_sources: list[str] = []

    def developer(self, requirement, plan, repo):  # type: ignore[no-untyped-def]
        self.developer_paths.append(repo)
        self.developer_sources.append(
            (repo / "calculator.py").read_text(encoding="utf-8")
        )
        return super().developer(requirement, plan, repo)


class FakeContainerExecutor:
    def __init__(self) -> None:
        self.paths: list[Path] = []
        self.commands: list[list[str]] = []

    def run(
        self,
        repo: Path,
        command: list[str],
        *,
        repository_allowlist: frozenset[tuple[str, ...]] | None = None,
    ) -> CommandResult:
        assert repository_allowlist == frozenset({("pytest", "-q")})
        self.paths.append(repo)
        self.commands.append(command)
        return CommandResult(
            command=command,
            exit_code=0,
            stdout="1 passed\n",
            stderr="",
            duration_ms=1,
            timed_out=False,
        )


def build_engine(
    tmp_path: Path,
    source: Path,
    commit: str,
    provider: DemoProvider,
    executor_factory,
) -> tuple[Database, WorkflowEngine, GitWorktreeManager]:  # type: ignore[no-untyped-def]
    settings = settings_for(tmp_path, source)
    catalog = RepositoryCatalog([repository_spec(source, commit)])
    manager = GitWorktreeManager(settings.data_dir)
    runtime = build_runtime(
        settings,
        provider,
        repositories=catalog,
        worktree_manager=manager,
        container_executor_factory=executor_factory,
    )
    assert runtime.repositories is catalog
    assert runtime.engine.worktree_manager is manager
    return runtime.db, runtime.engine, manager


def create_run(db: Database, run_id: str) -> None:
    db.create_run(
        run_id,
        "Add a multiply(left, right) function.",
        ["pytest passes"],
        "fixture",
        "demo_simulated",
    )


def test_pinned_worktree_uses_container_path_and_cleans_on_completion(
    tmp_path: Path,
) -> None:
    source, commit = committed_repository(tmp_path)
    committed_source = (source / "calculator.py").read_text(encoding="utf-8")
    (source / "calculator.py").write_text("UNCOMMITTED = True\n", encoding="utf-8")
    provider = CapturingDemoProvider()
    fake_executor = FakeContainerExecutor()
    db, engine, manager = build_engine(
        tmp_path, source, commit, provider, lambda _: fake_executor
    )
    run_id = "run-completed"
    create_run(db, run_id)

    engine.create_and_plan(run_id)
    workspace = manager.path(run_id)
    assert git(workspace, "rev-parse", "HEAD") == commit
    engine.approve_sync(run_id, ApprovalCheckpoint.PLAN, "plan approved")
    engine.approve_sync(run_id, ApprovalCheckpoint.DIFF, "diff approved")

    assert provider.developer_paths == [workspace]
    assert provider.developer_sources == [committed_source]
    assert fake_executor.paths == [workspace]
    assert fake_executor.commands == [["pytest", "-q"]]
    assert db.get_run(run_id)["status"] == "completed"
    assert not workspace.exists()
    assert (source / "calculator.py").read_text(encoding="utf-8") == "UNCOMMITTED = True\n"
    assert git(source, "rev-parse", "HEAD") == commit
    event_types = [event["event_type"] for event in db.detail_parts(run_id)[1]]
    assert "workspace.ready" in event_types
    assert "workspace.cleaned" in event_types


def test_rejected_worktree_is_cleaned_after_durable_decision(tmp_path: Path) -> None:
    source, commit = committed_repository(tmp_path)
    db, engine, manager = build_engine(
        tmp_path, source, commit, DemoProvider(), lambda _: FakeContainerExecutor()
    )
    run_id = "run-rejected"
    create_run(db, run_id)
    engine.create_and_plan(run_id)
    workspace = manager.path(run_id)

    db.reject_run_checkpoint(run_id, "plan", "not required")
    assert engine.cleanup_workspace(run_id, reason="rejected") is True

    assert db.get_run(run_id)["status"] == "rejected"
    assert not workspace.exists()
    event_types = [event["event_type"] for event in db.detail_parts(run_id)[1]]
    assert event_types[-1] == "workspace.cleaned"


def test_container_unavailable_fails_closed_and_preserves_retry_workspace(
    tmp_path: Path,
) -> None:
    source, commit = committed_repository(tmp_path)

    class UnavailableContainer:
        def run(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            raise ContainerUnavailableError("Docker is unavailable")

    db, engine, manager = build_engine(
        tmp_path, source, commit, DemoProvider(), lambda _: UnavailableContainer()
    )
    engine.executor.run = lambda *args, **kwargs: pytest.fail(  # type: ignore[method-assign]
        "host executor must never be used for git_worktree"
    )
    run_id = "run-no-docker"
    create_run(db, run_id)
    engine.create_and_plan(run_id)
    engine.approve_sync(run_id, ApprovalCheckpoint.PLAN, "plan approved")

    with pytest.raises(ContainerUnavailableError, match="Docker is unavailable"):
        engine.approve_sync(run_id, ApprovalCheckpoint.DIFF, "diff approved")

    assert db.get_run(run_id)["status"] == "failed"
    assert manager.path(run_id).is_dir()
    assert git(manager.path(run_id), "rev-parse", "HEAD") == commit
    assert git(source, "status", "--porcelain") == ""
