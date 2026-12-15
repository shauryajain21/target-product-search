import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
from fastapi.testclient import TestClient

from tps.api import create_app
from tps.build import build_tantivy
from tps.catalog import load_records, normalize
from tps.checkout import CheckoutStore
from tps.search import ProductSearch

ROOT = Path(__file__).parents[1]


def _build(tmp_path, extra_rows=()):
    rows = [
        normalize(row) for name in ("sample_100_target_1p.json", "sample_100.json") for row in load_records(ROOT / name)
    ]
    rows.extend(normalize(row) for row in extra_rows)
    meta = build_tantivy(rows, tmp_path / "index")
    return ProductSearch(tmp_path / "index"), meta


def test_builds_local_tantivy_and_finds_target_sample(tmp_path):
    search, meta = _build(tmp_path)
    result = search.search("aespa lemonade cd", mode="bm25", k=5)
    assert meta["total_docs"] == 200
    assert result["results"][0]["tcin"] == "1011099367"
    assert Path(tmp_path / "index" / "brands.json").exists()


def test_bm25_query_with_hyphen_finds_oxo_ladle(tmp_path):
    search, _ = _build(tmp_path)

    result = search.search("OXO Steel - Ladle", mode="bm25", k=5, parse_query=True)

    assert any(row["tcin"] == "1011257837" for row in result["results"])


def test_api_search_treats_query_syntax_as_plain_terms(tmp_path):
    search, _ = _build(tmp_path)
    client = TestClient(
        create_app(
            search,
            CheckoutStore(tmp_path / "state.db"),
            {"ALLOW_NO_AUTH": "1"},
        )
    )
    queries = (
        ("OXO Steel - Ladle", True),
        ("OXO: Steel Ladle", True),
        ('"OXO Steel Ladle', True),
        ("OXO Steel (Ladle", True),
        ("OXO Steel + Ladle ^ ~ * [Ladle] {Steel} ! \\ /", True),
        ("OXO AND Steel Ladle", True),
        ("OXO OR Steel Ladle", True),
        ("OXO NOT Steel Ladle", True),
        ("AND", None),
        ("OR", None),
        ("NOT", None),
        ("-", False),
    )

    for query, expect_ladle in queries:
        for path in ("/search", "/v1/search"):
            response = client.get(path, params={"q": query, "mode": "bm25"})

            assert response.status_code == 200, (path, query)
            results = response.json()["results"]
            if expect_ladle:
                assert any(row["tcin"] == "1011257837" for row in results), (path, query)
            elif expect_ladle is False:
                assert results == [], (path, query)


def test_api_search_lowercases_tantivy_terms_before_parsing(tmp_path):
    search, _ = _build(tmp_path)
    client = TestClient(
        create_app(
            search,
            CheckoutStore(tmp_path / "state.db"),
            {"ALLOW_NO_AUTH": "1"},
        )
    )

    for query in ("2-IN-1 vacuum", "a IN b"):
        response = client.get("/v1/search", params={"q": query, "mode": "bm25"})

        assert response.status_code == 200, query
        assert isinstance(response.json()["results"], list)


def test_title_coverage_ranks_exact_mario_kart_game_first(tmp_path):
    rows = [
        {
            "tcin": "82657930",
            "url": "https://www.target.com/p/mario-kart-8-deluxe/-/A-82657930",
            "title": "Mario Kart 8 Deluxe - Nintendo Switch",
            "brand": "Nintendo",
            "price": 59.99,
            "rating_avg": 4.8,
        },
        {
            "tcin": "mario-kart-fleece",
            "url": "https://example.test/mario-kart-fleece",
            "title": "Mario Kart Boy's Fleece Shirt",
            "brand": "Nintendo",
            "price": 11.99,
            "rating_avg": 3.7,
        },
        {
            "tcin": "mario-rabbids",
            "url": "https://example.test/mario-rabbids",
            "title": "Mario + Rabbids Nintendo Switch",
            "brand": "Ubisoft",
            "price": 39.99,
            "rating_avg": 5.0,
        },
        {
            "tcin": "minecraft-switch",
            "url": "https://example.test/minecraft-switch",
            "title": "Minecraft Nintendo Switch",
            "brand": "Mojang",
            "price": 29.99,
            "rating_avg": 4.6,
        },
    ]
    search, _ = _build(tmp_path, rows)

    class RecordingSearcher:
        def __init__(self, wrapped):
            self.wrapped = wrapped
            self.limit = 0

        def search(self, query, limit):
            self.limit = limit
            return self.wrapped.search(query, limit)

        def doc(self, address):
            return self.wrapped.doc(address)

    recorder = RecordingSearcher(search.searcher)
    search.searcher = recorder

    for query in (
        "mario kart 8 deluxe",
        "buy mario kart deluxe",
        "mario kart nintendo switch",
        "Mario Kart 8 Deluxe - Nintendo Switch",
    ):
        result = search.search(query, mode="bm25", k=10, parse_query=True)
        assert result["results"][0]["tcin"] == "82657930", query
        assert recorder.limit >= 200

    price_sorted = search.search("mario kart 8 deluxe", mode="bm25", k=10, sort="price_asc")
    assert price_sorted["results"][0]["tcin"] != "82657930"
    price_key = lambda row: (row["price"] is None, row["price"] if row["price"] is not None else float("inf"))
    assert [price_key(row) for row in price_sorted["results"]] == sorted(
        price_key(row) for row in price_sorted["results"]
    )

    rating_sorted = search.search("mario kart 8 deluxe", mode="bm25", k=10, sort="rating_desc")
    assert rating_sorted["results"][0]["tcin"] != "82657930"
    assert [row["rating_avg"] for row in rating_sorted["results"]] == sorted(
        (row["rating_avg"] for row in rating_sorted["results"]),
        reverse=True,
    )


def test_price_parse_and_filters_apply_to_bm25_branch(tmp_path):
    search, _ = _build(tmp_path)
    result = search.search("music under $20", mode="bm25", k=10, parse_query=True)
    assert result["parsed"]["filters"]["max_price"] == 20
    assert result["results"]
    assert all(row["price"] <= 20 for row in result["results"])
    too_cheap = search.search("aespa lemonade cd", mode="bm25", k=10, filters={"max_price": 10})
    assert all(row["price"] is None or row["price"] <= 10 for row in too_cheap["results"])


def test_unknown_price_count_stock_unknown_and_reranker(tmp_path):
    extra = [
        {
            "tcin": "extra",
            "url": "https://www.target.com/p/extra",
            "title": "aespa lemonade special edition",
            "brand": "Universal Music Group",
            "price": None,
            "in_stock": None,
        },
        {
            "tcin": "extra-priced",
            "url": "https://www.target.com/p/extra-priced",
            "title": "aespa lemonade collector edition",
            "brand": "Universal Music Group",
            "price": 12.0,
            "in_stock": None,
        },
    ]
    search, _ = _build(tmp_path, extra)
    filtered = search.search("lemonade", mode="bm25", k=10, filters={"min_price": 10, "in_stock": True})
    assert filtered["excluded_unknown_price"] == 1
    assert any(row["tcin"] == "extra-priced" and row["in_stock"] is None for row in filtered["results"])
    rated = search.search("lemonade", mode="bm25", k=10, filters={"min_rating": 0})
    assert all(row["rating_avg"] is not None for row in rated["results"])
    search.reranker = lambda query, documents: [1 if "collector" in text else 0 for text in documents]
    reranked = search.search("lemonade", mode="bm25", k=5, rerank=True)
    assert reranked["results"][0]["tcin"] == "extra-priced"


def test_vector_branch_applies_price_filters(tmp_path):
    extra = [
        {
            "tcin": "extra-priced",
            "url": "https://www.target.com/p/extra-priced",
            "title": "aespa lemonade collector edition",
            "brand": "Universal Music Group",
            "price": 12.0,
        }
    ]
    index_dir = tmp_path / "index"
    rows = [
        normalize(row) for name in ("sample_100_target_1p.json", "sample_100.json") for row in load_records(ROOT / name)
    ]
    rows.extend(normalize(row) for row in extra)
    build_tantivy(rows, index_dir)
    doc_ids = json.loads((index_dir / "doc_id_to_tcin.json").read_text())
    target_id = doc_ids.index("1011099367")
    extra_id = doc_ids.index("extra-priced")

    class Embedder:
        def __init__(self):
            self.queries = []

        def embed(self, queries):
            self.queries.extend(queries)
            return iter([np.zeros(384, dtype=np.float32)])

    class VectorIndex:
        def search(self, _, __):
            return SimpleNamespace(keys=np.array([target_id, extra_id]), distances=np.array([0.1, 0.2]))

    embedder = Embedder()
    search = ProductSearch(index_dir, embedder=embedder, vec_index=VectorIndex())
    result = search.search("lemonade", mode="vector", k=10, filters={"max_price": 13})
    assert [row["tcin"] for row in result["results"]] == ["extra-priced"]

    query = "headphones that are not wireless"
    search.search(query, mode="vector", k=10)
    assert embedder.queries[-1] == f"Represent this sentence for searching relevant passages: {query}"


def test_brand_boost_follows_rerank_and_explicit_brand_remains_a_filter(tmp_path):
    extra = [
        {
            "tcin": "sony-headphones",
            "url": "https://example.test/sony-headphones",
            "title": "wireless headphones",
            "brand": "Sony Pictures",
        },
        {
            "tcin": "acme-headphones",
            "url": "https://example.test/acme-headphones",
            "title": "wireless headphones",
            "brand": "Acme",
        },
    ]
    search, _ = _build(tmp_path, extra)
    search.reranker = lambda _, docs: [1 if "acme" in text.casefold() else 0 for text in docs]
    query = "Sony Pictures wireless headphones"
    boosted = search.search(query, mode="bm25", k=10, parse_query=True, rerank=True)
    assert boosted["parsed"]["brand_boost"] == "Sony Pictures"
    assert boosted["parsed"]["clean_query"] == query
    assert boosted["parsed"]["filters"].get("brand") is None
    assert boosted["results"][0]["brand"] == "Sony Pictures"

    explicit = search.search(query, mode="bm25", k=10, parse_query=True, filters={"brand": "Acme"})
    assert explicit["parsed"]["filters"]["brand"] == "Acme"
    assert explicit["results"]
    assert all(row["brand"] == "Acme" for row in explicit["results"])
