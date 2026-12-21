"""Работоспособность HTTP-стека с установленными зависимостями."""

from fastapi import FastAPI
from fastapi.testclient import TestClient


class TestHttpStack:
    def test_http_telemetry_contract(self) -> None:
        app = FastAPI()

        @app.get("/")
        async def index() -> dict[str, str]:
            return {"status": "ok"}

        with TestClient(app) as client:
            response = client.get("/")
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}
