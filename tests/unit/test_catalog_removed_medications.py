"""Admin list of removed catalog entries with patient counts (adhoc-20261210, AC11)."""

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from drugtime.main import create_app
from drugtime.modules.identity import api as identity
from drugtime.modules.medication.adapters.outbound.other_modules import RemovedCatalogAdapter
from drugtime.modules.medication.adapters.outbound.sql_medication import SqlMedication
from drugtime.modules.medication.application.list_removed_catalog_medications import (
    list_removed_catalog_medications,
)
from drugtime.shared.db import get_uow

ROW = {
    "id": 101,
    "name": "Thuốc A 500mg",
    "raw_active_ingredient": None,
    "strength_text": "500mg",
    "dosage_form": None,
    "manufacturer_name": None,
    "manufacturer_country": None,
    "packaging_spec": None,
    "source": "dav_drugbank",
    "source_ref": "VD-1",
    "deleted_at": "2026-12-10T01:00:00+00:00",
    "catalog_status": "rut_so_dang_ky",
}


class FakeCatalog:
    def __init__(self):
        self.args = None

    def list_removed(self, _uow, status, skip, limit):
        self.args = (status, skip, limit)
        return [ROW, {**ROW, "id": 102}], 7


class FakeCounts:
    def active_patient_counts(self, _uow, ids):
        assert ids == [101, 102]
        return {101: 3}


def test_rows_get_patient_counts_and_missing_count_is_zero():
    catalog = FakeCatalog()
    items, total = list_removed_catalog_medications(
        object(), "admin_go", 20, 10, catalog=catalog, counts=FakeCounts()
    )
    assert catalog.args == ("admin_go", 20, 10)
    assert total == 7
    assert [i["active_patient_count"] for i in items] == [3, 0]


def _client(is_admin=True):
    app = create_app()
    app.dependency_overrides[get_uow] = lambda: object()
    app.dependency_overrides[identity.current_user] = lambda: identity.CurrentUser(
        id=uuid4(), is_admin=is_admin
    )
    return TestClient(app)


def test_route_returns_contract_shape(monkeypatch):
    monkeypatch.setattr(RemovedCatalogAdapter, "list_removed", lambda *_a: ([ROW], 1))
    monkeypatch.setattr(SqlMedication, "active_patient_counts", lambda *_a: {101: 2})
    body = _client().get("/admin/catalog/removed-medications").json()
    assert body["total"] == 1
    item = body["items"][0]
    assert item["active_patient_count"] == 2
    assert item["catalog_status"] == "rut_so_dang_ky"
    assert item["catalog_removed_at"] == item["deleted_at"]


@pytest.mark.parametrize(
    "query", ["catalog_status=active", "catalog_status=x", "limit=0", "limit=101", "skip=-1"]
)
def test_route_rejects_invalid_query(query):
    assert _client().get(f"/admin/catalog/removed-medications?{query}").status_code == 422


def test_route_is_admin_only():
    assert _client(is_admin=False).get("/admin/catalog/removed-medications").status_code == 403


def test_user_medication_has_catalog_status():
    """A removed catalog entry still shows as the patient's active medication (QD-36, AC2)."""
    from datetime import UTC, datetime
    from decimal import Decimal

    from drugtime.modules.medication.adapters.inbound.schemas import UserMedication
    from drugtime.modules.medication.domain.user_medication import (
        DosingMode,
        MedicationInfo,
        UserMedicationRecord,
        UserMedicationView,
    )

    removed_at = datetime(2026, 12, 10, 1, 0, tzinfo=UTC)
    record = UserMedicationRecord(
        id=42,
        user_id=uuid4(),
        medication_id=1007,
        dosing_mode=DosingMode.AS_NEEDED,
        quantity_per_dose=Decimal("1"),
        doses_per_day=3,
        intake_timing=None,
        stock_quantity=None,
        has_interaction_data=True,
        ended_at=None,
        schedules=(),
    )
    info = MedicationInfo(
        1007,
        "Amlodipin 5mg",
        "5 mg",
        "Viên nén",
        True,
        catalog_status="rut_so_dang_ky",
        catalog_removed_at=removed_at,
    )
    body = UserMedication.from_view(UserMedicationView(record, info)).model_dump(mode="json")
    assert body["status"] == "active"
    assert body["medication"]["catalog_status"] == "rut_so_dang_ky"
    assert body["medication"]["catalog_removed_at"].startswith("2026-12-10T08:00:00")
