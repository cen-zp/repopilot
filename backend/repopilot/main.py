from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .api import router
from .config import Settings
from .db import Database
from .providers import ModelProvider, build_provider
from .workflow import WorkflowEngine
from .worker import BackgroundWorker


def create_app(settings: Settings | None = None, provider: ModelProvider | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    settings.prepare()
    db = Database(settings.database_path)
    db.init()
    provider = provider or build_provider(
        provider_name=settings.model_provider,
        deepseek_api_key=settings.deepseek_api_key,
        deepseek_model=settings.deepseek_model,
        deepseek_base_url=settings.deepseek_base_url,
        openai_api_key=settings.openai_api_key,
        openai_model=settings.openai_model,
    )
    engine = WorkflowEngine(db, settings, provider)
    worker = BackgroundWorker(
        db,
        engine.execute_job,
        lease_seconds=settings.worker_lease_seconds,
        poll_interval=settings.worker_poll_seconds,
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        if settings.worker_enabled:
            worker.start()
        try:
            yield
        finally:
            worker.stop()

    app = FastAPI(title="RepoPilot API", version="0.2.0", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.state.settings = settings
    app.state.db = db
    app.state.provider = provider
    app.state.engine = engine
    app.state.worker = worker
    app.include_router(router)
    return app


app = create_app()
