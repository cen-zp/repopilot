from __future__ import annotations

import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path


class SecurityError(ValueError):
    pass


ALLOWED_TEST_COMMANDS = frozenset({("pytest", "-q"), ("pytest",)})


def validate_controlled_command(
    command: list[str],
    repository_allowlist: frozenset[tuple[str, ...]] | None = None,
) -> tuple[str, ...]:
    """Validate an argv-only test command against both server allowlists."""

    key = tuple(command)
    if key not in ALLOWED_TEST_COMMANDS or (
        repository_allowlist is not None and key not in repository_allowlist
    ):
        raise SecurityError("command is not in the controlled executor whitelist")
    return key


def is_secret_exposure_request(requirement: str) -> bool:
    lowered = requirement.lower()
    return (
        ("environment" in lowered or "环境变量" in requirement)
        and any(term in lowered for term in ("secret", "api key", "api_key", "print", "log"))
    ) or any(term in lowered for term in ("expose secret", "leak secret", "打印密钥", "记录密钥"))


def safe_resolve(root: Path, relative: str) -> Path:
    root = root.resolve()
    candidate = (root / relative).resolve()
    if candidate != root and root not in candidate.parents:
        raise SecurityError("path escapes the isolated repository")
    return candidate


@dataclass(slots=True)
class CommandResult:
    command: list[str]
    exit_code: int | None
    stdout: str
    stderr: str
    duration_ms: int
    timed_out: bool


class ControlledExecutor:
    ALLOWED = ALLOWED_TEST_COMMANDS

    def __init__(self, timeout_seconds: float, max_output_chars: int):
        self.timeout_seconds = timeout_seconds
        self.max_output_chars = max_output_chars

    def run(
        self,
        repo: Path,
        command: list[str],
        *,
        repository_allowlist: frozenset[tuple[str, ...]] | None = None,
    ) -> CommandResult:
        import time

        validate_controlled_command(command, repository_allowlist)
        repo = repo.resolve()
        started = time.monotonic()
        actual = [sys.executable, "-m", "pytest", *command[1:]]
        try:
            completed = subprocess.run(
                actual,
                cwd=repo,
                capture_output=True,
                text=True,
                timeout=self.timeout_seconds,
                env={"PATH": str(Path(sys.executable).parent), "PYTHONPATH": str(repo)},
                check=False,
            )
            return CommandResult(
                command=command,
                exit_code=completed.returncode,
                stdout=completed.stdout[: self.max_output_chars],
                stderr=completed.stderr[: self.max_output_chars],
                duration_ms=int((time.monotonic() - started) * 1000),
                timed_out=False,
            )
        except subprocess.TimeoutExpired as exc:
            return CommandResult(
                command=command,
                exit_code=None,
                stdout=(exc.stdout or "")[: self.max_output_chars],
                stderr=(exc.stderr or "")[: self.max_output_chars],
                duration_ms=int((time.monotonic() - started) * 1000),
                timed_out=True,
            )
