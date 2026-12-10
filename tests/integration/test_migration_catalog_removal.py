"""QD-36 migrations: backfill, constraints, indexes, grants and notification snapshot rule."""

from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

MIGRATIONS = Path(__file__).resolve().parents[2] / "supabase/migrations"
STATUS_MIGRATION = MIGRATIONS / "20261210073807_catalog_removal_status.sql"


@pytest.fixture
def rollback_conn(admin_engine):
    """Admin connection whose changes are always rolled back."""
    with admin_engine.execution_options(isolation_level="READ COMMITTED").connect() as conn:
        tx = conn.begin()
        try:
            yield conn
        finally:
            tx.rollback()


def _insert_med(conn, **cols) -> int:
    names = ["name", *cols]
    values = {"name": f"QD36 migration {uuid4().hex}", **cols}
    placeholders = [
        "CAST(:source AS catalog_source)" if n == "source" else f":{n}" for n in names
    ]
    return conn.execute(
        text(
            f"INSERT INTO medications ({', '.join(names)}) "
            f"VALUES ({', '.join(placeholders)}) RETURNING id"
        ),
        values,
    ).scalar_one()


def _rejected(conn, sql: str, params: dict | None = None) -> bool:
    savepoint = conn.begin_nested()
    try:
        conn.execute(text(sql), params or {})
    except DBAPIError:
        savepoint.rollback()
        return True
    savepoint.rollback()
    return False


def test_replay_backfills_removed_rows_and_keeps_active(rollback_conn):
    conn = rollback_conn
    # Trước migration chưa có trạng thái chờ duyệt; lượt chờ do test khác để lại không tồn tại.
    conn.execute(
        text(
            "UPDATE catalog_sync_runs SET status='bi_tu_choi', review_note='itest replay' "
            "WHERE status='cho_duyet'"
        )
    )
    conn.execute(text("DROP INDEX user_medications_active_by_catalog_idx"))
    conn.execute(text("DROP INDEX medications_removed_idx"))
    conn.execute(text("DROP INDEX catalog_sync_runs_one_open_idx"))
    conn.execute(
        text(
            "CREATE UNIQUE INDEX catalog_sync_runs_one_running_idx ON catalog_sync_runs (source) "
            "WHERE status = 'dang_chay'"
        )
    )
    conn.execute(
        text(
            "ALTER TABLE catalog_sync_runs DROP CONSTRAINT catalog_sync_runs_pending_has_removals, "
            "DROP COLUMN pending_removals, DROP COLUMN pending_removal_count, "
            "DROP COLUMN reviewed_by, DROP COLUMN reviewed_at, DROP COLUMN review_note"
        )
    )
    conn.execute(
        text("ALTER TABLE medications DROP COLUMN catalog_status, DROP COLUMN removal_notified_at")
    )
    active = _insert_med(conn, source="qd_5948", source_ref=f"a-{uuid4().hex}")
    from_source = _insert_med(conn, source="qd_5948", source_ref=f"s-{uuid4().hex}")
    manual = _insert_med(conn)
    conn.execute(text("UPDATE medications SET deleted_at=now() WHERE id=:i"), {"i": from_source})
    conn.execute(text("UPDATE medications SET deleted_at=now() WHERE id=:i"), {"i": manual})

    sql = STATUS_MIGRATION.read_text("utf-8").strip().removeprefix("BEGIN;").removesuffix("COMMIT;")
    conn.connection.driver_connection.execute(sql)

    rows = dict(
        (row.id, (row.catalog_status, row.notified_equals_deleted))
        for row in conn.execute(
            text(
                "SELECT id, catalog_status::text, "
                "removal_notified_at IS NOT DISTINCT FROM deleted_at AS notified_equals_deleted "
                "FROM medications WHERE id = ANY(:ids)"
            ),
            {"ids": [active, from_source, manual]},
        )
    )
    assert rows[active] == ("active", True)  # cả hai NULL
    assert rows[from_source] == ("khong_con_trong_nguon", True)
    assert rows[manual] == ("admin_go", True)  # đã báo coi như đã gửi: không báo hồi tố


def test_status_and_notified_columns_are_consistent(rollback_conn):
    conn = rollback_conn
    med = _insert_med(conn)
    assert _rejected(conn, "UPDATE medications SET deleted_at=now() WHERE id=:i", {"i": med})
    assert _rejected(
        conn, "UPDATE medications SET catalog_status='admin_go' WHERE id=:i", {"i": med}
    )
    assert _rejected(
        conn, "UPDATE medications SET removal_notified_at=now() WHERE id=:i", {"i": med}
    )
    assert not _rejected(
        conn,
        "UPDATE medications SET deleted_at=now(), catalog_status='admin_go', "
        "removal_notified_at=now() WHERE id=:i",
        {"i": med},
    )


def test_one_open_run_per_source_and_pending_needs_snapshot(rollback_conn):
    conn = rollback_conn
    conn.execute(
        text(
            "UPDATE catalog_sync_runs SET status='that_bai', "
            "finished_at=greatest(now(), started_at) "
            "WHERE source='qd_5948' AND status='dang_chay'"
        )
    )
    conn.execute(
        text(
            "UPDATE catalog_sync_runs SET status='bi_tu_choi', "
            "finished_at=greatest(now(), started_at) "
            "WHERE source='qd_5948' AND status='cho_duyet'"
        )
    )
    assert _rejected(
        conn,
        "INSERT INTO catalog_sync_runs (source, triggered_by, status, finished_at) "
        "VALUES ('qd_5948', 'scheduler', 'cho_duyet', now())",
    )
    conn.execute(
        text(
            "INSERT INTO catalog_sync_runs (source, triggered_by, status, finished_at, "
            "pending_removals, pending_removal_count) "
            "VALUES ('qd_5948', 'scheduler', 'cho_duyet', now(), '{}'::jsonb, 0)"
        )
    )
    assert _rejected(
        conn,
        "INSERT INTO catalog_sync_runs (source, triggered_by) VALUES ('qd_5948', 'scheduler')",
    )
    assert _rejected(
        conn,
        "UPDATE catalog_sync_runs SET review_note = '' WHERE source='qd_5948' "
        "AND status='cho_duyet'",
    )


def test_indexes_exist(admin_engine):
    with admin_engine.connect() as c:
        names = set(
            c.execute(
                text(
                    "SELECT indexname FROM pg_indexes WHERE schemaname='public' AND indexname = "
                    "ANY(:n)"
                ),
                {
                    "n": [
                        "medications_removal_pending_idx",
                        "medications_removed_idx",
                        "user_medications_active_by_catalog_idx",
                        "catalog_sync_runs_one_open_idx",
                        "catalog_sync_runs_one_running_idx",
                    ]
                },
            ).scalars()
        )
    assert names == {
        "medications_removal_pending_idx",
        "medications_removed_idx",
        "user_medications_active_by_catalog_idx",
        "catalog_sync_runs_one_open_idx",
    }


@pytest.mark.parametrize(
    ("column", "allowed"),
    [
        ("status", True),
        ("reviewed_by", True),
        ("reviewed_at", True),
        ("review_note", True),
        ("pending_removals", False),
        ("pending_removal_count", False),
        ("records_inserted", False),
    ],
)
def test_api_role_updates_only_review_columns(admin_engine, column, allowed):
    with admin_engine.connect() as c:
        privilege = c.execute(
            text("SELECT has_column_privilege('api_role', 'catalog_sync_runs', :c, 'UPDATE')"),
            {"c": column},
        ).scalar_one()
    assert privilege is allowed


def test_worker_role_can_mark_removal_notified(admin_engine):
    """Job thông báo chạy bằng worker_role và UPDATE `medications.removal_notified_at`;
    các index biểu thức trên `medications` gọi `catalog_search_key` (dùng `extensions.unaccent`)."""
    with admin_engine.connect() as c:
        execute, usage = c.execute(
            text(
                "SELECT has_function_privilege('worker_role', "
                "'public.catalog_search_key(text)', 'EXECUTE'), "
                "has_schema_privilege('worker_role', 'extensions', 'USAGE')"
            )
        ).one()
    assert (execute, usage) == (True, True)


def test_snapshot_trigger_allows_removal_alert_without_schedule(rollback_conn, make):
    conn = rollback_conn
    user = make.user()

    def insert(kind, scheduled):
        return (
            "INSERT INTO notifications (user_id, about_patient_user_id, type, content, "
            "dedupe_key, medication_name, scheduled_at) "
            f"VALUES (:u, :u, '{kind}', 'Nội dung', :k, :n, "
            f"{'now()' if scheduled else 'NULL'})"
        )

    params = lambda name: {"u": user, "k": uuid4().hex, "n": name}  # noqa: E731
    assert not _rejected(conn, insert("thuoc_bi_go_khoi_danh_muc", False), params("Thuốc A"))
    assert _rejected(conn, insert("thuoc_bi_go_khoi_danh_muc", False), params(None))
    assert _rejected(conn, insert("thuoc_bi_go_khoi_danh_muc", False), params(" "))
    assert _rejected(conn, insert("canh_bao_bo_lo_lieu_nguoi_than", False), params("Thuốc A"))
