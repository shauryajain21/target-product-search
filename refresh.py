"""Scheduled Modal wrapper for delivered-file catalog refreshes."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path

import modal

import index as index_module
from tps.modal_names import modal_names
from tps.refresh import run_refresh

MODAL_NAMES = modal_names()
APP_NAME = MODAL_NAMES["TPS_REFRESH_APP"]
DATA_DIR = index_module.DATA_DIR
vol = index_module.vol
app = modal.App(APP_NAME)
app.include(index_module.app)


def _persist_report(report: dict) -> dict:
    refresh_dir = DATA_DIR / "refresh"
    refresh_dir.mkdir(parents=True, exist_ok=True)
    report["refreshed_at"] = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    last = refresh_dir / "last.json"
    tmp = last.with_suffix(".tmp")
    tmp.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, last)
    with (refresh_dir / "history.jsonl").open("a") as history:
        history.write(json.dumps(report, sort_keys=True) + "\n")
    vol.commit()
    return report


@app.function(
    image=index_module.cpu_image,
    volumes={str(DATA_DIR): vol},
    schedule=modal.Period(hours=int(os.environ.get("REFRESH_HOURS", "1"))),
    cpu=4.0,
    memory=32768,
    timeout=21600,
)
def scheduled_refresh() -> dict:
    vol.reload()
    report = run_refresh(DATA_DIR)
    vol.commit()
    if report["changed_partitions"]:
        try:
            bm25 = index_module.build_bm25_index.remote(input_subdir="catalog")
            embed_args = [(f"shard_{partition}", "catalog", True) for partition in report["text_changed_partitions"]]
            embeddings = list(index_module.embed_shard.starmap(embed_args)) if embed_args else []
            vectors = index_module.build_vector_index.remote(input_subdir="catalog")
            report["index"] = {
                "total_docs": bm25["total_docs"],
                "embedding_partitions": len(embeddings),
                "vectors": vectors["vectors"],
            }
        except Exception as exc:  # noqa: BLE001
            report["index_error"] = f"{type(exc).__name__}: {str(exc)[:300]}"
    vol.reload()
    return _persist_report(report)


@app.local_entrypoint()
def main(upload: str = ""):
    filenames = [filename.strip() for filename in upload.split(",") if filename.strip()]
    if filenames:
        with vol.batch_upload(force=True) as batch:
            for filename in filenames:
                path = Path(filename)
                if not path.is_file() or path.suffix.lower() not in {".json", ".jsonl", ".parquet"}:
                    raise ValueError(f"Not a supported delivery file: {filename}")
                batch.put_file(str(path), f"/incoming/{path.name}")
    report = scheduled_refresh.remote()
    print(json.dumps(report, indent=2, sort_keys=True))
