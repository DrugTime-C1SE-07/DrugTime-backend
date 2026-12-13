from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import UUID

from drugtime.modules.adherence.domain.dose import LATE_CONFIRMATION_WINDOW
from drugtime.shared.errors import Conflict, DomainError, Forbidden

VIETNAM = timezone(timedelta(hours=7))
COOLDOWN = timedelta(seconds=600)
RETENTION = timedelta(days=30)
# Caregivers may nudge only while the dose is late but not yet missed (QD-03 uong_tre band).
REMINDER_WINDOW_START = timedelta(minutes=30)
REMINDER_WINDOW_END = LATE_CONFIRMATION_WINDOW
MAX_REMINDERS_PER_OCCURRENCE = 3


@dataclass(frozen=True)
class ReminderCommand:
    client_uuid: UUID
    schedule_id: int
    scheduled_at: datetime


@dataclass(frozen=True)
class ReminderRecord:
    id: int
    sender_user_id: UUID
    patient_id: UUID
    schedule_id: int
    scheduled_at: datetime
    requested_at: datetime
    next_allowed_at: datetime
    status: str
    notification_id: int
    is_read: bool = False

    def matches(self, patient_id: UUID, cmd: ReminderCommand) -> bool:
        return (self.patient_id, self.schedule_id, self.scheduled_at) == (
            patient_id,
            cmd.schedule_id,
            cmd.scheduled_at,
        )


@dataclass(frozen=True)
class ReminderPush:
    reminder_id: int
    device_token: str


@dataclass(frozen=True)
class ReminderTransportResult:
    accepted: bool
    unregistered: bool = False


def validate_occurrence(context, patient_id, scheduled_at, now, *, sending):
    if context is None:
        raise DomainError("invalid_dose_occurrence")
    if context.patient_id != patient_id:
        raise Forbidden("khong_co_quyen")
    if scheduled_at.tzinfo is None:
        raise DomainError("invalid_dose_occurrence")
    local = scheduled_at.astimezone(VIETNAM)
    if (
        scheduled_at >= now
        or scheduled_at < now - RETENTION
        or local.time().replace(tzinfo=None) != context.intake_time
        or local.isoweekday() not in context.days_of_week
        or scheduled_at < context.effective_from
        or (context.ended_at is not None and scheduled_at >= context.ended_at)
    ):
        raise DomainError("invalid_dose_occurrence")
    if sending and context.unavailable:
        raise Conflict("dose_unavailable")


def reminder_window(scheduled_at: datetime) -> tuple[datetime, datetime]:
    return scheduled_at + REMINDER_WINDOW_START, scheduled_at + REMINDER_WINDOW_END


def check_reminder_window(scheduled_at: datetime, now: datetime) -> None:
    """Both bounds are inclusive; past the end the dose is history only (bo_lo)."""
    start, end = reminder_window(scheduled_at)
    if now < start:
        raise DomainError("reminder_window_not_open")
    if now > end:
        raise DomainError("reminder_window_closed")
