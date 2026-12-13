"""Hàng chờ yêu cầu xóa dữ liệu của admin đã bị gỡ (adhoc-20261212-remove-admin-deletion-requests).

Tài khoản tự xóa khi tới hạn (QD-35), nên không còn `GET /admin/deletion-requests`.
Luồng xóa tài khoản của người bệnh (`/data-deletion-requests/*`) phải còn nguyên.
"""

import json

import pytest
from fastapi.testclient import TestClient

from drugtime.main import create_app
from tests.unit.test_contract_medication import CONTRACT

REMOVED_PATH = "/admin/deletion-requests"
REMOVED_SCHEMAS = ("PendingDataDeletionRequest", "PendingDataDeletionRequestPage")
ACCOUNT_DELETION_PATHS = (
    "/data-deletion-requests",
    "/data-deletion-requests/otp",
    "/data-deletion-requests/otp/verify",
    "/data-deletion-requests/current",
    "/data-deletion-requests/current/cancel",
)


@pytest.fixture(scope="module")
def app():
    return create_app()


@pytest.fixture(scope="module")
def app_spec(app):
    return app.openapi()


def test_openapi_has_no_admin_deletion_queue(app_spec):
    assert REMOVED_PATH not in app_spec["paths"]
    schemas = app_spec.get("components", {}).get("schemas", {})
    for name in REMOVED_SCHEMAS:
        assert name not in schemas
    operation_ids = {
        op.get("operationId") for item in app_spec["paths"].values() for op in item.values()
    }
    assert "listPendingDataDeletionRequests" not in operation_ids


@pytest.mark.skipif(not CONTRACT.exists(), reason="api_contract chưa checkout")
def test_contract_has_no_admin_deletion_queue():
    contract = json.loads(CONTRACT.read_text(encoding="utf-8"))
    assert REMOVED_PATH not in contract["paths"]
    for name in REMOVED_SCHEMAS:
        assert name not in contract["components"]["schemas"]


def test_account_deletion_routes_still_registered(app_spec):
    for path in ACCOUNT_DELETION_PATHS:
        assert path in app_spec["paths"], path


@pytest.mark.parametrize("query", ["", "?skip=0&limit=20"])
def test_removed_route_returns_404_without_auth(app, query):
    # Route không còn: 404 xảy ra trước mọi dependency xác thực hay DB.
    response = TestClient(app).get(REMOVED_PATH + query)
    assert response.status_code == 404
