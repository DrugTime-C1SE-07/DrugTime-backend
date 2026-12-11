from contextlib import contextmanager

import pytest
from sqlalchemy import exc as sa_exc

from drugtime.modules.catalog.domain.sync_run import (
    MAX_ERROR_SAMPLES,
    CatalogSyncErrorReport,
    sanitize_error_details,
)
from drugtime.modules.catalog.normalize import NormalizedMedication
from drugtime.modules.catalog.repository import CatalogSyncRepository
from drugtime.modules.catalog.service import NoValidCatalogRecords, run_sync


@contextmanager
def fake_uow():
    yield object()


class FakeRepository:
    def __init__(self, *, write_result=(1, 0, []), fail_logging=False, active=("gone",)):
        self.write_result = write_result
        self.fail_logging = fail_logging
        self.active = set(active)
        self.finished = None
        self.pending = None
        self.failed = None
        self.removed = None
        self.mapped = False

    def start_run(self, _uow, _source, _triggered_by):
        return 7

    def upsert_medications(self, _uow, _source, _medications):
        return self.write_result

    def active_refs(self, _uow, _source):
        return self.active

    def apply_removals(self, _uow, _source, removals):
        self.removed = dict(removals)
        return len(removals)

    def finish_run_pending(self, _uow, _run_id, *, removals, **kwargs):
        self.pending = (dict(removals), kwargs)

    def map_ingredients(self, _uow, _source):
        self.mapped = True
        return 0, 0

    def finish_run(self, _uow, _run_id, **kwargs):
        self.finished = kwargs

    def fail_run(self, _uow, _run_id, details, *, failed=0):
        if self.fail_logging:
            raise RuntimeError("logging unavailable")
        self.failed = (details, failed)


class Result:
    def __init__(self, rows=()):
        self.rows = rows

    def __iter__(self):
        return iter(self.rows)


class ExistingRow:
    def __init__(self, source_ref):
        self.source_ref = source_ref


class NestedTransaction:
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class FakeConnection:
    def __init__(self, *, bad_refs=(), fatal=None):
        self.bad_refs = set(bad_refs)
        self.fatal = fatal
        self.batch_failed = False

    def begin_nested(self):
        return NestedTransaction()

    def execute(self, statement, params):
        if "SELECT source_ref" in str(statement):
            return Result([ExistingRow("existing")])
        if self.fatal is not None:
            raise self.fatal
        if isinstance(params, list) and self.bad_refs:
            self.batch_failed = True
            raise sa_exc.DataError("statement", params, ValueError("bad data"))
        if isinstance(params, list):
            return Result()
        if params["source_ref"] in self.bad_refs:
            raise sa_exc.DataError("statement", params, ValueError("bad data"))
        return Result()


class FakeUow:
    def __init__(self, connection):
        self.connection = connection


def test_error_report_counts_and_caps_samples():
    report = CatalogSyncErrorReport()
    for row_number in range(1, MAX_ERROR_SAMPLES + 2):
        report.add("invalid_record", row_number, "x" * 300)

    value = report.as_json()

    assert value["groups"] == [{"code": "invalid_record", "count": 21}]
    assert len(value["samples"]) == MAX_ERROR_SAMPLES
    assert len(value["samples"][0]["source_ref"]) == 200
    assert value["samples_truncated"] is True


def test_legacy_error_details_do_not_expose_raw_message():
    value = sanitize_error_details(
        {"message": "password=secret host=private", "unexpected": "raw payload"}
    )

    assert value == {"code": "sync_failed", "message": "Catalog synchronization failed"}


def test_sanitizer_keeps_only_valid_bounded_groups_and_samples():
    value = sanitize_error_details(
        {
            "code": "invalid_record",
            "groups": [
                {"code": "invalid_record", "count": 2},
                {"code": "unknown", "count": 5},
            ],
            "samples": [
                {"row_number": 1, "code": "invalid_record", "source_ref": "ref-1"},
                {"row_number": 0, "code": "invalid_record", "source_ref": "ignored"},
            ],
        }
    )

    assert value["groups"] == [{"code": "invalid_record", "count": 2}]
    assert value["samples"] == [
        {"row_number": 1, "code": "invalid_record", "source_ref": "ref-1"}
    ]


def test_sync_keeps_valid_rows_and_reports_invalid_rows():
    repository = FakeRepository()

    run_sync(
        fake_uow,
        source="dav_drugbank",
        fetch=lambda: [b"page"],
        parse=lambda _payload: [
            {"source_ref": None, "name": None},
            {"source_ref": "ok-1", "name": "Medicine"},
        ],
        repository=repository,
    )

    assert repository.finished["inserted"] == 1
    assert repository.finished["failed"] == 1
    assert repository.finished["error_details"]["groups"] == [
        {"code": "invalid_record", "count": 1}
    ]
    assert repository.removed == {}  # an incomplete listing proves no absence


def test_clean_snapshot_soft_deletes_missing_records():
    kept = [f"k{i}" for i in range(30)]  # 1 removal out of 31 stays under the 5% guard
    repository = FakeRepository(active={"gone", *kept})

    run_sync(
        fake_uow,
        source="dav_drugbank",
        fetch=lambda: [b"page"],
        parse=lambda _payload: [{"source_ref": ref, "name": "Medicine"} for ref in kept],
        repository=repository,
    )

    assert repository.finished["failed"] == 0
    assert repository.finished["error_details"] is None
    assert repository.removed == {"gone": "khong_con_trong_nguon"}
    assert repository.mapped is True


def test_withdrawn_active_entry_is_removed_below_threshold():
    repository = FakeRepository(active={"ok-1", "ok-2"} | {f"x{i}" for i in range(40)})

    run_sync(
        fake_uow,
        source="dav_drugbank",
        fetch=lambda: [b"page"],
        parse=lambda _payload: [
            {"source_ref": ref, "name": "Medicine", "withdrawn": ref == "ok-1"}
            for ref in ["ok-1", "ok-2", *(f"x{i}" for i in range(40))]
        ],
        repository=repository,
    )

    assert repository.removed == {"ok-1": "rut_so_dang_ky"}
    assert repository.finished is not None and repository.pending is None


def test_over_threshold_finishes_pending_without_removal():
    # 2 of 3 active entries vanish: far above 5%, so nothing is removed yet (AC9).
    repository = FakeRepository(active={"ok-1", "a", "b"})

    run_sync(
        fake_uow,
        source="dav_drugbank",
        fetch=lambda: [b"page"],
        parse=lambda _payload: [{"source_ref": "ok-1", "name": "Medicine"}],
        repository=repository,
    )

    assert repository.removed is None
    assert repository.finished is None
    removals, counts = repository.pending
    assert removals == {"a": "khong_con_trong_nguon", "b": "khong_con_trong_nguon"}
    assert counts["inserted"] == 1 and counts["failed"] == 0
    assert repository.mapped is True


def test_all_invalid_rows_fail_with_safe_report():
    repository = FakeRepository()

    with pytest.raises(NoValidCatalogRecords):
        run_sync(
            fake_uow,
            source="dav_drugbank",
            fetch=lambda: [b"page"],
            parse=lambda _payload: [{"source_ref": None, "name": None}],
            repository=repository,
        )

    details, failed = repository.failed
    assert failed == 1
    assert details["code"] == "no_valid_records"
    assert "password" not in str(details)


def test_database_row_error_is_counted_and_valid_row_commits():
    repository = FakeRepository(write_result=(1, 0, ["bad-1"]))

    run_sync(
        fake_uow,
        source="dav_drugbank",
        fetch=lambda: [b"page"],
        parse=lambda _payload: [
            {"source_ref": None, "name": None},
            {"source_ref": "bad-1", "name": "Bad"},
            {"source_ref": "ok-1", "name": "Good"},
        ],
        repository=repository,
    )

    assert repository.finished["failed"] == 2
    assert repository.finished["error_details"]["samples"] == [
        {"row_number": 1, "code": "invalid_record", "source_ref": None},
        {"row_number": 2, "code": "database_record_error", "source_ref": "bad-1"},
    ]


def test_failure_logging_error_preserves_original_exception():
    repository = FakeRepository(fail_logging=True)
    original = ValueError("private payload")

    with pytest.raises(ValueError) as caught:
        run_sync(
            fake_uow,
            source="dav_drugbank",
            fetch=lambda: (_ for _ in ()).throw(original),
            parse=lambda _payload: [],
            repository=repository,
        )

    assert caught.value is original


def test_repository_isolates_database_row_error_with_savepoint():
    connection = FakeConnection(bad_refs={"bad"})
    medications = [
        NormalizedMedication(source_ref="existing", name="Updated"),
        NormalizedMedication(source_ref="bad", name="Bad"),
        NormalizedMedication(source_ref="new", name="New"),
    ]

    inserted, updated, failed_refs = CatalogSyncRepository().upsert_medications(
        FakeUow(connection), "dav_drugbank", medications
    )

    assert connection.batch_failed is True
    assert (inserted, updated, failed_refs) == (1, 1, ["bad"])


def test_repository_keeps_last_duplicate_source_ref_and_counts_once():
    medications = [
        NormalizedMedication(source_ref="new", name="First"),
        NormalizedMedication(source_ref="new", name="Last"),
    ]

    inserted, updated, failed_refs = CatalogSyncRepository().upsert_medications(
        FakeUow(FakeConnection()), "dav_drugbank", medications
    )

    assert (inserted, updated, failed_refs) == (1, 0, [])


def test_repository_does_not_swallow_operational_errors():
    original = sa_exc.OperationalError("statement", {}, RuntimeError("database unavailable"))

    with pytest.raises(sa_exc.OperationalError) as caught:
        CatalogSyncRepository().upsert_medications(
            FakeUow(FakeConnection(fatal=original)),
            "dav_drugbank",
            [NormalizedMedication(source_ref="new", name="New")],
        )

    assert caught.value is original


class StatefulRecoveryRepository:
    """Simulates PostgreSQL advisory lock + unique partial running index."""

    def __init__(self, *, lock_held_by_other: bool = False, lose_lock_before_write: bool = False):
        self.lock_held_by_other = lock_held_by_other
        self.lose_lock_before_write = lose_lock_before_write
        self.lock_acquired = False
        self.lock_released = False
        self.runs: list[dict[str, object]] = []
        self.upserted: list[NormalizedMedication] = []
        self.mapped_ingredients = False
        self.removed = None
        self.pending_removals = None

    def acquire_source_lock(self, _uow, _source: str) -> bool:
        if self.lock_held_by_other:
            return False
        self.lock_acquired = True
        return True

    def is_lock_held_by_current_session(self, _uow, _source: str) -> bool:
        return self.lock_acquired and not self.lose_lock_before_write

    def release_source_lock(self, _uow, _source: str) -> None:
        self.lock_acquired = False
        self.lock_released = True

    def start_run(self, _uow, source: str, triggered_by: str) -> int | None:
        if any(r["source"] == source and r["status"] == "dang_chay" for r in self.runs):
            return None
        run_id = len(self.runs) + 1
        self.runs.append(
            {"id": run_id, "source": source, "status": "dang_chay", "triggered_by": triggered_by}
        )
        return run_id

    def recover_and_start_run(
        self,
        _uow,
        source: str,
        triggered_by: str,
        *,
        task_id: str | None = None,
    ) -> tuple[int | None, list[int]]:
        recovered: list[int] = []
        for run in self.runs:
            if run["source"] == source and run["status"] == "dang_chay":
                run["status"] = "that_bai"
                run["error_details"] = {
                    "code": "orphan_run_recovered",
                    "message": "Previous synchronization run was interrupted and recovered",
                }
                recovered.append(int(run["id"]))
        run_id = len(self.runs) + 1
        self.runs.append(
            {
                "id": run_id,
                "source": source,
                "status": "dang_chay",
                "triggered_by": triggered_by,
                "task_id": task_id,
            }
        )
        return run_id, recovered

    def upsert_medications(self, _uow, _source: str, medications):
        items = list(medications)
        self.upserted.extend(items)
        return len(items), 0, []

    def active_refs(self, _uow, _source: str) -> set[str]:
        return set()

    def apply_removals(self, _uow, _source: str, removals) -> int:
        self.removed = dict(removals)
        return len(removals)

    def finish_run_pending(self, _uow, run_id: int, *, removals, **kwargs):
        self.runs[run_id - 1]["status"] = "cho_duyet"
        self.runs[run_id - 1].update(kwargs)
        self.pending_removals = dict(removals)

    def map_ingredients(self, _uow, _source: str) -> int:
        self.mapped_ingredients = True
        return 0

    def finish_run(self, _uow, run_id: int, **kwargs):
        self.runs[run_id - 1]["status"] = "thanh_cong"
        self.runs[run_id - 1].update(kwargs)

    def fail_run(self, _uow, run_id: int, details: dict, *, failed: int = 0):
        self.runs[run_id - 1]["status"] = "that_bai"
        self.runs[run_id - 1]["error_details"] = details
        self.runs[run_id - 1]["records_failed"] = failed


def test_sanitizer_preserves_orphan_run_recovered_code():
    value = sanitize_error_details({"code": "orphan_run_recovered"})

    assert value == {
        "code": "orphan_run_recovered",
        "message": "Previous synchronization run was interrupted and recovered",
    }


def test_run_sync_recovers_orphan_run_after_crash_on_redelivery():
    repository = StatefulRecoveryRepository()
    fetch_calls = 0

    def fetch():
        nonlocal fetch_calls
        fetch_calls += 1
        if fetch_calls == 1:
            raise SystemExit("simulated SIGKILL after start_run")
        return [b"page"]

    with pytest.raises(SystemExit):
        run_sync(
            fake_uow,
            source="dav_drugbank",
            fetch=fetch,
            parse=lambda _p: [{"source_ref": "VD-1", "name": "Paracetamol"}],
            repository=repository,
            task_id="task-123",
        )

    assert len(repository.runs) == 1
    assert repository.runs[0]["status"] == "dang_chay"

    run_sync(
        fake_uow,
        source="dav_drugbank",
        fetch=fetch,
        parse=lambda _p: [{"source_ref": "VD-1", "name": "Paracetamol"}],
        repository=repository,
        task_id="task-123",
    )

    assert fetch_calls == 2
    assert len(repository.upserted) == 1
    assert repository.runs[0]["status"] == "that_bai"
    assert repository.runs[0]["error_details"]["code"] == "orphan_run_recovered"
    assert repository.runs[1]["status"] == "thanh_cong"
    assert repository.runs[1]["task_id"] == "task-123"
    assert repository.lock_released is True


def test_run_sync_skips_when_source_lock_held_by_live_worker():
    repository = StatefulRecoveryRepository(lock_held_by_other=True)
    repository.runs.append(
        {"id": 1, "source": "dav_drugbank", "status": "dang_chay", "triggered_by": "scheduler"}
    )
    fetched = False

    def fetch():
        nonlocal fetched
        fetched = True
        return [b"page"]

    run_sync(
        fake_uow,
        source="dav_drugbank",
        fetch=fetch,
        parse=lambda _p: [{"source_ref": "VD-1", "name": "Paracetamol"}],
        repository=repository,
        task_id="task-other",
    )

    assert fetched is False
    assert len(repository.upserted) == 0
    assert len(repository.runs) == 1
    assert repository.runs[0]["status"] == "dang_chay"


def test_run_sync_aborts_write_when_advisory_lock_lost_fencing():
    repository = StatefulRecoveryRepository(lose_lock_before_write=True)

    with pytest.raises(sa_exc.OperationalError):
        run_sync(
            fake_uow,
            source="dav_drugbank",
            fetch=lambda: [b"page"],
            parse=lambda _p: [{"source_ref": "VD-1", "name": "Paracetamol"}],
            repository=repository,
            task_id="task-fence",
        )

    assert len(repository.upserted) == 0
    assert repository.runs[0]["status"] != "thanh_cong"


class _ActiveRefsRepository(StatefulRecoveryRepository):
    def __init__(self, active: set[str], **kwargs):
        super().__init__(**kwargs)
        self._active = active

    def active_refs(self, _uow, _source: str) -> set[str]:
        return set(self._active)


def test_run_sync_with_lock_holds_mass_removal_for_review():
    # 5 trong 5 mục đang dùng biến mất khỏi nguồn: vượt ngưỡng nên chờ duyệt, chưa gỡ mục nào.
    repository = _ActiveRefsRepository({"A", "B", "C", "D", "E"})

    run_sync(
        fake_uow,
        source="dav_drugbank",
        fetch=lambda: [b"page"],
        parse=lambda _p: [{"source_ref": "VD-1", "name": "Paracetamol"}],
        repository=repository,
        task_id="task-hold",
    )

    assert repository.runs[0]["status"] == "cho_duyet"
    assert repository.removed is None
    assert set(repository.pending_removals) == {"A", "B", "C", "D", "E"}


def test_run_sync_with_lock_applies_removal_below_threshold():
    # 1 trong 101 mục biến mất khỏi nguồn: dưới ngưỡng 5% nên gỡ ngay.
    repository = _ActiveRefsRepository({f"R{i}" for i in range(99)} | {"VD-1", "X"})

    run_sync(
        fake_uow,
        source="dav_drugbank",
        fetch=lambda: [b"page"],
        parse=lambda _p: [
            {"source_ref": "VD-1", "name": "Paracetamol"},
            *({"source_ref": f"R{i}", "name": "N"} for i in range(99)),
        ],
        repository=repository,
        task_id="task-apply",
    )

    assert repository.runs[0]["status"] == "thanh_cong"
    assert repository.removed == {"X": "khong_con_trong_nguon"}


@pytest.mark.parametrize("status_code", [429, 500, 503])
def test_catalog_sync_retry_on_transient_http_regression(monkeypatch, status_code):
    import httpx

    from drugtime.modules.catalog import tasks as catalog_tasks

    req = httpx.Request("GET", "https://example.test/dav")
    resp = httpx.Response(status_code, request=req)
    err = httpx.HTTPStatusError("transient", request=req, response=resp)

    @contextmanager
    def fake_pinned():
        yield fake_uow

    monkeypatch.setattr(catalog_tasks, "pinned_session", fake_pinned)
    monkeypatch.setattr(catalog_tasks, "run_sync", lambda *_a, **_kw: (_ for _ in ()).throw(err))

    with pytest.raises(catalog_tasks.TransientCatalogSyncError):
        catalog_tasks.sync_catalog.run("dav_drugbank")


@pytest.mark.parametrize("status_code", [400, 404, 422])
def test_catalog_sync_non_retry_on_client_http_regression(monkeypatch, status_code):
    import httpx

    from drugtime.modules.catalog import tasks as catalog_tasks

    req = httpx.Request("GET", "https://example.test/dav")
    resp = httpx.Response(status_code, request=req)
    err = httpx.HTTPStatusError("client error", request=req, response=resp)

    @contextmanager
    def fake_pinned():
        yield fake_uow

    monkeypatch.setattr(catalog_tasks, "pinned_session", fake_pinned)
    monkeypatch.setattr(catalog_tasks, "run_sync", lambda *_a, **_kw: (_ for _ in ()).throw(err))

    with pytest.raises(httpx.HTTPStatusError):
        catalog_tasks.sync_catalog.run("dav_drugbank")
