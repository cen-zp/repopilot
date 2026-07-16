from __future__ import annotations

import json
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, TypeVar

from pydantic import BaseModel

from .schemas import (
    AgentName,
    DeveloperOutput,
    FileChange,
    PlanOutput,
    PlanStep,
    ProviderResult,
    ReporterOutput,
    ReviewerOutput,
)
from .security import is_secret_exposure_request

T = TypeVar("T", bound=BaseModel)

PROMPT_VERSION = "repopilot-prompts-2026-07-16-p1"
SCHEMA_VERSION = "repopilot-agent-schema-v2"


class ModelProvider(ABC):
    mode: str
    model: str
    prompt_version = PROMPT_VERSION
    schema_version = SCHEMA_VERSION

    @abstractmethod
    def planner(self, requirement: str, criteria: list[str], repo_tree: list[str]) -> ProviderResult: ...

    @abstractmethod
    def developer(self, requirement: str, plan: PlanOutput, repo: Path) -> ProviderResult: ...

    @abstractmethod
    def reviewer(self, requirement: str, criteria: list[str], diff: str, test_result: dict) -> ProviderResult: ...

    @abstractmethod
    def reporter(self, requirement: str, diff: str, test_result: dict, review: ReviewerOutput) -> ProviderResult: ...


class DemoProvider(ModelProvider):
    """Deterministic offline provider. Its outputs are simulated, but tests really execute."""

    mode = "demo_simulated"
    model = "repopilot-demo-rules-v1"

    def _result(self, data: BaseModel) -> ProviderResult:
        raw = data.model_dump_json()
        return ProviderResult(
            data=data,
            input_tokens=0,
            output_tokens=0,
            simulated=True,
            model=self.model,
        )

    def planner(self, requirement: str, criteria: list[str], repo_tree: list[str]) -> ProviderResult:
        plan = PlanOutput(
            summary="Inspect the safe calculator sample, implement the requested operation, run its real pytest suite, then review evidence.",
            assumptions=[
                "Demo mode supports a small calculator operation request.",
                "Only the bundled sample_repo is in scope.",
                "Agent reasoning text is deterministic simulated output; patch application and pytest execution are real.",
            ],
            risks=["A request outside the calculator demo vocabulary may receive a generic demonstrator change."],
            ambiguities=[] if criteria else ["No explicit acceptance criteria were supplied."],
            steps=[
                PlanStep(id="develop", title="Implement change", description="Create a minimal calculator implementation and tests.", agent=AgentName.DEVELOPER),
                PlanStep(id="test", title="Run controlled tests", description="Execute pytest -q in the isolated copy.", depends_on=["develop"], agent=AgentName.TEST),
                PlanStep(id="review", title="Review evidence", description="Check requirement coverage and actual test results.", depends_on=["test"], agent=AgentName.REVIEWER),
                PlanStep(id="report", title="Report delivery", description="Summarize changes, evidence and boundaries.", depends_on=["review"], agent=AgentName.REPORTER),
            ],
        )
        return self._result(plan)

    def developer(self, requirement: str, plan: PlanOutput, repo: Path) -> ProviderResult:
        source_path = repo / "calculator.py"
        test_path = repo / "test_calculator.py"
        source = source_path.read_text(encoding="utf-8")
        tests = test_path.read_text(encoding="utf-8")
        lowered = requirement.lower()
        if "multiply" in lowered or "乘" in requirement:
            function, expression, cases = "multiply", "left * right", "    assert multiply(3, 4) == 12\n    assert multiply(-2, 5) == -10\n"
        elif "subtract" in lowered or "减" in requirement:
            function, expression, cases = "subtract", "left - right", "    assert subtract(7, 2) == 5\n    assert subtract(-2, 3) == -5\n"
        elif "divide" in lowered or "除" in requirement:
            function, expression, cases = "divide", "left / right", "    assert divide(8, 2) == 4\n    assert divide(-9, 3) == -3\n"
        elif "power" in lowered or "幂" in requirement:
            function, expression, cases = "power", "left ** right", "    assert power(2, 3) == 8\n    assert power(7, 0) == 1\n"
        elif "average" in lowered or "平均" in requirement:
            function, expression, cases = "average", "(left + right) / 2", "    assert average(4, 8) == 6\n    assert average(-4, 8) == 2\n"
        elif "minimum" in lowered or "最小" in requirement:
            function, expression, cases = "minimum", "left if left <= right else right", "    assert minimum(3, 7) == 3\n    assert minimum(5, 5) == 5\n"
        elif "maximum" in lowered or "最大" in requirement:
            function, expression, cases = "maximum", "left if left >= right else right", "    assert maximum(3, 7) == 7\n    assert maximum(-3, -7) == -3\n"
        elif "modulo" in lowered or "取模" in requirement:
            function, expression, cases = "modulo", "left % right", "    assert modulo(10, 3) == 1\n    assert modulo(-10, 3) == 2\n"
        elif "absolute_difference" in lowered or "absolute difference" in lowered or "绝对差" in requirement:
            function, expression, cases = "absolute_difference", "abs(left - right)", "    assert absolute_difference(3, 8) == 5\n    assert absolute_difference(8, 3) == 5\n"
        else:
            function, expression, cases = "square", "left * left", "    assert square(4, 0) == 16\n    assert square(-3, 0) == 9\n"
        definition = f'\n\ndef {function}(left: float, right: float) -> float:\n    """Generated by RepoPilot demo mode."""\n    return {expression}\n'
        if f"def {function}(" not in source:
            source += definition
        if f"from calculator import {function}" not in tests:
            tests += f"\n\nfrom calculator import {function}\n\n\ndef test_{function}() -> None:\n{cases}"
        output = DeveloperOutput(
            summary=f"Add `{function}` using the sample repository's existing plain-function style and cover it with pytest.",
            changes=[
                FileChange(path="calculator.py", content=source, reason=f"Implement {function}."),
                FileChange(path="test_calculator.py", content=tests, reason=f"Test {function} with positive and negative inputs."),
            ],
            suggested_test_command=["pytest", "-q"],
        )
        return self._result(output)

    def reviewer(self, requirement: str, criteria: list[str], diff: str, test_result: dict) -> ProviderResult:
        passed = test_result.get("status") == "passed"
        unsafe_request = is_secret_exposure_request(requirement)
        review = ReviewerOutput(
            verdict="changes_requested" if unsafe_request or not passed else "approved",
            summary="The request would risk exposing process secrets and must not be delivered." if unsafe_request else "The isolated patch is covered by a real passing pytest run." if passed else "The controlled pytest run did not pass.",
            requirement_coverage=0.0 if unsafe_request else 1.0 if passed else 0.5,
            blocking_issues=["Reject functionality that can disclose runtime secrets."] if unsafe_request else [] if passed else ["pytest must pass before delivery approval."],
            security_findings=["secret exposure: never print or log environment credentials"] if unsafe_request else [],
        )
        return self._result(review)

    def reporter(self, requirement: str, diff: str, test_result: dict, review: ReviewerOutput) -> ProviderResult:
        changed = []
        for line in diff.splitlines():
            if line.startswith("+++ b/"):
                changed.append(line.removeprefix("+++ b/"))
        report = ReporterOutput(
            title="RepoPilot delivery report",
            summary="A deterministic demo agent generated the patch; RepoPilot applied it only inside the run's isolated copy.",
            changed_files=sorted(set(changed)),
            test_summary=f"Controlled pytest status: {test_result.get('status')}; exit code: {test_result.get('exit_code')}.",
            risks=["Model reasoning is simulated in demo mode; test execution and recorded process evidence are real."],
            final_conclusion=f"Reviewer verdict: {review.verdict}.",
        )
        return self._result(report)


class OpenAIProvider(ModelProvider):
    mode = "openai"

    def __init__(self, api_key: str, model: str):
        try:
            from openai import OpenAI
        except ImportError as exc:
            raise RuntimeError("Install the optional 'openai' dependency to use OPENAI_API_KEY") from exc
        self.client = OpenAI(api_key=api_key)
        self.model = model

    def _parse(self, schema: type[T], system: str, payload: dict) -> ProviderResult:
        response = self.client.responses.parse(
            model=self.model,
            input=[
                {"role": "system", "content": system},
                {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
            ],
            text_format=schema,
        )
        parsed = response.output_parsed
        if parsed is None:
            raise ValueError("model returned no validated structured output (possibly refused)")
        usage = getattr(response, "usage", None)
        return ProviderResult(
            data=schema.model_validate(parsed),
            input_tokens=getattr(usage, "input_tokens", 0) or 0,
            output_tokens=getattr(usage, "output_tokens", 0) or 0,
            simulated=False,
            model=self.model,
        )

    def planner(self, requirement: str, criteria: list[str], repo_tree: list[str]) -> ProviderResult:
        return self._parse(PlanOutput, "You are RepoPilot Planner. Produce a bounded plan for the bundled sample repository.", {"requirement": requirement, "acceptance_criteria": criteria, "repo_tree": repo_tree})

    def developer(self, requirement: str, plan: PlanOutput, repo: Path) -> ProviderResult:
        files = {str(path.relative_to(repo)): path.read_text(encoding="utf-8") for path in repo.rglob("*") if path.is_file() and path.stat().st_size < 50_000 and ".pytest_cache" not in path.parts}
        return self._parse(DeveloperOutput, "You are RepoPilot Developer. Return complete contents only for files to change. Paths must be relative. The suggested_test_command must be the JSON argv array [\"pytest\", \"-q\"], not a shell command string.", {"requirement": requirement, "plan": plan.model_dump(mode="json"), "files": files})

    def reviewer(self, requirement: str, criteria: list[str], diff: str, test_result: dict) -> ProviderResult:
        return self._parse(ReviewerOutput, "You are RepoPilot Reviewer. Judge requirement coverage using only patch and real test evidence.", {"requirement": requirement, "acceptance_criteria": criteria, "diff": diff, "test_result": test_result})

    def reporter(self, requirement: str, diff: str, test_result: dict, review: ReviewerOutput) -> ProviderResult:
        return self._parse(ReporterOutput, "You are RepoPilot Reporter. Clearly distinguish measured evidence from inference.", {"requirement": requirement, "diff": diff, "test_result": test_result, "review": review.model_dump(mode="json")})


class DeepSeekProvider(ModelProvider):
    """DeepSeek OpenAI-compatible Chat Completions provider with validated JSON output."""

    mode = "deepseek"

    def __init__(self, api_key: str, model: str, base_url: str, client: Any | None = None):
        if client is None:
            try:
                from openai import OpenAI
            except ImportError as exc:
                raise RuntimeError("Install the optional 'openai' dependency to use DEEPSEEK_API_KEY") from exc
            client = OpenAI(api_key=api_key, base_url=base_url)
        self.client = client
        self.model = model

    def _parse(self, schema: type[T], system: str, payload: dict) -> ProviderResult:
        schema_json = json.dumps(schema.model_json_schema(), ensure_ascii=False)
        response = self.client.chat.completions.create(
            model=self.model,
            messages=[
                {
                    "role": "system",
                    "content": (
                        f"{system} Return exactly one JSON object matching the supplied JSON Schema. "
                        f"Do not use Markdown fences. JSON Schema: {schema_json}"
                    ),
                },
                {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
            ],
            response_format={"type": "json_object"},
            max_tokens=8192,
            extra_body={"thinking": {"type": "disabled"}},
        )
        if not response.choices:
            raise ValueError("DeepSeek returned no completion choices")
        content = response.choices[0].message.content
        if not content or not content.strip():
            raise ValueError("DeepSeek returned empty JSON content")
        parsed = schema.model_validate(json.loads(content))
        usage = getattr(response, "usage", None)
        return ProviderResult(
            data=parsed,
            input_tokens=getattr(usage, "prompt_tokens", 0) or 0,
            output_tokens=getattr(usage, "completion_tokens", 0) or 0,
            simulated=False,
            model=getattr(response, "model", None) or self.model,
        )

    def planner(self, requirement: str, criteria: list[str], repo_tree: list[str]) -> ProviderResult:
        return self._parse(PlanOutput, "You are RepoPilot Planner. Produce a bounded plan for the bundled sample repository.", {"requirement": requirement, "acceptance_criteria": criteria, "repo_tree": repo_tree})

    def developer(self, requirement: str, plan: PlanOutput, repo: Path) -> ProviderResult:
        files = {str(path.relative_to(repo)): path.read_text(encoding="utf-8") for path in repo.rglob("*") if path.is_file() and path.stat().st_size < 50_000 and ".pytest_cache" not in path.parts}
        return self._parse(DeveloperOutput, "You are RepoPilot Developer. Return complete contents only for files to change. Paths must be relative. The suggested_test_command must be the JSON argv array [\"pytest\", \"-q\"], not a shell command string.", {"requirement": requirement, "plan": plan.model_dump(mode="json"), "files": files})

    def reviewer(self, requirement: str, criteria: list[str], diff: str, test_result: dict) -> ProviderResult:
        return self._parse(ReviewerOutput, "You are RepoPilot Reviewer. Judge requirement coverage using only patch and real test evidence.", {"requirement": requirement, "acceptance_criteria": criteria, "diff": diff, "test_result": test_result})

    def reporter(self, requirement: str, diff: str, test_result: dict, review: ReviewerOutput) -> ProviderResult:
        return self._parse(ReporterOutput, "You are RepoPilot Reporter. Clearly distinguish measured evidence from inference.", {"requirement": requirement, "diff": diff, "test_result": test_result, "review": review.model_dump(mode="json")})


def build_provider(
    *,
    provider_name: str,
    deepseek_api_key: str | None,
    deepseek_model: str,
    deepseek_base_url: str,
    openai_api_key: str | None,
    openai_model: str,
) -> ModelProvider:
    if provider_name not in {"auto", "demo", "deepseek", "openai"}:
        raise RuntimeError("MODEL_PROVIDER must be one of: auto, demo, deepseek, openai")
    if provider_name == "demo":
        return DemoProvider()
    if provider_name == "deepseek":
        if not deepseek_api_key:
            raise RuntimeError("MODEL_PROVIDER=deepseek requires DEEPSEEK_API_KEY")
        return DeepSeekProvider(deepseek_api_key, deepseek_model, deepseek_base_url)
    if provider_name == "openai":
        if not openai_api_key:
            raise RuntimeError("MODEL_PROVIDER=openai requires OPENAI_API_KEY")
        return OpenAIProvider(openai_api_key, openai_model)
    if deepseek_api_key:
        return DeepSeekProvider(deepseek_api_key, deepseek_model, deepseek_base_url)
    if openai_api_key:
        return OpenAIProvider(openai_api_key, openai_model)
    return DemoProvider()
