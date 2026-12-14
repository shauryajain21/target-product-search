"""Run the search API locally against delivered sample files."""

from __future__ import annotations

import argparse
import os
import tempfile
from pathlib import Path

import uvicorn

from .api import create_app
from .build import build_tantivy
from .catalog import load_records, normalize
from .checkout import CheckoutStore, HandoffProvider
from .search import ProductSearch


def create_local_app(data_files: list[str | Path], state_dir: str | Path | None = None):
    rows = []
    for path in data_files:
        rows.extend(normalize(row) for row in load_records(path))
    root = Path(tempfile.mkdtemp(prefix="tps-dev-"))
    build_tantivy(rows, root / "index")
    search = ProductSearch(root / "index")
    configured_state_dir = state_dir or os.getenv("TPS_STATE_DIR")
    store_dir = Path(configured_state_dir) if configured_state_dir else root / "state"
    settings = {
        "API_KEYS": os.getenv("API_KEYS", ""),
        "ADMIN_KEY": os.getenv("ADMIN_KEY", ""),
        "ALLOW_NO_AUTH": os.getenv("ALLOW_NO_AUTH", "1"),
        "provider": HandoffProvider(),
    }
    return create_app(search, CheckoutStore(store_dir / "checkouts.db"), settings)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", action="append", required=True, help="delivered JSON, JSONL, or Parquet file")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--host", default="127.0.0.1")
    args = parser.parse_args()
    uvicorn.run(create_local_app(args.data), host=args.host, port=args.port)


if __name__ == "__main__":
    main()
