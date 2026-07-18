from pathlib import Path

import pytest

import repopilot.config as config_module
from repopilot.config import Settings


def test_settings_reads_admin_docker_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    docker = tmp_path / "docker"
    monkeypatch.setattr(config_module, "load_dotenv", lambda *args, **kwargs: False)
    monkeypatch.setenv("REPOPILOT_DOCKER_PATH", str(docker))

    settings = Settings.from_env()

    assert settings.docker_path == docker.resolve()
