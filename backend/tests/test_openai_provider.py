from __future__ import annotations

from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from repopilot.providers import OpenAIProvider
from repopilot.schemas import PlanOutput


def valid_plan() -> PlanOutput:
    return PlanOutput.model_validate(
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


class FakeResponses:
    def __init__(self, response: object | None = None, error: Exception | None = None):
        self.response = response
        self.error = error
        self.kwargs: dict = {}

    def parse(self, **kwargs):
        self.kwargs = kwargs
        if self.error is not None:
            raise self.error
        return self.response


def provider_with(responses: FakeResponses) -> OpenAIProvider:
    provider = OpenAIProvider.__new__(OpenAIProvider)
    provider.client = SimpleNamespace(responses=responses)
    provider.model = "gpt-5-mini"
    return provider


def test_openai_structured_output_and_usage_are_recorded() -> None:
    responses = FakeResponses(
        SimpleNamespace(
            output_parsed=valid_plan(),
            usage=SimpleNamespace(input_tokens=321, output_tokens=54),
        )
    )
    provider = provider_with(responses)

    result = provider._parse(PlanOutput, "Return a plan.", {"requirement": "Add multiply"})

    assert isinstance(result.data, PlanOutput)
    assert result.simulated is False
    assert result.input_tokens == 321
    assert result.output_tokens == 54
    assert result.model == "gpt-5-mini"
    assert responses.kwargs["model"] == "gpt-5-mini"
    assert responses.kwargs["text_format"] is PlanOutput
    assert responses.kwargs["input"][0] == {"role": "system", "content": "Return a plan."}
    assert '"requirement": "Add multiply"' in responses.kwargs["input"][1]["content"]


def test_openai_missing_structured_output_is_rejected() -> None:
    provider = provider_with(FakeResponses(SimpleNamespace(output_parsed=None, usage=None)))

    with pytest.raises(ValueError, match="no validated structured output"):
        provider._parse(PlanOutput, "Return a plan.", {})


def test_openai_schema_mismatch_is_rejected() -> None:
    provider = provider_with(
        FakeResponses(
            SimpleNamespace(
                output_parsed={"summary": "Missing required steps"},
                usage=None,
            )
        )
    )

    with pytest.raises(ValidationError):
        provider._parse(PlanOutput, "Return a plan.", {})


def test_openai_missing_usage_defaults_to_zero() -> None:
    provider = provider_with(FakeResponses(SimpleNamespace(output_parsed=valid_plan())))

    result = provider._parse(PlanOutput, "Return a plan.", {})

    assert result.input_tokens == 0
    assert result.output_tokens == 0


def test_openai_sdk_exception_is_not_hidden() -> None:
    provider = provider_with(FakeResponses(error=RuntimeError("provider unavailable")))

    with pytest.raises(RuntimeError, match="provider unavailable"):
        provider._parse(PlanOutput, "Return a plan.", {})
