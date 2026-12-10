"""Phiên mobile: refresh token xoay vòng, cửa sổ chịu lỗi, phát hiện dùng lại, trượt có trần."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import jwt
import pytest

from drugtime.modules.identity.application import sessions as uc
from drugtime.modules.identity.application import sign_in
from drugtime.modules.identity.domain.session import (
    RefreshOutcome,
    RevokeReason,
    SessionRow,
    classify_refresh,
    hash_secret,
    new_refresh_token,
    next_refresh_expiry,
    split_refresh_token,
)
from drugtime.modules.identity.domain.user import UserRecord
from drugtime.shared.config import get_settings

T0 = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
IDLE, MAX_AGE, GRACE = timedelta(days=14), timedelta(days=90), timedelta(seconds=30)


def _claims(token):
    # Token cấp ở mốc thời gian cố định trong quá khứ: chỉ đọc claim, không kiểm hạn.
    return jwt.decode(token, options={"verify_signature": False})


@pytest.fixture(autouse=True)
def session_secret(monkeypatch):
    monkeypatch.setenv("SESSION_JWT_SECRET", "session-secret-for-tests-0123456789abcdef")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


class FakeSessions:
    """Kho phiên trong bộ nhớ, cùng hợp đồng với `SqlSessions`."""

    def __init__(self):
        self.rows: dict[UUID, SessionRow] = {}
        self.reasons: dict[UUID, RevokeReason] = {}
        self.last_used: dict[UUID, datetime] = {}

    def purge_stale(self, user_id, now):
        for sid, row in list(self.rows.items()):
            if row.user_id == user_id and (
                row.revoked_at is not None or row.refresh_expires_at < now
            ):
                del self.rows[sid]

    def insert(
        self, *, session_id, user_id, device_id, refresh_token_hash, created_at, refresh_expires_at
    ):
        self.rows[session_id] = SessionRow(
            id=session_id,
            user_id=user_id,
            refresh_token_hash=refresh_token_hash,
            previous_refresh_token_hash=None,
            rotated_at=None,
            created_at=created_at,
            refresh_expires_at=refresh_expires_at,
            revoked_at=None,
        )

    def get_for_update(self, session_id):
        return self.rows.get(session_id)

    def update_tokens(
        self,
        session_id,
        *,
        refresh_token_hash,
        previous_refresh_token_hash,
        rotated_at,
        last_used_at,
        refresh_expires_at,
    ):
        self.rows[session_id] = replace(
            self.rows[session_id],
            refresh_token_hash=refresh_token_hash,
            previous_refresh_token_hash=previous_refresh_token_hash,
            rotated_at=rotated_at,
            refresh_expires_at=refresh_expires_at,
        )
        self.last_used[session_id] = last_used_at

    def touch(self, session_id, *, last_used_at):
        self.last_used[session_id] = last_used_at

    def revoke(self, session_id, *, reason, now):
        row = self.rows.get(session_id)
        if row is not None and row.revoked_at is None:
            self.rows[session_id] = replace(row, revoked_at=now)
            self.reasons[session_id] = reason

    def revoke_all(self, user_id, *, reason, now):
        for sid, row in list(self.rows.items()):
            if row.user_id == user_id:
                self.revoke(sid, reason=reason, now=now)

    def is_active(self, session_id, user_id):
        row = self.rows.get(session_id)
        return row is not None and row.user_id == user_id and row.revoked_at is None


class FakeUsers:
    def __init__(self, user):
        self.user = user

    def get(self, user_id):
        return self.user if self.user and self.user.id == user_id else None


def _login(sessions, user_id, now=T0):
    session = sign_in.open_mobile_session(sessions, user_id, device_id=None, now=now)
    return session.session_id, session.refresh_token


def _refresh(sessions, users, token, now):
    return uc.refresh_mobile_session(sessions, users, refresh_token=token, now=now)


@pytest.fixture
def world():
    user_id = uuid4()
    users = FakeUsers(UserRecord(user_id, is_admin=False, erased=False, profile_complete=True))
    return FakeSessions(), users, user_id


# --- quy tắc thuần ---------------------------------------------------------------------


def test_new_refresh_token_embeds_sid_and_hash_matches():
    sid = uuid4()
    token, digest = new_refresh_token(sid)

    parsed_sid, secret = split_refresh_token(token)
    assert parsed_sid == sid
    assert hash_secret(secret) == digest and len(digest) == 32
    assert secret not in digest.hex()


@pytest.mark.parametrize(
    "token", ["", "no-dot", f"{uuid4()}.", ".secret", "not-a-uuid.secret", "abc.def.ghi"]
)
def test_split_rejects_malformed_tokens(token):
    assert split_refresh_token(token) is None


def test_next_expiry_slides_14_days():
    t1 = T0 + timedelta(days=10)
    assert next_refresh_expiry(t1, T0, idle=IDLE, max_age=MAX_AGE) == t1 + IDLE


@pytest.mark.parametrize("days", [76, 80, 90])
def test_next_expiry_capped_at_90_days(days):
    now = T0 + timedelta(days=days)
    assert next_refresh_expiry(now, T0, idle=IDLE, max_age=MAX_AGE) == T0 + MAX_AGE


def _row(**kw):
    base = dict(
        id=uuid4(),
        user_id=uuid4(),
        refresh_token_hash=hash_secret("B"),
        previous_refresh_token_hash=hash_secret("A"),
        rotated_at=T0,
        created_at=T0,
        refresh_expires_at=T0 + IDLE,
        revoked_at=None,
    )
    return SessionRow(**{**base, **kw})


@pytest.mark.parametrize(
    "row_kw, secret, at, expected",
    [
        ({}, "B", T0 + timedelta(minutes=5), RefreshOutcome.CURRENT),
        ({}, "A", T0 + GRACE, RefreshOutcome.GRACE),
        ({}, "A", T0 + GRACE + timedelta(seconds=1), RefreshOutcome.REUSE),
        ({}, "Z", T0 + timedelta(seconds=1), RefreshOutcome.REUSE),
        ({}, "B", T0 + IDLE, RefreshOutcome.CURRENT),
        ({}, "B", T0 + IDLE + timedelta(seconds=1), RefreshOutcome.DEAD),
        ({"revoked_at": T0}, "B", T0 + timedelta(seconds=1), RefreshOutcome.DEAD),
        (
            {"previous_refresh_token_hash": None, "rotated_at": None},
            "A",
            T0 + timedelta(seconds=1),
            RefreshOutcome.REUSE,
        ),
    ],
)
def test_classify_refresh(row_kw, secret, at, expected):
    assert classify_refresh(_row(**row_kw), hash_secret(secret), at, grace=GRACE) is expected


# --- use case --------------------------------------------------------------------------


def test_login_opens_session_with_15_minute_access_and_sliding_refresh(world):
    sessions, _, user_id = world
    session = sign_in.open_mobile_session(sessions, user_id, device_id=None, now=T0)

    claims = _claims(session.token)
    assert claims["sid"] == str(session.session_id) and claims["exp"] - claims["iat"] == 900
    assert session.refresh_expires_at == T0 + IDLE
    assert sessions.rows[session.session_id].refresh_token_hash != session.refresh_token.encode()


def test_refresh_rotates_and_slides_expiry(world):
    sessions, users, user_id = world
    sid, token_a = _login(sessions, user_id)
    t1 = T0 + timedelta(days=3)

    result = _refresh(sessions, users, token_a, t1)

    token_b = result["session"]["refresh_token"]
    row = sessions.rows[sid]
    assert token_b != token_a and token_b.startswith(f"{sid}.")
    assert result["session"]["refresh_expires_at"] == (t1 + IDLE).isoformat()
    assert result["profile_complete"] is True
    assert _claims(result["session"]["access_token"])["sid"] == str(sid)
    assert row.rotated_at == t1 and sessions.last_used[sid] == t1
    assert classify_refresh(row, hash_secret(token_b.split(".")[1]), t1, grace=GRACE) is (
        RefreshOutcome.CURRENT
    )


def test_refresh_after_14_idle_days_rejected(world):
    sessions, users, user_id = world
    _, token = _login(sessions, user_id)

    assert _refresh(sessions, users, token, T0 + IDLE + timedelta(seconds=1)) is None


def test_refresh_capped_at_90_days_even_when_used_regularly(world):
    sessions, users, user_id = world
    _, token = _login(sessions, user_id)
    at = T0
    while at + timedelta(days=10) <= T0 + timedelta(days=80):
        at += timedelta(days=10)
        token = _refresh(sessions, users, token, at)["session"]["refresh_token"]

    result = _refresh(sessions, users, token, T0 + timedelta(days=85))
    assert result["session"]["refresh_expires_at"] == (T0 + MAX_AGE).isoformat()
    token = result["session"]["refresh_token"]
    assert _refresh(sessions, users, token, T0 + MAX_AGE + timedelta(seconds=1)) is None


def test_previous_token_within_grace_succeeds_without_extending_window(world):
    sessions, users, user_id = world
    sid, token_a = _login(sessions, user_id)
    t1 = T0 + timedelta(minutes=20)
    _refresh(sessions, users, token_a, t1)

    retry = _refresh(sessions, users, token_a, t1 + timedelta(seconds=20))
    again = _refresh(sessions, users, token_a, t1 + GRACE)

    assert retry is not None and again is not None
    assert sessions.rows[sid].rotated_at == t1
    assert sessions.rows[sid].previous_refresh_token_hash == hash_secret(token_a.split(".")[1])
    assert sessions.rows[sid].revoked_at is None


def test_grace_returns_same_successor_token(world):
    sessions, users, user_id = world
    sid, token_a = _login(sessions, user_id)
    t1 = T0 + timedelta(minutes=20)
    first = _refresh(sessions, users, token_a, t1)
    row = sessions.rows[sid]

    retry = _refresh(sessions, users, token_a, t1 + timedelta(seconds=5))

    assert retry["session"]["refresh_token"] == first["session"]["refresh_token"]
    assert retry["session"]["access_token"] != token_a
    assert sessions.rows[sid] == row  # hash, previous, rotated_at, hạn: không đổi
    assert sessions.last_used[sid] == t1 + timedelta(seconds=5)


def test_first_successor_survives_concurrent_refresh__H1(world):
    # App chính và isolate nền cùng gửi A; bên nào lưu sau cùng thì token đó phải dùng tiếp được.
    sessions, users, user_id = world
    sid, token_a = _login(sessions, user_id)
    t1 = T0 + timedelta(minutes=16)
    token_b = _refresh(sessions, users, token_a, t1)["session"]["refresh_token"]
    _refresh(sessions, users, token_a, t1 + timedelta(seconds=1))

    later = _refresh(sessions, users, token_b, t1 + timedelta(minutes=15))

    assert later is not None
    assert sessions.rows[sid].revoked_at is None


def test_successor_token_differs_per_session_and_step(world):
    sessions, users, user_id = world
    _, a1 = _login(sessions, user_id)
    _, a2 = _login(sessions, user_id)
    b1 = _refresh(sessions, users, a1, T0 + timedelta(minutes=20))["session"]["refresh_token"]
    b2 = _refresh(sessions, users, a2, T0 + timedelta(minutes=20))["session"]["refresh_token"]
    c1 = _refresh(sessions, users, b1, T0 + timedelta(minutes=40))["session"]["refresh_token"]

    assert len({a1, a2, b1, b2, c1}) == 5


def test_reuse_after_grace_revokes_session_and_access(world):
    sessions, users, user_id = world
    sid, token_a = _login(sessions, user_id)
    t1 = T0 + timedelta(minutes=20)
    token_b = _refresh(sessions, users, token_a, t1)["session"]["refresh_token"]

    assert _refresh(sessions, users, token_a, t1 + GRACE + timedelta(seconds=1)) is None

    assert sessions.reasons[sid] is RevokeReason.REUSE_DETECTED
    assert not sessions.is_active(sid, user_id)
    assert _refresh(sessions, users, token_b, t1 + timedelta(minutes=1)) is None


def test_reuse_of_older_token_revokes_session(world):
    sessions, users, user_id = world
    sid, token_a = _login(sessions, user_id)
    token_b = _refresh(sessions, users, token_a, T0 + timedelta(minutes=20))["session"][
        "refresh_token"
    ]
    _refresh(sessions, users, token_b, T0 + timedelta(minutes=40))

    assert _refresh(sessions, users, token_a, T0 + timedelta(minutes=40, seconds=5)) is None
    assert sessions.reasons[sid] is RevokeReason.REUSE_DETECTED


@pytest.mark.parametrize("token", ["garbage", f"{uuid4()}.secret"])
def test_refresh_rejects_unknown_or_malformed_without_writing(world, token):
    sessions, users, user_id = world
    sid, _ = _login(sessions, user_id)

    assert _refresh(sessions, users, token, T0 + timedelta(minutes=1)) is None
    assert sessions.rows[sid].revoked_at is None


def test_refresh_rejects_erased_user(world):
    sessions, users, user_id = world
    _, token = _login(sessions, user_id)
    users.user = replace(users.user, erased=True)

    assert _refresh(sessions, users, token, T0 + timedelta(minutes=1)) is None


def test_logout_revokes_only_current_session(world):
    sessions, users, user_id = world
    sid_a, token_a = _login(sessions, user_id)
    sid_b, _ = _login(sessions, user_id)

    uc.logout_session(sessions, sid_a, now=T0)

    assert sessions.reasons[sid_a] is RevokeReason.LOGOUT
    assert not sessions.is_active(sid_a, user_id) and sessions.is_active(sid_b, user_id)
    assert _refresh(sessions, users, token_a, T0 + timedelta(minutes=1)) is None


def test_logout_all_revokes_every_session(world):
    sessions, _, user_id = world
    sids = [_login(sessions, user_id)[0] for _ in range(3)]

    uc.logout_all_sessions(sessions, user_id, now=T0)

    assert all(sessions.reasons[s] is RevokeReason.LOGOUT_ALL for s in sids)


def test_login_purges_revoked_and_expired_sessions_of_same_user(world):
    sessions, _, user_id = world
    revoked, _ = _login(sessions, user_id)
    uc.logout_session(sessions, revoked, now=T0)
    stale, _ = _login(sessions, user_id)
    other_user_sid, _ = _login(sessions, uuid4())

    fresh, _ = _login(sessions, user_id, now=T0 + IDLE + timedelta(days=1))

    assert revoked not in sessions.rows and stale not in sessions.rows
    assert fresh in sessions.rows and other_user_sid in sessions.rows
