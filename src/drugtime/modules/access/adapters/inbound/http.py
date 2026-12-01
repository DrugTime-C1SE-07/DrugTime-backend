"""HTTP adapter for Admin PDPL inspection of access_logs."""

from collections.abc import Iterator
from datetime import datetime
from typing import Annotated
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from fastapi.security import HTTPBearer
from sqlalchemy.exc import SQLAlchemyError

from drugtime.modules.access.adapters.inbound.schemas import (
    AccessLogPageOut,
    AccessResultLiteral,
    ErrorDetail,
)
from drugtime.modules.access.adapters.outbound.facts import UserNamesReader
from drugtime.modules.access.adapters.outbound.sql_access_log_reader import SqlAccessLogReader
from drugtime.modules.access.application.list_access_logs import (
    list_access_logs as list_access_logs_uc,
)
from drugtime.modules.access.domain.log_entry import AccessLogFilter
from drugtime.modules.access.domain.rules import ActorRole, Scope
from drugtime.modules.identity import api as identity
from drugtime.shared.config import get_settings
from drugtime.shared.db import SqlUnitOfWork, unit_of_work
from drugtime.shared.errors import DomainError, Forbidden, ServiceUnavailable, Unauthorized

_ALLOWED_QUERY_KEYS = frozenset(
    {"patient_id", "actor_id", "actor_role", "data_scope", "result", "from", "to", "skip", "limit"}
)
_NO_STORE_HEADER = {
    "Cache-Control": {
        "required": True,
        "schema": {"type": "string", "const": "no-store"},
    }
}


class AccessAdminRoute(APIRoute):
    """Fail-closed Admin route adding Cache-Control: no-store to every response."""

    async def handle(self, scope, receive, send):
        async def no_store(message):
            if message["type"] == "http.response.start":
                message["headers"] = [
                    (k, v) for k, v in message.get("headers", []) if k.lower() != b"cache-control"
                ]
                message["headers"].append((b"cache-control", b"no-store"))
            await send(message)

        try:
            await super().handle(scope, receive, no_store)
        except RequestValidationError as exc:
            resp = await request_validation_exception_handler(Request(scope, receive), exc)
            resp.headers["Cache-Control"] = "no-store"
            await resp(scope, receive, send)
        except (Unauthorized, Forbidden, DomainError, ServiceUnavailable) as exc:
            status = {
                Unauthorized: 401,
                Forbidden: 403,
                DomainError: 422,
                ServiceUnavailable: 503,
            }[type(exc)]
            await JSONResponse(
                {"detail": str(exc)},
                status_code=status,
                headers={"Cache-Control": "no-store"},
            )(scope, receive, send)
        except SQLAlchemyError:
            await JSONResponse(
                {"detail": "service_unavailable"},
                status_code=503,
                headers={"Cache-Control": "no-store"},
            )(scope, receive, send)


def get_access_logs_uow() -> Iterator[SqlUnitOfWork]:
    try:
        with unit_of_work() as uow:
            yield uow
    except (Unauthorized, Forbidden, DomainError, RequestValidationError):
        raise
    except Exception as exc:
        raise ServiceUnavailable("service_unavailable") from exc


AccessLogsUow = Annotated[SqlUnitOfWork, Depends(get_access_logs_uow, scope="function")]


def require_access_admin(
    request: Request,
    uow: AccessLogsUow,
    authorization: str | None = Header(None),
) -> identity.CurrentUser:
    try:
        override = request.app.dependency_overrides.get(identity.current_user)
        user = (
            override()
            if override is not None
            else identity.current_user(authorization=authorization, uow=uow)
        )
    except SQLAlchemyError as exc:
        raise ServiceUnavailable("service_unavailable") from exc
    return identity.require_admin(user)


async def validate_access_logs_input(request: Request) -> None:
    errors: list[dict] = []
    for key in sorted(set(request.query_params.keys()) - _ALLOWED_QUERY_KEYS):
        errors.append(
            {"loc": ("query", key), "type": "extra_forbidden", "msg": "Unknown query parameter"}
        )
    for key in sorted(_ALLOWED_QUERY_KEYS):
        if len(request.query_params.getlist(key)) > 1:
            errors.append(
                {
                    "loc": ("query", key),
                    "type": "value_error",
                    "msg": "Query parameter must not be repeated",
                }
            )
    if await request.body():
        errors.append(
            {"loc": ("body",), "type": "extra_forbidden", "msg": "Request body is not allowed"}
        )
    if errors:
        raise RequestValidationError(errors)


def _normalize_dt(value: datetime | None) -> datetime | None:
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=ZoneInfo(get_settings().timezone))


router = APIRouter(prefix="/admin/access-logs", tags=["access"], route_class=AccessAdminRoute)


@router.get(
    "",
    response_model=AccessLogPageOut,
    operation_id="listAccessLogs",
    summary="Tra cứu nhật ký truy cập dữ liệu sức khỏe (Admin)",
    responses={
        200: {"headers": _NO_STORE_HEADER},
        401: {"model": ErrorDetail, "headers": _NO_STORE_HEADER},
        403: {
            "model": ErrorDetail,
            "description": "Chỉ Admin (`admin_only`)",
            "headers": _NO_STORE_HEADER,
        },
        422: {
            "description": "Tham số lọc hoặc phân trang không hợp lệ",
            "headers": _NO_STORE_HEADER,
        },
        503: {"model": ErrorDetail, "headers": _NO_STORE_HEADER},
    },
    dependencies=[
        Depends(HTTPBearer(auto_error=False, scheme_name="bearerAuth", bearerFormat="JWT")),
        Depends(require_access_admin),
        Depends(validate_access_logs_input),
    ],
)
def list_access_logs(
    response: Response,
    uow: AccessLogsUow,
    patient_id: Annotated[UUID | None, Query(description="Lọc theo UUID người bệnh.")] = None,
    actor_id: Annotated[
        UUID | None, Query(description="Lọc theo UUID người thực hiện truy cập.")
    ] = None,
    actor_role: Annotated[
        ActorRole | None, Query(description="Lọc theo vai trò ghi nhận trong log.")
    ] = None,
    data_scope: Annotated[
        Scope | None, Query(description="Lọc theo phạm vi dữ liệu sức khỏe.")
    ] = None,
    result: Annotated[
        AccessResultLiteral | None, Query(description="Lọc theo kết quả (allowed/denied).")
    ] = None,
    from_at: Annotated[
        datetime | None,
        Query(alias="from", description="Thời điểm bắt đầu (bao gồm), ISO 8601."),
    ] = None,
    to_at: Annotated[
        datetime | None,
        Query(alias="to", description="Thời điểm kết thúc (bao gồm), ISO 8601."),
    ] = None,
    skip: Annotated[int, Query(ge=0, description="Số bản ghi bỏ qua.")] = 0,
    limit: Annotated[
        int, Query(ge=1, le=100, description="Số bản ghi tối đa trên một trang.")
    ] = 20,
) -> AccessLogPageOut:
    norm_from = _normalize_dt(from_at)
    norm_to = _normalize_dt(to_at)
    if norm_from is not None and norm_to is not None and norm_from > norm_to:
        raise RequestValidationError(
            [{"loc": ("query", "from"), "type": "value_error", "msg": "from must not be after to"}]
        )
    flt = AccessLogFilter(
        patient_id=patient_id,
        actor_id=actor_id,
        actor_role=actor_role,
        data_scope=data_scope,
        result=result,
        from_at=norm_from,
        to_at=norm_to,
        skip=skip,
        limit=limit,
    )
    page = list_access_logs_uc(uow, flt=flt, reader=SqlAccessLogReader(), names=UserNamesReader())
    response.headers["Cache-Control"] = "no-store"
    return AccessLogPageOut.from_page(page)
