"""Integration tests for additive access_logs query indexes migration.

Tags: TC-AL-18.
"""

from pathlib import Path

from sqlalchemy import text

MIGRATION = (
    Path(__file__).resolve().parents[2]
    / "supabase/migrations/20261130120000_access_logs_query_indexes.sql"
)


def test_access_logs_query_indexes_migration_and_rls__TC_AL_18(db):
    assert MIGRATION.exists(), f"Missing migration file: {MIGRATION}"

    indexes = {
        row[0]
        for row in db.execute(
            text("SELECT indexname FROM pg_indexes WHERE tablename = 'access_logs'")
        ).all()
    }
    assert {
        "access_logs_accessed_at_idx",
        "access_logs_result_accessed_at_idx",
    } <= indexes

    assert db.execute(
        text("SELECT relrowsecurity FROM pg_class WHERE oid = 'public.access_logs'::regclass")
    ).scalar_one()

    for role in ("anon", "authenticated"):
        for priv in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE"):
            assert not db.execute(
                text("SELECT has_table_privilege(:r, 'public.access_logs', :p)"),
                {"r": role, "p": priv},
            ).scalar_one()
