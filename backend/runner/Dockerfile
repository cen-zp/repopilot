FROM python:3.11.15-slim-bookworm

ARG PYTEST_VERSION=8.4.2

RUN python -m pip install --no-cache-dir "pytest==${PYTEST_VERSION}"

ENV HOME=/tmp \
    LANG=C.UTF-8 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONHASHSEED=0 \
    PYTEST_DISABLE_PLUGIN_AUTOLOAD=1

WORKDIR /workspace
