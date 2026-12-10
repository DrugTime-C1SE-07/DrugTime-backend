"""Public facade of the catalog module."""

from collections.abc import Callable
from datetime import datetime

from fastapi import APIRouter

from drugtime.modules.catalog.adapters.inbound.allergens_http import router as _allergens_router
from drugtime.modules.catalog.adapters.inbound.conditions_http import router as _conditions_router
from drugtime.modules.catalog.adapters.inbound.http import router as _catalog_router
from drugtime.modules.catalog.adapters.inbound.ocr_match_http import router as _ocr_match_router
from drugtime.modules.catalog.adapters.outbound.job_queue import enqueue_sync
from drugtime.modules.catalog.adapters.outbound.sql_active_ingredients import SqlActiveIngredients
from drugtime.modules.catalog.adapters.outbound.sql_allergens import SqlAllergens
from drugtime.modules.catalog.adapters.outbound.sql_catalog import SqlCatalog
from drugtime.modules.catalog.adapters.outbound.sql_conditions import SqlConditions
from drugtime.modules.catalog.application.get_medication_detail import (
    get_medication_detail as _get_medication_detail,
)
from drugtime.modules.catalog.application.list_active_ingredients import normalize_query
from drugtime.modules.catalog.application.lookup_ocr_candidates import (
    lookup_ocr_candidates as _lookup_ocr_candidates,
)
from drugtime.modules.catalog.application.normalize_ocr import normalize_ocr_text
from drugtime.modules.catalog.application.scheduling import is_sync_due
from drugtime.modules.catalog.application.search_medications import (
    search_medications as _search_medications,
)
from drugtime.modules.catalog.domain.allergen import Allergen
from drugtime.modules.catalog.domain.catalog_index import (
    MatchKind,
    MatchSource,
    NormalizedOcrText,
    OcrCatalogCandidate,
    OcrCatalogCluster,
    OcrCatalogLookup,
    OcrCluster,
    OcrLine,
    QueryCoverage,
    StrengthEvidence,
    StrengthOccurrence,
    StrengthStatus,
    StrengthValue,
)
from drugtime.modules.catalog.domain.condition import Condition
from drugtime.modules.catalog.domain.medication import (
    CatalogMedication,
    CatalogMedicationDetail,
    CatalogStatus,
    PendingRemovalAlert,
)
from drugtime.modules.catalog.repository import CatalogSyncRepository
from drugtime.shared.clock import now
from drugtime.shared.uow import UnitOfWork

__all__ = [
    "MatchKind",
    "MatchSource",
    "OcrCatalogCandidate",
    "OcrCatalogCluster",
    "OcrCatalogLookup",
    "OcrCluster",
    "OcrLine",
    "QueryCoverage",
    "StrengthEvidence",
    "StrengthOccurrence",
    "StrengthValue",
    "NormalizedOcrText",
    "StrengthStatus",
    "lookup_ocr_candidates",
    "normalize_ocr_text",
    "Condition",
    "Allergen",
    "active_allergen_ids",
    "allergen_labels",
    "list_active_allergens",
    "get_condition",
    "condition_names",
    "CatalogMedication",
    "CatalogStatus",
    "list_removed_medications",
    "PendingRemovalAlert",
    "pending_removal_alerts",
    "mark_removal_notified",
    "CatalogMedicationDetail",
    "existing_ingredient_ids",
    "get_medication",
    "get_medication_detail",
    "ingredient_ids_matching",
    "ingredient_ids_of_medication",
    "ingredient_names",
    "router",
    "search_medications",
    "sync_if_due",
]

router = APIRouter()
router.include_router(_catalog_router)
router.include_router(_ocr_match_router)
router.include_router(_conditions_router)
router.include_router(_allergens_router)


def lookup_ocr_candidates(uow: UnitOfWork, normalized: NormalizedOcrText) -> OcrCatalogLookup:
    """Use a fresh UoW/read transaction per invocation; no snapshot is cached here."""
    return _lookup_ocr_candidates(uow, normalized, SqlCatalog())


def get_condition(uow: UnitOfWork, condition_id: int) -> Condition | None:
    return SqlConditions().get(uow, condition_id)


def condition_names(uow: UnitOfWork, ids: list[int]) -> dict[int, str]:
    return SqlConditions().names(uow, ids)


def conditions_by_id(uow: UnitOfWork, ids: list[int]) -> dict[int, Condition]:
    """Catalog rows (name and category) for the given ids; missing ids are absent."""
    return SqlConditions().get_many(uow, ids)


def list_active_allergens(uow: UnitOfWork) -> list[Allergen]:
    """Active allergen catalog in display order (drug, then food)."""
    return SqlAllergens().list_active(uow)


def active_allergen_ids(uow: UnitOfWork, ids: list[str]) -> set[str]:
    """The ids in `ids` that are active catalog entries."""
    return SqlAllergens().active_ids(uow, ids)


def allergen_labels(uow: UnitOfWork, ids: list[str]) -> dict[str, Allergen]:
    """Catalog entries by id, retired ones included; unknown ids are omitted."""
    return SqlAllergens().labels(uow, ids)


def get_medication(
    uow: UnitOfWork, medication_id: int, *, include_deleted: bool = False
) -> CatalogMedication | None:
    return SqlCatalog().get_medication(uow, medication_id, include_deleted=include_deleted)


def list_removed_medications(
    uow: UnitOfWork, status: CatalogStatus | None, skip: int, limit: int
) -> tuple[list[dict], int]:
    """Removed catalog entries (admin rows, newest removal first) and their total."""
    return SqlCatalog().list_removed(uow, status, skip, limit)


def pending_removal_alerts(uow: UnitOfWork, limit: int) -> list[PendingRemovalAlert]:
    """Worker: removed entries still to notify, locked until the caller's commit."""
    return SqlCatalog().pending_removal_alerts(uow, limit)


def mark_removal_notified(uow: UnitOfWork, medication_id: int) -> None:
    SqlCatalog().mark_removal_notified(uow, medication_id)


def search_medications(uow: UnitOfWork, query: str, limit: int) -> list[CatalogMedication]:
    """Tìm thuốc trong danh mục theo chuỗi tìm và giới hạn kết quả."""
    return _search_medications(uow, query, limit, SqlCatalog())


def get_medication_detail(uow: UnitOfWork, medication_id: int) -> CatalogMedicationDetail:
    """Chi tiết thuốc trong danh mục (gồm thuốc đã xóa mềm)."""
    return _get_medication_detail(uow, medication_id, SqlCatalog())


def existing_ingredient_ids(uow: UnitOfWork, ids: list[int]) -> set[int]:
    """Các id trong `ids` có trong bảng hoạt chất."""
    return SqlActiveIngredients().existing_ids(uow, ids)


def ingredient_names(uow: UnitOfWork, ids: list[int]) -> dict[int, str]:
    """Tên chuẩn theo id hoạt chất; id không tồn tại bị bỏ qua."""
    return SqlActiveIngredients().names(uow, ids)


def ingredient_ids_matching(uow: UnitOfWork, q: str) -> list[int]:
    """Id hoạt chất có tên chuẩn hoặc alias chứa `q` (không phân biệt hoa thường)."""
    escaped = normalize_query(q)
    return [] if escaped is None else SqlActiveIngredients().ids_matching(uow, escaped)


def ingredient_ids_of_medication(uow: UnitOfWork, medication_id: int) -> list[int]:
    """Id các hoạt chất của một thuốc trong danh mục; rỗng nếu thuốc không có hoặc chưa ánh xạ."""
    return SqlActiveIngredients().ids_of_medication(uow, medication_id)


def sync_if_due(
    uow_factory,
    *,
    repository: CatalogSyncRepository | None = None,
    enqueue: Callable[..., str] = enqueue_sync,
    now_fn: Callable[[], datetime] = now,
) -> str | None:
    """Enqueue the DAV synchronization task when its seven-day interval is due."""
    source = "dav_drugbank"
    repository = repository or CatalogSyncRepository()
    with uow_factory() as uow:
        # A held run blocks new syncs until an admin decides it (QD-36).
        if repository.is_running(uow, source) or repository.is_pending_review(uow, source):
            return None
        last_success_at = repository.latest_success_at(uow, source)

    if not is_sync_due(last_success_at, now_fn()):
        return None
    return enqueue(source, triggered_by="scheduler")
