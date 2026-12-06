"""Ссылка на корень треда в Events API и результатах поиска Slack."""

from datetime import timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

SEARCH_DATE_OVERLAP = timedelta(days=1)


def thread_root(message: dict[str, Any]) -> str | None:
    thread = message.get("thread_ts")
    if isinstance(thread, str):
        return thread
    permalink = message.get("permalink")
    if isinstance(permalink, str):
        try:
            return parse_qs(urlsplit(permalink).query).get("thread_ts", [None])[0]
        except ValueError:
            return None
    return None
