"""Truy vấn dự phòng tìm ảnh món (adhoc-20261209-meal-suggestion-latency, AC7, Q5)."""

import pytest

from drugtime.modules.ai_meal.domain.image_query import fallback_queries


def test_fallback_queries_order_full_last_two_food__AC7():
    assert fallback_queries("grilled lemongrass pork rice") == (
        "grilled lemongrass pork rice",
        "pork rice",
        "rice food",
    )


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("pho", ("pho", "pho food")),
        ("fish soup", ("fish soup", "soup food")),
        (
            "  Vietnamese   Sour  FISH soup ",
            ("vietnamese sour fish soup", "fish soup", "soup food"),
        ),
        ("vietnamese street food", ("vietnamese street food", "street food")),
        ("food", ("food",)),
        ("", ()),
        ("   ", ()),
    ],
)
def test_fallback_queries_short_query_no_duplicates__AC7(query, expected):
    assert fallback_queries(query) == expected


def test_fallback_queries_use_only_words_of_image_query__AC7():
    """QD-41: không thêm định danh, thuốc, bệnh nền hay dị ứng; chỉ từ của query và 'food'."""
    query = "steamed tofu with tomato sauce"
    allowed = set(query.split()) | {"food"}
    for q in fallback_queries(query):
        assert set(q.split()) <= allowed
