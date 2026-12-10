"""job_runner.tick: catalog_removal_alerts chạy mỗi tick, lỗi không chặn bước khác."""

from drugtime.runtime import job_runner


def test_tick_runs_catalog_removal_alerts_and_isolates_failure(monkeypatch):
    calls = []

    def fail():
        calls.append("catalog_removal_alerts")
        raise RuntimeError("boom")

    monkeypatch.setattr(job_runner, "_scan", lambda: calls.append("scan"))
    monkeypatch.setattr(job_runner, "_dispatch_patient_reminders", lambda: calls.append("remind"))
    monkeypatch.setattr(job_runner, "_catalog_removal_alerts", fail)
    monkeypatch.setattr(job_runner, "_sync_if_due", lambda: calls.append("sync"))
    monkeypatch.setattr(job_runner, "_resume_erasures", lambda: calls.append("erase"))

    job_runner.tick()

    assert calls == ["scan", "remind", "catalog_removal_alerts", "sync", "erase"]
