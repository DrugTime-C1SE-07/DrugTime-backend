"""Registry CI của health route mới; test hành vi PEP nằm ở unit/integration.

Metadata không cấp quyền: registry bắt route khai báo cả identity và scope/audit,
còn test use case/HTTP kiểm thứ tự PEP, fail-closed và audit commit trước response.
"""

import pytest
from fastapi import routing
from fastapi.security import HTTPBearer

from drugtime.main import create_app
from drugtime.modules.identity import api as identity

# (scope, operationId, audit_self): ghi liều và checkpoint chính chủ không ghi access_logs khi
# được phép (theo PEP chung); đọc lịch sử thì có (3.23).
PROTECTED_HEALTH_ROUTES = {
    ("GET", "/profile/health-setup"): ("ho_so_suc_khoe", "getOwnHealthSetup", True),
    ("PUT", "/profile/health-setup"): ("ho_so_suc_khoe", "replaceOwnHealthSetupSteps", True),
    ("GET", "/patients/{patient_id}/schedules"): (
        "danh_sach_thuoc",
        "listPatientSchedules",
        False,
    ),
    ("GET", "/patients/{patient_id}/medications"): (
        "danh_sach_thuoc",
        "listLinkedPatientMedications",
        True,
    ),
    ("GET", "/patients/{patient_id}/medications/{id}"): (
        "danh_sach_thuoc",
        "getLinkedPatientMedication",
        True,
    ),
    ("GET", "/patients/{patient_id}/catalog/medications"): (
        "danh_sach_thuoc",
        "searchPatientCatalogMedications",
        True,
    ),
    ("GET", "/patients/{patient_id}/catalog/medications/{id}"): (
        "danh_sach_thuoc",
        "getPatientCatalogMedication",
        True,
    ),
    ("POST", "/patients/{patient_id}/dose-reminders"): (
        "lich_su_tuan_thu",
        "sendPatientDoseReminder",
        True,
    ),
    ("GET", "/patients/{patient_id}/dose-reminders/status"): (
        "lich_su_tuan_thu",
        "getPatientDoseReminderState",
        True,
    ),
    ("GET", "/dose-reminders/received"): ("lich_su_tuan_thu", "listReceivedDoseReminders", True),
    ("GET", "/dose-reminders/received/{id}"): ("lich_su_tuan_thu", "getReceivedDoseReminder", True),
    ("PATCH", "/dose-reminders/received/{id}"): (
        "lich_su_tuan_thu",
        "updateReceivedDoseReminder",
        True,
    ),
    ("GET", "/family/patients"): (
        "danh_sach_benh_nhan_lien_ket",
        "listMyLinkedPatients",
        False,
    ),
    ("GET", "/adherence"): ("lich_su_tuan_thu", "getAdherenceHistory", True),
    ("POST", "/doses/batch"): ("lich_su_tuan_thu", "confirmDoseBatch", False),
    ("POST", "/doses/sync-checkpoints"): ("lich_su_tuan_thu", "recordDoseSyncCheckpoint", False),
    # Task 4.05: tra cứu thực phẩm; kiểm tra thuốc-thuốc 4.02 được đăng ký bổ sung (G15).
    ("GET", "/patients/{patient_id}/food-interactions"): (
        "canh_bao_tuong_tac",
        "listPatientFoodInteractions",
        True,
    ),
    ("POST", "/patients/{patient_id}/food-interaction-checks"): (
        "canh_bao_tuong_tac",
        "checkPatientFoodInteractions",
        True,
    ),
    ("POST", "/patients/{patient_id}/interaction-checks"): (
        "canh_bao_tuong_tac",
        "checkPatientInteractions",
        True,
    ),
    # Task 4.26 + 6.14: gợi ý bữa ăn (chính chủ và người thân đọc qua Action.READ),
    # ghi log cả chính chủ.
    ("POST", "/patients/{patient_id}/meal-suggestions"): (
        "goi_y_bua_an",
        "createMealSuggestions",
        True,
    ),
    # Task 6.14: người thân đọc hồ sơ dị ứng/bệnh nền của người bệnh (Action.READ).
    ("GET", "/patients/{patient_id}/health-setup"): (
        "ho_so_suc_khoe",
        "getPatientHealthSetup",
        True,
    ),
}


def dependencies(node):
    yield node.call
    for child in node.dependencies:
        yield from dependencies(child)


def api_routes(app):
    # New FastAPI keeps include_router branches deferred. Its public iterator
    # yields effective contexts; older versions expose flattened APIRoutes.
    iterator = getattr(routing, "iter_route_contexts", iter)
    return [route for route in iterator(app.routes) if hasattr(route, "dependant")]


@pytest.mark.parametrize("method,path", PROTECTED_HEALTH_ROUTES)
def test_adherence_health_route_registered_with_bearer_identity_and_scope(method, path):
    app = create_app()
    matches = [r for r in api_routes(app) if r.path == path and method in r.methods]
    assert len(matches) == 1
    route = matches[0]
    scope, operation, audit_self = PROTECTED_HEALTH_ROUTES[(method, path)]
    assert route.openapi_extra["x-health-scope"] == scope
    assert route.openapi_extra["x-health-audit-self"] is audit_self
    calls = list(dependencies(route.dependant))
    assert identity.current_user in calls
    assert any(isinstance(call, HTTPBearer) and call.scheme_name == "bearerAuth" for call in calls)
    op = app.openapi()["paths"][path][method.lower()]
    assert op["operationId"] == operation and op["security"] == [{"bearerAuth": []}]


def test_scoped_health_routes_have_registry_entries():
    app = create_app()
    declared = {
        (method, route.path)
        for route in api_routes(app)
        if (route.openapi_extra or {}).get("x-health-scope")
        for method in route.methods
    }
    assert declared == set(PROTECTED_HEALTH_ROUTES)


@pytest.mark.parametrize("path", ["/data-deletion-requests", "/data-deletion-requests/otp"])
def test_deletion_routes_require_mobile_identity(path):
    app = create_app()
    (route,) = [r for r in api_routes(app) if r.path == path and "POST" in r.methods]
    assert identity.current_mobile_user in list(dependencies(route.dependant))
    assert app.openapi()["paths"][path]["post"]["security"] == [{"bearerAuth": []}]
