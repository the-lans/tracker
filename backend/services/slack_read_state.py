"""Повторные проверки известных недоступных объектов Slack."""

from datetime import UTC, datetime, timedelta

from db.models.chats import SlackConnection

_READ_RETRY_DELAY = timedelta(days=1)


# Известный недоступный объект не запрашиваем каждые 15 минут.
# Проверяем снова через сутки; временные и ошибки авторизации сюда не попадают.
def read_key(channel: str, thread_ts: str | None = None) -> str:
    return channel + ":" + (thread_ts or "")


def read_due(connection: SlackConnection, channel: str, thread_ts: str | None = None) -> bool:
    entry = (connection.unavailable_reads or {}).get(read_key(channel, thread_ts))
    if entry is None:
        return True
    try:
        return datetime.now(UTC) >= datetime.fromisoformat(entry["retry_at"])
    except (KeyError, ValueError):
        return True


def mark_read(
    connection: SlackConnection, channel: str, thread_ts: str | None, code: str | None
) -> None:
    records = dict(connection.unavailable_reads or {})
    key = read_key(channel, thread_ts)
    if code is None:
        records.pop(key, None)
    else:
        records[key] = {
            "channel_id": channel,
            "thread_ts": thread_ts or "",
            "code": code,
            "retry_at": (datetime.now(UTC) + _READ_RETRY_DELAY).isoformat(),
        }
    connection.unavailable_reads = records
