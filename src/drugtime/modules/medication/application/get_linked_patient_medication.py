from uuid import UUID

from drugtime.modules.medication.application.get_medication import load_view
from drugtime.modules.medication.application.ports import AccessGuard, Catalog, UserMedications
from drugtime.modules.medication.domain.user_medication import NOT_FOUND, UserMedicationView
from drugtime.shared.errors import NotFound
from drugtime.shared.uow import UnitOfWork


def get_linked_patient_medication(
    uow: UnitOfWork,
    *,
    caller_id: UUID,
    caller_is_admin: bool,
    patient_id: UUID,
    user_medication_id: int,
    access: AccessGuard,
    catalog: Catalog,
    meds: UserMedications,
) -> UserMedicationView:
    """Xem chi tiết một thuốc của bệnh nhân sau khi qua PEP; thuốc không thuộc bệnh nhân trả 404."""
    access.authorize_read(uow, caller_id, caller_is_admin, patient_id)
    owner = meds.owner_of(uow, user_medication_id)
    if owner is None or owner != patient_id:
        raise NotFound(NOT_FOUND)
    return load_view(uow, user_medication_id, meds, catalog)
