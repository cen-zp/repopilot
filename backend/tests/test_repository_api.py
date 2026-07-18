from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from repopilot.main import create_app
from repopilot.providers import DemoProvider


IMAGE = "registry.example/repopilot-pytest@sha256:" + "a" * 64


def _admin_client(settings, tmp_path: Path) -> tuple[TestClient, Path]:
    source = tmp_path / "admin-source"
    source.mkdir()
    admin_file = tmp_path / "repositories.json"
    admin_file.write_text(
        json.dumps(
            [
                {
                    "id": "admin_repo",
                    "source_path": str(source),
                    "workspace_backend": "git_worktree",
                    "trusted": True,
                    "pinned_commit": "b" * 40,
                    "container_image": IMAGE,
                    "test_argv": ["pytest", "-q"],
                }
            ]
        ),
        encoding="utf-8",
    )
    settings.repositories_file = admin_file
    return TestClient(create_app(settings, DemoProvider())), source


def test_default_catalog_exposes_only_bundled_repository(client: TestClient) -> None:
    assert client.get("/api/repositories").json() == [
        {
            "id": "sample_repo",
            "backend": "copy",
            "pinned_commit": None,
            "capabilities": ["isolated_copy"],
        }
    ]


def test_app_and_engine_share_one_catalog(settings) -> None:
    app = create_app(settings, DemoProvider())

    assert app.state.repositories is app.state.engine.repositories


def test_admin_catalog_api_hides_host_path_image_and_command(settings, tmp_path: Path) -> None:
    test_client, source = _admin_client(settings, tmp_path)
    with test_client:
        response = test_client.get("/api/repositories")

    assert response.status_code == 200
    registration = response.json()[1]
    assert registration == {
        "id": "admin_repo",
        "backend": "git_worktree",
        "pinned_commit": "b" * 40,
        "capabilities": ["pinned_worktree", "container_test"],
    }
    serialized = response.text
    assert str(source) not in serialized
    assert IMAGE not in serialized
    assert "pytest" not in serialized


def test_create_run_resolves_catalog_and_rejects_request_side_registration(
    client: TestClient,
) -> None:
    unknown = client.post(
        "/api/runs",
        json={"requirement": "Make an example change", "repository": "unknown_repo"},
    )
    assert unknown.status_code == 404

    for repository in ("../../private", "/tmp/source", "sample.repo"):
        response = client.post(
            "/api/runs",
            json={"requirement": "Make an example change", "repository": repository},
        )
        assert response.status_code == 422

    ref_like = client.post(
        "/api/runs",
        json={"requirement": "Make an example change", "repository": "main"},
    )
    assert ref_like.status_code == 404

    injected = client.post(
        "/api/runs",
        json={
            "requirement": "Make an example change",
            "repository": "sample_repo",
            "source_path": "/private/repository",
            "pinned_commit": "main",
            "test_argv": ["sh", "-c", "printenv"],
        },
    )
    assert injected.status_code == 422
    assert client.get("/api/runs").json() == []


def test_rejection_requests_workspace_cleanup_after_durable_decision(
    client: TestClient, created_run: dict, monkeypatch
) -> None:
    observed: list[tuple[str, str, str]] = []

    def cleanup(run_id: str, *, reason: str, strict: bool = False) -> bool:
        status = client.get(f"/api/runs/{run_id}").json()["status"]
        observed.append((run_id, reason, status))
        return True

    monkeypatch.setattr(client.app.state.engine, "cleanup_workspace", cleanup)
    response = client.post(
        f"/api/runs/{created_run['id']}/reject",
        json={"checkpoint": "plan", "note": "not required"},
    )

    assert response.status_code == 200
    assert observed == [(created_run["id"], "rejected", "rejected")]
