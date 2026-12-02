"""Read-only use case for Admin PDPL inspection of access_logs."""

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from drugtime.modules.access.application.ports import AccessLogReader, UserNames
from drugtime.modules.access.domain.log_entry import (
    AccessLogFilter,
    AccessLogPage,
    AccessLogView,
)
from drugtime.shared.config import get_settings
from drugtime.shared.uow import UnitOfWork


def _vn_tz() -> ZoneInfo:
    return ZoneInfo(get_settings().timezone)


def _to_vn_time(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(_vn_tz())


def list_access_logs(
    uow: UnitOfWork,
    *,
    flt: AccessLogFilter,
    reader: AccessLogReader,
    names: UserNames,
) -> AccessLogPage:
    """List access logs ordered by newest first, formatted in Asia/Ho_Chi_Minh (+07:00)."""
    entries, total = reader.list_logs(uow, flt)
    if not entries:
        return AccessLogPage(items=[], total=total)

    user_ids = list(
        dict.fromkeys(
            uid for entry in entries for uid in (entry.actor_user_id, entry.patient_user_id)
        )
    )
    resolved = names.get(uow, user_ids)
    items = [
        AccessLogView(
            id=entry.id,
            actor_user_id=entry.actor_user_id,
            actor_name=resolved.get(entry.actor_user_id) or None,
            actor_role=entry.actor_role,
            patient_user_id=entry.patient_user_id,
            patient_name=resolved.get(entry.patient_user_id) or None,
            data_scope=entry.data_scope,
            result=entry.result,
            rejection_reason=entry.rejection_reason,
            accessed_at=_to_vn_time(entry.accessed_at),
        )
        for entry in entries
    ]
    return AccessLogPage(items=items, total=total)
