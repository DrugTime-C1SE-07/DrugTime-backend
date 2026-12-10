"""Giao diện công khai của adherence."""

from datetime import timedelta
from uuid import UUID

from drugtime.modules.adherence.adapters.inbound.http import router
from drugtime.modules.adherence.adapters.inbound.patient_dose_reminders_http import (
    router as reminder_router,
)
from drugtime.modules.adherence.adapters.outbound.other_modules import (
    AccessGuardAdapter,
    CatalogRemovalsAdapter,
    DeviceTokensAdapter,
    SchedulesAdapter,
)
from drugtime.modules.adherence.adapters.outbound.sql_adherence import (
    SqlDoseLogs,
    SqlNotifications,
    SqlPendingVerifications,
    SqlScanCursor,
    SqlSyncCheckpoints,
)
from drugtime.modules.adherence.adapters.outbound.sql_patient_dose_reminders import (
    SqlPatientDoseReminders,
)
from drugtime.modules.adherence.application import erase_user as _erase
from drugtime.modules.adherence.application import notify_catalog_removals as _notify_removals
from drugtime.modules.adherence.application import scan_missed_doses as _scan
from drugtime.modules.adherence.application.dispatch_patient_dose_reminders import (
    dispatch_reminders,
)
from drugtime.modules.adherence.application.ports import NotificationPort
from drugtime.modules.adherence.domain.alert import Alert, SyncRequest
from drugtime.modules.adherence.domain.dose import LATE_CONFIRMATION_WINDOW
from drugtime.modules.adherence.domain.patient_dose_reminder import (
    ReminderPush,
    ReminderTransportResult,
)
from drugtime.shared.clock import now
from drugtime.shared.config import get_settings
from drugtime.shared.uow import UnitOfWork

__all__ = [
    "notify_catalog_removals",
    "Alert",
    "NotificationPort",
    "SyncRequest",
    "eraser",
    "recorded_doses",
    "router",
    "scan_missed_doses",
    "ReminderPush",
    "ReminderTransportResult",
    "dispatch_patient_dose_reminders",
]

router.include_router(reminder_router)


def dispatch_patient_dose_reminders(uow_factory, *, notifier: NotificationPort) -> int:
    return dispatch_reminders(
        uow_factory,
        notifier=notifier,
        access=AccessGuardAdapter(),
        schedules=SchedulesAdapter(),
        doses=SqlDoseLogs(),
        tokens=DeviceTokensAdapter(),
        store=SqlPatientDoseReminders(),
    )


# Liều đã ghi, cho medication tính mốc hiệu lực khi sửa lịch; main.py nối vào medication.
recorded_doses = SqlDoseLogs()


def scan_missed_doses(uow_factory, *, notifier: NotificationPort) -> int:
    s = get_settings()
    grace = timedelta(minutes=s.missed_dose_grace_minutes)
    _scan.validate_grace(grace)
    access = AccessGuardAdapter()
    return _scan.scan_and_notify(
        uow_factory,
        notifier,
        dispatch_alerts=lambda alerts: _scan.dispatch_authorized(
            uow_factory, access, notifier, alerts
        ),
        now=now(),
        grace=grace,
        overlap=timedelta(minutes=s.missed_dose_overlap_minutes),
        cursor=SqlScanCursor(),
        schedules=SchedulesAdapter(),
        dose_logs=SqlDoseLogs(),
        access=access,
        tokens=DeviceTokensAdapter(),
        notifications=SqlNotifications(),
        checkpoints=SqlSyncCheckpoints(),
        pending=SqlPendingVerifications(LATE_CONFIRMATION_WINDOW),
    )


def notify_catalog_removals(uow_factory, *, notifier: NotificationPort) -> int:
    """Worker: thông báo thuốc đang dùng bị gỡ khỏi danh mục (QD-36)."""
    return _notify_removals.notify_catalog_removals(
        uow_factory,
        notifier,
        removals=CatalogRemovalsAdapter(),
        caregivers=AccessGuardAdapter(),
        notifications=SqlNotifications(),
        tokens=DeviceTokensAdapter(),
    )


class _Eraser:
    name = "adherence"

    def erase_user(self, uow: UnitOfWork, user_id: UUID) -> None:
        _erase.erase_user(
            uow,
            user_id,
            schedules=SchedulesAdapter(),
            dose_logs=SqlDoseLogs(),
            notifications=SqlNotifications(),
            checkpoints=SqlSyncCheckpoints(),
            pending=SqlPendingVerifications(LATE_CONFIRMATION_WINDOW),
            reminders=SqlPatientDoseReminders(),
        )


eraser = _Eraser()
