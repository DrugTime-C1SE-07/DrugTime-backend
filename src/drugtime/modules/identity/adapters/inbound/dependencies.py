"""FastAPI dependencies shared by endpoints that need identity."""

from uuid import UUID

from fastapi import Depends, Header
from sqlalchemy.exc import SQLAlchemyError

from drugtime.modules.identity.adapters.outbound.sql_sessions import SqlSessions
from drugtime.modules.identity.adapters.outbound.sql_users import SqlUsers
from drugtime.modules.identity.application.sign_in import decode_app_session
from drugtime.modules.identity.domain.user import CurrentUser, SessionType
from drugtime.shared.db import SqlUnitOfWork, get_uow, unit_of_work
from drugtime.shared.errors import Forbidden, ServiceUnavailable, Unauthorized

_SESSION_TYPES = {str(t) for t in SessionType}


def _decode(token: str) -> dict:
    """Chỉ nhận phiên do backend cấp (`aud=drugtime`); token Supabase bị từ chối."""
    payload = decode_app_session(token)
    if payload.get("typ") not in _SESSION_TYPES:
        raise Unauthorized("Invalid bearer token")
    return payload


def _authenticate(authorization: str | None, uow: SqlUnitOfWork) -> tuple[CurrentUser, dict]:
    # Header tùy chọn để thiếu header trả 401 (contract), không phải 422 của FastAPI.
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise Unauthorized("Missing bearer token")
    payload = _decode(token)
    try:
        user_id = UUID(payload["sub"])
        if payload.get("typ") == SessionType.MOBILE:
            # Phiên mobile phải còn trong `auth_sessions` ở mỗi request (thu hồi có hiệu lực ngay).
            session_id = UUID(payload["sid"])
    except (KeyError, ValueError) as exc:
        raise Unauthorized("Invalid bearer token") from exc
    if payload.get("typ") == SessionType.MOBILE and not SqlSessions(uow).is_active(
        session_id, user_id
    ):
        raise Unauthorized("Invalid or expired session")
    user = SqlUsers(uow).get(user_id)
    if user is None or user.erased:
        raise Unauthorized("Account does not exist or has been deleted")
    return CurrentUser(id=user.id, is_admin=user.is_admin), payload


def current_user(
    authorization: str | None = Header(None), uow: SqlUnitOfWork = Depends(get_uow)
) -> CurrentUser:
    return _authenticate(authorization, uow)[0]


def require_admin(user: CurrentUser = Depends(current_user)) -> CurrentUser:
    if not user.is_admin:
        raise Forbidden("admin_only")
    return user


def current_mobile_user(
    authorization: str | None = Header(None),
) -> CurrentUser:
    return current_mobile_session(authorization)[0]


def current_mobile_session(
    authorization: str | None = Header(None),
) -> tuple[CurrentUser, UUID]:
    """Người dùng và `sid` của phiên mobile; phiên `admin_web` hoặc tài khoản admin → 403."""
    try:
        with unit_of_work() as uow:
            user, payload = _authenticate(authorization, uow)
    except SQLAlchemyError as exc:
        raise ServiceUnavailable("service_unavailable") from exc
    if user.is_admin or payload.get("typ") != SessionType.MOBILE:
        raise Forbidden("khong_co_quyen")
    return user, UUID(payload["sid"])
