import asyncio
import json

import httpx

import mcp_server


def test_mcp_lists_expected_tools_without_admin_approval(monkeypatch):
    names = {tool.name for tool in mcp_server.mcp._tool_manager.list_tools()}
    assert names == {
        "search_products",
        "get_product",
        "create_checkout",
        "get_checkout",
        "confirm_checkout",
        "record_final_total",
        "complete_checkout",
        "cancel_checkout",
        "start_browser_run",
        "get_browser_run",
        "submit_sign_in_code",
        "cancel_browser_run",
    }
    assert "approve" not in names
    assert not any("place" in name for name in names)


def test_search_tool_calls_authenticated_api_and_returns_compact_products(monkeypatch):
    requests = []

    def handle(request):
        requests.append(request)
        if request.url.path == "/v1/products/1":
            return httpx.Response(
                200,
                json={
                    "as_of": "2025-01-02T03:04:05Z",
                    "tcin": "1",
                    "title": "Lamp",
                    "price": 10,
                    "image_url": "https://images.test/lamp.jpg",
                },
            )
        return httpx.Response(
            200,
            json={
                "as_of": "2025-01-02T03:04:05Z",
                "results": [
                    {
                        "tcin": "1",
                        "title": "Lamp",
                        "brand": "Brand",
                        "price": 10,
                        "image_url": "https://images.test/lamp.jpg",
                        "url": "https://www.target.com/p/lamp",
                        "description": "not returned",
                    }
                ],
            },
        )

    monkeypatch.delenv("TPS_SEARCH_URL", raising=False)
    monkeypatch.delenv("TPS_SEARCH_KEY", raising=False)
    monkeypatch.setenv("TPS_API_URL", "http://search.test")
    monkeypatch.setenv("TPS_API_KEY", "agent-key")
    monkeypatch.setattr(mcp_server, "_transport", httpx.MockTransport(handle))
    result = json.loads(asyncio.run(mcp_server.search_products("lamp", max_price=20)))
    product = json.loads(asyncio.run(mcp_server.get_product("1")))
    assert requests[0].url.path == "/v1/search"
    assert requests[0].headers["authorization"] == "Bearer agent-key"
    assert requests[1].url.path == "/v1/products/1"
    assert requests[1].headers["authorization"] == "Bearer agent-key"
    assert result["results"] == [
        {
            "tcin": "1",
            "title": "Lamp",
            "brand": "Brand",
            "price": 10,
            "reg_price": None,
            "on_sale": None,
            "rating_avg": None,
            "review_count": None,
            "url": "https://www.target.com/p/lamp",
            "image_url": "https://images.test/lamp.jpg",
        }
    ]
    assert product["product"]["image_url"] == "https://images.test/lamp.jpg"


def test_search_url_routes_search_and_product_but_checkout_stays_on_api(monkeypatch):
    requests = []

    def handle(request):
        requests.append(request)
        if request.url.path == "/v1/search":
            payload = {
                "as_of": "2025-01-02T03:04:05Z",
                "results": [{"tcin": "1", "title": "PS5 game", "price": 20, "image_url": "https://images.test/1.jpg"}],
            }
        elif request.url.path == "/v1/products/1":
            payload = {
                "as_of": "2025-01-02T03:04:05Z",
                "tcin": "1",
                "title": "PS5 game",
                "price": 20,
                "image_url": "https://images.test/1.jpg",
            }
        else:
            payload = {
                "id": "checkout-1",
                "status": "ready",
                "items": [{"tcin": "1", "quantity": 1, "unit_price": 20, "line_total": 20}],
            }
        return httpx.Response(200, json=payload)

    monkeypatch.setenv("TPS_API_URL", "http://shopper.test")
    monkeypatch.setenv("TPS_API_KEY", "api-key")
    monkeypatch.setenv("TPS_SEARCH_URL", "http://index.test")
    monkeypatch.setenv("TPS_SEARCH_KEY", "search-key")
    monkeypatch.setattr(mcp_server, "_transport", httpx.MockTransport(handle))

    search = json.loads(asyncio.run(mcp_server.search_products("ps5 game")))
    product = json.loads(asyncio.run(mcp_server.get_product("1")))
    checkout = json.loads(asyncio.run(mcp_server.create_checkout([{"tcin": "1", "quantity": 1}])))

    assert [(request.method, request.url.host, request.url.path) for request in requests] == [
        ("GET", "index.test", "/v1/search"),
        ("GET", "index.test", "/v1/products/1"),
        ("POST", "shopper.test", "/v1/checkouts"),
    ]
    assert [request.headers["authorization"] for request in requests] == [
        "Bearer search-key",
        "Bearer search-key",
        "Bearer api-key",
    ]
    assert requests[0].url.params["q"] == "ps5 game"
    assert search["results"][0]["image_url"] == "https://images.test/1.jpg"
    assert product["product"]["price"] == 20
    assert checkout["id"] == "checkout-1"


def test_browser_completion_tools_call_final_total_and_complete_routes(monkeypatch):
    requests = []

    def handle(request):
        requests.append(request)
        if request.url.path.endswith("/final-total"):
            return httpx.Response(
                200,
                json={
                    "id": "checkout-1",
                    "status": "handoff",
                    "final_total": 20.0,
                    "final_total_at": "2025-01-02T03:04:05Z",
                    "final_total_ok": True,
                },
            )
        return httpx.Response(
            200,
            json={
                "id": "checkout-1",
                "status": "placed",
                "order_id": "ORDER-1",
                "placed_total": 20.0,
                "placed_at": "2025-01-02T03:04:06Z",
            },
        )

    monkeypatch.setenv("TPS_API_URL", "http://search.test")
    monkeypatch.setenv("TPS_API_KEY", "agent-key")
    monkeypatch.setattr(mcp_server, "_transport", httpx.MockTransport(handle))
    final_total = json.loads(asyncio.run(mcp_server.record_final_total("checkout-1", 20)))
    completed = json.loads(asyncio.run(mcp_server.complete_checkout("checkout-1", "ORDER-1", 20)))

    assert [request.url.path for request in requests] == [
        "/v1/checkouts/checkout-1/final-total",
        "/v1/checkouts/checkout-1/complete",
    ]
    assert [request.method for request in requests] == ["POST", "POST"]
    assert [json.loads(request.content) for request in requests] == [
        {"total": 20},
        {"order_id": "ORDER-1", "total": 20},
    ]
    assert final_total["final_total_ok"] is True
    assert completed["order_id"] == "ORDER-1"
    assert completed["placed_total"] == 20


def test_browser_run_tools_call_authenticated_routes_without_place_tool(monkeypatch):
    requests = []

    def handle(request):
        requests.append(request)
        if request.url.path.endswith("/browser-runs"):
            payload = {"run_id": "run-1", "status": "starting", "as_of": "2025-01-02T03:04:05Z"}
        elif request.url.path.endswith("/code"):
            payload = {"run_id": "run-1", "status": "needs_human", "reason": "sign_in_code"}
        elif request.url.path.endswith("/cancel"):
            payload = {"run_id": "run-1", "status": "cancelled"}
        else:
            payload = {"run_id": "run-1", "status": "awaiting_approval", "totals": {"total": 43.44}}
        return httpx.Response(200, json=payload)

    monkeypatch.setenv("TPS_API_URL", "http://search.test")
    monkeypatch.setenv("TPS_API_KEY", "agent-key")
    monkeypatch.setattr(mcp_server, "_transport", httpx.MockTransport(handle))
    started = json.loads(asyncio.run(mcp_server.start_browser_run("checkout-1", dry_run=True, guest=True)))
    fetched = json.loads(asyncio.run(mcp_server.get_browser_run("run-1")))
    coded = json.loads(asyncio.run(mcp_server.submit_sign_in_code("run-1", "123456")))
    cancelled = json.loads(asyncio.run(mcp_server.cancel_browser_run("run-1")))

    assert [request.url.path for request in requests] == [
        "/v1/checkouts/checkout-1/browser-runs",
        "/v1/browser-runs/run-1",
        "/v1/browser-runs/run-1/code",
        "/v1/browser-runs/run-1/cancel",
    ]
    assert all(request.headers["authorization"] == "Bearer agent-key" for request in requests)
    assert json.loads(requests[0].content) == {"dry_run": True, "guest": True}
    assert json.loads(requests[2].content) == {"code": "123456"}
    assert started["status"] == "starting"
    assert fetched["status"] == "awaiting_approval"
    assert coded["reason"] == "sign_in_code"
    assert cancelled["status"] == "cancelled"
