from uuid import UUID

from drugtime.modules.medication.application.ports import AccessGuard, Catalog
from drugtime.modules.medication.domain.user_medication import (
    CATALOG_NOT_FOUND,
    MedicationDetail,
    MedicationInfo,
)
from drugtime.shared.errors import NotFound
from drugtime.shared.uow import UnitOfWork


def search_patient_catalog(
    uow: UnitOfWork,
    *,
    caller_id: UUID,
    caller_is_admin: bool,
    patient_id: UUID,
    query: str,
    limit: int,
    access: AccessGuard,
    catalog: Catalog,
) -> list[MedicationInfo]:
    """Tìm thuốc trong danh mục dưới ngữ cảnh bệnh nhân; kiểm PEP trước khi tra danh mục."""
    access.authorize_read(uow, caller_id, caller_is_admin, patient_id)
    return catalog.search_medications(uow, query, limit)


def get_patient_catalog_detail(
    uow: UnitOfWork,
    *,
    caller_id: UUID,
    caller_is_admin: bool,
    patient_id: UUID,
    medication_id: int,
    access: AccessGuard,
    catalog: Catalog,
) -> MedicationDetail:
    """Xem chi tiết thuốc danh mục dưới ngữ cảnh bệnh nhân; kiểm PEP trước khi tra danh mục."""
    access.authorize_read(uow, caller_id, caller_is_admin, patient_id)
    detail = catalog.get_medication_detail(uow, medication_id)
    if detail is None:
        raise NotFound(CATALOG_NOT_FOUND)
    return detail
