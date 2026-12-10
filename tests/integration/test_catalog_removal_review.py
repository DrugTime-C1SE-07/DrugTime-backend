"""QD-36: mass removal waits for an admin decision (AC9, AC10)."""

from contextlib import contextmanager

import pytest
from sqlalchemy import text
from test_catalog_removal_sync import add_token, take
from test_catalog_removal_sync import catalog as catalog  # noqa: F401  (fixture)
from test_catalog_removal_sync import run_alert_job as run_alert_job  # noqa: F401
from test_catalog_removal_sync import worker_uow as worker_uow  # noqa: F401

from drugtime.modules.catalog.service import run_sync
from drugtime.shared.db import SqlUnitOfWork

# Vượt 5% của nguồn (60 filler + phần còn lại) mà không chạm ngưỡng 500.
MASS = 40


def _pending_run(catalog, client, make, auth, scheduled_body, db):
    entries = catalog.new_entries(MASS)
    first = next(iter(entries))
    patient = make.user()
    take(client, auth, patient, catalog.medication(first)["id"], scheduled_body)
    token = add_token(db, patient)
    run_id = catalog.sync(drop=set(entries))
    return entries, patient, token, run_id


def test_sync_over_threshold_goes_pending__AC9(
    catalog, client, make, auth, scheduled_body, db, run_alert_job
):
    entries, _patient, token, run_id = _pending_run(
        catalog, client, make, auth, scheduled_body, db
    )

    run = catalog.run(run_id)
    assert run["status"] == "cho_duyet"
    assert run["pending_removal_count"] == MASS
    assert all(catalog.medication(ref)["catalog_status"] == "active" for ref in entries)
    assert [a for a in run_alert_job() if a.device_token == token] == []


def test_approve_removes_and_alerts__AC10(
    catalog, client, make, auth, scheduled_body, db, admin_auth, run_alert_job
):
    entries, patient, token, run_id = _pending_run(
        catalog, client, make, auth, scheduled_body, db
    )
    admin_id, headers = admin_auth
    path = f"/admin/catalog/sync-runs/{run_id}/approve"

    assert client.post(path, headers=auth(patient)).status_code == 403
    assert catalog.run(run_id)["status"] == "cho_duyet"

    approved = client.post(path, headers=headers)
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "thanh_cong"
    assert catalog.run(run_id)["reviewed_by"] == admin_id
    for ref in entries:
        assert catalog.medication(ref)["catalog_status"] == "khong_con_trong_nguon"
    assert len([a for a in run_alert_job() if a.device_token == token]) == 1

    again = client.post(path, headers=headers)
    assert again.status_code == 409
    assert again.json() == {"detail": "sync_run_not_pending_review"}


def test_reject_keeps_catalog_and_records_reason__AC10(
    catalog, client, make, auth, scheduled_body, db, admin_auth, run_alert_job
):
    entries, patient, token, run_id = _pending_run(
        catalog, client, make, auth, scheduled_body, db
    )
    _admin, headers = admin_auth
    path = f"/admin/catalog/sync-runs/{run_id}/reject"

    assert client.post(path, json={"reason": ""}, headers=headers).status_code == 422
    assert client.post(path, json={"reason": "x" * 501}, headers=headers).status_code == 422
    forbidden = client.post(path, json={"reason": "Nguồn lỗi"}, headers=auth(patient))
    assert forbidden.status_code == 403

    rejected = client.post(path, json={"reason": "Tệp nguồn thiếu dữ liệu"}, headers=headers)
    assert rejected.status_code == 200, rejected.text
    run = catalog.run(run_id)
    assert run["status"] == "bi_tu_choi"
    assert run["review_note"] == "Tệp nguồn thiếu dữ liệu"
    assert all(catalog.medication(ref)["catalog_status"] == "active" for ref in entries)
    assert [a for a in run_alert_job() if a.device_token == token] == []

    approve = client.post(f"/admin/catalog/sync-runs/{run_id}/approve", headers=headers)
    assert approve.status_code == 409


def test_unknown_run_is_404__AC10(client, admin_auth):
    _admin, headers = admin_auth
    response = client.post("/admin/catalog/sync-runs/2000000000/approve", headers=headers)
    assert response.status_code == 404
    assert response.json() == {"detail": "sync_run_not_found"}


@pytest.fixture
def pending_dav_run(admin_engine):
    with admin_engine.begin() as c:
        # Lượt mở do test khác bỏ lại sẽ chặn chỉ mục "một lượt mở mỗi nguồn".
        c.execute(
            text(
                "UPDATE catalog_sync_runs SET status='that_bai', "
                "finished_at=greatest(now(), started_at) "
                "WHERE source='dav_drugbank' AND status='dang_chay'"
            )
        )
        run_id = c.execute(
            text(
                "INSERT INTO catalog_sync_runs (source, triggered_by, status, finished_at, "
                "pending_removals, pending_removal_count) "
                "VALUES ('dav_drugbank', 'scheduler', 'cho_duyet', now(), '{}'::jsonb, 0) "
                "RETURNING id"
            )
        ).scalar_one()
    yield run_id
    with admin_engine.begin() as c:
        c.execute(
            text(
                "UPDATE catalog_sync_runs SET status='bi_tu_choi', review_note='itest cleanup' "
                "WHERE id=:i AND status='cho_duyet'"
            ),
            {"i": run_id},
        )


def test_pending_run_blocks_manual_and_scheduled_sync__AC10(
    client, admin_auth, pending_dav_run, admin_engine
):
    _admin, headers = admin_auth
    response = client.post("/admin/catalog/sync", json={"source": "dav_drugbank"}, headers=headers)
    assert response.status_code == 409
    assert response.json() == {"detail": "sync_pending_review"}

    def count():
        with admin_engine.connect() as c:
            return c.execute(
                text("SELECT count(*) FROM catalog_sync_runs WHERE source='dav_drugbank'")
            ).scalar_one()

    before = count()
    fetched = []

    def fetch():
        fetched.append(True)
        return []

    @contextmanager
    def uow():
        with admin_engine.connect() as c, c.begin():
            yield SqlUnitOfWork(c)

    run_sync(uow, source="dav_drugbank", fetch=fetch, parse=lambda _p: [])
    assert count() == before
    assert fetched == []
