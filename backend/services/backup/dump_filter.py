"""
Отбор строк COPY из plain pg_dump; SQL/схема и экранирование не меняются.
"""

from __future__ import annotations

import re
from collections import defaultdict
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncConnection

from db.base import Base
from services.backup.retention import Redaction, RetentionPlan

COPY_HEADER = re.compile(rb"^COPY public\.([a-z_][a-z0-9_]*) \(([^\n]+)\) FROM stdin;\r?\n$")


async def retention_rules(
    connection: AsyncConnection, plan: RetentionPlan
) -> dict[str, dict[str, set[str]]]:
    rules: dict[str, dict[str, set[str]]] = {}
    removed_keys: dict[tuple[str, str], set[Any]] = {}
    for table in Base.metadata.sorted_tables:
        conditions = []
        table_rules: dict[str, set[str]] = {}
        initial = plan.row_ids.get(table.name, set())
        if initial:
            key = next(iter(table.primary_key.columns))
            conditions.append(
                key == sa.any_(sa.bindparam(None, list(initial), type_=sa.ARRAY(key.type)))
            )
            table_rules[key.name] = {str(value) for value in initial}
        for fk in table.foreign_keys:
            values = removed_keys.get((fk.column.table.name, fk.column.name), set())
            if not values:
                continue
            if fk.ondelete != "CASCADE":
                raise ValueError(
                    "Срок хранения затрагивает неподдерживаемую связь "
                    f"{table.name}.{fk.parent.name}"
                )
            conditions.append(
                fk.parent
                == sa.any_(sa.bindparam(None, list(values), type_=sa.ARRAY(fk.parent.type)))
            )
            table_rules.setdefault(fk.parent.name, set()).update(str(value) for value in values)
        if not conditions:
            continue
        keys = list(table.primary_key.columns)
        rows = (await connection.execute(sa.select(*keys).where(sa.or_(*conditions)))).all()
        for index, key in enumerate(keys):
            removed_keys[table.name, key.name] = {row[index] for row in rows}
        rules[table.name] = table_rules
    return rules


def _copy_field(value: str | None) -> bytes:
    if value is None:
        return b"\\N"
    return (
        value.replace("\\", "\\\\")
        .replace("\t", "\\t")
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .encode()
    )


class CopyFilter:
    def __init__(
        self,
        rules: dict[str, dict[str, set[str]]],
        redactions: dict[str, list[Redaction]] | None = None,
    ) -> None:
        self.rules = rules
        self.skipped: dict[str, int] = defaultdict(int)
        self.table: str | None = None
        self.columns: list[str] = []
        self.matches: list[tuple[int, set[bytes]]] = []
        self.redactions = redactions or {}
        self.replacements: dict[int, dict[bytes, dict[int, bytes]]] = {}

    def line(self, line: bytes) -> bytes:
        if self.table is None:
            header = COPY_HEADER.match(line)
            if header:
                self.table = header[1].decode("ascii")
                self.columns = [
                    column.strip().strip(b'"').decode("ascii") for column in header[2].split(b",")
                ]
                self.matches = [
                    (self.columns.index(name), {v.encode() for v in values})
                    for name, values in self.rules.get(self.table, {}).items()
                ]
                self.replacements = {}
                for item in self.redactions.get(self.table, []):
                    by_value = self.replacements.setdefault(
                        self.columns.index(item.match_column), {}
                    )
                    replacements = by_value.setdefault(item.match_value.encode(), {})
                    replacements.update(
                        {
                            self.columns.index(column): _copy_field(value)
                            for column, value in item.replacements.items()
                        }
                    )
            return line
        if line.rstrip(b"\r\n") == b"\\.":
            self.table = None
            self.matches = []
            self.replacements = {}
            return line
        if self.matches or self.replacements:
            fields = line.rstrip(b"\r\n").split(b"\t")
            if len(fields) != len(self.columns):
                raise ValueError("Некорректная строка COPY в резервной копии")
            if any(fields[index] in values for index, values in self.matches):
                self.skipped[self.table] += 1
                return b""
            changed = False
            for index, by_value in self.replacements.items():
                if matched := by_value.get(fields[index]):
                    for column, replacement in matched.items():
                        fields[column] = replacement
                    changed = True
            if changed:
                return b"\t".join(fields) + b"\n"
        return line
