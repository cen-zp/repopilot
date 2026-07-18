.PHONY: setup setup-models setup-openai runner-image api worker web test build e2e eval

UV_CACHE_DIR ?= $(CURDIR)/.cache/uv
NPM_CONFIG_CACHE ?= $(CURDIR)/.cache/npm
RUNNER_IMAGE_TAG ?= repopilot-pytest-runner:local

setup:
	cd backend && UV_CACHE_DIR="$(UV_CACHE_DIR)" uv sync --extra dev
	cd frontend && npm_config_cache="$(NPM_CONFIG_CACHE)" npm install --ignore-scripts --no-audit --no-fund

setup-models:
	cd backend && UV_CACHE_DIR="$(UV_CACHE_DIR)" uv sync --extra dev --extra openai

setup-openai: setup-models

runner-image:
	docker build -t "$(RUNNER_IMAGE_TAG)" backend/runner
	docker image inspect "$(RUNNER_IMAGE_TAG)" --format 'Use this immutable container_image: {{.Id}}'

api:
	cd backend && UV_CACHE_DIR="$(UV_CACHE_DIR)" uv run uvicorn repopilot.main:app --host 127.0.0.1 --port 8000

worker:
	cd backend && UV_CACHE_DIR="$(UV_CACHE_DIR)" uv run python -m repopilot.worker_process

web:
	cd frontend && npm run dev

test:
	cd backend && UV_CACHE_DIR="$(UV_CACHE_DIR)" uv run pytest

build:
	cd frontend && npm run build

e2e:
	cd frontend && npm run e2e

eval:
	python3 evaluation/run_eval.py
