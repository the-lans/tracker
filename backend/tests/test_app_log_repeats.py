"""
Одинаковые фоновые ошибки ограничены по частоте; новые события не теряются.
"""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from app_logging import app_logs
from db.models.enums import AppLogLevel
from db.models.events import Event
from db.models.logs import AppLog
from db.models.periodic import PeriodicTask
from db.session import async_session_factory
from tasks.periodic import _run_periodic_async
from tests.test_periodic_tasks import _make_interval_task
from tests.test_plan_mode import _non_closing_session_factory


class TestAppLogRepeats:
    async def test_repeat_window(
        self, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            app_logs, "async_session_factory", _non_closing_session_factory(db_session)
        )
        source = f"repeat-{uuid.uuid4()}"

        async def insert(message: str, *, repeat: bool = True) -> None:
            await app_logs._insert(
                AppLog(
                    level=AppLogLevel.ERROR,
                    source=source,
                    message=message,
                    context={},
                    created_at=datetime.now(UTC),
                ),
                repeat_after=timedelta(minutes=30) if repeat else None,
            )

        async def logs() -> list[AppLog]:
            return list(
                await db_session.scalars(
                    sa.select(AppLog).where(AppLog.source == source).order_by(AppLog.created_at)
                )
            )

        await insert("Ошибка A")
        await insert("Ошибка A")
        assert len(await logs()) == 1
        await insert("Ошибка B")
        await insert("Ошибка A")
        assert len(await logs()) == 3
        # Убираем из окна все прежние события: эмулируем течение времени.
        for row in await logs():
            row.created_at = datetime.now(UTC) - timedelta(minutes=31)
        await db_session.commit()
        await insert("Ошибка A")
        assert len(await logs()) == 4
        await insert("Ошибка A", repeat=False)
        assert len(await logs()) == 5

    async def test_concurrent_repeats(self, run_migrations: None) -> None:
        source = f"concurrent-{uuid.uuid4()}"
        try:
            await asyncio.gather(
                *(
                    app_logs._insert(
                        AppLog(level=AppLogLevel.ERROR, source=source, message="Сбой", context={}),
                        repeat_after=timedelta(minutes=30),
                    )
                    for _ in range(8)
                )
            )
            async with async_session_factory() as session:
                assert (
                    await session.scalar(
                        sa.select(sa.func.count())
                        .select_from(AppLog)
                        .where(AppLog.source == source)
                    )
                    == 1
                )
        finally:
            async with async_session_factory() as session:
                await session.execute(sa.delete(AppLog).where(AppLog.source == source))
                await session.commit()

    async def test_periodic_new_incident_is_not_suppressed(self, run_migrations: None) -> None:
        name = f"repeat-{uuid.uuid4()}"
        source = f"periodic.{name}"
        async with async_session_factory() as session:
            session.add(_make_interval_task(name=name))
            await session.commit()

        error: str | None = "Ошибка A"

        async def body(_session: AsyncSession) -> None:
            if error is not None:
                raise RuntimeError(error)

        async def count() -> int:
            async with async_session_factory() as session:
                return (
                    await session.scalar(
                        sa.select(sa.func.count())
                        .select_from(AppLog)
                        .where(AppLog.source == source)
                    )
                    or 0
                )

        try:
            await _run_periodic_async(name, body)
            await _run_periodic_async(name, body)
            assert await count() == 1
            error = "Ошибка B"
            await _run_periodic_async(name, body)
            assert await count() == 2
            error = None
            await _run_periodic_async(name, body)
            error = "Ошибка B"
            await _run_periodic_async(name, body)
            assert await count() == 3
        finally:
            async with async_session_factory() as session:
                await session.execute(sa.delete(AppLog).where(AppLog.source == source))
                await session.execute(
                    sa.delete(Event).where(
                        sa.or_(Event.body == name, Event.body.startswith(f"{name}:"))
                    )
                )
                await session.execute(sa.delete(PeriodicTask).where(PeriodicTask.name == name))
                await session.commit()
                assert (
                    await session.scalar(
                        sa.select(sa.func.count())
                        .select_from(Event)
                        .where(Event.body.contains(name, autoescape=True))
                    )
                    == 0
                )
