"""QD-36: push and inbox entry for each eligible recipient of a removed medication (AC6–AC8).

The alert job runs as `worker_role`, the role the production worker uses."""

from sqlalchemy import text
from test_catalog_removal_sync import add_token, take
from test_catalog_removal_sync import catalog as catalog  # noqa: F401  (fixture)
from test_catalog_removal_sync import run_alert_job as run_alert_job  # noqa: F401
from test_catalog_removal_sync import worker_uow as worker_uow  # noqa: F401

from drugtime.modules.adherence.domain.alert import (
    CATALOG_REMOVED_FAMILY_TEXT,
    CATALOG_REMOVED_PATIENT_TEXT,
    CATALOG_REMOVED_PUSH_TYPE,
)

REMOVAL_TYPE = "thuoc_bi_go_khoi_danh_muc"


def _inbox_rows(db, user, medication_name) -> list[dict]:
    return [
        dict(row._mapping)
        for row in db.execute(
            text(
                "SELECT type::text AS type, about_patient_user_id, content, medication_name, "
                "scheduled_at FROM notifications WHERE user_id = :u AND medication_name = :m"
            ),
            {"u": user, "m": medication_name},
        )
    ]


def _patient_taking(catalog, client, make, auth, scheduled_body, db):
    ref, name = next(iter(catalog.new_entries().items()))
    med_id = catalog.medication(ref)["id"]
    patient = make.user(consents=("health_data", "family_sharing"))
    take(client, auth, patient, med_id, scheduled_body)
    return ref, name, patient


def test_patient_and_eligible_caregivers_get_one_alert__AC6_AC8(
    catalog, client, make, auth, scheduled_body, db, run_alert_job
):
    ref, name, patient = _patient_taking(catalog, client, make, auth, scheduled_body, db)
    family = make.user()
    make.link(patient, family)
    not_sharing = make.user()
    make.link(patient, not_sharing, sharing=False)
    stopped_patient = make.user()
    stopped = take(client, auth, stopped_patient, catalog.medication(ref)["id"], scheduled_body)
    db.execute(
        text("UPDATE user_medications SET ended_at = now() WHERE id = :i"), {"i": stopped["id"]}
    )
    tokens = {user: add_token(db, user) for user in (patient, family, not_sharing, stopped_patient)}

    catalog.sync(withdrawn={ref})
    sent = run_alert_job()

    pushes = {
        user: [a for a in sent if a.device_token == token] for user, token in tokens.items()
    }
    assert len(pushes[patient]) == 1
    assert len(pushes[family]) == 1
    assert pushes[not_sharing] == [] and pushes[stopped_patient] == []
    for alert in pushes[patient] + pushes[family]:
        assert alert.data_type == CATALOG_REMOVED_PUSH_TYPE
        assert name not in alert.body  # AC8: câu chung trên màn hình khóa

    patient_rows = _inbox_rows(db, patient, name)
    family_rows = _inbox_rows(db, family, name)
    assert len(patient_rows) == 1 and len(family_rows) == 1
    assert patient_rows[0]["type"] == REMOVAL_TYPE
    assert patient_rows[0]["content"] == CATALOG_REMOVED_PATIENT_TEXT
    assert family_rows[0]["content"] == CATALOG_REMOVED_FAMILY_TEXT
    assert family_rows[0]["about_patient_user_id"] == patient
    assert family_rows[0]["scheduled_at"] is None
    assert _inbox_rows(db, not_sharing, name) == []
    assert _inbox_rows(db, stopped_patient, name) == []
    assert catalog.medication(ref)["removal_notified_at"] is not None

    # Lượt chạy sau không gửi lại.
    assert [a for a in run_alert_job() if a.device_token in tokens.values()] == []
    assert len(_inbox_rows(db, patient, name)) == 1


def test_revoked_caregiver_gets_nothing__AC7(
    catalog, client, make, auth, scheduled_body, db, run_alert_job
):
    ref, name, patient = _patient_taking(catalog, client, make, auth, scheduled_body, db)
    revoked = make.user()
    make.link(patient, revoked)
    unlinked = make.user()
    tokens = {user: add_token(db, user) for user in (patient, revoked, unlinked)}

    catalog.sync(withdrawn={ref})
    # Người bệnh rút đồng ý chia sẻ cho người thân ngay trước lượt gửi.
    make.revoke_consent(patient, "family_sharing")
    sent = run_alert_job()

    assert [a for a in sent if a.device_token == tokens[revoked]] == []
    assert [a for a in sent if a.device_token == tokens[unlinked]] == []
    assert _inbox_rows(db, revoked, name) == []
    assert _inbox_rows(db, unlinked, name) == []
    assert len([a for a in sent if a.device_token == tokens[patient]]) == 1


def test_notifications_default_filter_and_type__AC6(
    catalog, client, make, auth, scheduled_body, db, run_alert_job
):
    ref, name, patient = _patient_taking(catalog, client, make, auth, scheduled_body, db)
    family = make.user()
    make.link(patient, family)
    catalog.sync(withdrawn={ref})
    run_alert_job()

    default = client.get("/notifications", headers=auth(family))
    assert default.status_code == 200, default.text
    assert all(item["type"] != REMOVAL_TYPE for item in default.json()["items"])

    by_type = client.get("/notifications", params={"type": REMOVAL_TYPE}, headers=auth(family))
    assert by_type.status_code == 200, by_type.text
    items = [i for i in by_type.json()["items"] if i["medication_name"] == name]
    assert len(items) == 1
    assert items[0]["about_patient_user_id"] == str(patient)
    assert items[0]["about_patient_name"]

    own = client.get("/notifications", params={"type": REMOVAL_TYPE}, headers=auth(patient))
    assert own.status_code == 200, own.text
    mine = [i for i in own.json()["items"] if i["medication_name"] == name]
    assert len(mine) == 1
    assert mine[0]["about_patient_user_id"] is None
    assert mine[0]["about_patient_name"] is None

    detail = client.get(f"/notifications/{items[0]['id']}", headers=auth(family))
    assert detail.status_code == 200, detail.text
    assert detail.json()["type"] == REMOVAL_TYPE
