"""
Шаблоны деплоя. Модуль без зависимостей используется также на SSH-хосте.
"""

from __future__ import annotations

import html
import re

MAX_TEMPLATE_LENGTH = 8000
MAX_MESSAGE_UTF16_UNITS = 4096
SHA_LENGTH = 40
FALLBACK_FIELD_LENGTH = 40
FALLBACK_URL_LENGTH = 256
FALLBACK_COMMIT_LENGTH = 100
FALLBACK_ERROR_LENGTH = 100
UTF16_UNIT_BYTES = 2

VARIABLES = {
    "RUN_NUMBER": ("Номер запуска", "1234", "Всегда"),
    "RUN_URL": (
        "Ссылка на запуск",
        "https://github.com/the-lans/tracker/actions/runs/123456789",
        "Всегда",
    ),
    "REPOSITORY": ("Репозиторий", "the-lans/tracker", "Всегда"),
    "COMMIT_SHA": ("Полный SHA релиза", "9d48981" + "0" * 33, "Всегда"),
    "COMMIT_SHORT_SHA": ("Короткий SHA", "9d48981", "Всегда"),
    "COMMIT_MESSAGE": ("Сообщение коммита", "Обновление Tracker\nПодробности релиза", "Всегда"),
    "STAGE": ("Текущий этап", "Проверка работоспособности", "Всегда"),
    "STATUS": ("Состояние", "Ошибка", "Всегда"),
    "FAILED_STAGE": ("Неуспешный этап", "Проверка работоспособности", "При ошибке"),
    "ERROR_SUMMARY": ("Краткая причина", "Не дождались ответа приложения", "При ошибке"),
    "ROLLBACK_RESULT": (
        "Результат отката",
        "Восстановлена предыдущая версия",
        "Если выполнялся откат",
    ),
}
_PATTERN = re.compile(r"\{\{([^{}]+)\}\}")
_HEADER = (
    "в пайплайне [#{{RUN_NUMBER}}]({{RUN_URL}}) для коммита {{COMMIT_SHORT_SHA}}:\n"
    "SHA: {{COMMIT_SHA}}\n{{COMMIT_MESSAGE}}"
)
DEFAULT_TEMPLATES = {
    "start": "🚀 Новый релиз запущен " + _HEADER,
    "waiting": "⏳ Релиз ожидает завершения активных сессий " + _HEADER,
    "success": "✅ Выкатка релиза завершена " + _HEADER,
    "failure": "❌ Выкатка релиза не завершена "
    + _HEADER
    + "\nЭтап: {{FAILED_STAGE}}\nПричина: {{ERROR_SUMMARY}}\nОткат: {{ROLLBACK_RESULT}}",
}
# Поддерживаются только ссылки Markdown; весь остальной текст — буквальный.
_LINK = re.compile(r"\[([^\]\n]+)\]\(([^\s()]+)\)")


def validate_template(template: str) -> None:
    if not template.strip() or len(template) > MAX_TEMPLATE_LENGTH:
        raise ValueError(f"Шаблон должен содержать от 1 до {MAX_TEMPLATE_LENGTH} символов")
    unknown = set(_PATTERN.findall(template)) - VARIABLES.keys()
    if unknown:
        raise ValueError("Неизвестные переменные: " + ", ".join(sorted(unknown)))


def render_template(template: str, context: dict[str, str], *, prefix: str = "") -> str:
    """
    Однократная подстановка; лимит UTF-16 учитывает эмодзи и HTML-экранирование.
    """
    validate_template(template)
    template = prefix + template
    if not context.get("ROLLBACK_RESULT"):
        template = "\n".join(
            line
            for line in template.split("\n")
            if set(_PATTERN.findall(line)) != {"ROLLBACK_RESULT"}
        )

    # Заполнители не могут создавать разметку или ссылки.
    def escape(value: str) -> str:
        return html.escape(value, quote=True)

    parts: list[str] = []
    position = 0
    for match in _LINK.finditer(template):
        parts.append(
            _PATTERN.sub(
                lambda m: escape(context.get(m[1], "")), escape(template[position : match.start()])
            )
        )
        label = _PATTERN.sub(lambda m: escape(context.get(m[1], "")), escape(match[1]))
        url = _PATTERN.sub(lambda m: escape(context.get(m[1], "")), escape(match[2]))
        if url.startswith("https://"):
            parts.append(f'<a href="{url}">{label}</a>')
        position = match.end()
    parts.append(_PATTERN.sub(lambda m: escape(context.get(m[1], "")), escape(template[position:])))
    result = "".join(parts)
    visible = html.unescape(re.sub(r"<[^>]*>", "", result))
    if len(visible.encode("utf-16-le")) // UTF16_UNIT_BYTES <= MAX_MESSAGE_UTF16_UNITS:
        return result
    # Сокращаем исходные значения и шаблон, не разрезая HTML или ссылку.
    short = {key: value[:FALLBACK_FIELD_LENGTH] for key, value in context.items()}
    short["COMMIT_SHA"] = context.get("COMMIT_SHA", "")[:SHA_LENGTH]
    short["RUN_URL"] = context.get("RUN_URL", "")[:FALLBACK_URL_LENGTH]
    short["COMMIT_MESSAGE"] = context.get("COMMIT_MESSAGE", "")[:FALLBACK_COMMIT_LENGTH] + "…"
    for key in ("ERROR_SUMMARY", "ROLLBACK_RESULT"):
        short[key] = short.get(key, "")[:FALLBACK_ERROR_LENGTH]
    compact = (
        "{{STATUS}}: {{STAGE}}\nSHA: {{COMMIT_SHA}}\n[Запуск CI]({{RUN_URL}})\n"
        "{{COMMIT_MESSAGE}}\n{{FAILED_STAGE}}\n{{ERROR_SUMMARY}}\n{{ROLLBACK_RESULT}}"
    )
    # Другие поля контекста CI имеют ограниченный размер.
    return render_template(compact, short, prefix=prefix)
