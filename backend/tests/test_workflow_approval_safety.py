from __future__ import annotations

import json
import uuid

import pytest

from repopilot.db import Database
from repopilot.providers import DemoProvider
from repopilot.schemas import (
    ApprovalCheckpoint,
    DeveloperOutput,
    FileChange,
    ProviderResult,
)
from repopilot.security import CommandResult, SecurityError
from repopilot.workflow import WorkflowEngine, WorkflowError


def create_engine(settings, provider: DemoProvider) -> tuple[Database, WorkflowEngine, str]:
    db = Database(settings.database_path)
    db.init()
    engine = WorkflowEngine(db, settings, provider)
    run_id = str(uuid.uuid4())
    db.create_run(
        run_id,
        "Add multiply and tests",
        ["pytest passes"],
        "sample_repo",
        provider.mode,
    )
    engine.create_and_plan(run_id)
    return db, engine, run_id


class DuplicatePathProvider(DemoProvider):
    def developer(self, requirement, plan, repo):  # type: ignore[no-untyped-def]
        original = (repo / "calculator.py").read_text(encoding="utf-8")
        output = DeveloperOutput(
            summary="Return the same file twice.",
            changes=[
                FileChange(
                    path="calculator.py",
                    content=original + "\nFIRST = True\n",
                    reason="First version.",
                ),
                FileChange(
                    path="./CALCULATOR.py",
                    content=original + "\nSECOND = True\n",
                    reason="Conflicting second version.",
                ),
            ],
            suggested_test_command=["pytest", "-q"],
        )
        return ProviderResult(data=output, simulated=True, model=self.model)


def test_duplicate_change_paths_are_rejected_before_diff_persistence(settings) -> None:
    db, engine, run_id = create_engine(settings, DuplicatePathProvider())

    with pytest.raises(WorkflowError, match="duplicate change path"):
        engine.approve_sync(run_id, ApprovalCheckpoint.PLAN, "approved")

    _, _, artifacts, _ = db.detail_parts(run_id)
    assert not any(item["kind"] in {"developer_output", "patch"} for item in artifacts)
    assert db.get_run(run_id)["status"] == "failed"


def test_git_administrative_path_check_is_case_insensitive(tmp_path) -> None:
    with pytest.raises(SecurityError, match="Git administrative data"):
        WorkflowEngine._change_target(tmp_path, ".GIT/config")


def test_apply_rejects_approved_diff_that_does_not_match_reset_baseline(settings) -> None:
    db, engine, run_id = create_engine(settings, DemoProvider())
    engine.approve_sync(run_id, ApprovalCheckpoint.PLAN, "approved")
    patch = engine._latest(run_id, "patch")
    mismatched = dict(patch["content"])
    mismatched["diff"] = mismatched["diff"] + "\n# not the generated canonical diff\n"
    db.add_artifact(
        run_id,
        "patch",
        "changes.diff",
        mismatched,
        node="developer",
    )

    with pytest.raises(WorkflowError, match="does not match the canonical Diff"):
        engine.approve_sync(run_id, ApprovalCheckpoint.DIFF, "approved exact Diff")

    workspace = settings.data_dir / "runs" / run_id
    assert (workspace / "calculator.py").read_text(encoding="utf-8") == (
        settings.sample_repo / "calculator.py"
    ).read_text(encoding="utf-8")
    assert db.get_run(run_id)["status"] == "failed"


class CapturingTestEvidenceProvider(DemoProvider):
    def __init__(self) -> None:
        self.reviewer_evidence: dict | None = None
        self.reporter_evidence: dict | None = None

    def reviewer(self, requirement, criteria, diff, test_result):  # type: ignore[no-untyped-def]
        self.reviewer_evidence = test_result
        return super().reviewer(requirement, criteria, diff, test_result)

    def reporter(self, requirement, diff, test_result, review):  # type: ignore[no-untyped-def]
        self.reporter_evidence = test_result
        return super().reporter(requirement, diff, test_result, review)


def test_raw_pytest_output_stays_local_and_is_not_sent_to_models(settings) -> None:
    provider = CapturingTestEvidenceProvider()
    db, engine, run_id = create_engine(settings, provider)
    raw_output = "API_KEY=local-only-secret\nTOKEN: another-local-secret\n"
    engine.executor.run = lambda *args, **kwargs: CommandResult(  # type: ignore[method-assign]
        command=["pytest", "-q"],
        exit_code=0,
        stdout=raw_output,
        stderr="",
        duration_ms=3,
        timed_out=False,
    )

    engine.approve_sync(run_id, ApprovalCheckpoint.PLAN, "approved")
    engine.approve_sync(run_id, ApprovalCheckpoint.DIFF, "approved")

    local_test_result = engine._latest(run_id, "test_result")["content"]
    assert local_test_result["output"] == raw_output
    expected_keys = {
        "command",
        "status",
        "exit_code",
        "duration_ms",
        "timed_out",
    }
    assert provider.reviewer_evidence is not None
    assert provider.reporter_evidence is not None
    assert set(provider.reviewer_evidence) == expected_keys
    assert set(provider.reporter_evidence) == expected_keys
    assert "local-only-secret" not in json.dumps(provider.reviewer_evidence)
    assert "local-only-secret" not in json.dumps(provider.reporter_evidence)
