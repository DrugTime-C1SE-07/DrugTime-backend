"""Which active catalog entries a sync would remove, and when that needs an admin decision.

A sync that would remove an unusual share of the catalog more likely means a broken source
file than real withdrawals, so it waits for an admin instead of removing (QD-36).
"""

from collections.abc import Iterable

from drugtime.modules.catalog.domain.medication import CatalogStatus

REMOVAL_ABSOLUTE_LIMIT = 500
REMOVAL_PERCENT_LIMIT = 5


def plan_removals(
    active_refs: Iterable[str],
    withdrawn_refs: Iterable[str],
    present_refs: Iterable[str] | None,
) -> dict[str, CatalogStatus]:
    """New status for every active entry the sync removes, keyed by source_ref.

    `present_refs` is None when the source listing may be incomplete (some records failed);
    absence then proves nothing and only withdrawals count."""
    withdrawn = set(withdrawn_refs)
    present = None if present_refs is None else set(present_refs)
    plan: dict[str, CatalogStatus] = {}
    for ref in active_refs:
        if ref in withdrawn:
            plan[ref] = CatalogStatus.RUT_SO_DANG_KY
        elif present is not None and ref not in present:
            plan[ref] = CatalogStatus.KHONG_CON_TRONG_NGUON
    return plan


def exceeds_removal_threshold(removals: int, active_count: int) -> bool:
    """More than 500 entries, or more than 5% of the source's active entries."""
    over_share = removals * 100 > REMOVAL_PERCENT_LIMIT * active_count
    return removals > REMOVAL_ABSOLUTE_LIMIT or over_share
