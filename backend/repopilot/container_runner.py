from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

from .security import (
    CommandResult,
    SecurityError,
    validate_controlled_command,
)


class ContainerUnavailableError(RuntimeError):
    """The configured container boundary cannot be established."""


class ContainerExecutionError(RuntimeError):
    """Docker failed before the controlled test process could run."""


_DIGEST_IMAGE = re.compile(
    r"^(?:sha256:[0-9a-f]{64}|[a-z0-9][a-z0-9._:/-]*@sha256:[0-9a-f]{64})$"
)

_DEFAULT_DOCKER_PATHS = (
    Path("/usr/local/bin/docker"),
    Path("/opt/homebrew/bin/docker"),
    Path("/Applications/Docker.app/Contents/Resources/bin/docker"),
)


def is_pinned_container_image(image: str) -> bool:
    """Accept an immutable registry digest or local content-addressed image ID."""

    return _DIGEST_IMAGE.fullmatch(image) is not None


@dataclass(frozen=True, slots=True)
class ContainerLimits:
    cpus: float = 1.0
    memory_mb: int = 512
    pids: int = 64
    tmpfs_mb: int = 64

    def validate(self) -> None:
        if not 0 < self.cpus <= 8:
            raise ValueError("container CPU limit must be between 0 and 8")
        if not 64 <= self.memory_mb <= 8192:
            raise ValueError("container memory limit must be between 64 and 8192 MiB")
        if not 16 <= self.pids <= 1024:
            raise ValueError("container PID limit must be between 16 and 1024")
        if not 16 <= self.tmpfs_mb <= self.memory_mb:
            raise ValueError("container tmpfs limit must fit within the memory limit")


class DockerContainerExecutor:
    """Run one fixed test argv inside a locked-down, digest-pinned image.

    This executor intentionally has no host-execution fallback. The image is an
    administrator-built test image containing Python and pytest; accepting only
    an immutable digest keeps registry tag changes outside the trust boundary.
    """

    def __init__(
        self,
        *,
        image: str,
        timeout_seconds: float,
        max_output_chars: int,
        limits: ContainerLimits | None = None,
        workspace_writable: bool = False,
        docker_path: Path | None = None,
    ):
        if not is_pinned_container_image(image):
            raise SecurityError("container image must be pinned by sha256 digest or image id")
        if timeout_seconds <= 0:
            raise ValueError("container timeout must be positive")
        if max_output_chars <= 0:
            raise ValueError("container output limit must be positive")
        self.image = image
        self.timeout_seconds = timeout_seconds
        self.max_output_chars = max_output_chars
        self.limits = limits or ContainerLimits()
        self.limits.validate()
        self.workspace_writable = workspace_writable
        self._configured_docker_path = docker_path

    def run(
        self,
        repo: Path,
        command: list[str],
        *,
        repository_allowlist: frozenset[tuple[str, ...]] | None = None,
    ) -> CommandResult:
        validate_controlled_command(command, repository_allowlist)
        workspace = self._validate_workspace(repo)
        docker = self._docker_path()
        self._require_local_daemon(docker)

        container_name = f"repopilot-test-{uuid.uuid4().hex}"
        argv = self._docker_argv(docker, workspace, command, container_name)
        started = time.monotonic()
        process: subprocess.Popen[str] | None = None
        stdout: list[str] = []
        stderr: list[str] = []
        threads: list[threading.Thread] = []
        timed_out = False
        try:
            process = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                shell=False,
                env=self._host_environment(),
                close_fds=True,
            )
            threads = [
                self._drain(process.stdout, stdout),
                self._drain(process.stderr, stderr),
            ]
            try:
                exit_code = process.wait(timeout=self.timeout_seconds)
            except subprocess.TimeoutExpired:
                timed_out = True
                exit_code = None
                process.kill()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
        except OSError as exc:
            raise ContainerUnavailableError("container runtime could not be started") from exc
        finally:
            if process is not None:
                # --rm handles normal exits. This bounded idempotent cleanup
                # also covers interruption after Docker created the workload.
                self._force_remove(docker, container_name)
            for thread in threads:
                thread.join(timeout=2)
            if process is not None:
                if process.stdout:
                    process.stdout.close()
                if process.stderr:
                    process.stderr.close()

        duration_ms = int((time.monotonic() - started) * 1000)
        if exit_code == 125:
            raise ContainerExecutionError("container runtime failed before test execution")
        return CommandResult(
            command=command,
            exit_code=exit_code,
            stdout="".join(stdout)[: self.max_output_chars],
            stderr="".join(stderr)[: self.max_output_chars],
            duration_ms=duration_ms,
            timed_out=timed_out,
        )

    def _docker_argv(
        self,
        docker: Path,
        workspace: Path,
        command: list[str],
        container_name: str,
    ) -> list[str]:
        mount_mode = "rw" if self.workspace_writable else "readonly"
        mount = f"type=bind,src={workspace},dst=/workspace,{mount_mode}"
        pytest_args = command[1:]
        return [
            str(docker),
            "run",
            "--rm",
            "--pull=never",
            f"--name={container_name}",
            "--label=repopilot.managed=true",
            "--init",
            "--network=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges=true",
            "--ipc=none",
            "--user=65532:65532",
            "--workdir=/workspace",
            f"--cpus={self.limits.cpus}",
            f"--memory={self.limits.memory_mb}m",
            f"--memory-swap={self.limits.memory_mb}m",
            f"--pids-limit={self.limits.pids}",
            "--ulimit=nofile=256:256",
            f"--tmpfs=/tmp:rw,noexec,nosuid,nodev,size={self.limits.tmpfs_mb}m,mode=1777",
            f"--mount={mount}",
            "--env=HOME=/tmp",
            "--env=LANG=C.UTF-8",
            "--env=PATH=/usr/local/bin:/usr/bin:/bin",
            "--env=PYTHONDONTWRITEBYTECODE=1",
            "--env=PYTHONHASHSEED=0",
            "--env=PYTEST_DISABLE_PLUGIN_AUTOLOAD=1",
            "--entrypoint=python",
            self.image,
            "-m",
            "pytest",
            *pytest_args,
            "-p",
            "no:cacheprovider",
            "--basetemp=/tmp/pytest",
        ]

    def _validate_workspace(self, repo: Path) -> Path:
        if repo.is_symlink():
            raise SecurityError("container workspace must not be a symlink")
        workspace = repo.resolve(strict=True)
        if not workspace.is_dir():
            raise SecurityError("container workspace is not a directory")
        if any(path.is_symlink() for path in workspace.rglob("*")):
            raise SecurityError("container workspace must not contain symlinks")
        if "," in str(workspace) or "\n" in str(workspace):
            raise SecurityError("container workspace path cannot be represented safely")
        return workspace

    def _docker_path(self) -> Path:
        if self._configured_docker_path is not None:
            return self._validate_docker_candidate(self._configured_docker_path)

        candidates = list(_DEFAULT_DOCKER_PATHS)
        if found := shutil.which("docker", path=os.defpath):
            candidates.append(Path(found))
        for candidate in candidates:
            try:
                return self._validate_docker_candidate(candidate)
            except ContainerUnavailableError:
                continue
        raise ContainerUnavailableError("Docker CLI is unavailable")

    @staticmethod
    def _validate_docker_candidate(candidate: Path) -> Path:
        try:
            resolved = candidate.resolve(strict=True)
        except OSError as exc:
            raise ContainerUnavailableError("Docker CLI is unavailable") from exc
        if not resolved.is_file() or not os.access(resolved, os.X_OK):
            raise ContainerUnavailableError("Docker CLI is unavailable")
        return resolved

    def _require_local_daemon(self, docker: Path) -> None:
        try:
            completed = subprocess.run(
                [str(docker), "info", "--format={{.ServerVersion}}"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=min(self.timeout_seconds, 5),
                shell=False,
                env=self._host_environment(),
                close_fds=True,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ContainerUnavailableError("local Docker daemon is unavailable") from exc
        if completed.returncode != 0 or not completed.stdout.strip():
            raise ContainerUnavailableError("local Docker daemon is unavailable")

    def _drain(self, stream: TextIO | None, destination: list[str]) -> threading.Thread:
        def read() -> None:
            if stream is None:
                return
            kept = 0
            while chunk := stream.read(4096):
                if kept < self.max_output_chars:
                    remaining = self.max_output_chars - kept
                    destination.append(chunk[:remaining])
                    kept += min(len(chunk), remaining)

        thread = threading.Thread(target=read, daemon=True)
        thread.start()
        return thread

    def _force_remove(self, docker: Path, container_name: str) -> None:
        try:
            subprocess.run(
                [str(docker), "rm", "--force", container_name],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
                shell=False,
                env=self._host_environment(),
                close_fds=True,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass

    @staticmethod
    def _host_environment() -> dict[str, str]:
        # Deliberately exclude HOME, API keys, Docker context/TLS variables,
        # language package variables, credential helpers, and proxy settings.
        return {"PATH": os.defpath, "LANG": "C", "LC_ALL": "C"}
