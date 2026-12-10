"""Catalog synchronization orchestration."""

import logging
from collections.abc import Callable, Iterable

import httpx
from sqlalchemy.exc import OperationalError

from drugtime.modules.catalog.domain.removal_plan import (
    exceeds_removal_threshold,
    plan_removals,
)
from drugtime.modules.catalog.domain.sync_run import CatalogSyncErrorReport
from drugtime.modules.catalog.normalize import NormalizedMedication, normalize_record
from drugtime.modules.catalog.repository import CatalogSyncRepository

logger = logging.getLogger(__name__)


def run_sync(
    uow_factory,
    *,
    source: str,
    fetch: Callable[[], Iterable[bytes]],
    parse: Callable[[bytes], list[dict[str, object]]],
    triggered_by: str = "scheduler",
    repository: CatalogSyncRepository | None = None,
    task_id: str | None = None,
) -> None:
    repository = repository or CatalogSyncRepository()
    supports_lock = hasattr(repository, "acquire_source_lock")

    if supports_lock:
        with uow_factory() as uow:
            if not repository.acquire_source_lock(uow, source):
                return

    try:
        with uow_factory() as uow:
            if supports_lock:
                run_id, recovered_ids = repository.recover_and_start_run(
                    uow, source, triggered_by, task_id=task_id
                )
                if recovered_ids:
                    logger.warning(
                        "Recovered orphan catalog sync run(s) %s for source=%s",
                        recovered_ids,
                        source,
                    )
            else:
                run_id = repository.start_run(uow, source, triggered_by)
        if run_id is None:
            return

        try:
            normalized: list[NormalizedMedication] = []
            source_positions: dict[str, int] = {}
            report = CatalogSyncErrorReport()
            row_number = 0
            for payload in fetch():
                for row in parse(payload):
                    row_number += 1
                    try:
                        item = normalize_record(row)
                        normalized.append(item)
                        source_positions[item.source_ref] = row_number
                    except ValueError:
                        report.add("invalid_record", row_number, row.get("source_ref"))

            if not normalized:
                raise NoValidCatalogRecords(report)

            with uow_factory() as uow:
                if supports_lock and not repository.is_lock_held_by_current_session(uow, source):
                    raise OperationalError(
                        "catalog_sync_fencing",
                        {},
                        RuntimeError("catalog sync advisory lock lost before write"),
                    )
                inserted, updated, failed_refs = repository.upsert_medications(
                    uow, source, normalized
                )
                for source_ref in failed_refs:
                    report.add(
                        "database_record_error", source_positions.get(source_ref, 1), source_ref
                    )
                if inserted + updated == 0:
                    raise NoValidCatalogRecords(report)
                if report.total == 0:
                    repository.soft_delete_missing(
                        uow, source, {item.source_ref for item in normalized}
                    )
                # Without links the interaction engine sees no ingredient and never warns.
                repository.map_ingredients(uow, source)
                repository.finish_run(
                    uow,
                    run_id,
                    inserted=inserted,
                    updated=updated,
                    failed=report.total,
                    error_details=report.as_json(),
                )
        except Exception as exc:
            details, failed = _failure_details(exc)
            try:
                with uow_factory() as uow:
                    if not supports_lock or repository.is_lock_held_by_current_session(uow, source):
                        repository.fail_run(uow, run_id, details, failed=failed)
            except Exception:
                # Preserve the original error so Celery applies the correct retry policy.
                exc.add_note("catalog sync failure could not be persisted")
            raise
    finally:
        if supports_lock:
            try:
                with uow_factory() as uow:
                    repository.release_source_lock(uow, source)
            except Exception:
                logger.warning(
                    "Failed to explicitly release catalog sync advisory lock for source=%s",
                    source,
                    exc_info=True,
                )


class NoValidCatalogRecords(ValueError):
    def __init__(self, report: CatalogSyncErrorReport) -> None:
        super().__init__("catalog source returned no valid records")
        self.report = report


def _failure_details(exc: Exception) -> tuple[dict, int]:
    if isinstance(exc, NoValidCatalogRecords):
        return exc.report.as_json("no_valid_records") or {}, exc.report.total
    if isinstance(exc, (httpx.TimeoutException,)):
        return CatalogSyncErrorReport().as_json("source_timeout") or {}, 0
    if isinstance(exc, (httpx.TransportError, httpx.HTTPStatusError)):
        return CatalogSyncErrorReport().as_json("source_unavailable") or {}, 0
    if isinstance(exc, OperationalError):
        return CatalogSyncErrorReport().as_json("database_unavailable") or {}, 0
    if isinstance(exc, (ValueError, TypeError)):
        return CatalogSyncErrorReport().as_json("invalid_payload") or {}, 0
    return CatalogSyncErrorReport().as_json("sync_failed") or {}, 0
