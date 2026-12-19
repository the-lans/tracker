"""
Общая постановка проверок: источник запроса не определяет исполнителя.
"""

from abc import ABC, abstractmethod
from typing import Any

from db.models.test_runs import TestRun
from services.test_run_results import ACTIVE_RUN_STATUSES


class TestExecutor(ABC):
    @abstractmethod
    def task(self) -> Any:
        """Celery-задача конкретного исполнителя."""

    def enqueue(self, run: TestRun) -> None:
        if run.status in ACTIVE_RUN_STATUSES:
            self.task().delay(str(run.id))


class TrackerTestExecutor(TestExecutor):
    def task(self) -> Any:
        from tasks.test_runs import execute_test_run

        return execute_test_run


class GitlabTestExecutor(TestExecutor):
    def task(self) -> Any:
        from tasks.test_runs import observe_gitlab_test

        return observe_gitlab_test


def dispatch_test(run: TestRun) -> None:
    executor = GitlabTestExecutor() if run.provider == "gitlab" else TrackerTestExecutor()
    executor.enqueue(run)
