"""Deterministic mapping from a catalog's free-text active ingredient to active_ingredients ids.

No fuzzy matching and no LLM (CD7): a wrong link would produce a wrong interaction result,
so a medication is mapped only when every listed component matches exactly one ingredient.
"""

import re
import unicodedata
from collections.abc import Iterable

# Salt, ester and hydrate words that do not change which ingredient the interaction rules see.
_SALT_WORDS = (
    "hydrochloride hydroclorid hcl hydrobromide hydrobromid kali potassium natri sodium "
    "calci calcium magnesi magnesium besylate besilate maleate fumarate mesylate mesilate "
    "tartrate succinate sulfate sulphate citrate acetate phosphate dipropionate valerate "
    "trihydrate monohydrate dihydrate hemihydrate sesquihydrate anhydrous khan"
)
_UNIT = r"(?:mg|mcg|µg|ug|g|ml|iu|ui|dv|%)"
# "5 mg", "12,5mg", "100 dv/ml", "5 mg/5 ml": removed before splitting on "/".
_STRENGTH = re.compile(
    rf"(?<![a-z0-9])\d[\d.,]*\s*{_UNIT}?(?:\s*/\s*(?:\d[\d.,]*\s*)?{_UNIT})?(?![a-z])"
)
_BRACKETS = re.compile(r"\([^)]*\)|\[[^\]]*\]")
_SEPARATORS = re.compile(r"[,;+/&]|\b(?:va|and|with|voi)\b")


def _fold(text: str) -> str:
    """Lowercase ASCII without Vietnamese diacritics."""
    folded = unicodedata.normalize("NFD", text.lower().replace("đ", "d"))
    return "".join(c for c in folded if not unicodedata.combining(c))


def _word_key(word: str) -> str:
    word = word.replace("ph", "f").replace("ch", "c")
    return word[:-1] if len(word) > 3 and word.endswith("e") else word


def ingredient_key(text: str) -> str:
    """Spelling-insensitive key, so English INN and Vietnamese spellings of one name collide.

    "Glibenclamide" / "Glibenclamid" and "Hydrochlorothiazide" / "Hydroclorothiazid" share a key.
    """
    return " ".join(_word_key(w) for w in re.sub(r"[^a-z0-9]+", " ", _fold(text)).split())


_SALT_KEYS = frozenset(_word_key(w) for w in _SALT_WORDS.split())


def build_index(names: Iterable[tuple[int, str]]) -> dict[str, int]:
    """Key -> ingredient id from (id, standard name or alias); keys shared by two ids drop out."""
    found: dict[str, set[int]] = {}
    for ingredient_id, name in names:
        key = ingredient_key(name)
        if key:
            found.setdefault(key, set()).add(ingredient_id)
    return {key: next(iter(ids)) for key, ids in found.items() if len(ids) == 1}


def match_ingredients(raw: str | None, index: dict[str, int]) -> tuple[int, ...] | None:
    """Ingredient ids for every component of `raw`, or None if any component is unmatched."""
    if not raw:
        return None
    text = _STRENGTH.sub(" ", _BRACKETS.sub(" ", _fold(raw)))
    components = [key for part in _SEPARATORS.split(text) if (key := ingredient_key(part))]
    if not components:
        return None
    ids: list[int] = []
    for component in components:
        ingredient_id = _match_component(component, index)
        if ingredient_id is None:
            return None
        if ingredient_id not in ids:
            ids.append(ingredient_id)
    return tuple(ids)


def _match_component(key: str, index: dict[str, int]) -> int | None:
    words = key.split()
    while words:
        candidate = " ".join(words)
        if candidate in index:
            return index[candidate]
        if len(words) == 1 or words[-1] not in _SALT_KEYS:
            return None
        words.pop()
    return None
