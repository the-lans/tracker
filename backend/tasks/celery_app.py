"""Инстанс Celery (раздел 2.1, 2.2 ТЗ). Брокер и backend — Redis.

Запуск (см. CLAUDE.md, раздел 4):

- ``celery -A tasks.celery_app worker -Q celery -l info`` — периодические задачи;
- ``celery -A tasks.celery_app worker -Q sessions -O fair -l info`` — сессии задач;
- ``celery -A tasks.celery_app beat -l info`` — планировщик из `periodic_tasks`.

Сессия задачи живёт часами и ждёт решения пользователя без ограничения по
времени (раздел 9.6), поэтому у неё своя очередь и свой воркер: занятые
сессиями процессы не задерживают периодические задачи (раздел 20.3).
"""

from __future__ import annotations

import os

from celery import Celery, signals

from app_logging.config import configure_logging

SESSIONS_QUEUE = "sessions"
# Раздел 20.4, 20.5: бэкап в S3 и проверка восстановления идут десятки минут —
# в своей очереди сервиса `backup-worker`, не занимая процессы `worker`.
BACKUPS_QUEUE = "backups"
BACKUP_TO_S3 = "backup_to_s3"
VERIFY_S3_BACKUP = "verify_s3_backup"
# Раздел 14.4: дневной проход воркера очереди — и по расписанию, и внеочередной.
DISPATCH_READY_TASKS = "dispatch_ready_tasks"
# Раздел 17.4: сообщение, которое воркер взял, но не подтвердил (отложенное
# продолжение после `clear_context`), Redis вернёт в очередь лишь через этот
# срок — заведомо дольше, чем второй исполнитель ждёт владения сессией
# (`services/session_heartbeat.SESSION_OWNER_WAIT_SECONDS`).
BROKER_VISIBILITY_TIMEOUT_SECONDS = 24 * 60 * 60

celery_app = Celery(
    "tracker",
    broker=os.environ["REDIS_URL"],
    backend=os.environ["REDIS_URL"],
    # Модули с задачами: без них воркер не знает ни одной задачи.
    include=[
        "tasks.session_worker",
        "tasks.chat_generation",
        "tasks.periodic",
        "tasks.jira_attachments",
        "tasks.test_runs",
        "tasks.slack",
    ],
)

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
    task_track_started=True,
    task_routes={
        "execute_test_run": {"queue": "tests"},
        "cleanup_test_run": {"queue": "tests"},
        "run_task_session": {"queue": SESSIONS_QUEUE},
        "generate_chat_reply": {"queue": SESSIONS_QUEUE},
        BACKUP_TO_S3: {"queue": BACKUPS_QUEUE},
        VERIFY_S3_BACKUP: {"queue": BACKUPS_QUEUE},
    },
    # Долгие задачи: процесс не резервирует следующие сообщения, пока занят.
    worker_prefetch_multiplier=1,
    broker_transport_options={"visibility_timeout": BROKER_VISIBILITY_TIMEOUT_SECONDS},
    # Раздел 16.1: расписание читается из таблицы `periodic_tasks`.
    beat_scheduler="tasks.periodic_scheduler:DatabaseScheduler",
    # Раздел 17.2: stdout процесса — уже JSON-строки structlog, без префикса
    # уровня и имени процесса, который Celery добавил бы перехватом stdout.
    worker_redirect_stdouts=False,
)


def _configure_structured_logging(**_kwargs: object) -> None:
    """Раздел 17.2: JSON-логи и в процессах Celery — вместо их собственной настройки."""
    configure_logging()


# Подключённый обработчик `setup_logging` заменяет настройку логирования Celery.
signals.setup_logging.connect(_configure_structured_logging)


def wake_task_dispatcher() -> None:
    """
    Раздел 14.4: слот освободился — внеочередной проход воркера очереди, не
    дожидаясь расписания. По имени, без импорта модуля задачи: его импортирует
    воркер сессий, и прямой импорт замкнул бы цикл.
    """
    celery_app.send_task(DISPATCH_READY_TASKS)
