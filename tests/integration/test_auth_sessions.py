"""Phiên mobile thu hồi được (adhoc-20261209-jwt-session-revocation): đăng nhập mở phiên, refresh
xoay vòng có cửa sổ chịu lỗi 30 giây, phát hiện dùng lại, đăng xuất một/mọi phiên, grant bảng.

Supabase Auth được thay bằng bản giả (chỉ trả user id) để không đụng giới hạn verify của GoTrue;
luồng OTP thật đã có ở `test_mobile_login.py`. Thời gian được giả lập bằng cách lùi mốc trong
`auth_sessions` qua kết nối quản trị, không `sleep`.
"""

import hashlib
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import jwt
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

REFRESH = "/auth/mobile/session/refresh"
INVALID = "Invalid or expired session"


class _FakeSupabase:
    """Trả về user id đã định cho mọi mã OTP (thay SupabaseAuth trong router)."""

    current: UUID | None = None

    def verify_otp(self, *, phone, email, token):
        return {"user": {"id": str(_FakeSupabase.current)}}


@pytest.fixture
def api(monkeypatch):
    from fastapi.testclient import TestClient

    from drugtime.main import create_app
    from drugtime.modules.identity.adapters.inbound import http

    monkeypatch.setattr(http, "SupabaseAuth", _FakeSupabase)
    return TestClient(create_app(), raise_server_exceptions=False)


def _login(api, user_id: UUID, device_id: UUID | None = None) -> dict:
    _FakeSupabase.current = user_id
    body = {"email": f"{user_id}@test.local", "token": "123456"}
    if device_id is not None:
        body["device_id"] = str(device_id)
    response = api.post("/auth/mobile/verify", json=body)
    assert response.status_code == 200, response.text
    return response.json()["session"]


def _refresh(api, refresh_token: str):
    return api.post(REFRESH, json={"refresh_token": refresh_token})


def _bearer(session: dict) -> dict[str, str]:
    return {"Authorization": f"Bearer {session['access_token']}"}


def _sid(session: dict) -> UUID:
    return UUID(session["refresh_token"].split(".", 1)[0])


def _row(db, session_id: UUID):
    return db.execute(text("SELECT * FROM auth_sessions WHERE id = :id"), {"id": session_id}).one()


def _shift(db, session_id: UUID, **columns: datetime) -> None:
    sets = ", ".join(f"{name} = :{name}" for name in columns)
    db.execute(
        text(f"UPDATE auth_sessions SET {sets} WHERE id = :id"), {"id": session_id, **columns}
    )


def _hash(refresh_token: str) -> bytes:
    """SHA-256 của phần secret, như cột `refresh_token_hash`."""
    return hashlib.sha256(refresh_token.partition(".")[2].encode()).digest()


def _close(a: datetime, b: datetime) -> bool:
    return abs((a - b).total_seconds()) < 60


# --- AC1, AC2 ----------------------------------------------------------------------------------


def test_verify_opens_session_and_returns_refresh__AC1(api, make, db):
    uid, device = make.user(), uuid4()

    session = _login(api, uid, device)

    rows = db.execute(
        text("SELECT id, device_id, revoked_at FROM auth_sessions WHERE user_id = :u"), {"u": uid}
    ).all()
    assert len(rows) == 1 and rows[0].device_id == device and rows[0].revoked_at is None
    claims = jwt.decode(session["access_token"], options={"verify_signature": False})
    assert claims["exp"] - claims["iat"] == 900 and session["expires_in"] == 900
    assert claims["typ"] == "mobile" and UUID(claims["sid"]) == rows[0].id == _sid(session)
    refresh_expires = datetime.fromisoformat(session["refresh_expires_at"])
    assert _close(refresh_expires, datetime.now(UTC) + timedelta(days=14))


def test_access_token_with_active_session_accepted__AC2(api, make):
    uid = make.user()
    session = _login(api, uid)

    assert api.get("/medications", headers=_bearer(session)).status_code == 200


# --- AC3, AC3a, AC3b ---------------------------------------------------------------------------


def test_refresh_rotates_and_slides_expiry__AC3(api, make, db):
    uid = make.user()
    first = _login(api, uid)
    sid = _sid(first)
    old_hash = _row(db, sid).refresh_token_hash
    now = datetime.now(UTC)
    _shift(db, sid, created_at=now - timedelta(days=10), refresh_expires_at=now + timedelta(days=4))

    response = _refresh(api, first["refresh_token"])

    assert response.status_code == 200, response.text
    body = response.json()
    second = body["session"]
    assert body["user_id"] == str(uid) and body["profile_complete"] is True
    assert second["refresh_token"] != first["refresh_token"] and _sid(second) == sid
    row = _row(db, sid)
    assert bytes(row.previous_refresh_token_hash) == bytes(old_hash)
    assert bytes(row.refresh_token_hash) != bytes(old_hash)
    assert _close(row.refresh_expires_at, now + timedelta(days=14))
    assert api.get("/medications", headers=_bearer(second)).status_code == 200


def test_refresh_after_14_idle_days_rejected__AC3a(api, make, db):
    uid = make.user()
    session = _login(api, uid)
    now = datetime.now(UTC)
    _shift(
        db,
        _sid(session),
        created_at=now - timedelta(days=15),
        refresh_expires_at=now - timedelta(seconds=1),
    )

    response = _refresh(api, session["refresh_token"])

    assert response.status_code == 401 and response.json()["detail"] == INVALID


def test_refresh_capped_at_90_days__AC3b(api, make, db):
    uid = make.user()
    session = _login(api, uid)
    sid = _sid(session)
    created = datetime.now(UTC) - timedelta(days=80)
    _shift(db, sid, created_at=created, refresh_expires_at=datetime.now(UTC) + timedelta(days=1))

    response = _refresh(api, session["refresh_token"])

    assert response.status_code == 200, response.text
    capped = datetime.fromisoformat(response.json()["session"]["refresh_expires_at"])
    assert _close(capped, created + timedelta(days=90))

    created = datetime.now(UTC) - timedelta(days=91)
    _shift(db, sid, created_at=created, refresh_expires_at=created + timedelta(days=90))
    late = _refresh(api, response.json()["session"]["refresh_token"])
    assert late.status_code == 401 and late.json()["detail"] == INVALID


# --- AC4, AC5 ----------------------------------------------------------------------------------


def test_reuse_after_grace_revokes_session_and_access__AC4(api, make, db):
    uid = make.user()
    a = _login(api, uid)
    sid = _sid(a)
    b = _refresh(api, a["refresh_token"]).json()["session"]
    _shift(db, sid, rotated_at=datetime.now(UTC) - timedelta(seconds=31))

    reuse = _refresh(api, a["refresh_token"])

    assert reuse.status_code == 401 and reuse.json()["detail"] == INVALID
    row = _row(db, sid)
    assert row.revoked_reason == "reuse_detected" and row.revoked_at is not None
    assert api.get("/medications", headers=_bearer(b)).status_code == 401
    assert _refresh(api, b["refresh_token"]).status_code == 401


def test_reuse_of_older_token_revokes_session__AC4(api, make, db):
    uid = make.user()
    a = _login(api, uid)
    b = _refresh(api, a["refresh_token"]).json()["session"]
    c = _refresh(api, b["refresh_token"]).json()["session"]

    reuse = _refresh(api, a["refresh_token"])

    assert reuse.status_code == 401
    assert _row(db, _sid(a)).revoked_reason == "reuse_detected"
    assert api.get("/medications", headers=_bearer(c)).status_code == 401


def test_previous_token_within_grace_succeeds__AC5(api, make, db):
    uid = make.user()
    a = _login(api, uid)
    sid = _sid(a)
    b = _refresh(api, a["refresh_token"]).json()["session"]
    rotated_at = _row(db, sid).rotated_at

    retry = _refresh(api, a["refresh_token"])

    assert retry.status_code == 200, retry.text
    row = _row(db, sid)
    assert row.revoked_at is None and row.rotated_at == rotated_at
    # Gửi lại trong cửa sổ chịu lỗi nhận đúng token đã cấp (H1 của review), không xoay thêm.
    assert retry.json()["session"]["refresh_token"] == b["refresh_token"]
    assert bytes(row.refresh_token_hash) == _hash(b["refresh_token"])
    assert api.get("/medications", headers=_bearer(retry.json()["session"])).status_code == 200


# --- AC6 ---------------------------------------------------------------------------------------


def test_refresh_rejects_unknown_malformed_expired_revoked_with_same_detail__AC6(api, make, db):
    uid = make.user()
    expired, revoked = _login(api, uid), _login(api, uid)
    now = datetime.now(UTC)
    _shift(
        db,
        _sid(expired),
        created_at=now - timedelta(days=20),
        refresh_expires_at=now - timedelta(days=1),
    )
    assert api.post("/auth/logout", headers=_bearer(revoked)).status_code == 204
    candidates = {
        "unknown": f"{uuid4()}.{'x' * 43}",
        "malformed": "not-a-token",
        "sid-not-uuid": "abc.def",
        "wrong-secret": f"{_sid(expired)}.{'y' * 43}",
        "expired": expired["refresh_token"],
        "revoked": revoked["refresh_token"],
    }

    responses = {name: _refresh(api, token) for name, token in candidates.items()}

    assert {name: r.status_code for name, r in responses.items()} == dict.fromkeys(candidates, 401)
    assert {r.json()["detail"] for r in responses.values()} == {INVALID}


# --- AC7, AC8, AC9 -----------------------------------------------------------------------------


def test_logout_revokes_only_current_session__AC7(api, make, db):
    uid = make.user()
    phone, tablet = _login(api, uid), _login(api, uid)

    assert api.post("/auth/logout", headers=_bearer(phone)).status_code == 204

    assert _row(db, _sid(phone)).revoked_reason == "logout"
    assert api.get("/medications", headers=_bearer(phone)).status_code == 401
    assert _refresh(api, phone["refresh_token"]).status_code == 401
    assert api.get("/medications", headers=_bearer(tablet)).status_code == 200
    assert _refresh(api, tablet["refresh_token"]).status_code == 200


def test_logout_all_revokes_every_session__AC8(api, make, db):
    uid, other = make.user(), make.user()
    phone, tablet, stranger = _login(api, uid), _login(api, uid), _login(api, other)

    assert api.post("/auth/logout-all", headers=_bearer(phone)).status_code == 204

    reasons = db.execute(
        text("SELECT revoked_reason FROM auth_sessions WHERE user_id = :u"), {"u": uid}
    ).scalars()
    assert set(reasons) == {"logout_all"}
    for session in (phone, tablet):
        assert api.get("/medications", headers=_bearer(session)).status_code == 401
        assert _refresh(api, session["refresh_token"]).status_code == 401
    assert api.get("/medications", headers=_bearer(stranger)).status_code == 200


def test_erased_account_sessions_rejected__AC9(api, make, db):
    """Luồng xóa thật (worker_role) ở test_deletion_lifecycle; đây kiểm user đã erased mà phiên
    còn sót (ví dụ xóa giữa chừng) vẫn bị từ chối ở cả access lẫn refresh."""
    uid = make.user()
    session = _login(api, uid)
    db.execute(
        text(
            "UPDATE users SET erased_at = now(), full_name = NULL, date_of_birth = NULL, "
            "gender = NULL, email = NULL, phone_number = NULL WHERE id = :u"
        ),
        {"u": uid},
    )

    assert api.get("/medications", headers=_bearer(session)).status_code == 401
    assert _refresh(api, session["refresh_token"]).status_code == 401


# --- AC10, AC11 --------------------------------------------------------------------------------


def test_admin_flow_unchanged_and_cross_type_rejected__AC10(api, admin_auth):
    _, admin_headers = admin_auth
    admin_token = admin_headers["Authorization"].removeprefix("Bearer ")

    assert api.get("/admin/access-logs", headers=admin_headers).status_code == 200
    assert _refresh(api, admin_token).status_code == 401
    assert api.post("/auth/logout", headers=admin_headers).status_code == 403
    assert api.post("/auth/logout-all", headers=admin_headers).status_code == 403


def test_token_without_sid_rejected__AC11(api, make):
    from drugtime.modules.identity.application.sign_in import issue_app_session
    from drugtime.modules.identity.domain.user import SessionType

    uid = make.user()
    legacy = issue_app_session(uid, SessionType.MOBILE, datetime.now(UTC)).token

    response = api.get("/medications", headers={"Authorization": f"Bearer {legacy}"})

    assert response.status_code == 401


# --- AC16, AC17, AC18 --------------------------------------------------------------------------


def test_db_stores_only_refresh_hash__AC16(api, make, db):
    uid = make.user()
    session = _login(api, uid)
    sid, secret = session["refresh_token"].split(".", 1)

    row = _row(db, UUID(sid))

    assert bytes(row.refresh_token_hash) == hashlib.sha256(secret.encode()).digest()
    leaked = db.execute(
        text("SELECT count(*) FROM auth_sessions s WHERE s::text LIKE :p OR s::text LIKE :q"),
        {"p": f"%{secret}%", "q": f"%{session['access_token']}%"},
    ).scalar_one()
    assert leaked == 0


def test_concurrent_refresh_no_500_single_current_token__AC17(
    api, make, db, admin_engine, wait_for_lock_waiters
):
    uid = make.user()
    session = _login(api, uid)
    sid = _sid(session)
    old_hash = bytes(_row(db, sid).refresh_token_hash)

    # Giữ khóa dòng để hai request chắc chắn chồng nhau, rồi thả cùng lúc.
    with admin_engine.connect().execution_options(isolation_level="READ COMMITTED") as lock:
        tx = lock.begin()
        lock.execute(text("SELECT 1 FROM auth_sessions WHERE id = :id FOR UPDATE"), {"id": sid})
        with ThreadPoolExecutor(2) as pool:
            jobs = [pool.submit(_refresh, api, session["refresh_token"]) for _ in range(2)]
            wait_for_lock_waiters(2)
            tx.rollback()
            responses = [job.result(timeout=20) for job in jobs]

    assert [r.status_code for r in responses] == [200, 200], [r.text for r in responses]
    tokens = {r.json()["session"]["refresh_token"] for r in responses}
    assert len(tokens) == 1  # app và isolate nền nhận cùng một token (H1)
    row = _row(db, sid)
    assert row.revoked_at is None
    assert bytes(row.previous_refresh_token_hash) == old_hash
    assert bytes(row.refresh_token_hash) == _hash(next(iter(tokens)))
    # Token đó dùng tiếp được, bất kể bên nào ghi vào store sau cùng.
    assert _refresh(api, next(iter(tokens))).status_code == 200


def test_auth_sessions_grants__AC18(api, make, admin_engine, role_engines):
    uid = make.user()
    sid = _sid(_login(api, uid))
    row_hash = bytes(32)
    insert = text(
        "INSERT INTO auth_sessions (user_id, refresh_token_hash, refresh_expires_at) "
        "VALUES (:u, :h, now() + interval '1 day')"
    )

    for role in ("anon", "authenticated", "service_role"):
        with admin_engine.connect().execution_options(isolation_level="READ COMMITTED") as c:
            with c.begin():
                c.execute(text(f"SET LOCAL ROLE {role}"))
                with pytest.raises(DBAPIError) as denied:
                    c.execute(text("SELECT user_id FROM auth_sessions"))
                assert denied.value.orig.sqlstate == "42501"

    with role_engines["api_role"].connect() as c:
        tx = c.begin()
        c.execute(insert, {"u": uid, "h": row_hash})
        assert (
            c.execute(
                text("SELECT count(*) FROM auth_sessions WHERE id = :id"), {"id": sid}
            ).scalar_one()
            == 1
        )
        c.execute(text("UPDATE auth_sessions SET last_used_at = now() WHERE id = :id"), {"id": sid})
        c.execute(text("DELETE FROM auth_sessions WHERE id = :id"), {"id": sid})
        tx.rollback()

    worker = role_engines["worker_role"]
    with worker.connect() as c:
        tx = c.begin()
        assert (
            c.execute(
                text("SELECT count(user_id) FROM auth_sessions WHERE user_id = :u"), {"u": uid}
            ).scalar_one()
            == 1
        )
        c.execute(text("DELETE FROM auth_sessions WHERE user_id = :u"), {"u": uid})
        tx.rollback()
    for statement, params in (
        ("SELECT refresh_token_hash FROM auth_sessions WHERE user_id = :u", {"u": uid}),
        (insert.text, {"u": uid, "h": row_hash}),
        ("UPDATE auth_sessions SET last_used_at = now() WHERE user_id = :u", {"u": uid}),
    ):
        with worker.connect() as c, c.begin():
            with pytest.raises(DBAPIError) as denied:
                c.execute(text(statement), params)
            assert denied.value.orig.sqlstate == "42501", statement
