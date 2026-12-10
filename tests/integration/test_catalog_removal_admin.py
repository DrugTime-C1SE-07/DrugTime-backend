"""QD-36: admin list of removed medications, restore, and caregiver view (AC11, AC12)."""

from sqlalchemy import text
from test_catalog_removal_sync import catalog as catalog  # noqa: F401  (fixture)
from test_catalog_removal_sync import take

REMOVED = "/admin/catalog/removed-medications"


def _listed(client, headers, med_id, **params) -> dict | None:
    skip = 0
    while True:
        query = {**params, "skip": skip, "limit": 100}
        response = client.get(REMOVED, params=query, headers=headers)
        assert response.status_code == 200, response.text
        body = response.json()
        for item in body["items"]:
            if item["id"] == med_id:
                return item
        skip += 100
        if skip >= body["total"]:
            return None


def test_removed_list_counts_patients_and_restores__AC11(
    catalog, client, make, auth, scheduled_body, admin_auth
):
    entries = catalog.new_entries(2)
    missing, withdrawn = entries
    missing_id = catalog.medication(missing)["id"]
    withdrawn_id = catalog.medication(withdrawn)["id"]
    takers = [make.user() for _ in range(2)]
    taken = [take(client, auth, user, missing_id, scheduled_body) for user in takers]
    stopped = take(client, auth, make.user(), missing_id, scheduled_body)
    make.db.execute(
        text("UPDATE user_medications SET ended_at=now() WHERE id=:i"), {"i": stopped["id"]}
    )
    catalog.sync(drop={missing}, withdrawn={withdrawn})
    _admin, headers = admin_auth

    item = _listed(client, headers, missing_id)
    assert item is not None
    assert item["catalog_status"] == "khong_con_trong_nguon"
    assert item["catalog_removed_at"] is not None
    assert item["active_patient_count"] == 2
    assert _listed(client, headers, missing_id, catalog_status="rut_so_dang_ky") is None
    assert _listed(client, headers, withdrawn_id, catalog_status="rut_so_dang_ky") is not None
    bad_filter = client.get(REMOVED, params={"catalog_status": "active"}, headers=headers)
    assert bad_filter.status_code == 422
    assert client.get(REMOVED, headers=auth(takers[0])).status_code == 403

    blocked = client.post(f"/admin/medications/{withdrawn_id}/restore", headers=headers)
    assert blocked.status_code == 409
    assert blocked.json() == {"detail": "catalog_restore_not_allowed"}

    restored = client.post(f"/admin/medications/{missing_id}/restore", headers=headers)
    assert restored.status_code == 200, restored.text
    assert catalog.medication(missing)["catalog_status"] == "active"
    again = client.post(f"/admin/medications/{missing_id}/restore", headers=headers)
    assert again.status_code == 200
    assert client.post("/admin/medications/2000000000/restore", headers=headers).status_code == 404

    # Request kế tiếp: thuốc thêm mới được, banner mất (trạng thái active).
    newcomer = make.user()
    added = take(client, auth, newcomer, missing_id, scheduled_body)
    assert added["medication"]["catalog_status"] == "active"
    detail = client.get(f"/medications/{taken[0]['id']}", headers=auth(takers[0]))
    assert detail.status_code == 200, detail.text
    assert detail.json()["medication"]["catalog_status"] == "active"
    assert detail.json()["medication"]["catalog_removed_at"] is None


def test_caregiver_view_has_status_and_audit__AC12(
    catalog, client, make, auth, scheduled_body
):
    ref = next(iter(catalog.new_entries()))
    patient = make.user()
    family = make.family_of(patient)
    stranger = make.user()
    take(client, auth, patient, catalog.medication(ref)["id"], scheduled_body)
    catalog.sync(withdrawn={ref})
    path = f"/patients/{patient}/medications"

    allowed = client.get(path, headers=auth(family))
    assert allowed.status_code == 200, allowed.text
    body = allowed.json()
    items = body["items"] if isinstance(body, dict) else body
    statuses = [i["medication"]["catalog_status"] for i in items]
    assert statuses == ["rut_so_dang_ky"]
    assert any(
        log["actor_user_id"] == family and log["result"] == "allowed"
        for log in make.access_logs(patient)
    )

    denied = client.get(path, headers=auth(stranger))
    assert denied.status_code == 403
    assert any(
        log["actor_user_id"] == stranger and log["result"] == "denied"
        for log in make.access_logs(patient)
    )
