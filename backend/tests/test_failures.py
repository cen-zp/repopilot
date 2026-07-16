from __future__ import annotations

import time

from fastapi.testclient import TestClient

from repopilot.main import create_app
from repopilot.providers import DemoProvider
from repopilot.schemas import ProviderResult


class InvalidDeveloperProvider(DemoProvider):
    def developer(self, requirement, plan, repo):
        return ProviderResult(
            data={"summary": "unsafe", "changes": [{"path": "../escape.py", "content": "x=1", "reason": "bad"}], "suggested_test_command": ["pytest", "-q"]},
            simulated=True,
            model=self.model,
        )


class InvalidPlannerProvider(DemoProvider):
    def planner(self, requirement, criteria, repo_tree):
        return ProviderResult(data={"summary": "missing steps"}, simulated=True, model=self.model)


class SlowPlannerProvider(DemoProvider):
    def planner(self, requirement, criteria, repo_tree):
        time.sleep(0.1)
        return super().planner(requirement, criteria, repo_tree)


def create(client: TestClient) -> dict:
    created = client.post("/api/runs", json={"requirement": "Add multiply and tests", "repository": "sample_repo"}).json()
    return wait_for(client, created["id"], lambda run: run.get("approval_checkpoint") == "plan" or run["status"] == "failed")


def wait_for(client: TestClient, run_id: str, predicate, timeout: float = 4) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        run = client.get(f"/api/runs/{run_id}").json()
        if predicate(run):
            return run
        time.sleep(0.02)
    raise AssertionError("run did not reach expected state")


def test_invalid_structured_output_fails_and_can_retry_from_developer(settings) -> None:
    app = create_app(settings, InvalidDeveloperProvider())
    with TestClient(app) as client:
        created = create(client)
        client.post(f"/api/runs/{created['id']}/approve", json={"checkpoint": "plan"})
        failed = wait_for(client, created["id"], lambda run: run["status"] == "failed")
        assert failed["status"] == "failed"
        assert failed["failed_node"] == "developer"
        assert "invalid output" in failed["error"]
        app.state.provider = DemoProvider()
        app.state.engine.provider = app.state.provider
        client.post(f"/api/runs/{created['id']}/retry", json={"from_node": "developer"})
        diff = wait_for(client, created["id"], lambda run: run.get("approval_checkpoint") == "diff")
        client.post(f"/api/runs/{created['id']}/approve", json={"checkpoint": "diff"})
        retried = wait_for(client, created["id"], lambda run: run["status"] == "completed")
        assert retried["status"] == "completed"
        developer = [agent for agent in retried["agents"] if agent["name"] == "developer"][0]
        assert developer["attempt"] == 2


def test_invalid_planner_output_is_recorded(settings) -> None:
    with TestClient(create_app(settings, InvalidPlannerProvider())) as client:
        failed = create(client)
    assert failed["status"] == "failed"
    assert failed["failed_node"] == "planner"
    assert failed["stats"]["model_calls"] == 1


def test_provider_timeout_is_bounded_and_recorded(settings) -> None:
    settings.agent_timeout_seconds = 0.01
    with TestClient(create_app(settings, SlowPlannerProvider())) as client:
        failed = create(client)
    assert failed["status"] == "failed"
    assert "timed out" in failed["error"]
    assert failed["stats"]["model_calls"] == 1
