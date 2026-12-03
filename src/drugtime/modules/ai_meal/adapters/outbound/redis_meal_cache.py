"""Redis (Upstash) cache-aside adapter for AI meal suggestions (tasks 6.01, 6.02, 5.09, CD10).

- Keys are scoped per patient via SHA-256 patient hash + canonical input hash + prompt version.
- Task 5.09: each key has several slots (one meal set per slot, rotated by VN day); a request
  reads every slot with one MGET and writes at most one slot.
- Zero PII or raw UUIDs in Redis keys or log messages.
- Fail-open: any Redis error logs only the exception type and degrades cleanly without failing API.
"""

import hashlib
import json
import logging
from typing import Any
from uuid import UUID

from redis import Redis

from drugtime.modules.ai_meal.domain.model import MealSuggestionInput
from drugtime.modules.ai_meal.domain.text_match import normalize

_log = logging.getLogger(__name__)

MIN_TTL_SECONDS = 1
MAX_TTL_SECONDS = 604800  # 7 ngày (task 5.09, thay giới hạn 24 giờ của QD-41)


def clamp_ttl(ttl_seconds: int) -> int:
    """Bound cache TTL to [1, 604800] seconds (7 days, task 5.09)."""
    return min(MAX_TTL_SECONDS, max(MIN_TTL_SECONDS, int(ttl_seconds)))


class RedisMealCache:
    """Cache-aside wrapper around a Redis/Upstash client (`redis://` or `rediss://`)."""

    def __init__(self, *, client: Any, ttl_seconds: int = MAX_TTL_SECONDS) -> None:
        self._client = client
        self._ttl = clamp_ttl(ttl_seconds)

    def __repr__(self) -> str:
        return f"RedisMealCache(ttl_seconds={self._ttl})"

    @classmethod
    def from_url(
        cls,
        redis_url: str,
        *,
        ttl_seconds: int = MAX_TTL_SECONDS,
        timeout_seconds: float = 0.5,
    ) -> "RedisMealCache":
        client = Redis.from_url(
            redis_url,
            socket_timeout=timeout_seconds,
            socket_connect_timeout=timeout_seconds,
            retry_on_timeout=False,
            decode_responses=True,
        )
        return cls(client=client, ttl_seconds=ttl_seconds)

    @staticmethod
    def _patient_hash(patient_id: UUID) -> str:
        return hashlib.sha256(str(patient_id).encode("utf-8")).hexdigest()[:32]

    @staticmethod
    def _input_hash(data: MealSuggestionInput, prompt_version: str) -> str:
        canonical = json.dumps(
            {
                "prompt_version": prompt_version,
                "meal_type": data.meal_type.value,
                "active_ingredients": [normalize(x) for x in data.active_ingredients],
                "conditions": [normalize(x) for x in data.conditions],
                "avoid_foods": [normalize(x) for x in data.avoid_foods],
                "allergies": [normalize(x) for x in data.allergies],
                "restrictions": [normalize(x) for x in data.restrictions],
                "preferences": [normalize(x) for x in data.preferences],
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @classmethod
    def build_key(
        cls, patient_id: UUID, data: MealSuggestionInput, prompt_version: str
    ) -> str:
        return f"ai_meal:v2:{cls._patient_hash(patient_id)}:{cls._input_hash(data, prompt_version)}"

    @classmethod
    def slot_key(
        cls, patient_id: UUID, data: MealSuggestionInput, prompt_version: str, slot: int
    ) -> str:
        return f"{cls.build_key(patient_id, data, prompt_version)}:s{slot}"

    @classmethod
    def _index_key(cls, patient_id: UUID) -> str:
        return f"ai_meal:idx:v1:{cls._patient_hash(patient_id)}"

    def get_slots(
        self, patient_id: UUID, data: MealSuggestionInput, prompt_version: str, count: int
    ) -> list[str | None]:
        keys = [self.slot_key(patient_id, data, prompt_version, i) for i in range(count)]
        try:
            values = self._client.mget(keys)
        except Exception as exc:  # noqa: BLE001 — fail-open; never log URL or health data
            _log.warning("ai_meal cache_get_failed error=%s", type(exc).__name__)
            return [None] * count
        values = list(values or [])[:count]
        values += [None] * (count - len(values))
        return [v if isinstance(v, str) else None for v in values]

    def set_slot(
        self,
        patient_id: UUID,
        data: MealSuggestionInput,
        prompt_version: str,
        slot: int,
        raw_output: str,
    ) -> None:
        key = self.slot_key(patient_id, data, prompt_version, slot)
        idx = self._index_key(patient_id)
        try:
            pipe = self._client.pipeline()
            pipe.set(key, raw_output, ex=self._ttl)
            pipe.sadd(idx, key)
            pipe.expire(idx, self._ttl)
            pipe.execute()
        except Exception as exc:  # noqa: BLE001 — fail-open; never log URL or health data
            _log.warning("ai_meal cache_set_failed error=%s", type(exc).__name__)

    def invalidate_slot(
        self, patient_id: UUID, data: MealSuggestionInput, prompt_version: str, slot: int
    ) -> None:
        try:
            self._client.delete(self.slot_key(patient_id, data, prompt_version, slot))
        except Exception as exc:  # noqa: BLE001 — fail-open; never log URL or health data
            _log.warning("ai_meal cache_invalidate_failed error=%s", type(exc).__name__)

    def invalidate_patient(self, patient_id: UUID) -> None:
        idx = self._index_key(patient_id)
        try:
            members = list(self._client.smembers(idx) or ())
            targets = [*members, idx] if members else [idx]
            self._client.delete(*targets)
        except Exception as exc:  # noqa: BLE001 — fail-open; never log URL or health data
            _log.warning("ai_meal cache_invalidate_failed error=%s", type(exc).__name__)
