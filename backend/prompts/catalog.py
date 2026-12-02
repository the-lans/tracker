"""
Фиксированный каталог текстов, поставляемый вместе с Tracker.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from string import Formatter
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

PromptKind = Literal["system", "message"]
PromptTexts = dict[str, str]
MAX_PROMPT_CHARS = 100_000
_CATALOG_PATH = Path(__file__).with_name("catalog.json")


def template_fields(text: str) -> set[str]:
    fields: set[str] = set()
    for _, name, spec, conversion in Formatter().parse(text):
        if name is None:
            continue
        if not name.isidentifier() or spec or conversion:
            raise ValueError("Допустимы только простые переменные вида {name}")
        fields.add(name)
    return fields


class PromptDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    key: str
    title: str
    kind: PromptKind
    description: str
    text: str = Field(min_length=1, max_length=MAX_PROMPT_CHARS)
    variables: dict[str, str]

    @model_validator(mode="after")
    def valid_template(self) -> PromptDefinition:
        if self.variables and template_fields(self.text) != set(self.variables):
            raise ValueError("Переменные каталога не соответствуют шаблону")
        return self


@lru_cache(maxsize=1)
def definitions() -> dict[str, PromptDefinition]:
    entries = [
        PromptDefinition.model_validate(item) for item in json.loads(_CATALOG_PATH.read_text())
    ]
    result = {entry.key: entry for entry in entries}
    if len(result) != len(entries):
        raise ValueError("Повторяющийся ключ в каталоге промптов")
    return result


def prompt_text(key: str, texts: PromptTexts | None = None) -> str:
    definition = definitions()[key]
    return definition.text if texts is None else texts.get(key, definition.text)
