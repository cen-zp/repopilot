from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


@dataclass(slots=True)
class Settings:
    backend_dir: Path
    sample_repo: Path
    data_dir: Path
    database_path: Path
    repositories_file: Path | None = None
    docker_path: Path | None = None
    openai_api_key: str | None = None
    openai_model: str = "gpt-5-mini"
    deepseek_api_key: str | None = None
    deepseek_model: str = "deepseek-v4-flash"
    deepseek_base_url: str = "https://api.deepseek.com"
    model_provider: str = "auto"
    agent_timeout_seconds: float = 30.0
    test_timeout_seconds: float = 30.0
    max_iterations: int = 2
    max_output_chars: int = 30_000
    worker_enabled: bool = True
    worker_poll_seconds: float = 0.2
    worker_lease_seconds: float = 120.0
    paid_evaluations_enabled: bool = False

    @classmethod
    def from_env(cls) -> "Settings":
        backend_dir = Path(__file__).resolve().parents[1]
        load_dotenv(backend_dir.parent / ".env")
        data_dir = Path(os.getenv("REPOPILOT_DATA_DIR", backend_dir / "data")).resolve()
        return cls(
            backend_dir=backend_dir,
            sample_repo=(backend_dir.parent / "sample_repo").resolve(),
            data_dir=data_dir,
            database_path=Path(os.getenv("REPOPILOT_DB_PATH", data_dir / "repopilot.db")).resolve(),
            repositories_file=(
                Path(value).expanduser().resolve()
                if (value := os.getenv("REPOPILOT_REPOSITORIES_FILE"))
                else None
            ),
            docker_path=(
                Path(value).expanduser().resolve()
                if (value := os.getenv("REPOPILOT_DOCKER_PATH"))
                else None
            ),
            openai_api_key=os.getenv("OPENAI_API_KEY") or None,
            openai_model=os.getenv("OPENAI_MODEL", "gpt-5-mini"),
            deepseek_api_key=os.getenv("DEEPSEEK_API_KEY") or None,
            deepseek_model=os.getenv("DEEPSEEK_MODEL", "deepseek-v4-flash"),
            deepseek_base_url=os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com"),
            model_provider=os.getenv("MODEL_PROVIDER", "auto").lower(),
            agent_timeout_seconds=float(os.getenv("AGENT_TIMEOUT_SECONDS", "30")),
            test_timeout_seconds=float(os.getenv("TEST_TIMEOUT_SECONDS", "30")),
            max_iterations=int(os.getenv("MAX_WORKFLOW_ITERATIONS", "2")),
            max_output_chars=int(os.getenv("MAX_OUTPUT_CHARS", "30000")),
            worker_enabled=os.getenv("WORKER_ENABLED", "true").lower() not in {"0", "false", "no"},
            worker_poll_seconds=float(os.getenv("WORKER_POLL_SECONDS", "0.2")),
            worker_lease_seconds=float(os.getenv("WORKER_LEASE_SECONDS", "120")),
            paid_evaluations_enabled=os.getenv(
                "ALLOW_PAID_EVALUATIONS", "false"
            ).lower()
            in {"1", "true", "yes"},
        )

    def prepare(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        if not self.sample_repo.is_dir():
            raise RuntimeError(f"Bundled sample repository is missing: {self.sample_repo}")
