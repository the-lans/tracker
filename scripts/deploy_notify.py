"""
Изолированный SSH-процесс деплоя: снимок настроек, уведомления и итог.
Секреты остаются на сервере. Текущий Python-процесс и снимок настроек переживают
перезапись checkout и остановку приложения. Состояние отправок хранится на диске.
"""

from __future__ import annotations

import fcntl
import http.client
import importlib.util
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, TextIO

SNAPSHOT_TIMEOUT_SECONDS = 20
REQUEST_TIMEOUT_SECONDS = 10
HEALTH_TIMEOUT_SECONDS = 300
HEALTH_POLL_SECONDS = 10
MAX_INDEX_BYTES = 2_000_000
STATE_LOCK_TIMEOUT_SECONDS = 5
MAX_CONTEXT_BYTES = 65536
MAX_COMMIT_CHARS = 16000
MAX_CONTEXT_FIELD_CHARS = 512
PRIVATE_DIRECTORY_MODE = 0o700
PRIVATE_FILE_MODE = 0o600
PRIVATE_UMASK = 0o077
EXIT_UNCHANGED = 3
STDOUT_FILENO = 1
STDERR_FILENO = 2

STATE_DIRECTORY = Path(".deploy/notifications")
PREVIOUS_REF_FILE = Path(".deploy/previous_ref")
INSTALL_SCRIPT = Path("deploy/install.sh")
LOGGING_OVERRIDE = "services:\n  backend:\n    logging: !override\n      driver: none\n"
MANAGED_MARKER = "[deploy-managed]"
RESULT_MARKER = "[deploy-result] "
EXIT_MARKER = "[deploy-exit] "
WAITING_MARKER = "[install.sh] [deploy-event] waiting"
STAGE_MARKER = "[install.sh] [deploy-stage] "
ERROR_MARKER = "[install.sh] Ошибка:"
_SHA_PATTERN = re.compile(r"[0-9a-f]{40}")
_RUN_ID_PATTERN = re.compile(r"[0-9]{1,30}")
_RUN_ATTEMPT_PATTERN = re.compile(r"[0-9]{1,10}")
_DOMAIN_PATTERN = re.compile(r"[a-zA-Z0-9.-]+")
_EXIT_PATTERN = re.compile(r"\[deploy-exit\] -?[0-9]+")

_ERROR_MARKERS = (
    ("не завершились за", "Активные сессии не завершились за отведённое время"),
    ("не удалось проверить выполняемую работу", "Не удалось проверить активные сессии"),
    ("не удалось получить код", "Не удалось получить код из репозитория"),
    ("не входит в историю", "Целевая версия не входит в историю main"),
    ("мешают локальные правки", "Переходу на релиз мешают локальные изменения сервера"),
    ("не знает ревизию БД", "Версия несовместима с текущей схемой БД"),
)
_STAGE_ERRORS = {
    "Сборка образов": "Не удалось собрать Docker-образы",
    "Миграции БД": "Не удалось применить миграции БД",
    "Резервная копия БД": "Не удалось создать резервную копию БД",
    "Запуск приложения": "Не удалось запустить сервисы приложения",
    "Проверка сервисов": "Сервисы приложения не прошли проверку",
    "Запуск инфраструктуры": "Не удалось запустить PostgreSQL или Redis",
    "Получение кода": "Не удалось подготовить код целевого релиза",
    "Приостановка ожидающих сессий": "Не удалось приостановить ожидающие сессии",
    "Восстановление сессий": "Не удалось восстановить ожидающие сессии",
}

RUNTIME_ROOT = Path(__file__).resolve().parents[1]
ROOT = Path(os.environ.get("TRACKER_INSTALL_DIR", str(RUNTIME_ROOT)))
DEPLOYMENT_LOCK_FD: int | None = None
# Загружаем до checkout: при откате старое дерево может не содержать модуль.
_spec = importlib.util.spec_from_file_location(
    "deploy_templates", RUNTIME_ROOT / "backend/services/deploy_templates.py"
)
assert _spec and _spec.loader
_templates = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_templates)

# Клиент также загружается до checkout и не зависит от окружения приложения.
_client_spec = importlib.util.spec_from_file_location(
    "telegram_client", RUNTIME_ROOT / "backend/clients/telegram.py"
)
assert _client_spec and _client_spec.loader
_telegram = importlib.util.module_from_spec(_client_spec)
_client_spec.loader.exec_module(_telegram)

_SNAPSHOT = '''
import asyncio
import json
from sqlalchemy import text
from db.session import async_session_factory
from services.crypto import decrypt
async def main() -> None:
    async with async_session_factory() as session:
        query = """SELECT deploy_telegram_enabled, deploy_telegram_waiting_enabled,
            deploy_telegram_channel, deploy_telegram_token_encrypted,
            deploy_telegram_templates FROM system_settings WHERE id=1"""
        row = (await session.execute(text(query))).mappings().first()
        if not row:
            print('{}')
            return
        value = dict(row)
        encrypted = value.pop('deploy_telegram_token_encrypted')
        value['token'] = decrypt(encrypted) if encrypted else ''
        print(json.dumps(value))
asyncio.run(main())
'''


def snapshot() -> dict[str, Any]:
    # Только этот одноразовый контейнер не журналирует stdout со снимком секрета.
    with tempfile.TemporaryDirectory(prefix="tracker-notify-") as temporary:
        override = Path(temporary) / "logging.yml"
        override.write_text(LOGGING_OVERRIDE)
        # Compose сам разрешает COMPOSE_FILE из окружения и .env, а также пути.
        resolved = subprocess.run(
            ["docker", "compose", "config", "--format", "json"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=SNAPSHOT_TIMEOUT_SECONDS,
            check=True,
        )
        configuration = Path(temporary) / "compose.json"
        configuration.touch(mode=PRIVATE_FILE_MODE)
        configuration.write_text(resolved.stdout)
        compose = ["docker", "compose", "-f", str(configuration), "-f", str(override)]
        result = subprocess.run(
            [
                *compose,
                "run",
                "--rm",
                "--no-deps",
                "-T",
                "--entrypoint",
                "python",
                "backend",
                "-c",
                _SNAPSHOT,
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=SNAPSHOT_TIMEOUT_SECONDS,
            check=False,
        )
    if result.returncode:
        print("[уведомления] Настройки недоступны; доставка пропущена", flush=True)
        return {}
    return dict(json.loads(result.stdout))


def deployment_key(context: dict[str, str]) -> str:
    return context["RUN_ID"] + "-" + context.get("RUN_ATTEMPT", "1")


class Sender:
    def __init__(self, context: dict[str, str], config: dict[str, Any], directory: Path) -> None:
        self.context = context
        self.config = config
        self.path = directory / (deployment_key(context) + ".sqlite3")

    def send(self, event: str) -> None:
        try:
            self._send(event)
        except Exception:  # noqa: BLE001 — сбой уведомления никогда не меняет результат деплоя
            print("[уведомления] Событие не отправлено", flush=True)

    def _send(self, event: str) -> None:
        config = self.config
        if (
            not config.get("deploy_telegram_enabled")
            or not config.get("token")
            or not config.get("deploy_telegram_channel")
        ):
            return
        if event == "waiting" and not config.get("deploy_telegram_waiting_enabled"):
            return
        # Транзакция фиксируется до HTTP: потерянный ответ не приводит к дублю.
        self.path.parent.mkdir(mode=PRIVATE_DIRECTORY_MODE, parents=True, exist_ok=True)
        key = "final" if event in ("success", "failure") else event
        if key not in ("start", "waiting", "final"):
            return
        with (
            closing(sqlite3.connect(self.path, timeout=STATE_LOCK_TIMEOUT_SECONDS)) as state,
            state,
        ):
            os.chmod(self.path, PRIVATE_FILE_MODE)
            state.execute("CREATE TABLE IF NOT EXISTS events (name TEXT PRIMARY KEY)")
            claimed = state.execute("INSERT OR IGNORE INTO events VALUES (?)", (key,))
            if claimed.rowcount == 0:
                return
        # PRIMARY KEY и три допустимых имени ограничивают доставку тремя событиями.
        self._deliver(event)

    def _deliver(self, event: str) -> None:
        config = self.config
        try:
            templates = config.get("deploy_telegram_templates") or _templates.DEFAULT_TEMPLATES
            message = _templates.render_template(templates[event], self.context)
            client = _telegram.TelegramClient(config["token"], timeout=REQUEST_TIMEOUT_SECONDS)
            client.send_message(config["deploy_telegram_channel"], message)
        except (OSError, ValueError, KeyError, _telegram.TelegramError):
            print("[уведомления] Не удалось доставить сообщение", flush=True)


def verify(sha: str, domain: str, timeout: int = HEALTH_TIMEOUT_SECONDS) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        try:
            with urllib.request.urlopen(
                f"https://{domain}/api/health", timeout=REQUEST_TIMEOUT_SECONDS
            ) as result:
                health = json.load(result)
                version = health.get("version") if isinstance(health, dict) else None
            with urllib.request.urlopen(
                f"https://{domain}/", timeout=REQUEST_TIMEOUT_SECONDS
            ) as result:
                index = result.read(MAX_INDEX_BYTES).decode()
            if version == sha and '<div id="root">' in index:
                return True
        except (OSError, ValueError, http.client.HTTPException):
            pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(HEALTH_POLL_SECONDS)


def update(args: list[str], sender: Sender | None = None) -> int:
    installer = (
        RUNTIME_ROOT / INSTALL_SCRIPT
        if ROOT != RUNTIME_ROOT and os.environ.get("TRACKER_INSTALL_DIR")
        else ROOT / INSTALL_SCRIPT
    )
    process = subprocess.Popen(
        [str(installer), *args],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        pass_fds=() if DEPLOYMENT_LOCK_FD is None else (DEPLOYMENT_LOCK_FD,),
    )
    assert process.stdout
    with process.stdout:
        for line in process.stdout:
            print(line, end="", flush=True)
            if sender and line.strip() == WAITING_MARKER:
                sender.context.update(STAGE="Ожидание активных сессий", STATUS="Выполнение")
                sender.send("waiting")
            if sender and line.startswith(STAGE_MARKER):
                sender.context["STAGE"] = line[len(STAGE_MARKER) :].strip()
            if sender and line.startswith(ERROR_MARKER):
                # Берём только известные причины; динамические части логов могут содержать секреты.
                for marker, summary in _ERROR_MARKERS:
                    if marker in line:
                        sender.context["ERROR_SUMMARY"] = summary
                        break
    return process.wait()


def run(
    context: dict[str, str],
    args: list[str],
    config: dict[str, Any],
    *,
    recovery: bool = False,
    previous: str | None = None,
) -> int:
    sender = Sender(context, config, ROOT / STATE_DIRECTORY)
    sender.send("start")
    already_restored = False
    try:
        if recovery:
            code = 1
            context["STAGE"] = "Восстановление прерванного обновления"
            context["ERROR_SUMMARY"] = "Предыдущий процесс обновления был прерван"
            already_restored = bool(previous) and verify(
                previous or "", context["DOMAIN"], timeout=0
            )
            if already_restored:
                context["ERROR_SUMMARY"] += "; предыдущая версия работоспособна"
        else:
            code = update(args, sender)
    except (OSError, subprocess.SubprocessError):
        code = 1
        context["ERROR_SUMMARY"] = "Не удалось выполнить этап обновления"
    failed_stage = context["STAGE"]
    if code == 0:
        context["STAGE"] = "Проверка работоспособности"
        failed_stage = context["STAGE"]
        print("[деплой] Проверка HTTPS, SHA и фронтенда", flush=True)
        if not verify(context["COMMIT_SHA"], context["DOMAIN"]):
            code = 1
            context["ERROR_SUMMARY"] = (
                "Проверка HTTPS, SHA релиза или фронтенда не прошла за "
                f"{HEALTH_TIMEOUT_SECONDS} секунд"
            )
    context["STATUS"] = "Ошибка" if code else "Успех"
    if code:
        context["FAILED_STAGE"] = failed_stage
        context["ERROR_SUMMARY"] = context.get("ERROR_SUMMARY") or _failure_summary(
            code, failed_stage
        )
        if code != EXIT_UNCHANGED and not already_restored:
            context["ROLLBACK_RESULT"] = _rollback(context, previous)
    else:
        context["STAGE"] = "Проверка работоспособности завершена"
    sender.send("failure" if code else "success")
    _report_result(context)
    return code


def _failure_summary(code: int, stage: str) -> str:
    if code == EXIT_UNCHANGED:
        return "Обновление отменено до смены версии; сервер не изменён"
    return _STAGE_ERRORS.get(
        stage, "Не удалось выполнить этап обновления; подробности в журнале CI"
    )


def _rollback(context: dict[str, str], previous: str | None) -> str:
    try:
        previous = previous or (ROOT / PREVIOUS_REF_FILE).read_text().strip()
        if not _SHA_PATTERN.fullmatch(previous) or previous == context["COMMIT_SHA"]:
            raise ValueError("Нет предыдущей версии")
        rollback = update(["--update", "--ref", previous])
        ok = rollback == 0 and verify(previous, context["DOMAIN"])
        result = ("Успешно: " if ok else "Ошибка: ") + previous
        print("[деплой] Откат: " + result, flush=True)
        return result
    except (OSError, ValueError):
        return "Откат не выполнен: предыдущая версия недоступна"


def _report_result(context: dict[str, str]) -> None:
    print(
        RESULT_MARKER
        + json.dumps(
            {
                "stage": context["STAGE"],
                "status": context["STATUS"],
                "rollback": context.get("ROLLBACK_RESULT") or "Не выполнялся",
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    # Маркер подтверждает выполнение проверки и отката, а не только поддержку протокола.
    print(MANAGED_MARKER, flush=True)


def _read_context(raw: bytes, args: list[str]) -> dict[str, str]:
    if len(raw) > MAX_CONTEXT_BYTES:
        raise ValueError("Слишком большой контекст")
    context = json.loads(raw)
    if not isinstance(context, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in context.items()
    ):
        raise ValueError("Некорректный контекст")
    if not _RUN_ID_PATTERN.fullmatch(context["RUN_ID"]) or not _RUN_ATTEMPT_PATTERN.fullmatch(
        context.get("RUN_ATTEMPT", "1")
    ):
        raise ValueError("Некорректный запуск")
    if not _DOMAIN_PATTERN.fullmatch(context["DOMAIN"]):
        raise ValueError("Некорректный домен")
    sha = args[args.index("--ref") + 1]
    if context["COMMIT_SHA"] != sha or not _SHA_PATTERN.fullmatch(sha):
        raise ValueError("SHA контекста не совпадает с релизом")
    context = {
        k: v[: MAX_COMMIT_CHARS if k == "COMMIT_MESSAGE" else MAX_CONTEXT_FIELD_CHARS]
        for k, v in context.items()
    }
    context.update(
        STAGE="Подготовка обновления",
        STATUS="Начало",
        FAILED_STAGE="",
        ERROR_SUMMARY="",
        ROLLBACK_RESULT="",
    )
    return context


def _cached_result(result_file: Path, log_file: Path) -> int | None:
    if result_file.exists():
        return int(result_file.read_text())
    result = None
    if log_file.exists():
        for line in log_file.read_text().splitlines():
            if _EXIT_PATTERN.fullmatch(line):
                result = int(line.split()[-1])
    return result


def _previous_ref(started: Path) -> tuple[bool, str]:
    if started.exists():
        return True, started.read_text().strip()
    previous = subprocess.check_output(
        ["git", "-C", str(ROOT), "rev-parse", "HEAD"],
        text=True,
    ).strip()
    if not _SHA_PATTERN.fullmatch(previous):
        raise ValueError("Не определена предыдущая версия")
    pending = started.with_suffix(".started-tmp")
    pending.write_text(previous)
    pending.replace(started)
    return False, previous


@contextmanager
def _capture_output(log_file: Path) -> Iterator[None]:
    original_stdout = os.dup(STDOUT_FILENO)
    original_stderr = os.dup(STDERR_FILENO)
    try:
        with log_file.open("a", encoding="utf-8") as output:
            sys.stdout.flush()
            sys.stderr.flush()
            os.dup2(output.fileno(), STDOUT_FILENO)
            os.dup2(output.fileno(), STDERR_FILENO)
            yield
    finally:
        sys.stdout.flush()
        sys.stderr.flush()
        os.dup2(original_stdout, STDOUT_FILENO)
        os.dup2(original_stderr, STDERR_FILENO)
        os.close(original_stdout)
        os.close(original_stderr)


def _store_result(result_file: Path, result: int) -> None:
    print(f"{EXIT_MARKER}{result}", flush=True)
    try:
        temporary = result_file.with_suffix(".tmp")
        temporary.write_text(str(result))
        temporary.replace(result_file)
    except OSError:
        print("[уведомления] Результат сохранён только в журнале", flush=True)


def _run_logged(
    context: dict[str, str],
    args: list[str],
    log_file: Path,
    started: Path,
    result_file: Path,
) -> int:
    recovery, previous = _previous_ref(started)
    # Закрытие SSH stdout и SIGHUP не должны прервать обновление.
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    with _capture_output(log_file):
        try:
            config = snapshot()
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            config = {}
            print("[уведомления] Настройки недоступны; доставка пропущена", flush=True)
        result = run(context, args, config, recovery=recovery, previous=previous)
        _store_result(result_file, result)
    try:
        sys.stdout.write(log_file.read_text())
        sys.stdout.flush()
    except BrokenPipeError:
        # Повторное подключение воспроизведёт результат без нового деплоя.
        sys.stdout = open(os.devnull, "w")
    return result


def _locked_attempt(context: dict[str, str], args: list[str], directory: Path, lock: TextIO) -> int:
    key = deployment_key(context)
    result_file = directory / (key + ".result")
    log_file = directory / (key + ".log")
    started = directory / (key + ".started")
    with lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        cached_result = _cached_result(result_file, log_file)
        if cached_result is not None:
            if log_file.exists():
                sys.stdout.write(log_file.read_text())
            print(MANAGED_MARKER, flush=True)
            return cached_result
        return _run_logged(context, args, log_file, started, result_file)


def _attempt(context: dict[str, str], args: list[str]) -> int:
    directory = ROOT / STATE_DIRECTORY
    try:
        directory.mkdir(mode=PRIVATE_DIRECTORY_MODE, parents=True, exist_ok=True)
        lock = (directory / (deployment_key(context) + ".lock")).open("a+")
    except OSError:
        print("[уведомления] Хранилище событий недоступно; доставка отключена", flush=True)
        return run(context, args, {})
    return _locked_attempt(context, args, directory, lock)


def main() -> int:
    global DEPLOYMENT_LOCK_FD
    os.umask(PRIVATE_UMASK)
    args = sys.argv[1:]
    context = _read_context(sys.stdin.buffer.read(MAX_CONTEXT_BYTES + 1), args)
    # Блокировка обязательна даже при недоступности необязательного журнала событий.
    directory = ROOT / ".deploy"
    directory.mkdir(mode=PRIVATE_DIRECTORY_MODE, parents=True, exist_ok=True)
    with (directory / "deployment.lock").open("a+") as deployment_lock:
        fcntl.flock(deployment_lock, fcntl.LOCK_EX)
        DEPLOYMENT_LOCK_FD = deployment_lock.fileno()
        try:
            return _attempt(context, args)
        finally:
            DEPLOYMENT_LOCK_FD = None


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        print(
            "Ошибка механизма деплоя; подробности доступны в журнале этапов",
            file=sys.stderr,
        )
        sys.exit(1)
