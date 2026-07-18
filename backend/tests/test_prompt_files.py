from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from repopilot.prompt_files import (
    PromptFilePolicy,
    PromptFilePolicyError,
    collect_prompt_files,
)
from repopilot.providers import DeepSeekProvider, OpenAIProvider
from repopilot.schemas import DeveloperOutput, PlanOutput


def plan() -> PlanOutput:
    return PlanOutput.model_validate(
        {
            "summary": "Make a bounded change.",
            "assumptions": [],
            "risks": [],
            "ambiguities": [],
            "steps": [
                {
                    "id": "develop",
                    "title": "Develop",
                    "description": "Change the requested file.",
                    "agent": "developer",
                }
            ],
        }
    )


def developer_output_json() -> str:
    return json.dumps(
        {
            "summary": "Update a.py.",
            "changes": [
                {
                    "path": "a.py",
                    "content": "A = 2\n",
                    "reason": "Apply the requested bounded change.",
                }
            ],
            "suggested_test_command": ["pytest", "-q"],
        }
    )


class CapturingOpenAIResponses:
    def __init__(self) -> None:
        self.kwargs: dict = {}

    def parse(self, **kwargs):
        self.kwargs = kwargs
        return SimpleNamespace(
            output_parsed=DeveloperOutput.model_validate(json.loads(developer_output_json())),
            usage=None,
        )


class CapturingDeepSeekCompletions:
    def __init__(self) -> None:
        self.kwargs: dict = {}

    def create(self, **kwargs):
        self.kwargs = kwargs
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=developer_output_json()))],
            usage=None,
            model="deepseek-test",
        )


def make_repository(root: Path) -> None:
    (root / "src").mkdir()
    (root / "src" / "z.py").write_text("Z = 1\n", encoding="utf-8")
    (root / "a.py").write_text("A = 1\n", encoding="utf-8")
    (root / ".env").write_text("API_KEY=must-not-leak\n", encoding="utf-8")
    (root / ".env.production").write_text("TOKEN=must-not-leak\n", encoding="utf-8")
    (root / "credentials.json").write_text('{"password":"must-not-leak"}\n', encoding="utf-8")
    (root / "server.pem").write_text("must-not-leak\n", encoding="utf-8")
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("must-not-leak\n", encoding="utf-8")
    (root / "node_modules").mkdir()
    (root / "node_modules" / "dependency.js").write_text("must-not-leak\n", encoding="utf-8")


def prompt_payload(content: str) -> dict:
    return json.loads(content)


def test_prompt_files_are_sorted_and_sensitive_paths_are_excluded(tmp_path: Path) -> None:
    make_repository(tmp_path)

    files = collect_prompt_files(tmp_path)

    assert list(files) == ["a.py", "src/z.py"]
    assert "must-not-leak" not in json.dumps(files)


def test_worktree_git_pointer_file_is_excluded(tmp_path: Path) -> None:
    (tmp_path / ".git").write_text("gitdir: /private/source/.git/worktrees/run\n", encoding="utf-8")
    (tmp_path / "app.py").write_text("VALUE = 1\n", encoding="utf-8")

    assert collect_prompt_files(tmp_path) == {"app.py": "VALUE = 1\n"}


def test_openai_and_deepseek_developers_share_secret_filter(tmp_path: Path) -> None:
    make_repository(tmp_path)
    openai_responses = CapturingOpenAIResponses()
    openai = OpenAIProvider.__new__(OpenAIProvider)
    openai.client = SimpleNamespace(responses=openai_responses)
    openai.model = "openai-test"
    deepseek_completions = CapturingDeepSeekCompletions()
    deepseek = DeepSeekProvider(
        "not-a-real-key",
        "deepseek-test",
        "https://example.invalid",
        client=SimpleNamespace(chat=SimpleNamespace(completions=deepseek_completions)),
    )

    openai.developer("Update a.py", plan(), tmp_path)
    deepseek.developer("Update a.py", plan(), tmp_path)

    openai_payload = prompt_payload(openai_responses.kwargs["input"][1]["content"])
    deepseek_payload = prompt_payload(deepseek_completions.kwargs["messages"][1]["content"])
    assert openai_payload["files"] == {"a.py": "A = 1\n", "src/z.py": "Z = 1\n"}
    assert deepseek_payload["files"] == openai_payload["files"]
    for payload in (openai_payload, deepseek_payload):
        serialized = json.dumps(payload)
        assert ".env" not in serialized
        assert "credentials.json" not in serialized
        assert "must-not-leak" not in serialized


def test_total_byte_limit_rejects_repository(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("12345", encoding="utf-8")
    (tmp_path / "b.txt").write_text("67890", encoding="utf-8")

    with pytest.raises(PromptFilePolicyError, match="bytes exceed limit"):
        collect_prompt_files(
            tmp_path,
            PromptFilePolicy(max_file_bytes=10, max_files=10, max_total_bytes=9),
        )


def test_file_count_and_single_file_limits_reject_repository(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("12345", encoding="utf-8")
    (tmp_path / "b.txt").write_text("x", encoding="utf-8")

    with pytest.raises(PromptFilePolicyError, match="file count exceeds limit"):
        collect_prompt_files(
            tmp_path,
            PromptFilePolicy(max_file_bytes=10, max_files=1, max_total_bytes=20),
        )
    with pytest.raises(PromptFilePolicyError, match="file exceeds size limit"):
        collect_prompt_files(
            tmp_path,
            PromptFilePolicy(max_file_bytes=4, max_files=10, max_total_bytes=20),
        )


def test_symlink_is_rejected_without_reading_target(tmp_path: Path) -> None:
    outside = tmp_path.parent / "outside-secret.txt"
    outside.write_text("must-not-leak", encoding="utf-8")
    (tmp_path / "linked.txt").symlink_to(outside)

    with pytest.raises(PromptFilePolicyError, match="contains symlink: linked.txt"):
        collect_prompt_files(tmp_path)
