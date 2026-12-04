# Единая команда проверки проекта: линт, тайпчек и тесты для backend и
# frontend (см. CLAUDE.md, раздел 4). `make check` возвращает ненулевой код
# выхода при любой ошибке любого из шагов.

PYTHON ?= python3.12
BACKEND_DIR := backend
FRONTEND_DIR := frontend
BACKEND_VENV := $(BACKEND_DIR)/.venv
BACKEND_VENV_MARKER := $(BACKEND_VENV)/.installed
FRONTEND_MODULES_MARKER := $(FRONTEND_DIR)/node_modules/.installed

.PHONY: check check-backend check-frontend \
	backend-lint backend-typecheck backend-test backend-lock backend-dependencies backend-versions \
	frontend-lint frontend-typecheck frontend-test \
	audit backend-audit frontend-audit \
	clean

check: check-backend check-frontend
	@echo "OK: все проверки backend и frontend прошли."

check-backend: backend-dependencies backend-lint backend-typecheck backend-test

check-frontend: frontend-lint frontend-typecheck frontend-test

# --- backend ---

$(BACKEND_VENV_MARKER): $(BACKEND_DIR)/pyproject.toml $(BACKEND_DIR)/requirements.txt
	$(PYTHON) -m venv $(BACKEND_VENV)
	$(BACKEND_VENV)/bin/pip install --upgrade pip -q
	$(BACKEND_VENV)/bin/pip install -c $(BACKEND_DIR)/requirements.txt -e "$(BACKEND_DIR)[dev]" -q
	touch $(BACKEND_VENV_MARKER)

# Один набор прямых и транзитивных зависимостей для локальной среды и CI.
backend-dependencies: $(BACKEND_VENV_MARKER)
	$(BACKEND_VENV)/bin/python -m pip check

backend-versions: $(BACKEND_VENV_MARKER)
	$(BACKEND_VENV)/bin/python -m pip freeze --exclude-editable

# uv нужен только при явном обновлении lock-файла, а не для установки/CI.
backend-lock:
	uv pip compile $(BACKEND_DIR)/pyproject.toml --extra dev --universal --python-version 3.12 --upgrade \
		--output-file $(BACKEND_DIR)/requirements.txt --custom-compile-command 'make backend-lock'

# ../alembic/env.py и ../scripts/ — обычный код вне backend/, проверяется
# вместе с ним. Остальное в alembic/ (versions/*.py) — сгенерированные Alembic
# миграции, их не линтим: шаблон script.py.mako сам импортирует op/sa и Union,
# даже когда конкретная миграция их не использует (как эта, пустая) — ruff
# закономерно ругался бы на unused-import в каждой второй миграции.
backend-lint: $(BACKEND_VENV_MARKER)
	cd $(BACKEND_DIR) && .venv/bin/ruff check . ../alembic/env.py ../scripts

backend-typecheck: $(BACKEND_VENV_MARKER)
	cd $(BACKEND_DIR) && .venv/bin/mypy . ../alembic/env.py ../scripts

# Раздел 21.3 ТЗ: покрытие бизнес-логики (services/) — не ниже 85%,
# ниже — `make check` падает.
SERVICES_COVERAGE_MIN = 85

backend-test: $(BACKEND_VENV_MARKER)
	cd $(BACKEND_DIR) && .venv/bin/pytest --cov=services --cov-report= \
		--cov-fail-under=$(SERVICES_COVERAGE_MIN)

# --- frontend ---

$(FRONTEND_MODULES_MARKER): $(FRONTEND_DIR)/package.json
	cd $(FRONTEND_DIR) && npm install
	touch $(FRONTEND_MODULES_MARKER)

frontend-lint: $(FRONTEND_MODULES_MARKER)
	cd $(FRONTEND_DIR) && npm run lint

frontend-typecheck: $(FRONTEND_MODULES_MARKER)
	cd $(FRONTEND_DIR) && npm run typecheck

frontend-test: $(FRONTEND_MODULES_MARKER)
	cd $(FRONTEND_DIR) && npm test

# --- уязвимости зависимостей ---

# Известные уязвимости зависимостей backend (с dev) и frontend (уровень high и
# выше). Не входит в `make check`: новая уязвимость в чужом пакете не должна
# останавливать работу — CI запускает её отдельно (.github/workflows/security.yml).
NPM_AUDIT_LEVEL = high

audit: backend-audit frontend-audit

backend-audit: $(BACKEND_VENV_MARKER)
	cd $(BACKEND_DIR) && .venv/bin/pip-audit --skip-editable --progress-spinner off

frontend-audit: $(FRONTEND_MODULES_MARKER)
	cd $(FRONTEND_DIR) && npm audit --audit-level=$(NPM_AUDIT_LEVEL)

# --- прочее ---

clean:
	rm -rf $(BACKEND_VENV) $(FRONTEND_DIR)/node_modules
