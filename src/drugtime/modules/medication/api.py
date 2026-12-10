"""Giao diện công khai của medication."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, time
from uuid import UUID

from fastapi import APIRouter

from drugtime.modules.catalog import api as catalog
from drugtime.modules.medication.adapters.inbound.admin_catalog_http import (
    router as _admin_catalog_router,
)
from drugtime.modules.medication.adapters.inbound.health_setup_http import (
    router as _health_setup_router,
)
from drugtime.modules.medication.adapters.inbound.http import (
    patients_router,
    set_health_change_hook,
    set_recorded_doses,
)
from drugtime.modules.medication.adapters.inbound.http import router as _medications_router
from drugtime.modules.medication.adapters.inbound.profile_http import router as _profile_router
from drugtime.modules.medication.adapters.outbound.other_modules import (
    CatalogAdapter,
    ConditionCatalogAdapter,
)
from drugtime.modules.medication.adapters.outbound.sql_medication import SqlMedication
from drugtime.modules.medication.adapters.outbound.sql_user_conditions import SqlUserConditions
from drugtime.modules.medication.application.ports import RecordedDoses
from drugtime.modules.medication.domain.schedule import DoseOccurrence
from drugtime.modules.medication.domain.user_medication import PatientMedicationRef
from drugtime.shared.uow import UnitOfWork

__all__ = [
    "alert_context",
    "DoseOccurrence",
    "PatientMedicationRef",
    "RecordedDoses",
    "configure",
    "eraser",
    "occurrences_between",
    "patient_condition_names",
    "pending_catalog_removals",
    "mark_catalog_removal_notified",
    "active_patients_of",
    "patient_medication_ref",
    "patient_medication_refs",
    "router",
    "schedule_ids_of",
    "schedule_owner",
    "reminder_context",
    "ReminderOccurrenceContext",
]


# /medications và /patients/{id}/schedules (task 2.04), main.py include một router.
router = APIRouter()
router.include_router(_medications_router)
router.include_router(patients_router)
router.include_router(_profile_router)
router.include_router(_health_setup_router)
router.include_router(_admin_catalog_router)


def configure(
    *,
    recorded_doses: RecordedDoses,
    on_health_change: Callable[[UUID], None] | None = None,
) -> None:
    """Composition root nối port mà module khác hiện thực (task 2.04, 6.01)."""
    set_recorded_doses(recorded_doses)
    set_health_change_hook(on_health_change)


def alert_context(uow: UnitOfWork, schedule_id: int, patient_id: UUID) -> str | None:
    """Medication name for an occurrence owned by this patient; no guessed fallback."""
    medication_id = SqlMedication().alert_medication_id(uow, schedule_id, patient_id)
    if medication_id is None:
        return None
    # Lịch cũ vẫn cần tên thuốc đã soft-delete; đọc catalog qua adapter của module.
    medication = CatalogAdapter().get_medication(uow, medication_id, include_deleted=True)
    return None if medication is None else medication.name


def schedule_owner(uow: UnitOfWork, schedule_id: int) -> UUID | None:
    return SqlMedication().schedule_owner(uow, schedule_id)


def schedule_ids_of(uow: UnitOfWork, user_id: UUID) -> list[int]:
    return SqlMedication().schedule_ids_of(uow, user_id)


def occurrences_between(uow: UnitOfWork, start: datetime, end: datetime) -> list[DoseOccurrence]:
    return SqlMedication().occurrences_between(uow, start, end)


def patient_medication_refs(uow: UnitOfWork, patient_id: UUID) -> list[PatientMedicationRef]:
    """Thuốc đang dùng của người bệnh, id tăng dần. Người gọi phải kiểm quyền trước."""
    return SqlMedication().medication_refs(uow, patient_id)


def patient_medication_ref(
    uow: UnitOfWork, patient_id: UUID, user_medication_id: int
) -> PatientMedicationRef | None:
    """Thuốc chưa xoá của đúng người bệnh, kể cả đã ngừng; None nếu không thuộc người này."""
    return SqlMedication().medication_ref(uow, patient_id, user_medication_id)


def pending_catalog_removals(uow: UnitOfWork, limit: int) -> list[catalog.PendingRemovalAlert]:
    """Worker: removed catalog entries whose patients still need a notification (QD-36)."""
    return catalog.pending_removal_alerts(uow, limit)


def mark_catalog_removal_notified(uow: UnitOfWork, medication_id: int) -> None:
    catalog.mark_removal_notified(uow, medication_id)


def active_patients_of(uow: UnitOfWork, medication_id: int) -> list[UUID]:
    """Patients still taking a catalog medication; accounts pending deletion are left out."""
    return SqlMedication().active_patients_of(uow, medication_id)


def patient_condition_names(uow: UnitOfWork, patient_id: UUID) -> list[str]:
    """Tên bệnh nền trong hồ sơ, sắp theo tên. Người gọi phải kiểm quyền trước (task 4.26)."""
    ids = sorted({link.condition_id for link in SqlUserConditions().list(uow, patient_id)})
    names = ConditionCatalogAdapter().names(uow, ids) if ids else {}
    return sorted(names[i] for i in ids if i in names)


class _Eraser:
    name = "medication"

    def erase_user(self, uow: UnitOfWork, user_id: UUID) -> None:
        SqlMedication().erase(uow, user_id)


eraser = _Eraser()


@dataclass(frozen=True)
class ReminderOccurrenceContext:
    patient_id: UUID
    intake_time: time
    days_of_week: tuple[int, ...]
    effective_from: datetime
    ended_at: datetime | None
    unavailable: bool


def reminder_context(
    uow: UnitOfWork, schedule_id: int, *, lock=False
) -> ReminderOccurrenceContext | None:
    """Bounded, locked context; caller must authorize patient before consuming it."""
    row = SqlMedication().reminder_context(uow, schedule_id, lock=lock)
    if row is None:
        return None
    return ReminderOccurrenceContext(
        row.user_id,
        row.intake_time,
        tuple(row.days_of_week),
        row.effective_from,
        row.ended_at,
        row.deleted_at is not None
        or row.medication_ended_at is not None
        or row.ended_at is not None,
    )
