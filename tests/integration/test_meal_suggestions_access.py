"""Phân quyền POST /patients/{patient_id}/meal-suggestions (task 4.26 + 6.14 + 6.16).

Bộ cross-patient của wf-health-endpoint: mỗi ca kiểm response, access_logs, DB meal_suggestions
và số lần gọi LLM. Chính chủ có consent ai_meal được lưu & refresh; người thân có active link +
sharing_enabled + family_sharing + ai_meal được gọi stateless (không ghi DB, không tốn quota).
"""

from uuid import uuid4

import pytest
from sqlalchemy import text
from test_meal_suggestions_api import (
    BODY,
    DISCLAIMER,
    create_patient,
    disable_real_llm,
    install_fake_llm,
    log,
    meal,
    meal_rows,
    output,
    suggest,
)

from drugtime.shared.config import get_settings


@pytest.fixture(autouse=True)
def _no_real_llm(monkeypatch):
    """Không phụ thuộc .env máy dev; không bao giờ gọi Anthropic thật."""
    disable_real_llm(monkeypatch)
    yield
    get_settings.cache_clear()


@pytest.fixture
def llm(client):
    return install_fake_llm(client)


@pytest.fixture
def patient(client, db, make, auth, admin_auth, scheduled_body):
    return create_patient(client, db, make, auth, admin_auth, scheduled_body)


def _make_family_with_ai_meal(make, patient_id, *, sharing=True, family_sharing=True,
                              ai_meal=True, link_status="active"):
    if ai_meal:
        # create_patient đã cấp ai_meal; đảm bảo có cho patient tạo tay.
        pass
    if family_sharing:
        make.consent(patient_id, "family_sharing")
    family = make.user(consents=("health_data", "ai_meal"))
    make.link(patient_id, family, sharing=sharing, status=link_status)
    return family


def test_self_allowed_logged(client, db, make, auth, llm, patient):
    p = patient["id"]
    r = suggest(client, auth, p, p)
    assert r.status_code == 200, r.text
    assert make.access_logs(p) == [log(p, "patient", "allowed")]
    assert len(llm.prompts) == 1 and len(meal_rows(db, p)) == 1


def test_family_allowed_stateless_and_patient_quota_untouched__TC_INT_MEAL_01(
    client, db, make, auth, llm, patient
):
    p = patient["id"]
    family = _make_family_with_ai_meal(make, p)
    r = suggest(client, auth, family, p)
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "no-store"
    data = r.json()
    assert data["suggestion_id"] == 0
    assert data["refreshes_remaining"] == 0
    assert data["disclaimer"] == DISCLAIMER
    assert data["created_at"].endswith("+07:00")
    assert data["suggestions"]
    assert make.access_logs(p) == [log(family, "family", "allowed")]
    assert len(llm.prompts) == 1
    # Stateless: không ghi meal_suggestions, không ảnh hưởng lượt refresh của chính chủ.
    assert meal_rows(db, p) == []
    assert meal_rows(db, family) == []

    p1 = suggest(client, auth, p, p)
    assert p1.status_code == 200 and p1.json()["refreshes_remaining"] == 2
    llm.raw = output(meal("Cơm cá hấp"), meal("Miến gà"))
    p2 = suggest(
        client, auth, p, p, body={**BODY, "previous_suggestion_id": p1.json()["suggestion_id"]}
    )
    assert p2.status_code == 200 and p2.json()["refreshes_remaining"] == 1


def test_family_refresh_rejected_422_without_db_probe_or_llm__TC_INT_MEAL_02(
    client, db, make, auth, llm, patient
):
    p = patient["id"]
    first = suggest(client, auth, p, p)
    assert first.status_code == 200, first.text
    previous_id = first.json()["suggestion_id"]
    family = _make_family_with_ai_meal(make, p)

    r = suggest(client, auth, family, p, body={**BODY, "previous_suggestion_id": previous_id})
    assert (r.status_code, r.json()) == (422, {"detail": "previous_suggestion_not_found"})
    assert r.headers["cache-control"] == "no-store"
    assert make.access_logs(p)[-1] == log(family, "family", "allowed")
    assert len(llm.prompts) == 1 and len(meal_rows(db, p)) == 1


def _denied_caller(case, make, p):
    if case == "sharing_off":
        return _make_family_with_ai_meal(make, p, sharing=False), "khong_co_quyen"
    if case == "pending_link":
        return _make_family_with_ai_meal(make, p, link_status="pending"), "khong_co_quyen"
    if case == "rejected_link":
        return _make_family_with_ai_meal(make, p, link_status="rejected"), "khong_co_quyen"
    if case == "revoked_link":
        return _make_family_with_ai_meal(make, p, link_status="revoked"), "khong_co_quyen"
    if case == "missing_family_sharing":
        return _make_family_with_ai_meal(make, p, family_sharing=False), "khong_co_quyen"
    if case == "missing_ai_meal":
        make.revoke_consent(p, "ai_meal")
        return _make_family_with_ai_meal(make, p), "khong_co_quyen"
    if case == "family_without_link":
        return make.user(consents=("health_data", "ai_meal")), "khong_co_quyen"
    if case == "admin":
        return make.user(admin=True), "admin"
    if case == "other_patient":
        return make.user(consents=("health_data", "ai_meal")), "khong_co_quyen"
    raise AssertionError(case)


@pytest.mark.parametrize(
    "case",
    [
        "sharing_off",
        "pending_link",
        "rejected_link",
        "revoked_link",
        "missing_family_sharing",
        "missing_ai_meal",
        "family_without_link",
        "admin",
        "other_patient",
    ],
)
def test_cross_patient_denied__TC_INT_MEAL_03(client, db, make, auth, llm, patient, case):
    p = patient["id"]
    caller, role = _denied_caller(case, make, p)
    r = suggest(client, auth, caller, p)
    assert (r.status_code, r.json()) == (403, {"detail": "khong_co_quyen"})
    assert patient["condition"] not in r.text and patient["ingredient"] not in r.text
    assert make.access_logs(p) == [log(caller, role, "denied", "khong_co_quyen")]
    assert llm.prompts == [] and meal_rows(db, p) == []
    if case == "other_patient":
        assert make.access_logs(caller) == [] and meal_rows(db, caller) == []


def test_family_swaps_patient_id_denied__TC_INT_MEAL_03(
    client, db, make, auth, admin_auth, scheduled_body, llm, patient
):
    p1 = patient["id"]
    p2 = create_patient(client, db, make, auth, admin_auth, scheduled_body)["id"]
    family = _make_family_with_ai_meal(make, p1)
    r = suggest(client, auth, family, p2)
    assert (r.status_code, r.json()) == (403, {"detail": "khong_co_quyen"})
    assert make.access_logs(p2) == [log(family, "khong_co_quyen", "denied", "khong_co_quyen")]
    assert make.access_logs(p1) == []
    assert llm.prompts == [] and meal_rows(db, p2) == []


@pytest.mark.parametrize("revoke", ["sharing_off", "unlink", "family_sharing", "ai_meal"])
def test_family_denied_immediately_after_revocation__TC_INT_MEAL_04(
    client, db, make, auth, llm, patient, revoke
):
    p = patient["id"]
    family = _make_family_with_ai_meal(make, p)
    assert suggest(client, auth, family, p).status_code == 200

    if revoke in ("family_sharing", "ai_meal"):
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

    r = suggest(client, auth, family, p)
    assert (r.status_code, r.json()) == (403, {"detail": "khong_co_quyen"})
    assert patient["condition"] not in r.text and patient["ingredient"] not in r.text
    assert make.access_logs(p) == [
        log(family, "family", "allowed"),
        log(family, "khong_co_quyen", "denied", "khong_co_quyen"),
    ]
    assert len(llm.prompts) == 1 and meal_rows(db, p) == []


def test_cross_patient_refresh_denied_before_previous_lookup__5_11_AC17(
    client, db, make, auth, llm, patient
):
    p = patient["id"]
    previous_id = suggest(client, auth, p, p).json()["suggestion_id"]
    for case in ("sharing_off", "admin", "other_patient"):
        caller, role = _denied_caller(case, make, p)
        r = suggest(client, auth, caller, p, body={**BODY, "previous_suggestion_id": previous_id})
        assert (r.status_code, r.json()) == (403, {"detail": "khong_co_quyen"})
        assert make.access_logs(p)[-1] == log(caller, role, "denied", "khong_co_quyen")
    assert len(llm.prompts) == 1 and len(meal_rows(db, p)) == 1


def test_refresh_after_consent_revoked_denied__5_11_AC17(client, db, make, auth, llm, patient):
    p = patient["id"]
    previous_id = suggest(client, auth, p, p).json()["suggestion_id"]
    make.revoke_consent(p, "ai_meal")
    r = suggest(client, auth, p, p, body={**BODY, "previous_suggestion_id": previous_id})
    assert (r.status_code, r.json()) == (403, {"detail": "consent_revoked"})
    assert len(llm.prompts) == 1 and len(meal_rows(db, p)) == 1


def test_unknown_patient_403_no_log(client, make, auth, llm):
    caller = make.user(consents=("health_data", "ai_meal"))
    unknown = uuid4()
    r = suggest(client, auth, caller, unknown)
    assert (r.status_code, r.json()) == (403, {"detail": "khong_co_quyen"})
    assert make.access_logs(unknown) == [] and llm.prompts == []


def test_no_ai_meal_consent__AC15(client, db, make, auth, llm):
    p = make.user(consents=("health_data",))
    r = suggest(client, auth, p, p)
    assert (r.status_code, r.json()) == (403, {"detail": "consent_revoked"})
    assert make.access_logs(p) == [log(p, "patient", "denied", "consent_revoked")]
    assert llm.prompts == [] and meal_rows(db, p) == []


def test_revoke_consent_effective_next_request__AC15(client, db, make, auth, llm, patient):
    p = patient["id"]
    assert suggest(client, auth, p, p).status_code == 200
    make.revoke_consent(p, "ai_meal")
    r = suggest(client, auth, p, p)
    assert (r.status_code, r.json()) == (403, {"detail": "consent_revoked"})
    assert make.access_logs(p) == [
        log(p, "patient", "allowed"),
        log(p, "patient", "denied", "consent_revoked"),
    ]
    assert len(llm.prompts) == 1 and len(meal_rows(db, p)) == 1


def test_pending_deletion_denied_for_self_and_family__AC16_TC_INT_MEAL_03(
    client, db, make, auth, llm, patient
):
    p = patient["id"]
    family = _make_family_with_ai_meal(make, p)
    db.execute(
        text("INSERT INTO data_deletion_requests (user_id, status, requested_at, "
             "scheduled_deletion_at) "
             "VALUES (:u, 'cho_duyet', now(), now() + interval '720 hours')"),
        {"u": p},
    )
    r_self = suggest(client, auth, p, p)
    assert (r_self.status_code, r_self.json()) == (403, {"detail": "account_pending_deletion"})
    r_fam = suggest(client, auth, family, p)
    assert (r_fam.status_code, r_fam.json()) == (403, {"detail": "khong_co_quyen"})
    assert make.access_logs(p) == [
        log(p, "patient", "denied", "account_pending_deletion"),
        log(family, "family", "denied", "khong_co_quyen"),
    ]
    assert llm.prompts == [] and meal_rows(db, p) == []


def test_family_fail_closed_on_log_and_commit_failure__TC_INT_MEAL_05(
    db, make, auth, patient, monkeypatch
):
    from unittest.mock import patch

    from fastapi.testclient import TestClient
    from sqlalchemy.engine.base import RootTransaction
    from sqlalchemy.exc import OperationalError

    from drugtime.main import create_app
    from drugtime.modules.access.adapters.outbound.sql_access_log import SqlAccessLog

    p = patient["id"]
    family = _make_family_with_ai_meal(make, p)
    client = TestClient(create_app(), raise_server_exceptions=False)
    fake = install_fake_llm(client)

    def broken_log(*_args, **_kwargs):
        raise OperationalError("INSERT INTO access_logs", {}, Exception("audit down"))

    with monkeypatch.context() as mp:
        mp.setattr(SqlAccessLog, "append_allowed", broken_log)
        r = suggest(client, auth, family, p)
    assert (r.status_code, r.json()) == (503, {"detail": "service_unavailable"})
    assert r.headers["cache-control"] == "no-store"
    assert fake.prompts == [] and make.access_logs(p) == []

    def failing_commit(self):
        raise OperationalError("COMMIT", {}, Exception("simulated commit failure"))

    with patch.object(RootTransaction, "commit", failing_commit):
        r2 = suggest(client, auth, family, p)
    assert (r2.status_code, r2.json()) == (503, {"detail": "service_unavailable"})
    assert r2.headers["cache-control"] == "no-store"
    assert "Cơm" not in r2.text and patient["condition"] not in r2.text
    assert make.access_logs(p) == [] and meal_rows(db, p) == []
