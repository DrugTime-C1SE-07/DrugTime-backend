"""Readiness `/health/ready` (task 5.09, AC12): Redis lỗi không làm readiness thất bại."""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from drugtime.main import create_app
from drugtime.modules.health.application.check import is_ready, readiness

NOW = datetime(2026, 12, 3, 10, 0, tzinfo=UTC)
MAX_AGE = timedelta(seconds=120)


class Probes:
    def __init__(self, db=True, redis=True, heartbeat=NOW):
        self.db, self.redis, self.heartbeat = db, redis, heartbeat

    def database_ok(self):
        return self.db

    def redis_ok(self):
        return self.redis

    def last_heartbeat(self):
        return self.heartbeat


@pytest.mark.parametrize(
    ("probes", "ready"),
    [
        (Probes(), True),
        (Probes(redis=False), True),
        (Probes(db=False), False),
        (Probes(heartbeat=NOW - timedelta(hours=1)), False),
        (Probes(heartbeat=None), False),
    ],
)
def test_is_ready_ignores_redis__AC12(probes, ready):
    result = readiness(probes, NOW, MAX_AGE)
    assert is_ready(result) is ready
    assert result["redis"] is probes.redis


def _get_ready(probes):
    with (
        patch("drugtime.modules.health.adapters.inbound.http.LiveProbes", return_value=probes),
        patch("drugtime.modules.health.adapters.inbound.http.now", return_value=NOW),
    ):
        return TestClient(create_app()).get("/health/ready")


def test_ready_200_when_only_redis_down__AC12():
    r = _get_ready(Probes(redis=False))
    assert r.status_code == 200
    assert r.json() == {"database": True, "redis": False, "worker_heartbeat": True}


def test_ready_503_when_db_down__AC12():
    r = _get_ready(Probes(db=False))
    assert r.status_code == 503 and r.json()["database"] is False


def test_ready_503_when_heartbeat_stale__AC12():
    r = _get_ready(Probes(heartbeat=NOW - timedelta(hours=1)))
    assert r.status_code == 503 and r.json()["worker_heartbeat"] is False
