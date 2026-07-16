from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

import repopilot.providers as providers
from repopilot.providers import DeepSeekProvider, DemoProvider, build_provider
from repopilot.schemas import DeveloperOutput, PlanOutput


class FakeCompletions:
    def __init__(
        self,
        content: str | None = None,
        *,
        choices: list | None = None,
        usage: object | None = None,
        model: str | None = "deepseek-v4-flash",
        error: Exception | None = None,
    ):
        self.content = content
        self.choices = choices
        self.usage = usage
        self.model = model
        self.error = error
        self.kwargs: dict = {}

    def create(self, **kwargs):
        self.kwargs = kwargs
        if self.error is not None:
            raise self.error
        return SimpleNamespace(
            choices=self.choices
            if self.choices is not None
            else [SimpleNamespace(message=SimpleNamespace(content=self.content))],
            usage=self.usage if self.usage is not None else SimpleNamespace(prompt_tokens=123, completion_tokens=45),
            model=self.model,
        )


class FakeClient:
    def __init__(self, content: str | None = None, **kwargs):
        self.completions = FakeCompletions(content, **kwargs)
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


def test_deepseek_empty_choices_are_rejected() -> None:
    provider = DeepSeekProvider(
        "not-a-real-key",
        "deepseek-v4-flash",
        "https://api.deepseek.com",
        client=FakeClient(choices=[]),
    )

    with pytest.raises(ValueError, match="no completion choices"):
        provider._parse(PlanOutput, "Return a plan.", {})


@pytest.mark.parametrize("content", [None, "", "   "])
def test_deepseek_empty_content_is_rejected(content: str | None) -> None:
    provider = DeepSeekProvider(
        "not-a-real-key",
        "deepseek-v4-flash",
        "https://api.deepseek.com",
        client=FakeClient(content),
    )

    with pytest.raises(ValueError, match="empty JSON content"):
        provider._parse(PlanOutput, "Return a plan.", {})


def test_deepseek_schema_mismatch_is_rejected() -> None:
    provider = DeepSeekProvider(
        "not-a-real-key",
        "deepseek-v4-flash",
        "https://api.deepseek.com",
        client=FakeClient(json.dumps({"summary": "Missing required steps"})),
    )

    with pytest.raises(ValidationError):
        provider._parse(PlanOutput, "Return a plan.", {})


def test_deepseek_sdk_exception_is_not_hidden() -> None:
    provider = DeepSeekProvider(
        "not-a-real-key",
        "deepseek-v4-flash",
        "https://api.deepseek.com",
        client=FakeClient(error=RuntimeError("provider unavailable")),
    )

    with pytest.raises(RuntimeError, match="provider unavailable"):
        provider._parse(PlanOutput, "Return a plan.", {})


def test_deepseek_missing_usage_defaults_to_zero_and_model_falls_back() -> None:
    client = FakeClient(valid_plan_json(), usage=SimpleNamespace(), model=None)
    provider = DeepSeekProvider(
        "not-a-real-key",
        "configured-model",
        "https://api.deepseek.com",
        client=client,
    )

    result = provider._parse(PlanOutput, "Return a plan.", {})

    assert result.input_tokens == 0
    assert result.output_tokens == 0
    assert result.model == "configured-model"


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


def test_provider_selection_rejects_unknown_name() -> None:
    with pytest.raises(RuntimeError, match="MODEL_PROVIDER must be one of"):
        build_provider(
            provider_name="unknown",
            deepseek_api_key=None,
            deepseek_model="deepseek-v4-flash",
            deepseek_base_url="https://api.deepseek.com",
            openai_api_key=None,
            openai_model="gpt-5-mini",
        )


def test_provider_selection_explicit_demo_ignores_available_keys() -> None:
    provider = build_provider(
        provider_name="demo",
        deepseek_api_key="deepseek-key",
        deepseek_model="deepseek-v4-flash",
        deepseek_base_url="https://api.deepseek.com",
        openai_api_key="openai-key",
        openai_model="gpt-5-mini",
    )

    assert isinstance(provider, DemoProvider)


def test_provider_selection_builds_explicit_modes_and_auto_priority(monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[tuple] = []

    class StubDeepSeek:
        def __init__(self, *args):
            created.append(("deepseek", *args))

    class StubOpenAI:
        def __init__(self, *args):
            created.append(("openai", *args))

    monkeypatch.setattr(providers, "DeepSeekProvider", StubDeepSeek)
    monkeypatch.setattr(providers, "OpenAIProvider", StubOpenAI)
    common = {
        "provider_name": "auto",
        "deepseek_model": "deepseek-v4-flash",
        "deepseek_base_url": "https://api.deepseek.com",
        "openai_model": "gpt-5-mini",
    }

    explicit_deepseek = build_provider(
        provider_name="deepseek",
        deepseek_api_key="deepseek-key",
        openai_api_key=None,
        **{key: value for key, value in common.items() if key != "provider_name"},
    )
    explicit_openai = build_provider(
        provider_name="openai",
        deepseek_api_key=None,
        openai_api_key="openai-key",
        **{key: value for key, value in common.items() if key != "provider_name"},
    )
    auto_deepseek = build_provider(deepseek_api_key="deepseek-key", openai_api_key="openai-key", **common)
    auto_openai = build_provider(deepseek_api_key=None, openai_api_key="openai-key", **common)

    assert isinstance(explicit_deepseek, StubDeepSeek)
    assert isinstance(explicit_openai, StubOpenAI)
    assert isinstance(auto_deepseek, StubDeepSeek)
    assert isinstance(auto_openai, StubOpenAI)
    assert created == [
        ("deepseek", "deepseek-key", "deepseek-v4-flash", "https://api.deepseek.com"),
        ("openai", "openai-key", "gpt-5-mini"),
        ("deepseek", "deepseek-key", "deepseek-v4-flash", "https://api.deepseek.com"),
        ("openai", "openai-key", "gpt-5-mini"),
    ]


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
