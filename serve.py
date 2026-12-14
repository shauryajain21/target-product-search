"""
Live product-focused search API on Modal (Tantivy BM25 + optional USearch hybrid RRF).

Deploy:
  modal deploy serve.py

Endpoints:
  GET /health
  GET /stats
  GET /search?q=...&mode=hybrid|bm25|vector&k=20&brand=...&department=...&category=...&min_rating=4.0&min_reviews=10
  GET /product/{tcin}
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import modal

APP_NAME = "target-product-search"
VOLUME_NAME = "target-poc-data"
DATA_DIR = Path("/data")
MODEL_NAME = "BAAI/bge-small-en-v1.5"

serve_image = (
    modal.Image.debian_slim(python_version="3.11")
    .pip_install(
        "fastapi>=0.115",
        "tantivy>=0.22",
        "usearch>=2.16",
        "numpy>=1.26",
        "fastembed>=0.4",
    )
)

app = modal.App(APP_NAME)
vol = modal.Volume.from_name(VOLUME_NAME, create_if_missing=True)


@app.cls(
    image=serve_image,
    volumes={str(DATA_DIR): vol},
    cpu=4.0,
    memory=16384,
    scaledown_window=300,
)
class SearchService:
    @modal.enter()
    def load(self):
        import tantivy
        from usearch.index import Index

        vol.reload()
        t0 = time.monotonic()
        self.meta = json.loads((DATA_DIR / "index" / "meta.json").read_text())
        self.index = tantivy.Index.open(str(DATA_DIR / "index" / "tantivy"))
        self.searcher = self.index.searcher()

        vec_path = DATA_DIR / "index" / "products.usearch"
        self.vec_index = None
        self.embedder = None
        if vec_path.exists():
            from fastembed import TextEmbedding

            self.vec_index = Index.restore(str(vec_path), view=True)
            self.embedder = TextEmbedding(model_name=MODEL_NAME)

        print(
            f"Loaded index ({self.meta['total_docs']:,} docs, hybrid={self.vec_index is not None}) "
            f"in {time.monotonic()-t0:.2f}s"
        )

    def _doc_to_dict(self, doc: Any, score: float) -> dict[str, Any]:
        def _first(key: str, default: Any = "") -> Any:
            vals = doc.get_all(key)
            return vals[0] if vals else default

        return {
            "tcin": _first("tcin"),
            "title": _first("title"),
            "brand": _first("brand"),
            "department": _first("department"),
            "product_type": _first("product_type"),
            "item_type": _first("item_type"),
            "categories": _first("categories"),
            "category_leaf": _first("category_leaf"),
            "seller": _first("seller"),
            "upc": _first("upc"),
            "highlights": _first("highlights"),
            "rating_avg": round(float(_first("rating_avg", 0.0)), 2),
            "rating_count": int(_first("rating_count", 0)),
            "review_count": int(_first("review_count", 0)),
            "price": (
                round(float(p), 2)
                if (p := _first("price", -1.0)) is not None and float(p) >= 0
                else None
            ),
            "price_max": (
                round(float(pm), 2)
                if (pm := _first("price_max", -1.0)) is not None and float(pm) >= 0
                else None
            ),
            "reg_price": (
                round(float(rp), 2)
                if (rp := _first("reg_price", -1.0)) is not None and float(rp) >= 0
                else None
            ),
            "price_display": _first("price_display", ""),
            "on_sale": bool(_first("on_sale", 0)),
            "url": _first("url"),
            "image_url": _first("image_url"),
            "score": round(float(score), 4),
        }

    def _passes_filters(
        self,
        doc: dict[str, Any],
        brand: str | None,
        department: str | None,
        category: str | None,
        seller: str | None,
        min_rating: float | None,
        min_reviews: int | None,
        min_price: float | None = None,
        max_price: float | None = None,
        on_sale: bool | None = None,
    ) -> bool:
        if brand and doc["brand"].lower() != brand.lower():
            return False
        if department and department.lower() not in doc["department"].lower():
            return False
        if category and category.lower() not in doc["categories"].lower():
            return False
        if seller and doc["seller"].lower() != seller.lower():
            return False
        if min_rating is not None and doc["rating_avg"] < min_rating:
            return False
        if min_reviews is not None and doc["review_count"] < min_reviews:
            return False
        if min_price is not None and (doc["price"] is None or doc["price"] < min_price):
            return False
        if max_price is not None and (doc["price"] is None or doc["price"] > max_price):
            return False
        if on_sale is True and not doc["on_sale"]:
            return False
        return True

    def _lookup_doc_by_id(self, doc_id: int) -> dict[str, Any] | None:
        import tantivy

        q = tantivy.Query.term_query(self.index.schema, "doc_id", int(doc_id))
        hits = self.searcher.search(q, 1).hits
        if not hits:
            return None
        _, addr = hits[0]
        return self._doc_to_dict(self.searcher.doc(addr), 0.0)

    def _run_search(
        self,
        q: str,
        mode: str = "hybrid",
        k: int = 20,
        brand: str | None = None,
        department: str | None = None,
        category: str | None = None,
        seller: str | None = None,
        min_rating: float | None = None,
        min_reviews: int | None = None,
        min_price: float | None = None,
        max_price: float | None = None,
        on_sale: bool | None = None,
    ) -> dict[str, Any]:
        import numpy as np

        t0 = time.monotonic()
        effective_mode = mode
        if effective_mode in ("hybrid", "vector") and self.vec_index is None:
            effective_mode = "bm25"

        has_filters = any(
            x is not None
            for x in (
                brand,
                department,
                category,
                seller,
                min_rating,
                min_reviews,
                min_price,
                max_price,
                on_sale,
            )
        )
        fetch_k = max(k * 6, 150) if has_filters else max(k * 3, 60)

        bm25_ranked: list[tuple[str, float, dict[str, Any]]] = []
        if effective_mode in ("bm25", "hybrid"):
            # Weighted product fields: title^4, brand^3, item_type^2.5, categories^2, highlights^1.5, specs^1, description^0.8
            tq = self.index.parse_query(
                q,
                default_field_names=[
                    "title",
                    "brand",
                    "item_type",
                    "categories",
                    "highlights",
                    "specs",
                    "description",
                ],
                field_boosts={
                    "title": 4.0,
                    "brand": 3.0,
                    "item_type": 2.5,
                    "categories": 2.0,
                    "highlights": 1.5,
                    "specs": 1.0,
                    "description": 0.8,
                },
            )
            res = self.searcher.search(tq, fetch_k)
            for score, addr in res.hits:
                d = self._doc_to_dict(self.searcher.doc(addr), score)
                if self._passes_filters(
                    d,
                    brand,
                    department,
                    category,
                    seller,
                    min_rating,
                    min_reviews,
                    min_price,
                    max_price,
                    on_sale,
                ):
                    bm25_ranked.append((d["tcin"], score, d))

        vec_ranked: list[tuple[str, float, dict[str, Any]]] = []
        if effective_mode in ("vector", "hybrid") and self.vec_index is not None:
            # BGE query prefix improves retrieval accuracy
            q_vec = next(
                self.embedder.embed([f"Represent this sentence for searching relevant passages: {q}"])
            ).astype(np.float32)
            matches = self.vec_index.search(q_vec, fetch_k)
            for doc_id, dist in zip(matches.keys, matches.distances):
                d = self._lookup_doc_by_id(int(doc_id))
                if d and self._passes_filters(
                    d,
                    brand,
                    department,
                    category,
                    seller,
                    min_rating,
                    min_reviews,
                    min_price,
                    max_price,
                    on_sale,
                ):
                    sim = 1.0 - float(dist)
                    d["score"] = round(sim, 4)
                    vec_ranked.append((d["tcin"], sim, d))

        if effective_mode == "bm25":
            final = [d for _, _, d in bm25_ranked[:k]]
        elif effective_mode == "vector":
            final = [d for _, _, d in vec_ranked[:k]]
        else:
            # Reciprocal Rank Fusion (BM25 + Semantic)
            rrf_k = 60.0
            scores: dict[str, float] = {}
            docs_by_tcin: dict[str, dict[str, Any]] = {}
            for rank, (tcin, _, d) in enumerate(bm25_ranked, start=1):
                scores[tcin] = scores.get(tcin, 0.0) + 1.0 / (rrf_k + rank)
                docs_by_tcin[tcin] = d
            for rank, (tcin, _, d) in enumerate(vec_ranked, start=1):
                scores[tcin] = scores.get(tcin, 0.0) + 1.0 / (rrf_k + rank)
                docs_by_tcin.setdefault(tcin, d)
            ordered = sorted(scores.items(), key=lambda x: -x[1])[:k]
            final = []
            for tcin, sc in ordered:
                d = dict(docs_by_tcin[tcin])
                d["score"] = round(sc, 5)
                final.append(d)

        return {
            "query": q,
            "mode": effective_mode,
            "total_indexed": self.meta["total_docs"],
            "returned": len(final),
            "latency_ms": round((time.monotonic() - t0) * 1000, 1),
            "results": final,
        }

    @modal.asgi_app()
    def web(self):
        from fastapi import FastAPI, HTTPException, Query

        api = FastAPI(title="Target Product Search POC")

        @api.get("/health")
        def health():
            return {"ok": True, "docs": self.meta["total_docs"], "hybrid": self.vec_index is not None}

        @api.get("/stats")
        def stats():
            return self.meta

        @api.get("/search")
        def search(
            q: str = Query(..., min_length=1),
            mode: str = Query("hybrid"),
            k: int = Query(20, ge=1, le=100),
            brand: str | None = None,
            department: str | None = None,
            category: str | None = None,
            seller: str | None = None,
            min_rating: float | None = None,
            min_reviews: int | None = None,
            min_price: float | None = None,
            max_price: float | None = None,
            on_sale: bool | None = None,
        ):
            return self._run_search(
                q=q,
                mode=mode,
                k=k,
                brand=brand,
                department=department,
                category=category,
                seller=seller,
                min_rating=min_rating,
                min_reviews=min_reviews,
                min_price=min_price,
                max_price=max_price,
                on_sale=on_sale,
            )

        @api.get("/product/{tcin}")
        def get_product(tcin: str):
            import tantivy

            tq = tantivy.Query.term_query(self.index.schema, "tcin", tcin)
            hits = self.searcher.search(tq, 1).hits
            if not hits:
                raise HTTPException(status_code=404, detail="Product not found")
            _, addr = hits[0]
            return self._doc_to_dict(self.searcher.doc(addr), 1.0)

        return api
