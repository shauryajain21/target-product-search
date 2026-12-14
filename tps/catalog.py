"""Local Target-delivered catalog files and canonical product records."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

RECORD_FIELDS = (
    "tcin",
    "url",
    "title",
    "brand",
    "department",
    "product_type",
    "item_type",
    "category_leaf",
    "categories",
    "upc",
    "seller",
    "highlights",
    "specs",
    "description",
    "rating_avg",
    "rating_count",
    "review_count",
    "recommended_pct",
    "price",
    "price_max",
    "reg_price",
    "price_display",
    "on_sale",
    "image_url",
    "relationship_type",
    "in_stock",
    "observed_at",
)
LIST_FIELDS = ("categories", "highlights", "specs")
STRING_FIELDS = (
    "tcin",
    "url",
    "title",
    "brand",
    "department",
    "product_type",
    "item_type",
    "category_leaf",
    "upc",
    "seller",
    "price_display",
    "image_url",
    "relationship_type",
)
FLOAT_FIELDS = ("rating_avg", "recommended_pct", "price", "price_max", "reg_price")
INTEGER_FIELDS = ("rating_count", "review_count")


def load_records(path: str | Path) -> list[dict[str, Any]]:
    """Load product rows from JSON, JSON Lines, or Parquet."""
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix == ".json":
        rows = json.loads(path.read_text())
        if not isinstance(rows, list):
            raise ValueError("JSON catalog must contain a list")
        return rows
    if suffix == ".jsonl":
        rows = []
        with path.open() as f:
            for line_number, line in enumerate(f, 1):
                if line.strip():
                    try:
                        rows.append(json.loads(line))
                    except json.JSONDecodeError as exc:
                        raise ValueError(f"invalid JSON on line {line_number}") from exc
        return rows
    if suffix == ".parquet":
        import pyarrow.parquet as pq

        return pq.read_table(path).to_pylist()
    raise ValueError(f"unsupported catalog file type: {suffix or '(none)'}")


def _float(value: Any, field: str) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(str(value).replace("$", "").replace(",", "").strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid_{field}") from exc


def _integer(value: Any, field: str) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"invalid_{field}") from exc


def _boolean(value: Any, field: str) -> bool | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "yes", "1"}:
            return True
        if normalized in {"false", "no", "0"}:
            return False
    raise ValueError(f"invalid_{field}")


def _list(value: Any, field: str) -> list[str]:
    if value is None:
        return []
    values = value if isinstance(value, (list, tuple)) else [value]
    return [str(item) for item in values if item is not None and str(item).strip()]


def _iso(value: Any) -> str | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value))
        except ValueError as exc:
            raise ValueError("invalid_observed_at") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def normalize(rec: dict[str, Any]) -> dict[str, Any]:
    """Return a canonical record, raising ValueError with a stable reason for bad rows."""
    if not isinstance(rec, dict):
        raise ValueError("not_an_object")  # noqa: TRY004
    out = {field: rec.get(field) for field in RECORD_FIELDS}
    for field in ("tcin", "title", "url"):
        value = out[field]
        if value is None or not str(value).strip():
            raise ValueError(f"missing_{field}")
        out[field] = str(value).strip()
    for field in STRING_FIELDS:
        if field not in {"tcin", "title", "url"}:
            out[field] = str(out[field]).strip() if out[field] is not None else None
    for field in LIST_FIELDS:
        out[field] = _list(out[field], field)
    for field in FLOAT_FIELDS:
        out[field] = _float(out[field], field)
    for field in INTEGER_FIELDS:
        out[field] = _integer(out[field], field)
    out["on_sale"] = _boolean(out["on_sale"], "on_sale")
    out["in_stock"] = _boolean(out["in_stock"], "in_stock")
    out["observed_at"] = _iso(out["observed_at"])
    return out


def product_embed_text(row: dict[str, Any]) -> str:
    """Build the exact text used by the BGE product embedding pipeline."""
    parts = []
    if row.get("brand"):
        parts.append(row["brand"])
    if row.get("title"):
        parts.append(row["title"])
    categories = row.get("categories") or []
    if categories:
        parts.append(" > ".join(categories))
    highlights = row.get("highlights") or []
    if highlights:
        parts.append(" ".join(highlights[:3]))
    elif row.get("description"):
        parts.append(row["description"][:300])
    return " | ".join(parts)[:1000]


def text_hash(rec: dict[str, Any]) -> str:
    return hashlib.sha1(product_embed_text(rec).encode("utf-8")).hexdigest()


def offer_hash(rec: dict[str, Any]) -> str:
    payload = {key: rec.get(key) for key in ("price", "price_max", "reg_price", "on_sale", "in_stock")}
    return hashlib.sha1(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def record_hash(rec: dict[str, Any]) -> str:
    return hashlib.sha1(json.dumps(rec, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def partition_of(tcin: str, n: int = 64) -> int:
    if n < 1:
        raise ValueError("partition count must be positive")
    return int(hashlib.sha1(str(tcin).encode()).hexdigest(), 16) % n


def combined_hash(rows: Iterable[dict[str, Any]], field_hash) -> str:
    values = sorted((str(row["tcin"]), field_hash(row)) for row in rows)
    joined = "\n".join(f"{tcin}\t{digest}" for tcin, digest in values)
    return hashlib.sha1(joined.encode()).hexdigest()
