import pytest

from drugtime.modules.catalog.domain.ingredient_matching import build_index, match_ingredients

GLIBENCLAMID, CIPRO, LOSARTAN, HCTZ, NACL, AMLODIPIN = 21, 10, 31, 25, 60, 2

INDEX = build_index(
    [
        (GLIBENCLAMID, "Glibenclamid"),
        (CIPRO, "Ciprofloxacin"),
        (LOSARTAN, "Losartan"),
        (HCTZ, "Hydroclorothiazid"),
        (NACL, "Natri clorid"),
        (AMLODIPIN, "Amlodipin"),
    ]
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # Cloud DB rows from the bug: DAV writes English INN, often with the salt.
        ("Glibenclamide", (GLIBENCLAMID,)),
        ("Ciprofloxacin Hydrochloride", (CIPRO,)),
        ("Ciprofloxacin hydroclorid", (CIPRO,)),
        ("Losartan kali; Hydrochlorothiazide", (LOSARTAN, HCTZ)),
        ("Losartan potassium 50mg + Hydroclorothiazid 12,5 mg", (LOSARTAN, HCTZ)),
        ("Amlodipin (dưới dạng Amlodipin besylat) 5 mg", (AMLODIPIN,)),
        ("Amlodipine besilate", (AMLODIPIN,)),
        ("Natri clorid 0,9%", (NACL,)),
        ("Losartan 50 mg/ Hydroclorothiazid 12,5 mg", (LOSARTAN, HCTZ)),
        ("Losartan và Hydroclorothiazid", (LOSARTAN, HCTZ)),
        ("GLIBENCLAMID, glibenclamide", (GLIBENCLAMID,)),
    ],
)
def test_matches_every_component(raw, expected):
    assert match_ingredients(raw, INDEX) == expected


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "",
        "5 mg",
        "Bufexamac",  # "Kem Cefloxac": unknown ingredient, never a near match to Ciprofloxacin
        "Ciproflox",
        "Losartan kali; Bufexamac",  # partial match must not map: engine would miss Bufexamac
        "Glibenclamid metformin",
    ],
)
def test_unmatched_or_partial_returns_none(raw):
    assert match_ingredients(raw, INDEX) is None


def test_digits_inside_a_name_are_not_a_strength():
    index = build_index([(7, "Vitamin B12")])

    assert match_ingredients("Vitamin B12 1000 mcg", index) == (7,)


def test_ambiguous_key_is_dropped():
    index = build_index([(1, "Glibenclamid"), (2, "Glibenclamide")])

    assert match_ingredients("Glibenclamid", index) is None


def test_alias_maps_to_its_ingredient():
    index = build_index([(38, "Paracetamol"), (38, "Acetaminophen")])

    assert match_ingredients("Acetaminophen 500 mg", index) == (38,)
