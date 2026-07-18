from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from repopilot.container_runner import (
    ContainerExecutionError,
    ContainerUnavailableError,
    DockerContainerExecutor,
)
from repopilot.security import SecurityError


IMAGE = "registry.example/repopilot-pytest@sha256:" + "a" * 64


class FakeStream:
    def __init__(self, content: str):
        self._content = content

    def read(self, _size: int) -> str:
        content, self._content = self._content, ""
        return content

    def close(self) -> None:
        pass


class FakeProcess:
    def __init__(self, stdout: str = "ok", stderr: str = "", exit_code: int = 0):
        self.stdout = FakeStream(stdout)
        self.stderr = FakeStream(stderr)
        self.exit_code = exit_code

    def wait(self, timeout: float) -> int:
        return self.exit_code

    def kill(self) -> None:
        pass


class TimeoutProcess(FakeProcess):
    def __init__(self):
        super().__init__(stdout="partial")
        self.killed = False

    def wait(self, timeout: float) -> int:
        if not self.killed:
            raise subprocess.TimeoutExpired("docker", timeout)
        return -9

    def kill(self) -> None:
        self.killed = True


def _executor(tmp_path: Path, **kwargs: object) -> DockerContainerExecutor:
    docker = tmp_path / "docker"
    docker.write_text("binary", encoding="utf-8")
    return DockerContainerExecutor(
        image=IMAGE,
        timeout_seconds=2,
        max_output_chars=32,
        docker_path=docker,
        **kwargs,
    )


def _available_daemon(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0, "27.0.0\n", ""),
    )


def test_container_command_establishes_locked_down_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _available_daemon(monkeypatch)
    observed: dict[str, object] = {}

    def fake_popen(argv: list[str], **kwargs: object) -> FakeProcess:
        observed["argv"] = argv
        observed["kwargs"] = kwargs
        return FakeProcess(stdout="x" * 100, stderr="secret-looking-output")

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    executor = _executor(tmp_path)
    result = executor.run(tmp_path, ["pytest", "-q"])

    argv = observed["argv"]
    assert isinstance(argv, list)
    assert "--network=none" in argv
    assert "--pull=never" in argv
    assert "--label=repopilot.managed=true" in argv
    assert "--read-only" in argv
    assert "--cap-drop=ALL" in argv
    assert "--security-opt=no-new-privileges=true" in argv
    assert "--user=65532:65532" in argv
    assert "--cpus=1.0" in argv
    assert "--memory=512m" in argv
    assert "--memory-swap=512m" in argv
    assert "--pids-limit=64" in argv
    assert any(str(item).endswith(",dst=/workspace,readonly") for item in argv)
    assert sum(str(item).startswith("--mount=") for item in argv) == 1
    assert not any("docker.sock" in str(item) for item in argv)
    assert "--entrypoint=python" in argv
    assert argv[-6:] == [
        "-m",
        "pytest",
        "-q",
        "-p",
        "no:cacheprovider",
        "--basetemp=/tmp/pytest",
    ]
    kwargs = observed["kwargs"]
    assert isinstance(kwargs, dict)
    assert kwargs["shell"] is False
    assert kwargs["env"] == {"PATH": os.defpath, "LANG": "C", "LC_ALL": "C"}
    assert result.stdout == "x" * 32
    assert result.stderr == "secret-looking-output"[:32]


def test_container_rejects_mutable_image_and_arbitrary_command(tmp_path: Path) -> None:
    for unsafe_image in (
        "python:3.12",
        "--privileged@sha256:" + "a" * 64,
        "registry.example/image@sha256:" + "A" * 64,
    ):
        with pytest.raises(SecurityError, match="digest"):
            DockerContainerExecutor(
                image=unsafe_image,
                timeout_seconds=1,
                max_output_chars=100,
            )

    executor = _executor(tmp_path)
    with pytest.raises(SecurityError, match="whitelist"):
        executor.run(tmp_path, ["sh", "-c", "pytest"])


def test_container_accepts_immutable_local_image_id(tmp_path: Path) -> None:
    docker = tmp_path / "docker"
    docker.write_text("binary", encoding="utf-8")

    executor = DockerContainerExecutor(
        image="sha256:" + "b" * 64,
        timeout_seconds=1,
        max_output_chars=100,
        docker_path=docker,
    )

    assert executor.image == "sha256:" + "b" * 64


def test_container_fails_closed_when_docker_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    docker = tmp_path / "docker"
    docker.write_text("binary", encoding="utf-8")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 1, "", "daemon down"),
    )
    monkeypatch.setattr(
        subprocess,
        "Popen",
        lambda *args, **kwargs: pytest.fail("must not fall back to a host process"),
    )
    executor = DockerContainerExecutor(
        image=IMAGE,
        timeout_seconds=1,
        max_output_chars=100,
        docker_path=docker,
    )

    with pytest.raises(ContainerUnavailableError, match="daemon"):
        executor.run(tmp_path, ["pytest"])


def test_container_runtime_setup_failure_is_not_reported_as_a_test_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _available_daemon(monkeypatch)
    monkeypatch.setattr(
        subprocess,
        "Popen",
        lambda *args, **kwargs: FakeProcess(stderr="image missing", exit_code=125),
    )

    with pytest.raises(ContainerExecutionError, match="before test execution"):
        _executor(tmp_path).run(tmp_path, ["pytest"])


def test_container_timeout_kills_cli_and_force_removes_workload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    docker_calls: list[list[str]] = []

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        docker_calls.append(argv)
        if "info" in argv:
            return subprocess.CompletedProcess(argv, 0, "27.0.0\n", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    process = TimeoutProcess()
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: process)

    result = _executor(tmp_path).run(tmp_path, ["pytest"])

    assert result.timed_out is True
    assert result.exit_code is None
    assert process.killed is True
    remove = next(argv for argv in docker_calls if "rm" in argv)
    assert remove[1:3] == ["rm", "--force"]


def test_container_rejects_symlinked_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "link"
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are unavailable")

    with pytest.raises(SecurityError, match="symlink"):
        _executor(tmp_path).run(link, ["pytest"])
