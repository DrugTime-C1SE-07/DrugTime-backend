"""Integration coverage for POST /admin/catalog/sync (T5, AC2-AC3)."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import Mock

from sqlalchemy import text

from drugtime.modules.catalog.adapters.outbound import job_queue
from drugtime.modules.catalog.repository import catalog_sync_lock_key

SOURCE = "dav_drugbank"


def test_admin_triggers_catalog_sync_returns_202__AC2(client, db, admin_auth, monkeypatch):
    _, headers = admin_auth
    db.execute(
        text(
            "UPDATE catalog_sync_runs SET status = 'that_bai', "
            "finished_at = greatest(now(), started_at) "
            "WHERE source = CAST(:source AS catalog_source) AND status = 'dang_chay'"
        ),
        {"source": SOURCE},
    )
    enqueue = Mock(return_value="celery-job-202")
    monkeypatch.setattr(job_queue, "enqueue_sync", enqueue)

    response = client.post(
        "/admin/catalog/sync",
        json={"source": SOURCE},
        headers=headers,
    )

    assert response.status_code == 202
    assert response.json() == {
        "job_id": "celery-job-202",
        "source": SOURCE,
        "status": "queued",
    }
    enqueue.assert_called_once_with(SOURCE, triggered_by="admin_thu_cong")


def test_trigger_sync_returns_409_when_run_is_dang_chay__AC3(
    client, db, admin_engine, admin_auth, monkeypatch
):
    _, headers = admin_auth
    db.execute(
        text(
            "UPDATE catalog_sync_runs SET status = 'that_bai', "
            "finished_at = greatest(now(), started_at) "
            "WHERE source = CAST(:source AS catalog_source) AND status = 'dang_chay'"
        ),
        {"source": SOURCE},
    )
    run_id = db.execute(
        text(
            "INSERT INTO catalog_sync_runs "
            "(source, started_at, status, triggered_by) VALUES "
            "(CAST(:source AS catalog_source), :started_at, 'dang_chay', 'scheduler') "
            "RETURNING id"
        ),
        {"source": SOURCE, "started_at": datetime.now(UTC)},
    ).scalar_one()

    ns, key = catalog_sync_lock_key(SOURCE)
    enqueue = Mock(side_effect=AssertionError("Must not enqueue duplicate sync while dang_chay"))
    monkeypatch.setattr(job_queue, "enqueue_sync", enqueue)
    with admin_engine.connect() as lock_conn:
        assert lock_conn.execute(
            text("SELECT pg_try_advisory_lock(:ns, :key)"), {"ns": ns, "key": key}
        ).scalar_one() is True
        try:
            response = client.post(
                "/admin/catalog/sync",
                json={"source": SOURCE},
                headers=headers,
            )
        finally:
            lock_conn.execute(
                text("SELECT pg_advisory_unlock(:ns, :key)"), {"ns": ns, "key": key}
            )
            db.execute(
                text(
                    "UPDATE catalog_sync_runs SET status = 'that_bai', "
                    "finished_at = greatest(now(), started_at) "
                    "WHERE id = :id"
                ),
                {"id": run_id},
            )

    assert response.status_code == 409
    assert response.json() == {"detail": "sync_already_running"}
    enqueue.assert_not_called()


def test_trigger_sync_returns_202_when_run_is_orphan_without_lock__AC4(
    client, db, admin_auth, monkeypatch
):
    _, headers = admin_auth
    db.execute(
        text(
            "UPDATE catalog_sync_runs SET status = 'that_bai', "
            "finished_at = greatest(now(), started_at) "
            "WHERE source = CAST(:source AS catalog_source) AND status = 'dang_chay'"
        ),
        {"source": SOURCE},
    )
    run_id = db.execute(
        text(
            "INSERT INTO catalog_sync_runs "
            "(source, started_at, status, triggered_by) VALUES "
            "(CAST(:source AS catalog_source), :started_at, 'dang_chay', 'scheduler') "
            "RETURNING id"
        ),
        {"source": SOURCE, "started_at": datetime.now(UTC)},
    ).scalar_one()

    enqueue = Mock(return_value="celery-job-orphan-202")
    monkeypatch.setattr(job_queue, "enqueue_sync", enqueue)
    try:
        response = client.post(
            "/admin/catalog/sync",
            json={"source": SOURCE},
            headers=headers,
        )
    finally:
        db.execute(
            text(
                "UPDATE catalog_sync_runs SET status = 'that_bai', "
                "finished_at = greatest(now(), started_at) "
                "WHERE id = :id"
            ),
            {"id": run_id},
        )

    assert response.status_code == 202
    assert response.json() == {
        "job_id": "celery-job-orphan-202",
        "source": SOURCE,
        "status": "queued",
    }
    enqueue.assert_called_once_with(SOURCE, triggered_by="admin_thu_cong")


def test_non_admin_and_revoked_admin_receive_403__AC2(
    client, db, make, auth, admin_auth, monkeypatch
):
    user = make.user()
    assert client.post("/admin/catalog/sync").status_code == 401
    non_admin = client.post("/admin/catalog/sync", headers=auth(user))
    assert non_admin.status_code == 403
    assert non_admin.json() == {"detail": "admin_only"}

    admin_id, headers = admin_auth
    db.execute(
        text(
            "UPDATE catalog_sync_runs SET status = 'that_bai', "
            "finished_at = greatest(now(), started_at) "
            "WHERE source = CAST(:source AS catalog_source) AND status = 'dang_chay'"
        ),
        {"source": SOURCE},
    )
    monkeypatch.setattr(job_queue, "enqueue_sync", lambda *_a, **_kw: "job-before-revoke")
    assert client.post("/admin/catalog/sync", headers=headers).status_code == 202

    db.execute(text("UPDATE users SET system_role = 'user' WHERE id = :id"), {"id": admin_id})
    revoked = client.post("/admin/catalog/sync", headers=headers)
    assert revoked.status_code == 403
    assert revoked.json() == {"detail": "admin_only"}
