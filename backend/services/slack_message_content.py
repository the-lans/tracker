"""Текст структурных сообщений Slack для хранения и контекста модели."""

from typing import Any


def _text(element: Any) -> str:
    if not isinstance(element, dict):
        return ""
    kind = element.get("type")
    if kind in {"text", "raw_text", "plain_text", "mrkdwn"}:
        text = str(element.get("text", ""))
        style = element.get("style")
        return f"`{text}`" if isinstance(style, dict) and style.get("code") else text
    if kind == "user":
        return f"<@{element.get('user_id', '')}>"
    if kind == "emoji":
        return f":{element.get('name', '')}:"
    if kind == "link":
        return f"<{element.get('url', '')}|{element.get('text') or element.get('url', '')}>"
    if kind in {"section", "header"}:
        fields = element.get("fields", [])
        if not isinstance(fields, list):
            fields = []
        return "\n".join(
            filter(
                None,
                [
                    _text(element.get("text")),
                    *(_text(field) for field in fields),
                ],
            )
        )
    children = element.get("elements", [])
    if not isinstance(children, list):
        return ""
    separator = "\n" if kind in {"rich_text", "rich_text_list", "context"} else ""
    text = separator.join(_text(child) for child in children)
    return "```" + text + "```" if kind == "rich_text_preformatted" else text


def message_content(item: dict[str, Any]) -> str:
    """
    Сохраняем исходный mrkdwn и добавляем отсутствующие в fallback таблицы.
    """
    text = item.get("text")
    result = text if isinstance(text, str) else ""
    blocks = item.get("blocks")
    if not isinstance(blocks, list):
        return result
    ordered: list[str] = []
    has_structured_text = False
    has_table = False
    for block in blocks:
        if isinstance(block, dict) and block.get("type") in {
            "rich_text",
            "section",
            "header",
            "context",
        }:
            ordered.append(_text(block))
            has_structured_text = True
        if not isinstance(block, dict) or block.get("type") != "table":
            continue
        rows = block.get("rows")
        if not isinstance(rows, list) or not rows:
            continue
        cells = [
            [_text(cell).replace("|", "\\|").replace("\n", " ") for cell in row]
            for row in rows
            if isinstance(row, list)
        ]
        if not cells or not max(map(len, cells)):
            continue
        width = max(map(len, cells))
        lines = ["| " + " | ".join(row + [""] * (width - len(row))) + " |" for row in cells]
        lines.insert(1, "| " + " | ".join(["---"] * width) + " |")
        table = "\n".join(lines)
        has_table = True
        ordered.append(table)
        result += "\n\n" + table
    if has_table and has_structured_text:
        return "\n\n".join(ordered).strip()
    return result.strip() if has_table else result
