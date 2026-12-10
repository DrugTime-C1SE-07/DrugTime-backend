from datetime import datetime
from uuid import UUID

from sqlalchemy import text

from drugtime.modules.identity.domain.session import RevokeReason, SessionRow
from drugtime.shared.uow import UnitOfWork


class SqlSessions:
    def __init__(self, uow: UnitOfWork) -> None:
        self._c = uow.connection

    def insert(
        self,
        *,
        session_id: UUID,
        user_id: UUID,
        device_id: UUID | None,
        refresh_token_hash: bytes,
        created_at: datetime,
        refresh_expires_at: datetime,
    ) -> None:
        self._c.execute(
            text(
                "INSERT INTO auth_sessions (id, user_id, device_id, refresh_token_hash, "
                "created_at, last_used_at, refresh_expires_at) "
                "VALUES (:id, :u, :d, :h, :t, :t, :exp)"
            ),
            {
                "id": session_id,
                "u": user_id,
                "d": device_id,
                "h": refresh_token_hash,
                "t": created_at,
                "exp": refresh_expires_at,
            },
        )

    def get_for_update(self, session_id: UUID) -> SessionRow | None:
        # Khóa dòng: hai lần refresh đồng thời cùng phiên chạy tuần tự (AC17).
        row = self._c.execute(
            text(
                "SELECT id, user_id, refresh_token_hash, previous_refresh_token_hash, "
                "rotated_at, created_at, refresh_expires_at, revoked_at "
                "FROM auth_sessions WHERE id = :id FOR UPDATE"
            ),
            {"id": session_id},
        ).one_or_none()
        if row is None:
            return None
        return SessionRow(
            id=row.id,
            user_id=row.user_id,
            refresh_token_hash=bytes(row.refresh_token_hash),
            previous_refresh_token_hash=(
                bytes(row.previous_refresh_token_hash)
                if row.previous_refresh_token_hash is not None
                else None
            ),
            rotated_at=row.rotated_at,
            created_at=row.created_at,
            refresh_expires_at=row.refresh_expires_at,
            revoked_at=row.revoked_at,
        )

    def update_tokens(
        self,
        session_id: UUID,
        *,
        refresh_token_hash: bytes,
        previous_refresh_token_hash: bytes | None,
        rotated_at: datetime | None,
        last_used_at: datetime,
        refresh_expires_at: datetime,
    ) -> None:
        self._c.execute(
            text(
                "UPDATE auth_sessions SET refresh_token_hash = :h, "
                "previous_refresh_token_hash = :prev, rotated_at = :rot, "
                "last_used_at = :used, refresh_expires_at = :exp WHERE id = :id"
            ),
            {
                "id": session_id,
                "h": refresh_token_hash,
                "prev": previous_refresh_token_hash,
                "rot": rotated_at,
                "used": last_used_at,
                "exp": refresh_expires_at,
            },
        )

    def touch(self, session_id: UUID, *, last_used_at: datetime) -> None:
        self._c.execute(
            text("UPDATE auth_sessions SET last_used_at = :used WHERE id = :id"),
            {"id": session_id, "used": last_used_at},
        )

    def revoke(self, session_id: UUID, *, reason: RevokeReason, now: datetime) -> None:
        self._c.execute(
            text(
                "UPDATE auth_sessions SET revoked_at = :now, revoked_reason = :r "
                "WHERE id = :id AND revoked_at IS NULL"
            ),
            {"id": session_id, "r": str(reason), "now": now},
        )

    def revoke_all(self, user_id: UUID, *, reason: RevokeReason, now: datetime) -> None:
        self._c.execute(
            text(
                "UPDATE auth_sessions SET revoked_at = :now, revoked_reason = :r "
                "WHERE user_id = :u AND revoked_at IS NULL"
            ),
            {"u": user_id, "r": str(reason), "now": now},
        )

    def is_active(self, session_id: UUID, user_id: UUID) -> bool:
        return (
            self._c.execute(
                text(
                    "SELECT 1 FROM auth_sessions "
                    "WHERE id = :id AND user_id = :u AND revoked_at IS NULL"
                ),
                {"id": session_id, "u": user_id},
            ).first()
            is not None
        )

    def purge_stale(self, user_id: UUID, now: datetime) -> None:
        """Dọn phiên đã thu hồi hoặc hết hạn của user (gọi khi đăng nhập)."""
        self._c.execute(
            text(
                "DELETE FROM auth_sessions WHERE user_id = :u "
                "AND (revoked_at IS NOT NULL OR refresh_expires_at < :now)"
            ),
            {"u": user_id, "now": now},
        )
