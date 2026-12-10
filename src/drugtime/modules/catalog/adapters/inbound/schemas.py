"""Catalog HTTP response schemas, matching api_contract/openapi.json."""

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

"""Schemas của catalog module:
1. Response của /catalog/medications (Mobile K04, khớp api_contract/openapi.json).
2. Request/Response của /admin/medications (Admin CRUD PB04).
"""

from pydantic import BaseModel, ConfigDict, Field, computed_field, model_validator

from drugtime.modules.catalog.domain.medication import (
    CatalogMedication,
    CatalogStatus,
)
from drugtime.modules.catalog.domain.medication import (
    CatalogMedicationDetail as DetailRecord,
)
from drugtime.modules.catalog.domain.sync_run import (
    CatalogSyncRun,
    CatalogSyncRunPage,
    CatalogSyncSource,
    CatalogSyncStatus,
    CatalogSyncTrigger,
)

# --- Mobile Catalog Search (K04) ---


class CatalogMedicationSummary(BaseModel):
    id: int
    name: str
    active_ingredient: str | None
    strength_text: str | None
    dosage_form: str | None
    catalog_status: CatalogStatus
    catalog_removed_at: datetime | None

    @classmethod
    def from_domain(cls, m: CatalogMedication) -> "CatalogMedicationSummary":
        return cls(
            id=m.id,
            name=m.name,
            active_ingredient=m.active_ingredient,
            strength_text=m.strength_text,
            dosage_form=m.dosage_form,
            catalog_status=m.catalog_status,
            catalog_removed_at=m.catalog_removed_at,
        )


class CatalogMedicationDetail(BaseModel):
    """`CatalogMedicationDetail` của contract (GET /catalog/medications/{id})."""

    model_config = ConfigDict(extra="forbid")

    id: int
    name: str
    active_ingredient: str | None
    strength_text: str | None
    dosage_form: str | None
    manufacturer_name: str | None
    manufacturer_country: str | None
    packaging_spec: str | None
    source: Literal["dav_drugbank", "qd_5948", "duoc_thu_qg"] | None
    catalog_status: CatalogStatus
    catalog_removed_at: datetime | None

    @classmethod
    def from_domain(cls, m: DetailRecord) -> "CatalogMedicationDetail":
        return cls(
            id=m.id,
            name=m.name,
            active_ingredient=m.active_ingredient,
            strength_text=m.strength_text,
            dosage_form=m.dosage_form,
            manufacturer_name=m.manufacturer_name,
            manufacturer_country=m.manufacturer_country,
            packaging_spec=m.packaging_spec,
            source=m.source,
            catalog_status=m.catalog_status,
            catalog_removed_at=m.catalog_removed_at,
        )


class CatalogMedicationList(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[CatalogMedicationSummary] = Field(max_length=50)


class CatalogSyncReviewer(BaseModel):
    """`AdminRef` of the contract."""

    model_config = ConfigDict(extra="forbid")

    id: UUID
    email: str | None


class CatalogSyncRunSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: int
    source: CatalogSyncSource
    started_at: datetime
    finished_at: datetime | None
    status: CatalogSyncStatus
    records_inserted: int = Field(ge=0)
    records_updated: int = Field(ge=0)
    records_failed: int = Field(ge=0)
    error_details: dict[str, Any] | None
    triggered_by: CatalogSyncTrigger
    pending_removal_count: int | None = Field(ge=0)
    reviewed_by: CatalogSyncReviewer | None
    reviewed_at: datetime | None
    review_note: str | None

    @classmethod
    def from_domain(cls, run: CatalogSyncRun) -> "CatalogSyncRunSummary":
        skip = ("reviewed_by", "reviewer_email")
        fields = {k: v for k, v in run.__dict__.items() if k not in skip}
        reviewer = (
            None
            if run.reviewed_by is None
            else CatalogSyncReviewer(id=run.reviewed_by, email=run.reviewer_email)
        )
        return cls(**fields, reviewed_by=reviewer)


class CatalogSyncRunList(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[CatalogSyncRunSummary]
    total: int = Field(ge=0)
    limit: int = Field(ge=1, le=100)
    offset: int = Field(ge=0)

    @classmethod
    def from_domain(cls, page: CatalogSyncRunPage) -> "CatalogSyncRunList":
        return cls(
            items=[CatalogSyncRunSummary.from_domain(item) for item in page.items],
            total=page.total,
            limit=page.limit,
            offset=page.offset,
        )


class CatalogSyncTriggerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: Literal["dav_drugbank"] = "dav_drugbank"


class CatalogSyncRejectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=500)


class CatalogSyncTriggerResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    job_id: str = Field(min_length=1)
    source: CatalogSyncSource
    status: Literal["queued"]
# --- Admin Catalog CRUD (PB04) ---


class MedicationBase(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    raw_active_ingredient: str | None = Field(default=None, max_length=500)
    strength_text: str | None = Field(default=None, max_length=100)
    dosage_form: str | None = Field(default=None, max_length=100)
    manufacturer_name: str | None = Field(default=None, max_length=255)
    manufacturer_country: str | None = Field(default=None, max_length=100)
    packaging_spec: str | None = Field(default=None, max_length=255)
    source: str | None = Field(default=None, pattern="^(dav_drugbank|qd_5948|duoc_thu_qg)$")
    source_ref: str | None = Field(default=None, max_length=255)

    @model_validator(mode="after")
    def _source_pair(self) -> "MedicationBase":
        """source và source_ref phải cùng có giá trị hoặc cùng NULL (CHECK (source IS NULL)=(source_ref IS NULL))."""
        if (self.source is None) != (self.source_ref is None):
            raise ValueError("source and source_ref must both be null or both set")
        return self


class MedicationCreate(MedicationBase):
    pass


class MedicationUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    raw_active_ingredient: str | None = Field(default=None, max_length=500)
    strength_text: str | None = None
    dosage_form: str | None = None
    manufacturer_name: str | None = None
    manufacturer_country: str | None = None
    packaging_spec: str | None = None
    source: str | None = Field(default=None, pattern="^(dav_drugbank|qd_5948|duoc_thu_qg)$")
    source_ref: str | None = None

    @model_validator(mode="after")
    def _source_pair(self) -> "MedicationUpdate":
        if self.source is not None or self.source_ref is not None:
            if (self.source is None) != (self.source_ref is None):
                raise ValueError("source and source_ref must both be null or both set")
        return self


class MedicationResponse(MedicationBase):
    id: int
    deleted_at: datetime | None = None
    catalog_status: CatalogStatus
    model_config = ConfigDict(from_attributes=True)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def catalog_removed_at(self) -> datetime | None:
        """When the entry stopped being selectable; the same instant as deleted_at."""
        return self.deleted_at


class MedicationListResponse(BaseModel):
    total: int
    items: list[MedicationResponse]


# --- Admin tra cứu hoạt chất (task 2.16) ---


class ActiveIngredientSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: int
    standard_name: str
    atc_code: str | None
    pharmacological_group: str | None
    aliases: list[str]


class ActiveIngredientPageOut(BaseModel):
    model_config = ConfigDict(extra="forbid", title="ActiveIngredientPage")

    items: list[ActiveIngredientSummary] = Field(max_length=100)
    total: int = Field(ge=0)

    @classmethod
    def from_domain(cls, page) -> "ActiveIngredientPageOut":  # page: ActiveIngredientPage
        return cls(
            items=[
                ActiveIngredientSummary(
                    id=i.id,
                    standard_name=i.standard_name,
                    atc_code=i.atc_code,
                    pharmacological_group=i.pharmacological_group,
                    aliases=i.aliases,
                )
                for i in page.items
            ],
            total=page.total,
        )
