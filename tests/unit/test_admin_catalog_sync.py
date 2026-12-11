"""Unit tests for POST /admin/catalog/sync and trigger_catalog_sync (T5, AC2-AC3)."""

from __future__ import annotations

from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from kombu.exceptions import OperationalError as KombuOperationalError

from drugtime.main import create_app
from drugtime.modules.catalog.adapters.outbound import job_queue
from drugtime.modules.catalog.repository import CatalogSyncRepository
from drugtime.modules.identity import api as identity
from drugtime.shared.db import get_uow


def _fake_uow():
    yield object()


@pytest.fixture
def anonymous_client():
    app = create_app()
    app.dependency_overrides[get_uow] = _fake_uow
    return TestClient(app)


@pytest.fixture
def non_admin_client():
    app = create_app()
    app.dependency_overrides[get_uow] = _fake_uow
    app.dependency_overrides[identity.current_user] = lambda: identity.CurrentUser(
        id=uuid4(), is_admin=False
    )
    return TestClient(app)


@pytest.fixture
def admin_client():
    app = create_app()
    app.dependency_overrides[get_uow] = _fake_uow
    app.dependency_overrides[identity.current_user] = lambda: identity.CurrentUser(
        id=uuid4(), is_admin=True
    )
    return TestClient(app)


def test_trigger_sync_requires_admin_401_403(anonymous_client, non_admin_client):
    assert anonymous_client.post("/admin/catalog/sync").status_code == 401
    r = non_admin_client.post("/admin/catalog/sync")
    assert r.status_code == 403
    assert r.json() == {"detail": "admin_only"}


@pytest.mark.parametrize("payload", [None, {}, {"source": "dav_drugbank"}])
def test_trigger_sync_enqueues_with_default_source_202(admin_client, monkeypatch, payload):
    monkeypatch.setattr(CatalogSyncRepository, "is_running", lambda _self, _uow, _src: False)
    monkeypatch.setattr(CatalogSyncRepository, "is_pending_review", lambda *_a: False)
    enqueue = Mock(return_value="job-123")
    monkeypatch.setattr(job_queue, "enqueue_sync", enqueue)

    r = admin_client.post("/admin/catalog/sync", json=payload)

    assert r.status_code == 202
    assert r.json() == {"job_id": "job-123", "source": "dav_drugbank", "status": "queued"}
    enqueue.assert_called_once_with("dav_drugbank", triggered_by="admin_thu_cong")


def test_trigger_sync_returns_409_when_already_running(admin_client, monkeypatch):
    monkeypatch.setattr(CatalogSyncRepository, "is_running", lambda _self, _uow, _src: True)
    enqueue = Mock(side_effect=AssertionError("Must not enqueue while running"))
    monkeypatch.setattr(job_queue, "enqueue_sync", enqueue)

    r = admin_client.post("/admin/catalog/sync", json={"source": "dav_drugbank"})

    assert r.status_code == 409
    assert r.json() == {"detail": "sync_already_running"}
    enqueue.assert_not_called()


@pytest.mark.parametrize(
    "payload",
    [
        {"source": "duoc_thu_qg"},
        {"source": "dav_drugbank", "extra": 1},
    ],
)
def test_trigger_sync_rejects_unsupported_source_or_extra_fields_422(
    admin_client, monkeypatch, payload
):
    enqueue = Mock(side_effect=AssertionError("Invalid payload must not enqueue"))
    monkeypatch.setattr(job_queue, "enqueue_sync", enqueue)

    r = admin_client.post("/admin/catalog/sync", json=payload)

    assert r.status_code == 422
    enqueue.assert_not_called()


@pytest.mark.parametrize("exc", [KombuOperationalError("broker down"), OSError("conn refused")])
def test_trigger_sync_returns_503_when_queue_unavailable(admin_client, monkeypatch, exc):
    monkeypatch.setattr(CatalogSyncRepository, "is_running", lambda _self, _uow, _src: False)
    monkeypatch.setattr(CatalogSyncRepository, "is_pending_review", lambda *_a: False)
    monkeypatch.setattr(job_queue, "enqueue_sync", Mock(side_effect=exc))

    r = admin_client.post("/admin/catalog/sync")

    assert r.status_code == 503
    assert r.json() == {"detail": "sync_queue_unavailable"}


def test_trigger_catalog_sync_conflict_only_when_active_running():
    from drugtime.modules.catalog.application.trigger_sync import trigger_catalog_sync
    from drugtime.modules.catalog.domain.sync_run import CatalogSyncSource
    from drugtime.shared.errors import Conflict

    enqueue = Mock(return_value="job-recovered")
    # Orphan run (is_running returns False because no live advisory lock) -> allowed to enqueue
    job_id = trigger_catalog_sync(
        object(),
        CatalogSyncSource.DAV_DRUGBANK,
        is_running=lambda _uow, _src: False,
        is_pending_review=lambda _uow, _src: False,
        enqueue=enqueue,
    )
    assert job_id == "job-recovered"
    enqueue.assert_called_once_with("dav_drugbank", triggered_by="admin_thu_cong")

    # Active run (is_running returns True because live advisory lock held) -> Conflict 409
    with pytest.raises(Conflict, match="sync_already_running"):
        trigger_catalog_sync(
            object(),
            CatalogSyncSource.DAV_DRUGBANK,
            is_running=lambda _uow, _src: True,
            is_pending_review=lambda _uow, _src: False,
            enqueue=Mock(side_effect=AssertionError("Must not enqueue")),
        )

    # Đợt gỡ hàng loạt đang chờ duyệt (QD-36) cũng chặn kích hoạt mới.
    with pytest.raises(Conflict, match="sync_pending_review"):
        trigger_catalog_sync(
            object(),
            CatalogSyncSource.DAV_DRUGBANK,
            is_running=lambda _uow, _src: False,
            is_pending_review=lambda _uow, _src: True,
            enqueue=Mock(side_effect=AssertionError("Must not enqueue")),
        )
