"""Worker pool luồng xử lý ảnh món song song (adhoc-20261209-meal-suggestion-latency, AC9).

Chạy Celery worker thật (pool `threads`, 8 luồng như `scripts/start_worker.sh`) trong tiến trình
test, broker `memory://` (không dùng Redis/Upstash). Use case `fetch_image` ghi DB local bằng
kết nối `worker_role` thật; kho ảnh và Storage là bản giả, mỗi lượt tìm mất 1 giây (giả lập mạng).
"""

import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import text

from drugtime.modules.ai_meal.adapters.outbound.sql_meal_images import SqlMealImages
from drugtime.modules.ai_meal.application.fetch_image import fetch_image
from drugtime.modules.ai_meal.application.ports import FoundImage

celery = pytest.importorskip("celery")
from celery.contrib.testing.worker import start_worker  # noqa: E402

JOBS = 18
CONCURRENCY = 8
SEARCH_SECONDS = 1.0
JPEG = b"\xff\xd8\xff\xe0fake-jpeg"


class SlowSearch:
    def __init__(self):
        self.lock = threading.Lock()
        self.in_flight = self.max_in_flight = 0

    def find(self, query):
        with self.lock:
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            time.sleep(SEARCH_SECONDS)  # giả lập gọi Pixabay
        finally:
            with self.lock:
                self.in_flight -= 1
        return FoundImage(JPEG, "image/jpeg", "111", "Nguyễn Văn A",
                          "https://pixabay.com/users/nguyen_van_a-222/",
                          "https://pixabay.com/photos/example-111/")


class MemoryStorage:
    def __init__(self):
        self.lock, self.files = threading.Lock(), {}

    def upload(self, path, content, content_type):
        with self.lock:
            self.files[path] = content


def test_eighteen_image_jobs_run_concurrently_on_threads_pool__AC9(db, role_engines):
    ids = [
        db.execute(text("INSERT INTO meal_images (dish_key, image_query, status) "
                        "VALUES (:k, 'fish soup', 'pending') RETURNING id"),
                   {"k": f"pool {uuid4().hex}"}).scalar_one()
        for _ in range(JOBS)
    ]
    search, storage = SlowSearch(), MemoryStorage()

    @contextmanager
    def worker_uow():
        with role_engines["worker_role"].begin() as conn:
            yield SimpleNamespace(connection=conn)

    app = celery.Celery("latency-test", broker="memory://", backend="cache+memory://")
    # Broker bộ nhớ hỏi hàng đợi theo chu kỳ (Redis thật dùng BRPOP); rút chu kỳ để đo Worker.
    app.conf.update(worker_prefetch_multiplier=1, task_acks_late=True,
                    broker_transport_options={"polling_interval": 0.05},
                    result_backend_transport_options={"polling_interval": 0.05})
    spans: list[tuple[float, float]] = []
    spans_lock = threading.Lock()

    @app.task(name="test.fetch_meal_image")
    def job(image_id):
        begin = time.monotonic()
        try:
            return fetch_image(image_id, uow_factory=worker_uow, records=SqlMealImages(),
                               search=search, storage=storage)
        finally:
            with spans_lock:
                spans.append((begin, time.monotonic()))

    with start_worker(app, pool="threads", concurrency=CONCURRENCY,
                      perform_ping_check=False, shutdown_timeout=30):
        results = [job.delay(i) for i in ids]
        outcomes = [r.get(timeout=60, interval=0.05) for r in results]

    assert outcomes == ["ready"] * JOBS  # không job nào lỗi (kể cả lỗi pool kết nối DB)
    assert search.max_in_flight == CONCURRENCY
    # Từ lúc job đầu bắt đầu tới lúc job cuối xong. Tuần tự: ≥ 18 giây.
    # Lý tưởng 3 đợt × 1 giây, nhưng broker memory:// giao đợt kế chậm vài giây (đo bằng job
    # chỉ sleep, không DB: 7,1 giây; evidence/test-celery-memory-overhead.log); Redis thật dùng
    # BRPOP nên không có độ trễ này. Vì vậy chỉ khẳng định nhanh hơn một nửa so với tuần tự;
    # thời gian thật đo ở AC11.
    processing = max(end for _, end in spans) - min(begin for begin, _ in spans)
    print(f"AC9: {JOBS} jobs, {CONCURRENCY} threads, processing {processing:.2f}s")
    assert processing < JOBS * SEARCH_SECONDS / 2, f"processing {processing:.1f}s"
    statuses = db.execute(text("SELECT status, count(*) FROM meal_images WHERE id = ANY(:ids) "
                               "GROUP BY status"), {"ids": ids}).all()
    assert [tuple(s) for s in statuses] == [("ready", JOBS)]
    assert len(storage.files) == JOBS
