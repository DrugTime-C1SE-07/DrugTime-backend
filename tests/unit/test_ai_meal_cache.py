"""Unit tests for Redis (Upstash) cache-aside on AI meal suggestions (tasks 6.01, 6.02).

Covers: TC-CACHE-01..TC-CACHE-23 (PEP before cache, hit/miss, served_from_cache, TTL cap,
key scoping & zero PII, fail-open, refresh bypass+invalidation, post-commit invalidation).
"""

import importlib
import importlib.util
import json
import logging
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from redis.exceptions import RedisError

from drugtime.main import create_app
from drugtime.modules.access.domain.rules import Action, Scope
from drugtime.modules.ai_meal import api as ai_meal_api
from drugtime.modules.ai_meal.adapters.inbound import http
from drugtime.modules.ai_meal.adapters.outbound.sql_meal_suggestions import SqlMealSuggestions
from drugtime.modules.ai_meal.application import suggest_meals as uc
from drugtime.modules.ai_meal.application.ports import FoodCheck, FoodWarningView
from drugtime.modules.ai_meal.domain.cache_slots import slot_for_day
from drugtime.modules.ai_meal.domain.errors import (
    LlmDisabled,
    LlmInvalidOutput,
    LlmUnavailable,
    MealInputIncomplete,
    PreviousSuggestionNotFound,
    RefreshLimitReached,
)
from drugtime.modules.ai_meal.domain.model import DietaryDeclaration, MealSuggestionInput
from drugtime.modules.consent import api as consent_api
from drugtime.modules.identity import api as identity
from drugtime.modules.medication import api as medication_api
from drugtime.shared.config import Settings
from drugtime.shared.db import SqlUnitOfWork, get_uow
from drugtime.shared.errors import Forbidden

PATIENT_A = uuid4()
PATIENT_B = uuid4()
T0 = datetime(2026, 12, 1, 7, 0, tzinfo=UTC)
SLOTS = 5
TODAY = slot_for_day(T0, SLOTS)  # ô của T0 (task 5.09)
WARNING = FoodWarningView(
    81, 930, 620, "Losartan", "Thực phẩm giàu kali (chuối, cam)", 2, "Tăng kali máu", "Dược thư"
)
CHECK = FoodCheck("co_tuong_tac", (WARNING,), ("Losartan",), ("Cozaar 50mg",))

GOOD = json.dumps(
    {
        "meal_type": "trua",
        "suggestions": [
            {
                "name": "Cơm gà luộc",
                "dish_type": "com",
                "image_query": "boiled chicken rice",
                "tags": ["Ít muối"],
                "kcal_estimate": 500,
                "cook_minutes": 30,
                "benefits": [
                    {"text": "Ít muối, tốt cho huyết áp", "related_to": "condition:1"},
                    {"text": "Bổ sung đạm", "related_to": "general"},
                ],
                "ingredients": [
                    {"name": "Gà", "amount": "120 g", "group": "chinh", "use_sparingly": False}
                ],
            }
        ],
    },
    ensure_ascii=False,
)

PREVIOUS = {
    "prompt_version": "meal-v2",
    "meal_type": "trua",
    "suggestions": [
        {
            "name": "Món cũ",
            "dish_type": "com",
            "is_new": True,
            "image_id": None,
            "tags": [],
            "kcal_estimate": 450,
            "cook_minutes": 20,
            "benefits": [{"text": "Đủ chất", "related_to": "general"}],
            "ingredients": [
                {"name": "Gạo", "amount": "80 g", "group": "chinh", "use_sparingly": False}
            ],
        }
    ],
}

BODY = {
    "meal_type": "trua",
    "allergies": {"none": False, "items": ["Tôm"]},
    "dietary_restrictions": {"none": True, "items": []},
    "preferences": ["Ít cay"],
}


def _redis_cache_cls():
    mod_name = "drugtime.modules.ai_meal.adapters.outbound.redis_meal_cache"
    if importlib.util.find_spec(mod_name) is None:
        pytest.fail("redis_meal_cache module not implemented yet")
    mod = importlib.import_module(mod_name)
    return mod.RedisMealCache


def _make_input(**overrides) -> MealSuggestionInput:
    defaults = dict(
        meal_type="trua",
        active_ingredients=("Losartan",),
        conditions=("Tăng huyết áp",),
        avoid_foods=(WARNING.food_to_avoid,),
        allergies=DietaryDeclaration(False, ("Tôm",)),
        restrictions=DietaryDeclaration(True, ()),
        preferences=("Ít cay",),
    )
    defaults.update(overrides)
    return MealSuggestionInput.build(**defaults)


def _request(**overrides) -> uc.MealRequest:
    values = dict(
        meal_type="trua",
        allergies=DietaryDeclaration(False, ("Tôm",)),
        dietary_restrictions=DietaryDeclaration(True, ()),
        preferences=("Ít cay",),
    )
    values.update(overrides)
    return uc.MealRequest(**values)


class FakeFood:
    def __init__(self, check=CHECK):
        self.check = check

    def read(self, uow, patient_id):
        return self.check


class FakeConditions:
    def names(self, uow, patient_id):
        return ["Tăng huyết áp"]


class FakeSuggester:
    def __init__(self, raw=GOOD, error=None):
        self.raw, self.error, self.calls = raw, error, 0

    def suggest(self, prompt):
        self.calls += 1
        if self.error:
            raise self.error
        return self.raw


class FakeStore:
    def __init__(self, previous=None, used=0):
        self.rows = []
        self.previous = previous or {}
        self.used = used

    def insert(
        self, uow, user_id, content, previous_suggestion_id=None, *, served_from_cache=False
    ):
        self.rows.append((user_id, content, previous_suggestion_id, served_from_cache))
        return 4001, T0

    def find_previous(self, uow, suggestion_id, user_id):
        return self.previous.get((suggestion_id, user_id))

    def count_refreshes(self, uow, user_id, since, *, lock):
        return self.used


class FakeCache:
    """Cache nhiều ô (task 5.09). `initial` khóa 3 phần (patient, data, version) = ô của T0."""

    def __init__(self, initial=None, *, fail_get=False, fail_set=False, fail_invalidate=False):
        self.data = {}
        for key, raw in (initial or {}).items():
            self.data[key if len(key) == 4 else (*key, TODAY)] = raw
        self.fail_get = fail_get
        self.fail_set = fail_set
        self.fail_invalidate = fail_invalidate
        self.gets = []
        self.sets = []  # (patient, data, version, raw, slot)
        self.invalidated = []
        self.slot_invalidations = []

    def get_slots(self, patient_id, data, prompt_version, count):
        self.gets.append((patient_id, data, prompt_version, count))
        if self.fail_get:
            return [None] * count
        return [self.data.get((patient_id, data, prompt_version, i)) for i in range(count)]

    def set_slot(self, patient_id, data, prompt_version, slot, raw_output):
        self.sets.append((patient_id, data, prompt_version, raw_output, slot))
        if not self.fail_set:
            self.data[(patient_id, data, prompt_version, slot)] = raw_output

    def invalidate_slot(self, patient_id, data, prompt_version, slot):
        self.slot_invalidations.append((patient_id, data, prompt_version, slot))
        if not self.fail_invalidate:
            self.data.pop((patient_id, data, prompt_version, slot), None)

    def invalidate_patient(self, patient_id):
        self.invalidated.append(patient_id)
        if not self.fail_invalidate:
            for k in [k for k in self.data if k[0] == patient_id]:
                del self.data[k]

    def get(self, patient_id, data, prompt_version, slot=TODAY):
        """Chỉ cho assert trong test (không thuộc port)."""
        return self.data.get((patient_id, data, prompt_version, slot))


class InMemoryRedis:
    """Minimal in-memory Redis stub supporting pipeline, get, smembers, delete."""

    def __init__(self, *, fail_get=False, fail_set=False, fail_invalidate=False):
        self.kv: dict[str, tuple[str, int]] = {}
        self.sets: dict[str, tuple[set[str], int]] = {}
        self.fail_get = fail_get
        self.fail_set = fail_set
        self.fail_invalidate = fail_invalidate
        self.set_calls = []

    def get(self, key: str):
        if self.fail_get:
            raise RedisError("redis get down")
        item = self.kv.get(key)
        return None if item is None else item[0]

    def mget(self, keys):
        if self.fail_get:
            raise RedisError("redis mget down")
        return [self.get(k) for k in keys]

    def smembers(self, key: str):
        if self.fail_invalidate:
            raise RedisError("redis smembers down")
        item = self.sets.get(key)
        return set() if item is None else set(item[0])

    def delete(self, *keys: str):
        if self.fail_invalidate:
            raise RedisError("redis delete down")
        for k in keys:
            self.kv.pop(k, None)
            self.sets.pop(k, None)
        return len(keys)

    def pipeline(self):
        return _InMemoryPipeline(self)


class _InMemoryPipeline:
    def __init__(self, redis: InMemoryRedis):
        self._r = redis
        self._ops = []

    def set(self, key: str, value: str, ex: int):
        self._ops.append(("set", key, value, ex))
        return self

    def sadd(self, key: str, member: str):
        self._ops.append(("sadd", key, member))
        return self

    def expire(self, key: str, ex: int):
        self._ops.append(("expire", key, ex))
        return self

    def execute(self):
        if self._r.fail_set:
            raise RedisError("redis pipeline down")
        for op in self._ops:
            if op[0] == "set":
                _, k, v, ex = op
                self._r.kv[k] = (v, ex)
                self._r.set_calls.append((k, v, ex))
            elif op[0] == "sadd":
                _, k, m = op
                cur, ex = self._r.sets.get(k, (set(), 0))
                cur.add(m)
                self._r.sets[k] = (cur, ex)
            elif op[0] == "expire":
                _, k, ex = op
                if k in self._r.sets:
                    cur, _ = self._r.sets[k]
                    self._r.sets[k] = (cur, ex)
        return [True] * len(self._ops)


def _run_uc(
    *,
    caller_id=PATIENT_A,
    patient_id=PATIENT_A,
    request=None,
    suggester="default",
    store=None,
    cache=None,
    authorize=None,
):
    sug = FakeSuggester() if suggester == "default" else suggester
    store = store or FakeStore()
    auth_calls = []

    def _auth(*args, **kwargs):
        auth_calls.append(kwargs)
        if authorize is not None:
            authorize(*args, **kwargs)

    with patch.object(uc.access, "authorize", side_effect=_auth):
        outcome = uc.suggest_meals(
            object(),
            caller_id=caller_id,
            caller_is_admin=False,
            patient_id=patient_id,
            request=request or _request(),
            suggester=sug,
            food=FakeFood(),
            conditions=FakeConditions(),
            store=store,
            cache=cache,
            refresh_limit=2,
            now=lambda: T0,
        )
    return outcome, sug, store, auth_calls


# --- TC-CACHE-01..03: PEP & validation before cache --------------------------------------------


def test_pep_denied_before_cache_and_llm__TC_CACHE_01():
    cache = FakeCache(initial={(PATIENT_A, _make_input(), "meal-v2"): GOOD})
    sug = FakeSuggester()

    def deny(*args, **kwargs):
        raise Forbidden("consent_revoked")

    with pytest.raises(Forbidden):
        _run_uc(suggester=sug, cache=cache, authorize=deny)
    assert cache.gets == [] and cache.sets == [] and sug.calls == 0


def test_incomplete_input_rejected_before_cache__TC_CACHE_02():
    cache = FakeCache()
    with pytest.raises(MealInputIncomplete):
        _run_uc(request=_request(allergies=None), cache=cache)
    assert cache.gets == [] and cache.sets == []


def test_llm_disabled_fails_before_cache__TC_CACHE_03():
    cache = FakeCache(initial={(PATIENT_A, _make_input(), "meal-v2"): GOOD})
    with pytest.raises(LlmDisabled):
        _run_uc(suggester=None, cache=cache)
    assert cache.gets == [] and cache.sets == []


# --- TC-CACHE-04..07: Miss, Hit, Family, Failed LLM --------------------------------------------


def test_cache_miss_calls_llm_caches_valid_json_and_marks_not_cached__TC_CACHE_04():
    cache = FakeCache()
    outcome, sug, store, auth_calls = _run_uc(cache=cache)
    assert sug.calls == 1
    assert len(cache.gets) == 1 and len(cache.sets) == 1
    assert cache.sets[0][3] == GOOD
    assert store.rows[0][3] is False
    assert (auth_calls[0]["scope"], auth_calls[0]["action"]) == (Scope.MEAL, Action.READ)
    assert outcome.result.suggestions[0].name == "Cơm gà luộc"


@pytest.mark.parametrize(
    ("suggester", "exc"),
    [
        (FakeSuggester(error=LlmUnavailable("timeout")), LlmUnavailable),
        (FakeSuggester(raw="not-json"), LlmInvalidOutput),
    ],
)
def test_llm_error_or_invalid_output_never_cached__TC_CACHE_05(suggester, exc):
    cache = FakeCache()
    with pytest.raises(exc):
        _run_uc(suggester=suggester, cache=cache)
    assert cache.sets == []


def test_cache_hit_skips_llm_reruns_filters_and_marks_served_from_cache__TC_CACHE_06():
    cached_with_drug_mention = json.dumps(
        {
            "meal_type": "trua",
            "suggestions": [
                {
                    "name": "Cơm gà luộc",
                    "dish_type": "com",
                    "image_query": "boiled chicken rice",
                    "tags": ["Ít muối", "Hợp với Losartan"],
                    "kcal_estimate": 500,
                    "cook_minutes": 30,
                    "benefits": [
                        {"text": "Ít muối, tốt cho huyết áp", "related_to": "condition:1"},
                        {"text": "Hỗ trợ khi uống Losartan", "related_to": "general"},
                    ],
                    "ingredients": [
                        {"name": "Gà", "amount": "120 g", "group": "chinh", "use_sparingly": False}
                    ],
                }
            ],
        },
        ensure_ascii=False,
    )
    cache = FakeCache(initial={(PATIENT_A, _make_input(), "meal-v2"): cached_with_drug_mention})
    sug = FakeSuggester()
    store = FakeStore()
    outcome, _, _, _ = _run_uc(suggester=sug, store=store, cache=cache)
    assert sug.calls == 0
    assert cache.sets == []
    assert store.rows[0][3] is True
    assert outcome.food == CHECK
    suggestion = outcome.result.suggestions[0]
    assert suggestion.name == "Cơm gà luộc"
    assert suggestion.tags == ("Ít muối",)
    assert [b.text for b in suggestion.benefits] == ["Ít muối, tốt cho huyết áp"]


def test_family_cache_hit_skips_llm_and_writes_no_db_rows__TC_CACHE_07():
    family = uuid4()
    cache = FakeCache(initial={(PATIENT_A, _make_input(), "meal-v2"): GOOD})
    sug = FakeSuggester()
    store = FakeStore()
    outcome, _, _, auth_calls = _run_uc(
        caller_id=family, patient_id=PATIENT_A, suggester=sug, store=store, cache=cache
    )
    assert len(auth_calls) == 1 and auth_calls[0]["caller_id"] == family
    assert sug.calls == 0
    assert store.rows == []
    assert outcome.suggestion_id == 0 and outcome.refreshes_remaining == 0


# --- TC-CACHE-08..16: Redis adapter keys, isolation, TTL, rediss, fail-open --------------------


def test_key_determinism_and_differentiation__TC_CACHE_08():
    cls = _redis_cache_cls()
    a1 = _make_input(preferences=("  Ít   cay ", "ít CAY"))
    a2 = _make_input(preferences=("ít cay",))
    b = _make_input(meal_type="toi")
    assert cls.build_key(PATIENT_A, a1, "meal-v2") == cls.build_key(PATIENT_A, a2, "meal-v2")
    assert cls.build_key(PATIENT_A, a1, "meal-v2") != cls.build_key(PATIENT_A, b, "meal-v2")
    assert cls.build_key(PATIENT_A, a1, "meal-v2") != cls.build_key(PATIENT_A, a1, "meal-v3")


def test_cross_patient_key_isolation_and_no_pii__TC_CACHE_09_TC_CACHE_10():
    cls = _redis_cache_cls()
    redis = InMemoryRedis()
    cache = cls(client=redis, ttl_seconds=3600)
    inp = _make_input()
    cache.set_slot(PATIENT_A, inp, "meal-v2", 2, GOOD)
    assert cache.get_slots(PATIENT_A, inp, "meal-v2", SLOTS) == [None, None, GOOD, None, None]
    assert cache.get_slots(PATIENT_B, inp, "meal-v2", SLOTS) == [None] * SLOTS
    for key in list(redis.kv) + list(redis.sets):
        assert str(PATIENT_A) not in key and str(PATIENT_B) not in key
        assert "Losartan" not in key and "Cozaar" not in key
    for raw_value, _ttl in redis.kv.values():
        assert str(PATIENT_A) not in raw_value and str(PATIENT_B) not in raw_value
        assert "Cozaar" not in raw_value and "Test User" not in raw_value and "@" not in raw_value


def test_get_meal_cache_respects_flag_and_redis_url__TC_CACHE_11_12():
    cls = _redis_cache_cls()
    assert hasattr(http, "get_meal_cache"), "http.get_meal_cache not implemented yet"
    for kwargs in (
        {"ai_meal_cache_enabled": False, "redis_url": "redis://127.0.0.1:6379/0"},
        {"ai_meal_cache_enabled": True, "redis_url": ""},
    ):
        with patch(
            "drugtime.modules.ai_meal.adapters.inbound.http.get_settings",
            return_value=Settings(_env_file=None, **kwargs),
        ):
            assert http.get_meal_cache() is None
    on = Settings(
        _env_file=None,
        ai_meal_cache_enabled=True,
        redis_url="rediss://default:pw@upstash.example:6379/0",
        ai_meal_cache_ttl_seconds=3600,
        ai_meal_cache_timeout_seconds=0.5,
    )
    with patch("drugtime.modules.ai_meal.adapters.inbound.http.get_settings", return_value=on):
        with patch("redis.Redis.from_url", return_value=MagicMock()):
            cache = http.get_meal_cache()
    assert isinstance(cache, cls)


@pytest.mark.parametrize(
    ("raw_ttl", "expected_ttl"),
    [(-10, 1), (0, 1), (3600, 3600), (200000, 200000), (604800, 604800), (900000, 604800)],
)
def test_ttl_clamped_to_7d_max__TC_CACHE_11(raw_ttl, expected_ttl):
    cls = _redis_cache_cls()
    redis = InMemoryRedis()
    cache = cls(client=redis, ttl_seconds=raw_ttl)
    cache.set_slot(PATIENT_A, _make_input(), "meal-v2", 0, GOOD)
    assert redis.set_calls[0][2] == expected_ttl


def test_rediss_url_options_and_no_credential_leak__TC_CACHE_12(caplog):
    cls = _redis_cache_cls()
    secret_url = "rediss://default:SUPER_SECRET_UPSTASH_PW@upstash.example:6379/0"
    with patch("redis.Redis.from_url") as from_url:
        client = MagicMock()
        client.mget.side_effect = RedisError(f"auth failed for {secret_url}")
        from_url.return_value = client
        cache = cls.from_url(secret_url, ttl_seconds=86400, timeout_seconds=0.5)
        caplog.set_level(logging.DEBUG)
        assert cache.get_slots(PATIENT_A, _make_input(), "meal-v2", SLOTS) == [None] * SLOTS
    from_url.assert_called_once()
    kwargs = from_url.call_args.kwargs
    assert kwargs["socket_timeout"] == 0.5
    assert kwargs["socket_connect_timeout"] == 0.5
    assert kwargs["retry_on_timeout"] is False
    assert kwargs["decode_responses"] is True
    assert "SUPER_SECRET_UPSTASH_PW" not in repr(cache)
    assert "SUPER_SECRET_UPSTASH_PW" not in caplog.text


def test_fail_open_on_redis_errors__TC_CACHE_13_14_15(caplog):
    cls = _redis_cache_cls()
    caplog.set_level(logging.WARNING)
    bad_redis = InMemoryRedis(fail_get=True, fail_set=True, fail_invalidate=True)
    cache = cls(client=bad_redis, ttl_seconds=3600)
    store = FakeStore()
    outcome, sug, _, _ = _run_uc(cache=cache, store=store)
    assert sug.calls == 1 and store.rows[0][3] is False
    assert outcome.result.suggestions[0].name == "Cơm gà luộc"
    cache.invalidate_patient(PATIENT_A)  # must swallow RedisError
    cache.invalidate_slot(PATIENT_A, _make_input(), "meal-v2", TODAY)  # must swallow RedisError
    assert "Losartan" not in caplog.text and "Tôm" not in caplog.text


def test_corrupt_cached_json_fails_open_to_llm__TC_CACHE_16():
    cache = FakeCache(initial={(PATIENT_A, _make_input(), "meal-v2"): "{corrupt"})
    sug = FakeSuggester()
    store = FakeStore()
    outcome, _, _, _ = _run_uc(suggester=sug, store=store, cache=cache)
    assert sug.calls == 1
    assert store.rows[0][3] is False
    assert len(cache.sets) == 1 and cache.sets[0][3] == GOOD
    assert outcome.result.suggestions[0].name == "Cơm gà luộc"


# --- TC-CACHE-17..18: Refresh bypass & post-commit invalidation --------------------------------


def test_refresh_clears_only_todays_slot_post_commit__TC_CACHE_17():
    cls = _redis_cache_cls()
    redis = InMemoryRedis()
    cache = cls(client=redis, ttl_seconds=3600)
    for i in range(SLOTS):
        cache.set_slot(PATIENT_A, _make_input(), "meal-v2", i, GOOD)
    today = slot_for_day(datetime.now(UTC), SLOTS)  # HTTP dùng đồng hồ thật

    app = create_app()
    app.dependency_overrides[get_uow] = lambda: object()
    app.dependency_overrides[identity.current_user] = lambda: identity.CurrentUser(
        id=PATIENT_A, is_admin=False
    )
    sug = FakeSuggester(
        raw=json.dumps(
            {
                "meal_type": "trua",
                "suggestions": [
                    {
                        "name": "Bún bò Huế",
                        "dish_type": "mon_nuoc",
                        "image_query": "beef noodle",
                        "tags": [],
                        "kcal_estimate": 520,
                        "cook_minutes": 40,
                        "benefits": [{"text": "Đủ năng lượng", "related_to": "general"}],
                        "ingredients": [
                            {
                                "name": "Bún",
                                "amount": "150 g",
                                "group": "chinh",
                                "use_sparingly": False,
                            }
                        ],
                    }
                ],
            },
            ensure_ascii=False,
        )
    )
    app.dependency_overrides[http.get_meal_suggester] = lambda: sug
    app.dependency_overrides[http.get_meal_images] = lambda: None
    app.dependency_overrides[http.get_meal_cache] = lambda: cache
    store = FakeStore(previous={(3050, PATIENT_A): PREVIOUS}, used=0)

    @contextmanager
    def _uow():
        yield MagicMock()

    with (
        patch("drugtime.modules.ai_meal.adapters.inbound.http.unit_of_work", _uow),
        patch("drugtime.modules.ai_meal.adapters.inbound.http.InteractionFoodCheck") as food,
        patch("drugtime.modules.ai_meal.adapters.inbound.http.MedicationConditions") as cond,
        patch(
            "drugtime.modules.ai_meal.adapters.inbound.http.SqlMealSuggestions",
            return_value=store,
        ),
        patch.object(uc.access, "authorize"),
    ):
        food.return_value.read.return_value = CHECK
        cond.return_value.names.return_value = ["Tăng huyết áp"]
        client = TestClient(app)
        r = client.post(
            f"/patients/{PATIENT_A}/meal-suggestions",
            json={**BODY, "previous_suggestion_id": 3050},
        )

    assert r.status_code == 200, r.text
    assert sug.calls == 1
    assert store.rows[0][3] is False
    left = cache.get_slots(PATIENT_A, _make_input(), "meal-v2", SLOTS)
    assert left[today] is None
    assert all(raw == GOOD for i, raw in enumerate(left) if i != today)


def test_refresh_rejected_429_does_not_invalidate_cache__TC_CACHE_18():
    cache = FakeCache(initial={(PATIENT_A, _make_input(), "meal-v2"): GOOD})
    store = FakeStore(previous={(3050, PATIENT_A): PREVIOUS}, used=2)
    with pytest.raises(RefreshLimitReached):
        _run_uc(request=_request(previous_suggestion_id=3050), store=store, cache=cache)
    assert cache.invalidated == [] and cache.slot_invalidations == []
    assert cache.get(PATIENT_A, _make_input(), "meal-v2") == GOOD


def test_refresh_rejected_422_does_not_invalidate_cache__TC_CACHE_18():
    cache = FakeCache(initial={(PATIENT_A, _make_input(), "meal-v2"): GOOD})
    with pytest.raises(PreviousSuggestionNotFound):
        _run_uc(request=_request(previous_suggestion_id=9999), store=FakeStore(), cache=cache)
    assert cache.invalidated == [] and cache.slot_invalidations == []


def test_refresh_commit_failure_does_not_invalidate_cache__TC_CACHE_18():
    from sqlalchemy.exc import OperationalError

    assert hasattr(http, "get_meal_cache"), "http.get_meal_cache not implemented yet"
    cache = FakeCache(initial={(PATIENT_A, _make_input(), "meal-v2"): GOOD})
    app = create_app()
    app.dependency_overrides[get_uow] = lambda: object()
    app.dependency_overrides[identity.current_user] = lambda: identity.CurrentUser(
        id=PATIENT_A, is_admin=False
    )
    app.dependency_overrides[http.get_meal_suggester] = lambda: FakeSuggester(
        raw=json.dumps(
            {
                "meal_type": "trua",
                "suggestions": [
                    {
                        "name": "Bún bò Huế",
                        "dish_type": "mon_nuoc",
                        "image_query": "beef noodle",
                        "tags": [],
                        "kcal_estimate": 520,
                        "cook_minutes": 40,
                        "benefits": [{"text": "Đủ năng lượng", "related_to": "general"}],
                        "ingredients": [
                            {
                                "name": "Bún",
                                "amount": "150 g",
                                "group": "chinh",
                                "use_sparingly": False,
                            }
                        ],
                    }
                ],
            },
            ensure_ascii=False,
        )
    )
    app.dependency_overrides[http.get_meal_images] = lambda: None
    app.dependency_overrides[http.get_meal_cache] = lambda: cache
    store = FakeStore(previous={(3050, PATIENT_A): PREVIOUS}, used=0)

    @contextmanager
    def _failing_commit_uow():
        yield MagicMock()
        raise OperationalError("COMMIT", {}, Exception("commit failed"))

    with (
        patch("drugtime.modules.ai_meal.adapters.inbound.http.unit_of_work", _failing_commit_uow),
        patch("drugtime.modules.ai_meal.adapters.inbound.http.InteractionFoodCheck") as food,
        patch("drugtime.modules.ai_meal.adapters.inbound.http.MedicationConditions") as cond,
        patch(
            "drugtime.modules.ai_meal.adapters.inbound.http.SqlMealSuggestions",
            return_value=store,
        ),
        patch.object(uc.access, "authorize"),
    ):
        food.return_value.read.return_value = CHECK
        cond.return_value.names.return_value = ["Tăng huyết áp"]
        r = TestClient(app, raise_server_exceptions=False).post(
            f"/patients/{PATIENT_A}/meal-suggestions",
            json={**BODY, "previous_suggestion_id": 3050},
        )
    assert (r.status_code, r.json()) == (503, {"detail": "service_unavailable"})
    assert cache.invalidated == [] and cache.slot_invalidations == []


# --- TC-CACHE-19..23: Post-commit hooks, SQL flag, Settings ------------------------------------


def test_settings_cache_defaults__TC_CACHE_11():
    s = Settings(_env_file=None)
    assert s.ai_meal_cache_enabled is True
    assert s.ai_meal_cache_ttl_seconds == 604800
    assert s.ai_meal_cache_slots == 5
    assert s.ai_meal_cache_timeout_seconds == 0.5


def test_sql_store_records_served_from_cache_flag__TC_CACHE_04_06():
    for flag in (False, True):
        uow = MagicMock()
        uow.connection.execute.return_value.one.return_value = MagicMock(id=1, created_at=T0)
        SqlMealSuggestions().insert(uow, PATIENT_A, {"meal_type": "trua"}, served_from_cache=flag)
        sql, params = uow.connection.execute.call_args.args
        assert "served_from_cache" in str(sql)
        assert params["cached"] is flag


def test_uow_after_commit_runs_only_on_commit__TC_CACHE_19():
    from drugtime.shared import db

    events = []
    fake_conn = MagicMock()

    @contextmanager
    def _begin():
        yield fake_conn
        events.append("committed")

    fake_engine = MagicMock()
    fake_engine.begin.side_effect = _begin
    with patch.object(db, "get_engine", return_value=fake_engine):
        with db.unit_of_work() as uow:
            assert isinstance(uow, SqlUnitOfWork)
            uow.after_commit(lambda: events.append("after_commit"))
            assert events == []
        assert events == ["committed", "after_commit"]

        events.clear()
        with pytest.raises(RuntimeError):
            with db.unit_of_work() as uow:
                uow.after_commit(lambda: events.append("should_not_run"))
                raise RuntimeError("boom")
        assert events == []


def test_medication_and_consent_post_commit_invalidation_hooks__TC_CACHE_20_21_22():
    from decimal import Decimal

    from drugtime.modules.consent.domain.consent import ConsentState
    from drugtime.modules.consent.domain.purpose import Purpose
    from drugtime.modules.medication.domain.user_medication import (
        DosingMode,
        MedicationInfo,
        UserMedicationRecord,
        UserMedicationView,
    )
    from drugtime.shared import db

    changed = []
    withdrawn = []
    fake_med_view = UserMedicationView(
        record=UserMedicationRecord(
            id=1,
            user_id=PATIENT_A,
            medication_id=10,
            dosing_mode=DosingMode.AS_NEEDED,
            quantity_per_dose=Decimal("1"),
            doses_per_day=0,
            intake_timing=None,
            stock_quantity=None,
            has_interaction_data=True,
            ended_at=None,
            schedules=(),
        ),
        medication=MedicationInfo(
            id=10,
            name="Panadol",
            strength_text="500mg",
            dosage_form=None,
            has_active_ingredients=True,
        ),
    )

    @contextmanager
    def _begin():
        yield MagicMock()

    fake_engine = MagicMock()
    fake_engine.begin.side_effect = _begin

    medication_api.configure(recorded_doses=MagicMock(), on_health_change=changed.append)
    consent_api.configure(
        on_consent_withdrawn=lambda uid, purpose: withdrawn.append((uid, purpose))
    )
    try:
        app = create_app()
        # Re-apply test spies after create_app() wires ai_meal callbacks
        medication_api.configure(recorded_doses=MagicMock(), on_health_change=changed.append)
        consent_api.configure(
            on_consent_withdrawn=lambda uid, purpose: withdrawn.append((uid, purpose))
        )
        app.dependency_overrides[identity.current_user] = lambda: identity.CurrentUser(
            id=PATIENT_A, is_admin=False
        )
        client = TestClient(app)

        with patch.object(db, "get_engine", return_value=fake_engine):
            with patch(
                "drugtime.modules.medication.adapters.inbound.http.create_medication",
                return_value=(fake_med_view, True),
            ):
                r_post = client.post(
                    "/medications",
                    json={
                        "client_uuid": str(uuid4()),
                        "medication_id": 10,
                        "quantity_per_dose": 1,
                        "dosing_mode": "as_needed",
                    },
                )
            assert r_post.status_code == 201
            with patch(
                "drugtime.modules.medication.adapters.inbound.http.update_medication",
                return_value=fake_med_view,
            ):
                r_patch = client.patch("/medications/1", json={"stopped": True})
            assert r_patch.status_code == 200
            with patch("drugtime.modules.medication.adapters.inbound.http.delete_medication"):
                r_del = client.delete("/medications/1")
            assert r_del.status_code == 204
            with patch(
                "drugtime.modules.consent.adapters.inbound.http.withdraw_consent",
                return_value=ConsentState(Purpose.AI_MEAL, None),
            ):
                r_wd = client.post("/consents/ai_meal/withdraw")
            assert r_wd.status_code == 200

        assert changed == [PATIENT_A, PATIENT_A, PATIENT_A]
        assert withdrawn == [(PATIENT_A, "ai_meal")]

        # Idempotent replay (created=False), invalid consent (terms 422), and rollback must not
        # trigger invalidation callbacks.
        changed.clear()
        withdrawn.clear()
        with patch.object(db, "get_engine", return_value=fake_engine):
            with patch(
                "drugtime.modules.medication.adapters.inbound.http.create_medication",
                return_value=(fake_med_view, False),
            ):
                r_replay = client.post(
                    "/medications",
                    json={
                        "client_uuid": str(uuid4()),
                        "medication_id": 10,
                        "quantity_per_dose": 1,
                        "dosing_mode": "as_needed",
                    },
                )
            assert r_replay.status_code == 200
            assert client.post("/consents/terms/withdraw").status_code == 422
            with patch(
                "drugtime.modules.consent.adapters.inbound.http.withdraw_consent",
                return_value=ConsentState(Purpose.FAMILY_SHARING, None),
            ):
                assert client.post("/consents/family_sharing/withdraw").status_code == 200
        assert changed == []
        assert withdrawn == [(PATIENT_A, "family_sharing")]

        # Rollback on DB failure must not invoke post_commit callbacks
        withdrawn.clear()

        @contextmanager
        def _failing_begin():
            yield MagicMock()
            raise RuntimeError("commit rollback")

        bad_engine = MagicMock()
        bad_engine.begin.side_effect = _failing_begin
        with patch.object(db, "get_engine", return_value=bad_engine):
            with patch(
                "drugtime.modules.consent.adapters.inbound.http.withdraw_consent",
                return_value=ConsentState(Purpose.AI_MEAL, None),
            ):
                with pytest.raises(RuntimeError):
                    TestClient(app).post("/consents/ai_meal/withdraw")
        assert withdrawn == []

        # Profile, conditions, and health-setup routes invoke on_health_change post-commit only
        from drugtime.modules.medication.domain.health_setup import HealthSetup, SetupStep
        from drugtime.modules.medication.domain.user_condition import UserConditionView
        from drugtime.shared.errors import Conflict

        changed.clear()
        cond_view = UserConditionView(1, 5, "Tăng huyết áp", None, None, "chronic_disease")
        setup_snap = HealthSetup(
            "rev-2",
            SetupStep("none_known"),
            SetupStep("none_known"),
            SetupStep("none_known"),
        )

        @contextmanager
        def _ok_uow():
            yield MagicMock()

        with (
            patch(
                "drugtime.modules.medication.adapters.inbound.profile_http.unit_of_work",
                _ok_uow,
            ),
            patch(
                "drugtime.modules.medication.adapters.inbound.health_setup_http.unit_of_work",
                _ok_uow,
            ),
            patch(
                "drugtime.modules.medication.adapters.inbound.profile_http.update_profile",
                return_value=(None, False),
            ),
            patch(
                "drugtime.modules.medication.adapters.inbound.profile_http.create_condition",
                return_value=cond_view,
            ),
            patch(
                "drugtime.modules.medication.adapters.inbound.profile_http.update_condition",
                return_value=cond_view,
            ),
            patch(
                "drugtime.modules.medication.adapters.inbound.profile_http.delete_condition",
            ),
            patch(
                "drugtime.modules.medication.adapters.inbound.health_setup_http._authorize",
            ),
            patch(
                "drugtime.modules.medication.adapters.inbound.health_setup_http.save_setup",
                return_value=setup_snap,
            ),
        ):
            assert (
                client.put(
                    "/profile",
                    json={
                        "full_name": "Nguyen Van A",
                        "date_of_birth": "1970-01-01",
                        "gender": "nam",
                    },
                ).status_code
                == 204
            )
            assert client.post("/profile/conditions", json={"condition_id": 5}).status_code == 201
            assert client.patch("/profile/conditions/1", json={"stage": "2"}).status_code == 200
            assert client.delete("/profile/conditions/1").status_code == 204
            assert (
                client.put(
                    "/profile/health-setup",
                    json={"revision": "rev-1", "allergies": {"status": "none_known"}},
                ).status_code
                == 200
            )
        assert changed == [PATIENT_A] * 5

        changed.clear()
        with (
            patch(
                "drugtime.modules.medication.adapters.inbound.health_setup_http.unit_of_work",
                _ok_uow,
            ),
            patch(
                "drugtime.modules.medication.adapters.inbound.health_setup_http._authorize",
            ),
            patch(
                "drugtime.modules.medication.adapters.inbound.health_setup_http.save_setup",
                side_effect=Conflict("health_setup_revision_conflict"),
            ),
        ):
            r_409 = client.put(
                "/profile/health-setup",
                json={"revision": "stale", "allergies": {"status": "none_known"}},
            )
            assert r_409.status_code == 409
        assert changed == []

        # Verify ai_meal_api.on_consent_withdrawn filters purposes
        with patch.object(ai_meal_api, "invalidate_patient_cache") as inv:
            ai_meal_api.on_consent_withdrawn(PATIENT_A, "health_data")
            inv.assert_not_called()
            ai_meal_api.on_consent_withdrawn(PATIENT_A, "ai_meal")
            ai_meal_api.on_consent_withdrawn(PATIENT_A, "family_sharing")
            assert inv.call_count == 2
    finally:
        medication_api.configure(recorded_doses=MagicMock(), on_health_change=None)
        consent_api.configure(on_consent_withdrawn=None)


def test_erasure_invalidates_patient_cache__TC_CACHE_23():
    uow = MagicMock()
    with patch.object(ai_meal_api, "invalidate_patient_cache") as inv:
        ai_meal_api.eraser.erase_user(uow, PATIENT_A)
    inv.assert_called_once_with(PATIENT_A)


# --- Luồng xoay vòng trong use case (P4) ---------------------------------------------------------

PATIENT = uuid4()  # bệnh nhân riêng cho nhóm test xoay vòng (5.09)
VERSION = "meal-v2"


def _meal(name, ingredient="Gà"):
    return {
        "name": name,
        "dish_type": "com",
        "image_query": "dish",
        "tags": [],
        "kcal_estimate": 500,
        "cook_minutes": 30,
        "benefits": [{"text": "Bổ sung đạm", "related_to": "general"}],
        "ingredients": [
            {"name": ingredient, "amount": "100 g", "group": "chinh", "use_sparingly": False}
        ],
    }


def _raw(*meals):
    return json.dumps({"meal_type": "trua", "suggestions": list(meals)}, ensure_ascii=False)


class RecordingSuggester(FakeSuggester):
    def __init__(self, raws):
        super().__init__()
        self.raws = list(raws)
        self.prompts = []

    def suggest(self, prompt):
        self.calls += 1
        self.prompts.append(prompt)
        return self.raws[min(self.calls - 1, len(self.raws) - 1)]


def _run(*, now, cache, suggester, caller=PATIENT, request=None, store=None):
    store = store or FakeStore()
    with patch.object(uc.access, "authorize"):
        outcome = uc.suggest_meals(
            object(),
            caller_id=caller,
            caller_is_admin=False,
            patient_id=PATIENT,
            request=request or _request(),
            suggester=suggester,
            food=FakeFood(),
            conditions=FakeConditions(),
            store=store,
            cache=cache,
            refresh_limit=2,
            now=lambda: now,
            cache_slots=SLOTS,
        )
    return outcome, store


def test_five_days_fill_then_reuse__AC2():
    cache = FakeCache()
    sug = RecordingSuggester([_raw(_meal(f"Món {i}")) for i in range(SLOTS)])
    names = []
    for day in range(SLOTS):
        outcome, store = _run(now=T0 + timedelta(days=day), cache=cache, suggester=sug)
        names.append(outcome.result.suggestions[0].name)
        assert store.rows[0][3] is False
    assert sug.calls == SLOTS and len(set(names)) == SLOTS
    assert sorted(s[4] for s in cache.sets) == list(range(SLOTS))
    # Ngày thứ 6 quay lại ô của ngày đầu: hit, không gọi LLM.
    outcome, store = _run(now=T0 + timedelta(days=SLOTS), cache=cache, suggester=sug)
    assert sug.calls == SLOTS
    assert outcome.result.suggestions[0].name == names[0]
    assert store.rows[0][3] is True


def test_same_day_hit_skips_llm__AC1():
    cache = FakeCache()
    sug = RecordingSuggester([GOOD])
    _run(now=T0, cache=cache, suggester=sug)
    outcome, store = _run(now=T0 + timedelta(hours=5), cache=cache, suggester=sug)
    assert sug.calls == 1 and store.rows[0][3] is True
    assert cache.sets[0][4] == TODAY


def test_fill_passes_other_slot_dishes_as_avoid__AC4():
    other = (TODAY + 1) % SLOTS
    cache = FakeCache(initial={(PATIENT, _make_input(), VERSION, other): _raw(_meal("Bún cá"))})
    sug = RecordingSuggester([_raw(_meal("Bún cá"), _meal("Phở gà"))])
    outcome, _ = _run(now=T0, cache=cache, suggester=sug)
    assert "mon_da_goi_y" in sug.prompts[0].user and "Bún cá" in sug.prompts[0].user
    assert [d.name for d in outcome.result.suggestions] == ["Phở gà"]
    assert cache.sets[0][4] == TODAY


def test_fill_keeps_repeats_when_llm_only_repeats_other_slots__AC4_M1():
    # Review M1: LLM chỉ trả món trùng ô khác → không báo 502, nhận món lặp và vẫn ghi ô.
    other = (TODAY + 1) % SLOTS
    cache = FakeCache(initial={(PATIENT, _make_input(), VERSION, other): _raw(_meal("Bún cá"))})
    raw = _raw(_meal("Bún cá"))
    sug = RecordingSuggester([raw])
    outcome, store = _run(now=T0, cache=cache, suggester=sug)
    assert sug.calls == 1 and store.rows[0][3] is False
    assert [d.name for d in outcome.result.suggestions] == ["Bún cá"]
    assert cache.sets == [(PATIENT, _make_input(), VERSION, raw, TODAY)]


def test_fill_still_rejects_invalid_output_with_other_slots__AC4_M1():
    other = (TODAY + 1) % SLOTS
    cache = FakeCache(initial={(PATIENT, _make_input(), VERSION, other): _raw(_meal("Bún cá"))})
    with pytest.raises(LlmInvalidOutput):
        _run(now=T0, cache=cache, suggester=RecordingSuggester(["not json"]))
    assert cache.sets == []


def test_hit_refilters_blocked_food_and_allergy__AC7():
    cached = _raw(_meal("Cơm gà"), _meal("Gỏi tôm", "Tôm"), _meal("Sinh tố chuối", "Chuối"))
    cache = FakeCache(initial={(PATIENT, _make_input(), VERSION): cached})
    sug = RecordingSuggester([GOOD])
    outcome, store = _run(now=T0, cache=cache, suggester=sug)
    assert sug.calls == 0 and store.rows[0][3] is True
    assert [d.name for d in outcome.result.suggestions] == ["Cơm gà"]
    assert outcome.food == CHECK


def test_stale_slot_all_filtered_refills_and_overwrites__AC7(caplog):
    caplog.set_level(logging.INFO, logger="drugtime.modules.ai_meal")
    cache = FakeCache(initial={(PATIENT, _make_input(), VERSION): _raw(_meal("Gỏi tôm", "Tôm"))})
    sug = RecordingSuggester([GOOD])
    outcome, store = _run(now=T0, cache=cache, suggester=sug)
    assert sug.calls == 1 and store.rows[0][3] is False
    assert cache.get(PATIENT, _make_input(), VERSION) == GOOD
    assert "ai_meal cache result=stale" in caplog.text


@pytest.mark.parametrize("state", ["fill", "hit", "stale"])
def test_cache_log_one_line_without_identity__AC13(caplog, state):
    caplog.set_level(logging.INFO, logger="drugtime.modules.ai_meal")
    initial = {
        "fill": {},
        "hit": {(PATIENT, _make_input(), VERSION): GOOD},
        "stale": {(PATIENT, _make_input(), VERSION): "{broken"},
    }[state]
    _run(now=T0, cache=FakeCache(initial=initial), suggester=RecordingSuggester([GOOD]))
    lines = [r.getMessage() for r in caplog.records if "ai_meal cache result=" in r.getMessage()]
    assert lines == [f"ai_meal cache result={state}"]
    assert str(PATIENT) not in caplog.text and "Losartan" not in caplog.text
    assert "Tôm" not in caplog.text


def test_refresh_marks_only_todays_slot__AC9():
    cache = FakeCache(initial={(PATIENT, _make_input(), VERSION): GOOD})
    store = FakeStore(previous={(3050, PATIENT): PREVIOUS})
    outcome, _ = _run(
        now=T0,
        cache=cache,
        suggester=RecordingSuggester([GOOD]),
        request=_request(previous_suggestion_id=3050),
        store=store,
    )
    assert cache.gets == [] and cache.sets == []
    assert outcome.clear_slot is not None
    assert (outcome.clear_slot.slot, outcome.clear_slot.prompt_version) == (TODAY, VERSION)
    assert outcome.clear_slot.data == _make_input()


def test_family_uses_patient_slot_for_day__AC14():
    cache = FakeCache(initial={(PATIENT, _make_input(), VERSION): GOOD})
    sug = RecordingSuggester([GOOD])
    outcome, store = _run(now=T0, cache=cache, suggester=sug, caller=uuid4())
    assert sug.calls == 0 and store.rows == [] and outcome.suggestion_id == 0
    assert cache.gets[0][0] == PATIENT


def test_cache_none_behaves_as_before():
    sug = RecordingSuggester([GOOD])
    outcome, store = _run(now=T0, cache=None, suggester=sug)
    assert sug.calls == 1 and store.rows[0][3] is False
    assert "mon_da_goi_y" not in sug.prompts[0].user


# --- Adapter Redis nhiều ô (P3) ----------------------------------------------------------------


def test_invalidate_patient_clears_all_slots__AC8():
    redis = InMemoryRedis()
    cache = _redis_cache_cls()(client=redis, ttl_seconds=3600)
    for i in range(SLOTS):
        cache.set_slot(PATIENT, _make_input(), VERSION, i, GOOD)
    cache.set_slot(PATIENT, _make_input(meal_type="toi"), VERSION, 0, GOOD)
    cache.invalidate_patient(PATIENT)
    assert redis.kv == {} and redis.sets == {}


def test_invalidate_slot_clears_one_slot__AC9():
    redis = InMemoryRedis()
    cache = _redis_cache_cls()(client=redis, ttl_seconds=3600)
    for i in range(SLOTS):
        cache.set_slot(PATIENT, _make_input(), VERSION, i, GOOD)
    cache.invalidate_slot(PATIENT, _make_input(), VERSION, 3)
    left = cache.get_slots(PATIENT, _make_input(), VERSION, SLOTS)
    assert left == [GOOD, GOOD, GOOD, None, GOOD]


def test_slot_keys_are_versioned_and_hashed__AC3():
    cls = _redis_cache_cls()
    key = cls.slot_key(PATIENT, _make_input(), VERSION, 4)
    assert key.startswith("ai_meal:v2:") and key.endswith(":s4")
    assert str(PATIENT) not in key and "Losartan" not in key
    assert cls.slot_key(PATIENT, _make_input(), VERSION, 4) != cls.slot_key(
        uuid4(), _make_input(), VERSION, 4
    )


def test_redis_errors_fail_open_for_slot_ops__AC11(caplog):
    caplog.set_level(logging.WARNING)
    redis = InMemoryRedis(fail_get=True, fail_set=True, fail_invalidate=True)
    cache = _redis_cache_cls()(client=redis, ttl_seconds=3600)
    assert cache.get_slots(PATIENT, _make_input(), VERSION, SLOTS) == [None] * SLOTS
    cache.set_slot(PATIENT, _make_input(), VERSION, 0, GOOD)
    cache.invalidate_slot(PATIENT, _make_input(), VERSION, 0)
    msgs = [r.getMessage() for r in caplog.records]
    assert msgs == [
        "ai_meal cache_get_failed error=RedisError",
        "ai_meal cache_set_failed error=RedisError",
        "ai_meal cache_invalidate_failed error=RedisError",
    ]
