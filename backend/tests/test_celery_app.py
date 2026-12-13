"""
`tasks/celery_app.py` (раздел 2.1, 16.1, 20.3 ТЗ): воркер, запущенный командой
из `docker-compose.yml`, знает все задачи, beat читает расписание из БД,
сессии задач идут в свою очередь.

Регистрация проверяется в отдельном процессе: в процессе pytest модули задач
уже импортированы другими тестами, и проверка прошла бы и без `include`.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.test_seed_periodic_tasks import _load_seed_module

_BACKEND_DIR = Path(__file__).resolve().parents[1]
_PROBE = """
import json
from tasks.celery_app import celery_app
celery_app.loader.import_default_modules()
print(json.dumps({
    "tasks": sorted(name for name in celery_app.tasks if not name.startswith("celery.")),
    "beat_scheduler": celery_app.conf.beat_scheduler,
    "routes": celery_app.conf.task_routes,
    "prefetch": celery_app.conf.worker_prefetch_multiplier,
}))
"""


@pytest.fixture(scope="module")
def worker_view() -> dict[str, Any]:
    """То, что видит процесс `celery -A tasks.celery_app worker`."""
    env = {**os.environ, "REDIS_URL": "redis://localhost:1/0"}
    result = subprocess.run(
        [sys.executable, "-c", _PROBE],
        cwd=_BACKEND_DIR,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    view: dict[str, Any] = json.loads(result.stdout.strip().splitlines()[-1])
    return view


class TestRegistration:
    @pytest.mark.parametrize("name", ["run_task_session", "copy_jira_attachments_to_task"])
    def test_task_registered(self, worker_view: dict[str, Any], name: str) -> None:
        assert name in worker_view["tasks"]

    def test_every_seeded_periodic_task_registered(self, worker_view: dict[str, Any]) -> None:
        seeded = {entry[0] for entry in _load_seed_module()._SEED_TASKS}
        assert seeded <= set(worker_view["tasks"])


class TestConfig:
    def test_beat_reads_schedule_from_database(self, worker_view: dict[str, Any]) -> None:
        assert worker_view["beat_scheduler"] == "tasks.periodic_scheduler:DatabaseScheduler"

    def test_long_tasks_have_own_queues(self, worker_view: dict[str, Any]) -> None:
        """Сессии и бэкапы не занимают процессы общей очереди `celery`."""
        assert worker_view["routes"] == {
            "run_task_session": {"queue": "sessions"},
            "generate_chat_reply": {"queue": "sessions"},
            "execute_test_run": {"queue": "tests"},
            "cleanup_test_run": {"queue": "tests"},
            "backup_to_s3": {"queue": "backups"},
            "verify_s3_backup": {"queue": "backups"},
        }
        assert worker_view["prefetch"] == 1


def test_stale_recovery_does_not_wait_in_test_queue(worker_view: dict[str, Any]) -> None:
    # Без отдельного маршрута периодика попадает в стандартную очередь celery,
    # которую обслуживает служебный worker, а не занятый test-worker -Q tests.
    route = worker_view["routes"].get("recover_stale_test_runs", {})
    assert route.get("queue", "celery") == "celery"


def test_worker_unlimited_swap_is_a_compose_number() -> None:
    # Compose из docker:27.5.1-cli отклоняет строку "-1" после интерполяции:
    # invalid size: '-1'. Числовой YAML -1 поддерживается и сохраняет unlimited swap.
    compose = yaml.safe_load((_BACKEND_DIR.parent / "docker-compose.yml").read_text())
    worker = compose["services"]["test-worker"]
    assert type(worker["memswap_limit"]) is int
    assert worker["memswap_limit"] == -1
    assert worker["mem_limit"] == "${TEST_WORKER_MEMORY_LIMIT:-640m}"
