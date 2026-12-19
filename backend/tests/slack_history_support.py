"""Часы для существующих сценариев со Slack timestamps 1970 года."""

from datetime import UTC, datetime

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from services import chat_history_policy, chats


@pytest.fixture(autouse=True)
def historic_slack_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Существующие сценарии используют Slack timestamps 1970 года.

    Ограничение актуальной истории проверяется отдельно в test_chat_history_policy.
    """

    async def cutoff(db: AsyncSession) -> datetime:
        return datetime.fromtimestamp(0, UTC)

    monkeypatch.setattr(chat_history_policy, "direct_cutoff", cutoff)
    monkeypatch.setattr(chats, "direct_cutoff", cutoff)
