from typing import Annotated

from fastapi import APIRouter, Body, Depends, Path, Query, status
from pydantic import BaseModel

from drugtime.modules.catalog.adapters.inbound.schemas import (
    ActiveIngredientPageOut,
    CatalogMedicationDetail,
    CatalogMedicationList,
    CatalogMedicationSummary,
    CatalogSyncRejectRequest,
    CatalogSyncRunList,
    CatalogSyncRunSummary,
    CatalogSyncTriggerRequest,
    CatalogSyncTriggerResponse,
    MedicationCreate,
    MedicationListResponse,
    MedicationResponse,
    MedicationUpdate,
)
from drugtime.modules.catalog.adapters.outbound import job_queue
from drugtime.modules.catalog.adapters.outbound.sql_active_ingredients import SqlActiveIngredients
from drugtime.modules.catalog.adapters.outbound.sql_catalog import SqlCatalog
from drugtime.modules.catalog.adapters.outbound.sql_sync_runs import SqlSyncRuns
from drugtime.modules.catalog.application.get_medication_detail import get_medication_detail
from drugtime.modules.catalog.application.list_active_ingredients import list_active_ingredients
from drugtime.modules.catalog.application.list_sync_runs import list_sync_runs
from drugtime.modules.catalog.application.review_sync_run import (
    approve_sync_run,
    reject_sync_run,
)
from drugtime.modules.catalog.application.search_medications import search_medications
from drugtime.modules.catalog.application.service import CatalogService
from drugtime.modules.catalog.application.trigger_sync import trigger_catalog_sync
from drugtime.modules.catalog.domain.sync_run import CatalogSyncSource, CatalogSyncStatus
from drugtime.modules.catalog.repository import CatalogSyncRepository
from drugtime.modules.identity import api as identity
from drugtime.shared.db import SqlUnitOfWork, get_uow

router = APIRouter(tags=["catalog"])

UowDep = Annotated[SqlUnitOfWork, Depends(get_uow)]
AdminDep = Annotated[identity.CurrentUser, Depends(identity.require_admin)]
CurrentUserDep = Annotated[identity.CurrentUser, Depends(identity.current_user)]


class ErrorDetail(BaseModel):
    detail: str


_ADMIN_RESPONSES = {
    401: {"model": ErrorDetail, "description": "Chưa xác thực"},
    403: {"model": ErrorDetail, "description": "Chỉ Admin (`admin_only`)"},
}
_ADMIN_ITEM_RESPONSES = {
    **_ADMIN_RESPONSES,
    404: {"model": ErrorDetail, "description": "Medication not found"},
}


# ============================================================================
# Mobile App / Tìm kiếm thuốc trong danh mục (K04)
# ============================================================================


@router.get(
    "/medications/search",
    response_model=CatalogMedicationList,
    responses={401: {"model": ErrorDetail, "description": "Chưa xác thực"}},
    operation_id="searchMedications",
)
@router.get(
    "/catalog/medications",
    response_model=CatalogMedicationList,
    responses={401: {"model": ErrorDetail, "description": "Chưa xác thực"}},
    operation_id="searchCatalogMedications",
)
def get_catalog_medications(
    q: str = Query(
        min_length=1,
        max_length=100,
        pattern=r"\S",
        description="Chuỗi tìm; phải có ít nhất một ký tự không phải khoảng trắng.",
    ),
    limit: int = Query(20, ge=1, le=50, description="Số kết quả tối đa."),
    uow: SqlUnitOfWork = Depends(get_uow),
    _user: identity.CurrentUser = Depends(identity.current_user),
) -> CatalogMedicationList:
    found = search_medications(uow, q, limit, SqlCatalog())
    return CatalogMedicationList(items=[CatalogMedicationSummary.from_domain(m) for m in found])


@router.get(
    "/catalog/medications/{id}",
    response_model=CatalogMedicationDetail,
    responses={
        401: {"model": ErrorDetail, "description": "Chưa xác thực"},
        404: {"model": ErrorDetail, "description": "`catalog_medication_not_found`"},
    },
    operation_id="getCatalogMedication",
)
def get_catalog_medication(
    id: Annotated[int, Path(ge=1, description="Id thuốc trong danh mục.")],
    uow: UowDep,
    _user: CurrentUserDep,
) -> CatalogMedicationDetail:
    """Thông tin danh mục của một thuốc cho màn "Thông tin thuốc" (adhoc-20261120)."""
    return CatalogMedicationDetail.from_domain(get_medication_detail(uow, id, SqlCatalog()))


@router.get(
    "/admin/catalog/sync-runs",
    response_model=CatalogSyncRunList,
    responses={
        401: {"model": ErrorDetail, "description": "Chưa xác thực"},
        403: {"model": ErrorDetail, "description": "Chỉ Admin"},
    },
    operation_id="listCatalogSyncRuns",
)
def get_catalog_sync_runs(
    source: Annotated[CatalogSyncSource | None, Query()] = None,
    status: Annotated[CatalogSyncStatus | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
    uow: SqlUnitOfWork = Depends(get_uow),
    _admin: identity.CurrentUser = Depends(identity.require_admin),
) -> CatalogSyncRunList:
    page = list_sync_runs(
        uow,
        SqlSyncRuns(),
        source=source,
        status=status,
        limit=limit,
        offset=offset,
    )
    return CatalogSyncRunList.from_domain(page)


@router.post(
    "/admin/catalog/sync",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=CatalogSyncTriggerResponse,
    responses={
        **_ADMIN_RESPONSES,
        409: {
            "model": ErrorDetail,
            "description": "Nguồn đang có lần đồng bộ `dang_chay` (`sync_already_running`) "
            "hoặc `cho_duyet` (`sync_pending_review`).",
        },
        503: {
            "model": ErrorDetail,
            "description": "Hàng đợi đồng bộ không khả dụng (`sync_queue_unavailable`)",
        },
    },
    operation_id="triggerCatalogSync",
    summary="Admin: Kích hoạt đồng bộ danh mục thuốc thủ công",
)
def post_catalog_sync(
    uow: UowDep,
    _admin: AdminDep,
    payload: Annotated[CatalogSyncTriggerRequest | None, Body()] = None,
) -> CatalogSyncTriggerResponse:
    source = CatalogSyncSource(payload.source if payload is not None else "dav_drugbank")
    job_id = trigger_catalog_sync(
        uow,
        source,
        is_running=CatalogSyncRepository().is_running,
        is_pending_review=CatalogSyncRepository().is_pending_review,
        enqueue=job_queue.enqueue_sync,
    )
    return CatalogSyncTriggerResponse(job_id=job_id, source=source, status="queued")


_REVIEW_RESPONSES = {
    **_ADMIN_RESPONSES,
    404: {"model": ErrorDetail, "description": "Không có lần đồng bộ này (`sync_run_not_found`)"},
    409: {
        "model": ErrorDetail,
        "description": "Lần đồng bộ không ở trạng thái `cho_duyet` "
        "(`sync_run_not_pending_review`)",
    },
}
RunIdPath = Annotated[int, Path(ge=1)]


@router.post(
    "/admin/catalog/sync-runs/{run_id}/approve",
    response_model=CatalogSyncRunSummary,
    responses=_REVIEW_RESPONSES,
    operation_id="approveCatalogSyncRun",
    summary="Admin: Duyệt lần đồng bộ đang chờ, áp dụng việc gỡ thuốc",
)
def approve_catalog_sync_run(
    run_id: RunIdPath, uow: UowDep, admin: AdminDep
) -> CatalogSyncRunSummary:
    run = approve_sync_run(
        uow, run_id, admin.id, runs=SqlSyncRuns(), removals=CatalogSyncRepository()
    )
    return CatalogSyncRunSummary.from_domain(run)


@router.post(
    "/admin/catalog/sync-runs/{run_id}/reject",
    response_model=CatalogSyncRunSummary,
    responses=_REVIEW_RESPONSES,
    operation_id="rejectCatalogSyncRun",
    summary="Admin: Từ chối lần đồng bộ đang chờ, không gỡ thuốc nào",
)
def reject_catalog_sync_run(
    run_id: RunIdPath, payload: CatalogSyncRejectRequest, uow: UowDep, admin: AdminDep
) -> CatalogSyncRunSummary:
    run = reject_sync_run(uow, run_id, admin.id, payload.reason, runs=SqlSyncRuns())
    return CatalogSyncRunSummary.from_domain(run)


# ============================================================================
# Admin Dashboard / CRUD danh mục thuốc (xóa mềm) (PB04, Task 2.13)
# ============================================================================


@router.post(
    "/admin/medications",
    response_model=MedicationResponse,
    status_code=status.HTTP_201_CREATED,
    responses=_ADMIN_RESPONSES,
    operation_id="createAdminMedication",
    summary="Admin: Thêm thuốc mới vào danh mục",
)
def create_medication(
    payload: MedicationCreate,
    uow: UowDep,
    _admin: AdminDep,
) -> MedicationResponse:
    return CatalogService(uow).create(payload)


@router.get(
    "/admin/medications",
    response_model=MedicationListResponse,
    responses=_ADMIN_RESPONSES,
    operation_id="listAdminMedications",
    summary="Admin: Danh sách thuốc phân trang, hỗ trợ tìm kiếm",
)
def list_medications_admin(
    uow: UowDep,
    _admin: AdminDep,
    q: Annotated[str | None, Query(max_length=100, description="Từ khóa tìm kiếm theo tên")] = None,
    skip: Annotated[int, Query(ge=0, description="Vị trí bắt đầu")] = 0,
    limit: Annotated[int, Query(ge=1, le=100, description="Số lượng bản ghi tối đa")] = 20,
) -> MedicationListResponse:
    items, total = CatalogService(uow).list(q=q, skip=skip, limit=limit)
    return MedicationListResponse(total=total, items=items)


@router.get(
    "/admin/medications/{med_id}",
    response_model=MedicationResponse,
    responses=_ADMIN_ITEM_RESPONSES,
    operation_id="getAdminMedication",
    summary="Admin: Chi tiết một thuốc trong danh mục",
)
def get_medication_admin(
    med_id: int,
    uow: UowDep,
    _admin: AdminDep,
) -> MedicationResponse:
    return CatalogService(uow).get(med_id)


@router.patch(
    "/admin/medications/{med_id}",
    response_model=MedicationResponse,
    responses=_ADMIN_ITEM_RESPONSES,
    operation_id="updateAdminMedication",
    summary="Admin: Cập nhật thông tin thuốc",
)
def update_medication_admin(
    med_id: int,
    payload: MedicationUpdate,
    uow: UowDep,
    _admin: AdminDep,
) -> MedicationResponse:
    return CatalogService(uow).update(med_id, payload)


@router.delete(
    "/admin/medications/{med_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=_ADMIN_ITEM_RESPONSES,
    operation_id="deleteAdminMedication",
    summary="Admin: Xóa mềm thuốc (đặt deleted_at)",
)
def delete_medication_admin(
    med_id: int,
    uow: UowDep,
    _admin: AdminDep,
) -> None:
    CatalogService(uow).soft_delete(med_id)
    return None


@router.post(
    "/admin/medications/{med_id}/restore",
    response_model=MedicationResponse,
    responses={
        **_ADMIN_ITEM_RESPONSES,
        409: {
            "model": ErrorDetail,
            "description": "Thuốc đã bị nguồn rút số đăng ký (`catalog_restore_not_allowed`)",
        },
    },
    operation_id="restoreAdminMedication",
    summary="Admin: Khôi phục thuốc đã bị gỡ khỏi danh mục",
)
def restore_medication_admin(
    med_id: Annotated[int, Path(ge=1)],
    uow: UowDep,
    _admin: AdminDep,
) -> MedicationResponse:
    return CatalogService(uow).restore(med_id)


# ============================================================================
# Admin Dashboard / Tra cứu hoạt chất để nhập quy tắc tương tác (PB05, Task 2.16)
# ============================================================================


@router.get(
    "/admin/active-ingredients",
    response_model=ActiveIngredientPageOut,
    responses={
        401: {"model": ErrorDetail, "description": "Chưa xác thực"},
        403: {"model": ErrorDetail, "description": "Chỉ Admin (`admin_only`)"},
    },
    operation_id="listActiveIngredients",
    summary="Admin: tra cứu hoạt chất trong danh mục",
)
def list_active_ingredients_admin(
    uow: UowDep,
    _admin: AdminDep,
    q: Annotated[str | None, Query(min_length=1, max_length=100)] = None,
    medication_id: Annotated[int | None, Query()] = None,
    skip: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> ActiveIngredientPageOut:
    page = list_active_ingredients(
        uow, SqlActiveIngredients(), q=q, medication_id=medication_id, skip=skip, limit=limit
    )
    return ActiveIngredientPageOut.from_domain(page)
