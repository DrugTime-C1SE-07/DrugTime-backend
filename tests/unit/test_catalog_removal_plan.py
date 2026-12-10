"""Removal plan and mass-removal guard of the catalog sync (adhoc-20261210, AC9)."""

import pytest

from drugtime.modules.catalog.domain.medication import CatalogStatus
from drugtime.modules.catalog.domain.removal_plan import (
    exceeds_removal_threshold,
    plan_removals,
)


@pytest.mark.parametrize(
    ("removals", "active", "expected"),
    [
        (500, 1_000_000, False),  # absolute limit is inclusive
        (501, 1_000_000, True),
        (5, 100, False),  # exactly 5% is allowed
        (6, 100, True),
        (0, 0, False),
        (1, 1, True),
        (0, 100, False),
    ],
)
def test_threshold_boundaries(removals, active, expected):
    assert exceeds_removal_threshold(removals, active) is expected


def test_withdrawn_and_missing_both_count():
    plan = plan_removals(
        active_refs=["a", "b", "c", "d"],
        withdrawn_refs=["a", "x"],  # x is not active: already removed or new, not planned
        present_refs=["a", "b", "x"],
    )
    assert plan == {
        "a": CatalogStatus.RUT_SO_DANG_KY,
        "c": CatalogStatus.KHONG_CON_TRONG_NGUON,
        "d": CatalogStatus.KHONG_CON_TRONG_NGUON,
    }


def test_incomplete_listing_only_counts_withdrawals():
    plan = plan_removals(["a", "b"], ["b"], present_refs=None)
    assert plan == {"b": CatalogStatus.RUT_SO_DANG_KY}


def test_withdrawal_wins_over_absence_for_the_same_entry():
    plan = plan_removals(["a"], ["a"], present_refs=[])
    assert plan == {"a": CatalogStatus.RUT_SO_DANG_KY}
