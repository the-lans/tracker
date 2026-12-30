"""`api/profile.py` — профиль, SSH-ключ и подключение к SFTP-шлюзу (раздел 15.1 ТЗ)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from services.sftp_connection import HOST_KEY_FILENAME
from tests.factories import SAMPLE_ECDSA_KEY, SAMPLE_ED25519_FINGERPRINT, SAMPLE_ED25519_KEY

if TYPE_CHECKING:
    from pathlib import Path

    from httpx import AsyncClient
    from sqlalchemy.ext.asyncio import AsyncSession

    from clients.cliproxy import CliproxyManagementClient
    from db.models.users import User
    from tests.cliproxy_support import FakeCliproxy


class TestSshKey:
    async def test_profile_without_key(
        self,
        authed_client: AsyncClient,
        current_user: User,
    ) -> None:
        response = await authed_client.get("/profile")

        assert response.status_code == 200
        assert response.json()["email"] == current_user.email
        assert response.json()["ssh_public_key"] is None
        assert response.json()["ssh_key_fingerprint"] is None

    async def test_set_replace_and_delete(self, authed_client: AsyncClient) -> None:
        first = await authed_client.put(
            "/profile/ssh-key",
            json={"public_key": f" {SAMPLE_ED25519_KEY}\n"},
        )
        replaced = await authed_client.put(
            "/profile/ssh-key",
            json={"public_key": SAMPLE_ECDSA_KEY},
        )
        deleted = await authed_client.delete("/profile/ssh-key")

        assert first.status_code == 200
        assert first.json()["ssh_public_key"] == SAMPLE_ED25519_KEY
        assert first.json()["ssh_key_fingerprint"] == SAMPLE_ED25519_FINGERPRINT
        assert replaced.json()["ssh_public_key"].startswith("ecdsa-sha2-nistp256 ")
        assert deleted.json()["ssh_public_key"] is None

    async def test_invalid_key_is_422(self, authed_client: AsyncClient) -> None:
        response = await authed_client.put("/profile/ssh-key", json={"public_key": "ssh-rsa xxx"})

        assert response.status_code == 422

    async def test_new_key_resets_last_use(
        self,
        authed_client: AsyncClient,
        current_user: User,
        db_session: AsyncSession,
    ) -> None:
        """Раздел 16.2: давность использования считается заново для нового ключа."""
        current_user.ssh_public_key = SAMPLE_ED25519_KEY
        current_user.ssh_key_last_used_at = datetime(2026, 1, 1, tzinfo=UTC)
        await db_session.flush()

        body = {"public_key": SAMPLE_ECDSA_KEY}

        response = await authed_client.put("/profile/ssh-key", json=body)

        assert response.json()["ssh_key_last_used_at"] is None


class TestSftpConnection:
    async def test_with_host_key(
        self,
        authed_client: AsyncClient,
        current_user: User,
        db_session: AsyncSession,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("SFTP_HOST_KEYS_DIR", str(tmp_path))
        monkeypatch.setenv("DOMAIN", "tracker.example.com")
        monkeypatch.setenv("SFTP_PORT", "2222")
        (tmp_path / f"{HOST_KEY_FILENAME}.pub").write_text(SAMPLE_ED25519_KEY)
        current_user.os_username = "dev"
        await db_session.flush()

        response = await authed_client.get("/profile/sftp")

        assert response.json() == {
            "host": "tracker.example.com",
            "port": 2222,
            "username": "dev",
            "host_key_fingerprint": SAMPLE_ED25519_FINGERPRINT,
        }

    async def test_gateway_not_started(
        self,
        authed_client: AsyncClient,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("SFTP_HOST_KEYS_DIR", str(tmp_path))

        response = await authed_client.get("/profile/sftp")

        assert response.json()["host_key_fingerprint"] is None
        assert response.json()["username"] is None


class TestCiAgentModel:
    async def test_model_is_saved_and_returned(
        self,
        authed_client: AsyncClient,
        db_session: AsyncSession,
        current_user: User,
        fake_cliproxy: FakeCliproxy,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from contextlib import asynccontextmanager

        from services import ci_settings
        from tests.factories import make_llm_account

        @asynccontextmanager
        async def proxy() -> AsyncIterator[CliproxyManagementClient]:
            yield fake_cliproxy.client()

        monkeypatch.setattr(ci_settings, "open_cliproxy_client", proxy)
        await make_llm_account(
            db_session,
            owner_id=current_user.id,
            provider="openai",
            credential="model",
        )
        fake_cliproxy.add_credential("model", provider="openai", models=["another-model"])
        await db_session.commit()
        initial = await authed_client.get("/profile")
        assert initial.json()["ci_agent_model"] == "gpt-6-luna"
        saved = await authed_client.put(
            "/profile/ci-agent-model", json={"model": "  another-model  "}
        )
        assert saved.status_code == 200
        assert saved.json()["ci_agent_model"] == "another-model"
        profile = await authed_client.get("/profile")
        assert profile.json()["ci_agent_model"] == "another-model"

    async def test_blank_model_does_not_replace_setting(self, authed_client: AsyncClient) -> None:
        response = await authed_client.put("/profile/ci-agent-model", json={"model": "   "})
        assert response.status_code == 422
        profile = await authed_client.get("/profile")
        assert profile.json()["ci_agent_model"] == "gpt-6-luna"

    async def test_provider_options_and_validation(
        self,
        authed_client: AsyncClient,
        db_session: AsyncSession,
        current_user: User,
        fake_cliproxy: FakeCliproxy,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from contextlib import asynccontextmanager

        from services import ci_settings
        from tests.factories import make_llm_account

        @asynccontextmanager
        async def proxy() -> AsyncIterator[CliproxyManagementClient]:
            yield fake_cliproxy.client()

        monkeypatch.setattr(ci_settings, "open_cliproxy_client", proxy)
        await make_llm_account(
            db_session, owner_id=current_user.id, provider="xai", credential="grok"
        )
        fake_cliproxy.add_credential("grok", provider="xai", models=["grok-ci"])
        # Устаревшая привязка другого провайдера не блокирует рабочие настройки.
        await make_llm_account(
            db_session,
            owner_id=current_user.id,
            provider="google",
            credential="removed",
        )
        await make_llm_account(
            db_session,
            owner_id=current_user.id,
            provider="xai",
            credential="removed-same",
        )
        # Чужой аккаунт не попадает в варианты пользователя.
        import uuid

        from db.models.users import User as UserModel

        other = UserModel(email=f"{uuid.uuid4()}@example.com")
        db_session.add(other)
        await db_session.flush()
        await make_llm_account(
            db_session, owner_id=other.id, provider="google", credential="foreign"
        )
        fake_cliproxy.add_credential("foreign", provider="google", models=["foreign-model"])
        await db_session.commit()
        options = await authed_client.get("/profile/ci-agent-options")
        assert options.status_code == 200
        assert options.json() == [
            {"id": "xai", "label": "Grok (xAI)", "models": ["grok-ci"], "efforts": ["low", "high"]}
        ]
        body = {"provider": "xai", "model": "grok-ci", "effort": "high"}
        saved = await authed_client.put("/profile/ci-agent-model", json=body)
        assert saved.status_code == 200
        assert saved.json()["ci_agent_provider"] == "xai"
        assert saved.json()["ci_agent_effort"] == "high"
        for invalid in ({"provider": "unknown"}, {"model": "foreign-model"}, {"effort": "medium"}):
            response = await authed_client.put("/profile/ci-agent-model", json={**body, **invalid})
            assert response.status_code == 422
        final = (await authed_client.get("/profile")).json()
        assert final["ci_agent_provider"] == "xai"
        assert final["ci_agent_model"] == "grok-ci"
        assert final["ci_agent_effort"] == "high"


class TestGitIdentity:
    async def test_save_replace_and_reset(
        self, authed_client: AsyncClient, current_user: User, db_session: AsyncSession
    ) -> None:
        original_email = current_user.email
        for name, email in [
            (" Ilya Vishinsky ", " thelans@apexplay.games "),
            ("Другой автор", "author@example.com"),
            (None, None),
        ]:
            response = await authed_client.put(
                "/profile/git-identity", json={"git_user_name": name, "git_user_email": email}
            )
            assert response.status_code == 200, response.text
            expected_name = name.strip() if name else None
            expected_email = email.strip() if email else None
            assert response.json()["git_user_name"] == expected_name
            assert response.json()["git_user_email"] == expected_email
            await db_session.refresh(current_user)
            assert (current_user.git_user_name, current_user.git_user_email) == (
                expected_name,
                expected_email,
            )
            assert current_user.email == original_email
            loaded = await authed_client.get("/profile")
            assert loaded.json()["git_user_name"] == expected_name

    @pytest.mark.parametrize(
        ("name", "email"),
        [
            ("Name", None),
            (None, "a@example.com"),
            ("Name", "bad"),
            ("Name", "@example.com"),
            ("Name", "a@"),
            ("Name", "a b@example.com"),
            ("bad\nname", "a@example.com"),
            ("Name", "a@example.com\nextra"),
            ("Name <x>", "a@example.com"),
            ("n" * 201, "a@example.com"),
        ],
    )
    async def test_invalid_identity_rejected(
        self, authed_client: AsyncClient, name: str | None, email: str | None
    ) -> None:
        response = await authed_client.put(
            "/profile/git-identity", json={"git_user_name": name, "git_user_email": email}
        )
        assert response.status_code == 422

    async def test_only_current_account_changes(
        self, authed_client: AsyncClient, db_session: AsyncSession
    ) -> None:
        from tests.factories import make_user

        other = await make_user(db_session)
        other.git_user_name, other.git_user_email = "Other", "other@example.com"
        await db_session.flush()
        response = await authed_client.put(
            "/profile/git-identity",
            json={"git_user_name": "Ilya Vishinsky", "git_user_email": "thelans@apexplay.games"},
        )
        assert response.status_code == 200
        await db_session.refresh(other)
        assert other.git_user_name == "Other"
        assert other.git_user_email == "other@example.com"
