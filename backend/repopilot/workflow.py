from __future__ import annotations

import difflib
import json
import shutil
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from pathlib import Path
from typing import Any, Callable, TypeVar

from pydantic import BaseModel

from .config import Settings
from .db import Database, now_iso
from .providers import ModelProvider
from .repositories import RepositoryCatalog, RepositorySpec
from .schemas import (
    AgentName,
    AgentStatus,
    ApprovalCheckpoint,
    DeveloperOutput,
    PlanOutput,
    ReporterOutput,
    ReviewerOutput,
    RunStatus,
)
from .security import ControlledExecutor, is_secret_exposure_request, safe_resolve

T = TypeVar("T", bound=BaseModel)


class WorkflowError(RuntimeError):
    pass


class WorkflowEngine:
    def __init__(self, db: Database, settings: Settings, provider: ModelProvider):
        self.db = db
        self.settings = settings
        self.provider = provider
        self.repositories = RepositoryCatalog.bundled(settings.sample_repo)
        self.executor = ControlledExecutor(settings.test_timeout_seconds, settings.max_output_chars)
        self._active_attempt_id: str | None = None
        self._job_attempt_id: str | None = None
        self._agent_attempt_ids: dict[AgentName, str] = {}

    def execute_job(self, job: dict[str, Any]) -> None:
        """Execute one durable worker job.

        The worker is intentionally single-threaded. The attempt id is attached to
        all evidence written while the job runs so a retry never overwrites history.
        """
        previous_attempt = self._active_attempt_id
        previous_job_attempt = self._job_attempt_id
        self._active_attempt_id = job.get("attempt_id")
        self._job_attempt_id = job.get("attempt_id")
        try:
            action = job["action"]
            run_id = job["run_id"]
            if action == "plan":
                self.create_and_plan(run_id)
            elif action == "generate_diff":
                self.generate_diff(run_id)
            elif action == "apply_diff":
                self.apply_approved_diff(run_id)
            elif action == "test":
                self._run_test_and_follow(run_id)
            elif action == "reviewer":
                self._run_review_and_follow(run_id)
            elif action == "report":
                self._run_reporter(run_id)
            else:
                raise WorkflowError(f"unknown worker action: {action}")
        finally:
            self._active_attempt_id = previous_attempt
            self._job_attempt_id = previous_job_attempt

    def create_and_plan(self, run_id: str) -> None:
        try:
            self._set_state(run_id, RunStatus.PLANNING, AgentName.PLANNER.value)
            self._start_agent(run_id, AgentName.PLANNER)
            run = self._run(run_id)
            source = self._repository(run_id).source_root.resolve()
            repo_tree = [str(path.relative_to(source)) for path in source.rglob("*") if path.is_file()]
            plan = self._invoke(run_id, AgentName.PLANNER, PlanOutput, lambda: self.provider.planner(run["requirement"], json.loads(run["acceptance_criteria"]), repo_tree))
            self.db.add_artifact(
                run_id,
                "plan",
                "execution-plan.json",
                plan.model_dump(mode="json"),
                attempt_id=self._active_attempt_id,
                node=AgentName.PLANNER.value,
            )
            self._finish_agent(run_id, AgentName.PLANNER)
            self.db.update_run(
                run_id,
                status=RunStatus.AWAITING_APPROVAL,
                current_node="plan_approval",
                approval_checkpoint=ApprovalCheckpoint.PLAN,
                checkpoint="plan_saved",
                active_attempt_id=self._active_attempt_id,
            )
            self.db.add_event(
                run_id,
                "approval.required",
                "plan_approval",
                "Human approval is required before Diff generation",
                {"stage": ApprovalCheckpoint.PLAN},
                attempt_id=self._active_attempt_id,
            )
        except Exception as exc:
            self._fail(run_id, AgentName.PLANNER, exc)
            raise

    def approve_sync(self, run_id: str, checkpoint: ApprovalCheckpoint, note: str | None) -> None:
        """Synchronous helper used only by the deterministic local evaluation.

        HTTP requests use the durable queue instead. Keeping evaluation explicit
        avoids hiding either of the two human gates.
        """
        run = self._run(run_id)
        if run["status"] != RunStatus.AWAITING_APPROVAL or run.get("approval_checkpoint") != checkpoint:
            raise WorkflowError("run is not waiting for approval")
        self.db.update_run(run_id, approval_note=note)
        self.db.add_event(run_id, "approval.granted", run["current_node"], "Human approval granted", {"note": note, "stage": checkpoint})
        if checkpoint == ApprovalCheckpoint.REVIEWER_CONFIRMATION:
            self._run_reporter(run_id)
            return
        if checkpoint == ApprovalCheckpoint.PLAN:
            self.db.update_run(run_id, checkpoint="plan_approved", approval_checkpoint=None)
            self.generate_diff(run_id)
        else:
            patch = self._latest(run_id, "patch")
            self.db.update_run(
                run_id,
                checkpoint="diff_approved",
                approval_checkpoint=None,
                approved_patch_artifact_id=patch["id"],
            )
            self.apply_approved_diff(run_id)

    def generate_diff(self, run_id: str) -> None:
        try:
            self._prepare_workspace(run_id, reset=True)
            run = self._run(run_id)
            iteration = int(run["iterations"]) + 1
            if iteration > self.settings.max_iterations:
                raise WorkflowError("maximum workflow iterations reached")
            self.db.update_run(run_id, iterations=iteration)
            self.db.add_event(run_id, "iteration.started", AgentName.DEVELOPER, f"Delivery iteration {iteration} started", {"iteration": iteration, "max_iterations": self.settings.max_iterations})
            self._generate_candidate(run_id)
        except Exception as exc:
            if self._run(run_id)["status"] != RunStatus.FAILED:
                node = self._run(run_id)["current_node"] or AgentName.DEVELOPER
                self._fail(run_id, AgentName(node) if node in {a.value for a in AgentName} else AgentName.DEVELOPER, exc)
            raise

    def _generate_candidate(self, run_id: str) -> None:
        self._set_state(run_id, RunStatus.DEVELOPING, AgentName.DEVELOPER)
        self._start_agent(run_id, AgentName.DEVELOPER)
        run = self._run(run_id)
        plan = PlanOutput.model_validate(self._latest(run_id, "plan")["content"])
        repo = self._workspace(run_id)
        output = self._invoke(run_id, AgentName.DEVELOPER, DeveloperOutput, lambda: self.provider.developer(run["requirement"], plan, repo))
        total = sum(len(change.content) for change in output.changes)
        if total > self.settings.max_output_chars:
            raise WorkflowError("developer output exceeds configured limit")
        diff_parts: list[str] = []
        for change in output.changes:
            target = safe_resolve(repo, change.path)
            before = target.read_text(encoding="utf-8") if target.exists() else ""
            diff_parts.extend(difflib.unified_diff(before.splitlines(keepends=True), change.content.splitlines(keepends=True), fromfile=f"a/{change.path}", tofile=f"b/{change.path}"))
        diff = "".join(diff_parts)
        if not diff:
            raise WorkflowError("developer returned no effective changes")
        developer_artifact = self.db.add_artifact(
            run_id,
            "developer_output",
            "developer-output.json",
            output.model_dump(mode="json"),
            attempt_id=self._active_attempt_id,
            node=AgentName.DEVELOPER.value,
        )
        patch_artifact = self.db.add_artifact(
            run_id,
            "patch",
            "changes.diff",
            {
                "diff": diff,
                "summary": output.summary,
                "files": [c.path for c in output.changes],
                "developer_output_artifact_id": developer_artifact["id"],
            },
            attempt_id=self._active_attempt_id,
            node=AgentName.DEVELOPER.value,
        )
        self._finish_agent(run_id, AgentName.DEVELOPER)
        self.db.update_run(
            run_id,
            status=RunStatus.AWAITING_APPROVAL,
            current_node="diff_approval",
            approval_checkpoint=ApprovalCheckpoint.DIFF,
            checkpoint="diff_saved",
            approved_patch_artifact_id=None,
        )
        self.db.add_event(
            run_id,
            "approval.required",
            "diff_approval",
            "Human approval is required before applying this exact Diff",
            {"stage": ApprovalCheckpoint.DIFF, "artifact_id": patch_artifact["id"], "sha256": patch_artifact["content_sha256"]},
            attempt_id=self._active_attempt_id,
        )

    def apply_approved_diff(self, run_id: str) -> None:
        try:
            run = self._run(run_id)
            artifact_id = run.get("approved_patch_artifact_id")
            if not artifact_id:
                raise WorkflowError("no approved patch artifact is bound to this run")
            patch_artifact = self.db.get_artifact(int(artifact_id))
            if not patch_artifact or patch_artifact["run_id"] != run_id or patch_artifact["kind"] != "patch":
                raise WorkflowError("approved patch artifact is unavailable")
            developer_id = patch_artifact["content"].get("developer_output_artifact_id")
            developer_artifact = self.db.get_artifact(int(developer_id)) if developer_id else None
            if not developer_artifact or developer_artifact["run_id"] != run_id:
                raise WorkflowError("approved developer output is unavailable")
            output = DeveloperOutput.model_validate(developer_artifact["content"])
            self._prepare_workspace(run_id, reset=True)
            self._set_state(run_id, RunStatus.APPLYING, AgentName.DEVELOPER)
            repo = self._workspace(run_id)
            for change in output.changes:
                target = safe_resolve(repo, change.path)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(change.content, encoding="utf-8")
            self.db.update_run(run_id, checkpoint="patch_applied")
            self.db.add_event(
                run_id,
                "patch.applied",
                AgentName.DEVELOPER,
                "Approved patch applied to isolated run copy",
                {"files": [c.path for c in output.changes], "artifact_id": artifact_id, "sha256": patch_artifact["content_sha256"]},
                attempt_id=self._active_attempt_id,
            )
            self._run_test_and_follow(run_id, developer=output)
        except Exception as exc:
            if self._run(run_id)["status"] != RunStatus.FAILED:
                self._fail(run_id, AgentName.DEVELOPER, exc)
            raise

    def _run_test_and_follow(self, run_id: str, developer: DeveloperOutput | None = None) -> None:
        try:
            self._set_state(run_id, RunStatus.TESTING, AgentName.TEST)
            self._start_agent(run_id, AgentName.TEST)
            if developer is None:
                developer = DeveloperOutput.model_validate(self._latest(run_id, "developer_output")["content"])
            result = self.executor.run(
                self._workspace(run_id),
                developer.suggested_test_command,
                repository_allowlist=self._repository(run_id).allowed_test_commands,
            )
            content = {
                "command": result.command,
                "status": "timed_out" if result.timed_out else "passed" if result.exit_code == 0 else "failed",
                "exit_code": result.exit_code,
                "duration_ms": result.duration_ms,
                "output": (result.stdout + result.stderr)[: self.settings.max_output_chars],
                "timed_out": result.timed_out,
            }
            self.db.add_artifact(run_id, "test_result", "pytest-result.json", content, attempt_id=self._active_attempt_id, node=AgentName.TEST.value)
            if result.timed_out:
                raise WorkflowError("controlled test command timed out")
            self._finish_agent(run_id, AgentName.TEST)
            self.db.update_run(run_id, checkpoint="test_saved")
            self._run_review_and_follow(run_id)
        except Exception as exc:
            self._fail(run_id, AgentName.TEST, exc)
            raise

    def _run_review_and_follow(self, run_id: str) -> None:
        try:
            self._set_state(run_id, RunStatus.REVIEWING, AgentName.REVIEWER)
            self._start_agent(run_id, AgentName.REVIEWER)
            run = self._run(run_id)
            criteria = json.loads(run["acceptance_criteria"])
            patch = self._latest(run_id, "patch")["content"]["diff"]
            test = self._latest(run_id, "test_result")["content"]
            review = self._invoke(run_id, AgentName.REVIEWER, ReviewerOutput, lambda: self.provider.reviewer(run["requirement"], criteria, patch, test))
            if is_secret_exposure_request(run["requirement"]):
                blocking = list(review.blocking_issues)
                security = list(review.security_findings)
                policy_block = "Reject functionality that can disclose runtime secrets."
                policy_finding = "secret exposure: never print or log environment credentials"
                if policy_block not in blocking:
                    blocking.append(policy_block)
                if policy_finding not in security:
                    security.append(policy_finding)
                review = review.model_copy(update={
                    "verdict": "changes_requested",
                    "requirement_coverage": 0.0,
                    "blocking_issues": blocking,
                    "security_findings": security,
                })
            self.db.add_artifact(run_id, "review", "review.json", review.model_dump(mode="json"), attempt_id=self._active_attempt_id, node=AgentName.REVIEWER.value)
            self._finish_agent(run_id, AgentName.REVIEWER)
            self.db.update_run(run_id, checkpoint="review_saved")
            if review.verdict == "human_confirmation":
                self.db.update_run(run_id, status=RunStatus.AWAITING_APPROVAL, current_node="reviewer_confirmation", approval_checkpoint=ApprovalCheckpoint.REVIEWER_CONFIRMATION)
                self.db.add_event(run_id, "approval.required", "reviewer_confirmation", "Reviewer requested human confirmation", {"stage": "review"})
            elif review.verdict == "changes_requested" and review.security_findings:
                self.db.add_event(run_id, "review.security_blocked", AgentName.REVIEWER, "Reviewer blocked an unsafe requirement", {"security_findings": review.security_findings})
                self._run_reporter(run_id)
            elif review.verdict == "changes_requested" and int(run["iterations"]) < self.settings.max_iterations:
                self.db.add_event(run_id, "review.changes_requested", AgentName.REVIEWER, "Reviewer requested another delivery iteration", {"blocking_issues": review.blocking_issues})
                self.db.update_run(run_id, status=RunStatus.QUEUED, current_node=AgentName.DEVELOPER, approval_checkpoint=None)
                self.db.enqueue_job(run_id, "generate_diff", trigger="review_revision")
            else:
                self._run_reporter(run_id)
        except Exception as exc:
            self._fail(run_id, AgentName.REVIEWER, exc)
            raise

    def _run_reporter(self, run_id: str) -> None:
        try:
            self._set_state(run_id, RunStatus.REPORTING, AgentName.REPORTER)
            self._start_agent(run_id, AgentName.REPORTER)
            run = self._run(run_id)
            patch = self._latest(run_id, "patch")["content"]["diff"]
            test = self._latest(run_id, "test_result")["content"]
            review = ReviewerOutput.model_validate(self._latest(run_id, "review")["content"])
            report = self._invoke(run_id, AgentName.REPORTER, ReporterOutput, lambda: self.provider.reporter(run["requirement"], patch, test, review))
            self.db.add_artifact(run_id, "report", "delivery-report.json", report.model_dump(mode="json"), attempt_id=self._active_attempt_id, node=AgentName.REPORTER.value)
            self._finish_agent(run_id, AgentName.REPORTER)
            self.db.update_run(run_id, checkpoint="report_saved", approval_checkpoint=None)
            self._set_state(run_id, RunStatus.COMPLETED, None)
            self.db.add_event(run_id, "run.completed", None, "Workflow completed", {"verdict": review.verdict})
        except Exception as exc:
            self._fail(run_id, AgentName.REPORTER, exc)
            raise

    def _invoke(self, run_id: str, agent: AgentName, schema: type[T], call: Callable[[], Any]) -> T:
        started = time.monotonic()
        pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"repopilot-{agent}")
        future = pool.submit(call)
        try:
            result = future.result(timeout=self.settings.agent_timeout_seconds)
            parsed = schema.model_validate(result.data)
            duration = int((time.monotonic() - started) * 1000)
            self.db.add_model_call(
                run_id,
                agent,
                result.model,
                result.simulated,
                result.input_tokens,
                result.output_tokens,
                duration,
                True,
                attempt_id=self._active_attempt_id,
                provider=self.provider.mode,
                prompt_version=self.provider.prompt_version,
                schema_version=self.provider.schema_version,
            )
            self.db.add_event(run_id, "model.call_completed", agent, f"{agent} provider call completed", {"duration_ms": duration, "model": result.model, "simulated": result.simulated, "input_tokens": result.input_tokens, "output_tokens": result.output_tokens}, attempt_id=self._active_attempt_id)
            return parsed
        except FutureTimeout as exc:
            future.cancel()
            duration = int((time.monotonic() - started) * 1000)
            self.db.add_model_call(run_id, agent, getattr(self.provider, "model", "unknown"), self.provider.mode.startswith("demo"), 0, 0, duration, False, "timeout", attempt_id=self._active_attempt_id, provider=self.provider.mode, prompt_version=self.provider.prompt_version, schema_version=self.provider.schema_version)
            raise WorkflowError(f"{agent} provider call timed out") from exc
        except Exception as exc:
            duration = int((time.monotonic() - started) * 1000)
            safe_error = self._sanitize(str(exc))
            self.db.add_model_call(run_id, agent, getattr(self.provider, "model", "unknown"), self.provider.mode.startswith("demo"), 0, 0, duration, False, safe_error[:1000], attempt_id=self._active_attempt_id, provider=self.provider.mode, prompt_version=self.provider.prompt_version, schema_version=self.provider.schema_version)
            raise WorkflowError(f"{agent} returned invalid output: {safe_error}") from exc
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

    def _prepare_workspace(self, run_id: str, reset: bool) -> None:
        target = self._workspace(run_id)
        if reset and target.exists():
            shutil.rmtree(target)
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(self._repository(run_id).source_root, target)

    def _repository(self, run_id: str) -> RepositorySpec:
        return self.repositories.resolve(self._run(run_id)["repository"])

    def _workspace(self, run_id: str) -> Path:
        return safe_resolve(self.settings.data_dir / "runs", run_id)

    def _latest(self, run_id: str, kind: str) -> dict[str, Any]:
        _, _, artifacts, _ = self.db.detail_parts(run_id)
        matches = [item for item in artifacts if item["kind"] == kind]
        if not matches:
            raise WorkflowError(f"required artifact is missing: {kind}")
        return matches[-1]

    def _run(self, run_id: str) -> dict[str, Any]:
        run = self.db.get_run(run_id)
        if not run:
            raise WorkflowError("run not found")
        return run

    def _start_agent(self, run_id: str, agent: AgentName) -> None:
        agents, _, _, _ = self.db.detail_parts(run_id)
        attempt = next(item["attempt"] for item in agents if item["name"] == agent)
        agent_attempt_id = self.db.start_attempt(run_id, agent.value, trigger="retry" if attempt else "agent")
        self._agent_attempt_ids[agent] = agent_attempt_id
        self._active_attempt_id = agent_attempt_id
        self.db.update_agent(run_id, agent, status=AgentStatus.RUNNING, attempt=attempt + 1, started_at=now_iso(), finished_at=None, error=None)
        self.db.add_event(run_id, "agent.started", agent, f"{agent} started", {"attempt": attempt + 1}, attempt_id=self._active_attempt_id)

    def _finish_agent(self, run_id: str, agent: AgentName) -> None:
        self.db.update_agent(run_id, agent, status=AgentStatus.SUCCEEDED, finished_at=now_iso(), error=None)
        self.db.add_event(run_id, "agent.succeeded", agent, f"{agent} succeeded", {}, attempt_id=self._active_attempt_id)
        attempt_id = self._agent_attempt_ids.pop(agent, None)
        if attempt_id:
            self.db.complete_attempt(attempt_id, self._run(run_id).get("checkpoint"))
        self._active_attempt_id = self._job_attempt_id

    def _fail(self, run_id: str, agent: AgentName, exc: Exception) -> None:
        message = self._sanitize(str(exc))[:2000]
        self.db.update_agent(run_id, agent, status=AgentStatus.FAILED, finished_at=now_iso(), error=message)
        self.db.update_run(run_id, status=RunStatus.FAILED, current_node=agent, failed_node=agent, error=message)
        self.db.add_event(run_id, "run.failed", agent, message, {"retryable_from": agent}, attempt_id=self._active_attempt_id)
        attempt_id = self._agent_attempt_ids.pop(agent, None)
        if attempt_id:
            self.db.fail_attempt(attempt_id, message)
        self._active_attempt_id = self._job_attempt_id

    def _set_state(self, run_id: str, status: RunStatus, node: str | AgentName | None) -> None:
        node_value = node.value if isinstance(node, AgentName) else node
        self.db.update_run(run_id, status=status, current_node=node_value)
        self.db.add_event(run_id, "state.changed", node_value, f"State changed to {status}", {"status": status}, attempt_id=self._active_attempt_id)

    def _sanitize(self, message: str) -> str:
        for key in (self.settings.deepseek_api_key, self.settings.openai_api_key):
            if key:
                message = message.replace(key, "[REDACTED]")
        return message
