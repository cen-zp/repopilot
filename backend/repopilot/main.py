from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .api import router
from .config import Settings
from .providers import ModelProvider
from .runtime import build_runtime


def create_app(settings: Settings | None = None, provider: ModelProvider | None = None) -> FastAPI:
    runtime = build_runtime(settings, provider)
    settings = runtime.settings
    db = runtime.db
    provider = runtime.provider
    engine = runtime.engine
    worker = runtime.worker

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
    app.state.repositories = runtime.repositories
    app.state.engine = engine
    app.state.worker = worker
    app.include_router(router)
    return app


app = create_app()
