"""Truy vấn dự phòng khi tìm ảnh minh họa món (adhoc-20261209-meal-suggestion-latency, AC7, Q5).

Thứ tự: `image_query` đầy đủ → 2 từ cuối (thường là tên món chính) → "<từ cuối> food".
Chỉ dùng từ của `image_query`, không thêm dữ liệu nào khác (QD-41). Không dùng ảnh chung
kiểu "healthy food": ảnh không đúng món dễ gây hiểu lầm.
"""

_GENERIC = "food"


def fallback_queries(query: str) -> tuple[str, ...]:
    words = query.lower().split()
    if not words:
        return ()
    candidates = [" ".join(words), " ".join(words[-2:])]
    if words[-1] != _GENERIC:
        candidates.append(f"{words[-1]} {_GENERIC}")
    return tuple(dict.fromkeys(candidates))
