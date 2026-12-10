"""Quy tắc thuần của phiên mobile: refresh token, hạn trượt có trần, phân loại lần refresh."""

import base64
import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from uuid import UUID

_SECRET_BYTES = 32
_SUCCESSOR_LABEL = b"drugtime-refresh-v1|"


class RevokeReason(StrEnum):
    LOGOUT = "logout"
    LOGOUT_ALL = "logout_all"
    REUSE_DETECTED = "reuse_detected"


class RefreshOutcome(StrEnum):
    CURRENT = "current"  # token hiện hành: xoay
    GRACE = "grace"  # token ngay trước, trong cửa sổ chịu lỗi: cấp token mới, không thu hồi
    REUSE = "reuse"  # token cũ hơn hoặc quá cửa sổ: thu hồi cả phiên
    DEAD = "dead"  # phiên đã thu hồi hoặc hết hạn: từ chối, không ghi gì


@dataclass(frozen=True)
class SessionRow:
    id: UUID
    user_id: UUID
    refresh_token_hash: bytes
    previous_refresh_token_hash: bytes | None
    rotated_at: datetime | None
    created_at: datetime
    refresh_expires_at: datetime
    revoked_at: datetime | None


def hash_secret(secret: str) -> bytes:
    return hashlib.sha256(secret.encode()).digest()


def new_refresh_token(session_id: UUID) -> tuple[str, bytes]:
    """Trả `(token, hash)`. Token `<sid>.<secret>`; chỉ hash của secret được lưu."""
    secret = secrets.token_urlsafe(_SECRET_BYTES)
    return f"{session_id}.{secret}", hash_secret(secret)


def successor_refresh_token(session_id: UUID, presented_hash: bytes, key: str) -> tuple[str, bytes]:
    """Token kế tiếp của token có hash `presented_hash`; cùng đầu vào luôn ra cùng token.

    Gửi lại token cũ trong cửa sổ chịu lỗi nhận đúng token đã cấp, nên hai lần refresh chồng
    nhau (app và isolate nền) không làm token nào mất hiệu lực.
    """
    message = _SUCCESSOR_LABEL + session_id.bytes + presented_hash
    digest = hmac.new(key.encode(), message, hashlib.sha256).digest()
    secret = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return f"{session_id}.{secret}", hash_secret(secret)


def split_refresh_token(token: str) -> tuple[UUID, str] | None:
    """`(sid, secret)`, hoặc None khi sai định dạng."""
    sid, sep, secret = (token or "").partition(".")
    if not sep or not secret:
        return None
    try:
        return UUID(sid), secret
    except ValueError:
        return None


def next_refresh_expiry(
    now: datetime, created_at: datetime, *, idle: timedelta, max_age: timedelta
) -> datetime:
    """Trượt `idle` từ lần dùng gần nhất, không vượt `created_at + max_age`."""
    return min(now + idle, created_at + max_age)


def classify_refresh(
    row: SessionRow, presented_hash: bytes, now: datetime, *, grace: timedelta
) -> RefreshOutcome:
    if row.revoked_at is not None or now > row.refresh_expires_at:
        return RefreshOutcome.DEAD
    if hmac.compare_digest(presented_hash, row.refresh_token_hash):
        return RefreshOutcome.CURRENT
    previous = row.previous_refresh_token_hash
    if (
        previous is not None
        and row.rotated_at is not None
        and hmac.compare_digest(presented_hash, previous)
        and now - row.rotated_at <= grace
    ):
        return RefreshOutcome.GRACE
    return RefreshOutcome.REUSE
