"""Tantivy and optional vector retrieval for the product catalog."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from .query import apply_overrides, parse

LEGACY_FIELDS = (
    "tcin",
    "title",
    "brand",
    "department",
    "product_type",
    "item_type",
    "categories",
    "category_leaf",
    "seller",
    "upc",
    "highlights",
    "rating_avg",
    "rating_count",
    "review_count",
    "price",
    "price_max",
    "reg_price",
    "price_display",
    "on_sale",
    "url",
    "image_url",
    "score",
)

_QUERY_SYNTAX = re.compile(r"[^\w\s]")


def _plain_query_terms(query: str) -> str:
    return " ".join(_QUERY_SYNTAX.sub(" ", query).split()).lower()


_TITLE_QUERY_STOPWORDS = frozenset({"buy", "get", "find", "me", "a", "the", "for", "game"})


def _title_rank(doc: dict[str, Any], query_tokens: list[str]) -> tuple[float, int]:
    title_tokens = _plain_query_terms(str(doc.get("title") or "")).split()
    title_token_set = set(title_tokens)
    coverage = sum(token in title_token_set for token in query_tokens) / len(query_tokens)
    coverage_bucket = round(coverage * 4) / 4
    phrase_bonus = int(
        any(
            title_tokens[index : index + len(query_tokens)] == query_tokens
            for index in range(len(title_tokens) - len(query_tokens) + 1)
        )
    )
    return coverage_bucket, phrase_bonus


def _rerank_text(doc: dict[str, Any]) -> str:
    highlights = doc.get("highlights") or ""
    if isinstance(highlights, str):
        highlights = [part.strip() for part in highlights.split("|") if part.strip()]
    else:
        highlights = list(highlights)
    categories = doc.get("categories") or ""
    return " | ".join(
        part for part in (doc.get("title"), doc.get("brand"), categories, " ".join(highlights[:2])) if part
    )


class ProductSearch:
    def __init__(
        self,
        index_dir: str | Path,
        embedder=None,
        vec_index=None,
        reranker: Callable[[str, list[str]], Sequence[float]] | None = None,
    ):
        import tantivy

        self.index_dir = Path(index_dir)
        self.meta = json.loads((self.index_dir / "meta.json").read_text())
        self.brands = json.loads((self.index_dir / "brands.json").read_text())
        self.index = tantivy.Index.open(str(self.index_dir / "tantivy"))
        self.searcher = self.index.searcher()
        self.embedder = embedder
        self.vec_index = vec_index
        self.reranker = reranker

    def refresh(self) -> None:
        """Reopen the Tantivy searcher after a newly built index is published."""
        import tantivy

        self.meta = json.loads((self.index_dir / "meta.json").read_text())
        self.brands = json.loads((self.index_dir / "brands.json").read_text())
        self.index = tantivy.Index.open(str(self.index_dir / "tantivy"))
        self.searcher = self.index.searcher()

    def _doc_to_dict(self, doc: Any, score: float) -> dict[str, Any]:
        def first(key: str, default: Any = "") -> Any:
            values = doc.get_all(key)
            return values[0] if values else default

        def price(key: str) -> float | None:
            value = first(key, -1.0)
            return round(float(value), 2) if value is not None and float(value) >= 0 else None

        stock_code = int(first("in_stock", 2))
        rating_value = float(first("rating_avg", -1.0))
        return {
            "tcin": first("tcin"),
            "title": first("title"),
            "brand": first("brand"),
            "department": first("department"),
            "product_type": first("product_type"),
            "item_type": first("item_type"),
            "categories": first("categories"),
            "category_leaf": first("category_leaf"),
            "seller": first("seller"),
            "upc": first("upc"),
            "highlights": first("highlights"),
            "rating_avg": round(rating_value, 2) if rating_value >= 0 else None,
            "rating_count": int(first("rating_count", 0)),
            "review_count": int(first("review_count", 0)),
            "price": price("price"),
            "price_max": price("price_max"),
            "reg_price": price("reg_price"),
            "price_display": first("price_display", ""),
            "on_sale": bool(first("on_sale", 0)),
            "url": first("url"),
            "image_url": first("image_url"),
            "in_stock": {0: False, 1: True}.get(stock_code),
            "observed_at": first("observed_at", "") or None,
            "score": round(float(score), 4),
        }

    def _lookup_doc_by_id(self, doc_id: int) -> dict[str, Any] | None:
        import tantivy

        query = tantivy.Query.term_query(self.index.schema, "doc_id", int(doc_id))
        hits = self.searcher.search(query, 1).hits
        if not hits:
            return None
        _, address = hits[0]
        return self._doc_to_dict(self.searcher.doc(address), 0.0)

    @staticmethod
    def _passes_filters(doc: dict[str, Any], filters: dict[str, Any]) -> tuple[bool, bool]:
        if filters.get("brand") and doc["brand"].casefold() != str(filters["brand"]).casefold():
            return False, False
        if filters.get("department") and str(filters["department"]).casefold() not in doc["department"].casefold():
            return False, False
        if filters.get("category") and str(filters["category"]).casefold() not in doc["categories"].casefold():
            return False, False
        if filters.get("seller") and doc["seller"].casefold() != str(filters["seller"]).casefold():
            return False, False
        price_filter = filters.get("min_price") is not None or filters.get("max_price") is not None
        unknown_price = price_filter and doc["price"] is None
        if unknown_price:
            return False, True
        if filters.get("min_rating") is not None and (
            doc["rating_avg"] is None or doc["rating_avg"] < float(filters["min_rating"])
        ):
            return False, False
        if filters.get("min_reviews") is not None and doc["review_count"] < int(filters["min_reviews"]):
            return False, False
        if filters.get("min_price") is not None and doc["price"] < float(filters["min_price"]):
            return False, False
        if filters.get("max_price") is not None and doc["price"] > float(filters["max_price"]):
            return False, False
        if filters.get("on_sale") is not None and doc["on_sale"] is not bool(filters["on_sale"]):
            return False, False
        stock = doc["in_stock"]
        if filters.get("in_stock") is True and stock is False:
            return False, False
        if filters.get("in_stock") is False and stock is True:
            return False, False
        return True, False

    def _load_reranker(self):
        if self.reranker is not None:
            return self.reranker
        try:
            from fastembed.rerank.cross_encoder import TextCrossEncoder

            model = TextCrossEncoder(model_name="Xenova/ms-marco-MiniLM-L-6-v2")
        except (ImportError, AttributeError):
            return None

        def rank(query: str, documents: list[str]) -> list[float]:
            return list(model.rerank(query, documents))

        self.reranker = rank
        return rank

    def get_product(self, tcin: str) -> dict[str, Any] | None:
        import tantivy

        query = tantivy.Query.term_query(self.index.schema, "tcin", str(tcin))
        hits = self.searcher.search(query, 1).hits
        if not hits:
            return None
        _, address = hits[0]
        return self._doc_to_dict(self.searcher.doc(address), 1.0)

    def search(
        self,
        q: str,
        mode: str = "hybrid",
        k: int = 20,
        filters: dict[str, Any] | None = None,
        parse_query: bool = False,
        rerank: bool = False,
        sort: str | None = None,
    ) -> dict[str, Any]:
        import numpy as np

        started = time.monotonic()
        clean, parsed_filters, parsed_sort, brand_boost = parse(q, self.brands) if parse_query else (q, {}, None, None)
        effective_filters = apply_overrides(parsed_filters, filters)
        effective_sort = sort or parsed_sort
        effective_mode = mode
        if effective_mode in {"hybrid", "vector"} and (self.vec_index is None or self.embedder is None):
            effective_mode = "bm25"
        query_text = clean or q
        tantivy_query = _plain_query_terms(query_text)
        has_filters = any(value is not None for value in effective_filters.values())
        fetch_k = max(k * 6, 200) if has_filters else max(k * 3, 200)
        excluded_unknown_price: set[str] = set()
        candidate_limit = 200 if rerank else fetch_k
        title_query_tokens = [token for token in tantivy_query.split() if token not in _TITLE_QUERY_STOPWORDS]

        bm25_ranked: list[tuple[str, float, dict[str, Any]]] = []
        if tantivy_query and effective_mode in {"bm25", "hybrid"}:
            parsed = self.index.parse_query(
                tantivy_query,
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
            for score, address in self.searcher.search(parsed, fetch_k).hits:
                doc = self._doc_to_dict(self.searcher.doc(address), score)
                accepted, unknown_price = self._passes_filters(doc, effective_filters)
                if accepted:
                    bm25_ranked.append((doc["tcin"], score, doc))
                elif unknown_price:
                    excluded_unknown_price.add(doc["tcin"])

        vec_ranked: list[tuple[str, float, dict[str, Any]]] = []
        if (
            query_text.strip()
            and effective_mode in {"vector", "hybrid"}
            and self.vec_index is not None
            and self.embedder is not None
        ):
            vector = next(
                self.embedder.embed([f"Represent this sentence for searching relevant passages: {query_text}"])
            ).astype(np.float32)
            matches = self.vec_index.search(vector, fetch_k)
            for doc_id, distance in zip(matches.keys, matches.distances):
                doc = self._lookup_doc_by_id(int(doc_id))
                if doc is None:
                    continue
                accepted, unknown_price = self._passes_filters(doc, effective_filters)
                if accepted:
                    score = 1.0 - float(distance)
                    doc["score"] = round(score, 4)
                    vec_ranked.append((doc["tcin"], score, doc))
                elif unknown_price:
                    excluded_unknown_price.add(doc["tcin"])

        if effective_mode == "bm25":
            candidates = [doc for _, _, doc in bm25_ranked[:candidate_limit]]
        elif effective_mode == "vector":
            candidates = [doc for _, _, doc in vec_ranked[:candidate_limit]]
        else:
            fused: dict[str, float] = {}
            docs: dict[str, dict[str, Any]] = {}
            for ranked in (bm25_ranked, vec_ranked):
                for rank, (tcin, _, doc) in enumerate(ranked, start=1):
                    fused[tcin] = fused.get(tcin, 0.0) + 1.0 / (60.0 + rank)
                    docs.setdefault(tcin, doc)
            candidates = []
            for tcin, score in sorted(fused.items(), key=lambda item: (-item[1], item[0]))[:candidate_limit]:
                doc = dict(docs[tcin])
                doc["score"] = round(score, 5)
                candidates.append(doc)

        reranked = False
        if rerank and candidates:
            ranker = self._load_reranker()
            if ranker:
                scores = ranker(query_text, [_rerank_text(doc) for doc in candidates])
                candidates = [doc for _, doc in sorted(zip(scores, candidates, strict=True), key=lambda item: -item[0])]
                reranked = True
        if brand_boost:
            candidates.sort(key=lambda doc: doc["brand"].casefold() != brand_boost.casefold())
        if title_query_tokens and not reranked:
            candidates.sort(key=lambda doc: _title_rank(doc, title_query_tokens), reverse=True)
        if effective_sort == "price_asc":
            candidates.sort(
                key=lambda doc: (
                    doc["price"] is None,
                    doc["price"] if doc["price"] is not None else float("inf"),
                )
            )
        elif effective_sort == "rating_desc":
            candidates.sort(
                key=lambda doc: (
                    doc["rating_avg"] is None,
                    -(doc["rating_avg"] or 0),
                    doc["price"] is None,
                    doc["price"] if doc["price"] is not None else float("inf"),
                )
            )
        final = candidates[:k]
        return {
            "query": q,
            "mode": effective_mode,
            "total_indexed": self.meta["total_docs"],
            "returned": len(final),
            "latency_ms": round((time.monotonic() - started) * 1000, 1),
            "results": final,
            "excluded_unknown_price": len(excluded_unknown_price),
            "parsed": {
                "clean_query": query_text,
                "filters": effective_filters,
                "sort": effective_sort,
                "brand_boost": brand_boost,
            },
        }
