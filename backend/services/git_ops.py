"""
Git-провижининг репозиториев задачи (этап 4 плана реализации).

ТЗ разделы: 1.2 (сценарии 1, 10), 3.1 (`task_repositories`), 14
(`rebase_conflict`), 19.3 (изоляция — здесь применимо только "монтируется
директория репозиториев текущей задачи", сетевая изоляция относится к
скрипт-нодам, раздел 11.4).

Учётные данные Git хранятся в БД зашифрованными (`services/crypto`) и
не попадают на диск постоянно — на время каждой git-операции секрет
пишется во временный файл с правами 0600 и передаётся `git` через
``GIT_SSH_COMMAND`` или HTTPS askpass и удаляется сразу после операции.

Рабочую директорию меняют агент и script-ноды, поэтому git воркера не
исполняет ничего из репозитория (раздел 19.3, решение №22 плана): хуки и
`fsmonitor` отключены параметрами командной строки, системный и глобальный
конфиг не читаются. Авторизованные операции агента и автоматический push
используют доверенную копию метаданных с origin из БД, без локального конфига
и хуков агента. Для прежних локальных операций конфиг сводится к белому списку.
"""

from __future__ import annotations

import asyncio
import os
import re
import signal
import sys
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from app_logging.config import get_logger
from db.models.enums import RepositoryRole
from db.models.repositories import GitCredential, Repository
from db.models.tasks import TaskRepository
from services.crypto import decrypt
from services.errors import ExternalServiceError, ValidationError
from services.git_credentials import HTTPS_TOKEN_KIND, git_host
from services.git_snapshot import GitSnapshot
from services.git_ssh import (
    HOST_KEY_REJECTED_MESSAGE,
    host_key_rejected,
    remember_host_keys,
    ssh_command,
    write_known_hosts,
)
from services.repository_validation import validate_branch_name
from services.task_codes import validate_task_code

logger = get_logger("git_ops")

_HEAD_REF_PREFIX = "refs/heads/"
# `git ls-remote --symref`: строка `ref: refs/heads/<ветка>\tHEAD` — ветка HEAD сервера.
_SYMREF_PREFIX = "ref: "
_SYMREF_TARGET = "HEAD"

_KEY_FILE_MODE = 0o600
_HELPER_FILE_MODE = 0o700
_GIT_CHECK_TIMEOUT_SECONDS = 30
GIT_OPERATION_TIMEOUT_SECONDS = 120
_HTTP_FORBIDDEN_PATTERN = r"\b(?:http(?:/[\d.]+)?(?: error)?|returned error:)\s*403\b"


class GitOperationError(ExternalServiceError):
    """Безопасная для показа агенту причина отказа Git, без вывода stderr."""

    def __init__(self, code: str, message: str, *, is_transient: bool = False) -> None:
        super().__init__(message, is_transient=is_transient)
        self.code = code
        self.exit_code: int | None = None


def git_failure(stderr: str) -> GitOperationError:
    text = stderr.lower()
    if any(
        part in text
        for part in (
            "authentication failed",
            "could not read username",
            "permission denied (publickey)",
            "terminal prompts disabled",
            "http basic: access denied",
        )
    ):
        return GitOperationError("git_authentication", "Git отклонил учётные данные")
    if re.search(_HTTP_FORBIDDEN_PATTERN, text) or any(
        part in text for part in ("not allowed to push", "protected branch")
    ):
        return GitOperationError("git_forbidden", "Git-сервер запретил операцию")
    if any(part in text for part in ("non-fast-forward", "fetch first", "[rejected]")):
        return GitOperationError(
            "git_conflict", "Удалённая ветка изменилась; обновите её без force"
        )
    if any(
        part in text
        for part in (
            "could not resolve",
            "connection timed out",
            "connection refused",
            "connection reset",
        )
    ):
        return GitOperationError("git_network", "Git-сервер временно недоступен", is_transient=True)
    return GitOperationError(
        "git_failed", "Git-операция не выполнена; проверьте доступ и состояние ветки"
    )


GIT_IDENTITY_NAME = "AI Tracker"
GIT_IDENTITY_EMAIL = "tracker@localhost"
# Ребейз переписывает коммиты и требует committer-идентичность; в контейнере
# воркера глобального git-конфига нет. Автор коммитов при ребейзе сохраняется.
_DEFAULT_GIT_IDENTITY = {
    "GIT_COMMITTER_NAME": GIT_IDENTITY_NAME,
    "GIT_COMMITTER_EMAIL": GIT_IDENTITY_EMAIL,
}
# Системный и глобальный конфиг не читаются, git ничего не спрашивает.
_ISOLATED_GIT_ENV = {
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_TERMINAL_PROMPT": "0",
}
# Параметры командной строки сильнее локального конфига: даже если его
# успели изменить после очистки, хуки и `fsmonitor` не запустятся.
_HARDENING_ARGS = (
    "--no-replace-objects",
    "-c",
    f"core.hooksPath={os.devnull}",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "protocol.ext.allow=never",
)
# Ключи локального конфига, без которых репозиторий и рабочая ветка не
# работают; всё остальное (фильтры, `include`, `gpg.program`,
# `core.sshCommand`, `url.*.insteadOf` и т. п.) удаляется.
_LOCAL_CONFIG_ALLOWED_KEYS = frozenset(
    {
        "user.name",
        "user.email",
        "core.repositoryformatversion",
        "core.filemode",
        "core.bare",
        "core.logallrefupdates",
        "core.ignorecase",
        "core.precomposeunicode",
        "core.symlinks",
        "extensions.objectformat",
        "extensions.refstorage",
    },
)
_BRANCH_SECTION = "branch."
_BRANCH_ALLOWED_SUFFIXES = (".remote", ".merge")
_ORIGIN_URL_KEY = "remote.origin.url"
_ORIGIN_FETCH_KEY = "remote.origin.fetch"
_ORIGIN_FETCH_REFSPEC = "+refs/heads/*:refs/remotes/origin/*"


_REBASE_STATE_DIRS = ("rebase-merge", "rebase-apply")


def _rebase_in_progress(repo_dir: Path) -> bool:
    git_dir = repo_dir / ".git"
    return any((git_dir / state_dir).exists() for state_dir in _REBASE_STATE_DIRS)


class RebaseConflictError(Exception):
    """Конфликт при ребейзе рабочей ветки на обновлённую базовую (раздел 14 ТЗ)."""

    def __init__(self, *, conflicting_files: list[str]) -> None:
        super().__init__(f"Конфликт ребейза: {', '.join(conflicting_files)}")
        self.conflicting_files = conflicting_files


def _credential_environment() -> dict[str, str]:
    env = {**_DEFAULT_GIT_IDENTITY, **os.environ, **_ISOLATED_GIT_ENV}
    # Запрещаем унаследованные механизмы авторизации и интерактивные запросы.
    for key in list(env):
        if key.startswith(("GIT_CONFIG_", "GIT_TRACE")) or key in (
            "GIT_ASKPASS",
            "SSH_ASKPASS",
            "GIT_SSH_COMMAND",
            "GIT_CURL_VERBOSE",
            "GIT_DIR",
            "GIT_WORK_TREE",
            "GIT_COMMON_DIR",
            "GIT_INDEX_FILE",
            "GIT_OBJECT_DIRECTORY",
            "GIT_ALTERNATE_OBJECT_DIRECTORIES",
            "GIT_TEMPLATE_DIR",
            "GIT_SSH",
            "GIT_EXEC_PATH",
            "GIT_PROXY_COMMAND",
            "GIT_EXTERNAL_DIFF",
        ):
            env.pop(key)
    env.update(_ISOLATED_GIT_ENV)
    env.update(
        GIT_CONFIG_COUNT="2",
        GIT_CONFIG_KEY_0="credential.helper",
        GIT_CONFIG_VALUE_0="",
        GIT_CONFIG_KEY_1="http.followRedirects",
        GIT_CONFIG_VALUE_1="false",
    )
    return env


def _write_askpass(secret_path: Path, credential: GitCredential) -> Path:
    # Секрет не попадает ни в argv/env, ни в URL. Askpass проверяет
    # назначение запроса, включая имя хоста, перед чтением секрета.
    helper = secret_path.parent / "askpass"
    helper.write_text(
        f"#!{sys.executable}\n"
        "import pathlib, sys, urllib.parse\n"
        "prompt = sys.argv[1] if len(sys.argv) > 1 else ''\n"
        "parts = prompt.split(chr(39))\n"
        "u = urllib.parse.urlsplit(parts[1]) if len(parts) == 3 else None\n"
        f"host = {credential.host!r}\n"
        "if not u or u.scheme != 'https' or u.hostname != host: sys.exit(1)\n"
        f"username = {credential.username!r}\n"
        f"secret_file = {str(secret_path)!r}\n"
        "if prompt.startswith('Username'): print(username)\n"
        "elif prompt.startswith('Password'): print(pathlib.Path(secret_file).read_text())\n"
        "else: sys.exit(1)\n"
    )
    helper.chmod(_HELPER_FILE_MODE)
    return helper


@asynccontextmanager
async def _deploy_key_env(
    repository: Repository, *, temporary_root: Path | None = None
) -> AsyncIterator[dict[str, str]]:
    env = _credential_environment()
    credential = repository.git_credential
    if credential is None:
        yield env
        return
    host, https = git_host(repository.git_url)
    if host != credential.host or (credential.kind == HTTPS_TOKEN_KIND) != https:
        raise ExternalServiceError("Учётные данные не соответствуют Git URL", is_transient=False)
    secret = decrypt(credential.secret_encrypted)
    with tempfile.TemporaryDirectory(prefix="tracker-git-", dir=temporary_root) as directory:
        root = Path(directory)
        secret_path = root / "secret"
        secret_path.touch(mode=_KEY_FILE_MODE)
        secret_path.write_text(secret)
        if credential.kind == HTTPS_TOKEN_KIND:
            helper = _write_askpass(secret_path, credential)
            env.update(GIT_ASKPASS=str(helper), LC_ALL="C")
            yield env
            return
        known_hosts_path = write_known_hosts(root, credential)
        env["GIT_SSH_COMMAND"] = ssh_command(
            secret_path=secret_path,
            known_hosts_path=known_hosts_path,
            strict=credential.ssh_known_hosts is not None,
        )
        yield env
        await remember_host_keys(credential, known_hosts_path)


async def _run_git(
    *args: str,
    cwd: Path,
    env: dict[str, str],
    check: bool = True,
) -> tuple[int, str, str]:
    process = await asyncio.create_subprocess_exec(
        "git",
        *_HARDENING_ARGS,
        *args,
        cwd=str(cwd),
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    try:
        async with asyncio.timeout(GIT_OPERATION_TIMEOUT_SECONDS):
            stdout, stderr = await process.communicate()
    except BaseException as error:
        if process.returncode is None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        await process.wait()
        if isinstance(error, TimeoutError):
            raise GitOperationError(
                "git_timeout", "Превышено время Git-операции", is_transient=True
            ) from error
        raise
    returncode = process.returncode if process.returncode is not None else -1
    if check and returncode != 0 and host_key_rejected(stderr.decode()):
        raise ExternalServiceError(HOST_KEY_REJECTED_MESSAGE, is_transient=False)
    if check and returncode != 0:
        failure = git_failure(stderr.decode(errors="replace"))
        failure.exit_code = returncode
        raise failure
    return returncode, stdout.decode(), stderr.decode()


def _is_allowed_local_key(key: str) -> bool:
    if key in _LOCAL_CONFIG_ALLOWED_KEYS:
        return True
    return key.startswith(_BRANCH_SECTION) and key.endswith(_BRANCH_ALLOWED_SUFFIXES)


ConfigEntry = tuple[str, str]


def _parse_config_entries(listing: str) -> list[ConfigEntry]:
    """Вывод ``git config --list -z``: записи ``ключ\\nзначение`` через NUL."""
    entries = []
    for record in listing.split("\0"):
        if record:
            key, _, value = record.partition("\n")
            entries.append((key, value))
    return entries


async def _read_config_file(
    path: Path, *, repo_dir: Path, env: dict[str, str]
) -> list[ConfigEntry]:
    _, listing, _ = await _run_git(
        "config",
        "--file",
        str(path),
        "--no-includes",
        "--list",
        "-z",
        cwd=repo_dir,
        env=env,
    )
    return _parse_config_entries(listing)


async def _write_config_file(
    path: Path,
    entries: list[ConfigEntry],
    *,
    repo_dir: Path,
    env: dict[str, str],
) -> None:
    path.unlink(missing_ok=True)
    for key, value in entries:
        await _run_git("config", "--file", str(path), "--add", key, value, cwd=repo_dir, env=env)


async def sanitize_local_config(
    *, repo_dir: Path, git_url: str, env: dict[str, str]
) -> dict[str, str]:
    """
    Пересобирает `.git/config` из белого списка ключей; `origin` — адрес из
    `repositories.git_url` и стандартный refspec (раздел 19.3). Новый файл
    подменяет старый целиком.
    """
    config_path = repo_dir / ".git" / "config"
    entries = await _read_config_file(config_path, repo_dir=repo_dir, env=env)
    allowed = [(key, value) for key, value in entries if _is_allowed_local_key(key)]
    origin = [(_ORIGIN_URL_KEY, git_url), (_ORIGIN_FETCH_KEY, _ORIGIN_FETCH_REFSPEC)]

    clean_path = config_path.with_name("config.tracker-clean")
    await _write_config_file(clean_path, [*allowed, *origin], repo_dir=repo_dir, env=env)
    clean_path.replace(config_path)

    kept_keys = {key for key, _ in [*allowed, *origin]}
    dropped = sorted({key for key, _ in entries} - kept_keys)
    if dropped:
        logger.warning("git_local_config_sanitized", repo_dir=str(repo_dir), dropped_keys=dropped)
    return dict(allowed)


@asynccontextmanager
async def _existing_repository_env(
    repository: Repository,
    repo_dir: Path,
) -> AsyncIterator[dict[str, str]]:
    """Окружение git с deploy-ключом для уже клонированного репозитория — после очистки конфига."""
    async with _deploy_key_env(repository) as env:
        config = await sanitize_local_config(repo_dir=repo_dir, git_url=repository.git_url, env=env)
        # Локальная настройка пользователя сильнее резервной идентичности воркера.
        env["GIT_COMMITTER_NAME"] = config.get("user.name") or GIT_IDENTITY_NAME
        env["GIT_COMMITTER_EMAIL"] = config.get("user.email") or GIT_IDENTITY_EMAIL
        yield env


@asynccontextmanager
async def trusted_repository_env(
    repository: Repository,
    repo_dir: Path,
) -> AsyncIterator[tuple[GitSnapshot, dict[str, str]]]:
    """
    Секреты и сеть доступны только доверенному временному bare-репозиторию.
    """
    snapshot = GitSnapshot(repo_dir)
    try:
        local_env = _credential_environment()
        entries = await _read_config_file(
            snapshot.config_path,
            repo_dir=snapshot.directory,
            env=local_env,
        )
        settings = dict(entries)
        object_format = settings.get("extensions.objectformat", "sha1")
        if object_format not in ("sha1", "sha256"):
            raise ValidationError("Некорректный формат Git-объектов")
        await _run_git(
            "init",
            "--bare",
            "--template=",
            f"--object-format={object_format}",
            ".",
            cwd=snapshot.directory,
            env=local_env,
        )
        for key in ("core.filemode", "core.ignorecase", "core.symlinks", "core.precomposeunicode"):
            if key in settings:
                await _run_git("config", key, settings[key], cwd=snapshot.directory, env=local_env)
        await snapshot.copy()
        await _run_git(
            "remote",
            "add",
            "origin",
            repository.git_url,
            cwd=snapshot.directory,
            env=local_env,
        )
        async with _deploy_key_env(repository) as env:
            yield snapshot, env
    finally:
        snapshot.close()


async def _remote_branch_exists(branch_name: str, *, repo_dir: Path, env: dict[str, str]) -> bool:
    _, remote_heads, _ = await _run_git(
        "ls-remote",
        "--heads",
        "origin",
        branch_name,
        cwd=repo_dir,
        env=env,
    )
    # `ls-remote` сравнивает шаблон с концом имени ссылки: без точной
    # проверки `archive/feature/RR-1` сошла бы за `feature/RR-1`.
    branch_ref = f"{_HEAD_REF_PREFIX}{branch_name}"
    return any(line.split("\t")[-1] == branch_ref for line in remote_heads.splitlines())


async def _checkout_work_branch(branch_name: str, *, repo_dir: Path, env: dict[str, str]) -> None:
    """
    Рабочая ветка из origin, если она уже запушена, иначе — новая от базовой.
    """
    if await _remote_branch_exists(branch_name, repo_dir=repo_dir, env=env):
        await _run_git("fetch", "origin", f"{branch_name}:{branch_name}", cwd=repo_dir, env=env)
        await _run_git("checkout", branch_name, cwd=repo_dir, env=env)
    else:
        await _run_git("checkout", "-b", branch_name, cwd=repo_dir, env=env)


async def clone_task_repository(
    *,
    repository: Repository,
    task_repository: TaskRepository,
    task_code: str,
    repos_root: Path,
) -> Path:
    """Клонирует репозиторий в ``{repos_root}/{task_code}/{repository.name}/``.

    Рабочая ветка ``task_repository.branch_name`` создаётся от
    ``task_repository.base_branch`` — либо берётся из origin, если она там
    уже есть: перезапуск после ручной очистки директории (раздел 14.3) не
    должен терять запушенную работу.
    """
    target_dir = repos_root / validate_task_code(task_code) / repository.name
    target_dir.parent.mkdir(parents=True, exist_ok=True)

    async with _deploy_key_env(repository) as env:
        await _run_git(
            "clone",
            "--branch",
            task_repository.base_branch,
            # Адрес и каталог — только позиционные аргументы, не опции git.
            "--",
            repository.git_url,
            str(target_dir),
            cwd=repos_root,
            env=env,
        )
        await _checkout_work_branch(task_repository.branch_name, repo_dir=target_dir, env=env)

    logger.info(
        "repository_cloned",
        repository_id=str(repository.id),
        task_code=task_code,
        branch_name=task_repository.branch_name,
        base_branch=task_repository.base_branch,
    )
    return target_dir


async def push_task_repository(
    *,
    repository: Repository,
    task_repository: TaskRepository,
    repo_dir: Path,
) -> None:
    """Пушит рабочую ветку в origin. No-op для ``role = read_only`` (раздел 3.1)."""
    if task_repository.role is not RepositoryRole.READ_WRITE:
        logger.info(
            "repository_push_skipped_read_only",
            repository_id=str(repository.id),
            branch_name=task_repository.branch_name,
        )
        return

    async with trusted_repository_env(repository, repo_dir) as (snapshot, env):
        await _run_git(
            "push",
            "origin",
            f"refs/heads/{task_repository.branch_name}:refs/heads/{task_repository.branch_name}",
            cwd=snapshot.directory,
            env=env,
        )
        await snapshot.copy((task_repository.branch_name,))

    logger.info(
        "repository_pushed",
        repository_id=str(repository.id),
        branch_name=task_repository.branch_name,
    )


async def rebase_onto_base_branch(
    *,
    repository: Repository,
    task_repository: TaskRepository,
    repo_dir: Path,
) -> None:
    """Ребейз рабочей ветки на обновлённую ``base_branch``.

    При конфликте ребейз откатывается (``git rebase --abort``) и поднимается
    `RebaseConflictError` — вызывающий код (оркестратор, этап 6/10) обязан
    перевести задачу в статус `rebase_conflict` (раздел 14).
    """
    async with _existing_repository_env(repository, repo_dir) as env:
        await _run_git("fetch", "origin", task_repository.base_branch, cwd=repo_dir, env=env)
        returncode, _stdout, stderr = await _run_git(
            "rebase",
            f"origin/{task_repository.base_branch}",
            cwd=repo_dir,
            env=env,
            check=False,
        )
        if returncode != 0:
            _, conflicting_output, _ = await _run_git(
                "diff",
                "--name-only",
                "--diff-filter=U",
                cwd=repo_dir,
                env=env,
            )
            # Ребейз мог и не начаться (например, на грязном дереве) — тогда
            # отменять нечего, а `--abort` сам завершился бы ошибкой.
            if _rebase_in_progress(repo_dir):
                await _run_git("rebase", "--abort", cwd=repo_dir, env=env)
            logger.warning(
                "repository_rebase_conflict",
                repository_id=str(repository.id),
                branch_name=task_repository.branch_name,
                base_branch=task_repository.base_branch,
                conflicting_files=conflicting_output.splitlines(),
                git_stderr=stderr.strip(),
            )
            raise RebaseConflictError(conflicting_files=conflicting_output.splitlines())

    logger.info(
        "repository_rebased",
        repository_id=str(repository.id),
        branch_name=task_repository.branch_name,
        base_branch=task_repository.base_branch,
    )


async def has_uncommitted_changes(*, repository: Repository, repo_dir: Path) -> bool:
    """
    Незакоммиченные изменения отслеживаемых файлов. Неотслеживаемые (вывод
    сборки и тестов) ребейз не трогает, а если коммит базы приносит файл с
    тем же путём, ребейз откажется сам.
    """
    async with _existing_repository_env(repository, repo_dir) as env:
        _, status, _ = await _run_git(
            "status",
            "--porcelain",
            "--untracked-files=no",
            cwd=repo_dir,
            env=env,
        )
    return bool(status.strip())


async def is_rebased_onto_base(
    *,
    repository: Repository,
    task_repository: TaskRepository,
    repo_dir: Path,
) -> bool:
    """Проверка результата автообработки `rebase_conflict` (раздел 14):
    ребейз завершён и рабочая ветка уже содержит актуальную ``base_branch``.
    """
    if _rebase_in_progress(repo_dir):
        return False
    async with _existing_repository_env(repository, repo_dir) as env:
        await _run_git("fetch", "origin", task_repository.base_branch, cwd=repo_dir, env=env)
        returncode, _stdout, _stderr = await _run_git(
            "merge-base",
            "--is-ancestor",
            f"origin/{task_repository.base_branch}",
            "HEAD",
            cwd=repo_dir,
            env=env,
            check=False,
        )
    return returncode == 0


async def _ls_remote(repository: Repository, *args: str) -> str:
    """
    `git ls-remote` по адресу репозитория с его учётными данными, без
    рабочей директории; отказ и таймаут — ошибка проверки для пользователя.
    """
    try:
        with tempfile.TemporaryDirectory(prefix="tracker-git-check-") as directory:
            async with _deploy_key_env(repository) as env:
                async with asyncio.timeout(_GIT_CHECK_TIMEOUT_SECONDS):
                    code, stdout, stderr = await _run_git(
                        "ls-remote",
                        *args,
                        repository.git_url,
                        _SYMREF_TARGET,
                        cwd=Path(directory),
                        env=env,
                        check=False,
                    )
    except (TimeoutError, OSError) as exc:
        raise ValidationError("Проверка Git не завершилась: проверьте адрес и доступ") from exc
    if code != 0 and host_key_rejected(stderr):
        raise ValidationError(HOST_KEY_REJECTED_MESSAGE)
    if code != 0:
        raise ValidationError("Git отказал в доступе: проверьте URL, ключ или токен")
    return stdout


async def check_git_access(repository: Repository) -> None:
    await _ls_remote(repository)


def _parse_head_branch(listing: str) -> str | None:
    for line in listing.splitlines():
        ref, _, target = line.partition("\t")
        if target == _SYMREF_TARGET and ref.startswith(_SYMREF_PREFIX + _HEAD_REF_PREFIX):
            return ref.removeprefix(_SYMREF_PREFIX + _HEAD_REF_PREFIX)
    return None


async def fetch_default_branch(repository: Repository) -> str:
    """Раздел 3.1: ветка, на которую указывает HEAD git-сервера, — ветка по умолчанию."""
    branch = _parse_head_branch(await _ls_remote(repository, "--symref"))
    if branch is None:
        raise ValidationError("Git-сервер не сообщил ветку по умолчанию: репозиторий пуст?")
    return validate_branch_name(branch)


async def configure_git_identity(*, repo_dir: Path, name: str, email: str) -> None:
    """Меняет только локальные имя/email; без сетевого доступа и глобального конфига."""
    env = _credential_environment()
    settings = dict(
        await _read_config_file(repo_dir / ".git" / "config", repo_dir=repo_dir, env=env)
    )
    for key, value in (("user.name", name), ("user.email", email)):
        if settings.get(key) != value:
            await _run_git(
                "config", "--local", "--replace-all", "--", key, value, cwd=repo_dir, env=env
            )
