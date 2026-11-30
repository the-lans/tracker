"""Сохранять реальные отказы при работе старого кода после отката."""

from alembic import op

revision = "f93adb42e354"
down_revision = "f829ca31d243"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE FUNCTION tracker_capture_legacy_llm_limit() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.status = 'rate_limited'
                AND NEW.rate_limit_resets_at IS NOT NULL
                AND current_setting('tracker.managed_llm_limits', true) IS DISTINCT FROM 'on'
            THEN
                NEW.provider_rate_limit_resets_at := GREATEST(
                    NEW.provider_rate_limit_resets_at, NEW.rate_limit_resets_at
                );
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER tracker_capture_legacy_llm_limit
        BEFORE UPDATE OF status, rate_limit_resets_at ON llm_accounts
        FOR EACH ROW EXECUTE FUNCTION tracker_capture_legacy_llm_limit()
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER tracker_capture_legacy_llm_limit ON llm_accounts")
    op.execute("DROP FUNCTION tracker_capture_legacy_llm_limit()")
