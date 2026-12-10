"""Red/unit tests for GET /admin/access-logs, schedules PEP hardening, and notifications PEP.

Tags: TC-AL-04, TC-AL-05, TC-AL-07, TC-AL-08, TC-AL-09, TC-AL-10, TC-AL-11, TC-AL-13, TC-AL-15.
"""

from datetime import UTC, datetime
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi.security import HTTPBearer
from fastapi.testclient import TestClient

from drugtime.main import create_app
from drugtime.modules.adherence.application.manage_notifications import (
    get_notification,
    list_my_notifications,
)
from drugtime.shared.errors import Forbidden, ServiceUnavailable


def _iter_routes(app):
    from fastapi import routing

    iterator = getattr(routing, "iter_route_contexts", iter)
    return [r for r in iterator(app.routes) if hasattr(r, "dependant")]


def _dep_calls(node):
    yield node.call
    for child in node.dependencies:
        yield from _dep_calls(child)


def test_admin_access_logs_requires_auth_returns_401_no_store__TC_AL_07():
    app = create_app()
    client = TestClient(app, raise_server_exceptions=False)
    response = client.get("/admin/access-logs")
    assert response.status_code == 401
    assert response.headers.get("cache-control") == "no-store"


def test_admin_access_logs_non_admin_403_no_store__TC_AL_08(monkeypatch):
    from drugtime.modules.identity.adapters.inbound import dependencies
    from drugtime.modules.identity.domain.user import UserRecord

    uid = uuid4()
    app = create_app()
    monkeypatch.setattr(
        dependencies,
        "_decode",
        lambda _: {"sub": str(uid), "typ": "mobile", "sid": str(uuid4())},
    )
    sessions = MagicMock()
    sessions.is_active.return_value = True
    monkeypatch.setattr(dependencies, "SqlSessions", lambda _: sessions)
    users = MagicMock()
    users.get.return_value = UserRecord(
        id=uid, is_admin=False, erased=False, profile_complete=True
    )
    monkeypatch.setattr(dependencies, "SqlUsers", lambda _: users)

    client = TestClient(app, raise_server_exceptions=False)
    response = client.get("/admin/access-logs", headers={"Authorization": "Bearer fake"})
    assert response.status_code == 403
    assert response.json() == {"detail": "admin_only"}
    assert response.headers.get("cache-control") == "no-store"


def test_admin_access_logs_returns_page_with_no_store__TC_AL_09():
    from drugtime.modules.identity import api as identity

    admin_id = uuid4()
    app = create_app()
    app.dependency_overrides[identity.current_user] = lambda: identity.CurrentUser(
        id=admin_id, is_admin=True
    )
    client = TestClient(app, raise_server_exceptions=False)
    response = client.get("/admin/access-logs")
    assert response.status_code == 200
    assert response.headers.get("cache-control") == "no-store"
    body = response.json()
    assert set(body) == {"items", "total"}
    assert isinstance(body["items"], list)
    assert isinstance(body["total"], int)


def test_admin_access_logs_rejects_invalid_queries_and_body__TC_AL_11_TC_AL_13():
    from drugtime.modules.identity import api as identity

    admin_id = uuid4()
    app = create_app()
    app.dependency_overrides[identity.current_user] = lambda: identity.CurrentUser(
        id=admin_id, is_admin=True
    )
    client = TestClient(app, raise_server_exceptions=False)
    invalid_queries = [
        "?skip=-1",
        "?limit=0",
        "?limit=101",
        "?patient_id=not-a-uuid",
        "?actor_id=not-a-uuid",
        "?result=unknown",
        "?skip=0&skip=0",
        "?unexpected=1",
        "?from=2026-11-30T10:00:00%2B07:00&to=2026-11-30T09:00:00%2B07:00",
    ]
    for query in invalid_queries:
        resp = client.get(f"/admin/access-logs{query}")
        assert resp.status_code == 422, f"{query} -> {resp.status_code} {resp.text}"
        assert resp.headers.get("cache-control") == "no-store"

    body_resp = client.request("GET", "/admin/access-logs", json={"extra": 1})
    assert body_resp.status_code == 422
    assert body_resp.headers.get("cache-control") == "no-store"


def test_admin_access_logs_read_only_methods_rejected__TC_AL_15():
    from drugtime.modules.identity import api as identity

    app = create_app()
    app.dependency_overrides[identity.current_user] = lambda: identity.CurrentUser(
        id=uuid4(), is_admin=True
    )
    client = TestClient(app, raise_server_exceptions=False)
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        resp = client.request(method, "/admin/access-logs")
        assert resp.status_code == 405
    resp_item = client.delete("/admin/access-logs/1")
    assert resp_item.status_code in (404, 405)


def test_patient_schedules_route_has_no_store_bearer_and_health_scope__TC_AL_04():
    app = create_app()
    matches = [
        r
        for r in _iter_routes(app)
        if getattr(r, "path", None) == "/patients/{patient_id}/schedules"
        and "GET" in getattr(r, "methods", ())
    ]
    assert len(matches) == 1
    route = matches[0]
    assert route.openapi_extra is not None
    assert route.openapi_extra.get("x-health-scope") == "danh_sach_thuoc"
    assert route.openapi_extra.get("x-health-audit-self") is False
    calls = list(_dep_calls(route.dependant))
    assert any(isinstance(c, HTTPBearer) and c.scheme_name == "bearerAuth" for c in calls)

    client = TestClient(app, raise_server_exceptions=False)
    unauth = client.get(f"/patients/{uuid4()}/schedules")
    assert unauth.status_code == 401
    assert unauth.headers.get("cache-control") == "no-store"


@pytest.mark.parametrize("operation", ["list", "detail", "patch"])
def test_notifications_admin_denial_calls_pep_and_fails_closed__TC_AL_05(operation):
    admin_id = uuid4()
    access = MagicMock()
    access.authorize_adherence.side_effect = Forbidden("khong_co_quyen")
    notifications = MagicMock()
    names = MagicMock()

    with pytest.raises(Forbidden, match="khong_co_quyen"):
        if operation == "list":
            list_my_notifications(
                object(),
                user_id=admin_id,
                is_read=None,
                limit=20,
                offset=0,
                notifications=notifications,
                access=access,
                patient_names=names,
                caller_is_admin=True,
            )
        else:
            get_notification(
                object(),
                user_id=admin_id,
                notification_id=1,
                notifications=notifications,
                access=access,
                patient_names=names,
                caller_is_admin=True,
                is_read=True if operation == "patch" else None,
            )

    access.authorize_adherence.assert_called_once()
    call_args = access.authorize_adherence.call_args.args
    assert call_args[1] == admin_id
    assert call_args[2] is True
    assert call_args[3] == admin_id
    notifications.metadata.assert_not_called()

    access.authorize_adherence.side_effect = RuntimeError("audit db down")
    with pytest.raises(ServiceUnavailable, match="notification_access_unavailable"):
        if operation == "list":
            list_my_notifications(
                object(),
                user_id=admin_id,
                is_read=None,
                limit=20,
                offset=0,
                notifications=notifications,
                access=access,
                patient_names=names,
                caller_is_admin=True,
            )
        else:
            get_notification(
                object(),
                user_id=admin_id,
                notification_id=1,
                notifications=notifications,
                access=access,
                patient_names=names,
                caller_is_admin=True,
            )


def test_list_access_logs_use_case_filters_tz_erased_names_and_pagination__TC_AL_09_to_TC_AL_12():
    from datetime import timedelta, timezone

    from drugtime.modules.access.application.list_access_logs import (
        AccessLogFilter,
        list_access_logs,
    )
    from drugtime.modules.access.domain.log_entry import AccessLogEntry
    from drugtime.modules.access.domain.rules import ActorRole, Scope

    vn_tz = timezone(timedelta(hours=7))
    actor_id = uuid4()
    patient_id = uuid4()
    erased_id = uuid4()
    entries = [
        AccessLogEntry(
            id=12,
            actor_user_id=actor_id,
            actor_role=ActorRole.FAMILY,
            patient_user_id=patient_id,
            data_scope=Scope.MEDICATIONS,
            result="allowed",
            rejection_reason=None,
            accessed_at=datetime(2026, 11, 30, 0, 30, tzinfo=UTC),
        ),
        AccessLogEntry(
            id=11,
            actor_user_id=erased_id,
            actor_role=ActorRole.ADMIN,
            patient_user_id=erased_id,
            data_scope=Scope.ADHERENCE,
            result="denied",
            rejection_reason="khong_co_quyen",
            accessed_at=datetime(2026, 11, 29, 23, 0, tzinfo=UTC),
        ),
    ]
    reader = MagicMock()
    reader.list_logs.return_value = (entries, 5)
    names = MagicMock()
    names.get.return_value = {actor_id: "Nguyễn Văn A", patient_id: "Trần Thị B"}

    flt = AccessLogFilter(
        patient_id=patient_id,
        actor_id=None,
        actor_role=ActorRole.FAMILY,
        data_scope=Scope.MEDICATIONS,
        result="allowed",
        from_at=datetime(2026, 11, 29, 0, 0, tzinfo=vn_tz),
        to_at=datetime(2026, 12, 1, 0, 0, tzinfo=vn_tz),
        skip=20,
        limit=50,
    )
    page = list_access_logs(object(), flt=flt, reader=reader, names=names)

    reader.list_logs.assert_called_once()
    assert page.total == 5
    assert len(page.items) == 2
    assert page.items[0].actor_name == "Nguyễn Văn A"
    assert page.items[0].patient_name == "Trần Thị B"
    assert page.items[0].accessed_at.utcoffset() == timedelta(hours=7)
    assert page.items[0].accessed_at.isoformat() == "2026-11-30T07:30:00+07:00"
    assert page.items[1].actor_name is None
    assert page.items[1].patient_name is None
    assert page.items[1].accessed_at.isoformat() == "2026-11-30T06:00:00+07:00"

    empty_reader = MagicMock()
    empty_reader.list_logs.return_value = ([], 0)
    empty_names = MagicMock()
    empty_page = list_access_logs(object(), flt=flt, reader=empty_reader, names=empty_names)
    assert empty_page.items == []
    assert empty_page.total == 0
    empty_names.get.assert_not_called()


def test_admin_access_logs_http_filters_and_erased_names__TC_AL_09_to_TC_AL_12(
    monkeypatch,
):
    from drugtime.modules.access.adapters.inbound import http
    from drugtime.modules.access.domain.log_entry import AccessLogEntry
    from drugtime.modules.access.domain.rules import ActorRole, Scope
    from drugtime.modules.identity import api as identity

    admin_id = uuid4()
    p_id = uuid4()
    a_id = uuid4()
    app = create_app()
    app.dependency_overrides[identity.current_user] = lambda: identity.CurrentUser(
        id=admin_id, is_admin=True
    )

    captured = {}

    class _FakeReader:
        def list_logs(self, _uow, flt):
            captured["flt"] = flt
            return (
                [
                    AccessLogEntry(
                        id=9,
                        actor_user_id=a_id,
                        actor_role=ActorRole.ADMIN,
                        patient_user_id=p_id,
                        data_scope=Scope.HEALTH_PROFILE,
                        result="denied",
                        rejection_reason="khong_co_quyen",
                        accessed_at=datetime(2026, 11, 30, 1, 15, tzinfo=UTC),
                    )
                ],
                1,
            )

    monkeypatch.setattr(http, "SqlAccessLogReader", lambda: _FakeReader())
    monkeypatch.setattr(
        http,
        "UserNamesReader",
        lambda: MagicMock(get=MagicMock(return_value={a_id: "Admin", p_id: None})),
    )

    client = TestClient(app, raise_server_exceptions=False)
    resp = client.get(
        "/admin/access-logs",
        params={
            "patient_id": str(p_id),
            "actor_role": "admin",
            "data_scope": "ho_so_suc_khoe",
            "result": "denied",
            "from": "2026-11-30T08:00:00+07:00",
            "skip": "10",
            "limit": "5",
        },
    )
    assert resp.status_code == 200
    assert resp.headers.get("cache-control") == "no-store"
    body = resp.json()
    assert body["total"] == 1
    assert body["items"][0]["patient_name"] is None
    assert body["items"][0]["accessed_at"].endswith("+07:00")
    assert captured["flt"].skip == 10
    assert captured["flt"].limit == 5
    assert captured["flt"].to_at is None
