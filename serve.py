"""Modal wrapper exposing the local product search API."""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import modal

from tps.modal_names import modal_names
from tps.modal_volume import reload_volume

MODAL_NAMES = modal_names()
APP_NAME = MODAL_NAMES["TPS_APP_NAME"]
VOLUME_NAME = MODAL_NAMES["TPS_VOLUME"]
DATA_DIR = Path("/data")
MODEL_NAME = "BAAI/bge-small-en-v1.5"

serve_image = (
    modal.Image.debian_slim(python_version="3.11")
    .pip_install("fastapi>=0.115", "httpx>=0.27", "tantivy>=0.22", "usearch>=2.16", "numpy>=1.26", "fastembed>=0.4")
    .env(MODAL_NAMES)
    .env({"TPS_CATALOG_URL": os.environ.get("TPS_CATALOG_URL", "")})
    .add_local_python_source("tps")
)
app = modal.App(APP_NAME)
vol = modal.Volume.from_name(VOLUME_NAME, create_if_missing=True)
browser_runs = modal.Dict.from_name("tps-browser-runs", create_if_missing=True)


class ModalBrowserRunner:
    def __init__(self, function):
        self.function = function

    def start(self, run_id: str, checkout_id: str, items: list[dict], dry_run: bool, guest: bool = False) -> None:
        self.function.spawn(run_id, checkout_id, items, dry_run, guest=guest)


class ModalRunStore:
    def __init__(self, store):
        self.store = store
        self.lock = threading.RLock()

    def get(self, key: str) -> Any:
        return self.store.get(key)

    def put(self, key: str, value: Any) -> None:
        self.store.put(key, value)

    def push_command(self, run_id: str, command: dict[str, Any]) -> None:
        with self.lock:
            key = f"{run_id}:cmd"
            commands = list(self.store.get(key, []) or [])
            commands.append({**command, "command_id": uuid.uuid4().hex})
            self.store.put(key, commands)


@app.cls(
    image=serve_image,
    volumes={str(DATA_DIR): vol},
    secrets=[modal.Secret.from_name(MODAL_NAMES["TPS_KEYS_SECRET"])],
    cpu=4.0,
    memory=16384,
    scaledown_window=300,
)
class SearchService:
    @modal.enter()
    def load(self):
        vol.reload()
        self.search = None
        self.embedder = None
        self.vec_index = None
        self.vector_meta_built_at = None
        self._load_index()

    def _load_vector_index(self):
        index_dir = DATA_DIR / "index"
        vector_path = index_dir / "products.usearch"
        vector_meta_path = index_dir / "vector_meta.json"
        if not vector_path.exists():
            return None
        if vector_meta_path.exists():
            vector_meta = json.loads(vector_meta_path.read_text())
            if vector_meta.get("built_at") != self.search.meta.get("built_at"):
                return None
            vector_built_at = vector_meta.get("built_at")
        else:
            vector_built_at = None
        if self.vec_index is not None and vector_built_at == self.vector_meta_built_at:
            return self.vec_index
        from fastembed import TextEmbedding

        if self.embedder is None:
            self.embedder = TextEmbedding(model_name=MODEL_NAME)
        self.vector_meta_built_at = vector_built_at
        # Import only after ONNX Runtime; the reverse order can segfault.
        from usearch.index import Index

        return Index.restore(str(vector_path), view=False)

    def _load_index(self):
        from tps.search import ProductSearch

        self.search = ProductSearch(DATA_DIR / "index", embedder=self.embedder, vec_index=None)
        self.vec_index = self._load_vector_index()
        self.search.embedder = self.embedder
        self.search.vec_index = self.vec_index
        self.meta_checked_at = time.monotonic()

    def _maybe_reload(self):
        if time.monotonic() - self.meta_checked_at < 60:
            return
        if not reload_volume(vol):
            self.meta_checked_at = time.monotonic()
            return
        meta_path = DATA_DIR / "index" / "meta.json"
        new_meta = json.loads(meta_path.read_text())
        if new_meta.get("built_at") != self.search.meta.get("built_at"):
            self.search.refresh()
        self.vec_index = self._load_vector_index()
        self.search.embedder = self.embedder
        self.search.vec_index = self.vec_index
        self.meta_checked_at = time.monotonic()

    @modal.asgi_app()
    def web(self):
        from tps.api import create_app
        from tps.checkout import CheckoutStore

        state_dir = Path(os.getenv("TPS_STATE_DIR", DATA_DIR / "state"))
        store = CheckoutStore(state_dir / "checkouts.db", on_write=vol.commit)
        browser_function = modal.Function.from_name(MODAL_NAMES["TPS_BROWSER_APP"], "run_checkout")
        api = create_app(
            self.search,
            store,
            browser_runner=ModalBrowserRunner(browser_function),
            run_store=ModalRunStore(browser_runs),
        )

        @api.middleware("http")
        async def reload_index(request, call_next):
            self._maybe_reload()
            return await call_next(request)

        return api
