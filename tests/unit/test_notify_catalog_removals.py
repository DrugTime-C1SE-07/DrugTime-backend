"""Thông báo thuốc bị gỡ khỏi danh mục (adhoc-20261210, AC4, AC6–AC8)."""

from contextlib import nullcontext
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

from drugtime.modules.adherence.application.notify_catalog_removals import (
    notify_catalog_removals,
)
from drugtime.modules.adherence.domain.alert import (
    CATALOG_REMOVED_PATIENT_TEXT,
    Alert,
    catalog_removal_dedupe_key,
)
from drugtime.modules.catalog.domain.medication import PendingRemovalAlert
from drugtime.notification_gateway.fcm import build_fcm_payload

REMOVED_AT = datetime(2026, 12, 10, 1, 0, tzinfo=UTC)
PATIENT = uuid4()
CAREGIVER = uuid4()


class FakeRemovals:
    """Hàng chờ trong bộ nhớ; `stopped` là người bệnh đã ngừng thuốc (không còn trong danh sách)."""

    def __init__(self, *removals, patients=None, broken=()):
        self.queue = list(removals)
        self.patients = patients if patients is not None else {r.id: [PATIENT] for r in removals}
        self.broken = set(broken)
        self.marked = []

    def pending(self, _uow, limit):
        return self.queue[:limit]

    def mark_notified(self, _uow, medication_id):
        self.marked.append(medication_id)
        self.queue = [r for r in self.queue if r.id != medication_id]

    def active_patients_of(self, _uow, medication_id):
        if medication_id in self.broken:
            raise RuntimeError("boom")
        return list(self.patients.get(medication_id, []))


class FakeCaregivers:
    def __init__(self, sharing=None):
        self.sharing = sharing if sharing is not None else {PATIENT: [CAREGIVER]}

    def sharing_caregivers(self, _uow, patient_id):
        return list(self.sharing.get(patient_id, []))


class FakeNotifications:
    def __init__(self):
        self.rows = {}

    def create_catalog_removal_alert(
        self, _uow, recipient_id, patient_id, dedupe_key, *, content, medication_name
    ):
        if dedupe_key in self.rows:
            return None
        self.rows[dedupe_key] = (recipient_id, patient_id, content, medication_name)
        return len(self.rows)


class FakeTokens:
    def android_tokens(self, _uow, user_ids):
        return [(u, f"token-{u}") for u in user_ids]

    def remove(self, _uow, tokens):
        pass


def _removal(med_id=7):
    return PendingRemovalAlert(med_id, "Thuốc A 500mg", REMOVED_AT)


def _run(removals, caregivers=None, notifications=None, notifier=None):
    notifier = notifier or Mock(send=Mock(return_value=[]))
    sent = notify_catalog_removals(
        lambda: nullcontext(SimpleNamespace(connection=Mock())),
        notifier,
        removals=removals,
        caregivers=caregivers or FakeCaregivers(),
        notifications=notifications or FakeNotifications(),
        tokens=FakeTokens(),
    )
    return sent, notifier


def test_removal_alert_recipients_patient_and_sharing_caregiver():
    notifications = FakeNotifications()
    removals = FakeRemovals(_removal())
    sent, notifier = _run(removals, notifications=notifications)

    assert sent == 2
    assert removals.marked == [7]
    recipients = {(r, p) for r, p, _, _ in notifications.rows.values()}
    assert recipients == {(PATIENT, PATIENT), (CAREGIVER, PATIENT)}
    assert {name for *_, name in notifications.rows.values()} == {"Thuốc A 500mg"}
    pushed = [call.args[0][0] for call in notifier.send.call_args_list]
    assert {a.recipient_id for a in pushed} == {PATIENT, CAREGIVER}
    assert all(a.data_type == "catalog_removed" for a in pushed)


def test_rerun_creates_no_duplicate_notification():
    notifications = FakeNotifications()
    _run(FakeRemovals(_removal()), notifications=notifications)
    # Cùng lần gỡ được đưa lại vào hàng chờ (ví dụ đánh dấu bị rollback): dedupe chặn bản trùng.
    sent, notifier = _run(FakeRemovals(_removal()), notifications=notifications)

    assert len(notifications.rows) == 2
    assert sent == 0
    notifier.send.assert_not_called()


def test_dedupe_key_changes_with_a_new_removal():
    later = datetime(2026, 12, 20, tzinfo=UTC)
    assert catalog_removal_dedupe_key(7, REMOVED_AT, PATIENT) != catalog_removal_dedupe_key(
        7, later, PATIENT
    )


def test_stopped_medication_gets_no_alert_but_is_marked():
    notifications = FakeNotifications()
    removals = FakeRemovals(_removal(), patients={7: []})
    sent, notifier = _run(removals, notifications=notifications)

    assert (sent, notifications.rows, removals.marked) == (0, {}, [7])
    notifier.send.assert_not_called()


def test_removal_alert_skips_revoked_caregiver():
    notifications = FakeNotifications()
    _run(FakeRemovals(_removal()), caregivers=FakeCaregivers({}), notifications=notifications)
    assert {r for r, *_ in notifications.rows.values()} == {PATIENT}


def test_dispatch_rechecks_permission_before_sending():
    """Consent bị rút giữa lúc tạo notification và lúc gửi: người thân không nhận push."""

    class RevokedAtSend(FakeCaregivers):
        calls = 0

        def sharing_caregivers(self, uow, patient_id):
            self.calls += 1
            return super().sharing_caregivers(uow, patient_id) if self.calls == 1 else []

    sent, notifier = _run(FakeRemovals(_removal()), caregivers=RevokedAtSend())
    pushed = [call.args[0][0].recipient_id for call in notifier.send.call_args_list]
    assert (sent, pushed) == (1, [PATIENT])


def test_failing_medication_does_not_block_the_next_one():
    removals = FakeRemovals(_removal(7), _removal(8), broken={7})
    sent, _ = _run(removals)
    assert removals.marked == [8]
    assert sent == 2


def test_catalog_removed_payload_is_generic():
    alert = Alert(
        notification_id=41,
        recipient_id=PATIENT,
        device_token="t",
        body=CATALOG_REMOVED_PATIENT_TEXT,
        patient_id=PATIENT,
        data_type="catalog_removed",
    )
    message = build_fcm_payload(alert)["message"]
    assert message["data"] == {"notification_id": "41", "type": "catalog_removed"}
    assert "Thuốc A" not in str(message)
    assert message["notification"]["body"] == CATALOG_REMOVED_PATIENT_TEXT


def test_family_alert_payload_unchanged_without_type():
    alert = Alert(notification_id=5, recipient_id=CAREGIVER, device_token="t")
    assert build_fcm_payload(alert)["message"]["data"] == {"notification_id": "5"}
