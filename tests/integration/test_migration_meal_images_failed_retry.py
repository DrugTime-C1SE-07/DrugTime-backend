"""Migration 20261209024043_meal_images_failed_retry (adhoc-20261209-meal-suggestion-latency, AC8).

`ai_meal_reserve_image` cho giữ chỗ lại dòng `failed` (hoặc `pending` quá hạn) sau 10 phút thay
vì 24 giờ. Gọi hàm bằng kết nối api_role thật, như API gọi.
"""

import threading
from uuid import uuid4

import pytest
from sqlalchemy import text

FN = "ai_meal_reserve_image(text, text)"


def _row(db, status, minutes_ago, query="old query"):
    key = f"retry {uuid4().hex}"
    image_id = db.execute(
        text(
            "INSERT INTO meal_images (dish_key, image_query, status, updated_at) "
            "VALUES (:k, :q, :s, now() - make_interval(mins => :m)) RETURNING id"
        ),
        {"k": key, "q": query, "s": status, "m": minutes_ago},
    ).scalar_one()
    return key, image_id


def _reserve(conn, key, query="new query"):
    return conn.execute(
        text("SELECT * FROM ai_meal_reserve_image(:k, :q)"), {"k": key, "q": query}
    ).one()


def _state(db, image_id):
    return db.execute(
        text(
            "SELECT status, image_query, updated_at > now() - interval '1 minute' AS fresh "
            "FROM meal_images WHERE id = :i"
        ),
        {"i": image_id},
    ).one()


def test_failed_row_retried_after_10_minutes__AC8(db, role_engines):
    key, image_id = _row(db, "failed", 11)
    with role_engines["api_role"].begin() as c:
        r = _reserve(c, key)
    assert (r.image_id, r.status, r.enqueue) == (image_id, "pending", True)
    s = _state(db, image_id)
    assert (s.status, s.image_query, s.fresh) == ("pending", "new query", True)


@pytest.mark.parametrize("minutes_ago", [5, 9])
def test_failed_row_within_10_minutes_stays_failed__AC8(db, role_engines, minutes_ago):
    key, image_id = _row(db, "failed", minutes_ago)
    with role_engines["api_role"].begin() as c:
        r = _reserve(c, key)
    assert (r.image_id, r.status, r.enqueue) == (image_id, "failed", False)
    s = _state(db, image_id)
    assert (s.status, s.image_query, s.fresh) == ("failed", "old query", False)


def test_stale_pending_row_retried_after_10_minutes__AC8(db, role_engines):
    """Job bị mất (Worker chết giữa chừng): pending quá 2 phút là failed, sau 10 phút tìm lại."""
    stale, stale_id = _row(db, "pending", 5)
    old, old_id = _row(db, "pending", 11)
    with role_engines["api_role"].begin() as c:
        r_stale, r_old = _reserve(c, stale), _reserve(c, old)
    assert (r_stale.image_id, r_stale.status, r_stale.enqueue) == (stale_id, "failed", False)
    assert (r_old.image_id, r_old.status, r_old.enqueue) == (old_id, "pending", True)


def test_fresh_pending_and_ready_unchanged__AC8(db, role_engines):
    pending, pending_id = _row(db, "pending", 1)
    with role_engines["api_role"].begin() as c:
        r = _reserve(c, pending)
    assert (r.image_id, r.status, r.enqueue) == (pending_id, "pending", False)


def test_concurrent_reserve_of_failed_row_enqueues_once__AC8(db, role_engines,
                                                              wait_for_lock_waiters):
    """Hai request cùng giữ chỗ một dòng failed cũ: chỉ một request đẩy job."""
    key, image_id = _row(db, "failed", 30)
    engine = role_engines["api_role"]
    second: dict = {}

    def other():
        with engine.begin() as c2:
            second["r"] = _reserve(c2, key)

    with engine.begin() as c1:
        first = _reserve(c1, key)
        worker = threading.Thread(target=other)
        worker.start()
        wait_for_lock_waiters(1)  # request thứ hai chờ khóa dòng (FOR UPDATE)
    worker.join(timeout=20)
    assert not worker.is_alive()
    assert (first.status, first.enqueue) == ("pending", True)
    assert (second["r"].image_id, second["r"].status, second["r"].enqueue) == (
        image_id, "pending", False)


def test_reserve_function_keeps_definer_and_grants__AC8(db):
    row = db.execute(text(
        "SELECT prosecdef, proconfig FROM pg_proc WHERE proname = 'ai_meal_reserve_image'"
    )).one()
    assert row.prosecdef is True
    assert "search_path=public, pg_temp" in row.proconfig
    privileges = {
        role: db.execute(text("SELECT has_function_privilege(:r, :f, 'EXECUTE')"),
                         {"r": role, "f": FN}).scalar_one()
        for role in ("api_role", "worker_role", "anon", "authenticated", "service_role")
    }
    assert privileges == {"api_role": True, "worker_role": False, "anon": False,
                          "authenticated": False, "service_role": False}
    # Chỉ một định nghĩa (CREATE OR REPLACE, không tạo bản trùng chữ ký khác).
    assert db.execute(text(
        "SELECT count(*) FROM pg_proc WHERE proname = 'ai_meal_reserve_image'"
    )).scalar_one() == 1
