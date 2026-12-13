from datetime import UTC, datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import text


def _world(make, db, minutes_ago):
    patient = make.user(consents=("health_data", "family_sharing"))
    family = make.user()
    link = make.link(patient, family, sharing=True)
    med = make.catalog_medication()
    rx = db.execute(
        text(
            "INSERT INTO prescriptions (user_id,entry_source) VALUES (:p,'mac_dinh') RETURNING id"
        ),
        {"p": patient},
    ).scalar_one()
    user_med = db.execute(
        text("""
        INSERT INTO user_medications (user_id,prescription_id,medication_id,entry_method,
        confirmation_status,quantity_per_dose,dosing_mode,doses_per_day)
        VALUES (:p,:rx,:m,'thu_cong','da_xac_nhan',1,'theo_gio',1) RETURNING id
    """),
        {"p": patient, "rx": rx, "m": med},
    ).scalar_one()
    at = (datetime.now(UTC) - timedelta(minutes=minutes_ago)).replace(second=0, microsecond=0)
    local = at.astimezone(ZoneInfo("Asia/Ho_Chi_Minh"))
    schedule = db.execute(
        text("""
        INSERT INTO medication_schedules
            (user_medication_id,intake_time,days_of_week,effective_from)
        VALUES (:m,:t,ARRAY[1,2,3,4,5,6,7]::smallint[],:effective) RETURNING id
    """),
        {
            "m": user_med,
            "t": local.time().replace(tzinfo=None),
            "effective": at - timedelta(days=1),
        },
    ).scalar_one()
    return patient, family, link, schedule, at


@pytest.fixture
def reminder_world(make, db):
    # Inside the caregiver reminder window (30-120 minutes after the scheduled time).
    return _world(make, db, 45)


@pytest.fixture
def world_at(make, db):
    """world_at(minutes_ago) -> a dose scheduled that many minutes ago (rounded down to minute)."""
    return lambda minutes_ago: _world(make, db, minutes_ago)


def test_reminder_replay_cooldown_and_received_inbox__AC09_AC10(client, db, auth, reminder_world):
    patient, family, _, schedule, at = reminder_world
    path = f"/patients/{patient}/dose-reminders"
    payload = {"client_uuid": str(uuid4()), "schedule_id": schedule, "scheduled_at": at.isoformat()}
    first = client.post(path, headers=auth(family), json=payload)
    assert first.status_code == 201, first.text
    replay = client.post(path, headers=auth(family), json=payload)
    assert replay.status_code == 200
    assert replay.json()["id"] == first.json()["id"]
    limited = client.post(path, headers=auth(family), json={**payload, "client_uuid": str(uuid4())})
    assert limited.status_code == 429 and int(limited.headers["retry-after"]) > 0
    assert (
        db.execute(
            text("SELECT count(*) FROM dose_reminder_requests WHERE sender_user_id=:u"),
            {"u": family},
        ).scalar_one()
        == 1
    )
    inbox = client.get("/dose-reminders/received", headers=auth(patient))
    assert inbox.status_code == 200, inbox.text
    assert [i["id"] for i in inbox.json()["items"]] == [first.json()["id"]]
    assert client.get("/notifications", headers=auth(patient)).json()["items"] == []


def test_reminder_denied_after_sharing_disabled__AC14(client, db, auth, make, reminder_world):
    patient, family, link, schedule, at = reminder_world
    headers = auth(family)
    payload = {"client_uuid": str(uuid4()), "schedule_id": schedule, "scheduled_at": at.isoformat()}
    response = client.post(f"/patients/{patient}/dose-reminders", headers=headers, json=payload)
    assert response.status_code == 201, response.text
    db.execute(text("UPDATE caregiver_links SET sharing_enabled=false WHERE id=:id"), {"id": link})
    replay = client.post(f"/patients/{patient}/dose-reminders", headers=headers, json=payload)
    assert replay.status_code == 403
    assert any(
        log["actor_user_id"] == family and log["result"] == "denied"
        for log in make.access_logs(patient)
    )


def test_reused_key_with_changed_occurrence_is_conflict__AC10(client, db, auth, reminder_world):
    patient, family, _, schedule, at = reminder_world
    path = f"/patients/{patient}/dose-reminders"
    payload = {"client_uuid": str(uuid4()), "schedule_id": schedule, "scheduled_at": at.isoformat()}
    first = client.post(path, headers=auth(family), json=payload)
    assert first.status_code == 201, first.text
    changed = client.post(
        path,
        headers=auth(family),
        json={**payload, "scheduled_at": (at - timedelta(days=1)).isoformat()},
    )
    assert changed.status_code == 409, changed.text
    assert (
        db.execute(
            text("SELECT count(*) FROM dose_reminder_requests WHERE sender_user_id = :u"),
            {"u": family},
        ).scalar_one()
        == 1
    )


def test_reminder_service_with_real_api_role__AC09(reminder_world):
    from drugtime.modules.adherence.adapters.outbound.other_modules import (
        AccessGuardAdapter,
        SchedulesAdapter,
    )
    from drugtime.modules.adherence.adapters.outbound.sql_adherence import SqlDoseLogs
    from drugtime.modules.adherence.adapters.outbound.sql_patient_dose_reminders import (
        SqlPatientDoseReminders,
    )
    from drugtime.modules.adherence.application.patient_dose_reminders import send_reminder
    from drugtime.modules.adherence.domain.patient_dose_reminder import ReminderCommand
    from drugtime.shared.db import unit_of_work

    patient, family, _, schedule, at = reminder_world
    with unit_of_work() as uow:
        receipt, created = send_reminder(
            uow,
            caller_id=family,
            caller_is_admin=False,
            patient_id=patient,
            cmd=ReminderCommand(uuid4(), schedule, at),
            access=AccessGuardAdapter(),
            schedules=SchedulesAdapter(),
            doses=SqlDoseLogs(),
            store=SqlPatientDoseReminders(),
        )
    assert created and receipt.patient_id == patient


def _send(client, auth, sender, patient, schedule, at):
    return client.post(
        f"/patients/{patient}/dose-reminders",
        headers=auth(sender),
        json={"client_uuid": str(uuid4()), "schedule_id": schedule, "scheduled_at": at.isoformat()},
    )


def _skip_cooldown(db, sender):
    # Keep the CHECK next_allowed_at = requested_at + 600s; stay inside the 30-day retention.
    db.execute(
        text(
            "UPDATE dose_reminder_requests"
            " SET requested_at = requested_at - interval '601 seconds',"
            " next_allowed_at = next_allowed_at - interval '601 seconds' WHERE sender_user_id = :u"
        ),
        {"u": sender},
    )


def _side_effects(db, patient):
    return db.execute(
        text("""
        SELECT (SELECT count(*) FROM dose_reminder_requests WHERE patient_user_id = :p),
               (SELECT count(*) FROM notifications WHERE user_id = :p),
               (SELECT count(*) FROM dose_reminder_outbox o
                  JOIN dose_reminder_requests r ON r.id = o.reminder_id
                 WHERE r.patient_user_id = :p)
    """),
        {"p": patient},
    ).one()


@pytest.mark.parametrize("minutes_ago", [180, 3 * 24 * 60], ids=["3h", "3d"])
def test_reminder_window_closed_creates_nothing__AC1(client, db, auth, world_at, minutes_ago):
    patient, family, _, schedule, at = world_at(minutes_ago)
    before = _side_effects(db, patient)
    response = _send(client, auth, family, patient, schedule, at)
    assert response.status_code == 422, response.text
    assert response.json()["detail"] == "reminder_window_closed"
    assert _side_effects(db, patient) == before == (0, 0, 0)


def test_reminder_window_not_open__AC2b(client, db, auth, world_at):
    patient, family, _, schedule, at = world_at(10)
    response = _send(client, auth, family, patient, schedule, at)
    assert response.status_code == 422, response.text
    assert response.json()["detail"] == "reminder_window_not_open"
    assert _side_effects(db, patient) == (0, 0, 0)


def test_fourth_reminder_is_limited_per_sender__AC3_AC5(client, db, auth, make, reminder_world):
    patient, family, _, schedule, at = reminder_world
    for _ in range(3):
        sent = _send(client, auth, family, patient, schedule, at)
        assert sent.status_code == 201, sent.text
        _skip_cooldown(db, family)
    fourth = _send(client, auth, family, patient, schedule, at)
    assert fourth.status_code == 429, fourth.text
    assert fourth.json()["detail"] == "reminder_limit_reached"
    assert "retry-after" not in fourth.headers
    assert (
        db.execute(
            text("SELECT count(*) FROM dose_reminder_requests WHERE sender_user_id = :u"),
            {"u": family},
        ).scalar_one()
        == 3
    )
    other = make.user()
    make.link(patient, other, sharing=True)
    assert _send(client, auth, other, patient, schedule, at).status_code == 201


def test_status_reports_counts_and_window__AC7(client, db, auth, reminder_world, world_at):
    patient, family, _, schedule, at = reminder_world
    for _ in range(2):
        assert _send(client, auth, family, patient, schedule, at).status_code == 201
        _skip_cooldown(db, family)
    response = client.get(
        f"/patients/{patient}/dose-reminders/status",
        headers=auth(family),
        params={"schedule_id": schedule, "scheduled_at": at.isoformat()},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["reminders_sent"], body["reminders_remaining"], body["max_reminders"]) == (2, 1, 3)
    start = datetime.fromisoformat(body["reminder_window_start"])
    end = datetime.fromisoformat(body["reminder_window_end"])
    assert (start - at, end - at) == (timedelta(minutes=30), timedelta(minutes=120))
    assert body["reminder_window_start"].endswith("+07:00")
    assert body["reminder_window_end"].endswith("+07:00")

    old_patient, old_family, _, old_schedule, old_at = world_at(180)
    closed = client.get(
        f"/patients/{old_patient}/dose-reminders/status",
        headers=auth(old_family),
        params={"schedule_id": old_schedule, "scheduled_at": old_at.isoformat()},
    )
    assert closed.status_code == 200, closed.text
    assert (closed.json()["reminders_sent"], closed.json()["reminders_remaining"]) == (0, 3)


def test_unlinked_caller_gets_403_and_denied_log_for_closed_window__AC10(
    client, db, auth, make, world_at
):
    patient, _, _, schedule, at = world_at(180)
    stranger = make.user()
    response = _send(client, auth, stranger, patient, schedule, at)
    assert response.status_code == 403, response.text
    assert any(
        log["actor_user_id"] == stranger and log["result"] == "denied"
        for log in make.access_logs(patient)
    )
    assert _side_effects(db, patient) == (0, 0, 0)
