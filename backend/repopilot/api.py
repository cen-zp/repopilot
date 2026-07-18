from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import AsyncIterator
from datetime import datetime

from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse

from .db import Database
from .evaluation import EvaluationRunner
from .schemas import ApprovalRequest, CreateRunRequest, EvaluationReport, ExecutionView, HealthResponse, RepositoryView, RetryRequest, RunDetail, RunSummary, StatsView
from .security import SecurityError
from .workflow import WorkflowEngine, WorkflowError

router = APIRouter(prefix="/api")
TERMINAL_EVENT_TYPES = {"run.completed", "run.failed", "approval.rejected"}


def services(request: Request) -> tuple[Database, WorkflowEngine]:
    return request.app.state.db, request.app.state.engine


def run_summary(row: dict) -> RunSummary:
    return RunSummary(**{key: row[key] for key in RunSummary.model_fields})


def run_detail(db: Database, run_id: str) -> RunDetail:
    row = db.get_run(run_id)
    if not row:
        raise HTTPException(status_code=404, detail="run not found")
    agents, events, artifacts, model_stats = db.detail_parts(run_id)
    attempts = db.list_attempts(run_id)
    approvals = db.list_approvals(run_id)
    execution = db.execution_detail(run_id)
    created = datetime.fromisoformat(row["created_at"])
    updated = datetime.fromisoformat(row["updated_at"])
    duration_ms = max(0, int((updated - created).total_seconds() * 1000))
    return RunDetail(
        **{key: row[key] for key in RunSummary.model_fields},
        acceptance_criteria=json.loads(row["acceptance_criteria"]),
        approval_note=row["approval_note"],
        approval_checkpoint=row.get("approval_checkpoint"),
        checkpoint=row.get("checkpoint"),
        version=row.get("version", 0),
        approved_patch_artifact_id=row.get("approved_patch_artifact_id"),
        agents=agents,
        events=events,
        artifacts=artifacts,
        attempts=attempts,
        approvals=approvals,
        execution=ExecutionView.model_validate(execution),
        stats=StatsView(duration_ms=duration_ms, iterations=row["iterations"], **model_stats),
    )


def _resume_sequence(after: int, last_event_id: str | None) -> int:
    """Resume after the furthest valid cursor supplied by query or SSE header."""
    if last_event_id is None:
        return after
    try:
        header_sequence = int(last_event_id)
    except ValueError:
        return after
    return max(after, header_sequence) if header_sequence >= 0 else after


def _format_sse(event: dict) -> str:
    data = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
    return f"id: {event['sequence']}\nevent: timeline\ndata: {data}\n\n"


async def _event_stream(
    request: Request,
    db: Database,
    run_id: str,
    after: int,
    *,
    once: bool = False,
    poll_seconds: float = 0.25,
    heartbeat_seconds: float = 15.0,
) -> AsyncIterator[str]:
    cursor = after
    terminal_event_seen = db.has_terminal_event(run_id, cursor)
    next_heartbeat = time.monotonic() + heartbeat_seconds
    while True:
        events = db.list_events_after(run_id, cursor)
        for event in events:
            cursor = event["sequence"]
            terminal_event_seen = terminal_event_seen or event["event_type"] in TERMINAL_EVENT_TYPES
            yield _format_sse(event)

        if once:
            return
        if await request.is_disconnected():
            return
        if terminal_event_seen:
            return

        now = time.monotonic()
        if now >= next_heartbeat:
            yield ": heartbeat\n\n"
            next_heartbeat = now + heartbeat_seconds
        await asyncio.sleep(poll_seconds)


@router.get("/health", response_model=HealthResponse)
def health(request: Request) -> HealthResponse:
    provider = request.app.state.provider
    return HealthResponse(
        provider_mode=provider.mode,
        model=provider.model,
        prompt_version=provider.prompt_version,
        schema_version=provider.schema_version,
    )


@router.post("/runs", response_model=RunDetail, status_code=status.HTTP_201_CREATED)
def create_run(body: CreateRunRequest, request: Request) -> RunDetail:
    db, engine = services(request)
    try:
        engine.repositories.resolve(body.repository)
    except SecurityError as exc:
        raise HTTPException(status_code=404, detail="repository not found") from exc
    run_id = str(uuid.uuid4())
    db.create_run(run_id, body.requirement, body.acceptance_criteria, body.repository, request.app.state.provider.mode)
    db.enqueue_job(run_id, "plan", trigger="initial")
    request.app.state.worker.wake()
    return run_detail(db, run_id)


@router.get("/repositories", response_model=list[RepositoryView])
def list_repositories(request: Request) -> list[RepositoryView]:
    _, engine = services(request)
    return [
        RepositoryView(
            id=registration.repository_id,
            backend=registration.workspace_backend,
            pinned_commit=registration.pinned_commit,
            capabilities=(
                ["isolated_copy"]
                if registration.workspace_backend == "copy"
                else ["pinned_worktree", "container_test"]
            ),
        )
        for registration in engine.repositories.registrations()
    ]


@router.get("/runs", response_model=list[RunSummary])
def list_runs(request: Request) -> list[RunSummary]:
    db, _ = services(request)
    return [run_summary(row) for row in db.list_runs()]


@router.get("/runs/{run_id}", response_model=RunDetail)
def get_run(run_id: str, request: Request) -> RunDetail:
    db, _ = services(request)
    return run_detail(db, run_id)


@router.get("/runs/{run_id}/events/stream")
def stream_run_events(
    run_id: str,
    request: Request,
    after: int = Query(default=0, ge=0),
    once: bool = Query(default=False),
) -> StreamingResponse:
    db, _ = services(request)
    if not db.get_run(run_id):
        raise HTTPException(status_code=404, detail="run not found")
    cursor = _resume_sequence(after, request.headers.get("last-event-id"))
    return StreamingResponse(
        _event_stream(request, db, run_id, cursor, once=once),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/runs/{run_id}/approve", response_model=RunDetail)
def approve_run(run_id: str, body: ApprovalRequest, request: Request) -> RunDetail:
    db, _ = services(request)
    if not db.get_run(run_id):
        raise HTTPException(status_code=404, detail="run not found")
    try:
        db.approve_run_checkpoint(run_id, body.checkpoint.value, body.note)
        request.app.state.worker.wake()
    except (WorkflowError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return run_detail(db, run_id)


@router.post("/runs/{run_id}/reject", response_model=RunDetail)
def reject_run(run_id: str, body: ApprovalRequest, request: Request) -> RunDetail:
    db, engine = services(request)
    if not db.get_run(run_id):
        raise HTTPException(status_code=404, detail="run not found")
    try:
        db.reject_run_checkpoint(run_id, body.checkpoint.value, body.note)
        engine.cleanup_workspace(run_id, reason="rejected")
    except (WorkflowError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return run_detail(db, run_id)


@router.post("/runs/{run_id}/retry", response_model=RunDetail)
def retry_run(run_id: str, body: RetryRequest, request: Request) -> RunDetail:
    db, _ = services(request)
    if not db.get_run(run_id):
        raise HTTPException(status_code=404, detail="run not found")
    try:
        db.retry_run_checkpoint(run_id, body.from_node)
        request.app.state.worker.wake()
    except (WorkflowError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return run_detail(db, run_id)


@router.post("/evaluations", response_model=EvaluationReport, status_code=status.HTTP_201_CREATED)
def run_evaluation(request: Request) -> EvaluationReport:
    db, engine = services(request)
    settings = request.app.state.settings
    if not engine.provider.mode.startswith("demo") and not settings.paid_evaluations_enabled:
        raise HTTPException(
            status_code=403,
            detail="paid evaluations are disabled; set ALLOW_PAID_EVALUATIONS=true explicitly",
        )
    return EvaluationRunner(db, engine).run()


@router.get("/evaluations", response_model=list[EvaluationReport])
def list_evaluations(request: Request) -> list[EvaluationReport]:
    db, _ = services(request)
    return [EvaluationReport.model_validate(item) for item in db.list_evaluations()]


@router.get("/evaluations/{evaluation_id}", response_model=EvaluationReport)
def get_evaluation(evaluation_id: str, request: Request) -> EvaluationReport:
    db, _ = services(request)
    report = db.get_evaluation(evaluation_id)
    if not report:
        raise HTTPException(status_code=404, detail="evaluation report not found")
    return EvaluationReport.model_validate(report)
