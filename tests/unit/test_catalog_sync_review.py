"""Admin approve/reject of a catalog sync held by the mass-removal guard (adhoc-20261210, AC10)."""

from dataclasses import replace
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from drugtime.modules.catalog.adapters.inbound.schemas import CatalogSyncRunSummary
from drugtime.modules.catalog.application.review_sync_run import (
    PendingRun,
    approve_sync_run,
    reject_sync_run,
)
from drugtime.modules.catalog.domain.sync_run import (
    CatalogSyncRun,
    CatalogSyncSource,
    CatalogSyncStatus,
    CatalogSyncTrigger,
)
from drugtime.shared.errors import Conflict, NotFound

ADMIN = uuid4()
RUN = CatalogSyncRun(
    id=13,
    source=CatalogSyncSource.DAV_DRUGBANK,
    started_at=datetime(2026, 12, 10, tzinfo=UTC),
    finished_at=datetime(2026, 12, 10, 0, 1, tzinfo=UTC),
    status=CatalogSyncStatus.PENDING_REVIEW,
    records_inserted=0,
    records_updated=10,
    records_failed=0,
    error_details=None,
    triggered_by=CatalogSyncTrigger.SCHEDULER,
    pending_removal_count=2,
    reviewed_by=None,
    reviewer_email=None,
    reviewed_at=None,
    review_note=None,
)


class FakeRuns:
    def __init__(self, status=CatalogSyncStatus.PENDING_REVIEW, exists=True):
        self.status, self.exists = status, exists
        self.marked = None

    def lock_for_review(self, _uow, run_id):
        if not self.exists:
            return None
        return PendingRun("dav_drugbank", self.status, {"a": "khong_con_trong_nguon"})

    def mark_reviewed(self, _uow, run_id, *, status, admin_id, note):
        self.marked = (run_id, status, admin_id, note)

    def get_run(self, _uow, run_id):
        _, status, admin_id, note = self.marked
        return replace(
            RUN, status=status, reviewed_by=admin_id, reviewer_email="a@x.vn", review_note=note
        )


class FakeRemovals:
    def __init__(self):
        self.applied = None

    def apply_removals(self, _uow, source, removals):
        self.applied = (source, dict(removals))
        return len(removals)


def test_approve_applies_held_removals_and_closes_run():
    runs, removals = FakeRuns(), FakeRemovals()
    run = approve_sync_run(object(), 13, ADMIN, runs=runs, removals=removals)
    assert removals.applied == ("dav_drugbank", {"a": "khong_con_trong_nguon"})
    assert runs.marked == (13, CatalogSyncStatus.SUCCEEDED, ADMIN, None)
    body = CatalogSyncRunSummary.from_domain(run).model_dump(mode="json")
    assert body["status"] == "thanh_cong"
    assert body["reviewed_by"] == {"id": str(ADMIN), "email": "a@x.vn"}


def test_reject_removes_nothing_and_keeps_reason():
    runs = FakeRuns()
    run = reject_sync_run(object(), 13, ADMIN, "File thiếu trang", runs=runs)
    assert runs.marked == (13, CatalogSyncStatus.REJECTED, ADMIN, "File thiếu trang")
    assert run.status == CatalogSyncStatus.REJECTED


@pytest.mark.parametrize(
    "status", [CatalogSyncStatus.SUCCEEDED, CatalogSyncStatus.REJECTED, CatalogSyncStatus.FAILED]
)
def test_decided_run_cannot_be_decided_again(status):
    removals = FakeRemovals()
    with pytest.raises(Conflict, match="sync_run_not_pending_review"):
        approve_sync_run(object(), 13, ADMIN, runs=FakeRuns(status), removals=removals)
    with pytest.raises(Conflict, match="sync_run_not_pending_review"):
        reject_sync_run(object(), 13, ADMIN, "x", runs=FakeRuns(status))
    assert removals.applied is None


def test_unknown_run_is_404():
    with pytest.raises(NotFound, match="sync_run_not_found"):
        approve_sync_run(
            object(), 99, ADMIN, runs=FakeRuns(exists=False), removals=FakeRemovals()
        )


def _client(is_admin: bool):
    from fastapi.testclient import TestClient

    from drugtime.main import create_app
    from drugtime.modules.identity import api as identity
    from drugtime.shared.db import get_uow

    app = create_app()
    app.dependency_overrides[get_uow] = lambda: object()
    app.dependency_overrides[identity.current_user] = lambda: identity.CurrentUser(
        id=ADMIN, is_admin=is_admin
    )
    return TestClient(app)


def test_review_routes_require_admin_and_map_errors(monkeypatch):
    from drugtime.modules.catalog.adapters.outbound.sql_sync_runs import SqlSyncRuns

    assert _client(False).post("/admin/catalog/sync-runs/13/approve").status_code == 403
    assert (
        _client(False)
        .post("/admin/catalog/sync-runs/13/reject", json={"reason": "x"})
        .status_code
        == 403
    )

    monkeypatch.setattr(SqlSyncRuns, "lock_for_review", lambda *_a: None)
    r = _client(True).post("/admin/catalog/sync-runs/13/approve")
    assert (r.status_code, r.json()) == (404, {"detail": "sync_run_not_found"})

    monkeypatch.setattr(
        SqlSyncRuns,
        "lock_for_review",
        lambda *_a: PendingRun("dav_drugbank", CatalogSyncStatus.SUCCEEDED, {}),
    )
    r = _client(True).post("/admin/catalog/sync-runs/13/reject", json={"reason": "x"})
    assert (r.status_code, r.json()) == (409, {"detail": "sync_run_not_pending_review"})


@pytest.mark.parametrize(
    "body", [{}, {"reason": ""}, {"reason": "x" * 501}, {"reason": "x", "y": 1}]
)
def test_reject_reason_is_validated(body):
    r = _client(True).post("/admin/catalog/sync-runs/13/reject", json=body)
    assert r.status_code == 422
