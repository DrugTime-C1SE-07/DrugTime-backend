"""Lệnh khởi động Worker trên Render (adhoc-20261209-meal-suggestion-latency, AC9)."""

from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "start_worker.sh"


def test_start_worker_script_uses_threads_pool__AC9():
    text = SCRIPT.read_text(encoding="utf-8")
    command = text[text.index("exec celery"):]
    assert "--pool=threads" in command
    assert '--concurrency="${CELERY_CONCURRENCY:-8}"' in command
    # Giữ nguyên các cờ đang có.
    for flag in ("--beat", "--without-gossip", "--without-mingle"):
        assert flag in command
