from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

from drugtime.modules.catalog import api
from drugtime.modules.catalog.application.scheduling import SYNC_INTERVAL, is_sync_due
from drugtime.modules.catalog.service import run_sync

NOW = datetime(2026, 10, 5, 4, 0, tzinfo=UTC)


class FakeRepository:
    def __init__(self, *, running=False, last_success_at=None, run_id=1, pending=False):
        self.running = running
        self.pending = pending
        self.last_success = last_success_at
        self.run_id = run_id

    def is_running(self, _uow, _source):
        return self.running

    def is_pending_review(self, _uow, _source):
        return self.pending

    def latest_success_at(self, _uow, _source):
        return self.last_success

    def start_run(self, _uow, _source, _triggered_by):
        return self.run_id


@contextmanager
def fake_uow():
    yield object()


def test_sync_due_when_no_successful_run():
    assert is_sync_due(None, NOW)


def test_sync_due_at_exactly_seven_days():
    assert is_sync_due(NOW - SYNC_INTERVAL, NOW)


def test_sync_not_due_before_seven_days():
    assert not is_sync_due(NOW - SYNC_INTERVAL + timedelta(seconds=1), NOW)


def test_sync_policy_rejects_naive_datetimes():
    naive = datetime(2026, 10, 5, 4, 0)
    try:
        is_sync_due(None, naive)
    except ValueError as exc:
        assert str(exc) == "now must be timezone-aware"
    else:
        raise AssertionError("naive datetime must be rejected")


def test_sync_if_due_enqueues_scheduler_task_once():
    sent = []

    result = api.sync_if_due(
        fake_uow,
        repository=FakeRepository(last_success_at=NOW - SYNC_INTERVAL),
        enqueue=lambda source, **kwargs: sent.append((source, kwargs)) or "job-1",
        now_fn=lambda: NOW,
    )

    assert result == "job-1"
    assert sent == [("dav_drugbank", {"triggered_by": "scheduler"})]


def test_sync_if_due_skips_when_not_due():
    sent = []

    result = api.sync_if_due(
        fake_uow,
        repository=FakeRepository(last_success_at=NOW - timedelta(days=1)),
        enqueue=lambda *args, **kwargs: sent.append((args, kwargs)),
        now_fn=lambda: NOW,
    )

    assert result is None
    assert sent == []


def test_sync_if_due_skips_when_source_is_running():
    sent = []

    result = api.sync_if_due(
        fake_uow,
        repository=FakeRepository(running=True),
        enqueue=lambda *args, **kwargs: sent.append((args, kwargs)),
        now_fn=lambda: NOW,
    )

    assert result is None
    assert sent == []


def test_run_sync_stops_when_running_slot_is_not_acquired():
    fetched = []

    run_sync(
        fake_uow,
        source="dav_drugbank",
        fetch=lambda: fetched.append(True) or [],
        parse=lambda _payload: [],
        repository=FakeRepository(run_id=None),
    )

    assert fetched == []


def test_sync_if_due_allows_enqueue_when_no_active_lock():
    """Repository.is_running checks pg_locks; an orphan row without lock does not block enqueue."""
    from drugtime.modules.catalog.repository import CatalogSyncRepository, catalog_sync_lock_key

    captured: list[tuple[str, dict]] = []

    class FakeScalarResult:
        def __init__(self, value):
            self._value = value

        def scalar_one(self):
            return self._value

    class FakeConn:
        def execute(self, stmt, params):
            sql = str(stmt)
            captured.append((sql, params))
            if "pg_locks" in sql:
                return FakeScalarResult(False)  # orphan dang_chay without active advisory lock
            if "cho_duyet" in sql:
                return FakeScalarResult(False)  # no run held for review
            return FakeScalarResult(NOW - SYNC_INTERVAL)

    class FakeUow:
        connection = FakeConn()

    @contextmanager
    def uow_ctx():
        yield FakeUow()

    sent = []
    result = api.sync_if_due(
        uow_ctx,
        repository=CatalogSyncRepository(),
        enqueue=lambda source, **kwargs: sent.append((source, kwargs)) or "job-orphan-recovery",
        now_fn=lambda: NOW,
    )

    ns, key = catalog_sync_lock_key("dav_drugbank")
    assert result == "job-orphan-recovery"
    assert sent == [("dav_drugbank", {"triggered_by": "scheduler"})]
    assert any(
        "pg_locks" in sql and params["ns"] == ns and params["key"] == key
        for sql, params in captured
    )
