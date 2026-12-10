"""Admin view of removed catalog entries and how many patients still take each (QD-36).

Lives in this module because the count reads user_medications; catalog cannot see it."""

from drugtime.modules.medication.application.ports import ActivePatientCounts, RemovedCatalog
from drugtime.shared.uow import UnitOfWork


def list_removed_catalog_medications(
    uow: UnitOfWork,
    status: str | None,
    skip: int,
    limit: int,
    *,
    catalog: RemovedCatalog,
    counts: ActivePatientCounts,
) -> tuple[list[dict], int]:
    """Removed entries with `active_patient_count`; a count only, never patient identities."""
    rows, total = catalog.list_removed(uow, status, skip, limit)
    taken = counts.active_patient_counts(uow, [row["id"] for row in rows])
    return [{**row, "active_patient_count": taken.get(row["id"], 0)} for row in rows], total
