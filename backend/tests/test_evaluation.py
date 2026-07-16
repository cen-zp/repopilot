from fastapi.testclient import TestClient


def test_fixed_evaluation_records_measured_report(client: TestClient) -> None:
    response = client.post("/api/evaluations")
    assert response.status_code == 201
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
