"""Adapter gọi module khác qua api.py (task 2.01)."""

from datetime import date, datetime
from uuid import UUID

from drugtime.modules.access import api as access
from drugtime.modules.catalog import api as catalog
from drugtime.modules.identity import api as identity
from drugtime.modules.medication.domain.health_setup import AllergenLabel
from drugtime.modules.medication.domain.user_condition import ConditionLabel, PersonalProfile
from drugtime.modules.medication.domain.user_medication import MedicationDetail, MedicationInfo
from drugtime.shared.errors import NotFound
from drugtime.shared.uow import UnitOfWork


class AccessGuardAdapter:
    def __init__(self, *, audit_self: bool = False) -> None:
        self._audit_self = audit_self

    def _authorize(
        self,
        uow: UnitOfWork,
        caller_id: UUID,
        caller_is_admin: bool,
        patient_id: UUID,
        action: access.Action,
    ) -> None:
        access.authorize(
            uow,
            caller_id=caller_id,
            caller_is_admin=caller_is_admin,
            patient_id=patient_id,
            scope=access.Scope.MEDICATIONS,
            action=action,
            audit_self=self._audit_self,
        )

    def authorize_read(
        self, uow: UnitOfWork, caller_id: UUID, caller_is_admin: bool, patient_id: UUID
    ) -> None:
        self._authorize(uow, caller_id, caller_is_admin, patient_id, access.Action.READ)

    def authorize_write(
        self, uow: UnitOfWork, caller_id: UUID, caller_is_admin: bool, patient_id: UUID
    ) -> None:
        self._authorize(uow, caller_id, caller_is_admin, patient_id, access.Action.WRITE)


class CatalogAdapter:
    def _to_medication_info(self, m: catalog.CatalogMedication) -> MedicationInfo:
        return MedicationInfo(
            id=m.id,
            name=m.name,
            strength_text=m.strength_text,
            dosage_form=m.dosage_form,
            has_active_ingredients=m.has_active_ingredients,
            active_ingredient=m.active_ingredient,
            catalog_status=m.catalog_status.value,
            catalog_removed_at=m.catalog_removed_at,
        )

    def get_medication(
        self, uow: UnitOfWork, medication_id: int, *, include_deleted: bool = False
    ) -> MedicationInfo | None:
        m = catalog.get_medication(uow, medication_id, include_deleted=include_deleted)
        return None if m is None else self._to_medication_info(m)

    def search_medications(
        self, uow: UnitOfWork, query: str, limit: int
    ) -> list[MedicationInfo]:
        return [self._to_medication_info(m) for m in catalog.search_medications(uow, query, limit)]

    def get_medication_detail(
        self, uow: UnitOfWork, medication_id: int
    ) -> MedicationDetail | None:
        try:
            d = catalog.get_medication_detail(uow, medication_id)
        except NotFound:
            return None
        return MedicationDetail(
            id=d.id,
            name=d.name,
            active_ingredient=d.active_ingredient,
            strength_text=d.strength_text,
            dosage_form=d.dosage_form,
            manufacturer_name=d.manufacturer_name,
            manufacturer_country=d.manufacturer_country,
            packaging_spec=d.packaging_spec,
            source=d.source,
            catalog_status=d.catalog_status.value,
            catalog_removed_at=d.catalog_removed_at,
        )


class RemovedCatalogAdapter:
    def list_removed(
        self, uow: UnitOfWork, status: str | None, skip: int, limit: int
    ) -> tuple[list[dict], int]:
        wanted = None if status is None else catalog.CatalogStatus(status)
        return catalog.list_removed_medications(uow, wanted, skip, limit)


class HealthProfileAccessAdapter:
    def authorize_setup(
        self,
        uow: UnitOfWork,
        user_id: UUID,
        is_admin: bool,
        *,
        writes: bool,
        rejected_owner_selector: bool,
        target_id: UUID,
    ) -> None:
        access.authorize(
            uow,
            caller_id=user_id,
            caller_is_admin=is_admin,
            patient_id=target_id,
            scope=access.Scope.HEALTH_PROFILE,
            action=access.Action.WRITE if writes else access.Action.READ,
            rejected_owner_selector=rejected_owner_selector,
        )

    def authorize_patient_read(
        self, uow: UnitOfWork, caller_id: UUID, is_admin: bool, patient_id: UUID
    ) -> None:
        access.authorize(
            uow,
            caller_id=caller_id,
            caller_is_admin=is_admin,
            patient_id=patient_id,
            scope=access.Scope.HEALTH_PROFILE,
            action=access.Action.READ,
        )

    def authorize_read(self, uow: UnitOfWork, user_id: UUID, is_admin: bool) -> None:
        access.authorize(
            uow,
            caller_id=user_id,
            caller_is_admin=is_admin,
            patient_id=user_id,
            scope=access.Scope.HEALTH_PROFILE,
            action=access.Action.READ,
        )

    def authorize_write(self, uow: UnitOfWork, user_id: UUID, is_admin: bool) -> None:
        access.authorize(
            uow,
            caller_id=user_id,
            caller_is_admin=is_admin,
            patient_id=user_id,
            scope=access.Scope.HEALTH_PROFILE,
            action=access.Action.WRITE,
        )


class IdentityProfileAdapter:
    def get(self, uow: UnitOfWork, user_id: UUID) -> PersonalProfile:
        profile = identity.get_profile(uow, user_id)
        return PersonalProfile(
            profile.full_name,
            profile.date_of_birth,
            profile.gender,
            profile.email,
            profile.phone_number,
        )

    def update(
        self,
        uow: UnitOfWork,
        user_id: UUID,
        *,
        full_name: str,
        date_of_birth: date,
        gender: str,
        email: str | None,
        phone_number: str | None = None,
        at: datetime,
    ) -> tuple[str | None, bool]:
        result = identity.update_profile(
            uow,
            user_id,
            full_name=full_name,
            date_of_birth=date_of_birth,
            gender=gender,
            email=email,
            phone_number=phone_number,
            at=at,
        )
        return result.previous_email, result.auth_email_changed


class ConditionCatalogAdapter:
    def active_allergen_ids(self, uow: UnitOfWork, ids: list[str]) -> set[str]:
        return catalog.active_allergen_ids(uow, ids)

    def allergen_labels(self, uow: UnitOfWork, ids: list[str]) -> dict[str, AllergenLabel]:
        return {
            allergen_id: AllergenLabel(item.id, item.category, item.name)
            for allergen_id, item in catalog.allergen_labels(uow, ids).items()
        }

    def get_name(self, uow: UnitOfWork, condition_id: int) -> str | None:
        condition = catalog.get_condition(uow, condition_id)
        return None if condition is None else condition.name

    def names(self, uow: UnitOfWork, ids: list[int]) -> dict[int, str]:
        return catalog.condition_names(uow, ids)

    def labels(self, uow: UnitOfWork, ids: list[int]) -> dict[int, ConditionLabel]:
        if not ids:
            return {}
        return {
            condition_id: ConditionLabel(item.name, item.category)
            for condition_id, item in catalog.conditions_by_id(uow, ids).items()
        }
