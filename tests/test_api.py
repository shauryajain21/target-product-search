from typing import ClassVar

from fastapi.testclient import TestClient

from tps.api import create_app
from tps.checkout import CheckoutStore

AS_OF = "2025-01-02T03:04:05Z"
PRODUCT = {
    "tcin": "1011099367",
    "title": "aespa lemonade cd",
    "url": "https://www.target.com/p/aespa",
    "brand": "Universal Music Group",
    "price": 15.97,
    "rating_avg": 4.5,
    "review_count": 10,
}


class FakeSearch:
    meta: ClassVar = {"total_docs": 1, "built_at": AS_OF, "top_brands": []}
    vec_index = None

    def get_product(self, tcin):
        return dict(PRODUCT) if tcin == PRODUCT["tcin"] else None

    def search(self, q, mode="hybrid", k=20, filters=None, parse_query=False, rerank=False, sort=None):
        return {
            "query": q,
            "mode": mode,
            "total_indexed": 1,
            "returned": 1,
            "latency_ms": 1.0,
            "results": [{**PRODUCT, "score": 1.0, "in_stock": None, "observed_at": None}],
            "excluded_unknown_price": 0,
            "parsed": {"clean_query": q, "filters": {}, "sort": None},
        }


def test_versioned_auth_admin_scope_and_as_of(tmp_path):
    store = CheckoutStore(tmp_path / "state.db")
    app = create_app(FakeSearch(), store, {"API_KEYS": "agent-key", "ADMIN_KEY": "admin-key"})
    client = TestClient(app)

    assert client.get("/v1/search", params={"q": "music"}).status_code == 401
    headers = {"Authorization": "Bearer agent-key"}
    response = client.get("/v1/search", params={"q": "music"}, headers=headers)
    assert response.status_code == 200
    assert response.json()["as_of"] == AS_OF
    assert response.json()["parsed"]["clean_query"] == "music"

    create = client.post(
        "/v1/checkouts",
        headers=headers,
        json={"items": [{"tcin": PRODUCT["tcin"], "quantity": 4}]},
    )
    assert create.status_code == 200
    assert create.json()["status"] == "needs_approval"
    denied = client.post(f"/v1/approvals/{create.json()['id']}/approve", headers=headers)
    assert denied.status_code == 403
    approved = client.post(
        f"/v1/approvals/{create.json()['id']}/approve",
        headers={"Authorization": "Bearer admin-key"},
    )
    assert approved.status_code == 200
    assert approved.json()["as_of"] == AS_OF


def test_browser_completion_routes_require_agent_auth_and_return_checkout_fields(tmp_path):
    store = CheckoutStore(tmp_path / "state.db")
    client = TestClient(create_app(FakeSearch(), store, {"API_KEYS": "agent-key"}))

    assert client.post("/v1/checkouts/missing/final-total", json={"total": 20}).status_code == 401
    assert (
        client.post(
            "/v1/checkouts/missing/complete",
            json={"order_id": "ORDER-1", "total": 20},
        ).status_code
        == 401
    )

    headers = {"Authorization": "Bearer agent-key"}
    created = client.post(
        "/v1/checkouts",
        headers=headers,
        json={"items": [{"tcin": PRODUCT["tcin"], "quantity": 1}]},
    )
    checkout_id = created.json()["id"]
    assert client.post(f"/v1/checkouts/{checkout_id}/confirm", headers=headers).json()["status"] == "handoff"

    final_total = client.post(
        f"/v1/checkouts/{checkout_id}/final-total",
        headers={**headers, "Idempotency-Key": "final-total-1"},
        json={"total": 26},
    )
    assert final_total.status_code == 200
    assert final_total.json()["status"] == "handoff"
    assert final_total.json()["final_total_ok"] is True
    assert final_total.json()["as_of"] == AS_OF

    completed = client.post(
        f"/v1/checkouts/{checkout_id}/complete",
        headers={**headers, "Idempotency-Key": "complete-1"},
        json={"order_id": "ORDER-1", "total": 26.01},
    )
    assert completed.status_code == 200
    assert completed.json()["status"] == "placed"
    assert completed.json()["order_id"] == "ORDER-1"
    assert completed.json()["placed_total"] == 26.01
    assert completed.json()["as_of"] == AS_OF

    fetched = client.get(f"/v1/checkouts/{checkout_id}", headers=headers)
    assert fetched.json()["final_total"] == 26
    assert fetched.json()["final_total_ok"] is True
    assert fetched.json()["order_id"] == "ORDER-1"
    assert fetched.json()["placed_total"] == 26.01


def test_final_total_tolerance_settings_are_wired_from_settings(tmp_path):
    store = CheckoutStore(tmp_path / "state.db")
    client = TestClient(
        create_app(
            FakeSearch(),
            store,
            {
                "API_KEYS": "agent-key",
                "FINAL_TOTAL_TOLERANCE_PCT": "0",
                "FINAL_TOTAL_TOLERANCE_ABS": "0",
            },
        )
    )
    headers = {"Authorization": "Bearer agent-key"}
    created = client.post(
        "/v1/checkouts",
        headers=headers,
        json={"items": [{"tcin": PRODUCT["tcin"], "quantity": 1}]},
    )
    checkout_id = created.json()["id"]
    client.post(f"/v1/checkouts/{checkout_id}/confirm", headers=headers)

    response = client.post(
        f"/v1/checkouts/{checkout_id}/final-total",
        headers=headers,
        json={"total": 15.98},
    )
    assert response.status_code == 200
    assert response.json()["status"] == "blocked"
    assert response.json()["reason"] == "final_total_exceeds_estimate"


def test_unconfigured_api_keys_return_503_and_legacy_search_shape_is_unchanged(tmp_path):
    client = TestClient(
        create_app(FakeSearch(), CheckoutStore(tmp_path / "state.db"), {"API_KEYS": "", "ALLOW_NO_AUTH": "0"})
    )
    assert client.get("/v1/search", params={"q": "music"}).status_code == 503

    legacy = client.get("/search", params={"q": "music"})
    assert legacy.status_code == 200
    body = legacy.json()
    assert set(body) == {"query", "mode", "total_indexed", "returned", "latency_ms", "results"}
    assert "in_stock" not in body["results"][0]
    assert client.get(f"/product/{PRODUCT['tcin']}").json()["tcin"] == PRODUCT["tcin"]
