"""Reading a country out of what an ERP holds (#3976).

An ERP stores a country as whatever its user typed or picked: a full name, a
local name, a two- or three-letter code, sometimes the numeric one. A connector
that has to state a country as a code reads it through :func:`country_code`.
It answers ``None`` for a value it does not recognise. It never guesses from
the first two letters: that is how "Germany" became Georgia.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Any

#: Everyday names the ISO lists do not carry.
COUNTRY_ALIASES: dict[str, str] = {
    "uae": "AE",
    "emirates": "AE",
    "ksa": "SA",
    "uk": "GB",
    "england": "GB",
    "great britain": "GB",
    "holland": "NL",
    "the netherlands": "NL",
    "korea": "KR",
    "usa": "US",
    "italia": "IT",
    "españa": "ES",
    "deutschland": "DE",
    "türkiye": "TR",
}


@lru_cache(maxsize=512)
def _iso_lookup(key: str) -> str | None:
    """*key* looked up in the ISO 3166-1 lists: alpha-2, alpha-3, numeric and official names."""
    import pycountry  # imported here: only a connector that reads countries needs the library

    try:
        return pycountry.countries.lookup(key).alpha_2
    except LookupError:
        return None


def country_code(value: Any) -> str | None:
    """*value* as an ISO 3166-1 alpha-2 code, or ``None`` when it names no country.

    Accepts a full name (``"United Arab Emirates"``), an everyday alias
    (``"UAE"``, ``"UK"``), alpha-3 (``"ARE"``), numeric (``"276"``) and a code
    that is already alpha-2. Case and surrounding spaces do not matter.
    """
    if value is None:
        return None
    cleaned = (value if isinstance(value, str) else str(value)).strip()
    if not cleaned:
        return None
    key = cleaned.lower()
    return COUNTRY_ALIASES.get(key) or _iso_lookup(key)


__all__ = ["COUNTRY_ALIASES", "country_code"]
