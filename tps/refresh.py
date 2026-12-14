"""Incrementally merge delivered files into versioned local catalog partitions."""

from __future__ import annotations

import json
import os
import shutil
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .catalog import combined_hash, load_records, normalize, offer_hash, partition_of, record_hash, text_hash

PARTITIONS = 64


def _partition_name(partition: int) -> str:
    return f"p{partition:02d}"


def _read_snapshot(catalog_dir: Path) -> dict[str, dict[str, Any]]:
    existing: dict[str, dict[str, Any]] = {}
    for path in sorted(catalog_dir.glob("shard_p*.parquet")):
        for raw in load_records(path):
            row = normalize(raw)
            existing[row["tcin"]] = row
    return existing


def _timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value)


def _wins(candidate: tuple[dict[str, Any], int], current: tuple[dict[str, Any], int]) -> bool:
    candidate_at, current_at = _timestamp(candidate[0].get("observed_at")), _timestamp(current[0].get("observed_at"))
    if candidate_at is not None and current_at is not None and candidate_at != current_at:
        return candidate_at > current_at
    return candidate[1] >= current[1]


def _write_parquet(path: Path, rows: list[dict[str, Any]]) -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq

    table = pa.Table.from_pylist(rows)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        pq.write_table(table, tmp, compression="zstd")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _write_json(path: Path, value: Any) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(value, sort_keys=True, indent=2) + "\n")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _report() -> dict[str, Any]:
    return {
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


def run_refresh(data_dir: str | Path) -> dict[str, Any]:
    """Merge all delivered files, preserving bad files and invalidating only stale embeddings."""
    root = Path(data_dir)
    incoming = root / "incoming"
    report = _report()
    if not incoming.exists():
        return report
    files = sorted(
        (p for p in incoming.iterdir() if p.is_file() and p.suffix.lower() in {".json", ".jsonl", ".parquet"}),
        key=lambda p: (p.stat().st_mtime_ns, p.name),
    )
    report["files"] = len(files)
    if not files:
        return report

    catalog_dir = root / "catalog"
    catalog_dir.mkdir(parents=True, exist_ok=True)
    previous = _read_snapshot(catalog_dir)
    winners: dict[str, tuple[dict[str, Any], int]] = {tcin: (row, -1) for tcin, row in previous.items()}
    rejected: Counter[str] = Counter()
    processed: list[Path] = []
    sequence = 0

    for path in files:
        try:
            raw_rows = load_records(path)
        except Exception as exc:  # noqa: BLE001
            rejected[f"file_parse:{type(exc).__name__}"] += 1
            continue
        processed.append(path)
        for raw in raw_rows:
            sequence += 1
            try:
                row = normalize(raw)
            except ValueError as exc:
                rejected[str(exc)] += 1
                continue
            current = winners.get(row["tcin"])
            candidate = (row, sequence)
            if current is None or _wins(candidate, current):
                winners[row["tcin"]] = candidate

    next_rows = {tcin: value[0] for tcin, value in winners.items()}
    report["rejected"] = dict(sorted(rejected.items()))
    for tcin, (row, sequence) in winners.items():
        if sequence < 0:
            continue
        old = previous.get(tcin)
        if old is None:
            report["new"] += 1
        elif text_hash(row) != text_hash(old):
            report["updated_text"] += 1
        elif offer_hash(row) != offer_hash(old):
            report["updated_offer_only"] += 1
        elif record_hash(row) != record_hash(old):
            report["updated_metadata"] += 1
        else:
            report["unchanged"] += 1

    partitioned: dict[int, list[dict[str, Any]]] = defaultdict(list)
    old_partitioned: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for tcin, row in next_rows.items():
        partitioned[partition_of(tcin, PARTITIONS)].append(row)
    for tcin, row in previous.items():
        old_partitioned[partition_of(tcin, PARTITIONS)].append(row)

    manifest_path = catalog_dir / "manifest.json"
    old_manifest = json.loads(manifest_path.read_text()) if manifest_path.exists() else {}
    new_manifest: dict[str, Any] = {}
    changed: list[int] = []
    text_changed: list[int] = []
    for partition, rows in sorted(partitioned.items()):
        rows.sort(key=lambda row: row["tcin"])
        name = _partition_name(partition)
        old_rows = old_partitioned.get(partition, [])
        same_records = sorted(record_hash(row) for row in rows) == sorted(record_hash(row) for row in old_rows)
        current_meta = {
            "rows": len(rows),
            "text_hash": combined_hash(rows, text_hash),
            "offer_hash": combined_hash(rows, offer_hash),
        }
        old_meta = old_manifest.get(name)
        if not same_records or old_meta != current_meta:
            changed.append(partition)
            _write_parquet(catalog_dir / f"shard_{name}.parquet", rows)
        if old_meta is None or old_meta.get("text_hash") != current_meta["text_hash"]:
            text_changed.append(partition)
        new_manifest[name] = current_meta

    _write_json(manifest_path, new_manifest)
    embeddings_dir = root / "embeddings"
    for partition in text_changed:
        stem = f"shard_{_partition_name(partition)}"
        (embeddings_dir / f"{stem}.npy").unlink(missing_ok=True)
        (embeddings_dir / f"{stem}_tcins.json").unlink(missing_ok=True)

    if processed:
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
        processed_dir = incoming / "processed" / stamp
        processed_dir.mkdir(parents=True, exist_ok=False)
        for path in processed:
            shutil.move(str(path), processed_dir / path.name)

    report["changed_partitions"] = [_partition_name(partition) for partition in changed]
    report["text_changed_partitions"] = [_partition_name(partition) for partition in text_changed]
    return report
