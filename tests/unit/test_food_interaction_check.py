"""Unit test use case & HTTP POST /patients/{patient_id}/food-interaction-checks (Task 4.06)."""

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from drugtime.main import create_app
from drugtime.modules.access.domain.rules import Action, Scope
from drugtime.modules.catalog.domain.medication import CatalogStatus
from drugtime.modules.identity import api as identity
from drugtime.modules.interaction.adapters.inbound.schemas import (
    FoodInteractionCheckRequest,
    FoodInteractionCheckResponse,
)
from drugtime.modules.interaction.application import check_food_interactions as uc
from drugtime.modules.interaction.domain.catalog_rules import (
    DrugFoodInteractionContent,
    RuleRecord,
    VersionMeta,
)
from drugtime.modules.interaction.domain.evaluator import CheckResult
from drugtime.modules.interaction.domain.food_evaluator import (
    FOOD_DISCLAIMER,
    FoodMedicationResult,
    FoodReport,
    FoodWarning,
    IngredientRef,
    MedicationSummary,
)
from drugtime.shared.db import get_uow
from drugtime.shared.errors import DomainError, Forbidden

PATIENT = uuid4()
CALLER = uuid4()
T0 = datetime(2026, 12, 2, tzinfo=UTC)


@dataclass(frozen=True)
class _Ref:
    user_medication_id: int
    medication_id: int
    is_active: bool


@dataclass(frozen=True)
class _Info:
    id: int
    name: str
    active_ingredient: str | None = None
    strength_text: str | None = None
    dosage_form: str | None = None
    catalog_status: CatalogStatus = CatalogStatus.ACTIVE
    catalog_removed_at: datetime | None = None


class _Calls(list):
    pass


class _FakeMeds:
    def __init__(self, calls, active=()):
        self.calls, self._active = calls, list(active)

    def active(self, uow, patient_id):
        self.calls.append(("meds.active", patient_id))
        return self._active

    def one(self, uow, patient_id, user_medication_id):
        raise AssertionError("check_food_interactions must not call meds.one")


class _FakeCatalog:
    def __init__(self, calls, infos):
        self.calls, self.infos = calls, infos

    def get(self, uow, medication_id):
        self.calls.append(("catalog.get", medication_id))
        return self.infos.get(medication_id)


class _FakeIngredients:
    def __init__(self, calls, by_med, names):
        self.calls, self.by_med, self._names = calls, by_med, names

    def ids_of_medication(self, uow, medication_id):
        self.calls.append(("ingredients.of", medication_id))
        return self.by_med.get(medication_id, [])

    def names(self, uow, ids):
        self.calls.append(("ingredients.names", tuple(ids)))
        return {i: self._names[i] for i in ids if i in self._names}


class _FakeRules:
    def __init__(self, calls, rules):
        self.calls, self.rules = calls, rules

    def active_rules_for_ingredients(self, uow, ids):
        self.calls.append(("rules", tuple(ids)))
        return [r for r in self.rules if r.content.ingredient_id in ids]


def _rule(version_id, ingredient, food="Rượu", severity=4, reason="Phản ứng", source="Dược thư"):
    return RuleRecord(
        content=DrugFoodInteractionContent(ingredient, food, severity, reason, source),
        meta=VersionMeta(version_id, 1, version_id, T0, T0, None, None, None, None),
    )


def _run(
    calls,
    *,
    infos,
    by_med=None,
    names=None,
    rules=(),
    active_meds=(),
    candidate_medication_id=None,
    medication_ids=None,
    authorize=None,
):
    def default_authorize(*args, **kwargs):
        calls.append(("authorize", kwargs))

    with patch.object(uc.access, "authorize", side_effect=authorize or default_authorize):
        return uc.check_food_interactions(
            object(),
            caller_id=CALLER,
            caller_is_admin=False,
            patient_id=PATIENT,
            candidate_medication_id=candidate_medication_id,
            medication_ids=medication_ids,
            medications=_FakeMeds(calls, active=active_meds),
            catalog=_FakeCatalog(calls, infos),
            ingredients=_FakeIngredients(
                calls, by_med or {}, names or {1: "Metronidazol", 2: "Vitamin D3"}
            ),
            rules=_FakeRules(calls, list(rules)),
        )


def test_check_food_interactions_authorizes_before_reading():
    calls = _Calls()

    def deny(*args, **kwargs):
        raise Forbidden("khong_co_quyen")

    with pytest.raises(Forbidden):
        _run(
            calls,
            infos={1007: _Info(1007, "Rodogyl")},
            by_med={1007: [1]},
            candidate_medication_id=1007,
            authorize=deny,
        )
    assert calls == []

    calls2 = _Calls()
    report = _run(
        calls2,
        infos={1007: _Info(1007, "Rodogyl")},
        by_med={1007: [1]},
        rules=[_rule(1, 1)],
        candidate_medication_id=1007,
    )
    name, kwargs = calls2[0]
    assert name == "authorize"
    assert kwargs["patient_id"] == PATIENT and kwargs["caller_id"] == CALLER
    assert kwargs["scope"] is Scope.INTERACTIONS and kwargs["action"] is Action.READ
    assert kwargs["audit_self"] is True
    assert report.status is CheckResult.FOUND


def test_check_food_interactions_found_none_found_insufficient_data():
    # FOUND: sắp theo severity_level giảm dần (mức 4 đầu tiên)
    calls = _Calls()
    report_found = _run(
        calls,
        infos={1007: _Info(1007, "Rodogyl", "Spiramycin + Metronidazol", "750mg", "Viên")},
        by_med={1007: [1]},
        rules=[_rule(1, 1, "Cà phê", 2), _rule(2, 1, "Rượu", 4)],
        candidate_medication_id=1007,
    )
    assert report_found.status is CheckResult.FOUND
    assert report_found.disclaimer == FOOD_DISCLAIMER
    assert [w.severity_level for w in report_found.medications[0].warnings] == [4, 2]

    # NONE_FOUND: có hoạt chất nhưng không có quy tắc hiệu lực
    calls = _Calls()
    report_none = _run(
        calls,
        infos={1008: _Info(1008, "Vitamin D3")},
        by_med={1008: [2]},
        rules=[],
        candidate_medication_id=1008,
    )
    assert report_none.status is CheckResult.NONE_FOUND
    assert report_none.medications[0].warnings == ()
    assert report_none.disclaimer == FOOD_DISCLAIMER

    # INSUFFICIENT_DATA: thuốc không có hoạt chất trong bảng nối
    calls = _Calls()
    report_insuff = _run(
        calls,
        infos={1009: _Info(1009, "Thảo dược")},
        by_med={},
        rules=[],
        candidate_medication_id=1009,
    )
    assert report_insuff.status is CheckResult.INSUFFICIENT_DATA
    assert report_insuff.medications[0].ingredients == ()
    assert report_insuff.disclaimer == FOOD_DISCLAIMER


def test_check_food_interactions_candidate_only_and_dedup_order():
    calls = _Calls()
    report = _run(
        calls,
        infos={10: _Info(10, "A"), 20: _Info(20, "B"), 30: _Info(30, "C")},
        by_med={10: [1], 20: [2], 30: [1]},
        active_meds=[_Ref(1, 30, True)],
        candidate_medication_id=10,
        medication_ids=[20, 10, 30],
    )
    assert [m.medication.id for m in report.medications] == [10, 20, 30]
    assert ("meds.active", PATIENT) not in calls

    calls2 = _Calls()
    report_only_candidate = _run(
        calls2,
        infos={10: _Info(10, "A")},
        by_med={10: [1]},
        active_meds=[_Ref(1, 30, True)],
        candidate_medication_id=10,
    )
    assert [m.medication.id for m in report_only_candidate.medications] == [10]
    assert ("meds.active", PATIENT) not in calls2


def test_check_food_interactions_empty_body_uses_patient_active_meds():
    calls = _Calls()
    report = _run(
        calls,
        infos={10: _Info(10, "A"), 20: _Info(20, "B")},
        by_med={10: [1], 20: []},
        active_meds=[_Ref(1, 10, True), _Ref(2, 20, True), _Ref(3, 10, True)],
    )
    assert [m.medication.id for m in report.medications] == [10, 20]
    assert report.status is CheckResult.INSUFFICIENT_DATA

    # Không truyền ứng viên và patient chưa có thuốc đang dùng
    calls2 = _Calls()
    report_empty = _run(calls2, infos={}, active_meds=[])
    assert report_empty.medications == ()
    assert report_empty.status is CheckResult.INSUFFICIENT_DATA
    assert report_empty.disclaimer == FOOD_DISCLAIMER


def test_check_food_interactions_unknown_catalog_med_raises_422():
    calls = _Calls()
    with pytest.raises(DomainError) as exc:
        _run(calls, infos={}, candidate_medication_id=999999)
    assert str(exc.value) == "catalog_medication_not_found"
    assert [c[0] for c in calls] == ["authorize", "catalog.get"]


def test_food_check_schemas_validate_constraints_and_vietnam_offset():
    req = FoodInteractionCheckRequest(candidate_medication_id=1007, medication_ids=[1007, 1010])
    assert req.candidate_medication_id == 1007

    with pytest.raises(ValidationError):
        FoodInteractionCheckRequest.model_validate({"unknown": 1})
    with pytest.raises(ValidationError):
        FoodInteractionCheckRequest.model_validate({"candidate_medication_id": 0})
    with pytest.raises(ValidationError):
        FoodInteractionCheckRequest.model_validate({"medication_ids": [0]})
    with pytest.raises(ValidationError):
        FoodInteractionCheckRequest.model_validate({"medication_ids": list(range(1, 52))})

    resp = FoodInteractionCheckResponse.model_validate(
        {
            "patient_id": PATIENT,
            "as_of": datetime(2026, 12, 2, 3, 15, tzinfo=UTC),
            "status": "da_kiem_tra_khong_thay",
            "medications": [],
            "disclaimer": FOOD_DISCLAIMER,
        }
    )
    assert resp.as_of.isoformat() == "2026-12-02T10:15:00+07:00"


_HTTP = "drugtime.modules.interaction.adapters.inbound.http"
_AS_OF = datetime(2026, 12, 2, 3, 15, tzinfo=UTC)


def _fake_get_uow():
    yield MagicMock()


@contextmanager
def _fake_uow():
    yield MagicMock()


def _client(user=None):
    app = create_app()
    app.dependency_overrides[get_uow] = _fake_get_uow
    if user is not None:
        app.dependency_overrides[identity.current_user] = lambda: user
    return TestClient(app, raise_server_exceptions=False)


def _sample_report():
    ing = IngredientRef(11, "Metronidazol")
    return FoodReport(
        status=CheckResult.FOUND,
        medications=(
            FoodMedicationResult(
                user_medication_id=0,
                medication=MedicationSummary(
                    1007, "Rodogyl", "Spiramycin + Metronidazol", "750mg", "Viên"
                ),
                is_active=True,
                status=CheckResult.FOUND,
                ingredients=(ing,),
                warnings=(FoodWarning(77, 912, ing, "Rượu", 4, "Phản ứng disulfiram", "Dược thư"),),
            ),
        ),
    )


def _post(client, patient_id, body, use_case, uow_cm=_fake_uow):
    with (
        patch(f"{_HTTP}.unit_of_work", uow_cm),
        patch(f"{_HTTP}.check_food_interactions", use_case),
        patch(f"{_HTTP}.now", return_value=_AS_OF),
    ):
        return client.post(f"/patients/{patient_id}/food-interaction-checks", json=body)


def test_http_food_check_200_no_store_vietnam_offset_and_fail_closed():
    user = identity.CurrentUser(id=PATIENT, is_admin=False)
    use_case = MagicMock(return_value=_sample_report())
    r = _post(_client(user), PATIENT, {"candidate_medication_id": 1007}, use_case)
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "no-store"
    body = r.json()
    assert set(body) == {"patient_id", "as_of", "status", "medications", "disclaimer"}
    assert body["patient_id"] == str(PATIENT)
    assert body["as_of"] == "2026-12-02T10:15:00+07:00"
    assert body["status"] == "co_tuong_tac"
    assert body["disclaimer"] == FOOD_DISCLAIMER
    [med] = body["medications"]
    assert set(med) == {"medication", "status", "ingredients", "warnings"}
    assert med["medication"]["id"] == 1007
    assert med["warnings"][0]["severity_level"] == 4
    kwargs = use_case.call_args.kwargs
    assert kwargs["caller_id"] == PATIENT
    assert kwargs["patient_id"] == PATIENT
    assert kwargs["candidate_medication_id"] == 1007
    assert kwargs["medication_ids"] is None

    # Fail-closed 1: access_logs ghi lỗi trong use case -> 500, không lộ dữ liệu
    failing_uc = MagicMock(side_effect=RuntimeError("access_logs unavailable"))
    r_fail1 = _post(_client(user), PATIENT, {"candidate_medication_id": 1007}, failing_uc)
    assert r_fail1.status_code == 500
    assert "medications" not in r_fail1.text

    # Fail-closed 2: commit access_logs ở uow.__exit__ lỗi sau khi use case trả report -> 500
    @contextmanager
    def _failing_commit_uow():
        yield MagicMock()
        raise RuntimeError("access_logs commit failed")

    r_fail2 = _post(
        _client(user),
        PATIENT,
        {"candidate_medication_id": 1007},
        MagicMock(return_value=_sample_report()),
        uow_cm=_failing_commit_uow,
    )
    assert r_fail2.status_code == 500
    assert "Rodogyl" not in r_fail2.text
    assert "medications" not in r_fail2.text


def test_http_food_check_401_403_and_422_forbids_unknown_fields():
    r_401 = _client().post(
        f"/patients/{PATIENT}/food-interaction-checks",
        json={"candidate_medication_id": 1007},
    )
    assert r_401.status_code == 401

    user = identity.CurrentUser(id=CALLER, is_admin=False)
    for detail in ("khong_co_quyen", "consent_revoked"):
        r_403 = _post(
            _client(user),
            PATIENT,
            {"candidate_medication_id": 1007},
            MagicMock(side_effect=Forbidden(detail)),
        )
        assert r_403.status_code == 403
        assert r_403.json() == {"detail": detail}

    r_422_domain = _post(
        _client(user),
        PATIENT,
        {"candidate_medication_id": 999999},
        MagicMock(side_effect=DomainError("catalog_medication_not_found")),
    )
    assert r_422_domain.status_code == 422
    assert r_422_domain.json() == {"detail": "catalog_medication_not_found"}

    for bad_body in (
        {"candidate_medication_id": 1007, "extra_field": True},
        {"candidate_medication_id": 0},
        {"medication_ids": [-1]},
        {"medication_ids": list(range(1, 52))},
    ):
        uc_mock = MagicMock()
        r_bad = _post(_client(user), PATIENT, bad_body, uc_mock)
        assert r_bad.status_code == 422, bad_body
        uc_mock.assert_not_called()
