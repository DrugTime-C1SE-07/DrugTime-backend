"""Integration tests cho API tra cứu thuốc và danh mục theo patient_id (Task 5.17, PB26).

Kiểm tra toàn bộ ma trận phân quyền (PEP), ghi nhận access_logs đồng bộ fail-closed,
không cache quyền, và các trường hợp biên trên database Supabase thật.
"""

import pytest
from sqlalchemy import text


def _setup_patient_and_family(make, scheduled_body, client, auth):
    """Tạo bệnh nhân có thuốc, catalog và người thân đã liên kết hợp lệ."""
    patient = make.user(consents=("health_data", "family_sharing"))
    family = make.user()
    link_id = make.link(patient, family, sharing=True)

    catalog_med = make.catalog_medication(name="Amlodipin 5mg")
    body = scheduled_body(catalog_med, pill_shape="round_tablet", pill_color="white")
    res = client.post("/medications", json=body, headers=auth(patient))
    assert res.status_code == 201, res.text
    med_id = res.json()["id"]

    return {
        "patient": patient,
        "family": family,
        "link_id": link_id,
        "catalog_id": catalog_med,
        "med_id": med_id,
    }


def test_family_search_catalog_allowed_and_audited__TC_BE_01(client, make, auth, scheduled_body):
    data = _setup_patient_and_family(make, scheduled_body, client, auth)
    patient, family = data["patient"], data["family"]

    url = f"/patients/{patient}/catalog/medications"
    res = client.get(url, params={"q": "amlo", "limit": 10}, headers=auth(family))

    assert res.status_code == 200
    assert res.headers["cache-control"] == "no-store"
    items = res.json()["items"]
    assert len(items) >= 1
    assert any("Amlodipin" in item["name"] for item in items)

    logs = make.access_logs(patient)
    assert any(
        log["actor_user_id"] == family
        and log["actor_role"] == "family"
        and log["data_scope"] == "danh_sach_thuoc"
        and log["result"] == "allowed"
        for log in logs
    )


def test_family_catalog_detail_allowed_and_audited__TC_BE_02(client, make, auth, scheduled_body):
    data = _setup_patient_and_family(make, scheduled_body, client, auth)
    patient, family, catalog_id = data["patient"], data["family"], data["catalog_id"]

    url = f"/patients/{patient}/catalog/medications/{catalog_id}"
    res = client.get(url, headers=auth(family))

    assert res.status_code == 200
    assert res.headers["cache-control"] == "no-store"
    body = res.json()
    assert body["id"] == catalog_id
    assert "Amlodipin" in body["name"]
    assert {
        "id",
        "name",
        "active_ingredient",
        "strength_text",
        "dosage_form",
        "manufacturer_name",
        "manufacturer_country",
        "packaging_spec",
        "source",
    } <= set(body)

    logs = make.access_logs(patient)
    assert any(
        log["actor_user_id"] == family
        and log["actor_role"] == "family"
        and log["data_scope"] == "danh_sach_thuoc"
        and log["result"] == "allowed"
        for log in logs
    )


def test_family_user_medication_detail_allowed_and_audited__TC_BE_03(
    client, make, auth, scheduled_body
):
    data = _setup_patient_and_family(make, scheduled_body, client, auth)
    patient, family, med_id = data["patient"], data["family"], data["med_id"]

    url = f"/patients/{patient}/medications/{med_id}"
    res = client.get(url, headers=auth(family))

    assert res.status_code == 200
    assert res.headers["cache-control"] == "no-store"
    body = res.json()
    assert body["id"] == med_id
    assert body["pill_shape"] == "round_tablet"
    assert body["pill_color"] == "white"

    logs = make.access_logs(patient)
    assert any(
        log["actor_user_id"] == family
        and log["actor_role"] == "family"
        and log["data_scope"] == "danh_sach_thuoc"
        and log["result"] == "allowed"
        for log in logs
    )


def test_patient_self_lookup_allowed_and_audited__TC_BE_04(client, make, auth, scheduled_body):
    data = _setup_patient_and_family(make, scheduled_body, client, auth)
    patient, catalog_id, med_id = data["patient"], data["catalog_id"], data["med_id"]
    headers = auth(patient)

    r_search = client.get(f"/patients/{patient}/catalog/medications?q=amlo", headers=headers)
    assert r_search.status_code == 200

    r_cat = client.get(f"/patients/{patient}/catalog/medications/{catalog_id}", headers=headers)
    assert r_cat.status_code == 200

    r_med = client.get(f"/patients/{patient}/medications/{med_id}", headers=headers)
    assert r_med.status_code == 200

    logs = make.access_logs(patient)
    assert any(
        log["actor_user_id"] == patient
        and log["actor_role"] == "patient"
        and log["data_scope"] == "danh_sach_thuoc"
        and log["result"] == "allowed"
        for log in logs
    )


@pytest.mark.parametrize(
    "revocation_type",
    ["health_data_revoked", "family_sharing_revoked", "sharing_disabled", "link_revoked"],
)
def test_revocation_matrix_denied__TC_BE_05_08(
    client, make, auth, db, scheduled_body, revocation_type
):
    data = _setup_patient_and_family(make, scheduled_body, client, auth)
    patient, family, link_id, catalog_id, med_id = (
        data["patient"],
        data["family"],
        data["link_id"],
        data["catalog_id"],
        data["med_id"],
    )
    headers = auth(family)

    if revocation_type == "health_data_revoked":
        make.revoke_consent(patient, "health_data")
    elif revocation_type == "family_sharing_revoked":
        make.revoke_consent(patient, "family_sharing")
    elif revocation_type == "sharing_disabled":
        db.execute(
            text("UPDATE caregiver_links SET sharing_enabled = false WHERE id = :id"),
            {"id": link_id},
        )
    elif revocation_type == "link_revoked":
        db.execute(
            text(
                "UPDATE caregiver_links SET status = 'revoked', revoked_at = now() "
                "WHERE id = :id"
            ),
            {"id": link_id},
        )

    # All 3 endpoints must return 403
    r1 = client.get(f"/patients/{patient}/catalog/medications?q=amlo", headers=headers)
    assert r1.status_code == 403
    assert r1.json() == {"detail": "khong_co_quyen"}

    r2 = client.get(f"/patients/{patient}/catalog/medications/{catalog_id}", headers=headers)
    assert r2.status_code == 403
    assert r2.json() == {"detail": "khong_co_quyen"}

    r3 = client.get(f"/patients/{patient}/medications/{med_id}", headers=headers)
    assert r3.status_code == 403
    assert r3.json() == {"detail": "khong_co_quyen"}

    logs = make.access_logs(patient)
    assert any(
        log["actor_user_id"] == family
        and log["actor_role"] == "khong_co_quyen"
        and log["result"] == "denied"
        and log["data_scope"] == "danh_sach_thuoc"
        for log in logs
    )


def test_cross_patient_swap_denied_and_audited__TC_BE_09(client, make, auth, scheduled_body):
    data = _setup_patient_and_family(make, scheduled_body, client, auth)
    family, catalog_id = data["family"], data["catalog_id"]
    other_patient = make.user(consents=("health_data", "family_sharing"))

    r = client.get(
        f"/patients/{other_patient}/catalog/medications/{catalog_id}", headers=auth(family)
    )
    assert r.status_code == 403
    assert r.json() == {"detail": "khong_co_quyen"}

    logs = make.access_logs(other_patient)
    assert any(
        log["actor_user_id"] == family
        and log["actor_role"] == "khong_co_quyen"
        and log["data_scope"] == "danh_sach_thuoc"
        and log["result"] == "denied"
        for log in logs
    )


def test_patient_pending_deletion_denied_and_audited__TC_BE_10(
    client, make, auth, db, scheduled_body
):
    data = _setup_patient_and_family(make, scheduled_body, client, auth)
    patient, family, catalog_id = data["patient"], data["family"], data["catalog_id"]

    db.execute(
        text(
            "INSERT INTO data_deletion_requests (user_id, requested_at, scheduled_deletion_at) "
            "VALUES (:user_id, now(), now() + interval '720 hours')"
        ),
        {"user_id": patient},
    )

    r = client.get(f"/patients/{patient}/catalog/medications/{catalog_id}", headers=auth(family))
    assert r.status_code == 403
    assert r.json() == {"detail": "khong_co_quyen"}

    logs = make.access_logs(patient)
    assert any(
        log["actor_user_id"] == family
        and log["actor_role"] == "family"
        and log["data_scope"] == "danh_sach_thuoc"
        and log["result"] == "denied"
        for log in logs
    )


def test_admin_denied_health_data__TC_BE_11(client, make, auth, scheduled_body):
    data = _setup_patient_and_family(make, scheduled_body, client, auth)
    patient, catalog_id = data["patient"], data["catalog_id"]
    admin = make.user(admin=True)

    r = client.get(f"/patients/{patient}/catalog/medications/{catalog_id}", headers=auth(admin))
    assert r.status_code == 403
    assert r.json() == {"detail": "khong_co_quyen"}

    logs = make.access_logs(patient)
    assert any(
        log["actor_user_id"] == admin
        and log["actor_role"] == "admin"
        and log["data_scope"] == "danh_sach_thuoc"
        and log["result"] == "denied"
        for log in logs
    )


def test_probe_foreign_user_medication_404__TC_BE_12(client, make, auth, scheduled_body):
    data1 = _setup_patient_and_family(make, scheduled_body, client, auth)
    data2 = _setup_patient_and_family(make, scheduled_body, client, auth)
    patient1, family1 = data1["patient"], data1["family"]
    foreign_med_id = data2["med_id"]

    # Family of patient1 tries to probe patient2's medication ID under patient1's scope
    r = client.get(f"/patients/{patient1}/medications/{foreign_med_id}", headers=auth(family1))
    assert r.status_code == 404
    assert r.json() == {"detail": "user_medication_not_found"}


def test_probe_nonexistent_catalog_medication_404__TC_BE_13(client, make, auth, scheduled_body):
    data = _setup_patient_and_family(make, scheduled_body, client, auth)
    patient, family = data["patient"], data["family"]

    r = client.get(f"/patients/{patient}/catalog/medications/999999", headers=auth(family))
    assert r.status_code == 404
    assert r.json() == {"detail": "catalog_medication_not_found"}
