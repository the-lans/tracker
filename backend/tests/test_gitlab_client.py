import json

import httpx
import pytest

from clients.gitlab import (
    GitlabAccessDeniedError,
    GitlabClient,
    GitlabRequestRejectedError,
    project_path_from_git_url,
)
from services.errors import ExternalServiceError


@pytest.mark.parametrize(
    ("git_url", "expected"),
    [
        ("git@gitlab.com:group/subgroup/project.git", "group/subgroup/project"),
        ("https://gitlab.com/group/project.git", "group/project"),
        ("https://gitlab.example.com/group/project", "group/project"),
    ],
)
def test_project_path_from_git_url(git_url: str, expected: str) -> None:
    assert project_path_from_git_url(git_url) == expected


def _client_with_handler(handler: httpx.MockTransport) -> GitlabClient:
    http_client = httpx.AsyncClient(transport=handler)
    return GitlabClient(
        base_url="https://gitlab.example.com",
        token="secret-token",
        http_client=http_client,
    )


async def test_get_latest_merge_request_state_returns_most_recent() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["PRIVATE-TOKEN"] == "secret-token"
        # request.url.path нормализует %2F обратно в "/" — сырой encoded
        # путь, который реально ушёл в запрос, виден только в raw_path.
        assert request.url.raw_path.startswith(
            b"/api/v4/projects/group%2Fproject/merge_requests",
        )
        return httpx.Response(200, json=[{"state": "merged"}])

    client = _client_with_handler(httpx.MockTransport(handler))

    state = await client.get_latest_merge_request_state(
        project_path="group/project",
        source_branch="feature/RR-00001",
    )

    assert state == "merged"


async def test_get_latest_merge_request_state_returns_none_when_no_mrs() -> None:
    client = _client_with_handler(httpx.MockTransport(lambda request: httpx.Response(200, json=[])))

    state = await client.get_latest_merge_request_state(
        project_path="group/project",
        source_branch="feature/RR-00001",
    )

    assert state is None


async def test_server_error_raises_transient_external_service_error() -> None:
    client = _client_with_handler(
        httpx.MockTransport(lambda request: httpx.Response(503, text="upstream down")),
    )

    with pytest.raises(ExternalServiceError) as exc_info:
        await client.get_latest_merge_request_state(project_path="group/project", source_branch="x")

    assert exc_info.value.is_transient is True


async def test_client_error_raises_permanent_external_service_error() -> None:
    client = _client_with_handler(
        httpx.MockTransport(lambda request: httpx.Response(404, text="not found")),
    )

    with pytest.raises(ExternalServiceError) as exc_info:
        await client.get_latest_merge_request_state(project_path="group/project", source_branch="x")

    assert exc_info.value.is_transient is False


async def test_network_failure_raises_transient_external_service_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("сеть недоступна", request=request)

    client = _client_with_handler(httpx.MockTransport(handler))

    with pytest.raises(ExternalServiceError) as exc_info:
        await client.get_latest_merge_request_state(project_path="group/project", source_branch="x")

    assert exc_info.value.is_transient is True


class TestStatusClassification:
    """Раздел 17.3: какие ответы GitLab временные, какие — постоянные."""

    @pytest.mark.parametrize(
        ("status", "transient"),
        [(408, True), (429, True), (502, True), (404, False), (422, False)],
    )
    async def test_transient_flag(self, status: int, transient: bool) -> None:
        client = _client_with_handler(
            httpx.MockTransport(lambda request: httpx.Response(status, text="ошибка")),
        )

        with pytest.raises(ExternalServiceError) as exc_info:
            await client.get_latest_merge_request_state(project_path="g/p", source_branch="x")

        assert exc_info.value.is_transient is transient
        assert not isinstance(exc_info.value, GitlabAccessDeniedError)

    @pytest.mark.parametrize("status", [401, 403])
    async def test_rejected_token(self, status: int) -> None:
        client = _client_with_handler(
            httpx.MockTransport(lambda request: httpx.Response(status, text="401 Unauthorized")),
        )

        with pytest.raises(GitlabAccessDeniedError) as exc_info:
            await client.get_latest_merge_request_state(project_path="g/p", source_branch="x")

        assert exc_info.value.is_transient is False


class TestGetProject:
    async def test_encoded_path(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.raw_path == b"/api/v4/projects/group%2Fproject"
            return httpx.Response(200, json={"id": 7})

        client = _client_with_handler(httpx.MockTransport(handler))

        assert await client.get_project("group/project") == {"id": 7}


class TestMergeRequestPublication:
    async def test_create_and_update(self) -> None:
        stored: list[dict[str, object]] = []
        methods: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if not request.url.path.endswith("merge_requests") and request.method == "GET":
                return httpx.Response(200, json={"id": 1})
            methods.append(request.method)
            if request.method == "GET":
                assert request.url.params["state"] == "opened"
                assert request.url.params["source_branch"] == "feature/RR-1"
                assert request.url.params["target_branch"] == "main"
                return httpx.Response(200, json=stored)
            payload = json.loads(request.content)
            assert payload["title"] == "Title"
            if request.method == "POST":
                assert payload["target_branch"] == "main"
                stored.append(
                    {
                        "iid": 7,
                        "source_project_id": 1,
                        "web_url": "https://gitlab.example.com/p/-/merge_requests/7",
                    }
                )
            return httpx.Response(200, json=stored[0])

        client = _client_with_handler(httpx.MockTransport(handler))
        args = dict(
            project_path="group/project",
            source_branch="feature/RR-1",
            target_branch="main",
            title="Title",
            description="Description",
        )
        first = await client.ensure_merge_request(**args)
        second = await client.ensure_merge_request(**args)
        assert first["iid"] == second["iid"] == 7
        assert methods == ["GET", "POST", "GET", "PUT"]

    async def test_lost_response(self) -> None:
        stored: list[dict[str, object]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if not request.url.path.endswith("merge_requests"):
                return httpx.Response(200, json={"id": 1})
            if request.method == "GET":
                return httpx.Response(200, json=stored)
            stored.append({"iid": 7, "source_project_id": 1})
            raise httpx.ReadTimeout("response lost", request=request)

        client = _client_with_handler(httpx.MockTransport(handler))
        result = await client.ensure_merge_request(
            project_path="group/project",
            source_branch="feature/RR-1",
            target_branch="main",
            title="Title",
            description="Description",
        )
        assert result["iid"] == 7
        assert len(stored) == 1

    async def test_fork_isolation(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if not request.url.path.endswith("merge_requests"):
                assert request.method == "GET"
                return httpx.Response(200, json={"id": 1})
            if request.method == "GET":
                return httpx.Response(200, json=[{"iid": 9, "source_project_id": 2}])
            assert request.method == "POST"
            return httpx.Response(201, json={"iid": 10, "source_project_id": 1})

        client = _client_with_handler(httpx.MockTransport(handler))
        result = await client.ensure_merge_request(
            project_path="group/project",
            source_branch="feature/RR-1",
            target_branch="main",
            title="Title",
            description="Description",
        )
        assert result["iid"] == 10

    @pytest.mark.parametrize("pagination_header", ["X-Next-Page", "Link"])
    async def test_paginated_lookup(self, pagination_header: str) -> None:
        methods: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.host == "gitlab.example.com"
            if not request.url.path.endswith("merge_requests"):
                if request.method == "PUT":
                    methods.append("PUT")
                    return httpx.Response(200, json={"iid": 7, "source_project_id": 1})
                return httpx.Response(200, json={"id": 1})
            methods.append(request.method)
            assert request.method == "GET"
            if request.url.params["page"] == "1":
                return httpx.Response(
                    200,
                    json=[{"iid": 9, "source_project_id": 2}],
                    headers={
                        pagination_header: "2"
                        if pagination_header == "X-Next-Page"
                        else '<https://untrusted.example/api/merge_requests?page=2>; rel="next"',
                    },
                )
            assert request.url.params["page"] == "2"
            return httpx.Response(200, json=[{"iid": 7, "source_project_id": 1}])

        client = _client_with_handler(httpx.MockTransport(handler))
        result = await client.ensure_merge_request(
            project_path="group/project",
            source_branch="patch-1",
            target_branch="main",
            title="Title",
            description="Description",
        )
        assert result["iid"] == 7
        assert methods == ["GET", "GET", "PUT"]


class TestApiSafety:
    @pytest.mark.parametrize(
        ("status", "headers", "error_type"),
        [
            (403, {}, GitlabAccessDeniedError),
            (302, {"Location": "https://other.example"}, ExternalServiceError),
        ],
    )
    async def test_error_response(
        self,
        status: int,
        headers: dict[str, str],
        error_type: type[ExternalServiceError],
    ) -> None:
        client = _client_with_handler(
            httpx.MockTransport(
                lambda request: httpx.Response(status, headers=headers, text="echoed-secret-token"),
            )
        )
        with pytest.raises(error_type) as error:
            await client.get_project("group/project")
        assert "echoed-secret-token" not in str(error.value)


class TestRemoteChecks:
    async def test_creation_variables(
        self,
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.method == "POST"
            body = json.loads(request.content)
            assert body == {
                "ref": "feature/test",
                "variables": [
                    {"key": "TEST_ONLY", "value": "1", "variable_type": "env_var"},
                    {"key": "TEST_PROFILE", "value": "unit_lint", "variable_type": "env_var"},
                ],
            }
            return httpx.Response(201, json={"id": 42})

        client = _client_with_handler(httpx.MockTransport(handler))
        assert await client.start_test_pipeline(33, "feature/test", "unit_lint") == {"id": 42}
        with pytest.raises(ValueError):
            await client.start_test_pipeline(33, "feature/test", "deploy")

    async def test_rejects_partial_job_list(
        self,
    ) -> None:
        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request.url.params["page"])
            return httpx.Response(200, json=[{"id": 1}] * 100)

        client = _client_with_handler(httpx.MockTransport(handler))
        with pytest.raises(ExternalServiceError, match="500"):
            await client.test_jobs(33, 42)
        assert len(calls) == 5

    async def test_trace_limit(
        self,
    ) -> None:
        client = _client_with_handler(
            httpx.MockTransport(lambda _: httpx.Response(200, content=b"x" * 1024))
        )
        with pytest.raises(ExternalServiceError, match="лимит"):
            await client.test_trace(33, 1, limit=100)

    async def test_trace_redirect_is_rejected(
        self,
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.host == "gitlab.example.com"
            return httpx.Response(302, headers={"Location": "https://external.example/"})

        client = _client_with_handler(httpx.MockTransport(handler))
        with pytest.raises(ExternalServiceError, match="перенаправил"):
            await client.test_trace(33, 1)

    async def test_rate_limit_backoff(
        self,
    ) -> None:
        from clients.gitlab import GitlabRateLimitError

        client = _client_with_handler(
            httpx.MockTransport(lambda _: httpx.Response(429, headers={"Retry-After": "120"}))
        )
        with pytest.raises(GitlabRateLimitError) as failure:
            await client.test_pipeline(33, 42)
        assert failure.value.retry_after_seconds == 120


class TestTraceStreaming:
    @pytest.mark.parametrize("status", [200, 302, 403, 500])
    async def test_stream_checks_status(self, status: int) -> None:
        requests = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            assert request.headers["PRIVATE-TOKEN"] == "secret-token"
            return httpx.Response(
                status,
                content=b"x" * (3 * 1024 * 1024),
                headers={"Location": "https://external.example/"},
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = GitlabClient(
                base_url="https://gitlab.example", token="secret-token", http_client=http
            )
            if status == 200:
                chunks = [chunk async for chunk in client.iter_test_trace(33, 1)]
                assert sum(map(len, chunks)) == 3 * 1024 * 1024
                assert max(map(len, chunks)) <= 65536
            else:
                with pytest.raises(ExternalServiceError):
                    async for _ in client.iter_test_trace(33, 1):
                        pytest.fail("Ответ с ошибкой не должен выдаваться как журнал")
            assert len(requests) == 1

    def test_mask_preserves_environment(self) -> None:
        client = _client_with_handler(httpx.MockTransport(lambda _: httpx.Response(200)))
        environment = {"_GITLAB_API_TOKEN": "repository-secret"}
        values = client.log_environment(environment)
        assert environment == {"_GITLAB_API_TOKEN": "repository-secret"}
        assert set(values.values()) == {"repository-secret", "secret-token"}


class TestRepositoryFiles:
    @pytest.mark.parametrize("status", [200, 404, 403, 503])
    async def test_revision_and_api_errors(self, status: int) -> None:
        async def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.params["ref"] == "a" * 40
            assert request.url.path.endswith("/repository/files/.gitlab/ci/test-only.yml/raw")
            return httpx.Response(status, content=b"include: []")

        client = _client_with_handler(httpx.MockTransport(handler))
        try:
            if status in {200, 404}:
                assert await client.repository_file(33, ".gitlab/ci/test-only.yml", "a" * 40) == (
                    b"include: []" if status == 200 else None
                )
            else:
                with pytest.raises(ExternalServiceError) as raised:
                    await client.repository_file(33, ".gitlab/ci/test-only.yml", "a" * 40)
                assert not isinstance(raised.value, GitlabRequestRejectedError)
                assert raised.value.is_transient is (status == 503)
        finally:
            await client._http_client.aclose()

    async def test_bounds_download(
        self,
    ) -> None:
        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"x" * (64 * 1024 + 1))

        client = _client_with_handler(httpx.MockTransport(handler))
        try:
            with pytest.raises(ExternalServiceError, match="лимит загрузки"):
                await client.repository_file(33, ".gitlab-ci.yml", "a" * 40)
        finally:
            await client._http_client.aclose()
