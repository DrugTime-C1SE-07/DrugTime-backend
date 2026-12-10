"""Kiểm tra tương tác thuốc–thức ăn cho thuốc ứng viên / danh mục (PB25, Task 4.06).

Thứ tự: PEP (ghi access_logs kể cả chính chủ) → xác định danh sách thuốc danh mục →
đọc danh mục & hoạt chất (422 nếu không tồn tại) → quy tắc hiện hành → đánh giá tất định (CD7).
"""

from uuid import UUID

from drugtime.modules.access import api as access
from drugtime.modules.access.domain.rules import Action, Scope
from drugtime.modules.interaction.application.lookup_food_interactions import (
    CatalogMedicationReader,
    FoodRuleReader,
    IngredientReader,
    PatientMedicationReader,
)
from drugtime.modules.interaction.domain.food_evaluator import (
    FoodCheckMedication,
    FoodReport,
    MedicationSummary,
    evaluate_food,
)
from drugtime.shared.errors import DomainError
from drugtime.shared.uow import UnitOfWork

CATALOG_MEDICATION_NOT_FOUND = "catalog_medication_not_found"


def check_food_interactions(
    uow: UnitOfWork,
    *,
    caller_id: UUID,
    caller_is_admin: bool,
    patient_id: UUID,
    candidate_medication_id: int | None = None,
    medication_ids: list[int] | None = None,
    medications: PatientMedicationReader,
    catalog: CatalogMedicationReader,
    ingredients: IngredientReader,
    rules: FoodRuleReader,
) -> FoodReport:
    """Kiểm tra tương tác thuốc–thức ăn cho ứng viên, danh sách thuốc, hoặc thuốc đang dùng."""
    # Kiểm quyền qua PEP trước mọi lần đọc; người không có quyền nhận 403, không bao giờ lộ 422.
    access.authorize(
        uow,
        caller_id=caller_id,
        caller_is_admin=caller_is_admin,
        patient_id=patient_id,
        scope=Scope.INTERACTIONS,
        action=Action.READ,
        audit_self=True,
    )

    raw_ids: list[int] = []
    if candidate_medication_id is not None:
        raw_ids.append(candidate_medication_id)
    if medication_ids:
        raw_ids.extend(medication_ids)
    # Danh sách rỗng coi như không truyền, giống kiểm tra thuốc–thuốc.
    if candidate_medication_id is None and not medication_ids:
        raw_ids.extend(ref.medication_id for ref in medications.active(uow, patient_id))

    unique_ids = list(dict.fromkeys(raw_ids))
    if not unique_ids:
        return evaluate_food([], [], {})

    checks: list[FoodCheckMedication] = []
    all_ingredients: set[int] = set()
    for med_id in unique_ids:
        info = catalog.get(uow, med_id)
        if info is None:
            raise DomainError(CATALOG_MEDICATION_NOT_FOUND)
        ingredient_ids = tuple(ingredients.ids_of_medication(uow, med_id))
        all_ingredients.update(ingredient_ids)
        checks.append(
            FoodCheckMedication(
                user_medication_id=0,
                medication=MedicationSummary(
                    id=info.id,
                    name=info.name,
                    active_ingredient=info.active_ingredient,
                    strength_text=info.strength_text,
                    dosage_form=info.dosage_form,
                    catalog_status=info.catalog_status.value,
                    catalog_removed_at=info.catalog_removed_at,
                ),
                is_active=True,
                ingredient_ids=ingredient_ids,
            )
        )

    ids = sorted(all_ingredients)
    names = ingredients.names(uow, ids) if ids else {}
    found = rules.active_rules_for_ingredients(uow, ids) if ids else []
    return evaluate_food(checks, found, names)
