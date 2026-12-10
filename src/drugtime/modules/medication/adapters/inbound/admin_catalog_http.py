"""GET /admin/catalog/removed-medications (adhoc-20261210, AC11).

Served by this module because the per-entry patient count reads user_medications."""

from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field, computed_field

from drugtime.modules.catalog.api import CatalogStatus
from drugtime.modules.identity import api as identity
from drugtime.modules.medication.adapters.outbound.other_modules import RemovedCatalogAdapter
from drugtime.modules.medication.adapters.outbound.sql_medication import SqlMedication
from drugtime.modules.medication.application.list_removed_catalog_medications import (
    list_removed_catalog_medications,
)
from drugtime.shared.db import SqlUnitOfWork, get_uow

router = APIRouter(tags=["catalog"])


class ErrorDetail(BaseModel):
    detail: str


class RemovedMedication(BaseModel):
    """`MedicationResponse` of the admin catalog plus the patient count."""

    id: int
    name: str
    raw_active_ingredient: str | None
    strength_text: str | None
    dosage_form: str | None
    manufacturer_name: str | None
    manufacturer_country: str | None
    packaging_spec: str | None
    source: str | None
    source_ref: str | None
    deleted_at: datetime | None
    catalog_status: CatalogStatus
    active_patient_count: int = Field(ge=0)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def catalog_removed_at(self) -> datetime | None:
        return self.deleted_at


class RemovedMedicationList(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[RemovedMedication]
    total: int = Field(ge=0)


@router.get(
    "/admin/catalog/removed-medications",
    response_model=RemovedMedicationList,
    responses={
        401: {"model": ErrorDetail, "description": "Chưa xác thực"},
        403: {"model": ErrorDetail, "description": "Chỉ Admin (`admin_only`)"},
    },
    operation_id="listRemovedCatalogMedications",
    summary="Admin: Thuốc đã bị gỡ khỏi danh mục kèm số người bệnh đang dùng",
)
def list_removed_medications(
    uow: Annotated[SqlUnitOfWork, Depends(get_uow)],
    _admin: Annotated[identity.CurrentUser, Depends(identity.require_admin)],
    catalog_status: Annotated[
        Literal["rut_so_dang_ky", "khong_con_trong_nguon", "admin_go"] | None, Query()
    ] = None,
    skip: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> RemovedMedicationList:
    items, total = list_removed_catalog_medications(
        uow,
        catalog_status,
        skip,
        limit,
        catalog=RemovedCatalogAdapter(),
        counts=SqlMedication(),
    )
    return RemovedMedicationList(items=items, total=total)
