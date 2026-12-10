"""Admin decision on a catalog sync held by the mass-removal guard (QD-36)."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from drugtime.modules.catalog.domain.sync_run import CatalogSyncRun, CatalogSyncStatus
from drugtime.shared.errors import Conflict, NotFound
from drugtime.shared.uow import UnitOfWork


@dataclass(frozen=True)
class PendingRun:
    source: str
    status: CatalogSyncStatus
    removals: Mapping[str, str]  # source_ref -> catalog_status


class SyncRunReviews(Protocol):
    def lock_for_review(self, uow: UnitOfWork, run_id: int) -> PendingRun | None: ...

    def mark_reviewed(
        self,
        uow: UnitOfWork,
        run_id: int,
        *,
        status: CatalogSyncStatus,
        admin_id: UUID,
        note: str | None,
    ) -> None: ...

    def get_run(self, uow: UnitOfWork, run_id: int) -> CatalogSyncRun | None: ...


class RemovalWriter(Protocol):
    def apply_removals(self, uow: UnitOfWork, source: str, removals: Mapping[str, str]) -> int: ...


def _lock_pending(uow: UnitOfWork, runs: SyncRunReviews, run_id: int) -> PendingRun:
    run = runs.lock_for_review(uow, run_id)
    if run is None:
        raise NotFound("sync_run_not_found")
    if run.status != CatalogSyncStatus.PENDING_REVIEW:
        raise Conflict("sync_run_not_pending_review")
    return run


def approve_sync_run(
    uow: UnitOfWork,
    run_id: int,
    admin_id: UUID,
    *,
    runs: SyncRunReviews,
    removals: RemovalWriter,
) -> CatalogSyncRun:
    """Apply the held removals to entries that are still active, then close the run."""
    run = _lock_pending(uow, runs, run_id)
    removals.apply_removals(uow, run.source, run.removals)
    runs.mark_reviewed(
        uow, run_id, status=CatalogSyncStatus.SUCCEEDED, admin_id=admin_id, note=None
    )
    return runs.get_run(uow, run_id)


def reject_sync_run(
    uow: UnitOfWork, run_id: int, admin_id: UUID, reason: str, *, runs: SyncRunReviews
) -> CatalogSyncRun:
    """Close the run without removing anything."""
    _lock_pending(uow, runs, run_id)
    runs.mark_reviewed(
        uow, run_id, status=CatalogSyncStatus.REJECTED, admin_id=admin_id, note=reason
    )
    return runs.get_run(uow, run_id)
