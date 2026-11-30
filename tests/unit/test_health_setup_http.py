from contextlib import contextmanager
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from drugtime.main import create_app
from drugtime.modules.identity import api as identity
from drugtime.modules.medication.adapters.inbound import health_setup_http as http
from drugtime.modules.medication.adapters.inbound.health_setup_schemas import HealthSetupRequest
from drugtime.modules.medication.domain.health_setup import AllergenLabel, HealthSetup, SetupStep
from drugtime.shared.errors import Forbidden


@pytest.mark.parametrize(
    ("step", "length", "ok"),
    [("allergies", 40, True), ("allergies", 41, False), ("conditions", 41, True)],
)
def test_put_custom_name_limits__AC12(step, length, ok):
    selection = {"status": "reported", "catalog_ids": [], "custom_names": ["a" * length]}
    body = {"revision": "1", step: selection}
    if ok:
        HealthSetupRequest.model_validate(body)
    else:
        with pytest.raises(ValueError, match="at most 40 characters"):
            HealthSetupRequest.model_validate(body)


def test_openapi_allergy_custom_names_max_40__AC12():
    spec = create_app().openapi()
    body = spec["paths"]["/profile/health-setup"]["put"]["requestBody"]["content"]
    props = body["application/json"]["schema"]["properties"]

    def custom_name_limits(step):
        # The PUT body schema is inlined (no $ref), see health_setup_http._inline_defs.
        return [
            option["properties"]["custom_names"]["items"]["maxLength"]
            for option in props[step]["anyOf"]
            if "custom_names" in option.get("properties", {})
        ]

    assert custom_name_limits("allergies") == [40]
    assert custom_name_limits("conditions") == [120]


def test_get_snapshot_does_not_cache_and_protects_before_reading(monkeypatch):
    user = identity.CurrentUser(uuid4(), False)
    app = create_app()
    app.dependency_overrides[identity.current_user] = lambda: user
    authorize = Mock()
    read = Mock(return_value=HealthSetup("0", SetupStep("unreported"), SetupStep("none_known")))

    @contextmanager
    def uow():
        yield object()

    monkeypatch.setattr(http, "unit_of_work", uow)
    monkeypatch.setattr(http._ACCESS, "authorize_setup", authorize)
    monkeypatch.setattr(http, "read_setup", read)

    with TestClient(app) as client:
        response = client.get("/profile/health-setup")
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert response.json()["conditions"] == {"status": "none_known"}
        authorize.side_effect = Forbidden("khong_co_quyen")
        response = client.get("/profile/health-setup", params={"patient_id": str(uuid4())})
        assert response.status_code == 403
        assert authorize.call_args.kwargs["rejected_owner_selector"] is True
        read.assert_called_once()


def test_put_declares_expected_response_codes_and_authentication():
    spec = create_app().openapi()
    operation = spec["paths"]["/profile/health-setup"]["put"]
    assert operation["operationId"] == "replaceOwnHealthSetupSteps"
    assert operation["security"] == [{"bearerAuth": []}]
    assert set(operation["responses"]) == {"200", "401", "403", "409", "422", "500"}
    assert operation["requestBody"]["required"] is True
    schema = operation["requestBody"]["content"]["application/json"]["schema"]
    assert schema["required"] == ["revision"]
    assert schema["additionalProperties"] is False
    for step in ("allergies", "conditions"):
        options = schema["properties"][step]["anyOf"]
        for option in options:
            if "$ref" in option:
                assert option["$ref"].rsplit("/", 1)[-1] in spec["components"]["schemas"]


@pytest.mark.parametrize("body", [b"{}", b"{", b""])
def test_put_authorization_precedes_payload_validation(monkeypatch, body):
    user = identity.CurrentUser(uuid4(), False)
    app = create_app()
    app.dependency_overrides[identity.current_user] = lambda: user
    authorize = Mock(side_effect=Forbidden("khong_co_quyen"))
    save = Mock()

    @contextmanager
    def uow():
        yield object()

    monkeypatch.setattr(http, "unit_of_work", uow)
    monkeypatch.setattr(http._ACCESS, "authorize_setup", authorize)
    monkeypatch.setattr(http, "save_setup", save)

    with TestClient(app) as client:
        response = client.put(
            "/profile/health-setup",
            params={"patient_id": str(uuid4())},
            content=body,
            headers={"Content-Type": "application/json"},
        )
        assert response.status_code == 403
        assert response.json() == {"detail": "khong_co_quyen"}
        authorize.assert_called_once()
        assert authorize.call_args.kwargs["rejected_owner_selector"] is True

        authorize.side_effect = None
        response = client.put(
            "/profile/health-setup",
            content=body,
            headers={"Content-Type": "application/json"},
        )
        assert response.status_code == 422
        assert "input" not in response.json()["detail"][0]
        assert authorize.call_count == 2
        save.assert_not_called()


def _client_reading(monkeypatch, snapshot, labels):
    user = identity.CurrentUser(uuid4(), False)
    app = create_app()
    app.dependency_overrides[identity.current_user] = lambda: user

    @contextmanager
    def uow():
        yield object()

    monkeypatch.setattr(http, "unit_of_work", uow)
    monkeypatch.setattr(http._ACCESS, "authorize_setup", Mock())
    monkeypatch.setattr(http, "read_setup", Mock(return_value=snapshot))
    lookup = Mock(return_value=labels)
    monkeypatch.setattr(http._CATALOG, "allergen_labels", lookup)
    return TestClient(app, raise_server_exceptions=False), lookup


def test_reported_allergies_include_catalog_items_in_id_order(monkeypatch):
    snapshot = HealthSetup(
        "3",
        SetupStep("reported", ("penicillin", "retired_one"), ("Phấn hoa",)),
        SetupStep("unreported"),
    )
    labels = {
        "retired_one": AllergenLabel("retired_one", "food", "Mục đã ngừng dùng"),
        "penicillin": AllergenLabel("penicillin", "drug", "Penicillin"),
    }
    client, lookup = _client_reading(monkeypatch, snapshot, labels)
    with client:
        response = client.get("/profile/health-setup")
    assert response.status_code == 200
    assert response.json()["allergies"] == {
        "status": "reported",
        "catalog_ids": ["penicillin", "retired_one"],
        "custom_names": ["Phấn hoa"],
        "catalog_items": [
            {"id": "penicillin", "category": "drug", "name": "Penicillin"},
            {"id": "retired_one", "category": "food", "name": "Mục đã ngừng dùng"},
        ],
    }
    assert lookup.call_args.args[1] == ["penicillin", "retired_one"]


def test_missing_label_returns_500_without_body_data(monkeypatch):
    snapshot = HealthSetup(
        "3", SetupStep("reported", ("penicillin", "ghost")), SetupStep("unreported")
    )
    labels = {"penicillin": AllergenLabel("penicillin", "drug", "Penicillin")}
    client, _ = _client_reading(monkeypatch, snapshot, labels)
    with client:
        response = client.get("/profile/health-setup")
    # Generic app-level 500 body; the snapshot (health data) is never returned.
    assert response.status_code == 500
    assert set(response.json()) == {"detail"}
    assert "penicillin" not in response.text and "ghost" not in response.text


@pytest.mark.parametrize(
    "step",
    [
        {"status": "reported", "catalog_ids": []},
        {"status": "reported", "catalog_ids": [3], "custom_names": ["x"]},
        {"status": "reported", "catalog_ids": [3, 3]},
        {"status": "unreported"},
        None,
    ],
)
def test_physiological_step_rejects_invalid_shapes__AC25(step):
    with pytest.raises(ValueError):
        HealthSetupRequest.model_validate({"revision": "1", "physiological_states": step})


def test_physiological_step_alone_is_a_valid_request__AC25():
    for step in ({"status": "none_known"}, {"status": "reported", "catalog_ids": [3, 4]}):
        body = HealthSetupRequest.model_validate({"revision": "1", "physiological_states": step})
        assert body.physiological_states is not None


def test_response_carries_physiological_step__AC25(monkeypatch):
    snapshot = HealthSetup(
        "4",
        SetupStep("none_known"),
        SetupStep("none_known"),
        SetupStep("reported", (3, 4)),
    )
    client, _ = _client_reading(monkeypatch, snapshot, {})
    with client:
        body = client.get("/profile/health-setup").json()
    assert body["conditions"] == {"status": "none_known"}
    assert body["physiological_states"] == {"status": "reported", "catalog_ids": [3, 4]}

    unreported = HealthSetup("0", SetupStep("unreported"), SetupStep("unreported"))
    client, _ = _client_reading(monkeypatch, unreported, {})
    with client:
        body = client.get("/profile/health-setup").json()
    assert body["physiological_states"] == {"status": "unreported"}


def test_openapi_put_declares_physiological_step_without_custom_names():
    spec = create_app().openapi()
    body = spec["paths"]["/profile/health-setup"]["put"]["requestBody"]["content"]
    props = body["application/json"]["schema"]["properties"]
    options = props["physiological_states"]["anyOf"]
    assert all("custom_names" not in option.get("properties", {}) for option in options)


def _patient_client(monkeypatch, snapshot, labels, *, authorize=None):
    caller = identity.CurrentUser(uuid4(), False)
    app = create_app()
    app.dependency_overrides[identity.current_user] = lambda: caller

    @contextmanager
    def uow():
        yield object()

    monkeypatch.setattr(http, "unit_of_work", uow)
    auth_mock = authorize or Mock()
    monkeypatch.setattr(http._ACCESS, "authorize_patient_read", auth_mock, raising=False)
    read_mock = Mock(return_value=snapshot)
    monkeypatch.setattr(http, "read_setup", read_mock)
    monkeypatch.setattr(http._CATALOG, "allergen_labels", Mock(return_value=labels))
    return TestClient(app, raise_server_exceptions=False), caller, auth_mock, read_mock


def test_patient_health_setup_authorizes_before_reading_and_no_store__TC_HS_01(monkeypatch):
    patient_id = uuid4()
    snapshot = HealthSetup(
        "3",
        SetupStep("reported", ("penicillin",), ("Phấn hoa",)),
        SetupStep("none_known"),
    )
    labels = {"penicillin": AllergenLabel("penicillin", "drug", "Penicillin")}
    client, caller, auth_mock, read_mock = _patient_client(monkeypatch, snapshot, labels)
    with client:
        response = client.get(f"/patients/{patient_id}/health-setup")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["allergies"]["catalog_items"] == [
        {"id": "penicillin", "category": "drug", "name": "Penicillin"}
    ]
    auth_mock.assert_called_once()
    assert auth_mock.call_args.args[1:] == (caller.id, False, patient_id)
    read_mock.assert_called_once()


def test_patient_health_setup_rejects_query_params_after_pep__TC_HS_02(monkeypatch):
    patient_id = uuid4()
    snapshot = HealthSetup("0", SetupStep("unreported"), SetupStep("unreported"))
    auth_mock = Mock(side_effect=Forbidden("khong_co_quyen"))
    client, _, _, read_mock = _patient_client(monkeypatch, snapshot, {}, authorize=auth_mock)
    with client:
        denied = client.get(f"/patients/{patient_id}/health-setup", params={"foo": "1"})
        assert denied.status_code == 403
        auth_mock.side_effect = None
        invalid = client.get(f"/patients/{patient_id}/health-setup", params={"foo": "1"})
        assert invalid.status_code == 422
    read_mock.assert_not_called()


def test_patient_health_setup_missing_label_500_without_leak__TC_HS_03(monkeypatch):
    patient_id = uuid4()
    snapshot = HealthSetup(
        "3", SetupStep("reported", ("penicillin", "ghost")), SetupStep("unreported")
    )
    labels = {"penicillin": AllergenLabel("penicillin", "drug", "Penicillin")}
    client, _, _, _ = _patient_client(monkeypatch, snapshot, labels)
    with client:
        response = client.get(f"/patients/{patient_id}/health-setup")
    assert response.status_code == 500
    assert set(response.json()) == {"detail"}
    assert "penicillin" not in response.text and "ghost" not in response.text


def test_patient_health_setup_openapi_declares_operation_and_security__TC_HS_01():
    spec = create_app().openapi()
    op = spec["paths"]["/patients/{patient_id}/health-setup"]["get"]
    assert op["operationId"] == "getPatientHealthSetup"
    assert op["security"] == [{"bearerAuth": []}]
    assert op["x-health-scope"] == "ho_so_suc_khoe"
    assert op["x-health-audit-self"] is True
    assert set(op["responses"]) == {"200", "401", "403", "422", "500"}
