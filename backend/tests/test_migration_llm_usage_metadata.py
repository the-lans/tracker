"""Миграция метаданных сохраняет аккаунты и допускает откат приложения."""

from __future__ import annotations

import uuid

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from tests.migration_support import run_alembic


class TestUsageMetadataMigration:
    async def test_upgrade_and_downgrade(self, *, scratch_database: str) -> None:
        run_alembic(scratch_database, "upgrade", "e506f708a910")
        engine = create_async_engine(scratch_database)
        owner_id, account_id = uuid.uuid4(), uuid.uuid4()
        try:
            async with engine.begin() as conn:
                await conn.execute(
                    sa.text(
                        "INSERT INTO users (id, email, role, is_active) "
                        "VALUES (:id, 'limits@example.com', 'user', true)"
                    ),
                    {"id": owner_id},
                )
                await conn.execute(
                    sa.text(
                        "INSERT INTO llm_accounts "
                        "(id, label, cliproxy_prefix, switch_order, created_by, "
                        "status, usage_5h_pct) "
                        "VALUES (:id, 'старый аккаунт', 'acc-migration', 0, :owner, 'active', 42)"
                    ),
                    {"id": account_id, "owner": owner_id},
                )
            run_alembic(scratch_database, "upgrade", "f718b920c132")
            async with engine.connect() as conn:
                row = (
                    await conn.execute(
                        sa.text(
                            "SELECT usage_5h_pct, usage_5h_supported, usage_week_supported, "
                            "usage_plan, usage_attempted_at, usage_error "
                            "FROM llm_accounts WHERE id=:id"
                        ),
                        {"id": account_id},
                    )
                ).one()
                assert row[0] == 42
                assert tuple(row[1:]) == (None, None, None, None, None)
            async with engine.begin() as conn:
                await conn.execute(
                    sa.text(
                        "UPDATE llm_accounts SET status='rate_limited', "
                        "rate_limit_resets_at='2030-01-01T00:00:00+00:00' WHERE id=:id"
                    ),
                    {"id": account_id},
                )
            run_alembic(scratch_database, "upgrade", "f829ca31d243")
            async with engine.connect() as conn:
                until, provider_until = (
                    await conn.execute(
                        sa.text(
                            "SELECT rate_limit_resets_at, provider_rate_limit_resets_at "
                            "FROM llm_accounts WHERE id=:id"
                        ),
                        {"id": account_id},
                    )
                ).one()
                assert provider_until == until
                assert provider_until is not None
            run_alembic(scratch_database, "upgrade", "f93adb42e354")
            async with engine.begin() as conn:
                await conn.execute(
                    sa.text(
                        "UPDATE llm_accounts SET status='active', "
                        "provider_rate_limit_resets_at=NULL "
                        "WHERE id=:id"
                    ),
                    {"id": account_id},
                )
                await conn.execute(
                    sa.text(
                        "UPDATE llm_accounts SET status='rate_limited', "
                        "rate_limit_resets_at='2031-01-01T00:00:00+00:00' WHERE id=:id"
                    ),
                    {"id": account_id},
                )
                until, provider_until = (
                    await conn.execute(
                        sa.text(
                            "SELECT rate_limit_resets_at, provider_rate_limit_resets_at "
                            "FROM llm_accounts WHERE id=:id"
                        ),
                        {"id": account_id},
                    )
                ).one()
                assert until == provider_until
            run_alembic(scratch_database, "downgrade", "f829ca31d243")
            async with engine.connect() as conn:
                assert (
                    await conn.execute(
                        sa.text(
                            "SELECT count(*) FROM pg_trigger "
                            "WHERE tgname='tracker_capture_legacy_llm_limit'"
                        )
                    )
                ).scalar_one() == 0
            run_alembic(scratch_database, "upgrade", "f93adb42e354")
            run_alembic(scratch_database, "downgrade", "f829ca31d243")
            run_alembic(scratch_database, "downgrade", "f718b920c132")
            run_alembic(scratch_database, "downgrade", "e506f708a910")
            async with engine.connect() as conn:
                assert (
                    await conn.execute(
                        sa.text("SELECT usage_5h_pct FROM llm_accounts WHERE id=:id"),
                        {"id": account_id},
                    )
                ).scalar_one() == 42
            run_alembic(scratch_database, "upgrade", "f718b920c132")
        finally:
            await engine.dispose()
