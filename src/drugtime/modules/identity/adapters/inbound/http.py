from collections.abc import Callable
from datetime import date, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy.exc import SQLAlchemyError

from drugtime.modules.identity.adapters.inbound.dependencies import (
    current_mobile_session,
    current_user,
)
from drugtime.modules.identity.adapters.outbound.sql_device_tokens import SqlDeviceTokens
from drugtime.modules.identity.adapters.outbound.sql_sessions import SqlSessions
from drugtime.modules.identity.adapters.outbound.sql_users import SqlUsers
from drugtime.modules.identity.adapters.outbound.supabase_auth import SupabaseAuth
from drugtime.modules.identity.application import manage_device_tokens, sessions, sign_in
from drugtime.modules.identity.domain.user import CurrentUser
from drugtime.shared.clock import now
from drugtime.shared.db import SqlUnitOfWork, get_uow, unit_of_work
from drugtime.shared.errors import Forbidden, ServiceUnavailable, Unauthorized

router = APIRouter(tags=["identity"])
auth_router = APIRouter(prefix="/auth")


class ErrorOut(BaseModel):
    detail: str


def _errors(*codes: int) -> dict:
    """Khai báo mã lỗi để OpenAPI sinh ra khớp contract (body do handler chung trong main.py)."""
    return {code: {"model": ErrorOut} for code in codes}


class OtpRequest(BaseModel):
    phone: str | None = None
    email: str | None = None


class OtpVerifyRequest(OtpRequest):
    token: str = Field(min_length=1)
    device_id: UUID | None = None


class MobileSessionRefreshRequest(BaseModel):
    refresh_token: str = Field(min_length=1)


class CompleteProfileRequest(BaseModel):
    ho_ten: str
    ngay_sinh: date
    gioi_tinh: str


class AdminLoginRequest(BaseModel):
    email: str
    password: str


class AdminSessionRefreshRequest(BaseModel):
    session_token: str


class AppSessionOut(BaseModel):
    access_token: str
    token_type: Literal["bearer"]
    session_type: Literal["mobile", "admin_web"]
    expires_at: datetime
    expires_in: int


class MobileAppSessionOut(BaseModel):
    access_token: str
    token_type: Literal["bearer"]
    session_type: Literal["mobile"]
    expires_at: datetime
    expires_in: int
    refresh_token: str
    refresh_expires_at: datetime


class MobileAuthResultOut(BaseModel):
    user_id: UUID
    session: MobileAppSessionOut
    profile_complete: bool


class AdminAuthResultOut(BaseModel):
    user_id: UUID
    session: AppSessionOut


@auth_router.post("/mobile/otp", status_code=204, responses=_errors(422, 429, 503))
def request_mobile_otp(body: OtpRequest) -> None:
    sign_in.request_mobile_otp(SupabaseAuth(), phone=body.phone, email=body.email)


@auth_router.post(
    "/mobile/verify",
    response_model=MobileAuthResultOut,
    responses=_errors(401, 403, 429, 503),
)
def verify_mobile_otp(body: OtpVerifyRequest, uow: SqlUnitOfWork = Depends(get_uow)) -> dict:
    return sign_in.verify_mobile_otp(
        SupabaseAuth(),
        SqlUsers(uow),
        phone=body.phone,
        email=body.email,
        token=body.token,
        now=now(),
        sessions=SqlSessions(uow),
        device_id=body.device_id,
    )


@auth_router.post(
    "/mobile/session/refresh",
    response_model=MobileAuthResultOut,
    responses=_errors(401, 503),
)
def refresh_mobile_session(body: MobileSessionRefreshRequest) -> dict:
    # Không dùng get_uow: lần thu hồi khi phát hiện dùng lại phải commit dù trả 401.
    try:
        with unit_of_work() as uow:
            result = sessions.refresh_mobile_session(
                SqlSessions(uow), SqlUsers(uow), refresh_token=body.refresh_token, now=now()
            )
    except SQLAlchemyError as exc:
        raise ServiceUnavailable("service_unavailable") from exc
    if result is None:
        raise Unauthorized("Invalid or expired session")
    return result


@auth_router.post("/logout", status_code=204, responses=_errors(401, 403, 503))
def logout_mobile_session(
    current: tuple[CurrentUser, UUID] = Depends(current_mobile_session),
) -> None:
    _, session_id = current
    _run_session_write(lambda uow: sessions.logout_session(SqlSessions(uow), session_id, now=now()))


@auth_router.post("/logout-all", status_code=204, responses=_errors(401, 403, 503))
def logout_all_mobile_sessions(
    current: tuple[CurrentUser, UUID] = Depends(current_mobile_session),
) -> None:
    user, _ = current
    _run_session_write(
        lambda uow: sessions.logout_all_sessions(SqlSessions(uow), user.id, now=now())
    )


def _run_session_write(write: Callable[[SqlUnitOfWork], None]) -> None:
    try:
        with unit_of_work() as uow:
            write(uow)
    except SQLAlchemyError as exc:
        raise ServiceUnavailable("service_unavailable") from exc


@auth_router.post("/profile", status_code=204, responses=_errors(401))
def complete_profile(
    body: CompleteProfileRequest,
    user: CurrentUser = Depends(current_user),
    uow: SqlUnitOfWork = Depends(get_uow),
) -> None:
    sign_in.complete_profile(
        SqlUsers(uow),
        user_id=user.id,
        ho_ten=body.ho_ten,
        ngay_sinh=body.ngay_sinh,
        gioi_tinh=body.gioi_tinh,
        now=now(),
    )


@auth_router.post(
    "/admin/login",
    response_model=AdminAuthResultOut,
    responses=_errors(401, 403, 429, 503),
)
def login_admin(body: AdminLoginRequest, uow: SqlUnitOfWork = Depends(get_uow)) -> dict:
    return sign_in.login_admin(
        SupabaseAuth(),
        SqlUsers(uow),
        email=body.email,
        password=body.password,
        now=now(),
    )


@auth_router.post(
    "/admin/session/refresh",
    response_model=AdminAuthResultOut,
    responses=_errors(401, 403),
)
def refresh_admin_session(
    body: AdminSessionRefreshRequest, uow: SqlUnitOfWork = Depends(get_uow)
) -> dict:
    return sign_in.refresh_admin_session(SqlUsers(uow), session_token=body.session_token, now=now())


router.include_router(auth_router)

FcmToken = Annotated[str, StringConstraints(min_length=1, pattern=r"^\S+$")]


# Dùng cùng dependency function-scope với route để xác thực và đổi token cùng transaction.
def device_token_user(
    uow: Annotated[SqlUnitOfWork, Depends(get_uow, scope="function")],
    authorization: str | None = Header(None),
) -> CurrentUser:
    return current_user(authorization=authorization, uow=uow)


# Chủ token lấy từ bearer; body chỉ mô tả token Android và token cũ cần thay thế.
class DeviceTokenRegistration(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fcm_token: FcmToken
    platform: Literal["android"]
    previous_fcm_token: FcmToken | None = None


class DeviceTokenRemoval(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fcm_token: FcmToken


class NotificationPreferences(BaseModel):
    model_config = ConfigDict(extra="forbid")
    missed_dose_family_alerts: bool


def _patient(user: CurrentUser) -> CurrentUser:
    if user.is_admin:
        raise Forbidden("khong_co_quyen")
    return user


@router.get(
    "/me/notification-preferences",
    response_model=NotificationPreferences,
    responses=_errors(401, 403),
    operation_id="getMyNotificationPreferences",
)
def get_notification_preferences(
    user: CurrentUser = Depends(device_token_user),
    uow: SqlUnitOfWork = Depends(get_uow, scope="function"),
) -> dict:
    user = _patient(user)
    return {"missed_dose_family_alerts": SqlUsers(uow).missed_dose_family_alerts(user.id)}


@router.put(
    "/me/notification-preferences",
    response_model=NotificationPreferences,
    responses=_errors(401, 403),
    operation_id="updateMyNotificationPreferences",
)
def put_notification_preferences(
    body: NotificationPreferences,
    user: CurrentUser = Depends(device_token_user),
    uow: SqlUnitOfWork = Depends(get_uow, scope="function"),
) -> dict:
    user = _patient(user)
    SqlUsers(uow).set_missed_dose_family_alerts(user.id, body.missed_dose_family_alerts)
    return body.model_dump()


@router.put(
    "/me/device-tokens",
    status_code=204,
    responses=_errors(401, 403, 409),
    operation_id="registerMyDeviceToken",
)
def put_device_token(
    body: DeviceTokenRegistration,
    user: CurrentUser = Depends(device_token_user),
    uow: SqlUnitOfWork = Depends(get_uow, scope="function"),
) -> None:
    manage_device_tokens.register(
        uow,
        user_id=user.id,
        is_admin=user.is_admin,
        fcm_token=body.fcm_token,
        previous_fcm_token=body.previous_fcm_token,
        tokens=SqlDeviceTokens(),
    )


@router.delete(
    "/me/device-tokens",
    status_code=204,
    responses=_errors(401, 403),
    operation_id="unregisterMyDeviceToken",
)
def delete_device_token(
    body: DeviceTokenRemoval,
    user: CurrentUser = Depends(device_token_user),
    uow: SqlUnitOfWork = Depends(get_uow, scope="function"),
) -> None:
    manage_device_tokens.unregister(
        uow,
        user_id=user.id,
        is_admin=user.is_admin,
        fcm_token=body.fcm_token,
        tokens=SqlDeviceTokens(),
    )
