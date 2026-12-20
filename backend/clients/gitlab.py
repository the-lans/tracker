"""
Обёртка над GitLab REST API v4 (раздел 16.2 ТЗ).

Адрес и токен GitLab API задаются в учётных данных Git репозитория
(`services/git_credentials.gitlab_api_access`), а не в `repositories` или
`env_variables`: этот клиент принимает уже готовый токен, ответственность за
его выбор — у вызывающего кода.
"""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator
from typing import Any
from urllib.parse import quote

import httpx

from app_logging.config import get_logger
from clients.http_errors import HttpFailure, classify_status
from services.errors import ExternalServiceError

logger = get_logger("gitlab_client")

_API_BASE_PATH = "/api/v4"
_MERGE_REQUEST_PAGE_SIZE = 100


TEST_PIPELINE_PAGE_SIZE = 20
TEST_JOB_PAGE_SIZE = 100
MAX_TEST_JOB_PAGES = 5
MAX_OPEN_TEST_MERGE_REQUESTS = 10
TEST_STREAM_CHUNK_BYTES = 64 * 1024
MAX_REPOSITORY_FILE_BYTES = 64 * 1024
MAX_TEST_REPORT_BYTES = 4 * 1024 * 1024
MAX_TEST_LOG_BYTES = 2 * 1024 * 1024
MAX_TEST_ARTIFACT_BYTES = 16 * 1024
DEFAULT_RETRY_AFTER_SECONDS = 15
MAX_RETRY_AFTER_SECONDS = 3600


class GitlabAccessDeniedError(ExternalServiceError):
    """
    GitLab отклонил токен (401/403): неверный или просроченный токен — сбой
    учётных данных Git, и повтор по другим их репозиториям бесполезен.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message, is_transient=False)


class GitlabRequestRejectedError(ExternalServiceError):
    def __init__(self, message: str, status_code: int) -> None:
        super().__init__(message, is_transient=False)
        self.status_code = status_code


class GitlabRateLimitError(ExternalServiceError):
    def __init__(self, retry_after_seconds: int) -> None:
        super().__init__("GitLab ограничил частоту запросов (429)", is_transient=True)
        self.retry_after_seconds = retry_after_seconds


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

        self._check_status(response, path)
        return response

    @staticmethod
    def _check_status(response: httpx.Response, path: str) -> None:
        status = response.status_code
        failure = classify_status(status)
        if status == 429:
            try:
                retry_after = int(response.headers.get("Retry-After", "15"))
            except ValueError:
                retry_after = DEFAULT_RETRY_AFTER_SECONDS
            raise GitlabRateLimitError(max(1, min(retry_after, MAX_RETRY_AFTER_SECONDS)))
        if failure is HttpFailure.TRANSIENT:
            raise ExternalServiceError(f"GitLab вернул {status} для {path}", is_transient=True)
        if failure is HttpFailure.ACCESS_DENIED:
            raise GitlabAccessDeniedError(f"GitLab отклонил токен API ({status})")
        if failure is HttpFailure.CLIENT_ERROR:
            message = f"GitLab вернул {status} для {path}"
            raise GitlabRequestRejectedError(message, status)
        if response.is_redirect:
            raise ExternalServiceError("GitLab перенаправил запрос API", is_transient=False)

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
        """
        Повтор использует существующий открытый MR для той же пары веток.
        """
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
        """
        Проект по пути `group/project`: проверка, что токен видит репозиторий.
        """
        project: dict[str, Any] = await self._get(f"/projects/{_encode_path(project_path)}")
        return project

    async def get_latest_merge_request_state(
        self,
        *,
        project_path: str,
        source_branch: str,
    ) -> str | None:
        """
        Состояние (`opened`/`closed`/`merged`) самого свежего MR для ветки, либо `None`.
        """
        merge_requests = await self._get(
            f"/projects/{_encode_path(project_path)}/merge_requests",
            params={"source_branch": source_branch, "order_by": "updated_at", "sort": "desc"},
        )
        if not merge_requests:
            return None
        return str(merge_requests[0]["state"])

    async def branch(self, project_id: int, ref: str) -> dict[str, Any]:

        return dict(
            await self._get(f"/projects/{project_id}/repository/branches/{quote(ref, safe='')}")
        )

    async def repository_file(self, project_id: int, filename: str, revision: str) -> bytes | None:
        path = (
            f"/projects/{project_id}/repository/files/{quote(filename, safe='')}/raw"
            f"?ref={quote(revision, safe='')}"
        )
        try:
            return await self._test_bytes(path, limit=MAX_REPOSITORY_FILE_BYTES)
        except GitlabRequestRejectedError as exc:
            if exc.status_code == 404:
                return None
            raise

    async def test_pipelines(self, project_id: int, *, ref: str, sha: str) -> list[dict[str, Any]]:
        data = await self._get(
            f"/projects/{project_id}/pipelines",
            params={
                "ref": ref,
                "sha": sha,
                "per_page": str(TEST_PIPELINE_PAGE_SIZE),
                "order_by": "id",
                "sort": "desc",
            },
        )
        return list(data)

    async def test_pipeline(self, project_id: int, pipeline_id: int) -> dict[str, Any]:
        return dict(await self._get(f"/projects/{project_id}/pipelines/{pipeline_id}"))

    async def test_jobs(self, project_id: int, pipeline_id: int) -> list[dict[str, Any]]:
        jobs: list[dict[str, Any]] = []
        for page in range(1, MAX_TEST_JOB_PAGES + 1):
            data = await self._get(
                f"/projects/{project_id}/pipelines/{pipeline_id}/jobs",
                params={
                    "per_page": str(TEST_JOB_PAGE_SIZE),
                    "page": str(page),
                    "include_retried": "false",
                },
            )
            jobs.extend(data)
            if len(data) < TEST_JOB_PAGE_SIZE:
                return jobs
        raise ExternalServiceError(
            "Pipeline содержит больше 500 jobs; список не обработан полностью", is_transient=False
        )

    async def start_test_pipeline(
        self, project_id: int, ref: str, profile: str, configuration_version: str | None = None
    ) -> dict[str, Any]:
        if profile not in {"unit_lint", "integration"}:
            raise ValueError("Неизвестный профиль GitLab")
        return dict(
            await self._request(
                "POST",
                f"/projects/{project_id}/pipeline",
                payload={
                    "ref": ref,
                    "variables": [
                        {"key": "TEST_ONLY", "value": "1", "variable_type": "env_var"},
                        {"key": "TEST_PROFILE", "value": profile, "variable_type": "env_var"},
                        *(
                            [
                                {
                                    "key": "TEST_CONFIGURATION_VERSION",
                                    "value": configuration_version,
                                    "variable_type": "env_var",
                                }
                            ]
                            if configuration_version
                            else []
                        ),
                    ],
                },
            )
        )

    async def test_pipeline_variables(self, project_id: int, pipeline_id: int) -> dict[str, str]:
        values = await self._get(f"/projects/{project_id}/pipelines/{pipeline_id}/variables")
        return {
            item["key"]: item["value"]
            for item in values
            if item.get("key") in {"TEST_ONLY", "TEST_PROFILE", "TEST_CONFIGURATION_VERSION"}
        }

    async def cancel_test_pipeline(self, project_id: int, pipeline_id: int) -> None:
        await self._request("POST", f"/projects/{project_id}/pipelines/{pipeline_id}/cancel")

    async def test_report(self, project_id: int, pipeline_id: int) -> dict[str, Any]:
        return dict(
            await self._bounded_test_json(
                f"/projects/{project_id}/pipelines/{pipeline_id}/test_report"
            )
        )

    async def _test_bytes(self, path: str, *, limit: int) -> bytes:
        url = f"{self._base_url}{_API_BASE_PATH}{path}"
        chunks = bytearray()
        try:
            async with self._http_client.stream(
                "GET",
                url,
                headers={"PRIVATE-TOKEN": self._token},
                follow_redirects=False,
            ) as response:
                self._check_status(response, path)
                async for chunk in response.aiter_bytes(chunk_size=TEST_STREAM_CHUNK_BYTES):
                    if len(chunks) + len(chunk) > limit:
                        raise ExternalServiceError(
                            "Ответ GitLab превышает лимит загрузки; откройте отчёт в GitLab",
                            is_transient=False,
                        )
                    chunks.extend(chunk)
        except httpx.TransportError as exc:
            raise ExternalServiceError(
                "Не удалось загрузить отчёт GitLab", is_transient=True
            ) from exc
        return bytes(chunks)

    async def _bounded_test_json(self, path: str) -> Any:

        try:
            return json.loads(await self._test_bytes(path, limit=MAX_TEST_REPORT_BYTES))
        except ValueError as exc:
            raise ExternalServiceError(
                "Отчёт GitLab содержит неверный JSON", is_transient=False
            ) from exc

    async def test_trace(
        self, project_id: int, job_id: int, *, limit: int = MAX_TEST_LOG_BYTES
    ) -> bytes:
        value = await self._test_bytes(f"/projects/{project_id}/jobs/{job_id}/trace", limit=limit)
        return value.replace(self._token.encode(), b"[REDACTED]") if self._token else value

    async def merge_request_test_pipelines(self, project_id: int, ref: str) -> list[dict[str, Any]]:
        mrs = await self._get(
            f"/projects/{project_id}/merge_requests",
            params={
                "source_branch": ref,
                "state": "opened",
                "per_page": str(MAX_OPEN_TEST_MERGE_REQUESTS),
            },
        )
        if len(mrs) >= MAX_OPEN_TEST_MERGE_REQUESTS:
            raise ExternalServiceError(
                "Найдено слишком много MR ветки; поиск ограничен", is_transient=False
            )
        candidates: list[dict[str, Any]] = []
        for mr in mrs:
            if mr.get("source_project_id") != project_id:
                continue
            values = await self._get(
                f"/projects/{project_id}/merge_requests/{mr['iid']}/pipelines",
                params={"per_page": str(TEST_PIPELINE_PAGE_SIZE)},
            )
            candidates.extend(values)
        return candidates

    async def coverage_only_result(self, project_id: int, job_id: int) -> Any:

        path = f"/projects/{project_id}/jobs/{job_id}/artifacts/tracker-test-result.json"
        return json.loads(await self._test_bytes(path, limit=MAX_TEST_ARTIFACT_BYTES))

    async def test_report_summary(self, project_id: int, pipeline_id: int) -> dict[str, Any]:
        return dict(
            await self._bounded_test_json(
                f"/projects/{project_id}/pipelines/{pipeline_id}/test_report_summary"
            )
        )

    async def test_contract(self, project_id: int, job_id: int) -> Any:

        path = f"/projects/{project_id}/jobs/{job_id}/artifacts/tracker-test-contract.json"
        return json.loads(await self._test_bytes(path, limit=MAX_TEST_ARTIFACT_BYTES))

    def log_environment(self, environment: dict[str, str]) -> dict[str, str]:
        """
        Добавить токен API только в серверную маску секретов, без изменения окружения.
        """
        key = "_GITLAB_API_TOKEN"
        while key in environment:
            key += "_"
        return {**environment, key: self._token}

    async def iter_test_trace(self, project_id: int, job_id: int) -> AsyncGenerator[bytes, None]:
        """
        Поток для записи через LogWriter: секреты скрываются до сохранения артефакта.
        """
        url = f"{self._base_url}{_API_BASE_PATH}/projects/{project_id}/jobs/{job_id}/trace"
        try:
            async with self._http_client.stream(
                "GET",
                url,
                headers={"PRIVATE-TOKEN": self._token},
                follow_redirects=False,
            ) as response:
                self._check_status(response, f"/projects/{project_id}/jobs/{job_id}/trace")
                async for chunk in response.aiter_bytes(chunk_size=TEST_STREAM_CHUNK_BYTES):
                    yield chunk
        except httpx.TransportError as exc:
            raise ExternalServiceError(
                "Не удалось загрузить журнал GitLab", is_transient=True
            ) from exc
