"""
Повторяем только подтверждённые временные сбои инфраструктуры.
"""

import errno
import re

from db.models.test_runs import TestRun

INFRA_RETRY_DELAY_SECONDS = 5
MAX_INFRA_RETRIES = 1
TRANSIENT_REASONS = {"worker_lost", "infrastructure_unavailable"}
# HTTP-код должен принадлежать сообщению о статусе, а не хешу или времени слоя.
_HTTP_AUTH_STATUS = re.compile(
    r"\b(?:http(?:/\d+(?:\.\d+)?)?|(?:response\s+)?status(?:\s+code)?)"
    r"(?:\s+|\s*[:=]\s*)(?:401|403)\b"
    r"|\bunexpected status(?: code)? from [^\r\n]*:\s*(?:401|403)\b"
)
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


def transient_infrastructure_error(
    error: BaseException, *, exit_code: int | None = None, phase: str | None = None
) -> bool:
    if isinstance(error, OSError):
        return error.errno in _TRANSIENT_ERRNOS
    message = str(error).lower()
    if phase == "build" and exit_code == 1:
        registry = any(
            part in message
            for part in (
                "failed to fetch anonymous token",
                "failed to authorize",
                "failed to resolve source metadata",
                "failed to do request",
            )
        )
        package_download = all(
            part in message
            for part in (
                "error: failed to download",
                "cause: failed to fetch:",
                "cause: client error (connect)",
            )
        )
        network = any(
            part in message
            for part in (
                "tls handshake timeout",
                "i/o timeout",
                "connection reset by peer",
                "temporary failure in name resolution",
                "network is unreachable",
                "operation timed out",
                "connection timed out",
            )
        )
        denied = _HTTP_AUTH_STATUS.search(message) is not None or any(
            part in message
            for part in (
                "unauthorized",
                "forbidden",
                "not found",
                "dockerfile parse error",
                "out of memory",
                "oomkilled",
                "exit code: 137",
            )
        )
        if (
            "failed to solve" in message
            and (registry or package_download)
            and network
            and not denied
        ):
            return True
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
