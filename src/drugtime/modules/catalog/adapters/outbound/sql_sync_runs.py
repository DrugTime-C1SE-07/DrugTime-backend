"""SQL reader for catalog synchronization history."""

from uuid import UUID

from sqlalchemy import text

from drugtime.modules.catalog.application.review_sync_run import PendingRun
from drugtime.modules.catalog.domain.sync_run import (
    CatalogSyncRun,
    CatalogSyncRunPage,
    CatalogSyncSource,
    CatalogSyncStatus,
    CatalogSyncTrigger,
    sanitize_error_details,
)
from drugtime.shared.uow import UnitOfWork


class SqlSyncRuns:
    def list_runs(
        self,
        uow: UnitOfWork,
        *,
        source: CatalogSyncSource | None,
        status: CatalogSyncStatus | None,
        limit: int,
        offset: int,
    ) -> CatalogSyncRunPage:
        params = {
            "source": None if source is None else source.value,
            "status": None if status is None else status.value,
            "limit": limit,
            "offset": offset,
        }
        rows = uow.connection.execute(
            text(
                _SELECT_RUN + ", count(*) OVER() AS total "
                "FROM catalog_sync_runs r LEFT JOIN users u ON u.id = r.reviewed_by "
                "WHERE (CAST(:source AS catalog_source) IS NULL "
                "OR r.source=CAST(:source AS catalog_source)) "
                "AND (CAST(:status AS sync_status) IS NULL "
                "OR r.status=CAST(:status AS sync_status)) "
                "ORDER BY r.started_at DESC, r.id DESC LIMIT :limit OFFSET :offset"
            ),
            params,
        ).all()
        if rows:
            total = int(rows[0].total)
        else:
            total = int(
                uow.connection.execute(
                    text(
                        "SELECT count(*) FROM catalog_sync_runs "
                        "WHERE (CAST(:source AS catalog_source) IS NULL "
                        "OR source=CAST(:source AS catalog_source)) "
                        "AND (CAST(:status AS sync_status) IS NULL "
                        "OR status=CAST(:status AS sync_status))"
                    ),
                    params,
                ).scalar_one()
            )
        items = [_run(row) for row in rows]
        return CatalogSyncRunPage(items=items, total=total, limit=limit, offset=offset)

    def get_run(self, uow: UnitOfWork, run_id: int) -> CatalogSyncRun | None:
        row = uow.connection.execute(
            text(
                _SELECT_RUN + " FROM catalog_sync_runs r "
                "LEFT JOIN users u ON u.id = r.reviewed_by WHERE r.id = :id"
            ),
            {"id": run_id},
        ).first()
        return None if row is None else _run(row)

    def lock_for_review(self, uow: UnitOfWork, run_id: int) -> PendingRun | None:
        """Lock the run so two admins cannot both decide it."""
        row = uow.connection.execute(
            text(
                "SELECT source::text AS source, status::text AS status, pending_removals "
                "FROM catalog_sync_runs WHERE id = :id FOR UPDATE"
            ),
            {"id": run_id},
        ).first()
        if row is None:
            return None
        return PendingRun(
            source=row.source,
            status=CatalogSyncStatus(row.status),
            removals=dict(row.pending_removals or {}),
        )

    def mark_reviewed(
        self,
        uow: UnitOfWork,
        run_id: int,
        *,
        status: CatalogSyncStatus,
        admin_id: UUID,
        note: str | None,
    ) -> None:
        uow.connection.execute(
            text(
                "UPDATE catalog_sync_runs SET status = CAST(:status AS sync_status), "
                "reviewed_by = :admin, reviewed_at = now(), review_note = :note WHERE id = :id"
            ),
            {"id": run_id, "status": status.value, "admin": admin_id, "note": note},
        )


_SELECT_RUN = (
    "SELECT r.id, r.source::text AS source, r.started_at, r.finished_at, "
    "r.status::text AS status, r.records_inserted, r.records_updated, r.records_failed, "
    "r.error_details, r.triggered_by::text AS triggered_by, r.pending_removal_count, "
    "r.reviewed_by, u.email AS reviewer_email, r.reviewed_at, r.review_note"
)


def _run(row) -> CatalogSyncRun:
    return CatalogSyncRun(
        id=int(row.id),
        source=CatalogSyncSource(row.source),
        started_at=row.started_at,
        finished_at=row.finished_at,
        status=CatalogSyncStatus(row.status),
        records_inserted=row.records_inserted,
        records_updated=row.records_updated,
        records_failed=row.records_failed,
        error_details=sanitize_error_details(row.error_details),
        triggered_by=CatalogSyncTrigger(row.triggered_by),
        pending_removal_count=row.pending_removal_count,
        reviewed_by=row.reviewed_by,
        reviewer_email=row.reviewer_email,
        reviewed_at=row.reviewed_at,
        review_note=row.review_note,
    )
