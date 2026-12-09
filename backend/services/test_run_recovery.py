"""Повторяем только подтверждённые временные сбои инфраструктуры."""

import errno

from db.models.test_runs import TestRun

INFRA_RETRY_DELAY_SECONDS = 5
MAX_INFRA_RETRIES = 1
TRANSIENT_REASONS = {"worker_lost", "infrastructure_unavailable"}
_TRANSIENT_ERRNOS = {
    errno.ECONNRESET,
    errno.ECONNREFUSED,
    errno.ETIMEDOUT,
    errno.EPIPE,
    errno.EHOSTUNREACH,
    errno.ENETUNREACH,
}
_DOCKER_CONNECTION_ERRORS = (
    "cannot connect to the docker daemon",
    "error during connect:",
    "error response from daemon: connection reset by peer",
)


def transient_infrastructure_error(error: BaseException, *, exit_code: int | None = None) -> bool:
    if isinstance(error, OSError):
        return error.errno in _TRANSIENT_ERRNOS
    # Текст упавшего теста не является доказательством сбоя Docker.
    return exit_code == 125 and any(
        part in str(error).lower() for part in _DOCKER_CONNECTION_ERRORS
    )


def can_retry(run: TestRun) -> bool:
    return (
        run.status == "ci_error"
        and run.termination_reason in TRANSIENT_REASONS
        and not run.cancel_requested
        and len(run.profile.get("infrastructure_attempts", [])) < MAX_INFRA_RETRIES
    )
