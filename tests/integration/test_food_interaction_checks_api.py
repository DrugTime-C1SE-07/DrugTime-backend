"""Integration test POST /patients/{patient_id}/food-interaction-checks (Task 4.06: AC1–AC7).

Kiểm tra trên Postgres thật (Supabase local) với đủ ma trận cross-patient PEP + access_logs
theo wf-health-endpoint và kịch bản chất lượng dự án.
"""

import json
import logging
from uuid import uuid4

import pytest
from sqlalchemy import text

RULES = "/admin/drug-food-interactions"
SCOPE = "canh_bao_tuong_tac"
DISCLAIMER = (
    "Thông tin chỉ mang tính tham khảo. Hãy hỏi bác sĩ hoặc dược sĩ trước khi "
    "thay đổi việc dùng thuốc hay ăn uống."
)
RESPONSE_KEYS = {"patient_id", "as_of", "status", "medications", "disclaimer"}
MED_KEYS = {"medication", "status", "ingredients", "warnings"}
WARNING_KEYS = {
    "rule_id",
    "version_id",
    "ingredient",
    "food_to_avoid",
    "severity_level",
    "reason",
    "source",
}


def _log(actor, role, result, reason=None):
    return {
        "actor_user_id": actor,
        "actor_role": role,
        "data_scope": SCOPE,
        "result": result,
        "rejection_reason": reason,
    }


def _rule(client, admin_h, ingredient_id, food, severity, reason="Lý do", source="Dược thư"):
    r = client.post(
        RULES,
        json={
            "ingredient_id": ingredient_id,
            "food_to_avoid": food,
            "severity_level": severity,
            "reason": reason,
            "source": source,
        },
        headers=admin_h,
    )
    assert r.status_code == 201, r.text
    return r.json()


def _check(client, auth, caller, patient, body):
    return client.post(
        f"/patients/{patient}/food-interaction-checks",
        json=body,
        headers=auth(caller),
    )


def _ok(r):
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "no-store"
    body = r.json()
    assert set(body) == RESPONSE_KEYS
    assert body["disclaimer"] == DISCLAIMER
    assert body["as_of"].endswith("+07:00")
    return body


def test_patient_self_check_candidate_found_logged(client, make, auth, admin_auth):
    """AC1 + wf-health-endpoint: patient tự kiểm tra thuốc ứng viên có quy tắc mức 4."""
    _, admin_h = admin_auth
    p = make.user()
    ing = make.ingredient(name=f"Metronidazol-{uuid4().hex[:6]}")
    r_low = _rule(client, admin_h, ing, "Cà phê", 2, "Kích ứng nhẹ", "DTQG")
    r_high = _rule(client, admin_h, ing, "Rượu", 4, "Phản ứng disulfiram", "DTQG")
    med_id = make.medication_with([ing])

    body = _ok(_check(client, auth, p, p, {"candidate_medication_id": med_id}))
    assert body["patient_id"] == str(p)
    assert body["status"] == "co_tuong_tac"
    [m] = body["medications"]
    assert set(m) == MED_KEYS
    assert m["medication"]["id"] == med_id
    assert m["status"] == "co_tuong_tac"
    assert m["ingredients"] == [{"id": ing, "standard_name": r_high["ingredient"]["standard_name"]}]
    assert [w["severity_level"] for w in m["warnings"]] == [4, 2]
    assert [w["rule_id"] for w in m["warnings"]] == [r_high["id"], r_low["id"]]
    for w in m["warnings"]:
        assert set(w) == WARNING_KEYS
    assert make.access_logs(p) == [_log(p, "patient", "allowed")]


def test_patient_self_check_none_found_insufficient_and_dedup(
    client, make, auth, admin_auth, scheduled_body
):
    """AC2 + AC3: đủ 3 trạng thái, hợp nhất không trùng lặp, và {} đọc thuốc đang dùng."""
    _, admin_h = admin_auth
    p = make.user()
    ing_warn = make.ingredient()
    ing_safe = make.ingredient()
    _rule(client, admin_h, ing_warn, "Rượu", 4)

    med_warn = make.medication_with([ing_warn])
    med_safe = make.medication_with([ing_safe])
    med_insuff = make.catalog_medication(with_ingredient=False)

    # AC2: có hoạt chất nhưng không có quy tắc hiệu lực -> da_kiem_tra_khong_thay
    body_none = _ok(_check(client, auth, p, p, {"candidate_medication_id": med_safe}))
    assert body_none["status"] == "da_kiem_tra_khong_thay"
    assert body_none["medications"][0]["warnings"] == []

    # AC3: thuốc không có hoạt chất -> khong_du_du_lieu
    body_insuff = _ok(_check(client, auth, p, p, {"candidate_medication_id": med_insuff}))
    assert body_insuff["status"] == "khong_du_du_lieu"
    assert body_insuff["medications"][0]["ingredients"] == []

    # Hợp nhất candidate_medication_id + medication_ids không trùng lặp, giữ thứ tự
    body_combo = _ok(
        _check(
            client,
            auth,
            p,
            p,
            {"candidate_medication_id": med_safe, "medication_ids": [med_warn, med_safe]},
        )
    )
    assert [m["medication"]["id"] for m in body_combo["medications"]] == [med_safe, med_warn]
    assert body_combo["status"] == "co_tuong_tac"

    # AC3: {} khi patient chưa có thuốc đang dùng -> khong_du_du_lieu
    body_empty = _ok(_check(client, auth, p, p, {}))
    assert (body_empty["status"], body_empty["medications"]) == ("khong_du_du_lieu", [])

    # {} sau khi đã thêm thuốc -> tự đọc user_medications đang dùng
    r_add = client.post("/medications", json=scheduled_body(med_warn), headers=auth(p))
    assert r_add.status_code == 201, r_add.text
    body_active = _ok(_check(client, auth, p, p, {}))
    assert [m["medication"]["id"] for m in body_active["medications"]] == [med_warn]
    assert body_active["status"] == "co_tuong_tac"


def test_patient_self_consent_revoked_403_denied(client, make, auth):
    """AC5 + AC6: patient rút health_data -> 403 consent_revoked + access_logs denied."""
    p = make.user()
    med_id = make.catalog_medication()
    assert _check(client, auth, p, p, {"candidate_medication_id": med_id}).status_code == 200
    make.revoke_consent(p, "health_data")
    r = _check(client, auth, p, p, {"candidate_medication_id": med_id})
    assert r.status_code == 403 and r.json() == {"detail": "consent_revoked"}
    assert "medications" not in r.text and "disclaimer" not in r.text
    assert make.access_logs(p) == [
        _log(p, "patient", "allowed"),
        _log(p, "patient", "denied", "consent_revoked"),
    ]


def test_caregiver_active_with_consents_200_allowed(client, make, auth, admin_auth):
    """AC5 + wf-health-endpoint: người thân hợp lệ -> 200 + allowed."""
    _, admin_h = admin_auth
    p = make.user()
    family = make.family_of(p)
    ing = make.ingredient()
    _rule(client, admin_h, ing, "Bưởi chùm", 3)
    med_id = make.medication_with([ing])

    body_p = _ok(_check(client, auth, p, p, {"candidate_medication_id": med_id}))
    body_f = _ok(_check(client, auth, family, p, {"candidate_medication_id": med_id}))
    assert {k: v for k, v in body_f.items() if k != "as_of"} == {
        k: v for k, v in body_p.items() if k != "as_of"
    }
    assert make.access_logs(p) == [
        _log(p, "patient", "allowed"),
        _log(family, "family", "allowed"),
    ]


def test_caregiver_no_link_403_denied(client, make, auth, admin_auth):
    """AC5 + QA cross-patient: người lạ không có liên kết -> 403 + denied, không lộ dữ liệu."""
    _, admin_h = admin_auth
    p = make.user()
    stranger = make.user()
    ing = make.ingredient()
    secret_food = f"Thực phẩm kín {uuid4().hex[:6]}"
    _rule(client, admin_h, ing, secret_food, 4)
    med_id = make.medication_with([ing])

    r = _check(client, auth, stranger, p, {"candidate_medication_id": med_id})
    assert r.status_code == 403 and r.json() == {"detail": "khong_co_quyen"}
    assert secret_food not in r.text and "medications" not in r.text
    assert make.access_logs(p) == [_log(stranger, "khong_co_quyen", "denied", "khong_co_quyen")]


@pytest.mark.parametrize("missing", ["family_sharing", "health_data"])
def test_caregiver_missing_family_sharing_403_denied(client, make, auth, missing):
    """AC5 + wf-health-endpoint: người thân có liên kết nhưng thiếu consent -> 403 + denied."""
    p = make.user(consents=() if missing == "health_data" else ("health_data",))
    family = make.user()
    make.link(p, family)
    med_id = make.catalog_medication()

    r = _check(client, auth, family, p, {"candidate_medication_id": med_id})
    assert r.status_code == 403 and r.json() == {"detail": "khong_co_quyen"}
    assert [(x["result"], x["rejection_reason"]) for x in make.access_logs(p)] == [
        ("denied", "khong_co_quyen")
    ]


def test_caregiver_sharing_disabled_403_denied(client, make, auth):
    """AC5 + wf-health-endpoint: patient tắt công tắc chia sẻ -> 403 + denied."""
    p = make.user()
    family = make.family_of(p, sharing=False)
    med_id = make.catalog_medication()

    r = _check(client, auth, family, p, {"candidate_medication_id": med_id})
    assert r.status_code == 403 and r.json() == {"detail": "khong_co_quyen"}
    assert [(x["result"], x["rejection_reason"]) for x in make.access_logs(p)] == [
        ("denied", "khong_co_quyen")
    ]


@pytest.mark.parametrize("revoke", ["sharing_off", "unlink", "family_sharing", "health_data"])
def test_caregiver_revoked_consent_or_unlinked_immediate_403(client, db, make, auth, revoke):
    """AC6 + QA rút quyền: 200 -> rút quyền/hủy liên kết -> request kế tiếp ngay lập tức 403."""
    p = make.user()
    family = make.family_of(p)
    med_id = make.catalog_medication()
    assert _check(client, auth, family, p, {"candidate_medication_id": med_id}).status_code == 200

    if revoke in ("family_sharing", "health_data"):
        make.revoke_consent(p, revoke)
    else:
        clause = (
            "sharing_enabled = false"
            if revoke == "sharing_off"
            else "status = 'revoked', revoked_at = now()"
        )
        db.execute(
            text(
                f"UPDATE caregiver_links SET {clause} "
                "WHERE patient_user_id = :p AND family_user_id = :f"
            ),
            {"p": p, "f": family},
        )

    r = _check(client, auth, family, p, {"candidate_medication_id": med_id})
    assert r.status_code == 403 and r.json() == {"detail": "khong_co_quyen"}
    assert [(x["actor_user_id"], x["result"]) for x in make.access_logs(p)] == [
        (family, "allowed"),
        (family, "denied"),
    ]


def test_tampered_patient_id_403_denied(client, make, auth):
    """AC5 + wf-health-endpoint: người thân hợp lệ tráo patient_id sang patient khác -> 403."""
    p = make.user()
    other = make.user()
    family = make.family_of(p)
    med_id = make.catalog_medication()

    r = _check(client, auth, family, other, {"candidate_medication_id": med_id})
    assert r.status_code == 403 and r.json() == {"detail": "khong_co_quyen"}
    assert make.access_logs(other) == [_log(family, "khong_co_quyen", "denied", "khong_co_quyen")]
    assert make.access_logs(p) == []


def test_admin_caller_403_denied(client, make, auth):
    """AC5 + QD-32: Admin bị từ chối 403 + dòng denied."""
    p = make.user()
    admin = make.user(admin=True)
    med_id = make.catalog_medication()

    r = _check(client, auth, admin, p, {"candidate_medication_id": med_id})
    assert r.status_code == 403 and r.json() == {"detail": "khong_co_quyen"}
    assert make.access_logs(p) == [_log(admin, "admin", "denied", "khong_co_quyen")]


def test_unknown_catalog_id_422_still_audits_self_and_blocks_unauthorized_403(client, make, auth):
    """AC4 + AC5: chính chủ gửi ID danh mục không tồn tại -> 422 + allowed; người lạ -> 403."""
    p = make.user()
    stranger = make.user()

    r_stranger = _check(client, auth, stranger, p, {"candidate_medication_id": 2_000_000_000})
    assert r_stranger.status_code == 403 and r_stranger.json() == {"detail": "khong_co_quyen"}

    r_self = _check(client, auth, p, p, {"candidate_medication_id": 2_000_000_000})
    assert r_self.status_code == 422 and r_self.json() == {"detail": "catalog_medication_not_found"}

    assert make.access_logs(p) == [
        _log(stranger, "khong_co_quyen", "denied", "khong_co_quyen"),
        _log(p, "patient", "allowed"),
    ]


def test_unauthenticated_401(client, make):
    """AC7: thiếu hoặc sai token -> 401."""
    p = make.user()
    path = f"/patients/{p}/food-interaction-checks"
    assert client.post(path, json={"candidate_medication_id": 1}).status_code == 401
    assert (
        client.post(
            path,
            json={"candidate_medication_id": 1},
            headers={"Authorization": "Bearer invalid"},
        ).status_code
        == 401
    )


@pytest.mark.parametrize("mode", ["append_fails", "commit_fails"])
def test_access_log_failure_is_fail_closed(make, auth, monkeypatch, mode):
    """AC7 + wf-health-endpoint: lỗi ghi access_logs hoặc lỗi commit -> 500, không lộ dữ liệu."""
    from unittest.mock import patch

    from fastapi.testclient import TestClient
    from sqlalchemy.engine.base import RootTransaction

    from drugtime.main import create_app
    from drugtime.modules.access.adapters.outbound.sql_access_log import SqlAccessLog

    p = make.user()
    med_id = make.catalog_medication(name=f"Thuốc kín {uuid4().hex[:6]}")
    failing_client = TestClient(create_app(), raise_server_exceptions=False)

    if mode == "append_fails":
        def broken(*_args, **_kwargs):
            raise RuntimeError("access_logs unavailable")

        monkeypatch.setattr(SqlAccessLog, "append_allowed", broken)
        r = failing_client.post(
            f"/patients/{p}/food-interaction-checks",
            json={"candidate_medication_id": med_id},
            headers=auth(p),
        )
    else:
        def failing_commit(self):
            raise RuntimeError("simulated commit failure")

        with patch.object(RootTransaction, "commit", failing_commit):
            r = failing_client.post(
                f"/patients/{p}/food-interaction-checks",
                json={"candidate_medication_id": med_id},
                headers=auth(p),
            )

    assert r.status_code == 500
    assert "medications" not in r.text and "disclaimer" not in r.text
    assert make.access_logs(p) == []


def test_no_health_data_in_application_logs(client, make, auth, admin_auth, caplog):
    """wf-health-endpoint: log ứng dụng không chứa tên thuốc hay thực phẩm."""
    _, admin_h = admin_auth
    p = make.user()
    ing = make.ingredient()
    food = f"Thực phẩm nhạy cảm {uuid4().hex[:6]}"
    med_name = f"Thuốc nhạy cảm {uuid4().hex[:6]}"
    _rule(client, admin_h, ing, food, 4)
    med_id = make.medication_with([ing])
    make.db.execute(
        text("UPDATE medications SET name = :n WHERE id = :id"), {"n": med_name, "id": med_id}
    )

    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        body = _ok(_check(client, auth, p, p, {"candidate_medication_id": med_id}))
    assert body["medications"][0]["medication"]["name"] == med_name
    assert food not in caplog.text and med_name not in caplog.text
    assert json.dumps(body, ensure_ascii=False)
