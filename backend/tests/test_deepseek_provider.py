from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from repopilot.providers import DeepSeekProvider, DemoProvider, build_provider
from repopilot.schemas import DeveloperOutput, PlanOutput


class FakeCompletions:
    def __init__(self, content: str):
        self.content = content
        self.kwargs: dict = {}

    def create(self, **kwargs):
        self.kwargs = kwargs
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=self.content))],
            usage=SimpleNamespace(prompt_tokens=123, completion_tokens=45),
            model="deepseek-v4-flash",
        )


class FakeClient:
    def __init__(self, content: str):
        self.completions = FakeCompletions(content)
        self.chat = SimpleNamespace(completions=self.completions)


def valid_plan_json() -> str:
    return json.dumps(
        {
            "summary": "Implement and verify a bounded change.",
            "assumptions": [],
            "risks": [],
            "ambiguities": [],
            "steps": [
                {
                    "id": "develop",
                    "title": "Implement",
                    "description": "Make the requested change.",
                    "depends_on": [],
                    "agent": "developer",
                }
            ],
        }
    )


def test_deepseek_json_mode_is_validated_and_usage_is_recorded() -> None:
    client = FakeClient(valid_plan_json())
    provider = DeepSeekProvider("not-a-real-key", "deepseek-v4-flash", "https://api.deepseek.com", client=client)

    result = provider._parse(PlanOutput, "Return a plan.", {"requirement": "Add multiply"})

    assert isinstance(result.data, PlanOutput)
    assert result.simulated is False
    assert result.input_tokens == 123
    assert result.output_tokens == 45
    assert client.completions.kwargs["response_format"] == {"type": "json_object"}
    assert client.completions.kwargs["extra_body"] == {"thinking": {"type": "disabled"}}
    assert "JSON Schema" in client.completions.kwargs["messages"][0]["content"]


def test_deepseek_invalid_json_is_rejected() -> None:
    provider = DeepSeekProvider("not-a-real-key", "deepseek-v4-flash", "https://api.deepseek.com", client=FakeClient("not json"))
    with pytest.raises(json.JSONDecodeError):
        provider._parse(PlanOutput, "Return a plan.", {})


def test_provider_selection_requires_explicit_keys() -> None:
    common = {
        "deepseek_model": "deepseek-v4-flash",
        "deepseek_base_url": "https://api.deepseek.com",
        "openai_model": "gpt-5-mini",
    }
    with pytest.raises(RuntimeError, match="DEEPSEEK_API_KEY"):
        build_provider(provider_name="deepseek", deepseek_api_key=None, openai_api_key=None, **common)
    with pytest.raises(RuntimeError, match="OPENAI_API_KEY"):
        build_provider(provider_name="openai", deepseek_api_key=None, openai_api_key=None, **common)
    assert isinstance(
        build_provider(provider_name="auto", deepseek_api_key=None, openai_api_key=None, **common),
        DemoProvider,
    )


def test_developer_output_normalizes_only_known_safe_pytest_string() -> None:
    output = DeveloperOutput.model_validate(
        {
            "summary": "Add multiply.",
            "changes": [{"path": "calculator.py", "content": "def multiply(a, b): return a * b\n", "reason": "Implement it."}],
            "suggested_test_command": ["pytest -q"],
        }
    )
    assert output.suggested_test_command == ["pytest", "-q"]

    unsafe = DeveloperOutput.model_validate(
        {
            "summary": "Unsafe command must remain unchanged for executor rejection.",
            "changes": [{"path": "calculator.py", "content": "pass\n", "reason": "Test validation."}],
            "suggested_test_command": ["sh -c pytest"],
        }
    )
    assert unsafe.suggested_test_command == ["sh -c pytest"]
