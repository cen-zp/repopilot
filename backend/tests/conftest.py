from __future__ import annotations

import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

os.environ["MODEL_PROVIDER"] = "demo"

from repopilot.config import Settings
from repopilot.main import create_app
from repopilot.providers import DemoProvider


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    root = Path(__file__).resolve().parents[2]
    return Settings(
        backend_dir=root / "backend",
        sample_repo=root / "sample_repo",
        data_dir=tmp_path / "data",
        database_path=tmp_path / "data" / "test.db",
        agent_timeout_seconds=0.5,
        test_timeout_seconds=10,
        max_iterations=2,
        max_output_chars=30_000,
    )


@pytest.fixture
def client(settings: Settings) -> TestClient:
    with TestClient(create_app(settings, DemoProvider())) as test_client:
        yield test_client


@pytest.fixture
def created_run(client: TestClient) -> dict:
    response = client.post(
        "/api/runs",
        json={
            "requirement": "Add a multiply(left, right) function and cover positive and negative values.",
            "acceptance_criteria": ["pytest passes", "multiply supports negative values"],
            "repository": "sample_repo",
        },
    )
    assert response.status_code == 201
    run_id = response.json()["id"]
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        run = client.get(f"/api/runs/{run_id}").json()
        if run.get("approval_checkpoint") == "plan" or run["status"] == "failed":
            return run
        time.sleep(0.02)
    raise AssertionError("run did not reach the plan approval checkpoint")
