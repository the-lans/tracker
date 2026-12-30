# Контейнер сессии — окружение процесса Claude Code CLI задачи (раздел 2.1,
# 19.3 ТЗ). Воркер сессий запускает его через обёртку backend/session_cli.py:
# монтирование каталогов задачи, лимиты, сеть и белый список переменных
# задаёт `docker run`, не образ.
# Go, uv и golangci-lint берутся из официальных образов: версии закреплены
# тегами, dependabot (docker) обновляет их вместе с базовым образом.
FROM python:3.14-slim AS test-python
FROM golang:1.27.5-bookworm AS go
RUN GOBIN=/tools go install github.com/t-yuki/gocover-cobertura@aaee18c8195c3f2d90e5ef80ca918d265463842a
FROM golangci/golangci-lint:v2.16.0 AS golangci-lint
FROM ghcr.io/astral-sh/uv:0.14.0 AS uv

FROM python:3.12-slim

# Инструменты, которыми агент работает в репозиториях задачи.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        git openssh-client ripgrep procps curl ca-certificates nodejs npm \
        build-essential pkg-config default-libmysqlclient-dev libpq-dev \
        libssl-dev libffi-dev gettext postgresql-client default-mysql-client redis-tools \
    && rm -rf /var/lib/apt/lists/*

# Go, golangci-lint и uv для проверок кода в репозиториях задачи
# (build-essential — cgo для `go test -race`). Docker в контейнер сессии не
# ставится: без docker.sock (раздел 19.3 ТЗ) он не работает.
COPY --from=test-python /usr/local/bin/python3.14 /usr/local/bin/python3.14
COPY --from=test-python /usr/local/lib/python3.14 /usr/local/lib/python3.14
COPY --from=test-python /usr/local/include/python3.14 /usr/local/include/python3.14
COPY --from=test-python /usr/local/lib/libpython3.14.so* /usr/local/lib/
RUN ldconfig
COPY --from=go /tools/gocover-cobertura /usr/local/bin/gocover-cobertura
COPY --from=go /usr/local/go /usr/local/go
COPY --from=golangci-lint /usr/bin/golangci-lint /usr/local/bin/golangci-lint-v2
COPY --from=uv /uv /uvx /usr/local/bin/
ENV PATH="/usr/local/go/bin:${PATH}" GOPATH=/tmp/go GOCACHE=/tmp/go-cache

# CLI — тот, что встроен в claude-agent-sdk той же версии, что у воркера
# (backend/pyproject.toml; совпадение проверяет tests/test_dependency_versions.py).
ARG CLAUDE_AGENT_SDK_VERSION=0.2.205
ARG CODEX_SDK_VERSION=0.180.0
RUN pip install --no-cache-dir "PyYAML==6.0.3" "claude-agent-sdk==${CLAUDE_AGENT_SDK_VERSION}" \
    && ln -s "$(python -c 'import claude_agent_sdk, pathlib; print(pathlib.Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude")')" /usr/local/bin/claude

WORKDIR /tmp

RUN pip install --no-cache-dir "openai-codex==${CODEX_SDK_VERSION}" \
    && ln -s "$(python -c 'import importlib.resources; print(importlib.resources.files("codex_cli_bin") / "bin" / "codex")')" /usr/local/bin/codex
COPY policy_hook.py /opt/tracker/policy_hook.py
COPY codex-requirements.toml /etc/codex/requirements.toml

# Доступы пользователей при сборке не используются. Пакет закреплён lock-файлом.
COPY twg.lock.json install_twg.py /opt/tracker-twg-installer/
RUN python /opt/tracker-twg-installer/install_twg.py
ENV TWG_AGENT_DEFAULTS=1 TWG_CONFIG_DIR=/tmp/twg

# Project dependencies stay isolated and are installed from each repository lockfile.
COPY prepare-python /usr/local/bin/tracker-prepare-python
COPY golangci-lint /usr/local/bin/golangci-lint
RUN chmod 755 /usr/local/bin/tracker-prepare-python /usr/local/bin/golangci-lint
