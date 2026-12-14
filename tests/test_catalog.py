import json
from pathlib import Path

import pytest

from tps.catalog import load_records, normalize, offer_hash, partition_of, product_embed_text, text_hash

ROOT = Path(__file__).parents[1]


@pytest.mark.parametrize("name", ["sample_100.json", "sample_100_target_1p.json"])
def test_sample_catalogs_load_and_normalize(name):
    rows = load_records(ROOT / name)
    assert len(rows) == 100
    assert all(normalize(row)["tcin"] for row in rows)


def test_normalize_rejects_missing_tcin_and_coerces_optional_fields():
    with pytest.raises(ValueError, match="missing_tcin"):
        normalize({"title": "Title", "url": "/product"})
    row = normalize(
        {
            "tcin": 1,
            "title": 2,
            "url": 3,
            "price": "19.99",
            "rating_count": "4",
            "on_sale": "yes",
            "in_stock": 0,
            "observed_at": "2025-01-02T03:04:05Z",
        }
    )
    assert row["tcin"] == "1"
    assert row["title"] == "2"
    assert row["price"] == 19.99
    assert row["rating_count"] == 4
    assert row["on_sale"] is True
    assert row["in_stock"] is False
    assert row["observed_at"] == "2025-01-02T03:04:05.000000Z"


def test_load_records_jsonl_and_partition_hashes(tmp_path):
    row = normalize({"tcin": "x", "title": "Title", "url": "/x", "highlights": ["one", "two"]})
    jsonl = tmp_path / "rows.jsonl"
    jsonl.write_text(json.dumps(row) + "\n")
    assert load_records(jsonl) == [row]
    assert product_embed_text(row) == "Title | one two"
    assert text_hash(row) != offer_hash({**row, "price": 5})
    assert partition_of("1011099367") == partition_of("1011099367")
    with pytest.raises(ValueError, match="positive"):
        partition_of("x", 0)


def test_load_records_parquet(tmp_path):
    import pyarrow as pa
    import pyarrow.parquet as pq

    path = tmp_path / "rows.parquet"
    pq.write_table(pa.Table.from_pylist([{"tcin": "p1", "title": "Title", "url": "/p1"}]), path)
    assert normalize(load_records(path)[0])["tcin"] == "p1"
