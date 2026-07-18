#!/usr/bin/env python3
"""Run the real trusted-worktree and Docker workflow without paid providers.

The smoke fixture is created in a temporary directory. It deliberately leaves
the source checkout dirty with a Python syntax error after committing the clean
baseline. A successful run therefore proves that RepoPilot tested the pinned
commit in its managed worktree rather than the source checkout.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from repopilot.config import Settings
from repopilot.container_runner import DockerContainerExecutor, is_pinned_container_image
from repopilot.providers import DemoProvider
from repopilot.repositories import RepositoryCatalog, RepositorySpec
from repopilot.runtime import Runtime, build_runtime


IMAGE_ENV = "REPOPILOT_RUNNER_IMAGE"
DOCKER_PATH_ENV = "REPOPILOT_DOCKER_PATH"


class SmokeFailure(RuntimeError):
    """A smoke invariant was not satisfied."""


def require(condition: bool, message: str) -> None:
    if not condition:
        raise SmokeFailure(message)


def git(repository: Path, *arguments: str) -> str:
    completed = subprocess.run(
        ["git", "-C", str(repository), *arguments],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
        check=False,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        raise SmokeFailure(f"git {' '.join(arguments)} failed: {detail[:500]}")
    return completed.stdout.rstrip("\r\n")


def create_source_repository(root: Path) -> tuple[Path, str, str]:
    source = root / "source"
    source.mkdir()
    committed_source = (
        "def add(left: float, right: float) -> float:\n"
        "    return left + right\n"
    )
    (source / "calculator.py").write_text(committed_source, encoding="utf-8")
    (source / "test_calculator.py").write_text(
        "from calculator import add\n\n\n"
        "def test_add() -> None:\n"
        "    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    git(source, "init", "-q")
    git(source, "add", ".")
    git(
        source,
        "-c",
        "user.name=RepoPilot Smoke",
        "-c",
        "user.email=repopilot-smoke@example.invalid",
        "commit",
        "-qm",
        "pinned smoke fixture",
    )
    pinned_commit = git(source, "rev-parse", "HEAD")

    # This would make pytest collection fail if the workflow copied the dirty
    # source checkout instead of creating a worktree at the pinned commit.
    (source / "calculator.py").write_text(
        committed_source + "\nthis is deliberately invalid python\n",
        encoding="utf-8",
    )
    return source, pinned_commit, committed_source


def working_tree_snapshot(source: Path) -> dict[str, bytes]:
    snapshot: dict[str, bytes] = {}
    for candidate in sorted(source.rglob("*")):
        relative = candidate.relative_to(source)
        if relative.parts and relative.parts[0] == ".git":
            continue
        if candidate.is_symlink():
            raise SmokeFailure("source fixture unexpectedly contains a symlink")
        if candidate.is_file():
            snapshot[relative.as_posix()] = candidate.read_bytes()
    return snapshot


def process_one_job(runtime: Runtime, run_id: str, expected_action: str) -> None:
    require(runtime.worker.run_once(), f"no queued {expected_action} job was claimed")
    jobs = runtime.db.list_jobs(run_id)
    latest = jobs[-1]
    require(latest["action"] == expected_action, f"expected {expected_action} job")
    if latest["status"] != "succeeded":
        run = runtime.db.get_run(latest["run_id"])
        detail = latest.get("error") or (run or {}).get("error") or "unknown error"
        raise SmokeFailure(f"{expected_action} job did not succeed: {detail}")


def latest_artifact(runtime: Runtime, run_id: str, kind: str) -> dict:
    _, _, artifacts, _ = runtime.db.detail_parts(run_id)
    matches = [artifact for artifact in artifacts if artifact["kind"] == kind]
    if not matches:
        raise SmokeFailure(f"missing {kind} artifact")
    return matches[-1]


def run_smoke(image: str, docker_path: Path | None = None) -> dict[str, object]:
    if not is_pinned_container_image(image):
        raise SmokeFailure("runner image must be an immutable sha256 image ID or digest")

    with tempfile.TemporaryDirectory(prefix="repopilot-worktree-smoke-") as temp:
        root = Path(temp)
        source, pinned_commit, committed_source = create_source_repository(root)
        source_head_before = git(source, "rev-parse", "HEAD")
        source_status_before = git(
            source, "status", "--porcelain=v1", "--untracked-files=all"
        )
        source_content_before = working_tree_snapshot(source)
        require(
            source_status_before == " M calculator.py",
            f"dirty source guard is missing: {source_status_before!r}",
        )

        settings = Settings(
            backend_dir=BACKEND_DIR,
            sample_repo=source,
            data_dir=root / "data",
            database_path=root / "data" / "smoke.db",
            agent_timeout_seconds=10,
            test_timeout_seconds=30,
            max_iterations=1,
            max_output_chars=30_000,
            worker_enabled=False,
            worker_lease_seconds=60,
        )
        repository = RepositorySpec(
            repository_id="smoke_fixture",
            source_root=source,
            workspace_backend="git_worktree",
            allowed_test_commands=frozenset({("pytest", "-q")}),
            trusted=True,
            pinned_commit=pinned_commit,
            container_image=image,
        )
        provider = DemoProvider()
        runtime = build_runtime(
            settings,
            provider,
            repositories=RepositoryCatalog([repository]),
            container_executor_factory=lambda registration: DockerContainerExecutor(
                image=registration.container_image or "",
                timeout_seconds=settings.test_timeout_seconds,
                max_output_chars=settings.max_output_chars,
                docker_path=docker_path,
            ),
        )
        run_id = f"smoke-{uuid.uuid4().hex}"
        runtime.db.create_run(
            run_id,
            "Add a multiply(left, right) function and test positive and negative values.",
            ["pytest passes", "multiply supports negative values"],
            repository.repository_id,
            provider.mode,
        )
        runtime.db.enqueue_job(run_id, "plan", trigger="smoke")

        process_one_job(runtime, run_id, "plan")
        run = runtime.db.get_run(run_id)
        require(run is not None, "smoke run disappeared")
        require(run["approval_checkpoint"] == "plan", "plan approval gate was not reached")
        workspace = runtime.engine.worktree_manager.path(run_id)
        require(workspace.is_dir(), "pinned worktree was not created")
        require(git(workspace, "rev-parse", "HEAD") == pinned_commit, "worktree commit drifted")
        require(
            (workspace / "calculator.py").read_text(encoding="utf-8")
            == committed_source,
            "worktree used dirty source content instead of the pinned commit",
        )

        runtime.db.approve_run_checkpoint(
            run_id, "plan", "smoke: approve the recorded plan artifact"
        )
        process_one_job(runtime, run_id, "generate_diff")
        run = runtime.db.get_run(run_id)
        require(run is not None and run["approval_checkpoint"] == "diff", "Diff approval gate was not reached")
        require(
            (workspace / "calculator.py").read_text(encoding="utf-8")
            == committed_source,
            "candidate Diff was applied before Diff approval",
        )
        patch = latest_artifact(runtime, run_id, "patch")
        require("def multiply(" in patch["content"]["diff"], "candidate Diff lacks multiply")

        runtime.db.approve_run_checkpoint(
            run_id, "diff", "smoke: approve the exact recorded Diff artifact"
        )
        process_one_job(runtime, run_id, "apply_diff")

        run = runtime.db.get_run(run_id)
        require(run is not None and run["status"] == "completed", "workflow did not complete")
        test_result = latest_artifact(runtime, run_id, "test_result")["content"]
        require(test_result["status"] == "passed", "containerized pytest did not pass")
        require(test_result["exit_code"] == 0, "containerized pytest exit code was not zero")
        require("passed" in test_result["output"], "pytest evidence does not show a passing run")

        approvals = runtime.db.list_approvals(run_id)
        require(
            [approval["checkpoint"] for approval in approvals] == ["plan", "diff"],
            "expected exactly the plan and Diff approvals",
        )
        for approval in approvals:
            artifact = runtime.db.get_artifact(int(approval["artifact_id"]))
            require(artifact is not None, "approved artifact is missing")
            require(
                approval["artifact_sha256"] == artifact["content_sha256"],
                f"{approval['checkpoint']} approval hash does not match its artifact",
            )

        require(not workspace.exists(), "completed worktree was not cleaned")
        require(git(source, "rev-parse", "HEAD") == source_head_before, "source HEAD changed")
        require(
            git(source, "status", "--porcelain=v1", "--untracked-files=all")
            == source_status_before,
            "source Git status changed",
        )
        require(
            working_tree_snapshot(source) == source_content_before,
            "source working-tree content changed",
        )

        _, events, _, stats = runtime.db.detail_parts(run_id)
        event_types = [event["event_type"] for event in events]
        for expected in ("workspace.ready", "patch.applied", "workspace.cleaned", "run.completed"):
            require(expected in event_types, f"missing audit event: {expected}")
        require(stats["model_calls"] == 4, "unexpected number of DemoProvider calls")
        require(stats["simulated_calls"] == 4, "a non-simulated provider was invoked")
        require(stats["input_tokens"] == 0 and stats["output_tokens"] == 0, "DemoProvider recorded token usage")

        return {
            "status": run["status"],
            "run_id": run_id,
            "runner_image": image,
            "pinned_commit": pinned_commit,
            "approvals": [approval["checkpoint"] for approval in approvals],
            "pytest": {
                "status": test_result["status"],
                "exit_code": test_result["exit_code"],
                "duration_ms": test_result["duration_ms"],
            },
            "source_preserved": True,
            "worktree_cleaned": True,
            "simulated_model_calls": stats["simulated_calls"],
            "paid_model_calls": 0,
        }


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Smoke the real Docker + pinned Git worktree workflow."
    )
    parser.add_argument(
        "--image",
        default=os.environ.get(IMAGE_ENV),
        help=f"immutable runner image ID/digest (or set {IMAGE_ENV})",
    )
    parser.add_argument(
        "--docker-path",
        type=Path,
        default=(Path(value) if (value := os.environ.get(DOCKER_PATH_ENV)) else None),
        help=f"explicit Docker CLI path (or set {DOCKER_PATH_ENV})",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    if not args.image:
        print(f"smoke failed: pass --image or set {IMAGE_ENV}", file=sys.stderr)
        return 2
    try:
        result = run_smoke(args.image, args.docker_path)
    except Exception as exc:
        print(f"smoke failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
