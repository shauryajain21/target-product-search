"""Parse common shopping intents into search filters."""

from __future__ import annotations

import re
from collections.abc import Iterable

AMOUNT = r"(\$)?\s*(\d+(?:\.\d+)?)(?:\s*(dollars?|usd|bucks))?"
UNITS = {
    "lbs",
    "lb",
    "oz",
    "inch",
    "inches",
    "in",
    "ft",
    "feet",
    "cm",
    "mm",
    "kg",
    "g",
    "years",
    "yr",
    "months",
    "mo",
    "pack",
    "pk",
    "count",
    "ct",
    "piece",
    "pcs",
    "person",
    "quart",
    "qt",
    "gallon",
    "gal",
    "watt",
    "w",
    "mah",
    "gb",
    "tb",
}
PRICE_PATTERNS = (
    (re.compile(rf"\bbetween\s+{AMOUNT}\s+and\s+{AMOUNT}\b", re.IGNORECASE), "range"),
    (re.compile(rf"(?<!\w){AMOUNT}\s*[-–]\s*{AMOUNT}(?!\w)", re.IGNORECASE), "range"),
    (re.compile(rf"\b(under|below|less than|up to)\s+{AMOUNT}\b", re.IGNORECASE), "max"),
    (re.compile(rf"\b(over|above|more than|at least)\s+{AMOUNT}\b", re.IGNORECASE), "min"),
)
RATING_PATTERNS = (
    re.compile(r"\b(?:at least\s+)?(\d(?:\.\d+)?)\s*\+\s*stars?\b", re.IGNORECASE),
    re.compile(r"\b(?:at least\s+)?(\d(?:\.\d+)?)\s+stars?(?:\s+and\s+up)?\b", re.IGNORECASE),
    re.compile(r"\bhighly rated\b", re.IGNORECASE),
)


def _bare_max_is_price(query: str, match: re.Match) -> bool:
    if match.group(1).casefold() not in {"under", "below", "less than"}:
        return False
    following = re.match(r"\s*([a-z][a-z0-9]*)\b", query[match.end() :], re.IGNORECASE)
    return following is None or following.group(1).casefold() not in UNITS


def parse(q: str, brands: Iterable[str]) -> tuple[str, dict, str | None, str | None]:
    """Return a cleaned query, inferred filters, sort intent, and brand boost."""
    clean = q
    filters: dict[str, object] = {}
    for pattern in RATING_PATTERNS:
        match = pattern.search(clean)
        if not match:
            continue
        filters["min_rating"] = 4.0 if "highly" in match.group(0).lower() else float(match.group(1))
        clean = clean[: match.start()] + " " + clean[match.end() :]
        break
    for pattern, kind in PRICE_PATTERNS:
        match = pattern.search(clean)
        if not match:
            continue
        if kind == "range":
            currency = any(match.group(index) for index in (1, 3, 4, 6))
            if not currency:
                continue
            values = [float(match.group(2)), float(match.group(5))]
            filters["min_price"], filters["max_price"] = min(values), max(values)
        else:
            currency = bool(match.group(2) or match.group(4))
            if not currency and (kind != "max" or not _bare_max_is_price(clean, match)):
                continue
            filters["max_price" if kind == "max" else "min_price"] = float(match.group(3))
        clean = clean[: match.start()] + " " + clean[match.end() :]
    for phrase, key, value in (
        (r"\bon sale\b", "on_sale", True),
        (r"\bin stock\b", "in_stock", True),
    ):
        match = re.search(phrase, clean, re.IGNORECASE)
        if match:
            filters[key] = value
            clean = clean[: match.start()] + " " + clean[match.end() :]

    sort = None
    for phrase, value in ((r"\bcheapest\b", "price_asc"), (r"\b(?:best|top) rated\b", "rating_desc")):
        match = re.search(phrase, clean, re.IGNORECASE)
        if match:
            sort = value
            clean = clean[: match.start()] + " " + clean[match.end() :]
            break

    brand_matches = []
    for brand in brands:
        brand = str(brand).strip()
        if brand and re.search(rf"(?<!\w){re.escape(brand)}(?!\w)", clean, re.IGNORECASE):
            brand_matches.append(brand)
    brand_boost = None
    if brand_matches:
        brand = min(brand_matches, key=lambda item: (-len(item), item.casefold()))
        candidate = re.sub(rf"(?<!\w){re.escape(brand)}(?!\w)", " ", clean, count=1, flags=re.IGNORECASE)
        if re.search(r"\w", candidate):
            brand_boost = brand

    clean = re.sub(r"\s+", " ", clean).strip()
    return clean or q, filters, sort, brand_boost


def apply_overrides(parsed: dict, explicit: dict | None = None) -> dict:
    """Overlay explicit query parameters on parser-generated filters."""
    return {**parsed, **{key: value for key, value in (explicit or {}).items() if value is not None}}
