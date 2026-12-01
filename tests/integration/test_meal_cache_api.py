"""Integration tests for Redis (Upstash) AI meal cache-aside with real Postgres & Redis (6.02).

Covers TC-CACHE-25: hit/miss, served_from_cache column, TTL expiry, invalidation on
medication / health-setup / consent withdrawal / refresh, rollback safety, and fail-open
when Redis is unreachable.
"""

import os
import time

import pytest
from redis import Redis
from redis.exceptions import RedisError
from sqlalchemy import text
from test_meal_suggestions_api import (
    BODY,
    DISCLAIMER,
    create_patient,
    disable_real_llm,
    install_fake_llm,
    meal,
    meal_rows,
    output,
    suggest,
)

from drugtime.modules.ai_meal.adapters.inbound import http as meal_http
from drugtime.shared.config import get_settings


@pytest.fixture
def live_redis(monkeypatch):
    redis_url = os.environ.get("TEST_REDIS_URL", "redis://127.0.0.1:6379/15")
    client = Redis.from_url(redis_url, socket_timeout=1.0, socket_connect_timeout=1.0)
    try:
        client.ping()
    except RedisError as exc:
        pytest.skip(f"Local Redis is not running ({type(exc).__name__})")
    client.flushdb()
    disable_real_llm(monkeypatch)
    monkeypatch.setenv("REDIS_URL", redis_url)
    monkeypatch.setenv("AI_MEAL_CACHE_ENABLED", "true")
    monkeypatch.setenv("AI_MEAL_CACHE_TTL_SECONDS", "3600")
    get_settings.cache_clear()
    yield client
    client.flushdb()
    get_settings.cache_clear()


@pytest.fixture
def patient(client, db, make, auth, admin_auth, scheduled_body):
    return create_patient(client, db, make, auth, admin_auth, scheduled_body)


def test_hit_miss_served_from_cache_and_invalidation__TC_CACHE_25(
    client, db, make, auth, live_redis, patient
):
    p = patient["id"]
    llm = install_fake_llm(client)
    llm.raw = output(
        {**meal("Cơm gà"), "tags": ["Ít muối", patient["ingredient"]]},
        meal("Canh bí"),
    )

    # 1. Miss -> LLM called, served_from_cache=False, TTL <= 3600
    r1 = suggest(client, auth, p, p)
    assert r1.status_code == 200, r1.text
    assert len(llm.prompts) == 1
    assert meal_rows(db, p)[-1]["served_from_cache"] is False
    cache_keys = [k for k in live_redis.keys("ai_meal:v1:*") if b":idx:" not in k]
    assert len(cache_keys) == 1
    assert 0 < live_redis.ttl(cache_keys[0]) <= 3600

    # 2. Hit -> LLM skipped, served_from_cache=True, no-store, food_check & tag filter fresh
    r2 = suggest(client, auth, p, p)
    assert r2.status_code == 200, r2.text
    assert r2.headers["cache-control"] == "no-store"
    assert r2.json()["disclaimer"] == DISCLAIMER
    assert r2.json()["food_check"] == r1.json()["food_check"]
    assert r2.json()["suggestions"][0]["tags"] == ["Ít muối"]
    assert len(llm.prompts) == 1
    assert meal_rows(db, p)[-1]["served_from_cache"] is True

    # 2b. Rollback (409 conflict on stale revision) leaves Redis cache intact
    bad_put = client.put(
        "/profile/health-setup",
        json={"revision": "stale-revision", "allergies": {"status": "none_known"}},
        headers=auth(p),
    )
    assert bad_put.status_code == 409
    r_after_rollback = suggest(client, auth, p, p)
    assert r_after_rollback.status_code == 200
    assert len(llm.prompts) == 1
    assert meal_rows(db, p)[-1]["served_from_cache"] is True

    # 2c. TTL expiry forces cache miss
    live_redis.expire(cache_keys[0], 1)
    time.sleep(1.2)
    r_expired = suggest(client, auth, p, p)
    assert r_expired.status_code == 200
    assert len(llm.prompts) == 2
    assert meal_rows(db, p)[-1]["served_from_cache"] is False

    # 3. Consent revoked via HTTP POST /consents/ai_meal/withdraw -> invalidates cache & 403
    wd_resp = client.post("/consents/ai_meal/withdraw", headers=auth(p))
    assert wd_resp.status_code == 200
    r_denied = suggest(client, auth, p, p)
    assert r_denied.status_code == 403
    assert len(llm.prompts) == 2
    make.consent(p, "ai_meal")
    # Re-granting consent does not hit stale pre-withdrawal cache
    r_after_consent = suggest(client, auth, p, p)
    assert r_after_consent.status_code == 200
    assert len(llm.prompts) == 3

    # 4. Health setup update via PUT /profile/health-setup -> invalidates cache post-commit
    setup_get = client.get("/profile/health-setup", headers=auth(p))
    assert setup_get.status_code == 200
    setup_put = client.put(
        "/profile/health-setup",
        json={"revision": setup_get.json()["revision"], "allergies": {"status": "none_known"}},
        headers=auth(p),
    )
    assert setup_put.status_code == 200
    r_after_setup = suggest(client, auth, p, p)
    assert r_after_setup.status_code == 200
    assert len(llm.prompts) == 4

    # 5. Refresh -> bypasses cache and invalidates post-commit
    llm.raw = output(meal("Bún bò"), meal("Cơm tấm"))
    r_ref = suggest(
        client,
        auth,
        p,
        p,
        body={**BODY, "previous_suggestion_id": r_after_setup.json()["suggestion_id"]},
    )
    assert r_ref.status_code == 200, r_ref.text
    assert len(llm.prompts) == 5
    assert meal_rows(db, p)[-1]["served_from_cache"] is False

    # Next non-refresh request misses because refresh invalidated cache
    r3 = suggest(client, auth, p, p)
    assert r3.status_code == 200
    assert len(llm.prompts) == 6

    # 6. Medication deletion invalidates cache post-commit
    med_id = db.execute(
        text("SELECT id FROM user_medications WHERE user_id = :u LIMIT 1"), {"u": p}
    ).scalar_one()
    del_resp = client.delete(f"/medications/{med_id}", headers=auth(p))
    assert del_resp.status_code == 204
    r4 = suggest(client, auth, p, p)
    assert r4.status_code == 200
    assert len(llm.prompts) == 7


def test_fail_open_when_redis_unreachable__TC_CACHE_25(
    client, db, auth, monkeypatch, patient
):
    disable_real_llm(monkeypatch)
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:6399/0")
    monkeypatch.setenv("AI_MEAL_CACHE_ENABLED", "true")
    monkeypatch.setenv("AI_MEAL_CACHE_TIMEOUT_SECONDS", "0.2")
    get_settings.cache_clear()
    dep = getattr(meal_http, "get_meal_cache", None)
    if dep is not None:
        client.app.dependency_overrides.pop(dep, None)

    p = patient["id"]
    llm = install_fake_llm(client)
    r = suggest(client, auth, p, p)
    assert r.status_code == 200, r.text
    assert len(llm.prompts) == 1
    assert meal_rows(db, p)[-1]["served_from_cache"] is False
    assert r.json()["disclaimer"] == DISCLAIMER
    get_settings.cache_clear()
