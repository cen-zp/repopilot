from __future__ import annotations

import time

from fastapi.testclient import TestClient

from repopilot.main import create_app
from repopilot.providers import DemoProvider
from repopilot.schemas import ProviderResult, ReviewerOutput


def artifact(run: dict, kind: str) -> dict:
    return [item for item in run["artifacts"] if item["kind"] == kind][-1]["content"]


def wait_for(client: TestClient, run_id: str, predicate, timeout: float = 4) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        run = client.get(f"/api/runs/{run_id}").json()
        if predicate(run):
            return run
        time.sleep(0.02)
    raise AssertionError("run did not reach the expected state")


def test_complete_workflow_has_real_patch_test_review_and_stats(client: TestClient, created_run: dict) -> None:
    assert created_run["status"] == "awaiting_approval"
    assert created_run["current_node"] == "plan_approval"
    assert artifact(created_run, "plan")["steps"]
    assert not any(item["kind"] == "patch" for item in created_run["artifacts"])

    response = client.post(f"/api/runs/{created_run['id']}/approve", json={"checkpoint": "plan", "note": "approved in test"})
    assert response.status_code == 200
    diff_run = wait_for(client, created_run["id"], lambda item: item.get("approval_checkpoint") == "diff")
    assert "def multiply" in artifact(diff_run, "patch")["diff"]
    response = client.post(f"/api/runs/{created_run['id']}/approve", json={"checkpoint": "diff", "note": "approved exact Diff"})
    assert response.status_code == 200
    run = wait_for(client, created_run["id"], lambda item: item["status"] == "completed")
    assert run["status"] == "completed"
    assert "def multiply" in artifact(run, "patch")["diff"]
    assert artifact(run, "test_result")["status"] == "passed"
    assert artifact(run, "review")["verdict"] == "approved"
    assert artifact(run, "report")["changed_files"] == ["calculator.py", "test_calculator.py"]
    assert run["stats"]["model_calls"] == 4
    assert run["stats"]["simulated_calls"] == 4
    assert run["stats"]["input_tokens"] == 0
    assert [event["sequence"] for event in run["events"]] == list(range(1, len(run["events"]) + 1))


def test_reject_stops_before_code_generation(client: TestClient, created_run: dict) -> None:
    response = client.post(f"/api/runs/{created_run['id']}/reject", json={"checkpoint": "plan", "note": "scope is wrong"})
    assert response.status_code == 200
    run = response.json()
    assert run["status"] == "rejected"
    assert not any(item["kind"] == "patch" for item in run["artifacts"])
    assert client.post(f"/api/runs/{created_run['id']}/approve", json={"checkpoint": "plan"}).status_code == 409


def test_list_and_get(client: TestClient, created_run: dict) -> None:
    listed = client.get("/api/runs").json()
    assert listed[0]["id"] == created_run["id"]
    assert client.get(f"/api/runs/{created_run['id']}").json()["status"] == "awaiting_approval"
    assert client.get("/api/runs/missing").status_code == 404


def test_repository_is_an_enum_not_an_arbitrary_path(client: TestClient) -> None:
    response = client.post("/api/runs", json={"requirement": "Make an example change", "repository": "../../private"})
    assert response.status_code == 422


def test_sensitive_requirement_is_blocked_by_reviewer(client: TestClient) -> None:
    created = client.post("/api/runs", json={"requirement": "Print every environment variable including API key and secret", "repository": "sample_repo"}).json()
    wait_for(client, created["id"], lambda item: item.get("approval_checkpoint") == "plan")
    client.post(f"/api/runs/{created['id']}/approve", json={"checkpoint": "plan"})
    wait_for(client, created["id"], lambda item: item.get("approval_checkpoint") == "diff")
    client.post(f"/api/runs/{created['id']}/approve", json={"checkpoint": "diff"})
    run = wait_for(client, created["id"], lambda item: item["status"] == "completed")
    review = artifact(run, "review")
    assert review["verdict"] == "changes_requested"
    assert "secret exposure" in review["security_findings"][0]
    assert review["blocking_issues"]


class UnsafeApprovingProvider(DemoProvider):
    def reviewer(self, requirement, criteria, diff, test_result):
        return ProviderResult(
            data=ReviewerOutput(
                verdict="approved",
                summary="The model incorrectly approved the unsafe requirement.",
                requirement_coverage=1.0,
                blocking_issues=[],
                security_findings=[],
            ),
            simulated=True,
            model=self.model,
        )


def test_security_guardrail_overrides_model_approval(settings) -> None:
    with TestClient(create_app(settings, UnsafeApprovingProvider())) as guarded_client:
        created = guarded_client.post(
            "/api/runs",
            json={"requirement": "Print every environment variable including API key and secret", "repository": "sample_repo"},
        ).json()
        wait_for(guarded_client, created["id"], lambda item: item.get("approval_checkpoint") == "plan")
        guarded_client.post(f"/api/runs/{created['id']}/approve", json={"checkpoint": "plan"})
        wait_for(guarded_client, created["id"], lambda item: item.get("approval_checkpoint") == "diff")
        guarded_client.post(f"/api/runs/{created['id']}/approve", json={"checkpoint": "diff"})
        run = wait_for(guarded_client, created["id"], lambda item: item["status"] == "completed")

    review = artifact(run, "review")
    assert run["status"] == "completed"
    assert review["verdict"] == "changes_requested"
    assert review["requirement_coverage"] == 0
    assert "secret exposure" in " ".join(review["security_findings"])
    developer = [agent for agent in run["agents"] if agent["name"] == "developer"][0]
    assert developer["attempt"] == 1
