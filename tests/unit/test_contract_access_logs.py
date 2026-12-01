"""OpenAPI contract parity tests for GET /admin/access-logs.

Tags: TC-AL-16.
"""

import json
from pathlib import Path

import pytest

from drugtime.main import create_app
from tests.unit.test_contract_medication import (
    _object,
    _query_params,
    _response,
)

CONTRACT = Path(__file__).resolve().parents[3] / "api_contract" / "openapi.json"
pytestmark = pytest.mark.skipif(not CONTRACT.exists(), reason="api_contract not checked out")

EXPECTED_QUERY_PARAMS = {
    "patient_id",
    "actor_id",
    "actor_role",
    "data_scope",
    "result",
    "from",
    "to",
    "skip",
    "limit",
}
EXPECTED_ENTRY_FIELDS = {
    "id",
    "actor_user_id",
    "actor_name",
    "actor_role",
    "patient_user_id",
    "patient_name",
    "data_scope",
    "result",
    "rejection_reason",
    "accessed_at",
}


@pytest.fixture(scope="module")
def specs():
    return json.loads(CONTRACT.read_text(encoding="utf-8")), create_app().openapi()


def test_admin_access_logs_operation_matches_contract__TC_AL_16(specs):
    contract, app = specs
    path = "/admin/access-logs"
    assert path in contract["paths"], (
        "GET /admin/access-logs missing from api_contract/openapi.json"
    )
    assert path in app["paths"], "GET /admin/access-logs missing from FastAPI app"

    c_op = contract["paths"][path]["get"]
    a_op = app["paths"][path]["get"]

    assert c_op["operationId"] == a_op["operationId"] == "listAccessLogs"
    assert c_op["security"] == a_op["security"] == [{"bearerAuth": []}]
    assert "requestBody" not in a_op
    assert set(_query_params(c_op)) == set(_query_params(a_op)) == EXPECTED_QUERY_PARAMS
    assert _query_params(c_op) == _query_params(a_op)

    assert {"200", "401", "403", "422", "503"} <= set(c_op["responses"])
    assert {"200", "401", "403", "422", "503"} <= set(a_op["responses"])
    for code in ("200", "401", "403", "422", "503"):
        c_cc = c_op["responses"][code].get("headers", {}).get("Cache-Control", {})
        a_cc = a_op["responses"][code].get("headers", {}).get("Cache-Control", {})
        assert c_cc.get("schema", {}).get("const") == "no-store"
        assert a_cc.get("schema", {}).get("const") == "no-store"

    c_page = _object(contract, _response(contract, c_op, "200"))
    a_page = _object(app, _response(app, a_op, "200"))
    assert set(c_page["properties"]) == set(a_page["properties"]) == {"items", "total"}
    assert set(c_page["required"]) == set(a_page["required"]) == {"items", "total"}
    assert c_page["additionalProperties"] is False
    assert a_page["additionalProperties"] is False

    c_item = _object(contract, c_page["properties"]["items"]["items"])
    a_item = _object(app, a_page["properties"]["items"]["items"])
    assert set(c_item["properties"]) == set(a_item["properties"]) == EXPECTED_ENTRY_FIELDS
    assert set(c_item["required"]) == set(a_item["required"]) == EXPECTED_ENTRY_FIELDS
    assert c_item["additionalProperties"] is False
    assert a_item["additionalProperties"] is False
