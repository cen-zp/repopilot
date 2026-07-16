from __future__ import annotations

import sqlite3
import time
import uuid
from collections.abc import Callable
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from repopilot.db import Database
from repopilot.main import create_app
from repopilot.providers import DemoProvider
from repopilot.worker import BackgroundWorker
from repopilot.workflow import WorkflowEngine


def wait_for_run(
    client: TestClient,
    run_id: str,
    predicate: Callable[[dict], bool],
    *,
    timeout_seconds: float = 5,
) -> dict:
    """Poll persisted state; P1 workflow execution is intentionally asynchronous."""
    deadline = time.monotonic() + timeout_seconds
    last: dict | None = None
    while time.monotonic() < deadline:
        response = client.get(f"/api/runs/{run_id}")
        assert response.status_code == 200
        last = response.json()
        if predicate(last):
            return last
        time.sleep(0.01)
    pytest.fail(f"run {run_id} did not reach the expected state; last response: {last}")


def create_run(client: TestClient) -> dict:
    response = client.post(
        "/api/runs",
        json={
            "requirement": "Add a multiply(left, right) function and cover positive and negative values.",
            "acceptance_criteria": ["pytest passes", "multiply supports negative values"],
            "repository": "sample_repo",
        },
    )
    assert response.status_code == 201
    return response.json()


def latest_artifact(run: dict, kind: str) -> dict:
    matches = [item for item in run["artifacts"] if item["kind"] == kind]
    assert matches, f"missing {kind} artifact"
    return matches[-1]["content"]


def job_count(database_path: Path, run_id: str) -> int:
    with sqlite3.connect(database_path) as conn:
        return int(conn.execute("SELECT COUNT(*) FROM workflow_jobs WHERE run_id=?", (run_id,)).fetchone()[0])


def attempt_rows(database_path: Path, run_id: str) -> list[sqlite3.Row]:
    with sqlite3.connect(database_path) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(
            "SELECT * FROM workflow_attempts WHERE run_id=? ORDER BY created_at, id",
            (run_id,),
        ).fetchall()


def assert_workspace_not_applied(sample_repo: Path, workspace: Path) -> None:
    if not workspace.exists():
        return
    for source in sample_repo.rglob("*"):
        if not source.is_file():
            continue
        relative = source.relative_to(sample_repo)
        candidate = workspace / relative
        assert candidate.exists(), f"diff generation removed baseline file before approval: {relative}"
        assert candidate.read_bytes() == source.read_bytes(), f"diff was applied before approval: {relative}"


def test_worker_reaches_plan_then_diff_gate_without_applying_workspace(settings) -> None:
    with TestClient(create_app(settings, DemoProvider())) as client:
        created = create_run(client)
        run_id = created["id"]
        planned = wait_for_run(
            client,
            run_id,
            lambda run: run["status"] == "awaiting_approval"
            and run["current_node"] == "plan_approval"
            and run["approval_checkpoint"] == "plan",
        )
        assert latest_artifact(planned, "plan")["steps"]
        assert not any(item["kind"] == "patch" for item in planned["artifacts"])

        approved = client.post(
            f"/api/runs/{run_id}/approve",
            json={"checkpoint": "plan", "note": "plan approved in P1 test"},
        )
        assert approved.status_code in {200, 202}

        diff_ready = wait_for_run(
            client,
            run_id,
            lambda run: run["status"] == "awaiting_approval"
            and run["current_node"] == "diff_approval"
            and run["approval_checkpoint"] == "diff",
        )
        assert latest_artifact(diff_ready, "patch")["diff"]
        assert not any(item["kind"] == "test_result" for item in diff_ready["artifacts"])
        assert not any(event["event_type"] == "patch.applied" for event in diff_ready["events"])
        assert_workspace_not_applied(settings.sample_repo, settings.data_dir / "runs" / run_id)


def test_diff_approval_completes_and_attempt_history_is_append_only(settings) -> None:
    with TestClient(create_app(settings, DemoProvider())) as client:
        run_id = create_run(client)["id"]
        wait_for_run(client, run_id, lambda run: run.get("approval_checkpoint") == "plan")
        assert client.post(f"/api/runs/{run_id}/approve", json={"checkpoint": "plan"}).status_code in {200, 202}
        wait_for_run(client, run_id, lambda run: run.get("approval_checkpoint") == "diff")
        assert client.post(f"/api/runs/{run_id}/approve", json={"checkpoint": "diff"}).status_code in {200, 202}

        completed = wait_for_run(client, run_id, lambda run: run["status"] == "completed")
        assert latest_artifact(completed, "test_result")["status"] == "passed"
        assert latest_artifact(completed, "review")["verdict"] == "approved"
        assert {attempt["node"] for attempt in completed["attempts"]} >= {
            "planner",
            "developer",
            "test",
            "reviewer",
            "reporter",
        }
        assert all(attempt["prompt_version"] for attempt in completed["attempts"])
        assert all(attempt["schema_version"] for attempt in completed["attempts"])

    rows = attempt_rows(settings.database_path, run_id)
    assert rows
    columns = set(rows[0].keys())
    role_column = "agent" if "agent" in columns else "node"
    assert {row[role_column] for row in rows} >= {"planner", "developer", "test", "reviewer", "reporter"}
    assert all(row["status"] in {"succeeded", "failed"} for row in rows)


def test_repeated_plan_approval_conflicts_and_enqueues_only_one_job(settings) -> None:
    with TestClient(create_app(settings, DemoProvider())) as client:
        run_id = create_run(client)["id"]
        wait_for_run(client, run_id, lambda run: run.get("approval_checkpoint") == "plan")
        before = job_count(settings.database_path, run_id)

        first = client.post(f"/api/runs/{run_id}/approve", json={"checkpoint": "plan"})
        assert first.status_code in {200, 202}
        after_first = job_count(settings.database_path, run_id)

        duplicate = client.post(f"/api/runs/{run_id}/approve", json={"checkpoint": "plan"})
        assert duplicate.status_code == 409
        assert after_first == before + 1
        assert job_count(settings.database_path, run_id) == after_first


def test_unexpired_worker_lease_cannot_be_stolen_but_expired_lease_is_reclaimed(settings) -> None:
    db = Database(settings.database_path)
    db.init()
    run_id = str(uuid.uuid4())
    db.create_run(run_id, "Add multiply and tests", [], "sample_repo", "demo_simulated")
    db.enqueue_job(run_id, "planner")

    worker_a = BackgroundWorker(db, callbacks={}, lease_seconds=30, poll_interval=0.01)
    worker_b = BackgroundWorker(db, callbacks={}, lease_seconds=30, poll_interval=0.01)
    claimed = db.claim_job(worker_a.worker_id, worker_a.lease_seconds)
    assert claimed is not None
    assert db.claim_job(worker_b.worker_id, worker_b.lease_seconds) is None

    with db.connect() as conn:
        conn.execute(
            "UPDATE workflow_jobs SET lease_expires_at=? WHERE id=?",
            ("2000-01-01T00:00:00+00:00", claimed["id"]),
        )

    reclaimed = db.claim_job(worker_b.worker_id, worker_b.lease_seconds)
    assert reclaimed is not None
    assert reclaimed["id"] == claimed["id"]
    assert reclaimed["lease_owner"] == worker_b.worker_id


def test_expired_apply_job_resumes_from_durable_diff_checkpoint(settings) -> None:
    db = Database(settings.database_path)
    db.init()
    engine = WorkflowEngine(db, settings, DemoProvider())
    worker = BackgroundWorker(db, engine.execute_job, lease_seconds=30, poll_interval=0.01)
    run_id = str(uuid.uuid4())
    db.create_run(run_id, "Add multiply and tests", [], "sample_repo", "demo_simulated")
    db.enqueue_job(run_id, "plan")
    assert worker.run_once()
    assert db.get_run(run_id)["approval_checkpoint"] == "plan"

    db.approve_run_checkpoint(run_id, "plan", "test plan approval")
    assert worker.run_once()
    assert db.get_run(run_id)["checkpoint"] == "diff_saved"
    db.approve_run_checkpoint(run_id, "diff", "test Diff approval")

    crashed_job = db.claim_job("crashed-worker", 30)
    assert crashed_job and crashed_job["action"] == "apply_diff"
    with db.connect() as conn:
        conn.execute(
            "UPDATE workflow_jobs SET lease_expires_at=? WHERE id=?",
            ("2000-01-01T00:00:00+00:00", crashed_job["id"]),
        )

    replacement = BackgroundWorker(db, engine.execute_job, lease_seconds=30, poll_interval=0.01)
    assert replacement.run_once()
    run = db.get_run(run_id)
    assert run["status"] == "completed"
    assert run["checkpoint"] == "report_saved"
    jobs = db.list_jobs(run_id)
    recovered = [job for job in jobs if job["id"] == crashed_job["id"]][0]
    assert recovered["status"] == "succeeded"
    assert recovered["recovered"] == 1
