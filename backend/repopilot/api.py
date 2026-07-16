from __future__ import annotations

import json
import uuid
from datetime import datetime

from fastapi import APIRouter, HTTPException, Request, status

from .db import Database
from .evaluation import EvaluationRunner
from .schemas import ApprovalRequest, CreateRunRequest, EvaluationReport, ExecutionView, HealthResponse, RetryRequest, RunDetail, RunSummary, StatsView
from .workflow import WorkflowEngine, WorkflowError

router = APIRouter(prefix="/api")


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


@router.get("/health", response_model=HealthResponse)
def health(request: Request) -> HealthResponse:
    return HealthResponse(provider_mode=request.app.state.provider.mode)


@router.post("/runs", response_model=RunDetail, status_code=status.HTTP_201_CREATED)
def create_run(body: CreateRunRequest, request: Request) -> RunDetail:
    db, _ = services(request)
    run_id = str(uuid.uuid4())
    db.create_run(run_id, body.requirement, body.acceptance_criteria, body.repository, request.app.state.provider.mode)
    db.enqueue_job(run_id, "plan", trigger="initial")
    request.app.state.worker.wake()
    return run_detail(db, run_id)


@router.get("/runs", response_model=list[RunSummary])
def list_runs(request: Request) -> list[RunSummary]:
    db, _ = services(request)
    return [run_summary(row) for row in db.list_runs()]


@router.get("/runs/{run_id}", response_model=RunDetail)
def get_run(run_id: str, request: Request) -> RunDetail:
    db, _ = services(request)
    return run_detail(db, run_id)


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
    db, _ = services(request)
    if not db.get_run(run_id):
        raise HTTPException(status_code=404, detail="run not found")
    try:
        db.reject_run_checkpoint(run_id, body.checkpoint.value, body.note)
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
