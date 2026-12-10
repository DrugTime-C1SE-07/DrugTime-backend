"""Integration coverage for catalog sync worker grants, locking, recovery, and redelivery."""

from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool
from tests.integration.conftest import ADMIN_URL, API_PASSWORD

from drugtime.modules.catalog.api import sync_if_due
from drugtime.modules.catalog.parsers.dav_drugbank import parse
from drugtime.modules.catalog.repository import CatalogSyncRepository
from drugtime.modules.catalog.service import run_sync
from drugtime.shared.db import SqlUnitOfWork

SOURCE = "dav_drugbank"


@contextmanager
def _uow(engine):
    with engine.begin() as connection:
        yield SqlUnitOfWork(connection)


@contextmanager
def _pinned_uow_factory(engine):
    """Hold one physical DB connection across multiple UoW transactions (mirrors pinned_session)."""
    with engine.connect() as conn:

        @contextmanager
        def factory():
            with conn.begin():
                yield SqlUnitOfWork(conn)

        yield factory


@pytest.fixture
def transactional_engine(admin_engine):
    """Production UoW requires a real transaction for nested savepoints."""
    engine = create_engine(ADMIN_URL)
    yield engine
    engine.dispose()


@pytest.fixture
def worker_nullpool_engine(role_engines):
    """Non-pooled worker_role engine so closing a connection immediately drops the PG session."""
    worker_url = make_url(ADMIN_URL).set(username="worker_role", password=API_PASSWORD)
    engine = create_engine(
        worker_url.render_as_string(hide_password=False),
        poolclass=NullPool,
    )
    yield engine
    engine.dispose()


def _finish_all_running(admin_engine, source: str = SOURCE) -> None:
    with admin_engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE catalog_sync_runs "
                "SET status='that_bai', finished_at=greatest(now(), started_at), "
                "error_details=jsonb_build_object('message', 'test cleanup') "
                "WHERE source=:source AND status='dang_chay'"
            ),
            {"source": source},
        )


def _sample_dav_payload(source_ref: str, *, name: str = "Thuốc kiểm thử đồng bộ") -> bytes:
    return json.dumps(
        {
            "result": {
                "items": [
                    {
                        "soDangKy": source_ref,
                        "tenThuoc": name,
                        "thongTinThuocCoBan": {
                            "hoatChatChinh": "Paracetamol dị ứng thử",
                            "hamLuong": "500 mg",
                            "dangBaoChe": "Viên nén",
                            "dongGoi": "Hộp 10 viên",
                        },
                        "congTySanXuat": {
                            "tenCongTySanXuat": "Nhà sản xuất thử",
                            "nuocSanXuat": "Việt Nam",
                        },
                        "isDaRutSoDangKy": False,
                    },
                    # Một dòng không hợp lệ giữ test độc lập với dữ liệu catalog khác:
                    # service sẽ không soft-delete khi snapshot có bản ghi lỗi.
                    {"soDangKy": None, "tenThuoc": None},
                ]
            }
        }
    ).encode()


def test_only_one_running_catalog_sync_per_source__AC4(admin_engine, transactional_engine):
    repository = CatalogSyncRepository()
    _finish_all_running(admin_engine)

    try:
        with _uow(transactional_engine) as first_uow:
            first_run_id = repository.start_run(first_uow, SOURCE, "scheduler")
        with _uow(transactional_engine) as second_uow:
            second_run_id = repository.start_run(second_uow, SOURCE, "scheduler")

        assert first_run_id is not None
        assert second_run_id is None
        with admin_engine.connect() as connection:
            running_count = connection.execute(
                text(
                    "SELECT count(*) FROM catalog_sync_runs "
                    "WHERE source=:source AND status='dang_chay'"
                ),
                {"source": SOURCE},
            ).scalar_one()
        assert running_count == 1
    finally:
        _finish_all_running(admin_engine)


def test_worker_role_upsert_catalog_and_least_privilege__AC1(
    admin_engine, worker_nullpool_engine
):
    _finish_all_running(admin_engine)
    source_ref = f"ac1-{uuid4().hex}"
    task_id = f"ac1-worker-grant-{uuid4().hex}"
    payload = _sample_dav_payload(source_ref, name="Thuốc Hạ Sốt Có Dấu Tiếng Việt")

    with _pinned_uow_factory(worker_nullpool_engine) as uow_factory:
        run_sync(
            uow_factory,
            source=SOURCE,
            fetch=lambda: [payload],
            parse=parse,
            task_id=task_id,
        )

    with admin_engine.connect() as connection:
        med_row = connection.execute(
            text(
                "SELECT id, name, raw_active_ingredient, strength_text "
                "FROM medications WHERE source=:source AND source_ref=:source_ref"
            ),
            {"source": SOURCE, "source_ref": source_ref},
        ).one_or_none()
        assert med_row is not None
        assert med_row.name == "Thuốc Hạ Sốt Có Dấu Tiếng Việt"

        fn = "public.catalog_search_key(text)"
        privs = connection.execute(
            text(
                "SELECT "
                "has_function_privilege('worker_role', :fn, 'EXECUTE') AS worker_exec, "
                "has_function_privilege('api_role', :fn, 'EXECUTE') AS api_exec, "
                "has_function_privilege('anon', :fn, 'EXECUTE') AS anon_exec, "
                "has_function_privilege('authenticated', :fn, 'EXECUTE') AS auth_exec, "
                "has_function_privilege('public', :fn, 'EXECUTE') AS public_exec"
            ),
            {"fn": fn},
        ).one()

    assert privs.worker_exec is True
    assert privs.api_exec is True
    assert privs.anon_exec is False
    assert privs.auth_exec is False
    assert privs.public_exec is False


def test_live_worker_lock_blocks_concurrent_sync__AC2(admin_engine, worker_nullpool_engine):
    _finish_all_running(admin_engine)
    repository = CatalogSyncRepository()
    run_tag = uuid4().hex
    task_a_id = f"ac2-worker-a-{run_tag}"
    task_b_id = f"ac2-worker-b-{run_tag}"
    source_ref_a = f"ac2-a-{run_tag}"
    payload_a = _sample_dav_payload(source_ref_a, name="Thuốc Worker A")
    worker_b_fetch = Mock(
        side_effect=AssertionError("Worker B must not fetch while Worker A holds lock")
    )

    try:
        with _pinned_uow_factory(worker_nullpool_engine) as worker_a_uow:
            with worker_a_uow() as uow:
                assert repository.acquire_source_lock(uow, SOURCE) is True
            with worker_a_uow() as uow:
                run_a_id, _ = repository.recover_and_start_run(
                    uow, SOURCE, "scheduler", task_id=task_a_id
                )
            assert run_a_id is not None

            # Worker B arrives on a distinct DB session while Worker A is alive.
            with _pinned_uow_factory(worker_nullpool_engine) as worker_b_uow:
                run_sync(
                    worker_b_uow,
                    source=SOURCE,
                    fetch=worker_b_fetch,
                    parse=parse,
                    task_id=task_b_id,
                )

            worker_b_fetch.assert_not_called()

            # Worker A's run must still be dang_chay and not hijacked/failed.
            with admin_engine.connect() as connection:
                row_a = connection.execute(
                    text(
                        "SELECT status::text AS status, task_id "
                        "FROM catalog_sync_runs WHERE id=:id"
                    ),
                    {"id": run_a_id},
                ).one()
                assert row_a.status == "dang_chay"
                assert row_a.task_id == task_a_id

            # Worker A completes normally and releases lock.
            with worker_a_uow() as uow:
                from drugtime.modules.catalog.normalize import normalize_record

                items = [normalize_record(r) for r in parse(payload_a) if r.get("source_ref")]
                inserted, updated, _ = repository.upsert_medications(uow, SOURCE, items)
                repository.finish_run(
                    uow, run_a_id, inserted=inserted, updated=updated, failed=0
                )
            with worker_a_uow() as uow:
                repository.release_source_lock(uow, SOURCE)

        with admin_engine.connect() as connection:
            final_a = connection.execute(
                text("SELECT status::text AS status FROM catalog_sync_runs WHERE id=:id"),
                {"id": run_a_id},
            ).one()
            worker_b_runs = connection.execute(
                text("SELECT count(*) FROM catalog_sync_runs WHERE task_id=:tid"),
                {"tid": task_b_id},
            ).scalar_one()
            running_count = connection.execute(
                text(
                    "SELECT count(*) FROM catalog_sync_runs "
                    "WHERE source=:source AND status='dang_chay'"
                ),
                {"source": SOURCE},
            ).scalar_one()
        assert final_a.status == "thanh_cong"
        assert worker_b_runs == 0
        assert running_count == 0
    finally:
        _finish_all_running(admin_engine)


def test_redelivery_recovers_orphan_run_after_worker_disconnect__AC3(
    admin_engine, worker_nullpool_engine
):
    _finish_all_running(admin_engine)
    repository = CatalogSyncRepository()
    run_tag = uuid4().hex
    crashed_task_id = f"ac3-crashed-{run_tag}"
    redelivered_task_id = f"ac3-redelivered-{run_tag}"
    source_ref = f"ac3-{run_tag}"
    payload = _sample_dav_payload(source_ref, name="Thuốc Phục Hồi Sau SIGKILL")

    # Worker A acquires lock, commits dang_chay, then disconnects abruptly (simulating SIGKILL).
    with _pinned_uow_factory(worker_nullpool_engine) as worker_a_uow:
        with worker_a_uow() as uow:
            assert repository.acquire_source_lock(uow, SOURCE) is True
        with worker_a_uow() as uow:
            orphan_run_id, _ = repository.recover_and_start_run(
                uow, SOURCE, "scheduler", task_id=crashed_task_id
            )
        assert orphan_run_id is not None
    # Exiting _pinned_uow_factory on NullPool closes the physical PG session immediately.

    # Redelivered task runs on Worker B.
    with _pinned_uow_factory(worker_nullpool_engine) as worker_b_uow:
        run_sync(
            worker_b_uow,
            source=SOURCE,
            fetch=lambda: [payload],
            parse=parse,
            task_id=redelivered_task_id,
        )

    with admin_engine.connect() as connection:
        orphan_row = connection.execute(
            text(
                "SELECT status::text AS status, finished_at, error_details "
                "FROM catalog_sync_runs WHERE id=:id"
            ),
            {"id": orphan_run_id},
        ).one()
        recovered_run = connection.execute(
            text(
                "SELECT status::text AS status, records_inserted "
                "FROM catalog_sync_runs WHERE task_id=:tid"
            ),
            {"tid": redelivered_task_id},
        ).one()
        med_count = connection.execute(
            text(
                "SELECT count(*) FROM medications "
                "WHERE source=:source AND source_ref=:source_ref"
            ),
            {"source": SOURCE, "source_ref": source_ref},
        ).scalar_one()
        running_count = connection.execute(
            text(
                "SELECT count(*) FROM catalog_sync_runs "
                "WHERE source=:source AND status='dang_chay'"
            ),
            {"source": SOURCE},
        ).scalar_one()

    assert orphan_row.status == "that_bai"
    assert orphan_row.finished_at is not None
    assert orphan_row.error_details["code"] == "orphan_run_recovered"
    assert orphan_row.error_details["message"]
    assert recovered_run.status == "thanh_cong"
    assert recovered_run.records_inserted >= 1
    assert med_count == 1
    assert running_count == 0


def test_scheduler_distinguishes_active_lock_vs_orphan_run__AC4(
    admin_engine, worker_nullpool_engine, role_engines
):
    _finish_all_running(admin_engine)
    repository = CatalogSyncRepository()
    far_future = datetime.now(UTC) + timedelta(days=30)

    try:
        # 1. Worker A holds live advisory lock + dang_chay -> sync_if_due must skip.
        with _pinned_uow_factory(worker_nullpool_engine) as worker_a_uow:
            with worker_a_uow() as uow:
                assert repository.acquire_source_lock(uow, SOURCE) is True
            with worker_a_uow() as uow:
                orphan_id, _ = repository.recover_and_start_run(
                    uow, SOURCE, "scheduler", task_id="ac4-live-then-orphan"
                )
            assert orphan_id is not None

            enqueue_blocked = Mock(
                side_effect=AssertionError("Must not enqueue while live lock held")
            )
            result_live = sync_if_due(
                lambda: _uow(role_engines["worker_role"]),
                enqueue=enqueue_blocked,
                now_fn=lambda: far_future,
            )
            assert result_live is None
            enqueue_blocked.assert_not_called()
        # Connection closed -> session lock dropped, dang_chay row is now orphan.

        # 2. Orphan dang_chay without live lock -> sync_if_due must allow enqueue.
        enqueue_allowed = Mock(return_value="celery-job-after-orphan")
        result_orphan = sync_if_due(
            lambda: _uow(role_engines["worker_role"]),
            enqueue=enqueue_allowed,
            now_fn=lambda: far_future,
        )
        assert result_orphan == "celery-job-after-orphan"
        enqueue_allowed.assert_called_once_with(SOURCE, triggered_by="scheduler")
    finally:
        _finish_all_running(admin_engine)


def test_catalog_redelivery_is_idempotent__AC5(admin_engine, worker_nullpool_engine):
    _finish_all_running(admin_engine)
    run_tag = uuid4().hex
    task_1 = f"ac5-attempt-1-{run_tag}"
    task_2 = f"ac5-attempt-2-{run_tag}"
    source_ref = f"test-{run_tag}"
    payload = _sample_dav_payload(source_ref)
    fetch = lambda: [payload]  # noqa: E731

    with _pinned_uow_factory(worker_nullpool_engine) as uow_factory_1:
        run_sync(
            uow_factory_1,
            source=SOURCE,
            fetch=fetch,
            parse=parse,
            task_id=task_1,
        )

    with admin_engine.connect() as connection:
        med_id_first = connection.execute(
            text(
                "SELECT id FROM medications "
                "WHERE source=:source AND source_ref=:source_ref"
            ),
            {"source": SOURCE, "source_ref": source_ref},
        ).scalar_one()

    # Simulate broker redelivery after commit + finish_run before ack.
    with _pinned_uow_factory(worker_nullpool_engine) as uow_factory_2:
        run_sync(
            uow_factory_2,
            source=SOURCE,
            fetch=fetch,
            parse=parse,
            task_id=task_2,
        )

    with admin_engine.connect() as connection:
        med_rows = connection.execute(
            text(
                "SELECT id FROM medications "
                "WHERE source=:source AND source_ref=:source_ref"
            ),
            {"source": SOURCE, "source_ref": source_ref},
        ).all()
        running_count = connection.execute(
            text(
                "SELECT count(*) FROM catalog_sync_runs "
                "WHERE source=:source AND status='dang_chay'"
            ),
            {"source": SOURCE},
        ).scalar_one()
        successful_runs = connection.execute(
            text(
                "SELECT count(*) FROM catalog_sync_runs "
                "WHERE source=:source AND status='thanh_cong' "
                "AND task_id IN (:t1, :t2)"
            ),
            {"source": SOURCE, "t1": task_1, "t2": task_2},
        ).scalar_one()

    assert len(med_rows) == 1
    assert med_rows[0].id == med_id_first
    assert running_count == 0
    assert successful_runs == 2
