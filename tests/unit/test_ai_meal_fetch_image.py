"""Use case Worker fetch_image và Celery task (task 5.11: AC7, AC8)."""

from contextlib import contextmanager
from unittest.mock import patch

import pytest

from drugtime.modules.ai_meal import tasks
from drugtime.modules.ai_meal.application.fetch_image import fetch_image, storage_path
from drugtime.modules.ai_meal.application.ports import FoundImage, PendingImage
from drugtime.modules.ai_meal.domain.errors import ImageSearchFailed, StorageUnavailable

FOUND = FoundImage(b"\xff\xd8\xffx", "image/jpeg", "111", "Nguyễn Văn A",
                   "https://pixabay.com/users/nguyen_van_a-222/", "https://pixabay.com/photos/example-111/")


PENDING = PendingImage(42, "vietnamese sour fish soup")


class Records:
    def __init__(self, pending=PENDING):
        self.pending, self.events = pending, []

    def load_pending(self, uow, image_id):
        self.events.append(("load", image_id))
        return self.pending

    def mark_ready(self, uow, image_id, path, found):
        self.events.append(("ready", image_id, path, found))

    def mark_failed(self, uow, image_id):
        self.events.append(("failed", image_id))


class Search:
    def __init__(self, result):
        self.result, self.queries = result, []

    def find(self, query):
        self.queries.append(query)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


class Storage:
    def __init__(self, fail=False):
        self.fail, self.uploads = fail, []

    def upload(self, path, content, content_type):
        if self.fail:
            raise StorageUnavailable("status_500")
        self.uploads.append((path, content, content_type))


@contextmanager
def _uow():
    yield object()


class FakeTime:
    """Đồng hồ giả: `sleep` tiến đồng hồ, không chờ thật."""

    def __init__(self, step=0.0):
        self.now, self.step, self.sleeps = 0.0, step, []

    def clock(self):
        self.now += self.step
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def _run(records, search, storage, fake=None):
    fake = fake or FakeTime()
    return fetch_image(42, uow_factory=_uow, records=records, search=search, storage=storage,
                       sleep=fake.sleep, clock=fake.clock)


def test_success_uploads_and_marks_ready_with_attribution__AC7():
    records, search, storage = Records(), Search(FOUND), Storage()
    assert _run(records, search, storage) == "ready"
    assert search.queries == ["vietnamese sour fish soup"]
    assert storage.uploads == [("42.jpg", FOUND.content, "image/jpeg")]
    assert records.events[-1] == ("ready", 42, "42.jpg", FOUND)


@pytest.mark.parametrize("reason", ["rate_limited", "upstream", "timeout", "network"])
def test_transient_error_three_times_marks_failed__AC7(reason):
    """Lỗi tạm thời: thử lại 2 lần trên cùng truy vấn, không sang truy vấn dự phòng."""
    records, storage, search = Records(), Storage(), Search(ImageSearchFailed(reason))
    assert _run(records, search, storage) == f"failed:{reason}"
    assert search.queries == ["vietnamese sour fish soup"] * 3
    assert storage.uploads == [] and records.events[-1] == ("failed", 42)


@pytest.mark.parametrize("reason", ["no_result", "not_image", "too_large", "invalid_response"])
def test_all_queries_without_image_marks_failed__AC7(reason):
    """Không có ảnh phù hợp: mỗi truy vấn dự phòng thử một lần, rồi failed."""
    records, storage, search = Records(), Storage(), Search(ImageSearchFailed(reason))
    assert _run(records, search, storage) == f"failed:{reason}"
    assert search.queries == ["vietnamese sour fish soup", "fish soup", "soup food"]
    assert storage.uploads == [] and records.events[-1] == ("failed", 42)


class FlakyStorage(Storage):
    def __init__(self, failures):
        super().__init__()
        self.failures, self.calls = failures, 0

    def upload(self, path, content, content_type):
        self.calls += 1
        if self.calls <= self.failures:
            raise StorageUnavailable("status_503")
        super().upload(path, content, content_type)


def test_storage_failure_retried_then_ready__AC7():
    records, storage = Records(), FlakyStorage(failures=2)
    assert _run(records, Search(FOUND), storage) == "ready"
    assert storage.calls == 3 and records.events[-1][0] == "ready"


def test_storage_failure_three_times_marks_failed__AC7():
    records, storage = Records(), FlakyStorage(failures=3)
    assert _run(records, Search(FOUND), storage) == "failed:status_503"
    assert storage.calls == 3 and records.events[-1] == ("failed", 42)


def test_not_pending_is_skipped():
    records, search = Records(pending=None), Search(FOUND)
    assert _run(records, search, Storage()) == "skipped"
    assert search.queries == []


@pytest.mark.parametrize(("ct", "ext"), [("image/jpeg", "jpg"), ("image/png", "png"),
                                         ("image/webp", "webp")])
def test_storage_path_by_type(ct, ext):
    assert storage_path(7, ct) == f"7.{ext}"


def test_task_disabled_does_not_call_provider__AC8(monkeypatch):
    monkeypatch.setattr(tasks, "get_settings", lambda: type("S", (), {
        "ai_meal_image_enabled": False,
        "pixabay_api_key": type("K", (), {"get_secret_value": lambda self: "k"})(),
    })())
    with patch.object(tasks, "fetch_image") as run:
        assert tasks.fetch_meal_image(42) == "disabled"
    run.assert_not_called()


def test_task_missing_key_does_not_call_provider__AC9(monkeypatch):
    """adhoc-20261120-pixabay-meal-images: bật ảnh nhưng thiếu PIXABAY_API_KEY → disabled."""
    monkeypatch.setattr(tasks, "get_settings", lambda: type("S", (), {
        "ai_meal_image_enabled": True,
        "pixabay_api_key": type("K", (), {"get_secret_value": lambda self: ""})(),
    })())
    with (
        patch.object(tasks, "fetch_image") as run,
        patch.object(tasks, "PixabayClient") as client,
    ):
        assert tasks.fetch_meal_image(42) == "disabled"
    run.assert_not_called()
    client.assert_not_called()


def test_task_registered_with_expected_name():
    assert tasks.fetch_meal_image.name == "ai_meal.fetch_image"


# --- adhoc-20261209-meal-suggestion-latency: thử lại và truy vấn dự phòng (AC7) ---


class ScriptedSearch:
    """Kết quả theo truy vấn; mỗi truy vấn một danh sách kết quả lần lượt (lần cuối lặp lại)."""

    def __init__(self, script):
        self.script, self.queries = script, []

    def find(self, query):
        self.queries.append(query)
        results = self.script.get(query, [ImageSearchFailed("no_result")])
        result = results[min(self.queries.count(query), len(results)) - 1]
        if isinstance(result, Exception):
            raise result
        return result


def test_no_result_falls_back_to_shorter_query__AC7():
    records, storage = Records(), Storage()
    search = ScriptedSearch({"fish soup": [FOUND]})
    assert _run(records, search, storage) == "ready"
    assert search.queries == ["vietnamese sour fish soup", "fish soup"]
    assert records.events[-1] == ("ready", 42, "42.jpg", FOUND)


def test_transient_error_retried_then_ready__AC7():
    records, storage = Records(), Storage()
    search = ScriptedSearch({"vietnamese sour fish soup": [ImageSearchFailed("timeout"), FOUND]})
    assert _run(records, search, storage) == "ready"
    assert search.queries == ["vietnamese sour fish soup"] * 2


def test_backoff_between_retries__AC7():
    fake = FakeTime()
    search = ScriptedSearch({"vietnamese sour fish soup": [ImageSearchFailed("timeout"),
                                                           ImageSearchFailed("network"), FOUND]})
    assert _run(Records(), search, Storage(), fake) == "ready"
    assert fake.sleeps == [0.5, 1.5]


def test_rate_limited_waits_longer_before_retry__AC7():
    fake = FakeTime()
    search = ScriptedSearch({"vietnamese sour fish soup": [ImageSearchFailed("rate_limited"),
                                                           FOUND]})
    assert _run(Records(), search, Storage(), fake) == "ready"
    assert fake.sleeps == [2.0]


def test_no_result_does_not_wait__AC7():
    fake = FakeTime()
    assert _run(Records(), ScriptedSearch({"soup food": [FOUND]}), Storage(), fake) == "ready"
    assert fake.sleeps == []


def test_job_deadline_marks_failed__AC7():
    """Mỗi lượt gọi tốn 25 giây (đồng hồ giả): hết 60 giây thì dừng, không chờ thêm."""
    records, fake = Records(), FakeTime(step=25.0)
    search = Search(ImageSearchFailed("no_result"))
    assert _run(records, search, Storage(), fake) == "failed:timeout"
    assert len(search.queries) < 3
    assert records.events[-1] == ("failed", 42)


def test_fetch_logs_ms_attempts_without_query__AC11(caplog):
    caplog.set_level("INFO", logger="drugtime.modules.ai_meal.application.fetch_image")
    _run(Records(), ScriptedSearch({"fish soup": [FOUND]}), Storage())
    _run(Records(), Search(ImageSearchFailed("timeout")), Storage())
    text = caplog.text
    assert "image_ready id=42 ms=" in text and "attempts=3" in text  # 2 lượt tìm + 1 upload
    assert "image_failed id=42 reason=timeout ms=" in text
    assert "fish" not in text and "soup" not in text and "http" not in text


def test_task_reuses_http_client_per_thread__AC9(monkeypatch):
    """Pool luồng: cùng luồng dùng lại một client cho Pixabay và Storage; luồng khác client khác."""
    import threading

    monkeypatch.setattr(tasks, "_local", threading.local())
    monkeypatch.setattr(tasks, "get_settings", lambda: type("S", (), {
        "ai_meal_image_enabled": True,
        "pixabay_api_key": type("K", (), {"get_secret_value": lambda self: "k"})(),
        "pixabay_timeout_seconds": 10.0,
        "supabase_url": "http://storage.test",
        "supabase_service_key": "service",
        "ai_meal_image_bucket": "meal-images",
    })())
    seen = []

    def fake_fetch(image_id, *, search, storage, **_):
        seen.append((threading.get_ident(), search._client, storage._client))
        return "ready"

    monkeypatch.setattr(tasks, "fetch_image", fake_fetch)
    tasks.fetch_meal_image(1)
    tasks.fetch_meal_image(2)
    worker = threading.Thread(target=tasks.fetch_meal_image, args=(3,))
    worker.start()
    worker.join()

    (t1, s1, st1), (t2, s2, st2), (t3, s3, _) = seen
    assert s1 is st1 is s2 is st2  # cùng luồng: một client, dùng chung Pixabay và Storage
    assert t3 != t1 and s3 is not s1  # luồng khác: client riêng
