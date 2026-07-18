from __future__ import annotations

from dataclasses import dataclass

from .config import Settings
from .db import Database
from .providers import ModelProvider, build_provider
from .repositories import RepositoryCatalog
from .worker import BackgroundWorker
from .workflow import ContainerExecutorFactory, WorkflowEngine
from .workspaces import GitWorktreeManager


@dataclass(slots=True)
class Runtime:
    """Shared dependency graph used by both the API and worker processes."""

    settings: Settings
    db: Database
    provider: ModelProvider
    repositories: RepositoryCatalog
    engine: WorkflowEngine
    worker: BackgroundWorker


def build_runtime(
    settings: Settings | None = None,
    provider: ModelProvider | None = None,
    repositories: RepositoryCatalog | None = None,
    *,
    worktree_manager: GitWorktreeManager | None = None,
    container_executor_factory: ContainerExecutorFactory | None = None,
) -> Runtime:
    settings = settings or Settings.from_env()
    settings.prepare()
    db = Database(settings.database_path)
    db.init()
    repositories = repositories or RepositoryCatalog.from_admin_file(
        settings.sample_repo, settings.repositories_file
    )
    provider = provider or build_provider(
        provider_name=settings.model_provider,
        deepseek_api_key=settings.deepseek_api_key,
        deepseek_model=settings.deepseek_model,
        deepseek_base_url=settings.deepseek_base_url,
        openai_api_key=settings.openai_api_key,
        openai_model=settings.openai_model,
    )
    engine = WorkflowEngine(
        db,
        settings,
        provider,
        repositories,
        worktree_manager=worktree_manager,
        container_executor_factory=container_executor_factory,
    )
    worker = BackgroundWorker(
        db,
        engine.execute_job,
        lease_seconds=settings.worker_lease_seconds,
        poll_interval=settings.worker_poll_seconds,
    )
    return Runtime(
        settings=settings,
        db=db,
        provider=provider,
        repositories=repositories,
        engine=engine,
        worker=worker,
    )
