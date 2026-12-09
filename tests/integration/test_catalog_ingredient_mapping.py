"""Catalog sync links DAV medications to active ingredients.

Regression: DAV 'Ceflox-500' (raw 'Ciprofloxacin Hydrochloride') had no link, so the interaction
check skipped it and Maninil + Ceflox never warned.
"""

from uuid import uuid4

from sqlalchemy import text

from drugtime.modules.catalog.repository import CatalogSyncRepository
from drugtime.shared.db import SqlUnitOfWork

SOURCE = "dav_drugbank"


def _links(db, med_id: int) -> set[int]:
    return set(
        db.execute(
            text(
                "SELECT active_ingredient_id FROM medication_active_ingredients "
                "WHERE medication_id = :m"
            ),
            {"m": med_id},
        ).scalars()
    )


def _ingredient(db, name: str) -> int:
    return db.execute(
        text(
            "INSERT INTO active_ingredients (standard_name, role) "
            "VALUES (:n, 'dieu_tri_benh_nen') RETURNING id"
        ),
        {"n": name},
    ).scalar_one()


def _medication(db, raw: str) -> int:
    return db.execute(
        text(
            "INSERT INTO medications (name, raw_active_ingredient, source, source_ref) "
            "VALUES (:n, :raw, :s, :ref) RETURNING id"
        ),
        {"n": f"Test {raw}", "raw": raw, "s": SOURCE, "ref": f"test-{uuid4()}"},
    ).scalar_one()


def test_map_ingredients_links_dav_text_and_follows_text_changes(db):
    tag = f"t{uuid4().hex[:8]}z"  # own word, so it never ends in "e" or a salt word
    gli = _ingredient(db, f"{tag} Glibenclamid")
    cip = _ingredient(db, f"{tag} Ciprofloxacin")
    single = _medication(db, f"{tag} Ciprofloxacin Hydrochloride 500 mg")
    combo = _medication(db, f"{tag} Glibenclamide; {tag} Ciprofloxacin")
    unknown = _medication(db, f"{tag} Glibenclamide; {tag} Bufexamac")
    repo = CatalogSyncRepository()

    repo.map_ingredients(SqlUnitOfWork(db), SOURCE)

    assert _links(db, single) == {cip}
    assert _links(db, combo) == {gli, cip}
    assert _links(db, unknown) == set()  # partial match never links

    db.execute(
        text("UPDATE medications SET raw_active_ingredient = :r WHERE id = :m"),
        {"r": f"{tag} Glibenclamid", "m": single},
    )
    repo.map_ingredients(SqlUnitOfWork(db), SOURCE)
    repo.map_ingredients(SqlUnitOfWork(db), SOURCE)  # idempotent

    assert _links(db, single) == {gli}
    assert _links(db, combo) == {gli, cip}
