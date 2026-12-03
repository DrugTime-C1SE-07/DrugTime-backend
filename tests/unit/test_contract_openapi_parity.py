"""OpenAPI operation parity & metadata checks for T5 and T7."""

from __future__ import annotations

import json

import pytest

from drugtime.main import create_app
from tests.unit.test_contract_medication import CONTRACT, _request, _response, _shape

HTTP_METHODS = {"get", "post", "put", "patch", "delete"}

T5_T7_OPERATIONS = [
    ("post", "/admin/catalog/sync"),
    ("get", "/admin/catalog/sync-runs"),
    ("get", "/admin/deletion-requests"),
    ("get", "/admin/medications"),
    ("post", "/admin/medications"),
    ("get", "/admin/medications/{med_id}"),
    ("patch", "/admin/medications/{med_id}"),
    ("delete", "/admin/medications/{med_id}"),
    ("get", "/health/live"),
    ("get", "/health/ready"),
    ("put", "/me/device-tokens"),
    ("delete", "/me/device-tokens"),
    ("get", "/me/notification-preferences"),
    ("put", "/me/notification-preferences"),
]

pytestmark = pytest.mark.skipif(not CONTRACT.exists(), reason="api_contract chưa checkout")


@pytest.fixture(scope="module")
def specs():
    return json.loads(CONTRACT.read_text(encoding="utf-8")), create_app().openapi()


def _ops(spec: dict) -> set[tuple[str, str]]:
    return {
        (method.lower(), path)
        for path, path_item in spec.get("paths", {}).items()
        for method in path_item
        if method.lower() in HTTP_METHODS
    }


def test_openapi_operations_match_contract_100_percent(specs):
    contract, app = specs
    contract_ops = _ops(contract)
    app_ops = _ops(app)

    assert contract_ops - app_ops == set()
    assert app_ops - contract_ops == set()


@pytest.mark.parametrize("method, path", T5_T7_OPERATIONS)
def test_t5_and_t7_operations_match_contract_metadata_and_shapes(specs, method, path):
    contract, app = specs
    c_op = contract["paths"][path][method]
    a_op = app["paths"][path][method]

    assert a_op["operationId"] == c_op["operationId"]
    assert set(c_op["responses"]) <= set(a_op["responses"]), (method, path)

    if c_op.get("security"):
        c_schemes = {name for req in c_op["security"] for name in req}
        assert "bearerAuth" in c_schemes
    else:
        assert not a_op.get("security")

    if "requestBody" in c_op:
        assert _shape(contract, _request(contract, c_op)) == _shape(app, _request(app, a_op))

    for code in ("200", "201", "202"):
        if code in c_op["responses"]:
            assert _shape(contract, _response(contract, c_op, code)) == _shape(
                app, _response(app, a_op, code)
            ), (method, path, code)
