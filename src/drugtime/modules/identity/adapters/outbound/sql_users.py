from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from drugtime.modules.identity.domain.profile import ProfileRecord
from drugtime.modules.identity.domain.user import UserRecord
from drugtime.shared.errors import Conflict, Unauthorized
from drugtime.shared.uow import UnitOfWork


class SqlUsers:
    def __init__(self, uow: UnitOfWork) -> None:
        self._c = uow.connection

    def display_names(self, user_ids: list[UUID]) -> dict[UUID, str | None]:
        if not user_ids:
            return {}
        rows = self._c.execute(
            text("SELECT id, full_name FROM users WHERE id = ANY(:ids) AND erased_at IS NULL"),
            {"ids": list(set(user_ids))},
        )
        return {r.id: (r.full_name.strip() or None) if r.full_name else None for r in rows}

    def get(self, user_id: UUID) -> UserRecord | None:
        row = self._c.execute(
            text(
                "SELECT id, system_role, erased_at, full_name IS NOT NULL AS profile_complete "
                "FROM users WHERE id = :id"
            ),
            {"id": user_id},
        ).first()
        if row is None:
            return None
        return UserRecord(
            id=row.id,
            is_admin=row.system_role == "admin",
            erased=row.erased_at is not None,
            profile_complete=row.profile_complete,
        )

    def create_minimal(self, user_id: UUID, *, phone: str | None, email: str | None) -> None:
        self._c.execute(
            text(
                "INSERT INTO users (id, phone_number, email) VALUES (:id, :phone, :email) "
                "ON CONFLICT (id) DO NOTHING"
            ),
            {"id": user_id, "phone": phone, "email": email},
        )

    def missed_dose_family_alerts(self, user_id: UUID) -> bool:
        value = self._c.execute(
            text("SELECT missed_dose_family_alerts FROM users WHERE id = :id"),
            {"id": user_id},
        ).scalar()
        # Không có dòng thì giữ mặc định của cột (bật).
        return value is not False

    def set_missed_dose_family_alerts(self, user_id: UUID, enabled: bool) -> None:
        self._c.execute(
            text("UPDATE users SET missed_dose_family_alerts = :on WHERE id = :id"),
            {"id": user_id, "on": enabled},
        )

    def get_profile(self, user_id: UUID) -> ProfileRecord | None:
        row = self._c.execute(
            text(
                "SELECT full_name, date_of_birth, gender, email, phone_number FROM users "
                "WHERE id = :id AND erased_at IS NULL"
            ),
            {"id": user_id},
        ).first()
        return None if row is None else ProfileRecord(*row)

    def update_profile(
        self,
        user_id: UUID,
        *,
        full_name: str,
        date_of_birth,
        gender: str,
        email: str | None = None,
        phone_number: str | None = None,
    ) -> None:
        try:
            assignments = ["full_name = :full_name", "date_of_birth = :dob", "gender = :gender"]
            if email is not None:
                assignments.append("email = :email")
            if phone_number is not None:
                assignments.append("phone_number = :phone_number")
            statement = text(
                "UPDATE users SET "
                + ", ".join(assignments)
                + " WHERE id = :id AND erased_at IS NULL"
            )
            result = self._c.execute(
                statement,
                {
                    "full_name": full_name,
                    "dob": date_of_birth,
                    "gender": gender,
                    "id": user_id,
                    **({"email": email} if email is not None else {}),
                    **({"phone_number": phone_number} if phone_number is not None else {}),
                },
            )
        except IntegrityError as exc:
            if getattr(getattr(exc.orig, "diag", None), "constraint_name", None) == (
                "users_phone_number_key"
            ):
                raise Conflict("phone_change_unavailable") from exc
            if getattr(getattr(exc.orig, "diag", None), "constraint_name", None) == (
                "users_email_lower_uq"
            ):
                raise Conflict("email_change_unavailable") from exc
            raise
        if result.rowcount != 1:
            raise Unauthorized("Account does not exist or has been deleted")

    def device_tokens(self, user_ids: list[UUID], platform: str) -> list[tuple[UUID, str]]:
        rows = self._c.execute(
            text(
                "SELECT user_id, fcm_token FROM device_tokens "
                "WHERE user_id = ANY(:ids) AND platform = :platform"
            ),
            {"ids": user_ids, "platform": platform},
        )
        return [(r.user_id, r.fcm_token) for r in rows]

    def user_name(self, user_id: UUID) -> str | None:
        row = self._c.execute(
            text("SELECT full_name FROM users WHERE id = :id AND erased_at IS NULL"),
            {"id": user_id},
        ).first()
        return None if row is None else row.full_name

    def user_names(self, user_ids: list[UUID]) -> dict[UUID, str]:
        if not user_ids:
            return {}
        rows = self._c.execute(
            text("SELECT id, full_name FROM users WHERE id = ANY(:ids) AND erased_at IS NULL"),
            {"ids": user_ids},
        )
        return {r.id: r.full_name for r in rows if r.full_name}

    def emails(self, user_ids: list[UUID]) -> dict[UUID, str | None]:
        if not user_ids:
            return {}
        rows = self._c.execute(
            text("SELECT id, email FROM users WHERE id = ANY(:ids)"), {"ids": user_ids}
        )
        return {r.id: r.email for r in rows}

    def erase(self, user_id: UUID) -> None:
        self._c.execute(
            text("DELETE FROM email_change_challenges WHERE user_id=:u"), {"u": user_id}
        )
        self._c.execute(text("DELETE FROM device_tokens WHERE user_id = :u"), {"u": user_id})
        # QD-35: xóa token; mọi phiên mobile của tài khoản mất hiệu lực ngay.
        self._c.execute(text("DELETE FROM auth_sessions WHERE user_id = :u"), {"u": user_id})
        self._c.execute(
            text(
                "UPDATE users SET full_name = NULL, date_of_birth = NULL, gender = NULL, "
                "email = NULL, phone_number = NULL, erased_at = now() "
                "WHERE id = :u AND erased_at IS NULL"
            ),
            {"u": user_id},
        )
