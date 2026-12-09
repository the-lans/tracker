"""Личные чаты: сохранение черновика, отправка и изоляция."""

import uuid
from pathlib import Path

import pytest
from httpx import AsyncClient
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.chats import Chat
from db.models.users import User
from tasks.chat_generation import generate_chat_reply


async def test_chat_draft_send_and_search(authed_client: AsyncClient) -> None:
    created = await authed_client.post("/chats", json={"title": "Вопрос по API"})
    assert created.status_code == 201
    chat_id = created.json()["id"]
    saved = await authed_client.put(f"/chats/{chat_id}/draft", json={"draft": "Ответ"})
    assert saved.json()["draft"] == "Ответ"
    sent = await authed_client.post(f"/chats/{chat_id}/send")
    assert sent.status_code == 200
    assert sent.json()["content"] == "Ответ"
    assert (await authed_client.post(f"/chats/{chat_id}/send")).status_code == 422
    assert (await authed_client.get(f"/chats/{chat_id}")).json()["draft"] == ""
    messages = (await authed_client.get(f"/chats/{chat_id}/messages")).json()
    assert [message["content"] for message in messages] == ["Ответ"]
    assert len((await authed_client.get("/chats", params={"search": "API"})).json()) == 1
    assert (await authed_client.get("/chats", params={"search": "другой"})).json() == []


async def test_other_users_chat_is_not_visible(
    authed_client: AsyncClient, db_session: AsyncSession, admin_user: User
) -> None:
    chat = Chat(id=uuid.uuid4(), user_id=admin_user.id, title="Чужой чат", draft="")
    db_session.add(chat)
    await db_session.commit()
    assert (await authed_client.get(f"/chats/{chat.id}")).status_code == 404
    assert (
        await authed_client.put(f"/chats/{chat.id}/draft", json={"draft": "x"})
    ).status_code == 404
    assert (await authed_client.get(f"/chats/{chat.id}/messages")).status_code == 404
    assert (await authed_client.get(f"/chats/{chat.id}/outputs")).status_code == 404


async def test_output_files_are_listed_and_downloadable(
    authed_client: AsyncClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("TRACKER_USER_FILES_ROOT", str(tmp_path))
    chat_id = (await authed_client.post("/chats", json={"title": "Ответ"})).json()["id"]
    output = tmp_path / "chats" / chat_id / "output"
    (output / "nested").mkdir(parents=True)
    (output / "nested" / "result.txt").write_text("Результат")
    (output / "secret-link").symlink_to(tmp_path / "outside")
    (tmp_path / "outside").write_text("secret")
    listing = await authed_client.get(f"/chats/{chat_id}/outputs")
    assert listing.json() == [{"path": "output/nested/result.txt", "name": "nested/result.txt"}]
    download = await authed_client.get(
        f"/chats/{chat_id}/files", params={"path": "output/nested/result.txt"}
    )
    assert download.status_code == 200 and download.text == "Результат"
    assert (
        await authed_client.get(f"/chats/{chat_id}/files", params={"path": "output/secret-link"})
    ).status_code == 422


async def test_chat_generation_is_rejected_during_deployment(
    authed_client: AsyncClient, redis_client: Redis
) -> None:
    from services.maintenance import MAINTENANCE_KEY

    chat_id = (await authed_client.post("/chats", json={"title": "Вопрос"})).json()["id"]
    await redis_client.set(MAINTENANCE_KEY, "1")
    try:
        response = await authed_client.post(f"/chats/{chat_id}/generate", json={"prompt": "Ответь"})
        assert response.status_code == 503
        chat = (await authed_client.get(f"/chats/{chat_id}")).json()
        assert chat["generation_status"] == "idle"
    finally:
        await redis_client.delete(MAINTENANCE_KEY)


@pytest.mark.parametrize("body", [{}, {"prompt": ""}, {"prompt": "   "}])
async def test_generation_without_prompt_uses_chat_context(
    body: dict[str, str],
    authed_client: AsyncClient,
    db_session: AsyncSession,
    redis_client: Redis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queued: list[str] = []
    monkeypatch.setattr(
        generate_chat_reply, "delay", lambda chat_id, generation_id: queued.append(chat_id)
    )
    chat_id = (await authed_client.post("/chats", json={"title": "Вопрос"})).json()["id"]
    await authed_client.post(
        f"/chats/{chat_id}/messages", json={"author": "Собеседник", "content": "Когда релиз?"}
    )
    response = await authed_client.post(f"/chats/{chat_id}/generate", json=body)
    assert response.status_code == 202
    assert response.json()["generation_status"] == "queued" and queued == [chat_id]
    saved = await db_session.get(Chat, uuid.UUID(chat_id), populate_existing=True)
    assert saved is not None and saved.generation_prompt == ""


@pytest.mark.parametrize(
    "extension,media_type", [("png", "image/png"), ("jpg", "image/jpeg"), ("webp", "image/webp")]
)
async def test_image_preview_is_private_and_inline(
    extension: str,
    media_type: str,
    authed_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("TRACKER_USER_FILES_ROOT", str(tmp_path))
    chat_id = (await authed_client.post("/chats", json={"title": "Картинка"})).json()["id"]
    root = tmp_path / "chats" / chat_id / "slack"
    root.mkdir(parents=True)
    (root / f"image.{extension}").write_bytes(b"image-data")
    path = f"/chats/{chat_id}/files"
    response = await authed_client.get(
        path, params={"path": f"slack/image.{extension}", "preview": "true"}
    )
    assert response.status_code == 200 and response.headers["content-type"] == media_type
    assert response.headers["content-disposition"].startswith("inline;")
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    download = await authed_client.get(path, params={"path": f"slack/image.{extension}"})
    assert download.headers["content-type"] == "application/octet-stream"
    assert download.headers["content-disposition"].startswith("attachment;")


@pytest.mark.parametrize("extension", ["svg", "html", "pdf"])
async def test_active_documents_are_not_served_as_image_previews(
    extension: str,
    authed_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("TRACKER_USER_FILES_ROOT", str(tmp_path))
    chat_id = (await authed_client.post("/chats", json={"title": "Файл"})).json()["id"]
    root = tmp_path / "chats" / chat_id / "slack"
    root.mkdir(parents=True)
    (root / f"file.{extension}").write_text("<script>alert(1)</script>")
    response = await authed_client.get(
        f"/chats/{chat_id}/files", params={"path": f"slack/file.{extension}", "preview": "true"}
    )
    assert response.status_code == 422


async def test_image_preview_does_not_expose_another_users_file(
    authed_client: AsyncClient,
    db_session: AsyncSession,
    admin_user: User,
) -> None:
    chat = Chat(id=uuid.uuid4(), user_id=admin_user.id, title="Чужая картинка")
    db_session.add(chat)
    await db_session.commit()
    response = await authed_client.get(
        f"/chats/{chat.id}/files", params={"path": "slack/image.png", "preview": "true"}
    )
    assert response.status_code == 404


async def test_large_image_can_be_downloaded_but_not_previewed(
    authed_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("TRACKER_USER_FILES_ROOT", str(tmp_path))
    chat_id = (await authed_client.post("/chats", json={"title": "Большая картинка"})).json()["id"]
    root = tmp_path / "chats" / chat_id / "slack"
    root.mkdir(parents=True)
    with (root / "large.png").open("wb") as image:
        image.truncate(25 * 1024 * 1024 + 1)
    response = await authed_client.get(
        f"/chats/{chat_id}/files", params={"path": "slack/large.png", "preview": "true"}
    )
    assert response.status_code == 422
    download = await authed_client.get(
        f"/chats/{chat_id}/files",
        params={"path": "slack/large.png"},
        headers={"Range": "bytes=0-9"},
    )
    assert download.status_code == 206 and len(download.content) == 10


async def test_discussion_is_private_and_never_sent_to_slack(
    authed_client: AsyncClient,
    db_session: AsyncSession,
    admin_user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(generate_chat_reply, "delay", lambda *args: None)
    chat_id = (await authed_client.post("/chats", json={"title": "Личный разбор"})).json()["id"]
    await authed_client.put(f"/chats/{chat_id}/draft", json={"draft": "Публичный черновик"})
    empty = await authed_client.post(
        f"/chats/{chat_id}/generate", json={"mode": "discussion", "prompt": "  "}
    )
    assert empty.status_code == 422
    queued = await authed_client.post(
        f"/chats/{chat_id}/generate", json={"mode": "discussion", "prompt": "Объясни контекст"}
    )
    assert queued.status_code == 202
    assert queued.json()["draft"] == "Публичный черновик"
    messages = (await authed_client.get(f"/chats/{chat_id}/messages")).json()
    assert len(messages) == 1 and messages[0]["local_prompt"] == "Объясни контекст"
    assert messages[0]["local_status"] == "queued" and messages[0]["content"] == ""
    from db.models.chats import ChatMessage

    other = Chat(id=uuid.uuid4(), user_id=admin_user.id, title="Чужое обсуждение")
    db_session.add(other)
    await db_session.flush()
    db_session.add(
        ChatMessage(
            chat_id=other.id,
            author=admin_user.email,
            content="Личный ответ",
            local_prompt="Личный промпт",
            local_status="idle",
        )
    )
    await db_session.commit()
    assert (await authed_client.get(f"/chats/{other.id}/messages")).status_code == 404
    again = await authed_client.post(
        f"/chats/{chat_id}/generate", json={"mode": "discussion", "prompt": "Повтор"}
    )
    assert again.status_code == 409
    assert (await authed_client.post(f"/chats/{chat_id}/send")).status_code == 409


class TestChatComposer:
    async def test_fields_survive_navigation(
        self,
        authed_client: AsyncClient,
    ) -> None:
        first = (await authed_client.post("/chats", json={"title": "Первый"})).json()["id"]
        second = (await authed_client.post("/chats", json={"title": "Второй"})).json()["id"]
        saved = await authed_client.put(
            f"/chats/{first}/draft", json={"draft": "Ответ первого", "prompt": "Промпт первого"}
        )
        assert saved.status_code == 200
        assert saved.json()["reply_prompt"] == "Промпт первого"
        await authed_client.put(f"/chats/{second}/draft", json={"prompt": "Другой промпт"})
        current = (await authed_client.get(f"/chats/{first}")).json()
        assert current["draft"] == "Ответ первого" and current["reply_prompt"] == "Промпт первого"
        # Запись одного поля не очищает другое, пустые строки тоже сохраняются.
        await authed_client.put(f"/chats/{first}/draft", json={"prompt": ""})
        current = (await authed_client.get(f"/chats/{first}")).json()
        assert current["draft"] == "Ответ первого" and current["reply_prompt"] == ""
        assert (await authed_client.put(f"/chats/{first}/draft", json={})).status_code == 422

    async def test_snapshot_conflict_is_atomic(self, authed_client: AsyncClient) -> None:
        created = await authed_client.post("/chats", json={"title": "Конкурентные правки"})
        chat_id = created.json()["id"]
        path = f"/chats/{chat_id}/draft"
        initial = {
            "draft": "Первый",
            "prompt": "Исходный",
            "expected_draft": "",
            "expected_prompt": "",
        }
        assert (await authed_client.put(path, json=initial)).status_code == 200
        # Повтор после потерянного сетевого ответа идемпотентен.
        assert (await authed_client.put(path, json=initial)).status_code == 200
        conflict = await authed_client.put(
            path,
            json={
                "draft": "Устаревший",
                "prompt": "Не записывать частично",
                "expected_draft": "",
                "expected_prompt": "Исходный",
            },
        )
        assert conflict.status_code == 409
        assert conflict.json()["error"]["code"] == "chat_composer_conflict"
        current = (await authed_client.get(f"/chats/{chat_id}")).json()
        assert (current["draft"], current["reply_prompt"]) == ("Первый", "Исходный")
        cleared = await authed_client.put(path, json={"draft": "", "expected_draft": "Первый"})
        assert cleared.status_code == 200
        assert cleared.json()["reply_prompt"] == "Исходный"


class TestApiChats:
    async def test_generation_claim_allows_edits_but_prevents_parallel_generation_and_sending(
        self, authed_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        queued: list[tuple[str, str]] = []
        monkeypatch.setattr(
            generate_chat_reply,
            "delay",
            lambda chat_id, generation_id: queued.append((chat_id, generation_id)),
        )
        created = await authed_client.post("/chats", json={"title": "Вопрос"})
        chat_id = created.json()["id"]
        await authed_client.put(f"/chats/{chat_id}/draft", json={"draft": "Старый черновик"})
        response = await authed_client.post(
            f"/chats/{chat_id}/generate", json={"prompt": "Подготовь ответ"}
        )
        assert response.status_code == 202
        assert response.json()["generation_status"] == "queued"
        assert response.json()["draft"] == "Старый черновик"
        assert queued and queued[0][0] == chat_id
        assert (
            await authed_client.post(f"/chats/{chat_id}/generate", json={"prompt": "Ещё раз"})
        ).status_code == 409
        assert (
            await authed_client.put(f"/chats/{chat_id}/draft", json={"draft": "Новый"})
        ).status_code == 200
        assert (await authed_client.post(f"/chats/{chat_id}/send")).status_code == 409
        prompt_saved = await authed_client.put(
            f"/chats/{chat_id}/draft", json={"prompt": "Следующий промпт"}
        )
        assert prompt_saved.status_code == 200
        assert prompt_saved.json()["reply_prompt"] == "Следующий промпт"
        assert prompt_saved.json()["draft"] == "Новый"
