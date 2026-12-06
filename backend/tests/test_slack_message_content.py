"""Преобразование содержимого Slack в текст без потери таблиц."""

from typing import Any

import pytest

from services.slack_message_content import message_content


class TestSlackMessageContent:
    @pytest.mark.parametrize(
        ("item", "expected"),
        [
            pytest.param(
                {
                    "blocks": [
                        {
                            "type": "table",
                            "rows": [
                                [
                                    {"type": "raw_text", "text": "Название"},
                                    {"type": "raw_text", "text": "Цена"},
                                ],
                                [
                                    {
                                        "type": "rich_text",
                                        "elements": [
                                            {
                                                "type": "rich_text_section",
                                                "elements": [{"type": "text", "text": "Кейс"}],
                                            }
                                        ],
                                    },
                                    {"type": "raw_text", "text": "100"},
                                ],
                            ],
                        }
                    ]
                },
                "| Название | Цена |\n| --- | --- |\n| Кейс | 100 |",
                id="table_without_text_fallback",
            ),
            pytest.param(
                {
                    "text": "Итоги",
                    "blocks": [
                        {
                            "type": "table",
                            "rows": [
                                [
                                    {"type": "raw_text", "text": "a|b\nc"},
                                    {"type": "raw_text", "text": "d"},
                                ],
                                [{"type": "raw_text", "text": "e"}],
                            ],
                        }
                    ],
                },
                "Итоги\n\n| a\\|b c | d |\n| --- | --- |\n| e |  |",
                id="table_escapes_cells_and_pads_short_rows",
            ),
            pytest.param(
                {
                    "text": "<@U1> `:smile:` <https://example.com|ссылка>",
                    "blocks": [{"type": "rich_text"}],
                },
                "<@U1> `:smile:` <https://example.com|ссылка>",
                id="plain_message_preserves_mrkdwn",
            ),
            pytest.param(
                {
                    "text": "До\nПосле",
                    "blocks": [
                        {
                            "type": "rich_text",
                            "elements": [
                                {
                                    "type": "rich_text_section",
                                    "elements": [{"type": "text", "text": "До"}],
                                }
                            ],
                        },
                        {"type": "table", "rows": [[{"type": "raw_text", "text": "Ячейка"}]]},
                        {
                            "type": "rich_text",
                            "elements": [
                                {
                                    "type": "rich_text_section",
                                    "elements": [{"type": "text", "text": "После"}],
                                }
                            ],
                        },
                    ],
                },
                "До\n\n| Ячейка |\n| --- |\n\nПосле",
                id="structural_message_preserves_table_position",
            ),
            pytest.param(
                {
                    "text": "Важное условие\nИтоги",
                    "blocks": [
                        {"type": "header", "text": {"type": "plain_text", "text": "Заголовок"}},
                        {
                            "type": "section",
                            "text": {"type": "mrkdwn", "text": "Важное условие"},
                            "fields": [{"type": "plain_text", "text": "Поле"}],
                        },
                        {"type": "table", "rows": [[{"type": "raw_text", "text": "Колонка"}]]},
                        {
                            "type": "rich_text",
                            "elements": [
                                {
                                    "type": "rich_text_section",
                                    "elements": [{"type": "text", "text": "Итоги"}],
                                }
                            ],
                        },
                        {
                            "type": "context",
                            "elements": [{"type": "plain_text", "text": "Пояснение"}],
                        },
                    ],
                },
                "Заголовок\n\nВажное условие\nПоле\n\n| Колонка |\n| --- |\n\nИтоги\n\nПояснение",
                id="table_preserves_section_header_and_context_in_order",
            ),
        ],
    )
    def test_render(self, item: dict[str, Any], expected: str) -> None:
        assert message_content(item) == expected
