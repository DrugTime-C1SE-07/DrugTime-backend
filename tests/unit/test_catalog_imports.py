"""Hồi quy merge fa426ce: repository/service của catalog mất tên mà code còn dùng."""

import importlib

from drugtime.modules.catalog import repository


def test_catalog_modules_import_without_name_errors():
    for name in (
        "drugtime.modules.catalog.repository",
        "drugtime.modules.catalog.service",
        "drugtime.modules.catalog.api",
    ):
        importlib.import_module(name)


def test_next_status_keeps_the_four_qd36_cases():
    sql = repository._NEXT_STATUS
    assert "medications.catalog_status = 'active' THEN 'active'" in sql
    assert "EXCLUDED.catalog_status = 'rut_so_dang_ky' THEN 'rut_so_dang_ky'" in sql
    assert "medications.catalog_status = 'admin_go' THEN 'admin_go'" in sql
    assert sql.endswith("ELSE 'active'::catalog_status END")


def test_repository_exposes_methods_used_by_callers():
    for method in ("is_pending_review", "active_refs", "apply_removals", "finish_run_pending"):
        assert callable(getattr(repository.CatalogSyncRepository, method))
