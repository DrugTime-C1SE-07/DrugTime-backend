"""Unit tests cho API tra cứu thuốc và danh mục theo patient_id (Task 5.17, PB26)."""

from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from drugtime.main import create_app
from drugtime.modules.catalog.adapters.outbound.sql_catalog import SqlCatalog
from drugtime.modules.identity import api as identity
from drugtime.shared.db import get_uow


@pytest.fixture
def test_client():
    app = create_app()
    app.dependency_overrides[get_uow] = lambda: object()
    return TestClient(app)


def test_patient_lookup_endpoints_require_auth__TC_BE_01_03(test_client):
    patient_id = uuid4()
    # 1. Scoped catalog search
    r1 = test_client.get(f"/patients/{patient_id}/catalog/medications?q=amlo")
    assert r1.status_code == 401
    assert r1.json() == {"detail": "Missing bearer token"}

    # 2. Scoped catalog detail
    r2 = test_client.get(f"/patients/{patient_id}/catalog/medications/1")
    assert r2.status_code == 401
    assert r2.json() == {"detail": "Missing bearer token"}

    # 3. Scoped user medication detail
    r3 = test_client.get(f"/patients/{patient_id}/medications/1")
    assert r3.status_code == 401
    assert r3.json() == {"detail": "Missing bearer token"}


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"q": ""},
        {"q": "   "},
        {"q": "a" * 101},
        {"q": "amlo", "limit": 0},
        {"q": "amlo", "limit": 51},
    ],
)
def test_search_query_validation__TC_BE_14(test_client, monkeypatch, params):
    patient_id = uuid4()
    test_client.app.dependency_overrides[identity.current_user] = lambda: identity.CurrentUser(
        id=uuid4(), is_admin=False
    )
    search = Mock(side_effect=AssertionError("Invalid query must not reach the catalog"))
    monkeypatch.setattr(SqlCatalog, "search", search)
    response = test_client.get(f"/patients/{patient_id}/catalog/medications", params=params)
    assert response.status_code == 422
    assert isinstance(response.json()["detail"], list)
    search.assert_not_called()


@pytest.mark.parametrize(
    "suffix",
    [
        "/catalog/medications/0",
        "/medications/0",
    ],
)
def test_detail_id_validation__TC_BE_14(test_client, suffix):
    patient_id = uuid4()
    test_client.app.dependency_overrides[identity.current_user] = lambda: identity.CurrentUser(
        id=uuid4(), is_admin=False
    )
    response = test_client.get(f"/patients/{patient_id}{suffix}")
    assert response.status_code == 422
    assert isinstance(response.json()["detail"], list)
