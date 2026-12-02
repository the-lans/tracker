"""
Карточки предустановленных сообщений Tracker.
"""

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from prompts.catalog import MAX_PROMPT_CHARS, PromptKind


class AgentPromptResponse(BaseModel):
    key: str
    title: str
    description: str
    kind: PromptKind
    text: str
    default_text: str
    variables: dict[str, str]
    overridden: bool
    revision: int
    updated_at: datetime | None


class AgentPromptUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=MAX_PROMPT_CHARS)
    revision: int = Field(ge=0)
