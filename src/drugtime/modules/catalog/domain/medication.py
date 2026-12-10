from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum


class CatalogStatus(StrEnum):
    """Why a catalog entry can or cannot be selected for new treatment (QD-36)."""

    ACTIVE = "active"
    RUT_SO_DANG_KY = "rut_so_dang_ky"  # the source withdrew the registration number
    KHONG_CON_TRONG_NGUON = "khong_con_trong_nguon"  # missing from the latest full sync
    ADMIN_GO = "admin_go"  # removed by an admin


@dataclass(frozen=True)
class PendingRemovalAlert:
    """A removed entry whose patients have not been notified yet."""

    id: int
    name: str
    removed_at: datetime


@dataclass(frozen=True)
class CatalogMedication:
    """Thông tin hiển thị của một thuốc trong danh mục (phục vụ tìm kiếm K04, Mobile)."""

    id: int
    name: str
    strength_text: str | None
    dosage_form: str | None
    has_active_ingredients: bool  # False = chưa đủ dữ liệu để kiểm tương tác
    active_ingredient: str | None = None  # medications.raw_active_ingredient, chỉ để hiển thị
    # Required keywords, so a query that forgets the removal state fails instead of
    # reporting a removed medication as active.
    catalog_status: CatalogStatus = field(kw_only=True)
    catalog_removed_at: datetime | None = field(kw_only=True)


@dataclass(frozen=True)
class CatalogMedicationDetail:
    """Thông tin danh mục cho màn "Thông tin thuốc" của Mobile (GET /catalog/medications/{id}).

    Chỉ dữ liệu đã có trong danh mục; không có công dụng, liều tối đa hay cảnh báo."""

    id: int
    name: str
    active_ingredient: str | None
    strength_text: str | None
    dosage_form: str | None
    manufacturer_name: str | None
    manufacturer_country: str | None
    packaging_spec: str | None
    source: str | None
    catalog_status: CatalogStatus
    catalog_removed_at: datetime | None


@dataclass(frozen=True, slots=True)
class Medication:
    """Chi tiết đầy đủ của một bản ghi thuốc (Admin CRUD PB04)."""

    id: int
    name: str
    raw_active_ingredient: str | None = None
    strength_text: str | None = None
    dosage_form: str | None = None
    manufacturer_name: str | None = None
    manufacturer_country: str | None = None
    packaging_spec: str | None = None
    source: str | None = None
    source_ref: str | None = None
    deleted_at: str | None = None
