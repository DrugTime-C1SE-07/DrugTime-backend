"""Use case Worker: tìm, tải, kiểm và lưu ảnh minh họa một món (task 5.11, AC7, AC8).

adhoc-20261209-meal-suggestion-latency (AC7): không gắn `failed` ở lỗi đầu tiên.
- Lỗi tạm thời của kho ảnh (timeout, mạng, bị giới hạn, 5xx) → thử lại cùng truy vấn.
- Không có ảnh phù hợp (`no_result`, `not_image`, `too_large`, `invalid_response`) → truy vấn
  dự phòng kế tiếp (`fallback_queries`).
- Lỗi kho lưu trữ khi upload → thử lại.
- Tổng thời gian một job ≤ `JOB_DEADLINE_SECONDS`, nhỏ hơn mốc 2 phút `pending` của
  `ai_meal_reserve_image`, để không có hai Worker cùng xử lý một ảnh.
Hết lượt, hết truy vấn hoặc hết hạn → `failed`; gợi ý không bị ảnh hưởng. Ảnh `failed` được
tìm lại sau 10 phút khi có gợi ý mới (hàm `ai_meal_reserve_image`).
Log chỉ ghi id ảnh, mã lý do, thời gian và số lượt; không ghi query, URL hay key.
"""

import logging
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Protocol

from drugtime.modules.ai_meal.application.ports import (
    FoundImage,
    ImageSearch,
    ImageStorage,
    PendingImage,
)
from drugtime.modules.ai_meal.domain.errors import ImageSearchFailed, StorageUnavailable
from drugtime.modules.ai_meal.domain.image_query import fallback_queries
from drugtime.shared.uow import UnitOfWork

_log = logging.getLogger(__name__)

_EXTENSIONS = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}

TRANSIENT_SEARCH = frozenset({"timeout", "network", "rate_limited", "upstream"})
MAX_RETRIES = 2
BACKOFF_SECONDS = (0.5, 1.5)
RATE_LIMIT_BACKOFF_SECONDS = 2.0
JOB_DEADLINE_SECONDS = 60.0


class ImageRecords(Protocol):
    def load_pending(self, uow: UnitOfWork, image_id: int) -> PendingImage | None: ...

    def mark_ready(
        self, uow: UnitOfWork, image_id: int, storage_path: str, found: FoundImage
    ) -> None: ...

    def mark_failed(self, uow: UnitOfWork, image_id: int) -> None: ...


def storage_path(image_id: int, content_type: str) -> str:
    return f"{image_id}.{_EXTENSIONS[content_type]}"


class _Attempts:
    """Đếm lượt gọi ra ngoài và chờ giữa các lượt, trong hạn của job."""

    def __init__(self, sleep: Callable[[float], None], clock: Callable[[], float]) -> None:
        self._sleep, self._clock = sleep, clock
        self._started = clock()
        self.count = 0

    def elapsed_ms(self) -> int:
        return int((self._clock() - self._started) * 1000)

    def expired(self) -> bool:
        return self._clock() - self._started >= JOB_DEADLINE_SECONDS

    def pause(self, reason: str, retry: int) -> bool:
        """Chờ trước lượt thử lại thứ `retry` (0-based). `False` nếu chờ sẽ vượt hạn."""
        delay = RATE_LIMIT_BACKOFF_SECONDS if reason == "rate_limited" else BACKOFF_SECONDS[retry]
        if self._clock() - self._started + delay >= JOB_DEADLINE_SECONDS:
            return False
        self._sleep(delay)
        return True


def _find(search: ImageSearch, query: str, attempts: _Attempts) -> FoundImage:
    last = ImageSearchFailed("no_result")
    for candidate in fallback_queries(query):
        for retry in range(MAX_RETRIES + 1):
            if attempts.expired():
                raise ImageSearchFailed("timeout")
            attempts.count += 1
            try:
                return search.find(candidate)
            except ImageSearchFailed as exc:
                last = exc
                if exc.reason not in TRANSIENT_SEARCH:
                    break  # không có ảnh phù hợp: sang truy vấn kế
                if retry == MAX_RETRIES or not attempts.pause(exc.reason, retry):
                    raise
    raise last


def _upload(storage: ImageStorage, path: str, found: FoundImage, attempts: _Attempts) -> None:
    for retry in range(MAX_RETRIES + 1):
        attempts.count += 1
        try:
            storage.upload(path, found.content, found.content_type)
            return
        except StorageUnavailable as exc:
            if retry == MAX_RETRIES or not attempts.pause(exc.reason, retry):
                raise


def fetch_image(
    image_id: int,
    *,
    uow_factory: Callable[[], AbstractContextManager[UnitOfWork]],
    records: ImageRecords,
    search: ImageSearch,
    storage: ImageStorage,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> str:
    """Trả kết quả: `skipped` | `ready` | `failed:<lý do>`.

    Đọc dòng `pending` trong transaction ngắn, gọi mạng ngoài transaction, rồi ghi kết quả.
    """
    attempts = _Attempts(sleep, clock)
    with uow_factory() as uow:
        pending = records.load_pending(uow, image_id)
    if pending is None:
        return "skipped"  # đã ready/failed, hoặc Worker khác đang xử lý

    try:
        found = _find(search, pending.query, attempts)
        path = storage_path(image_id, found.content_type)
        _upload(storage, path, found, attempts)
    except (ImageSearchFailed, StorageUnavailable) as exc:
        reason = exc.reason
        _log.warning(
            "ai_meal image_failed id=%s reason=%s ms=%d attempts=%d",
            image_id, reason, attempts.elapsed_ms(), attempts.count,
        )
        with uow_factory() as uow:
            records.mark_failed(uow, image_id)
        return f"failed:{reason}"

    with uow_factory() as uow:
        records.mark_ready(uow, image_id, path, found)
    _log.info(
        "ai_meal image_ready id=%s ms=%d attempts=%d",
        image_id, attempts.elapsed_ms(), attempts.count,
    )
    return "ready"
