"""Log cấu hình hiệu lực khi khởi động và bí mật trong Settings.

Task 5.11 (AC9, AC22); adhoc-20261120-pixabay-meal-images (AC4, AC9): key Pixabay thay Pexels.
"""

import logging

from drugtime.main import create_app
from drugtime.modules.ai_meal import api as ai_meal
from drugtime.shared.config import Settings

LLM_KEY = "sk-ant-FAKE-llm-key"
PIXABAY_KEY = "FAKE-pixabay-key"


def _settings(**kw):
    return Settings(_env_file=None, llm_api_key=LLM_KEY, pixabay_api_key=PIXABAY_KEY, **kw)


def test_empty_url_logged_as_default_without_keys__AC22(caplog):
    caplog.set_level(logging.INFO, logger="drugtime.modules.ai_meal")
    ai_meal.log_effective_config(_settings(llm_api_url="", llm_model="claude-haiku-5-5",
                                           llm_timeout_seconds=20))
    (record,) = [r for r in caplog.records if "ai_meal config" in r.getMessage()]
    msg = record.getMessage()
    assert "llm_base_url=mặc định" in msg
    assert "llm_model=claude-haiku-5-5" in msg and "llm_timeout=20" in msg
    assert "refresh_daily_limit=2" in msg and "image_enabled=False" in msg
    assert LLM_KEY not in caplog.text and PIXABAY_KEY not in caplog.text


def test_explicit_url_logged__AC22(caplog):
    caplog.set_level(logging.INFO, logger="drugtime.modules.ai_meal")
    ai_meal.log_effective_config(_settings(llm_api_url="https://proxy.example/v1"))
    assert "llm_base_url=https://proxy.example/v1" in caplog.text


def test_create_app_logs_config_once__AC22(caplog):
    caplog.set_level(logging.INFO, logger="drugtime.modules.ai_meal")
    create_app()
    assert caplog.text.count("ai_meal config") == 1


def test_settings_repr_hides_secrets__AC9():
    text = repr(_settings()) + str(_settings().model_dump())
    assert LLM_KEY not in text and PIXABAY_KEY not in text


def test_pexels_settings_removed_and_stale_env_ignored__AC9(monkeypatch):
    monkeypatch.setenv("PEXELS_API_KEY", "FAKE-stale-pexels-key")
    s = Settings(_env_file=None)
    assert not hasattr(s, "pexels_api_key") and not hasattr(s, "pexels_timeout_seconds")
    assert s.pixabay_timeout_seconds == 10.0
    assert s.pixabay_api_key.get_secret_value() == ""


def test_cache_config_logged_without_redis_url_secret__TC_CACHE_24(caplog):
    secret_url = "rediss://default:SUPER_SECRET_UPSTASH_PW@upstash.example:6379/0"
    caplog.set_level(logging.INFO, logger="drugtime.modules.ai_meal")
    s = _settings(
        redis_url=secret_url,
        ai_meal_cache_enabled=True,
        ai_meal_cache_ttl_seconds=3600,
        ai_meal_cache_timeout_seconds=0.5,
    )
    ai_meal.log_effective_config(s)
    (record,) = [r for r in caplog.records if "ai_meal config" in r.getMessage()]
    msg = record.getMessage()
    assert "cache_enabled=True" in msg
    assert "cache_ttl_seconds=3600" in msg
    assert "cache_timeout_seconds=0.5" in msg
    assert "cache_slots=5" in msg  # task 5.09
    assert "SUPER_SECRET_UPSTASH_PW" not in caplog.text
    assert "upstash.example" not in caplog.text
    assert "SUPER_SECRET_UPSTASH_PW" not in repr(s)


def test_cache_defaults_logged_ttl_7d_and_slots__AC6(caplog):
    caplog.set_level(logging.INFO, logger="drugtime.modules.ai_meal")
    ai_meal.log_effective_config(_settings(ai_meal_cache_slots=3))
    (record,) = [r for r in caplog.records if "ai_meal config" in r.getMessage()]
    msg = record.getMessage()
    assert "cache_ttl_seconds=604800" in msg and "cache_slots=3" in msg
