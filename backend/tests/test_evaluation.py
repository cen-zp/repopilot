from contextlib import contextmanager

from fastapi.testclient import TestClient

from repopilot.main import create_app
from repopilot.providers import DemoProvider


def test_fixed_evaluation_records_measured_report(
    client: TestClient, monkeypatch
) -> None:
    engine = client.app.state.engine
    original_guard = engine.serialized_execution
    guard_entries = 0

    @contextmanager
    def observed_guard():
        nonlocal guard_entries
        guard_entries += 1
        with original_guard():
            yield

    monkeypatch.setattr(engine, "serialized_execution", observed_guard)
    response = client.post("/api/evaluations")
    assert response.status_code == 201
    assert guard_entries == 1
    report = response.json()
    assert report["simulated"] is True
    assert report["task_count"] == 10
    assert report["workflow_success_rate"] == 1.0
    assert report["reviewer_defect_detection_rate"] == 1.0
    assert report["total_model_calls"] > 0
    assert report["total_input_tokens"] == 0
    defect = [task for task in report["tasks"] if task["preset_defect_expected"]][0]
    assert defect["preset_defect_detected"] is True
    assert client.get(f"/api/evaluations/{report['id']}").json()["id"] == report["id"]
    assert client.get("/api/evaluations").json()[0]["id"] == report["id"]


def test_real_provider_evaluation_requires_explicit_paid_gate(settings) -> None:
    class RealModeDemo(DemoProvider):
        mode = "deepseek"

    with TestClient(create_app(settings, RealModeDemo())) as test_client:
        blocked = test_client.post("/api/evaluations")
        assert blocked.status_code == 403
        assert "ALLOW_PAID_EVALUATIONS" in blocked.json()["detail"]

    settings.paid_evaluations_enabled = True
    with TestClient(create_app(settings, RealModeDemo())) as test_client:
        assert test_client.post("/api/evaluations").status_code == 201
