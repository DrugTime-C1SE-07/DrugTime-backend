"""Use case phiên mobile sau đăng nhập: refresh xoay vòng, đăng xuất một/mọi phiên."""

from dataclasses import replace
from datetime import datetime, timedelta
from uuid import UUID

from drugtime.modules.identity.application.ports import SessionRepository, UserRepository
from drugtime.modules.identity.application.sign_in import (
    _session_secret,
    _session_to_dict,
    issue_app_session,
)
from drugtime.modules.identity.domain.session import (
    RefreshOutcome,
    RevokeReason,
    classify_refresh,
    hash_secret,
    next_refresh_expiry,
    split_refresh_token,
    successor_refresh_token,
)
from drugtime.modules.identity.domain.user import SessionType
from drugtime.shared.config import get_settings


def refresh_mobile_session(
    sessions: SessionRepository,
    users: UserRepository,
    *,
    refresh_token: str,
    now: datetime,
) -> dict | None:
    """Kết quả `MobileAuthResult`, hoặc None khi phải trả 401.

    Phát hiện dùng lại thì thu hồi phiên trong cùng transaction trước khi trả None; caller
    phải commit rồi mới trả 401 (không để lỗi làm rollback lần thu hồi).
    """
    parts = split_refresh_token(refresh_token)
    if parts is None:
        return None
    session_id, secret = parts
    row = sessions.get_for_update(session_id)
    if row is None:
        return None
    settings = get_settings()
    outcome = classify_refresh(
        row,
        hash_secret(secret),
        now,
        grace=timedelta(seconds=settings.refresh_reuse_grace_seconds),
    )
    if outcome is RefreshOutcome.DEAD:
        return None
    if outcome is RefreshOutcome.REUSE:
        sessions.revoke(session_id, reason=RevokeReason.REUSE_DETECTED, now=now)
        return None
    user = users.get(row.user_id)
    if user is None or user.erased or user.is_admin:
        return None

    key = _session_secret()
    if outcome is RefreshOutcome.CURRENT:
        new_token, new_hash = successor_refresh_token(session_id, row.refresh_token_hash, key)
        refresh_expires_at = next_refresh_expiry(
            now,
            row.created_at,
            idle=timedelta(days=settings.mobile_refresh_idle_days),
            max_age=timedelta(days=settings.mobile_session_max_days),
        )
        sessions.update_tokens(
            session_id,
            refresh_token_hash=new_hash,
            previous_refresh_token_hash=row.refresh_token_hash,
            rotated_at=now,
            last_used_at=now,
            refresh_expires_at=refresh_expires_at,
        )
    else:
        # Cửa sổ chịu lỗi: trả lại đúng token đã cấp ở lần xoay; không đổi hash, mốc xoay, hạn.
        new_token, _ = successor_refresh_token(session_id, row.previous_refresh_token_hash, key)
        refresh_expires_at = row.refresh_expires_at
        sessions.touch(session_id, last_used_at=now)
    access = issue_app_session(row.user_id, SessionType.MOBILE, now, session_id=session_id)
    session = replace(access, refresh_token=new_token, refresh_expires_at=refresh_expires_at)
    return {
        "user_id": str(row.user_id),
        "session": _session_to_dict(session),
        "profile_complete": user.profile_complete,
    }


def logout_session(sessions: SessionRepository, session_id: UUID, *, now: datetime) -> None:
    sessions.revoke(session_id, reason=RevokeReason.LOGOUT, now=now)


def logout_all_sessions(sessions: SessionRepository, user_id: UUID, *, now: datetime) -> None:
    sessions.revoke_all(user_id, reason=RevokeReason.LOGOUT_ALL, now=now)
