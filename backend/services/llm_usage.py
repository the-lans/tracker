"""
Расход окон лимита подписки LLM-аккаунта (раздел 19.7 ТЗ).

Расход провайдер отдаёт запросом от имени учётки; прокси выполняет его сам
(`requests/api-call`) и подставляет токен, поэтому токены трекеру не
выдаются. Адреса и поля ответов провайдеры публично не документируют
(проверены в `docs/remote_control_findings.md`): ответ другого формата не
роняет вызывающий код — опрос пишет ошибку в `app_logs`, а расход остаётся
неизвестным.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa
from sqlalchemy.exc import SQLAlchemyError

from app_logging.app_logs import write_app_log
from app_logging.config import get_logger
from clients.cliproxy import CliproxyManagementClient, CliproxyRequestError
from db.models.enums import AppLogLevel, LlmAccountStatus
from db.models.llm import LlmAccount
from db.models.logs import NodeLog
from services.errors import ExternalServiceError
from services.llm_account_choice import FIVE_HOUR_WINDOW
from services.llm_providers import UsageSource, get_provider

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = get_logger("llm_usage")

_SOURCE = "llm_usage"
_TOKEN_HEADER = {"Authorization": "Bearer $TOKEN$"}
_HTTP_OK = HTTPStatus.OK
_LIMIT_WRITE_SETTING = "tracker.managed_llm_limits"
_MANAGED_WRITE = "on"
_LEGACY_WRITE = "off"
_OPENAI_PRO_PLANS = frozenset({"pro", "pro_100", "pro_200", "pro_500"})
_AUTH_TOKEN_ERRORS = frozenset({"token_expired", "token_invalidated", "invalid_token"})
_AUTH_ERROR_TYPE = "authentication_error"
USAGE_LOGIN_REQUIRED_MESSAGE = "Требуется повторный вход в аккаунт"
USAGE_PROXY_UNAVAILABLE_MESSAGE = "Прокси недоступен; лимиты не обновлены"
# Расход, при котором окно исчерпано (раздел 3.1, статус `rate_limited`).
EXHAUSTED_PCT = Decimal(100)
# Лимит исчерпан, а время сброса неизвестно: аккаунт возвращается в работу
# проверкой `check_llm_account_limits` через час (раздел 16.2).
UNKNOWN_RATE_LIMIT_WINDOW = timedelta(hours=1)
_PCT_QUANTUM = Decimal("0.01")
_FIVE_HOURS_SECONDS = 5 * 60 * 60
_WEEK_SECONDS = 7 * 24 * 60 * 60
# Скользящее среднее стоимости хода: вес нового замера.
TURN_COST_SMOOTHING = Decimal("0.3")
# Окно то же, если время сброса сдвинулось не больше чем на столько: у части
# провайдеров оно вычисляется из «секунд до сброса» и плавает между опросами.
_SAME_WINDOW_TOLERANCE = timedelta(minutes=5)


@asynccontextmanager
async def managed_limit_write(db_session: AsyncSession) -> AsyncIterator[None]:
    """
    Отмечает современные записи для legacy-триггера и восстанавливает контекст.
    """
    with db_session.no_autoflush:
        previous = await db_session.scalar(
            sa.select(sa.func.current_setting(_LIMIT_WRITE_SETTING, True))
        )
        await db_session.execute(
            sa.select(sa.func.set_config(_LIMIT_WRITE_SETTING, _MANAGED_WRITE, True))
        )
    try:
        yield
        await db_session.flush()
    except SQLAlchemyError:
        await db_session.rollback()
        raise
    finally:
        if db_session.is_active and db_session.in_transaction():
            with db_session.no_autoflush:
                await db_session.execute(
                    sa.select(
                        sa.func.set_config(_LIMIT_WRITE_SETTING, previous or _LEGACY_WRITE, True)
                    )
                )


class UsageFormatError(ValueError):
    """Ответ провайдера не того формата, что проверен (раздел 19.7)."""


class UsageAuthError(UsageFormatError):
    """Провайдер отклонил токен учётки, а не ключ management API."""


@dataclass(frozen=True, slots=True)
class UsageWindow:
    pct: Decimal | None
    resets_at: datetime | None
    supported: bool | None = None


@dataclass(frozen=True, slots=True)
class UsageSnapshot:
    five_hour: UsageWindow
    week: UsageWindow
    plan: str | None = None
    allowed: bool | None = None


@dataclass(frozen=True, slots=True)
class _Probe:
    url: str
    headers: Mapping[str, str]
    parse: Callable[[Mapping[str, Any]], UsageSnapshot]


def _pct(value: object) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        raise UsageFormatError(f"Расход не число: {value!r}")
    try:
        pct = Decimal(str(value)).quantize(_PCT_QUANTUM)
    except InvalidOperation as exc:
        raise UsageFormatError(f"Расход не число: {value!r}") from exc
    if not pct.is_finite():
        raise UsageFormatError("Расход не конечное число")
    return min(max(pct, Decimal(0)), EXHAUSTED_PCT)


def _iso_time(value: object) -> datetime | None:
    if value is None:
        return None
    try:
        moment = datetime.fromisoformat(str(value))
    except ValueError as exc:
        raise UsageFormatError(f"Время сброса не ISO 8601: {value!r}") from exc
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _unix_time(value: object) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise UsageFormatError(f"Время сброса не unix-время: {value!r}")
    try:
        return datetime.fromtimestamp(value, tz=UTC)
    except (ValueError, OverflowError, OSError) as exc:
        raise UsageFormatError("Некорректное unix-время сброса") from exc


def _section(body: Mapping[str, Any], key: str) -> Mapping[str, Any] | None:
    value = body.get(key)
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise UsageFormatError(f"Поле {key} не объект")
    return value


_UNKNOWN = UsageWindow(pct=None, resets_at=None)


def _anthropic_window(body: Mapping[str, Any], key: str) -> UsageWindow:
    section = _section(body, key)
    if section is None:
        return _UNKNOWN
    return UsageWindow(
        pct=_pct(section.get("utilization")),
        resets_at=_iso_time(section.get("resets_at")),
    )


def _parse_anthropic(body: Mapping[str, Any]) -> UsageSnapshot:
    if "five_hour" not in body or "seven_day" not in body:
        raise UsageFormatError("Нет окон five_hour/seven_day")
    return UsageSnapshot(
        five_hour=_anthropic_window(body, "five_hour"),
        week=_anthropic_window(body, "seven_day"),
    )


def _openai_window(section: Mapping[str, Any] | None) -> UsageWindow:
    if section is None:
        return _UNKNOWN
    return UsageWindow(
        pct=_pct(section.get("used_percent")),
        resets_at=_unix_time(section.get("reset_at")),
    )


def _parse_openai(body: Mapping[str, Any]) -> UsageSnapshot:
    """
    Длины окон важнее их позиции; неизвестная длина не превращается в 5 часов.
    """
    rate_limit = _section(body, "rate_limit")
    if rate_limit is None:
        raise UsageFormatError("Нет rate_limit")
    windows: dict[int, Mapping[str, Any]] = {}
    for key, default_length in (
        ("primary_window", _FIVE_HOURS_SECONDS),
        ("secondary_window", _WEEK_SECONDS),
    ):
        section = _section(rate_limit, key)
        if section is None:
            continue
        length = section.get("limit_window_seconds", default_length)
        if isinstance(length, bool) or not isinstance(length, int):
            raise UsageFormatError("Длина окна не целое число")
        if length not in (_FIVE_HOURS_SECONDS, _WEEK_SECONDS) or length in windows:
            raise UsageFormatError("Неизвестная или повторная длина окна лимита")
        windows[length] = section
    if not windows:
        raise UsageFormatError("Нет окон primary_window/secondary_window")
    plan = body.get("plan_type")
    if plan is not None and (not isinstance(plan, str) or not plan.strip()):
        raise UsageFormatError("Поле plan_type не строка")
    five_hour = _openai_window(windows.get(_FIVE_HOURS_SECONDS))
    # Известные Pro без короткого лимита: недельное окно есть, короткого нет.
    # Не распространяем правило на неизвестные тарифы и не игнорируем реальное окно.
    if (
        plan in _OPENAI_PRO_PLANS
        and _FIVE_HOURS_SECONDS not in windows
        and _WEEK_SECONDS in windows
    ):
        five_hour = UsageWindow(None, None, supported=False)
    return UsageSnapshot(
        five_hour=five_hour,
        week=_openai_window(windows.get(_WEEK_SECONDS)),
        plan=plan,
        allowed=(
            False
            if rate_limit.get("limit_reached") is True
            else rate_limit.get("allowed")
            if isinstance(rate_limit.get("allowed"), bool)
            else None
        ),
    )


_PROBES: Mapping[UsageSource, _Probe] = {
    UsageSource.ANTHROPIC_OAUTH: _Probe(
        url="https://api.anthropic.com/api/oauth/usage",
        headers={**_TOKEN_HEADER, "anthropic-beta": "oauth-2025-04-20"},
        parse=_parse_anthropic,
    ),
    UsageSource.OPENAI_WHAM: _Probe(
        url="https://chatgpt.com/backend-api/wham/usage",
        headers=_TOKEN_HEADER,
        parse=_parse_openai,
    ),
}


def parse_usage(source: UsageSource, raw_body: str) -> UsageSnapshot:
    try:
        body = json.loads(raw_body)
    except ValueError as exc:
        raise UsageFormatError("Ответ не JSON") from exc
    if not isinstance(body, Mapping):
        raise UsageFormatError("Ответ не объект")
    return _PROBES[source].parse(body)


async def fetch_usage(
    cliproxy: CliproxyManagementClient,
    *,
    source: UsageSource,
    auth_index: str,
) -> UsageSnapshot:
    """
    Расход окон учётки; ответ провайдера не 200 или не того формата — `UsageFormatError`.
    """
    probe = _PROBES[source]
    result = await cliproxy.api_call(
        auth_index=auth_index,
        method="GET",
        url=probe.url,
        headers=probe.headers,
    )
    auth_rejected = result.status_code == HTTPStatus.UNAUTHORIZED
    if result.status_code == HTTPStatus.FORBIDDEN:
        try:
            error_body = json.loads(result.body)
            error = error_body.get("error", {}) if isinstance(error_body, dict) else {}
            auth_rejected = isinstance(error, dict) and (
                error.get("code") in _AUTH_TOKEN_ERRORS or error.get("type") == _AUTH_ERROR_TYPE
            )
        except ValueError:
            pass
    if auth_rejected:
        raise UsageAuthError("Авторизация провайдера истекла или отклонена")
    if result.status_code != _HTTP_OK:
        raise UsageFormatError(f"Провайдер ответил {result.status_code}")
    return parse_usage(source, result.body)


def _exhausted_until(snapshot: UsageSnapshot) -> tuple[bool, datetime | None]:
    """
    Исчерпано ли окно и когда сбросится: при двух исчерпанных — позднее время.
    """
    exhausted = [
        window
        for window in (snapshot.five_hour, snapshot.week)
        if window.supported is not False and window.pct is not None and window.pct >= EXHAUSTED_PCT
    ]
    times = [window.resets_at for window in exhausted if window.resets_at is not None]
    return bool(exhausted) or snapshot.allowed is False, max(times, default=None)


def _turn_cost(account: LlmAccount, window: UsageWindow, *, turns: int) -> Decimal | None:
    """
    Средняя стоимость хода: прирост расхода того же 5-часового окна с прошлого
    опроса на число ходов за это время (раздел 19.7).
    """
    previous_pct, previous_reset = account.usage_5h_pct, account.usage_5h_resets_at
    if (
        turns <= 0
        or previous_pct is None
        or previous_reset is None
        or window.pct is None
        or window.resets_at is None
        or abs(window.resets_at - previous_reset) > _SAME_WINDOW_TOLERANCE
        or window.pct < previous_pct
    ):
        return account.turn_cost_pct
    sample = min((window.pct - previous_pct) / turns, EXHAUSTED_PCT)
    previous_cost = account.turn_cost_pct
    if previous_cost is None:
        return sample.quantize(_PCT_QUANTUM)
    return (previous_cost + (sample - previous_cost) * TURN_COST_SMOOTHING).quantize(_PCT_QUANTUM)


def apply_usage(
    account: LlmAccount,
    snapshot: UsageSnapshot,
    *,
    now: datetime,
    turns: int = 0,
) -> None:
    """
    Сохраняет расход в аккаунт; исчерпанное окно у `active` аккаунта — `rate_limited`
    до сброса окна (раздел 3.1). ``turns`` — ходы аккаунта с прошлого опроса,
    по ним пересчитывается стоимость хода; окно, открытое трекером, после
    сброса забывается. Коммит — у вызывающего кода.
    """
    account.usage_plan = snapshot.plan
    for name, window in (("5h", snapshot.five_hour), ("week", snapshot.week)):
        supported = window.supported
        if supported is None and (window.pct is not None or window.resets_at is not None):
            supported = True
        setattr(account, f"usage_{name}_supported", supported)
    account.usage_attempted_at = now
    account.usage_error = None
    account.turn_cost_pct = _turn_cost(account, snapshot.five_hour, turns=turns)
    if snapshot.five_hour.supported is False:
        account.window_started_at = None
        account.turn_cost_pct = None
    started_at = account.window_started_at
    if started_at is not None and started_at + FIVE_HOUR_WINDOW <= now:
        account.window_started_at = None
    account.usage_5h_pct = (
        snapshot.five_hour.pct if snapshot.five_hour.supported is not False else None
    )
    account.usage_5h_resets_at = (
        snapshot.five_hour.resets_at if snapshot.five_hour.supported is not False else None
    )
    account.usage_week_pct = snapshot.week.pct if snapshot.week.supported is not False else None
    account.usage_week_resets_at = (
        snapshot.week.resets_at if snapshot.week.supported is not False else None
    )
    account.usage_checked_at = now
    _apply_limit_state(account, snapshot, now=now)


def _apply_limit_state(account: LlmAccount, snapshot: UsageSnapshot, *, now: datetime) -> None:
    """
    Обновляет вычисленный лимит, сохраняя независимую блокировку провайдера.
    """
    exhausted, resets_at = _exhausted_until(snapshot)
    if account.status not in (LlmAccountStatus.ACTIVE, LlmAccountStatus.RATE_LIMITED):
        return
    provider_until = account.provider_rate_limit_resets_at
    if provider_until is not None and provider_until <= now:
        account.provider_rate_limit_resets_at = None
        provider_until = None
    if provider_until is not None:
        # Снимок общей квоты не подтверждает восстановление более узкого лимита.
        until = provider_until
        if exhausted:
            until = max(until, resets_at or now + UNKNOWN_RATE_LIMIT_WINDOW)
        account.rate_limit_resets_at = until
        if account.status is LlmAccountStatus.ACTIVE:
            account.status = LlmAccountStatus.RATE_LIMITED
    elif not exhausted and snapshot.allowed is True:
        account.rate_limit_resets_at = None
        if account.status is LlmAccountStatus.RATE_LIMITED:
            account.status = LlmAccountStatus.ACTIVE
    if exhausted and provider_until is None:
        account.rate_limit_resets_at = resets_at or now + UNKNOWN_RATE_LIMIT_WINDOW
        if account.status in (LlmAccountStatus.ACTIVE, LlmAccountStatus.RATE_LIMITED):
            account.status = LlmAccountStatus.RATE_LIMITED


async def turns_since_usage_check(db_session: AsyncSession, account: LlmAccount) -> int:
    """
    Ходы аккаунта после прошлого опроса расхода: замер для стоимости хода.
    """
    checked_at = account.usage_checked_at
    if checked_at is None:
        return 0
    stmt = sa.select(sa.func.count(NodeLog.id)).where(
        NodeLog.llm_account_id == account.id,
        NodeLog.started_at > checked_at,
    )
    return int(await db_session.scalar(stmt) or 0)


async def _fetch_with_refresh(
    cliproxy: CliproxyManagementClient,
    *,
    source: UsageSource,
    credential_name: str | None,
    auth_index: str,
) -> UsageSnapshot:
    try:
        return await fetch_usage(cliproxy, source=source, auth_index=auth_index)
    except UsageAuthError:
        if credential_name is None:
            raise
        try:
            await cliproxy.refresh_credential(credential_name)
        except CliproxyRequestError as exc:
            if exc.response_status in (HTTPStatus.BAD_REQUEST, HTTPStatus.NOT_FOUND):
                raise UsageAuthError("Не удалось восстановить авторизацию учётки") from exc
            raise
        credentials = await cliproxy.list_credentials()
        credential = next((item for item in credentials if item.name == credential_name), None)
        if credential is None or credential.requires_sign_in:
            raise UsageAuthError("Необходим повторный вход в учётку")
        return await fetch_usage(cliproxy, source=source, auth_index=credential.auth_index)


async def _lock_usage_account(
    db_session: AsyncSession,
    account: LlmAccount,
    *,
    credential_name: str | None,
    now: datetime,
) -> LlmAccount | None:
    """
    Сеть уже опрошена: короткая блокировка и проверка актуальности результата.
    """
    with db_session.no_autoflush:
        current = await db_session.scalar(
            sa.select(LlmAccount)
            .where(LlmAccount.id == account.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    if current is None or current.cliproxy_credential != credential_name:
        return None
    if current.usage_attempted_at is not None and current.usage_attempted_at > now:
        return None
    return current


async def record_usage_failure(
    *,
    db_session: AsyncSession,
    account: LlmAccount,
    credential_name: str | None,
    now: datetime,
    message: str,
    requires_login: bool = False,
) -> bool:
    """
    Общий путь сохранения сбоя; смена статуса и уведомление — через require_login.
    """
    current = await _lock_usage_account(
        db_session, account, credential_name=credential_name, now=now
    )
    if current is None:
        await db_session.commit()
        return False
    current.usage_attempted_at = now
    current.usage_error = message
    if requires_login:
        # Проверки аккаунтов импортируют этот модуль.
        from services.llm_account_checks import require_login

        return await require_login(db_session, current.id)
    await db_session.commit()
    return False


async def refresh_account_usage(
    *,
    cliproxy: CliproxyManagementClient,
    account: LlmAccount,
    db_session: AsyncSession,
    auth_index: str,
    now: datetime,
    turns: int = 0,
) -> UsageSnapshot | None:
    """
    Опрос без блокировки БД; сохранение свежего результата и переход статуса атомарны.
    """
    source = get_provider(account.provider).usage_source
    if source is None:
        return None
    credential_name = account.cliproxy_credential
    await db_session.flush()
    try:
        snapshot = await _fetch_with_refresh(
            cliproxy, source=source, credential_name=credential_name, auth_index=auth_index
        )
    except (UsageFormatError, ExternalServiceError) as exc:
        if isinstance(exc, UsageAuthError):
            message = USAGE_LOGIN_REQUIRED_MESSAGE
        elif isinstance(exc, UsageFormatError):
            message = f"Не удалось получить лимиты: {exc}"
        else:
            message = USAGE_PROXY_UNAVAILABLE_MESSAGE
        await record_usage_failure(
            db_session=db_session,
            account=account,
            credential_name=credential_name,
            now=now,
            message=message,
            requires_login=isinstance(exc, UsageAuthError),
        )
        logger.warning("llm_usage_probe_failed", account_id=str(account.id), error=str(exc))
        await write_app_log(
            level=AppLogLevel.ERROR,
            source=_SOURCE,
            message="Не удалось получить расход окон лимита LLM-аккаунта",
            context={
                "account_id": str(account.id),
                "provider": account.provider,
                "error": str(exc),
            },
        )
        return None
    current = await _lock_usage_account(
        db_session, account, credential_name=credential_name, now=now
    )
    if current is None:
        await db_session.commit()
        return None
    async with managed_limit_write(db_session):
        if current.status is LlmAccountStatus.LOGIN_REQUIRED:
            current.status = LlmAccountStatus.ACTIVE
        apply_usage(current, snapshot, now=now, turns=turns)
    await db_session.commit()
    return snapshot
