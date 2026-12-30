"""
Ожидание общей подготовки до занятия нового слота тестового исполнителя.
"""

from __future__ import annotations

import json
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

from app_logging.config import get_logger
from services.test_build_cache import cache_state, repository_cache_path
from services.test_run_recovery import INFRA_RETRY_DELAY_SECONDS
from services.test_service_pool import read_json

logger = get_logger("test_build_preparation")
NETWORK_WAIT_FILE = "network-wait.json"
CACHE_WAIT_REASON = "Ожидание подготовки общего кеша сборки репозитория"
NETWORK_WAIT_REASON = "Ожидание восстановления доступа к registry перед сборкой"


def wait_reason(
    *,
    repository_id: uuid.UUID | None,
    run_id: uuid.UUID,
    tickets: dict[str, Any],
    cache_states: dict[uuid.UUID, str] | None = None,
) -> str | None:
    if repository_id is None:
        return None
    try:
        state = read_json(repository_cache_path(repository_id) / NETWORK_WAIT_FILE)
    except (OSError, ValueError):
        state = {}
    until = state.get("retry_after") if isinstance(state, dict) else None
    now = time.time()
    if isinstance(until, (int, float)) and now < until <= now + INFRA_RETRY_DELAY_SECONDS:
        return NETWORK_WAIT_REASON
    preparing = any(
        key != str(run_id)
        and ticket.get("repository_id") == str(repository_id)
        and ticket.get("stage") == "build"
        for key, ticket in tickets.items()
    )
    if not preparing:
        return None
    states = cache_states if cache_states is not None else {}
    if repository_id not in states:
        states[repository_id] = cache_state(repository_id)
    return CACHE_WAIT_REASON if states[repository_id] != "available" else None


def postpone(repository_id: uuid.UUID) -> None:
    """
    Атомарная короткая пауза; ошибка записи не подменяет исходный сбой сборки.
    """
    temporary: Path | None = None
    try:
        directory = repository_cache_path(repository_id)
        directory.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            dir=directory,
            prefix="network-wait-",
            suffix=".tmp",
            delete=False,
        ) as stream:
            temporary = Path(stream.name)
            json.dump({"retry_after": time.time() + INFRA_RETRY_DELAY_SECONDS}, stream)
        temporary.replace(directory / NETWORK_WAIT_FILE)
    except OSError:
        logger.warning("test_build_network_wait_unavailable", repository_id=str(repository_id))
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                logger.warning(
                    "test_build_network_wait_cleanup_failed", repository_id=str(repository_id)
                )
