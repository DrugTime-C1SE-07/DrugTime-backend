"""Integration tests for Redis (Upstash) AI meal cache-aside with real Postgres & Redis (6.02).

Covers TC-CACHE-25: hit/miss, served_from_cache column, TTL expiry, invalidation on
medication / health-setup / consent withdrawal / refresh, rollback safety, and fail-open
when Redis is unreachable.

Task 5.09: keys are per-slot (`ai_meal:v2:<patient>:<input>:s<slot>`, slot = VN day mod 5);
refresh clears only today's slot; 403 paths never read the cache (counted via MGET stats);
catalog changes after caching are re-checked.
"""

import os
import time
from datetime import UTC, datetime

import pytest
from redis import Redis
from redis.exceptions import RedisError
from sqlalchemy import text
from test_meal_suggestions_api import (
    BODY,
    DISCLAIMER,
    add_rule,
    create_patient,
    disable_real_llm,
    install_fake_llm,
    log,
    meal,
    meal_rows,
    output,
    suggest,
)

from drugtime.modules.ai_meal.adapters.inbound import http as meal_http
from drugtime.modules.ai_meal.domain.cache_slots import slot_for_day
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


SLOTS = 5


def slot_keys(live_redis) -> list[bytes]:
    return sorted(k for k in live_redis.keys("ai_meal:v2:*") if b":idx:" not in k)


def mget_calls(live_redis) -> int:
    return live_redis.info("commandstats").get("cmdstat_mget", {}).get("calls", 0)


def today_slot() -> int:
    return slot_for_day(datetime.now(UTC), SLOTS)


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
    cache_keys = slot_keys(live_redis)
    assert len(cache_keys) == 1
    assert cache_keys[0].endswith(f":s{today_slot()}".encode())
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
    assert slot_keys(live_redis) == []  # withdraw clears every slot of the patient
    reads_before = mget_calls(live_redis)
    r_denied = suggest(client, auth, p, p)
    assert r_denied.status_code == 403
    assert len(llm.prompts) == 2
    assert mget_calls(live_redis) == reads_before  # PEP denies before any cache read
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

    # 5. Refresh -> bypasses cache and clears only today's slot post-commit (5.09)
    [today_key] = slot_keys(live_redis)
    base, _ = today_key.rsplit(b":s", 1)
    other_key = base + f":s{(today_slot() + 1) % SLOTS}".encode()
    patient_hash = base.split(b":")[2]
    live_redis.set(other_key, live_redis.get(today_key), ex=3600)
    live_redis.sadd(b"ai_meal:idx:v1:" + patient_hash, other_key)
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

    assert slot_keys(live_redis) == [other_key]  # today's slot gone, other day kept

    # Next non-refresh request misses today's slot and avoids dishes of the other slot
    r3 = suggest(client, auth, p, p)
    assert r3.status_code == 200
    assert len(llm.prompts) == 6
    assert "mon_da_goi_y" in llm.prompts[-1].user and "Canh bí" in llm.prompts[-1].user
    assert sorted(slot_keys(live_redis)) == sorted([today_key, other_key])

    # 6. Medication deletion invalidates cache post-commit
    med_id = db.execute(
        text("SELECT id FROM user_medications WHERE user_id = :u LIMIT 1"), {"u": p}
    ).scalar_one()
    del_resp = client.delete(f"/medications/{med_id}", headers=auth(p))
    assert del_resp.status_code == 204
    assert slot_keys(live_redis) == []  # every slot of the patient is cleared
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


def test_unauthorized_caller_denied_before_cache__AC10(
    client, db, make, auth, live_redis, patient
):
    p = patient["id"]
    llm = install_fake_llm(client)
    assert suggest(client, auth, p, p).status_code == 200
    keys, prompts = slot_keys(live_redis), len(llm.prompts)
    reads_before = mget_calls(live_redis)

    other = make.user(consents=("health_data", "ai_meal"))
    r = suggest(client, auth, other, p)
    assert (r.status_code, r.json()) == (403, {"detail": "khong_co_quyen"})
    assert make.access_logs(p)[-1] == log(other, "khong_co_quyen", "denied", "khong_co_quyen")
    assert patient["condition"] not in r.text and patient["ingredient"] not in r.text
    assert mget_calls(live_redis) == reads_before
    assert len(llm.prompts) == prompts and slot_keys(live_redis) == keys
    assert meal_rows(db, other) == []


def test_catalog_change_after_cache_is_rechecked__AC7(
    client, db, make, auth, admin_auth, live_redis, patient
):
    p = patient["id"]
    llm = install_fake_llm(client)
    llm.raw = output(meal("Cơm gà"), meal("Canh bưởi", ingredients=("Bưởi",)))
    r1 = suggest(client, auth, p, p)
    assert r1.status_code == 200, r1.text
    assert [m["name"] for m in r1.json()["suggestions"]] == ["Cơm gà", "Canh bưởi"]
    assert len(r1.json()["food_check"]["warnings"]) == 1

    # Admin adds a rule making grapefruit a food to avoid for the patient's ingredient.
    iid = db.execute(
        text("SELECT id FROM active_ingredients WHERE standard_name = :n"),
        {"n": patient["ingredient"]},
    ).scalar_one()
    add_rule(client, admin_auth[1], iid, food="Bưởi")

    r2 = suggest(client, auth, p, p)
    assert r2.status_code == 200, r2.text
    assert [m["name"] for m in r2.json()["suggestions"]] == ["Cơm gà"]
    foods = {w["food_to_avoid"] for w in r2.json()["food_check"]["warnings"]}
    assert "Bưởi" in foods and len(foods) == 2
    # Avoid-food list is part of the key: new key, LLM called again, served_from_cache false.
    assert len(llm.prompts) == 2
    assert meal_rows(db, p)[-1]["served_from_cache"] is False
    assert len(slot_keys(live_redis)) == 2
