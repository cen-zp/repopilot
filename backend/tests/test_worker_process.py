from __future__ import annotations

import os
import signal
import subprocess
import sys
import time

import pytest
from fastapi.testclient import TestClient

from repopilot.main import create_app
from repopilot.providers import DemoProvider


@pytest.mark.parametrize("shutdown_signal", [signal.SIGINT, signal.SIGTERM])
def test_standalone_worker_consumes_shared_queue_and_stops_cleanly(settings, shutdown_signal: int) -> None:
    settings.worker_enabled = False

    env = os.environ.copy()
    env.update(
        {
            "MODEL_PROVIDER": "demo",
            "REPOPILOT_DATA_DIR": str(settings.data_dir),
            "REPOPILOT_DB_PATH": str(settings.database_path),
            # This flag belongs to API lifespan wiring. A dedicated worker must
            # still run so the documented two-process deployment is possible.
            "WORKER_ENABLED": "false",
            "WORKER_POLL_SECONDS": "0.01",
            "WORKER_LEASE_SECONDS": "2",
        }
    )
    with TestClient(create_app(settings, DemoProvider())) as client:
        created = client.post(
            "/api/runs",
            json={
                "requirement": "Add a multiply(left, right) function and cover positive and negative values.",
                "acceptance_criteria": ["pytest passes", "multiply supports negative values"],
                "repository": "sample_repo",
            },
        )
        assert created.status_code == 201
        run_id = created.json()["id"]
        assert created.json()["execution"]["state"] == "queued"

        process = subprocess.Popen(
            [sys.executable, "-m", "repopilot.worker_process"],
            cwd=settings.backend_dir,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                run = client.get(f"/api/runs/{run_id}").json()
                if run["approval_checkpoint"] == "plan" and run["execution"]["state"] == "idle":
                    break
                if process.poll() is not None:
                    stdout, stderr = process.communicate()
                    raise AssertionError(
                        f"worker exited early ({process.returncode})\nstdout:\n{stdout}\nstderr:\n{stderr}"
                    )
                time.sleep(0.02)
            else:
                raise AssertionError("standalone worker did not consume the API's queued plan job")

            process.send_signal(shutdown_signal)
            assert process.wait(timeout=5) == 0
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
