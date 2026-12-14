"""Build the local Tantivy index from normalized catalog rows."""

from __future__ import annotations

import json
import shutil
import tempfile
import time
from collections import Counter
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def matching_embedding_files(parquet_dir: str | Path, embeddings_dir: str | Path) -> list[Path]:
    """Select embedding shards backed by Parquet files in the requested catalog."""
    parquet_stems = {path.stem for path in Path(parquet_dir).glob("shard_*.parquet")}
    return sorted(path for path in Path(embeddings_dir).glob("shard_*.npy") if path.stem in parquet_stems)


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return " ".join(str(part) for part in value if part is not None)
    return str(value)


def _price(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return -1.0
    return number if number >= 0 else -1.0


def _count(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def _in_stock(value: Any) -> int:
    if value is True:
        return 1
    if value is False:
        return 0
    return 2


def build_tantivy(rows_iter: Iterable[dict[str, Any]], out_dir: str | Path) -> dict[str, Any]:
    """Build Tantivy and metadata under ``out_dir`` from an iterable of records."""
    import tantivy

    root = Path(out_dir)
    root.mkdir(parents=True, exist_ok=True)
    temp_parent = Path(tempfile.mkdtemp(prefix="tps-tantivy-", dir=root.parent))
    temp_index = temp_parent / "tantivy"
    temp_index.mkdir()
    start = time.monotonic()

    schema_builder = tantivy.SchemaBuilder()
    schema_builder.add_unsigned_field("doc_id", stored=True, fast=True, indexed=True)
    for field in (
        "tcin",
        "url",
        "image_url",
        "title",
        "brand",
        "brand_exact",
        "department",
        "department_exact",
        "product_type",
        "item_type",
        "categories",
        "category_leaf",
        "seller",
        "upc",
        "highlights",
        "specs",
        "description",
        "price_display",
        "observed_at",
    ):
        fast = field in {"brand_exact", "department_exact", "product_type", "category_leaf", "seller"}
        schema_builder.add_text_field(
            field,
            stored=field not in {"brand_exact", "department_exact", "specs", "description"},
            tokenizer_name="raw"
            if field
            in {
                "tcin",
                "url",
                "image_url",
                "brand_exact",
                "department_exact",
                "product_type",
                "category_leaf",
                "seller",
                "upc",
                "price_display",
                "observed_at",
            }
            else "en_stem",
            fast=fast,
        )
    for field in ("rating_avg", "recommended_pct", "price", "price_max", "reg_price"):
        schema_builder.add_float_field(field, stored=True, fast=True, indexed=True)
    for field in ("rating_count", "review_count", "on_sale", "in_stock"):
        schema_builder.add_unsigned_field(field, stored=True, fast=True, indexed=True)
    schema = schema_builder.build()
    index = tantivy.Index(schema, path=str(temp_index))
    writer = index.writer(heap_size=256_000_000, num_threads=4)

    seen: set[str] = set()
    brands: set[str] = set()
    brand_counts: Counter[str] = Counter()
    department_counts: Counter[str] = Counter()
    category_counts: Counter[str] = Counter()
    doc_id_to_tcin: list[str] = []
    for row in rows_iter:
        tcin = str(row.get("tcin") or "")
        if not tcin or tcin in seen:
            continue
        seen.add(tcin)
        brand = _text(row.get("brand"))
        department = _text(row.get("department"))
        categories = row.get("categories") or []
        if isinstance(categories, str):
            categories = [categories]
        categories_text = " > ".join(str(value) for value in categories if value)
        category_leaf = _text(row.get("category_leaf"))
        if brand:
            brands.add(brand)
            brand_counts[brand] += 1
        if department:
            department_counts[department] += 1
        if category_leaf:
            category_counts[category_leaf] += 1
        rating = _price(row.get("rating_avg"))
        doc = tantivy.Document.from_dict(
            {
                "doc_id": len(doc_id_to_tcin),
                "tcin": tcin,
                "url": _text(row.get("url")),
                "image_url": _text(row.get("image_url")),
                "title": _text(row.get("title")),
                "brand": brand,
                "brand_exact": brand.lower(),
                "department": department,
                "department_exact": department.lower(),
                "product_type": _text(row.get("product_type")).lower(),
                "item_type": _text(row.get("item_type")),
                "categories": categories_text,
                "category_leaf": category_leaf.lower(),
                "seller": (_text(row.get("seller")) or "Target").lower(),
                "upc": _text(row.get("upc")),
                "highlights": " | ".join((row.get("highlights") or [])[:6]),
                "specs": " ".join(row.get("specs") or []),
                "description": _text(row.get("description")),
                "rating_avg": rating,
                "rating_count": _count(row.get("rating_count")),
                "review_count": _count(row.get("review_count")),
                "recommended_pct": _price(row.get("recommended_pct")),
                "price": _price(row.get("price")),
                "price_max": _price(row.get("price_max")),
                "reg_price": _price(row.get("reg_price")),
                "price_display": _text(row.get("price_display")),
                "on_sale": 1 if row.get("on_sale") else 0,
                "in_stock": _in_stock(row.get("in_stock")),
                "observed_at": _text(row.get("observed_at")),
            },
            schema,
        )
        writer.add_document(doc)
        doc_id_to_tcin.append(tcin)
    writer.commit()
    writer.wait_merging_threads()

    index_dir = root / "tantivy"
    if index_dir.exists():
        shutil.rmtree(index_dir)
    temp_index.replace(index_dir)
    temp_parent.rmdir()
    built_at = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    meta = {
        "total_docs": len(doc_id_to_tcin),
        "shards_indexed": None,
        "input_subdir": None,
        "top_brands": sorted(brand_counts.items(), key=lambda item: (-item[1], item[0]))[:100],
        "top_departments": sorted(department_counts.items(), key=lambda item: (-item[1], item[0]))[:100],
        "top_categories": sorted(category_counts.items(), key=lambda item: (-item[1], item[0]))[:100],
        "built_at": built_at,
        "elapsed_s": round(time.monotonic() - start, 1),
    }
    (root / "brands.json").write_text(json.dumps(sorted(brands, key=str.casefold), indent=2) + "\n")
    (root / "meta.json").write_text(json.dumps(meta, indent=2) + "\n")
    (root / "doc_id_to_tcin.json").write_text(json.dumps(doc_id_to_tcin) + "\n")
    return meta
