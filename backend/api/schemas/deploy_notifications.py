"""
Контракты административных настроек уведомлений деплоя.
"""

from pydantic import BaseModel, Field, SecretStr

from services.deploy_settings import MAX_CHANNEL_LENGTH
from services.deploy_templates import DEFAULT_TEMPLATES, MAX_TEMPLATE_LENGTH


class DeployTelegramBody(BaseModel):
    enabled: bool = False
    waiting_enabled: bool = True
    channel: str | None = Field(default=None, max_length=MAX_CHANNEL_LENGTH)
    templates: dict[str, str] = Field(default_factory=lambda: dict(DEFAULT_TEMPLATES))


class DeployTelegramUpdate(DeployTelegramBody):
    token: SecretStr | None = None
    clear_token: bool = False


class DeployTelegramResponse(DeployTelegramBody):
    token_set: bool


class PreviewBody(BaseModel):
    template: str = Field(max_length=MAX_TEMPLATE_LENGTH)
