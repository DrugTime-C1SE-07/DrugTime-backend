"""Xoay vòng nhiều bộ món trong cache gợi ý bữa ăn (task 5.09)."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from drugtime.modules.ai_meal.domain.cache_slots import dish_names, slot_for_day

# 2026-12-03 10:00 giờ VN
BASE = datetime(2026, 12, 3, 3, 0, tzinfo=UTC)


def test_slot_for_day_consecutive_days_cover_all_slots__AC2():
    slots = [slot_for_day(BASE + timedelta(days=d), 5) for d in range(5)]
    assert sorted(slots) == [0, 1, 2, 3, 4]
    for d in range(4):
        assert slots[d + 1] == (slots[d] + 1) % 5
    assert slot_for_day(BASE + timedelta(days=5), 5) == slots[0]


def test_slot_for_day_uses_vn_midnight__AC2():
    # 23:59 và 00:00 giờ VN (UTC+7) thuộc hai ngày khác nhau.
    before = datetime(2026, 12, 3, 16, 59, tzinfo=UTC)  # 23:59 VN ngày 03
    after = datetime(2026, 12, 3, 17, 0, tzinfo=UTC)  # 00:00 VN ngày 04
    assert slot_for_day(before, 5) != slot_for_day(after, 5)
    # Đầu và cuối cùng một ngày VN cùng ô, dù khác ngày UTC.
    start = datetime(2026, 12, 3, 17, 0, tzinfo=UTC)  # 00:00 VN ngày 04
    end = datetime(2026, 12, 4, 16, 59, tzinfo=UTC)  # 23:59 VN ngày 04
    assert slot_for_day(start, 5) == slot_for_day(end, 5)


@pytest.mark.parametrize("slots", [1, 0, -3])
def test_slot_for_day_single_slot__AC2(slots):
    assert {slot_for_day(BASE + timedelta(days=d), slots) for d in range(7)} == {0}


def test_dish_names_reads_names__AC4():
    raw = json.dumps(
        {"meal_type": "trua", "suggestions": [{"name": " Cơm  gà "}, {"name": "Bún cá"}, {}]},
        ensure_ascii=False,
    )
    assert dish_names(raw) == ("Cơm gà", "Bún cá")


@pytest.mark.parametrize("raw", ["not json", "[]", '{"suggestions": 3}', "null", ""])
def test_dish_names_tolerates_bad_output__AC4(raw):
    assert dish_names(raw) == ()

