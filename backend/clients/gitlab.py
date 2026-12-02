"""
Обёртка над GitLab REST API v4 (раздел 16.2 ТЗ).

Адрес и токен GitLab API задаются в учётных данных Git репозитория
(`services/git_credentials.gitlab_api_access`), а не в `repositories` или
`env_variables`: этот клиент принимает уже готовый токен, ответственность за
его выбор — у вызывающего кода.
"""

from __future__ import annotations

from typing import Any

import httpx

from app_logging.config import get_logger
from clients.http_errors import HttpFailure, classify_status
from services.errors import ExternalServiceError

logger = get_logger("gitlab_client")

_API_BASE_PATH = "/api/v4"
_MERGE_REQUEST_PAGE_SIZE = 100


class GitlabAccessDeniedError(ExternalServiceError):
    """
    GitLab отклонил токен (401/403): неверный или просроченный токен — сбой
    учётных данных Git, и повтор по другим их репозиториям бесполезен.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message, is_transient=False)


def project_path_from_git_url(git_url: str) -> str:
    """`git@gitlab.com:group/project.git` или `https://gitlab.com/group/project.git`.

    Оба варианта -> `group/project`.
    """
    cleaned = git_url.removesuffix(".git")
    if "://" in cleaned:
        _, _, remainder = cleaned.partition("://")
        _, _, path = remainder.partition("/")
        return path
    _, _, path = cleaned.partition(":")
    return path


def _encode_path(project_path: str) -> str:
    return project_path.replace("/", "%2F")


class GitlabClient:
    def __init__(self, *, base_url: str, token: str, http_client: httpx.AsyncClient) -> None:
        self._base_url = base_url.rstrip("/")
        self._token = token
        self._http_client = http_client

    async def _get(self, path: str, *, params: dict[str, str] | None = None) -> Any:
        return await self._request("GET", path, params=params)

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        payload: dict[str, Any] | None = None,
    ) -> Any:
        return self._json(await self._send(method, path, params=params, payload=payload))

    async def _send(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        payload: dict[str, Any] | None = None,
    ) -> httpx.Response:
        url = f"{self._base_url}{_API_BASE_PATH}{path}"
        try:
            response = await self._http_client.request(
                method,
                url,
                params=params,
                json=payload,
                headers={"PRIVATE-TOKEN": self._token},
                follow_redirects=False,
            )
        except httpx.TransportError as exc:
            message = "Сетевая ошибка обращения к GitLab"
            raise ExternalServiceError(message, is_transient=True) from exc

        status = response.status_code
        failure = classify_status(status)
        if failure is HttpFailure.TRANSIENT:
            raise ExternalServiceError(f"GitLab вернул {status} для {path}", is_transient=True)
        if failure is HttpFailure.ACCESS_DENIED:
            raise GitlabAccessDeniedError(f"GitLab отклонил токен API ({status})")
        if failure is HttpFailure.CLIENT_ERROR:
            message = f"GitLab вернул {status} для {path}"
            raise ExternalServiceError(message, is_transient=False)
        if response.is_redirect:
            raise ExternalServiceError("GitLab перенаправил запрос API", is_transient=False)
        return response

    @staticmethod
    def _json(response: httpx.Response) -> Any:
        try:
            return response.json()
        except ValueError as exc:
            raise ExternalServiceError(
                "GitLab вернул некорректный JSON", is_transient=True
            ) from exc

    async def _find_merge_requests(
        self,
        *,
        path: str,
        params: dict[str, str],
        project_id: int,
    ) -> list[dict[str, Any]]:
        page = 1
        while True:
            response = await self._send(
                "GET",
                path,
                params={
                    **params,
                    "page": str(page),
                    "per_page": str(_MERGE_REQUEST_PAGE_SIZE),
                },
            )
            items = self._json(response)
            if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
                raise ExternalServiceError(
                    "GitLab вернул некорректный список MR", is_transient=True
                )
            matching = [item for item in items if item.get("source_project_id") == project_id]
            if matching:
                return matching
            next_page = response.headers.get("X-Next-Page")
            if next_page is None and "next" in response.links:
                try:
                    # Берём только номер страницы; token не уходит на URL из Link.
                    next_page = httpx.URL(response.links["next"]["url"]).params.get("page")
                except httpx.InvalidURL as exc:
                    raise ExternalServiceError(
                        "Некорректная пагинация GitLab",
                        is_transient=True,
                    ) from exc
                if next_page is None:
                    raise ExternalServiceError(
                        "Некорректная пагинация GitLab",
                        is_transient=True,
                    )
            if next_page is None:
                if len(items) < _MERGE_REQUEST_PAGE_SIZE:
                    return []
                page += 1
            elif not next_page:
                return []
            else:
                try:
                    following = int(next_page)
                except ValueError as exc:
                    raise ExternalServiceError(
                        "Некорректная пагинация GitLab", is_transient=True
                    ) from exc
                if following <= page:
                    raise ExternalServiceError("Некорректная пагинация GitLab", is_transient=True)
                page = following

    async def ensure_merge_request(
        self,
        *,
        project_path: str,
        source_branch: str,
        target_branch: str,
        title: str,
        description: str,
    ) -> dict[str, Any]:
        """Повтор использует существующий открытый MR для той же пары веток."""
        project = await self.get_project(project_path)
        project_id = project["id"]
        path = f"/projects/{_encode_path(project_path)}/merge_requests"
        params = {
            "state": "opened",
            "source_branch": source_branch,
            "target_branch": target_branch,
        }
        payload = {"title": title, "description": description}

        existing = await self._find_merge_requests(path=path, params=params, project_id=project_id)
        if existing:
            updated: dict[str, Any] = await self._request(
                "PUT", f"{path}/{int(existing[0]['iid'])}", payload=payload
            )
            return updated
        try:
            created: dict[str, Any] = await self._request(
                "POST",
                path,
                payload={
                    **payload,
                    "source_branch": source_branch,
                    "target_branch": target_branch,
                },
            )
            return created
        except ExternalServiceError:
            # Сервер мог принять POST, даже если ответ потерялся; не создаём второй MR.
            existing = await self._find_merge_requests(
                path=path, params=params, project_id=project_id
            )
            if existing:
                recovered: dict[str, Any] = existing[0]
                return recovered
            raise

    async def get_project(self, project_path: str) -> dict[str, Any]:
        """Проект по пути `group/project`: проверка, что токен видит репозиторий."""
        project: dict[str, Any] = await self._get(f"/projects/{_encode_path(project_path)}")
        return project

    async def get_latest_merge_request_state(
        self,
        *,
        project_path: str,
        source_branch: str,
    ) -> str | None:
        """Состояние (`opened`/`closed`/`merged`) самого свежего MR для ветки, либо `None`."""
        merge_requests = await self._get(
            f"/projects/{_encode_path(project_path)}/merge_requests",
            params={"source_branch": source_branch, "order_by": "updated_at", "sort": "desc"},
        )
        if not merge_requests:
            return None
        return str(merge_requests[0]["state"])
