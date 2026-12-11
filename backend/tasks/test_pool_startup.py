"""
Подготовка постоянных тестовых сервисов до запуска потребителя очереди tests.
"""

import asyncio

from app_logging.config import configure_logging, get_logger
from services.test_runs import docker_command
from services.test_service_pool import ensure_persistent_services

logger = get_logger("test_pool_startup")


async def prepare() -> None:
    await ensure_persistent_services(docker_command)
    logger.info("test_service_pool_ready")


if __name__ == "__main__":
    configure_logging()
    asyncio.run(prepare())
