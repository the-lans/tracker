"""FastAPI app factory (раздел 2.3, 2.4, 17.3 ТЗ)."""

from __future__ import annotations

import os
import traceback
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException

from api.agent_prompts import router as agent_prompts_router
from api.auth import router as auth_router
from api.calendar import router as calendar_router
from api.chats import router as chats_router
from api.daily import router as daily_router
from api.deploy_notifications import router as deploy_notifications_router
from api.env_variables import router as env_variables_router
from api.events import router as events_router
from api.git_credentials import router as git_credentials_router
from api.jira import router as jira_router
from api.knowledge import router as knowledge_router
from api.llm_accounts import router as llm_accounts_router
from api.llm_proxy import router as llm_proxy_router
from api.mcp_servers import router as mcp_servers_router
from api.monitoring import monitoring_router
from api.monitoring import router as app_logs_router
from api.nodes import router as nodes_router
from api.periodic_tasks import router as periodic_tasks_router
from api.pipelines import router as pipelines_router
from api.preview import router as preview_router
from api.profile import router as profile_router
from api.push import router as push_router
from api.repositories import router as repositories_router
from api.slack import router as slack_router
from api.system_settings import router as system_settings_router
from api.task_categories import router as task_categories_router
from api.tasks import router as tasks_router
from api.templates import router as templates_router
from api.twg import router as twg_router
from api.users import router as users_router
from app_logging.app_logs import write_app_log
from app_logging.config import configure_logging, get_logger
from db.models.enums import AppLogLevel
from db.session import engine
from services.browser_session import (
    CSRF_HEADER,
    CSRF_HEADER_VALUE,
    UNSAFE_HTTP_METHODS,
    public_origin,
)
from services.errors import AppError, ValidationError
from services.server_status import UNKNOWN_VERSION, VERSION_ENV
from ws.tasks import router as ws_router

configure_logging()
logger = get_logger("main")

_API_LOG_SOURCE = "api"
# Раздел 17.3: ответы самого FastAPI (схема запроса, неизвестный путь) — в
# том же формате, что и прикладные ошибки.
_REQUEST_FIELD_LOCATIONS = frozenset({"body", "query", "path", "header", "cookie"})
_HTTP_ERRORS = {
    404: ("not_found", "Адрес API не найден"),
    405: ("method_not_allowed", "Метод не поддерживается этим адресом API"),
}
_HTTP_ERROR_CODE = "http_error"


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    logger.info("app_startup")
    yield
    await engine.dispose()
    logger.info("app_shutdown")


app = FastAPI(title="Tracker API", lifespan=lifespan)
app.include_router(twg_router)
app.include_router(knowledge_router)
app.include_router(auth_router)
app.include_router(tasks_router)
app.include_router(daily_router)
app.include_router(calendar_router)
app.include_router(chats_router)
app.include_router(task_categories_router)
app.include_router(repositories_router)
app.include_router(git_credentials_router)
app.include_router(templates_router)
app.include_router(preview_router)
app.include_router(llm_accounts_router)
app.include_router(llm_proxy_router)
app.include_router(env_variables_router)
app.include_router(mcp_servers_router)
app.include_router(pipelines_router)
app.include_router(nodes_router)
app.include_router(users_router)
app.include_router(profile_router)
app.include_router(periodic_tasks_router)
app.include_router(app_logs_router)
app.include_router(monitoring_router)
app.include_router(system_settings_router)
app.include_router(deploy_notifications_router)
app.include_router(agent_prompts_router)
app.include_router(slack_router)
app.include_router(push_router)
app.include_router(jira_router)
app.include_router(events_router)
app.include_router(ws_router)


def _error_response(
    request: Request,
    *,
    status_code: int,
    code: str,
    message: str,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    request_id = str(uuid.uuid4())
    logger.warning(
        "app_error",
        code=code,
        error_message=message,
        request_id=request_id,
        path=request.url.path,
    )
    return JSONResponse(
        status_code=status_code,
        content={"error": {"code": code, "message": message, "request_id": request_id}},
        headers=headers,
    )


@app.middleware("http")
async def protect_browser_requests(
    request: Request,
    call_next: Callable[[Request], Awaitable[Response]],
) -> Response:
    if (
        request.method in UNSAFE_HTTP_METHODS
        and not (request.method == "POST" and request.url.path == "/slack/events")
        and (
            request.headers.get("origin") != public_origin()
            or request.headers.get(CSRF_HEADER) != CSRF_HEADER_VALUE
        )
    ):
        return _error_response(
            request, status_code=403, code="forbidden", message="Недопустимый Origin запроса"
        )
    response = await call_next(request)
    if request.url.path.startswith("/auth/"):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.exception_handler(AppError)
async def app_error_handler(request: Request, exc: AppError) -> JSONResponse:
    return _error_response(request, status_code=exc.status_code, code=exc.code, message=exc.message)


def _field_error(error: dict[str, object]) -> str:
    loc = error.get("loc")
    parts = [str(part) for part in loc] if isinstance(loc, (list, tuple)) else []
    if parts and parts[0] in _REQUEST_FIELD_LOCATIONS:
        parts = parts[1:]
    field = ".".join(parts)
    message = str(error.get("msg", ""))
    return f"{field}: {message}" if field else message


@app.exception_handler(RequestValidationError)
async def request_validation_handler(
    request: Request,
    exc: RequestValidationError,
) -> JSONResponse:
    details = "; ".join(_field_error(error) for error in exc.errors())
    return _error_response(
        request,
        status_code=ValidationError.status_code,
        code=ValidationError.code,
        message=f"Некорректные данные запроса — {details}",
    )


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(
    request: Request,
    exc: StarletteHTTPException,
) -> JSONResponse:
    code, message = _HTTP_ERRORS.get(exc.status_code, (_HTTP_ERROR_CODE, str(exc.detail)))
    return _error_response(
        request,
        status_code=exc.status_code,
        code=code,
        message=message,
        headers=exc.headers,
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    request_id = str(uuid.uuid4())
    logger.error(
        "unhandled_exception",
        error_type=type(exc).__name__,
        error_message=str(exc),
        request_id=request_id,
        path=request.url.path,
    )
    # Раздел 17.2, 17.3: `request_id` из ответа находит запись в `app_logs`.
    await write_app_log(
        level=AppLogLevel.ERROR,
        source=_API_LOG_SOURCE,
        message=f"Необработанное исключение {type(exc).__name__}: {exc}",
        context={
            "request_id": request_id,
            "method": request.method,
            "path": request.url.path,
            "error_type": type(exc).__name__,
            "traceback": "".join(traceback.format_exception(exc)),
        },
    )
    return JSONResponse(
        status_code=500,
        content={
            "error": {
                "code": "internal_error",
                "message": "Внутренняя ошибка сервера",
                "request_id": request_id,
            }
        },
    )


@app.get("/health")
async def health() -> dict[str, str]:
    """Раздел 20.7: по коммиту образа развёртывание проверяет новую версию."""
    return {"status": "ok", "version": os.environ.get(VERSION_ENV) or UNKNOWN_VERSION}
