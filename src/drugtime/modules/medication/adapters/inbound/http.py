from collections.abc import Callable, Iterator
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from fastapi.security import HTTPBearer
from pydantic import BaseModel

from drugtime.modules.identity import api as identity
from drugtime.modules.medication.adapters.inbound.schemas import (
    CatalogMedicationDetail,
    CatalogMedicationList,
    CatalogMedicationSummary,
    MedicationScheduleCreate,
    MedicationScheduleUpdate,
    PatientMedicationList,
    PatientSchedule,
    PatientScheduleList,
    UserMedication,
    UserMedicationCreate,
    UserMedicationList,
    UserMedicationUpdate,
)
from drugtime.modules.medication.adapters.outbound.other_modules import (
    AccessGuardAdapter,
    CatalogAdapter,
)
from drugtime.modules.medication.adapters.outbound.sql_medication import SqlMedication
from drugtime.modules.medication.application.create_medication import create_medication
from drugtime.modules.medication.application.delete_medication import delete_medication
from drugtime.modules.medication.application.get_linked_patient_medication import (
    get_linked_patient_medication,
)
from drugtime.modules.medication.application.get_medication import get_medication
from drugtime.modules.medication.application.list_linked_patient_medications import (
    list_linked_patient_medications,
)
from drugtime.modules.medication.application.list_medications import list_medications
from drugtime.modules.medication.application.list_patient_schedules import (
    list_patient_schedules,
)
from drugtime.modules.medication.application.lookup_patient_catalog import (
    get_patient_catalog_detail,
    search_patient_catalog,
)
from drugtime.modules.medication.application.manage_schedules import (
    add_schedule,
    remove_schedule,
    update_schedule,
)
from drugtime.modules.medication.application.ports import RecordedDoses
from drugtime.modules.medication.application.update_medication import update_medication
from drugtime.shared.db import SqlUnitOfWork, get_uow, post_commit, unit_of_work
from drugtime.shared.errors import (
    DomainError,
    Forbidden,
    NotFound,
    ServiceUnavailable,
    Unauthorized,
)

router = APIRouter(prefix="/medications", tags=["medication"])
patients_router = APIRouter(prefix="/patients", tags=["medication"])

# Port liều đã ghi (hiện thực ở adherence), do composition root nối qua medication.api.configure.
_recorded_doses: RecordedDoses | None = None
_on_health_change: Callable[[UUID], None] | None = None


def set_recorded_doses(port: RecordedDoses) -> None:
    global _recorded_doses
    _recorded_doses = port


def set_health_change_hook(fn: Callable[[UUID], None] | None) -> None:
    global _on_health_change
    _on_health_change = fn


def notify_health_change(user_id: UUID) -> None:
    if _on_health_change is not None:
        _on_health_change(user_id)


def recorded_doses() -> RecordedDoses:
    """Chưa nối thì lỗi, không âm thầm bỏ qua mốc hiệu lực theo liều xác nhận sớm (QD-16)."""
    if _recorded_doses is None:
        raise RuntimeError("medication.configure(recorded_doses=...) chưa được gọi")
    return _recorded_doses


class ErrorDetail(BaseModel):
    detail: str


_ERRORS = {
    401: {"model": ErrorDetail, "description": "Chưa xác thực"},
    403: {"model": ErrorDetail, "description": "khong_co_quyen | consent_revoked"},
}
_NOT_FOUND = {404: {"model": ErrorDetail, "description": "user_medication_not_found"}}
_UNPROCESSABLE = {
    422: {
        "description": "ValidationError, hoặc ErrorDetail với catalog_medication_not_found | "
        "medication_rule_violation | medication_stopped"
    }
}
_SCHEDULE_NOT_FOUND = {
    404: {
        "model": ErrorDetail,
        "description": "user_medication_not_found | medication_schedule_not_found",
    }
}
_SCHEDULE_UNPROCESSABLE = {
    422: {
        "description": "ValidationError, hoặc ErrorDetail với medication_stopped | "
        "medication_rule_violation | schedule_time_conflict | schedule_limit_reached | "
        "last_schedule_not_removable"
    }
}
MedicationId = Path(ge=1, description="Id thuốc của người bệnh (UserMedication.id)")
ScheduleId = Path(ge=1, description="Id lịch đang mở của thuốc (MedicationSchedule.id)")


@router.get(
    "",
    response_model=UserMedicationList,
    responses=_ERRORS,
    operation_id="listUserMedications",
)
def get_user_medications(
    uow: SqlUnitOfWork = Depends(get_uow),
    user: identity.CurrentUser = Depends(identity.current_user),
) -> UserMedicationList:
    views = list_medications(
        uow,
        caller_id=user.id,
        caller_is_admin=user.is_admin,
        access=AccessGuardAdapter(),
        catalog=CatalogAdapter(),
        meds=SqlMedication(),
    )
    return UserMedicationList(items=[UserMedication.from_view(v) for v in views])


@router.post(
    "",
    status_code=201,
    response_model=UserMedication,
    responses={
        200: {"model": UserMedication, "description": "Gửi lại với client_uuid đã dùng"},
        **_ERRORS,
        404: {
            "model": ErrorDetail,
            "description": "user_medication_not_found: gửi lại client_uuid của thuốc đã xoá",
        },
        **_UNPROCESSABLE,
    },
    operation_id="createUserMedication",
)
def post_medication(
    body: UserMedicationCreate,
    response: Response,
    uow: SqlUnitOfWork = Depends(get_uow),
    user: identity.CurrentUser = Depends(identity.current_user),
) -> UserMedication:
    view, created = create_medication(
        uow,
        caller_id=user.id,
        caller_is_admin=user.is_admin,
        cmd=body.to_domain(),
        access=AccessGuardAdapter(),
        catalog=CatalogAdapter(),
        meds=SqlMedication(),
    )
    if created:
        post_commit(uow, lambda uid=user.id: notify_health_change(uid))
    response.status_code = 201 if created else 200
    response.headers["Location"] = f"/medications/{view.record.id}"
    return UserMedication.from_view(view)


@router.get(
    "/{id}",
    response_model=UserMedication,
    responses={**_ERRORS, **_NOT_FOUND},
    operation_id="getUserMedication",
)
def get_user_medication(
    id: int = MedicationId,
    uow: SqlUnitOfWork = Depends(get_uow),
    user: identity.CurrentUser = Depends(identity.current_user),
) -> UserMedication:
    view = get_medication(
        uow,
        caller_id=user.id,
        caller_is_admin=user.is_admin,
        user_medication_id=id,
        access=AccessGuardAdapter(),
        catalog=CatalogAdapter(),
        meds=SqlMedication(),
    )
    return UserMedication.from_view(view)


@router.patch(
    "/{id}",
    response_model=UserMedication,
    responses={**_ERRORS, **_NOT_FOUND, **_UNPROCESSABLE},
    operation_id="updateUserMedication",
)
def patch_user_medication(
    body: UserMedicationUpdate,
    id: int = MedicationId,
    uow: SqlUnitOfWork = Depends(get_uow),
    user: identity.CurrentUser = Depends(identity.current_user),
    recorded: RecordedDoses = Depends(recorded_doses),
) -> UserMedication:
    view = update_medication(
        uow,
        caller_id=user.id,
        caller_is_admin=user.is_admin,
        user_medication_id=id,
        changes=body.to_domain(),
        access=AccessGuardAdapter(),
        catalog=CatalogAdapter(),
        meds=SqlMedication(),
        recorded=recorded,
    )
    post_commit(uow, lambda uid=user.id: notify_health_change(uid))
    return UserMedication.from_view(view)


@router.delete(
    "/{id}",
    status_code=204,
    response_class=Response,
    responses={**_ERRORS, **_NOT_FOUND},
    operation_id="deleteUserMedication",
)
def delete_user_medication(
    id: int = MedicationId,
    uow: SqlUnitOfWork = Depends(get_uow),
    user: identity.CurrentUser = Depends(identity.current_user),
    recorded: RecordedDoses = Depends(recorded_doses),
) -> Response:
    delete_medication(
        uow,
        caller_id=user.id,
        caller_is_admin=user.is_admin,
        user_medication_id=id,
        access=AccessGuardAdapter(),
        meds=SqlMedication(),
        recorded=recorded,
    )
    post_commit(uow, lambda uid=user.id: notify_health_change(uid))
    return Response(status_code=204)


# --- Lịch uống (task 2.04) -----------------------------------------------------------------


@router.post(
    "/{id}/schedules",
    status_code=201,
    response_model=UserMedication,
    responses={**_ERRORS, **_NOT_FOUND, **_SCHEDULE_UNPROCESSABLE},
    operation_id="addMedicationSchedule",
)
def post_medication_schedule(
    body: MedicationScheduleCreate,
    id: int = MedicationId,
    uow: SqlUnitOfWork = Depends(get_uow),
    user: identity.CurrentUser = Depends(identity.current_user),
    recorded: RecordedDoses = Depends(recorded_doses),
) -> UserMedication:
    view = add_schedule(
        uow,
        caller_id=user.id,
        caller_is_admin=user.is_admin,
        user_medication_id=id,
        intake_time=body.to_time(),
        reminder_enabled=body.reminder_enabled,
        access=AccessGuardAdapter(),
        catalog=CatalogAdapter(),
        meds=SqlMedication(),
        recorded=recorded,
    )
    return UserMedication.from_view(view)


@router.patch(
    "/{id}/schedules/{schedule_id}",
    response_model=UserMedication,
    responses={**_ERRORS, **_SCHEDULE_NOT_FOUND, **_SCHEDULE_UNPROCESSABLE},
    operation_id="updateMedicationSchedule",
)
def patch_medication_schedule(
    body: MedicationScheduleUpdate,
    id: int = MedicationId,
    schedule_id: int = ScheduleId,
    uow: SqlUnitOfWork = Depends(get_uow),
    user: identity.CurrentUser = Depends(identity.current_user),
    recorded: RecordedDoses = Depends(recorded_doses),
) -> UserMedication:
    view = update_schedule(
        uow,
        caller_id=user.id,
        caller_is_admin=user.is_admin,
        user_medication_id=id,
        schedule_id=schedule_id,
        intake_time=body.to_time(),
        reminder_enabled=body.reminder_enabled,
        access=AccessGuardAdapter(),
        catalog=CatalogAdapter(),
        meds=SqlMedication(),
        recorded=recorded,
    )
    return UserMedication.from_view(view)


@router.delete(
    "/{id}/schedules/{schedule_id}",
    response_model=UserMedication,
    responses={**_ERRORS, **_SCHEDULE_NOT_FOUND, **_SCHEDULE_UNPROCESSABLE},
    operation_id="removeMedicationSchedule",
)
def delete_medication_schedule(
    id: int = MedicationId,
    schedule_id: int = ScheduleId,
    uow: SqlUnitOfWork = Depends(get_uow),
    user: identity.CurrentUser = Depends(identity.current_user),
    recorded: RecordedDoses = Depends(recorded_doses),
) -> UserMedication:
    view = remove_schedule(
        uow,
        caller_id=user.id,
        caller_is_admin=user.is_admin,
        user_medication_id=id,
        schedule_id=schedule_id,
        access=AccessGuardAdapter(),
        catalog=CatalogAdapter(),
        meds=SqlMedication(),
        recorded=recorded,
    )
    return UserMedication.from_view(view)


class PatientMedicationRoute(APIRoute):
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
        except (Forbidden, Unauthorized, DomainError, ServiceUnavailable) as exc:
            status = {
                Forbidden: 403,
                Unauthorized: 401,
                NotFound: 404,
                DomainError: 422,
                ServiceUnavailable: 503,
            }.get(type(exc), 422)
            await JSONResponse(
                {"detail": str(exc)}, status_code=status, headers={"Cache-Control": "no-store"}
            )(scope, receive, send)
        except Exception:
            await JSONResponse(
                {"detail": "service_unavailable"},
                status_code=503,
                headers={"Cache-Control": "no-store"},
            )(scope, receive, send)


def get_patient_medication_uow() -> Iterator[SqlUnitOfWork]:
    try:
        with unit_of_work() as uow:
            yield uow
    except (Forbidden, Unauthorized, DomainError, RequestValidationError):
        raise
    except Exception as exc:
        raise ServiceUnavailable("service_unavailable") from exc


PatientMedicationUow = Annotated[
    SqlUnitOfWork, Depends(get_patient_medication_uow, scope="function")
]


_patient_medications = APIRouter(route_class=PatientMedicationRoute)


@_patient_medications.get(
    "/{patient_id}/schedules",
    response_model=PatientScheduleList,
    responses={
        **_ERRORS,
        422: {"description": "ValidationError (patient_id, limit) | ErrorDetail invalid_cursor"},
        503: {"model": ErrorDetail},
    },
    operation_id="listPatientSchedules",
    openapi_extra={"x-health-scope": "danh_sach_thuoc", "x-health-audit-self": False},
    dependencies=[
        Depends(HTTPBearer(auto_error=False, scheme_name="bearerAuth", bearerFormat="JWT"))
    ],
)
def get_patient_schedules(
    patient_id: UUID,
    uow: PatientMedicationUow,
    user: Annotated[identity.CurrentUser, Depends(identity.current_user)],
    limit: int = Query(100, ge=1, le=200, description="Số lịch tối đa của trang."),
    # Kiểu str, mặc định None: không gửi được chấp nhận, gửi chuỗi rỗng bị 422 (như contract).
    cursor: str = Query(None, min_length=1, max_length=200, description="next_cursor trang trước."),
) -> PatientScheduleList:
    page = list_patient_schedules(
        uow,
        caller_id=user.id,
        caller_is_admin=user.is_admin,
        patient_id=patient_id,
        limit=limit,
        cursor=cursor,
        access=AccessGuardAdapter(),
        catalog=CatalogAdapter(),
        meds=SqlMedication(),
    )
    return PatientScheduleList(
        items=[PatientSchedule.from_view(v) for v in page.items], next_cursor=page.next_cursor
    )


@_patient_medications.get(
    "/{patient_id}/medications",
    response_model=PatientMedicationList,
    operation_id="listLinkedPatientMedications",
    responses={
        **_ERRORS,
        422: {"description": "invalid_cursor | ValidationError"},
        503: {"model": ErrorDetail},
    },
    openapi_extra={"x-health-scope": "danh_sach_thuoc", "x-health-audit-self": True},
    dependencies=[
        Depends(HTTPBearer(auto_error=False, scheme_name="bearerAuth", bearerFormat="JWT"))
    ],
)
def get_linked_patient_medications(
    patient_id: UUID,
    uow: PatientMedicationUow,
    user: Annotated[identity.CurrentUser, Depends(identity.current_user)],
    limit: int = Query(100, ge=1, le=200),
    cursor: str | None = Query(None, min_length=1, max_length=200),
):
    page = list_linked_patient_medications(
        uow,
        caller_id=user.id,
        caller_is_admin=user.is_admin,
        patient_id=patient_id,
        limit=limit,
        cursor=cursor,
        access=AccessGuardAdapter(audit_self=True),
        catalog=CatalogAdapter(),
        meds=SqlMedication(),
    )
    return PatientMedicationList(
        items=[UserMedication.from_view(v) for v in page.items],
        next_cursor=page.next_cursor,
    )


@_patient_medications.get(
    "/{patient_id}/medications/{id}",
    response_model=UserMedication,
    operation_id="getLinkedPatientMedication",
    responses={
        **_ERRORS,
        **_NOT_FOUND,
        422: {"description": "ValidationError"},
        503: {"model": ErrorDetail},
    },
    openapi_extra={"x-health-scope": "danh_sach_thuoc", "x-health-audit-self": True},
    dependencies=[
        Depends(HTTPBearer(auto_error=False, scheme_name="bearerAuth", bearerFormat="JWT"))
    ],
)
def get_linked_patient_medication_route(
    patient_id: UUID,
    id: Annotated[int, Path(ge=1, description="Id thuốc của người bệnh (UserMedication.id)")],
    user: Annotated[identity.CurrentUser, Depends(identity.current_user)],
    uow: PatientMedicationUow,
) -> UserMedication:
    view = get_linked_patient_medication(
        uow,
        caller_id=user.id,
        caller_is_admin=user.is_admin,
        patient_id=patient_id,
        user_medication_id=id,
        access=AccessGuardAdapter(audit_self=True),
        catalog=CatalogAdapter(),
        meds=SqlMedication(),
    )
    return UserMedication.from_view(view)


@_patient_medications.get(
    "/{patient_id}/catalog/medications",
    response_model=CatalogMedicationList,
    operation_id="searchPatientCatalogMedications",
    responses={
        **_ERRORS,
        422: {"description": "ValidationError"},
        503: {"model": ErrorDetail},
    },
    openapi_extra={"x-health-scope": "danh_sach_thuoc", "x-health-audit-self": True},
    dependencies=[
        Depends(HTTPBearer(auto_error=False, scheme_name="bearerAuth", bearerFormat="JWT"))
    ],
)
def search_patient_catalog_medications_route(
    patient_id: UUID,
    user: Annotated[identity.CurrentUser, Depends(identity.current_user)],
    uow: PatientMedicationUow,
    q: str = Query(
        min_length=1,
        max_length=100,
        pattern=r"\S",
        description="Chuỗi tìm; phải có ít nhất một ký tự không phải khoảng trắng.",
    ),
    limit: int = Query(20, ge=1, le=50, description="Số kết quả tối đa."),
) -> CatalogMedicationList:
    found = search_patient_catalog(
        uow,
        caller_id=user.id,
        caller_is_admin=user.is_admin,
        patient_id=patient_id,
        query=q,
        limit=limit,
        access=AccessGuardAdapter(audit_self=True),
        catalog=CatalogAdapter(),
    )
    return CatalogMedicationList(items=[CatalogMedicationSummary.from_info(m) for m in found])


@_patient_medications.get(
    "/{patient_id}/catalog/medications/{id}",
    response_model=CatalogMedicationDetail,
    operation_id="getPatientCatalogMedication",
    responses={
        **_ERRORS,
        404: {"model": ErrorDetail, "description": "catalog_medication_not_found"},
        422: {"description": "ValidationError"},
        503: {"model": ErrorDetail},
    },
    openapi_extra={"x-health-scope": "danh_sach_thuoc", "x-health-audit-self": True},
    dependencies=[
        Depends(HTTPBearer(auto_error=False, scheme_name="bearerAuth", bearerFormat="JWT"))
    ],
)
def get_patient_catalog_medication_route(
    patient_id: UUID,
    id: Annotated[int, Path(ge=1, description="Id thuốc trong danh mục.")],
    user: Annotated[identity.CurrentUser, Depends(identity.current_user)],
    uow: PatientMedicationUow,
) -> CatalogMedicationDetail:
    detail = get_patient_catalog_detail(
        uow,
        caller_id=user.id,
        caller_is_admin=user.is_admin,
        patient_id=patient_id,
        medication_id=id,
        access=AccessGuardAdapter(audit_self=True),
        catalog=CatalogAdapter(),
    )
    return CatalogMedicationDetail.from_domain(detail)


patients_router.include_router(_patient_medications)
