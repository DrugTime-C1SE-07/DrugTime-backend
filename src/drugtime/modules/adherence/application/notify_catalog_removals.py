"""Báo người bệnh và người thân khi thuốc đang dùng bị gỡ khỏi danh mục (QD-36, AC6–AC8).

Một cơ chế cho mọi nguồn gỡ (đồng bộ, duyệt lần đồng bộ chờ, admin gỡ tay): Worker đọc thuốc có
`removal_notified_at IS NULL`, tạo notification trong cùng transaction với việc đánh dấu đã báo,
rồi gửi push sau commit và kiểm quyền lại lúc gửi."""

import logging
from collections.abc import Callable
from contextlib import AbstractContextManager
from uuid import UUID

from sqlalchemy import text

from drugtime.modules.adherence.application.ports import (
    CatalogRemovalAlerts,
    CatalogRemovals,
    DeviceTokens,
    NotificationPort,
    SharingCaregivers,
)
from drugtime.modules.adherence.application.scan_missed_doses import _remove_unregistered
from drugtime.modules.adherence.domain.alert import (
    CATALOG_REMOVED_FAMILY_TEXT,
    CATALOG_REMOVED_PATIENT_TEXT,
    CATALOG_REMOVED_PUSH_TYPE,
    Alert,
    catalog_removal_dedupe_key,
)
from drugtime.shared.uow import UnitOfWork

log = logging.getLogger(__name__)

MAX_MEDICATIONS_PER_RUN = 50


def record_removal(
    uow: UnitOfWork,
    removal,
    *,
    removals: CatalogRemovals,
    caregivers: SharingCaregivers,
    notifications: CatalogRemovalAlerts,
    tokens: DeviceTokens,
) -> list[Alert]:
    """Tạo notification cho một thuốc bị gỡ và đánh dấu đã báo; trả push cần gửi sau commit."""
    created: list[tuple[UUID, UUID, int]] = []  # (người nhận, người bệnh, notification id)
    for patient_id in removals.active_patients_of(uow, removal.id):
        recipients = [patient_id, *caregivers.sharing_caregivers(uow, patient_id)]
        for recipient_id in dict.fromkeys(recipients):
            nid = notifications.create_catalog_removal_alert(
                uow,
                recipient_id,
                patient_id,
                catalog_removal_dedupe_key(removal.id, removal.removed_at, recipient_id),
                content=_text(recipient_id, patient_id),
                medication_name=removal.name,
            )
            if nid is not None:
                created.append((recipient_id, patient_id, nid))
    removals.mark_notified(uow, removal.id)
    if not created:
        return []
    device_tokens: dict[UUID, list[str]] = {}
    for user_id, token in tokens.android_tokens(uow, list({r for r, _, _ in created})):
        device_tokens.setdefault(user_id, []).append(token)
    return [
        Alert(
            notification_id=nid,
            recipient_id=recipient_id,
            device_token=token,
            body=_text(recipient_id, patient_id) if recipient_id == patient_id else Alert.body,
            patient_id=patient_id,
            data_type=CATALOG_REMOVED_PUSH_TYPE,
        )
        for recipient_id, patient_id, nid in created
        for token in device_tokens.get(recipient_id, [])
    ]


def _text(recipient_id: UUID, patient_id: UUID) -> str:
    if recipient_id == patient_id:
        return CATALOG_REMOVED_PATIENT_TEXT
    return CATALOG_REMOVED_FAMILY_TEXT


def may_receive(
    uow: UnitOfWork,
    alert: Alert,
    medication_id: int,
    *,
    removals: CatalogRemovals,
    caregivers: SharingCaregivers,
) -> bool:
    """Kiểm lại lúc gửi: người bệnh còn dùng thuốc, không chờ xóa; người thân còn được chia sẻ."""
    patients = removals.active_patients_of(uow, medication_id)
    if alert.patient_id not in patients:
        return False
    if alert.recipient_id == alert.patient_id:
        return True
    return alert.recipient_id in caregivers.sharing_caregivers(uow, alert.patient_id)


def notify_catalog_removals(
    uow_factory: Callable[[], AbstractContextManager[UnitOfWork]],
    notifier: NotificationPort,
    *,
    removals: CatalogRemovals,
    caregivers: SharingCaregivers,
    notifications: CatalogRemovalAlerts,
    tokens: DeviceTokens,
    limit: int = MAX_MEDICATIONS_PER_RUN,
) -> int:
    """Một transaction cho mỗi thuốc; lỗi một thuốc rollback riêng thuốc đó, lượt sau làm lại."""
    pending: list[tuple[int, Alert]] = []
    failed: set[int] = set()
    for _ in range(limit):
        removal = None
        try:
            with uow_factory() as uow:
                # Bỏ qua thuốc lỗi ở lượt này để một thuốc hỏng không chặn các thuốc sau.
                batch = [r for r in removals.pending(uow, len(failed) + 1) if r.id not in failed]
                if not batch:
                    break
                removal = batch[0]
                alerts = record_removal(
                    uow,
                    removal,
                    removals=removals,
                    caregivers=caregivers,
                    notifications=notifications,
                    tokens=tokens,
                )
        except Exception:
            if removal is None:
                raise  # không đọc được hàng chờ: để tick ghi lỗi bước này
            log.exception("catalog removal alert failed for medication %s", removal.id)
            failed.add(removal.id)
            continue
        pending.extend((removal.id, alert) for alert in alerts)
    return _dispatch(
        uow_factory, notifier, pending, removals=removals, caregivers=caregivers, tokens=tokens
    )


def _dispatch(uow_factory, notifier, pending, *, removals, caregivers, tokens) -> int:
    sent = 0
    unregistered: list[str] = []
    for medication_id, alert in pending:
        try:
            with uow_factory() as uow:
                uow.connection.execute(text("SET LOCAL lock_timeout = '5s'"))
                # Cùng khóa với luồng xóa tài khoản: không gửi chen giữa lúc xóa dữ liệu.
                uow.connection.execute(
                    text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                    {"key": f"account-deletion:{alert.patient_id}"},
                )
                if not may_receive(
                    uow, alert, medication_id, removals=removals, caregivers=caregivers
                ):
                    continue
                unregistered.extend(notifier.send([alert]) or [])
                sent += 1
        except Exception:
            log.warning("Push permission check or delivery failed; catalog removal alert skipped")
    if unregistered:
        _remove_unregistered(uow_factory, tokens, unregistered)
    return sent
