"""Integration matrix verifying zero unlogged FM/Admin sensitive accesses.

Tags: TC-AL-01, TC-AL-02, TC-AL-03, TC-AL-04, TC-AL-05, TC-AL-06.
"""

from datetime import UTC, datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError
from test_meal_suggestions_api import BODY as MEAL_BODY
from test_meal_suggestions_api import disable_real_llm, install_fake_llm

from drugtime.main import create_app
from drugtime.shared.config import get_settings
from drugtime.shared.db import get_engine


@pytest.fixture(autouse=True)
def _no_real_llm(monkeypatch):
    disable_real_llm(monkeypatch)
    yield
    get_settings.cache_clear()


def _create_med_and_schedule(client, auth, make, scheduled_body, patient):
    med_id = make.catalog_medication()
    resp = client.post("/medications", json=scheduled_body(med_id), headers=auth(patient))
    assert resp.status_code == 201, resp.text
    med = resp.json()
    return med["id"], med["schedules"][0]["id"]


def test_fm_sensitive_endpoint_matrix_zero_unlogged__TC_AL_01(
    client, db, make, auth, scheduled_body
):
    install_fake_llm(client)
    patient = make.user(consents=("health_data", "ai_meal"))
    family = make.family_of(patient)
    # Inside the caregiver reminder window (30-120 minutes after the scheduled time).
    at_occ = (datetime.now(UTC) - timedelta(minutes=45)).replace(second=0, microsecond=0)
    local_time = at_occ.astimezone(ZoneInfo("Asia/Ho_Chi_Minh")).strftime("%H:%M")
    med_body = scheduled_body(make.catalog_medication(), intake_times=[local_time])
    resp_med = client.post("/medications", json=med_body, headers=auth(patient))
    assert resp_med.status_code == 201, resp_med.text
    user_med_id = resp_med.json()["id"]
    schedule_id = resp_med.json()["schedules"][0]["id"]
    db.execute(
        text("UPDATE medication_schedules SET effective_from = :eff WHERE id = :sid"),
        {"eff": at_occ - timedelta(days=1), "sid": schedule_id},
    )
    catalog_med_id = make.catalog_medication()

    # Seed 1 notification for notification matrix routes.
    notif_id = db.execute(
        text(
            "INSERT INTO notifications "
            "(user_id, about_patient_user_id, type, content, dedupe_key, "
            "medication_name, scheduled_at) "
            "VALUES (:f, :p, 'canh_bao_bo_lo_lieu_nguoi_than', 'Nhắc liều', :k, "
            "'Test drug', :at) RETURNING id"
        ),
        {"f": family, "p": patient, "k": uuid4().hex, "at": at_occ},
    ).scalar_one()

    # Clear setup logs count baseline.
    before_count = len(make.access_logs(patient))

    fm_calls = [
        ("GET", f"/patients/{patient}/medications", None, "danh_sach_thuoc"),
        ("GET", f"/patients/{patient}/medications/{user_med_id}", None, "danh_sach_thuoc"),
        ("GET", f"/patients/{patient}/catalog/medications?q=Test", None, "danh_sach_thuoc"),
        (
            "GET",
            f"/patients/{patient}/catalog/medications/{catalog_med_id}",
            None,
            "danh_sach_thuoc",
        ),
        ("GET", f"/patients/{patient}/schedules", None, "danh_sach_thuoc"),
        ("GET", f"/patients/{patient}/health-setup", None, "ho_so_suc_khoe"),
        ("GET", f"/adherence?patient_id={patient}", None, "lich_su_tuan_thu"),
        (
            "POST",
            f"/patients/{patient}/interaction-checks",
            {"candidate_medication_id": catalog_med_id},
            "canh_bao_tuong_tac",
        ),
        ("GET", f"/patients/{patient}/food-interactions", None, "canh_bao_tuong_tac"),
        ("POST", f"/patients/{patient}/meal-suggestions", MEAL_BODY, "goi_y_bua_an"),
        (
            "POST",
            f"/patients/{patient}/dose-reminders",
            {
                "client_uuid": str(uuid4()),
                "schedule_id": schedule_id,
                "scheduled_at": at_occ.isoformat(),
            },
            "lich_su_tuan_thu",
        ),
        (
            "GET",
            f"/patients/{patient}/dose-reminders/status?schedule_id={schedule_id}"
            f"&scheduled_at={at_occ.isoformat().replace('+', '%2B')}",
            None,
            "lich_su_tuan_thu",
        ),
        ("GET", "/notifications", None, "lich_su_tuan_thu"),
        ("GET", f"/notifications/{notif_id}", None, "lich_su_tuan_thu"),
        ("PATCH", f"/notifications/{notif_id}", {"is_read": True}, "lich_su_tuan_thu"),
        ("GET", "/family/patients", None, "danh_sach_benh_nhan_lien_ket"),
    ]

    reminder_id = None
    for method, path, payload, scope in fm_calls:
        before = len(make.access_logs(patient))
        resp = client.request(method, path, json=payload, headers=auth(family))
        assert resp.status_code in (200, 201), f"{method} {path} -> {resp.status_code} {resp.text}"
        if path.endswith("/dose-reminders"):
            reminder_id = resp.json()["id"]
        new_rows = make.access_logs(patient)[before:]
        assert len(new_rows) == 1, f"{method} {path} expected 1 access log, got {new_rows}"
        row = new_rows[0]
        assert (row["actor_user_id"], row["actor_role"], row["data_scope"], row["result"]) == (
            family,
            "family",
            scope,
            "allowed",
        )
        assert row["rejection_reason"] is None

    assert reminder_id is not None
    # Patient received reminders also check sender -> patient PEP (2 entries on detail/patch,
    # 1+1 on list).
    for method, path, payload in (
        ("GET", "/dose-reminders/received", None),
        ("GET", f"/dose-reminders/received/{reminder_id}", None),
        ("PATCH", f"/dose-reminders/received/{reminder_id}", {"is_read": True}),
    ):
        before = len(make.access_logs(patient))
        resp = client.request(method, path, json=payload, headers=auth(patient))
        assert resp.status_code == 200, f"{method} {path} -> {resp.status_code} {resp.text}"
        assert len(make.access_logs(patient)[before:]) >= 2

    assert len(make.access_logs(patient)) > before_count


def test_admin_qd32_denials_across_sensitive_endpoints__TC_AL_02_TC_AL_05(
    client, db, make, auth, admin_auth, scheduled_body
):
    admin_id, admin_headers = admin_auth
    patient = make.user(consents=("health_data", "family_sharing", "ai_meal"))
    # Inside the caregiver reminder window (30-120 minutes after the scheduled time).
    at_occ = (datetime.now(UTC) - timedelta(minutes=45)).replace(second=0, microsecond=0)
    local_time = at_occ.astimezone(ZoneInfo("Asia/Ho_Chi_Minh")).strftime("%H:%M")
    resp_med = client.post(
        "/medications",
        json=scheduled_body(make.catalog_medication(), intake_times=[local_time]),
        headers=auth(patient),
    )
    assert resp_med.status_code == 201, resp_med.text
    user_med_id = resp_med.json()["id"]
    schedule_id = resp_med.json()["schedules"][0]["id"]
    db.execute(
        text("UPDATE medication_schedules SET effective_from = :eff WHERE id = :sid"),
        {"eff": at_occ - timedelta(days=1), "sid": schedule_id},
    )
    catalog_med_id = make.catalog_medication()

    patient_targeted_calls = [
        ("GET", f"/medications/{user_med_id}", None, "danh_sach_thuoc"),
        ("PATCH", f"/medications/{user_med_id}", {"stock_quantity": 2}, "danh_sach_thuoc"),
        ("DELETE", f"/medications/{user_med_id}", None, "danh_sach_thuoc"),
        ("GET", f"/patients/{patient}/medications", None, "danh_sach_thuoc"),
        ("GET", f"/patients/{patient}/schedules", None, "danh_sach_thuoc"),
        ("GET", f"/patients/{patient}/health-setup", None, "ho_so_suc_khoe"),
        ("GET", f"/adherence?patient_id={patient}", None, "lich_su_tuan_thu"),
        (
            "POST",
            f"/patients/{patient}/interaction-checks",
            {"candidate_medication_id": catalog_med_id},
            "canh_bao_tuong_tac",
        ),
        ("GET", f"/patients/{patient}/food-interactions", None, "canh_bao_tuong_tac"),
        ("POST", f"/patients/{patient}/meal-suggestions", MEAL_BODY, "goi_y_bua_an"),
        (
            "POST",
            f"/patients/{patient}/dose-reminders",
            {
                "client_uuid": str(uuid4()),
                "schedule_id": schedule_id,
                "scheduled_at": at_occ.isoformat(),
            },
            "lich_su_tuan_thu",
        ),
        (
            "GET",
            f"/patients/{patient}/dose-reminders/status?schedule_id={schedule_id}"
            f"&scheduled_at={at_occ.isoformat().replace('+', '%2B')}",
            None,
            "lich_su_tuan_thu",
        ),
    ]
    for method, path, payload, scope in patient_targeted_calls:
        before = len(make.access_logs(patient))
        resp = client.request(method, path, json=payload, headers=admin_headers)
        assert (resp.status_code, resp.json()) == (403, {"detail": "khong_co_quyen"}), (
            f"{method} {path} -> {resp.status_code} {resp.text}"
        )
        new_rows = make.access_logs(patient)[before:]
        assert new_rows == [
            {
                "actor_user_id": admin_id,
                "actor_role": "admin",
                "data_scope": scope,
                "result": "denied",
                "rejection_reason": "khong_co_quyen",
            }
        ], f"{method} {path} logs={new_rows}"

    before_batch = len(make.access_logs(patient))
    resp_batch = client.post(
        "/doses/batch",
        json=[
            {
                "client_uuid": str(uuid4()),
                "schedule_id": schedule_id,
                "scheduled_at": at_occ.isoformat(),
                "taken_at": at_occ.isoformat(),
            }
        ],
        headers=admin_headers,
    )
    assert resp_batch.status_code == 200, resp_batch.text
    batch_item = resp_batch.json()["items"][0]
    assert batch_item["result"] == "failed"
    assert batch_item["error"]["http_status"] == 403
    assert make.access_logs(patient)[before_batch:] == [
        {
            "actor_user_id": admin_id,
            "actor_role": "admin",
            "data_scope": "lich_su_tuan_thu",
            "result": "denied",
            "rejection_reason": "khong_co_quyen",
        }
    ]

    # Seed a received dose reminder for a user before promoting them to admin so
    # GET/PATCH /dose-reminders/received/{id} hit PEP for caller_is_admin=True.
    admin_victim = make.user(consents=("health_data",))
    sender = make.family_of(admin_victim)
    resp_vmed = client.post(
        "/medications",
        json=scheduled_body(make.catalog_medication(), intake_times=[local_time]),
        headers=auth(admin_victim),
    )
    assert resp_vmed.status_code == 201, resp_vmed.text
    v_sched = resp_vmed.json()["schedules"][0]["id"]
    db.execute(
        text("UPDATE medication_schedules SET effective_from = :eff WHERE id = :sid"),
        {"eff": at_occ - timedelta(days=1), "sid": v_sched},
    )
    resp_sent = client.post(
        f"/patients/{admin_victim}/dose-reminders",
        json={
            "client_uuid": str(uuid4()),
            "schedule_id": v_sched,
            "scheduled_at": at_occ.isoformat(),
        },
        headers=auth(sender),
    )
    assert resp_sent.status_code in (200, 201), resp_sent.text
    admin_reminder_id = resp_sent.json()["id"]
    db.execute(
        text("UPDATE users SET system_role = 'admin' WHERE id = :id"), {"id": admin_victim}
    )

    for method, path, payload in (
        ("GET", f"/dose-reminders/received/{admin_reminder_id}", None),
        ("PATCH", f"/dose-reminders/received/{admin_reminder_id}", {"is_read": True}),
    ):
        before_rem = len(make.access_logs(admin_victim))
        resp_rem = client.request(method, path, json=payload, headers=auth(admin_victim))
        assert (resp_rem.status_code, resp_rem.json()) == (403, {"detail": "khong_co_quyen"}), (
            f"{method} {path} -> {resp_rem.status_code} {resp_rem.text}"
        )
        assert make.access_logs(admin_victim)[before_rem:] == [
            {
                "actor_user_id": admin_victim,
                "actor_role": "admin",
                "data_scope": "lich_su_tuan_thu",
                "result": "denied",
                "rejection_reason": "khong_co_quyen",
            }
        ]

    # Admin self-targeted endpoints log against admin_id per access_logs_admin_self_denied.
    self_targeted_calls = [
        ("GET", "/medications", None, "danh_sach_thuoc"),
        ("GET", "/profile", None, "ho_so_suc_khoe"),
        ("GET", "/profile/health-setup", None, "ho_so_suc_khoe"),
        ("POST", "/doses/sync-checkpoints", None, "lich_su_tuan_thu"),
        ("GET", "/notifications", None, "lich_su_tuan_thu"),
        ("GET", "/notifications/1", None, "lich_su_tuan_thu"),
        ("PATCH", "/notifications/1", {"is_read": True}, "lich_su_tuan_thu"),
        ("GET", "/dose-reminders/received", None, "lich_su_tuan_thu"),
    ]
    for method, path, payload, scope in self_targeted_calls:
        before = len(make.access_logs(admin_id))
        resp = client.request(method, path, json=payload, headers=admin_headers)
        assert (resp.status_code, resp.json()) == (403, {"detail": "khong_co_quyen"}), (
            f"{method} {path} -> {resp.status_code} {resp.text}"
        )
        new_rows = make.access_logs(admin_id)[before:]
        assert new_rows == [
            {
                "actor_user_id": admin_id,
                "actor_role": "admin",
                "data_scope": scope,
                "result": "denied",
                "rejection_reason": "khong_co_quyen",
            }
        ], f"{method} {path} logs={new_rows}"

    # /family/patients logs admin denial to family_link_audit_events (patient_user_id is NULL).
    resp_fp = client.get("/family/patients", headers=admin_headers)
    assert (resp_fp.status_code, resp_fp.json()) == (403, {"detail": "khong_co_quyen"})
    assert len(make.family_audit_events(actor_id=admin_id)) >= 1


def test_revoked_and_unlinked_access_denied_logged__TC_AL_03(
    client, db, make, auth, scheduled_body
):
    install_fake_llm(client)
    patient = make.user(consents=("health_data", "family_sharing", "ai_meal"))
    at_occ = (datetime.now(UTC) - timedelta(minutes=5)).replace(second=0, microsecond=0)
    local_time = at_occ.astimezone(ZoneInfo("Asia/Ho_Chi_Minh")).strftime("%H:%M")
    resp_med = client.post(
        "/medications",
        json=scheduled_body(make.catalog_medication(), intake_times=[local_time]),
        headers=auth(patient),
    )
    assert resp_med.status_code == 201, resp_med.text
    schedule_id = resp_med.json()["schedules"][0]["id"]
    db.execute(
        text("UPDATE medication_schedules SET effective_from = :eff WHERE id = :sid"),
        {"eff": at_occ - timedelta(days=1), "sid": schedule_id},
    )
    catalog_med_id = make.catalog_medication()

    endpoints = [
        ("GET", f"/patients/{patient}/medications", None, "danh_sach_thuoc"),
        ("GET", f"/patients/{patient}/schedules", None, "danh_sach_thuoc"),
        ("GET", f"/patients/{patient}/health-setup", None, "ho_so_suc_khoe"),
        ("GET", f"/adherence?patient_id={patient}", None, "lich_su_tuan_thu"),
        (
            "POST",
            f"/patients/{patient}/interaction-checks",
            {"candidate_medication_id": catalog_med_id},
            "canh_bao_tuong_tac",
        ),
        ("GET", f"/patients/{patient}/food-interactions", None, "canh_bao_tuong_tac"),
        ("POST", f"/patients/{patient}/meal-suggestions", MEAL_BODY, "goi_y_bua_an"),
        (
            "GET",
            f"/patients/{patient}/dose-reminders/status?schedule_id={schedule_id}"
            f"&scheduled_at={at_occ.isoformat().replace('+', '%2B')}",
            None,
            "lich_su_tuan_thu",
        ),
    ]

    # (a) Unlinked stranger -> 403 + khong_co_quyen denied log.
    stranger = make.user()
    for method, path, payload, scope in endpoints:
        before = len(make.access_logs(patient))
        resp = client.request(method, path, json=payload, headers=auth(stranger))
        assert (resp.status_code, resp.json()) == (403, {"detail": "khong_co_quyen"})
        assert make.access_logs(patient)[before:] == [
            {
                "actor_user_id": stranger,
                "actor_role": "khong_co_quyen",
                "data_scope": scope,
                "result": "denied",
                "rejection_reason": "khong_co_quyen",
            }
        ]

    # (b) Linked family member with sharing_enabled=False -> 403 + denied log.
    family_disabled = make.user()
    make.link(patient, family_disabled, sharing=False)
    for method, path, payload, scope in endpoints:
        before = len(make.access_logs(patient))
        resp = client.request(method, path, json=payload, headers=auth(family_disabled))
        assert (resp.status_code, resp.json()) == (403, {"detail": "khong_co_quyen"})
        assert make.access_logs(patient)[before:] == [
            {
                "actor_user_id": family_disabled,
                "actor_role": "khong_co_quyen",
                "data_scope": scope,
                "result": "denied",
                "rejection_reason": "khong_co_quyen",
            }
        ]

    # (c) Active link works, then revoking link causes immediate 403 + denied log on next call.
    family_revoked = make.user()
    link_id = make.link(patient, family_revoked, sharing=True)
    ok_sched = client.get(f"/patients/{patient}/schedules", headers=auth(family_revoked))
    assert ok_sched.status_code == 200
    db.execute(
        text("UPDATE caregiver_links SET status = 'revoked', revoked_at = now() WHERE id = :lid"),
        {"lid": link_id},
    )
    for method, path, payload, scope in endpoints:
        before = len(make.access_logs(patient))
        resp = client.request(method, path, json=payload, headers=auth(family_revoked))
        assert (resp.status_code, resp.json()) == (403, {"detail": "khong_co_quyen"})
        assert make.access_logs(patient)[before:] == [
            {
                "actor_user_id": family_revoked,
                "actor_role": "khong_co_quyen",
                "data_scope": scope,
                "result": "denied",
                "rejection_reason": "khong_co_quyen",
            }
        ]

    # (d) Revoking purpose consents (health_data / ai_meal / family_sharing) -> 403 + log.
    family_active = make.user()
    make.link(patient, family_active, sharing=True)
    make.revoke_consent(patient, "ai_meal")
    before_meal = len(make.access_logs(patient))
    resp_meal = client.post(
        f"/patients/{patient}/meal-suggestions", json=MEAL_BODY, headers=auth(family_active)
    )
    assert (resp_meal.status_code, resp_meal.json()) == (403, {"detail": "khong_co_quyen"})
    assert make.access_logs(patient)[before_meal:] == [
        {
            "actor_user_id": family_active,
            "actor_role": "khong_co_quyen",
            "data_scope": "goi_y_bua_an",
            "result": "denied",
            "rejection_reason": "khong_co_quyen",
        }
    ]

    make.revoke_consent(patient, "health_data")
    before_hd = len(make.access_logs(patient))
    resp_hd = client.get(f"/patients/{patient}/health-setup", headers=auth(family_active))
    assert (resp_hd.status_code, resp_hd.json()) == (403, {"detail": "khong_co_quyen"})
    assert make.access_logs(patient)[before_hd:] == [
        {
            "actor_user_id": family_active,
            "actor_role": "khong_co_quyen",
            "data_scope": "ho_so_suc_khoe",
            "result": "denied",
            "rejection_reason": "khong_co_quyen",
        }
    ]

    make.revoke_consent(patient, "family_sharing")
    before_fs = len(make.access_logs(patient))
    resp_fs = client.get(f"/patients/{patient}/schedules", headers=auth(family_active))
    assert (resp_fs.status_code, resp_fs.json()) == (403, {"detail": "khong_co_quyen"})
    assert make.access_logs(patient)[before_fs:] == [
        {
            "actor_user_id": family_active,
            "actor_role": "khong_co_quyen",
            "data_scope": "danh_sach_thuoc",
            "result": "denied",
            "rejection_reason": "khong_co_quyen",
        }
    ]


def test_patient_schedules_commit_failure_fails_closed_no_store__TC_AL_04(
    make, auth, scheduled_body
):
    patient = make.user()
    family = make.family_of(patient)
    client = TestClient(create_app())
    client.post(
        "/medications", json=scheduled_body(make.catalog_medication()), headers=auth(patient)
    )

    def fail_commit(_conn):
        raise RuntimeError("injected commit failure")

    engine = get_engine()
    event.listen(engine, "commit", fail_commit)
    try:
        resp = client.get(f"/patients/{patient}/schedules", headers=auth(family))
    finally:
        event.remove(engine, "commit", fail_commit)

    assert resp.status_code == 503
    assert resp.json() == {"detail": "service_unavailable"}
    assert resp.headers.get("cache-control") == "no-store"
    assert make.access_logs(patient) == []


def test_notifications_admin_denied_insert_failure_fails_closed__TC_AL_05(admin_auth):
    admin_id, headers = admin_auth
    client = TestClient(create_app())

    def inject(_conn, _cursor, statement, _parameters, _context, _executemany):
        if "INSERT INTO access_logs" in statement:
            raise RuntimeError("injected access_logs failure")

    engine = get_engine()
    event.listen(engine, "before_cursor_execute", inject)
    try:
        resp = client.get("/notifications", headers=headers)
    finally:
        event.remove(engine, "before_cursor_execute", inject)

    assert resp.status_code == 503
    assert resp.json() == {"detail": "notification_access_unavailable"}
    assert resp.headers.get("cache-control") == "no-store"
    assert len(admin_id.hex) == 32


@pytest.mark.parametrize("role", ["api_role", "worker_role"])
@pytest.mark.parametrize("op", ["UPDATE", "DELETE", "TRUNCATE"])
def test_access_logs_mutations_rejected_for_app_roles__TC_AL_06(
    db, make, role_engines, role, op
):
    patient = make.user()
    log_id = db.execute(
        text(
            "INSERT INTO access_logs "
            "(actor_user_id, actor_role, patient_user_id, data_scope, result) "
            "VALUES (:p, 'patient', :p, 'ho_so_suc_khoe', 'allowed') RETURNING id"
        ),
        {"p": patient},
    ).scalar_one()

    sql = {
        "UPDATE": "UPDATE access_logs SET rejection_reason = 'tamper' WHERE id = :id",
        "DELETE": "DELETE FROM access_logs WHERE id = :id",
        "TRUNCATE": "TRUNCATE access_logs",
    }[op]
    with role_engines[role].connect() as conn:
        tx = conn.begin()
        try:
            with pytest.raises(DBAPIError) as exc:
                conn.execute(text(sql), {"id": log_id})
            assert exc.value.orig.sqlstate == "42501"
        finally:
            tx.rollback()
