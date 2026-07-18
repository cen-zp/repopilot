from __future__ import annotations

import threading
import time
from datetime import UTC, datetime, timedelta

import pytest

from repopilot.db import Database, LeaseLostError


def test_stale_lease_atomically_blocks_workflow_database_mutations(settings) -> None:
    db = Database(settings.database_path)
    db.init()
    run_id = "fenced-run"
    db.create_run(run_id, "A bounded test requirement", [], "sample_repo", "demo")
    db.enqueue_job(run_id, "plan")
    original = db.claim_job("old-worker", 30)
    assert original is not None
    stale_lease = (
        int(original["id"]),
        str(original["lease_owner"]),
        str(original["lease_token"]),
    )

    with db.connect() as conn:
        expired = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
        conn.execute(
            "UPDATE workflow_jobs SET lease_expires_at=? WHERE id=?",
            (expired, original["id"]),
        )
    assert db.recover_expired_jobs() == 1
    replacement = db.claim_job("replacement-worker", 30)
    assert replacement is not None

    operations = [
        lambda: db.update_run(run_id, checkpoint="stale"),
        lambda: db.update_agent(run_id, "planner", status="failed"),
        lambda: db.add_event(run_id, "stale.event", None, "must not persist"),
        lambda: db.add_artifact(run_id, "stale", "stale.json", {"bad": True}),
        lambda: db.add_model_call(
            run_id, "planner", "demo", True, 0, 0, 1, True
        ),
        lambda: db.enqueue_job(run_id, "plan", trigger="stale"),
        lambda: db.start_attempt(run_id, "planner", trigger="stale"),
        lambda: db.complete_attempt(str(original["attempt_id"]), "stale"),
        lambda: db.fail_attempt(str(original["attempt_id"]), "stale"),
    ]
    with db.lease_fence(stale_lease):
        for operation in operations:
            with pytest.raises(LeaseLostError):
                operation()

    run = db.get_run(run_id)
    assert run is not None
    assert run["checkpoint"] == "none"
    agents, events, artifacts, stats = db.detail_parts(run_id)
    assert next(item for item in agents if item["name"] == "planner")["status"] == "pending"
    assert not any(item["event_type"] == "stale.event" for item in events)
    assert not any(item["kind"] == "stale" for item in artifacts)
    assert stats["model_calls"] == 0
    assert len(db.list_jobs(run_id)) == 1


def test_valid_lease_cannot_mutate_another_run(settings) -> None:
    db = Database(settings.database_path)
    db.init()
    db.create_run("run-a", "A bounded requirement", [], "sample_repo", "demo")
    db.create_run("run-b", "Another bounded requirement", [], "sample_repo", "demo")
    job = db.enqueue_job("run-a", "plan")
    claimed = db.claim_job("worker-a", 30)
    assert claimed is not None
    assert claimed["id"] == job["id"]
    run_b_attempt = db.enqueue_job("run-b", "plan")["attempt_id"]
    lease = (
        int(claimed["id"]),
        str(claimed["lease_owner"]),
        str(claimed["lease_token"]),
    )

    with db.lease_fence(lease):
        with pytest.raises(LeaseLostError):
            db.update_run("run-b", checkpoint="cross-run")
        with pytest.raises(LeaseLostError):
            db.complete_attempt(run_b_attempt, "cross-run")

    run_b = db.get_run("run-b")
    assert run_b is not None
    assert run_b["checkpoint"] == "none"
    attempt = next(
        item for item in db.list_attempts("run-b") if item["id"] == run_b_attempt
    )
    assert attempt["status"] == "queued"


def test_fenced_mutation_holds_writer_lock_across_lease_check(
    settings, monkeypatch
) -> None:
    db = Database(settings.database_path)
    db.init()
    run_id = "atomic-run"
    db.create_run(run_id, "A bounded requirement", [], "sample_repo", "demo")
    db.enqueue_job(run_id, "plan")
    claimed = db.claim_job("old-worker", 0.2)
    assert claimed is not None
    lease = (
        int(claimed["id"]),
        str(claimed["lease_owner"]),
        str(claimed["lease_token"]),
    )

    checked = threading.Event()
    release = threading.Event()
    mutation_done = threading.Event()
    replacement_done = threading.Event()
    original_assert = db._assert_job_lease_in_conn

    def pause_after_successful_check(*args, **kwargs):
        original_assert(*args, **kwargs)
        checked.set()
        assert release.wait(timeout=3)

    monkeypatch.setattr(db, "_assert_job_lease_in_conn", pause_after_successful_check)

    def mutate() -> None:
        with db.lease_fence(lease):
            db.update_run(run_id, checkpoint="linearized")
        mutation_done.set()

    replacement: list[dict | None] = []

    def reclaim() -> None:
        replacement.append(db.claim_job("replacement-worker", 30))
        replacement_done.set()

    mutation_thread = threading.Thread(target=mutate)
    mutation_thread.start()
    assert checked.wait(timeout=2)
    time.sleep(0.25)
    replacement_thread = threading.Thread(target=reclaim)
    replacement_thread.start()
    assert not replacement_done.wait(timeout=0.1)

    release.set()
    mutation_thread.join(timeout=3)
    replacement_thread.join(timeout=3)
    assert mutation_done.is_set()
    assert replacement_done.is_set()
    assert replacement and replacement[0] is not None
    run = db.get_run(run_id)
    assert run is not None
    assert run["checkpoint"] == "linearized"
