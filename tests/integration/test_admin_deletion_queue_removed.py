"""Hàng chờ yêu cầu xóa dữ liệu của admin đã bị gỡ (adhoc-20261212-remove-admin-deletion-requests).

Chạy với API + PostgreSQL local. Route cũ phải trả 404 cho cả admin hợp lệ lẫn người chưa đăng
nhập, và việc gọi route cũ không được đụng tới yêu cầu xóa đang chờ của người bệnh.
"""

from datetime import UTC, datetime

import pytest
from sqlalchemy import text

PATH = "/admin/deletion-requests"
SENT_AT = datetime(2026, 10, 1, 1, tzinfo=UTC)


@pytest.fixture
def pending_request(db, make):
    user_id = make.user(consents=())
    request_id = db.execute(
        text(
            "INSERT INTO data_deletion_requests (user_id, status, requested_at) "
            "VALUES (:user_id, 'cho_duyet', :requested_at) RETURNING id"
        ),
        {"user_id": user_id, "requested_at": SENT_AT},
    ).scalar_one()
    yield request_id
    db.execute(text("DELETE FROM data_deletion_requests WHERE id = :id"), {"id": request_id})


def _request_row(db, request_id):
    return db.execute(
        text(
            "SELECT status::text AS status, handled_by_admin_id, handled_at, completed_at "
            "FROM data_deletion_requests WHERE id = :id"
        ),
        {"id": request_id},
    ).one()


def test_admin_session_is_valid_for_other_admin_endpoints__AC6_control(client, admin_auth):
    _, headers = admin_auth
    response = client.get("/admin/medications", headers=headers)
    assert response.status_code == 200, response.text


@pytest.mark.parametrize("params", [None, {"skip": 0, "limit": 20}])
def test_admin_gets_404_for_removed_deletion_queue__AC6(
    client, db, admin_auth, pending_request, params
):
    _, headers = admin_auth
    before = _request_row(db, pending_request)

    response = client.get(PATH, headers=headers, params=params)

    assert response.status_code == 404, response.text
    assert response.json() == {"detail": "Not Found"}
    assert _request_row(db, pending_request) == before
    assert before.status == "cho_duyet"


def test_anonymous_gets_404_not_401_for_removed_deletion_queue__AC6(client):
    response = client.get(PATH)
    assert response.status_code == 404, response.text


def test_removed_approve_path_was_never_routed__AC6(client, admin_auth, pending_request):
    _, headers = admin_auth
    response = client.post(f"{PATH}/{pending_request}/approve", headers=headers)
    assert response.status_code == 404, response.text
