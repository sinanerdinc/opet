"""Resolving user input (plate codes, names, district codes) to Opet entities."""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence

from opet.errors import DistrictNotFoundError, ProvinceNotFoundError
from opet.models import District, Province

_FOLD = str.maketrans(
    {"ı": "i", "ş": "s", "ğ": "g", "ü": "u", "ö": "o", "ç": "c", "â": "a", "î": "i", "û": "u"}
)
_DISTRICT_CODE = re.compile(r"^\d{6}$")


def normalize(text: str) -> str:
    """Case- and diacritic-insensitive key for Turkish names.

    ``"İSTANBUL ANADOLU"``, ``"istanbul anadolu"`` and ``"Istanbul-Anadolu"``
    all normalize to ``"istanbul anadolu"``.
    """
    text = text.replace("İ", "i").replace("I", "ı").lower().translate(_FOLD)
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return text.strip()


def is_district_code(value: str) -> bool:
    return bool(_DISTRICT_CODE.match(value.strip()))


def province_code_of_district(district_code: str) -> int:
    """Opet district codes start with their province code: ``934021`` -> 934."""
    return int(district_code[:3])


def resolve_provinces(query: str | int, provinces: Sequence[Province]) -> list[Province]:
    """Return every province matching ``query``.

    ``query`` may be a plate code (``34`` matches both Istanbul sides), an Opet
    code (``934``) or a (partial) name (``"avrupa"``, ``"izmir"``).
    """
    raw = str(query).strip()
    if not raw:
        raise ProvinceNotFoundError("Province must not be empty.")
    if raw.isdigit():
        number = int(raw)
        # 1..81 are plate codes (34 -> both Istanbul sides); larger numbers are Opet codes.
        if number < 100:
            matches = [p for p in provinces if p.plate == number]
        else:
            matches = [p for p in provinces if p.code == number]
    else:
        key = normalize(raw)
        matches = [p for p in provinces if normalize(p.name) == key]
        if not matches:
            matches = [p for p in provinces if key in normalize(p.name)]
    if not matches:
        raise ProvinceNotFoundError(f"No province matches {raw!r}.")
    return sorted(matches, key=lambda p: p.code)


def resolve_district(query: str, districts: Iterable[District]) -> District:
    """Find a single district by 6-digit code or (partial) name."""
    raw = query.strip()
    candidates = list(districts)
    if is_district_code(raw):
        for d in candidates:
            if d.code == raw:
                return d
        raise DistrictNotFoundError(f"No district with code {raw!r}.")
    key = normalize(raw)
    exact = [d for d in candidates if normalize(d.name) == key]
    if len(exact) == 1:
        return exact[0]
    partial = exact or [d for d in candidates if key in normalize(d.name)]
    if len(partial) == 1:
        return partial[0]
    if not partial:
        raise DistrictNotFoundError(f"No district matches {raw!r}.")
    names = ", ".join(f"{d.name} ({d.code})" for d in partial)
    raise DistrictNotFoundError(f"{raw!r} is ambiguous: {names}. Use the district code.")


def filter_products(product: str | None) -> str | None:
    """Normalized product filter key (matches code, short name or name)."""
    return normalize(product) if product else None


def product_matches(key: str | None, code: str, name: str, short_name: str | None) -> bool:
    if key is None:
        return True
    if normalize(code) == key or (short_name and normalize(short_name) == key):
        return True
    return key in normalize(name)
