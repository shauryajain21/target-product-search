"""Parse common shopping intents into search filters."""

from __future__ import annotations

import re
from collections.abc import Iterable

PRICE = r"\$?\s*(\d+(?:\.\d+)?)"
PRICE_PATTERNS = (
    (re.compile(rf"\bbetween\s+{PRICE}\s+and\s+{PRICE}(?:\s+dollars?)?\b", re.IGNORECASE), "range"),
    (re.compile(rf"(?<!\w){PRICE}\s*[-–]\s*{PRICE}(?:\s+dollars?)?(?!\w)", re.IGNORECASE), "range"),
    (re.compile(rf"\b(?:under|below|less than|up to)\s+{PRICE}(?:\s+dollars?)?\b", re.IGNORECASE), "max"),
    (re.compile(rf"\b(?:over|above|more than|at least)\s+{PRICE}(?:\s+dollars?)?\b", re.IGNORECASE), "min"),
)
RATING_PATTERNS = (
    re.compile(r"\b(?:at least\s+)?(\d(?:\.\d+)?)\s*\+\s*stars?\b", re.IGNORECASE),
    re.compile(r"\b(?:at least\s+)?(\d(?:\.\d+)?)\s+stars?(?:\s+and\s+up)?\b", re.IGNORECASE),
    re.compile(r"\bhighly rated\b", re.IGNORECASE),
)


def parse(q: str, brands: Iterable[str]) -> tuple[str, dict, str | None]:
    """Return a cleaned query, inferred filters, and an optional sort intent."""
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
        values = [float(value) for value in match.groups() if value is not None]
        if kind == "range":
            filters["min_price"], filters["max_price"] = min(values), max(values)
        else:
            filters["max_price" if kind == "max" else "min_price"] = values[0]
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
    if brand_matches:
        brand = min(brand_matches, key=lambda item: (-len(item), item.casefold()))
        candidate = re.sub(rf"(?<!\w){re.escape(brand)}(?!\w)", " ", clean, count=1, flags=re.IGNORECASE)
        if re.search(r"\w", candidate):
            filters["brand"] = brand
            clean = candidate

    clean = re.sub(r"\s+", " ", clean).strip()
    return clean or q, filters, sort


def apply_overrides(parsed: dict, explicit: dict | None = None) -> dict:
    """Overlay explicit query parameters on parser-generated filters."""
    return {**parsed, **{key: value for key, value in (explicit or {}).items() if value is not None}}
