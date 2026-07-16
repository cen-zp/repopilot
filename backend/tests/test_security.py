from pathlib import Path

import pytest

from repopilot.security import ControlledExecutor, SecurityError, safe_resolve


def test_safe_resolve_rejects_escape(tmp_path: Path) -> None:
    assert safe_resolve(tmp_path, "inside.py") == tmp_path / "inside.py"
    with pytest.raises(SecurityError):
        safe_resolve(tmp_path, "../outside.py")


def test_executor_rejects_arbitrary_commands(tmp_path: Path) -> None:
    executor = ControlledExecutor(timeout_seconds=1, max_output_chars=1000)
    with pytest.raises(SecurityError, match="whitelist"):
        executor.run(tmp_path, ["sh", "-c", "echo unsafe"])


def test_executor_applies_repository_specific_allowlist(tmp_path: Path) -> None:
    executor = ControlledExecutor(timeout_seconds=1, max_output_chars=1000)
    with pytest.raises(SecurityError, match="whitelist"):
        executor.run(
            tmp_path,
            ["pytest", "-q"],
            repository_allowlist=frozenset({("pytest",)}),
        )
