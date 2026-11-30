"""Phân quyền GET /patients/{patient_id}/health-setup với Postgres thật (task 6.14, 6.16).

Bộ cross-patient của wf-health-endpoint: kiểm response, Cache-Control: no-store,
access_logs (scope ho_so_suc_khoe), thu hồi quyền tức thì và fail-closed audit.
"""

from uuid import uuid4

import pytest
from sqlalchemy import text

SCOPE = "ho_so_suc_khoe"


def _log(actor, role, result, reason=None):
    return {
        "actor_user_id": actor,
        "actor_role": role,
        "data_scope": SCOPE,
        "result": result,
        "rejection_reason": reason,
    }


def _get(client, auth, caller, patient_id, **params):
    return client.get(f"/patients/{patient_id}/health-setup", params=params, headers=auth(caller))


@pytest.fixture
def patient_with_setup(client, db, make, auth):
    p = make.user(consents=("health_data",))
    food = make.allergen(category="food")
    cond_id = db.execute(
        text("INSERT INTO conditions (name, medical_nature, data_role) "
             "VALUES (:n, 'benh_ly', 'dieu_chinh_thuoc_khac') RETURNING id"),
        {"n": f"Bệnh kín {uuid4().hex[:6]}"},
    ).scalar_one()
    custom_allergy = f"Dị ứng kín {uuid4().hex[:6]}"
    cur = client.get("/profile/health-setup", headers=auth(p)).json()
    saved = client.put(
        "/profile/health-setup",
        headers=auth(p),
        json={
            "revision": cur["revision"],
            "allergies": {
                "status": "reported",
                "catalog_ids": [food],
                "custom_names": [custom_allergy],
            },
            "conditions": {"status": "reported", "catalog_ids": [cond_id], "custom_names": []},
        },
    )
    assert saved.status_code == 200, saved.text
    return {"id": p, "allergen": food, "custom_allergy": custom_allergy, "condition_id": cond_id}


def test_self_allowed_logged__TC_INT_HS_01(client, make, auth, patient_with_setup):
    p = patient_with_setup["id"]
    before = len(make.access_logs(p))
    r = _get(client, auth, p, p)
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "no-store"
    assert r.json()["allergies"]["custom_names"] == [patient_with_setup["custom_allergy"]]
    assert make.access_logs(p)[before:] == [_log(p, "patient", "allowed")]


def test_family_allowed_reads_allergies_and_logs__TC_INT_HS_01(
    client, make, auth, patient_with_setup
):
    p = patient_with_setup["id"]
    family = make.family_of(p)
    before = len(make.access_logs(p))
    r = _get(client, auth, family, p)
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "no-store"
    body = r.json()
    assert body["allergies"]["status"] == "reported"
    assert body["allergies"]["catalog_ids"] == [patient_with_setup["allergen"]]
    assert body["allergies"]["custom_names"] == [patient_with_setup["custom_allergy"]]
    assert [i["id"] for i in body["allergies"]["catalog_items"]] == [
        patient_with_setup["allergen"]
    ]
    assert body["conditions"]["catalog_ids"] == [patient_with_setup["condition_id"]]
    assert make.access_logs(p)[before:] == [_log(family, "family", "allowed")]


@pytest.mark.parametrize(
    "case",
    [
        "sharing_off",
        "pending_link",
        "rejected_link",
        "revoked_link",
        "missing_family_sharing",
        "missing_health_data",
        "stranger",
        "admin",
    ],
)
def test_cross_patient_denied__TC_INT_HS_02(client, make, auth, patient_with_setup, case):
    p = patient_with_setup["id"]
    before = len(make.access_logs(p))
    if case == "sharing_off":
        caller, role = make.family_of(p, sharing=False), "khong_co_quyen"
    elif case in ("pending_link", "rejected_link", "revoked_link"):
        make.consent(p, "family_sharing")
        caller = make.user()
        make.link(p, caller, sharing=True, status=case.removesuffix("_link"))
        role = "khong_co_quyen"
    elif case == "missing_family_sharing":
        caller = make.user()
        make.link(p, caller, sharing=True)
        role = "khong_co_quyen"
    elif case == "missing_health_data":
        caller = make.family_of(p)
        make.revoke_consent(p, "health_data")
        role = "khong_co_quyen"
    elif case == "stranger":
        caller, role = make.user(), "khong_co_quyen"
    else:
        caller, role = make.user(admin=True), "admin"

    r = _get(client, auth, caller, p)
    assert (r.status_code, r.json()) == (403, {"detail": "khong_co_quyen"})
    assert patient_with_setup["custom_allergy"] not in r.text
    assert patient_with_setup["allergen"] not in r.text
    assert make.access_logs(p)[before:] == [_log(caller, role, "denied", "khong_co_quyen")]


def test_family_swaps_patient_id_denied__TC_INT_HS_02(
    client, make, auth, patient_with_setup
):
    p1 = patient_with_setup["id"]
    p2 = make.user()
    family = make.family_of(p1)
    r = _get(client, auth, family, p2)
    assert (r.status_code, r.json()) == (403, {"detail": "khong_co_quyen"})
    assert make.access_logs(p2) == [_log(family, "khong_co_quyen", "denied", "khong_co_quyen")]


@pytest.mark.parametrize("revoke", ["sharing_off", "unlink", "family_sharing", "health_data"])
def test_family_denied_immediately_after_revocation__TC_INT_HS_02(
    client, db, make, auth, patient_with_setup, revoke
):
    p = patient_with_setup["id"]
    family = make.family_of(p)
    before = len(make.access_logs(p))
    assert _get(client, auth, family, p).status_code == 200

    if revoke in ("family_sharing", "health_data"):
        make.revoke_consent(p, revoke)
    elif revoke == "sharing_off":
        db.execute(
            text("UPDATE caregiver_links SET sharing_enabled = false "
                 "WHERE patient_user_id = :p AND family_user_id = :f"),
            {"p": p, "f": family},
        )
    else:
        db.execute(
            text("UPDATE caregiver_links SET status = 'revoked', revoked_at = now() "
                 "WHERE patient_user_id = :p AND family_user_id = :f"),
            {"p": p, "f": family},
        )

    r = _get(client, auth, family, p)
    assert (r.status_code, r.json()) == (403, {"detail": "khong_co_quyen"})
    assert patient_with_setup["custom_allergy"] not in r.text
    assert make.access_logs(p)[before:] == [
        _log(family, "family", "allowed"),
        _log(family, "khong_co_quyen", "denied", "khong_co_quyen"),
    ]


def test_pending_deletion_denied__TC_INT_HS_02(client, db, make, auth, patient_with_setup):
    p = patient_with_setup["id"]
    family = make.family_of(p)
    before = len(make.access_logs(p))
    db.execute(
        text("INSERT INTO data_deletion_requests (user_id, status, requested_at, "
             "scheduled_deletion_at) "
             "VALUES (:u, 'cho_duyet', now(), now() + interval '720 hours')"),
        {"u": p},
    )
    r_self = _get(client, auth, p, p)
    assert (r_self.status_code, r_self.json()) == (403, {"detail": "account_pending_deletion"})
    r_fam = _get(client, auth, family, p)
    assert (r_fam.status_code, r_fam.json()) == (403, {"detail": "khong_co_quyen"})
    assert make.access_logs(p)[before:] == [
        _log(p, "patient", "denied", "account_pending_deletion"),
        _log(family, "family", "denied", "khong_co_quyen"),
    ]


def test_unknown_patient_403_no_log__TC_INT_HS_02(client, make, auth):
    caller = make.user()
    unknown = uuid4()
    r = _get(client, auth, caller, unknown)
    assert (r.status_code, r.json()) == (403, {"detail": "khong_co_quyen"})
    assert make.access_logs(unknown) == []


def test_unauthenticated_401_and_query_params_422__TC_INT_HS_02(
    client, make, auth, patient_with_setup
):
    p = patient_with_setup["id"]
    assert client.get(f"/patients/{p}/health-setup").status_code == 401
    family = make.family_of(p)
    assert _get(client, auth, family, p, extra="1").status_code == 422


def test_fail_closed_on_log_and_commit_failure__TC_INT_HS_02(
    make, auth, patient_with_setup, monkeypatch
):
    from unittest.mock import patch

    from fastapi.testclient import TestClient
    from sqlalchemy.engine.base import RootTransaction

    from drugtime.main import create_app
    from drugtime.modules.access.adapters.outbound.sql_access_log import SqlAccessLog

    p = patient_with_setup["id"]
    family = make.family_of(p)
    before = len(make.access_logs(p))
    client = TestClient(create_app(), raise_server_exceptions=False)

    def broken(*_args, **_kwargs):
        raise RuntimeError("audit down")

    with monkeypatch.context() as mp:
        mp.setattr(SqlAccessLog, "append_allowed", broken)
        r = _get(client, auth, family, p)
    assert r.status_code == 500
    assert patient_with_setup["custom_allergy"] not in r.text
    assert len(make.access_logs(p)) == before

    def failing_commit(self):
        raise RuntimeError("commit down")

    with patch.object(RootTransaction, "commit", failing_commit):
        r2 = _get(client, auth, family, p)
    assert r2.status_code == 500
    assert patient_with_setup["custom_allergy"] not in r2.text
    assert len(make.access_logs(p)) == before
