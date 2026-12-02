"""Integration tests for GET /admin/access-logs against live PostgreSQL.

Tags: TC-AL-07, TC-AL-08, TC-AL-09, TC-AL-10, TC-AL-11, TC-AL-12, TC-AL-13,
      TC-AL-14, TC-AL-15, TC-AL-17.
"""

import time
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from drugtime.modules.access.adapters.inbound import http
from drugtime.modules.identity.application.sign_in import issue_app_session
from drugtime.modules.identity.domain.user import SessionType

PATH = "/admin/access-logs"
T0 = datetime(2039, 5, 1, 1, 0, tzinfo=UTC)


def _insert_log(
    db,
    *,
    actor_id,
    actor_role,
    patient_id,
    data_scope="danh_sach_thuoc",
    result="allowed",
    rejection_reason=None,
    accessed_at=T0,
):
    return db.execute(
        text(
            "INSERT INTO access_logs "
            "(actor_user_id, actor_role, patient_user_id, data_scope, result, "
            "rejection_reason, accessed_at) "
            "VALUES (:a, CAST(:r AS access_actor_role), :p, CAST(:s AS access_data_scope), "
            "CAST(:res AS access_result), :reason, :at) RETURNING id"
        ),
        {
            "a": actor_id,
            "r": actor_role,
            "p": patient_id,
            "s": data_scope,
            "res": result,
            "reason": rejection_reason,
            "at": accessed_at,
        },
    ).scalar_one()


def _get_page(client, headers, **params):
    response = client.get(PATH, headers=headers, params=params)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert set(body) == {"items", "total"}
    return body


def test_auth_and_fresh_admin_rbac__TC_AL_07_TC_AL_08(client, db, make, auth, admin_auth):
    admin_id, admin_headers = admin_auth
    patient = make.user()

    expired = issue_app_session(
        admin_id, SessionType.ADMIN_WEB, datetime.now(UTC) - timedelta(hours=1)
    ).token
    for headers in (
        {},
        {"Authorization": "Bearer invalid"},
        {"Authorization": f"Bearer {expired}"},
    ):
        resp = client.get(PATH, headers=headers)
        assert resp.status_code == 401
        assert resp.headers["cache-control"] == "no-store"

    non_admin = client.get(PATH, headers=auth(patient))
    assert (non_admin.status_code, non_admin.json()) == (403, {"detail": "admin_only"})
    assert non_admin.headers["cache-control"] == "no-store"

    assert client.get(PATH, headers=admin_headers).status_code == 200

    db.execute(text("UPDATE users SET system_role = 'user' WHERE id = :id"), {"id": admin_id})
    revoked = client.get(PATH, headers=admin_headers)
    assert (revoked.status_code, revoked.json()) == (403, {"detail": "admin_only"})
    assert revoked.headers["cache-control"] == "no-store"


def test_ordering_timezone_and_erased_names__TC_AL_09(client, db, make, admin_auth):
    _, headers = admin_auth
    p1 = make.user()
    p2 = make.user()
    f1 = make.user()
    db.execute(text("UPDATE users SET full_name = 'Bệnh nhân An' WHERE id = :id"), {"id": p1})
    db.execute(text("UPDATE users SET full_name = 'Người thân Bình' WHERE id = :id"), {"id": f1})
    db.execute(
        text(
            "UPDATE users SET erased_at = now(), full_name = NULL, date_of_birth = NULL, "
            "gender = NULL, email = NULL, phone_number = NULL WHERE id = :id"
        ),
        {"id": p2},
    )

    id1 = _insert_log(
        db,
        actor_id=f1,
        actor_role="family",
        patient_id=p1,
        data_scope="danh_sach_thuoc",
        result="allowed",
        accessed_at=T0,
    )
    id2 = _insert_log(
        db,
        actor_id=f1,
        actor_role="khong_co_quyen",
        patient_id=p2,
        data_scope="ho_so_suc_khoe",
        result="denied",
        rejection_reason="khong_co_quyen",
        accessed_at=T0,
    )
    id3 = _insert_log(
        db,
        actor_id=p1,
        actor_role="patient",
        patient_id=p1,
        data_scope="ho_so_suc_khoe",
        result="allowed",
        accessed_at=T0 + timedelta(seconds=1),
    )

    page = _get_page(client, headers, actor_id=str(f1))
    assert page["total"] == 2
    assert [item["id"] for item in page["items"]] == [id2, id1]
    assert page["items"][0]["patient_name"] is None
    assert page["items"][0]["actor_name"] == "Người thân Bình"
    assert page["items"][0]["accessed_at"].endswith("+07:00")
    assert page["items"][1]["patient_name"] == "Bệnh nhân An"

    all_p1 = _get_page(client, headers, patient_id=str(p1))
    assert [item["id"] for item in all_p1["items"]] == [id3, id1]
    assert all_p1["items"][0]["accessed_at"] == "2039-05-01T08:00:01+07:00"


def test_filters_and_date_range_and_pagination__TC_AL_10_TC_AL_11_TC_AL_12(
    client, db, make, admin_auth
):
    _, headers = admin_auth
    p = make.user()
    f = make.user()
    admin_actor = make.user(admin=True)
    max_existing = db.execute(
        text("SELECT COALESCE(max(accessed_at), :t0) FROM access_logs"), {"t0": T0}
    ).scalar_one()
    t_base = max(max_existing, T0) + timedelta(days=1)

    id_early = _insert_log(
        db,
        actor_id=f,
        actor_role="family",
        patient_id=p,
        data_scope="danh_sach_thuoc",
        result="allowed",
        accessed_at=t_base,
    )
    id_mid = _insert_log(
        db,
        actor_id=admin_actor,
        actor_role="admin",
        patient_id=p,
        data_scope="lich_su_tuan_thu",
        result="denied",
        rejection_reason="khong_co_quyen",
        accessed_at=t_base + timedelta(hours=1),
    )
    id_late = _insert_log(
        db,
        actor_id=f,
        actor_role="khong_co_quyen",
        patient_id=p,
        data_scope="goi_y_bua_an",
        result="denied",
        rejection_reason="khong_co_quyen",
        accessed_at=t_base + timedelta(hours=2),
    )

    # Unfiltered default GET /admin/access-logs returns newest rows first (limit=20, skip=0).
    unfiltered = _get_page(client, headers)
    assert unfiltered["total"] >= 3
    assert 1 <= len(unfiltered["items"]) <= 20
    unfiltered_ids = [i["id"] for i in unfiltered["items"]]
    assert [id_late, id_mid, id_early] == [
        i for i in unfiltered_ids if i in {id_late, id_mid, id_early}
    ]

    # Single-filter checks (TC-AL-10).
    by_patient = _get_page(client, headers, patient_id=str(p))
    assert by_patient["total"] == 3
    assert [i["id"] for i in by_patient["items"]] == [id_late, id_mid, id_early]

    by_actor = _get_page(client, headers, actor_id=str(admin_actor))
    assert by_actor["total"] == 1
    assert [i["id"] for i in by_actor["items"]] == [id_mid]

    expected_admin_total = db.execute(
        text("SELECT count(*) FROM access_logs WHERE actor_role = 'admin'")
    ).scalar_one()
    by_role_only = _get_page(client, headers, actor_role="admin", limit=100)
    assert by_role_only["total"] == expected_admin_total
    assert all(i["actor_role"] == "admin" for i in by_role_only["items"])
    assert id_mid in [i["id"] for i in by_role_only["items"]]

    expected_meal_total = db.execute(
        text("SELECT count(*) FROM access_logs WHERE data_scope = 'goi_y_bua_an'")
    ).scalar_one()
    by_scope_only = _get_page(client, headers, data_scope="goi_y_bua_an", limit=100)
    assert by_scope_only["total"] == expected_meal_total
    assert all(i["data_scope"] == "goi_y_bua_an" for i in by_scope_only["items"])
    assert id_late in [i["id"] for i in by_scope_only["items"]]

    expected_denied_total = db.execute(
        text("SELECT count(*) FROM access_logs WHERE result = 'denied'")
    ).scalar_one()
    by_result_only = _get_page(client, headers, result="denied", limit=100)
    assert by_result_only["total"] == expected_denied_total
    assert all(i["result"] == "denied" for i in by_result_only["items"])

    # Combined filters & single-bound + range date filters (TC-AL-10, TC-AL-11).
    by_role_scope = _get_page(
        client,
        headers,
        patient_id=str(p),
        actor_role="admin",
        data_scope="lich_su_tuan_thu",
    )
    assert [i["id"] for i in by_role_scope["items"]] == [id_mid]

    from_only_t = t_base + timedelta(minutes=30)
    by_from_only = _get_page(client, headers, **{"from": from_only_t.isoformat()})
    from_only_ids = [i["id"] for i in by_from_only["items"]]
    assert id_late in from_only_ids and id_mid in from_only_ids and id_early not in from_only_ids
    assert all(
        datetime.fromisoformat(i["accessed_at"]) >= from_only_t for i in by_from_only["items"]
    )

    to_only_t = t_base + timedelta(minutes=30)
    by_to_only = _get_page(client, headers, limit=100, **{"to": to_only_t.isoformat()})
    assert all(datetime.fromisoformat(i["accessed_at"]) <= to_only_t for i in by_to_only["items"])
    by_to_with_patient = _get_page(
        client, headers, patient_id=str(p), **{"to": to_only_t.isoformat()}
    )
    assert [i["id"] for i in by_to_with_patient["items"]] == [id_early]

    by_range = _get_page(
        client,
        headers,
        patient_id=str(p),
        **{
            "from": (t_base + timedelta(minutes=30)).isoformat(),
            "to": (t_base + timedelta(hours=2)).isoformat(),
        },
    )
    assert [i["id"] for i in by_range["items"]] == [id_late, id_mid]

    p1 = _get_page(client, headers, patient_id=str(p), skip=0, limit=1)
    p2 = _get_page(client, headers, patient_id=str(p), skip=1, limit=1)
    p3 = _get_page(client, headers, patient_id=str(p), skip=2, limit=1)
    p_end = _get_page(client, headers, patient_id=str(p), skip=3, limit=1)
    p_huge = _get_page(client, headers, patient_id=str(p), skip=2**70, limit=100)
    assert [p1["items"][0]["id"], p2["items"][0]["id"], p3["items"][0]["id"]] == [
        id_late,
        id_mid,
        id_early,
    ]
    assert p_end == {"items": [], "total": 3}
    assert p_huge == {"items": [], "total": 3}


@pytest.mark.parametrize(
    "query",
    [
        "?skip=-1",
        "?skip=abc",
        "?limit=0",
        "?limit=101",
        "?patient_id=bad",
        "?actor_id=bad",
        "?actor_role=superuser",
        "?data_scope=bad_scope",
        "?result=unknown",
        "?skip=0&skip=0",
        "?unknown=1",
        "?from=2026-11-30T10:00:00%2B07:00&to=2026-11-30T09:00:00%2B07:00",
    ],
)
def test_invalid_query_and_body_rejected__TC_AL_13(client, admin_auth, query):
    _, headers = admin_auth
    resp = client.get(PATH + query, headers=headers)
    assert resp.status_code == 422
    assert resp.headers["cache-control"] == "no-store"

    body_resp = client.request("GET", PATH, headers=headers, json={})
    assert body_resp.status_code == 422
    assert body_resp.headers["cache-control"] == "no-store"


def _raise_db_error(*_args, **_kwargs):
    raise SQLAlchemyError("injected")


def test_db_failure_returns_503_no_store_and_read_only__TC_AL_14_TC_AL_15(
    client, db, make, admin_auth, monkeypatch
):
    _, headers = admin_auth
    p = make.user()
    _insert_log(db, actor_id=p, actor_role="patient", patient_id=p, data_scope="ho_so_suc_khoe")

    before_count = db.execute(text("SELECT count(*) FROM access_logs")).scalar_one()
    first = _get_page(client, headers, patient_id=str(p))
    second = _get_page(client, headers, patient_id=str(p))
    assert first == second
    assert db.execute(text("SELECT count(*) FROM access_logs")).scalar_one() == before_count

    for target, attr in (
        (http, "unit_of_work"),
        (http.identity, "current_user"),
    ):
        with monkeypatch.context() as mp:
            mp.setattr(target, attr, _raise_db_error)
            resp = client.get(PATH, headers=headers)
            assert (resp.status_code, resp.json()) == (503, {"detail": "service_unavailable"})
            assert resp.headers["cache-control"] == "no-store"

    with patch.object(http.SqlAccessLogReader, "list_logs", side_effect=_raise_db_error):
        resp = client.get(PATH, headers=headers)
        assert (resp.status_code, resp.json()) == (503, {"detail": "service_unavailable"})
        assert resp.headers["cache-control"] == "no-store"


def test_qa09_sla_operation_and_log_visibility__TC_AL_17(client, make, auth, admin_auth):
    _, admin_headers = admin_auth
    patient = make.user()
    family = make.family_of(patient)

    t_start = time.monotonic()
    r = client.get(f"/patients/{patient}/health-setup", headers=auth(family))
    op_elapsed = time.monotonic() - t_start
    assert r.status_code == 200
    assert op_elapsed <= 2.0, f"FM read took {op_elapsed:.2f}s > 2s"

    page = _get_page(client, admin_headers, patient_id=str(patient), actor_id=str(family))
    vis_elapsed = time.monotonic() - t_start
    assert page["total"] == 1
    assert page["items"][0]["data_scope"] == "ho_so_suc_khoe"
    assert page["items"][0]["result"] == "allowed"
    assert vis_elapsed <= 5.0, f"Log visibility took {vis_elapsed:.2f}s > 5s"
    assert uuid4() != patient
