import json
import os
import shutil
from pathlib import Path

from tps.catalog import load_records, partition_of
from tps.refresh import run_refresh

ROOT = Path(__file__).parents[1]


def _incoming(root: Path) -> Path:
    path = root / "incoming"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _copy_samples(root: Path) -> None:
    incoming = _incoming(root)
    shutil.copy(ROOT / "sample_100.json", incoming / "a.json")
    shutil.copy(ROOT / "sample_100_target_1p.json", incoming / "b.json")


def _partition_files(root: Path) -> set[str]:
    return {path.name for path in (root / "catalog").glob("shard_p*.parquet")}


def test_first_refresh_writes_only_partitions_with_rows_and_repeat_is_unchanged(tmp_path):
    _copy_samples(tmp_path)
    rows = load_records(ROOT / "sample_100.json") + load_records(ROOT / "sample_100_target_1p.json")
    expected = {f"shard_p{partition_of(str(row['tcin'])):02d}.parquet" for row in rows}
    report = run_refresh(tmp_path)
    assert report["new"] == 200
    assert report["changed_partitions"] == sorted(name[6:-8] for name in expected)
    assert _partition_files(tmp_path) == expected

    stamps = {path.name: path.stat().st_mtime_ns for path in (tmp_path / "catalog").glob("shard_p*.parquet")}
    shutil.copy(ROOT / "sample_100.json", tmp_path / "incoming" / "again.json")
    repeat = run_refresh(tmp_path)
    assert repeat["unchanged"] == 100
    assert repeat["changed_partitions"] == []
    assert {path.name: path.stat().st_mtime_ns for path in (tmp_path / "catalog").glob("shard_p*.parquet")} == stamps


def test_offer_only_change_keeps_embeddings_and_text_change_invalidates_one_partition(tmp_path):
    _copy_samples(tmp_path)
    run_refresh(tmp_path)
    rows = load_records(ROOT / "sample_100.json")
    row = rows[0]
    partition = partition_of(str(row["tcin"]))
    other = next(partition_of(str(item["tcin"])) for item in rows if partition_of(str(item["tcin"])) != partition)
    embeddings = tmp_path / "embeddings"
    embeddings.mkdir()
    for part in (partition, other):
        (embeddings / f"shard_p{part:02d}.npy").write_bytes(b"vectors")
        (embeddings / f"shard_p{part:02d}_tcins.json").write_text("[]")

    offer_update = {**row, "price": row["price"] + 1}
    (tmp_path / "incoming" / "offer.json").write_text(json.dumps([offer_update]))
    report = run_refresh(tmp_path)
    assert report["updated_offer_only"] == 1
    assert f"p{partition:02d}" in report["changed_partitions"]
    assert (embeddings / f"shard_p{partition:02d}.npy").exists()

    text_update = {**offer_update, "title": f"{row['title']} updated"}
    (tmp_path / "incoming" / "text.json").write_text(json.dumps([text_update]))
    report = run_refresh(tmp_path)
    assert report["updated_text"] == 1
    assert f"p{partition:02d}" in report["text_changed_partitions"]
    assert not (embeddings / f"shard_p{partition:02d}.npy").exists()
    assert (embeddings / f"shard_p{other:02d}.npy").exists()


def test_observed_at_beats_later_file_and_corrupt_files_remain(tmp_path):
    incoming = _incoming(tmp_path)
    older_file = incoming / "older.json"
    later_file = incoming / "later.json"
    older = {"tcin": "t1", "title": "newer observation", "url": "/t1", "observed_at": "2025-02-01T00:00:00Z"}
    later = {"tcin": "t1", "title": "older observation", "url": "/t1", "observed_at": "2025-01-01T00:00:00Z"}
    older_file.write_text(json.dumps([older]))
    later_file.write_text(json.dumps([later]))
    os.utime(older_file, (100, 100))
    os.utime(later_file, (200, 200))
    corrupt = incoming / "corrupt.json"
    corrupt.write_text("{")
    (incoming / "valid.json").write_text(json.dumps([{"tcin": "t2", "title": "ok", "url": "/t2"}]))

    report = run_refresh(tmp_path)
    assert report["new"] == 2
    assert any(key.startswith("file_parse:") for key in report["rejected"])
    assert corrupt.exists()
    assert not older_file.exists()
    assert not later_file.exists()
    stored = {}
    for path in (tmp_path / "catalog").glob("shard_p*.parquet"):
        stored.update({row["tcin"]: row for row in load_records(path)})
    assert stored["t1"]["title"] == "newer observation"


def test_invalid_rows_counted_and_missing_incoming_is_a_noop(tmp_path):
    assert run_refresh(tmp_path) == {
        "files": 0,
        "new": 0,
        "updated_text": 0,
        "updated_offer_only": 0,
        "updated_metadata": 0,
        "unchanged": 0,
        "rejected": {},
        "changed_partitions": [],
        "text_changed_partitions": [],
    }
    incoming = _incoming(tmp_path)
    (incoming / "bad.json").write_text(json.dumps([{"title": "missing required fields"}]))
    report = run_refresh(tmp_path)
    assert report["rejected"] == {"missing_tcin": 1}


def test_metadata_only_change_updates_catalog_without_invalidating_embeddings(tmp_path):
    _copy_samples(tmp_path)
    run_refresh(tmp_path)
    row = load_records(ROOT / "sample_100.json")[0]
    partition = partition_of(str(row["tcin"]))
    embeddings = tmp_path / "embeddings"
    embeddings.mkdir()
    (embeddings / f"shard_p{partition:02d}.npy").write_bytes(b"vectors")

    (tmp_path / "incoming" / "rating.json").write_text(json.dumps([{**row, "rating_avg": 4.5}]))
    report = run_refresh(tmp_path)
    assert report["updated_metadata"] == 1
    assert f"p{partition:02d}" in report["changed_partitions"]
    assert report["text_changed_partitions"] == []
    assert (embeddings / f"shard_p{partition:02d}.npy").exists()
