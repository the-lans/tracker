"""Доверенные адреса картинок Slack для браузера."""

from urllib.parse import urlsplit


def slack_image_url(value: object) -> str | None:
    """Браузер загружает только HTTPS-аватары Slack/CDN без токена и Referer."""
    if not isinstance(value, str) or len(value) > 2048:
        return None
    try:
        url = urlsplit(value)
        host = (url.hostname or "").lower()
        allowed = host == "secure.gravatar.com" or any(
            host == domain or host.endswith("." + domain)
            for domain in ("slack.com", "slack-edge.com", "slack-imgs.com")
        )
        if (
            url.scheme == "https"
            and allowed
            and not url.username
            and not url.password
            and url.port in (None, 443)
        ):
            return value
    except ValueError:
        pass
    return None
