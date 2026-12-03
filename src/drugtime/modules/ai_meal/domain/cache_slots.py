"""Xoay vòng nhiều bộ món trong cache gợi ý bữa ăn (task 5.09).

Mỗi key cache (patient + input chuẩn hóa + phiên bản prompt) có `slots` ô; ngày theo giờ
Asia/Ho_Chi_Minh chọn ô. Trong một ngày mọi request dùng cùng một ô; ngày liên tiếp dùng ô
liên tiếp, hết `slots` ngày mới quay lại ô đầu. Thuần, không I/O.
"""

import json
from dataclasses import dataclass
from datetime import datetime

from drugtime.modules.ai_meal.domain.model import MealSuggestionInput
from drugtime.modules.ai_meal.domain.refresh import day_start_vn


@dataclass(frozen=True)
class CacheSlot:
    """Một ô cần xóa sau commit (gợi ý lại thành công chỉ xóa ô của hôm nay)."""

    data: MealSuggestionInput
    prompt_version: str
    slot: int


def slot_for_day(now: datetime, slots: int) -> int:
    """Ô của ngày (giờ VN) trong `slots` ô; `slots` < 1 được coi là 1."""
    return day_start_vn(now).date().toordinal() % max(1, slots)


def dish_names(raw: str) -> tuple[str, ...]:
    """Tên món trong output LLM thô của một ô; output hỏng → `()` (chỉ dùng để tránh lặp)."""
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return ()
    items = data.get("suggestions") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return ()
    names: list[str] = []
    for item in items:
        name = item.get("name") if isinstance(item, dict) else None
        if isinstance(name, str) and name.strip():
            names.append(" ".join(name.split()))
    return tuple(names)
