"""Единое ограничение названий чатов в хранении, API и контексте промпта."""

MAX_CHAT_TITLE_CONTENT_LENGTH = 162
MAX_CHAT_TITLE_LENGTH = MAX_CHAT_TITLE_CONTENT_LENGTH + 3


def short_chat_title(title: str) -> str:
    if len(title) <= MAX_CHAT_TITLE_CONTENT_LENGTH or (
        len(title) == MAX_CHAT_TITLE_LENGTH and title.endswith("...")
    ):
        return title
    return title[:MAX_CHAT_TITLE_CONTENT_LENGTH] + "..."
