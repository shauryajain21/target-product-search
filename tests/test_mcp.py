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
    }
    assert "approve" not in names


def test_search_tool_calls_authenticated_api_and_returns_compact_products(monkeypatch):
    requests = []

    def handle(request):
        requests.append(request)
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
                        "url": "https://www.target.com/p/lamp",
                        "description": "not returned",
                    }
                ],
            },
        )

    monkeypatch.setenv("TPS_API_URL", "http://search.test")
    monkeypatch.setenv("TPS_API_KEY", "agent-key")
    monkeypatch.setattr(mcp_server, "_transport", httpx.MockTransport(handle))
    result = json.loads(asyncio.run(mcp_server.search_products("lamp", max_price=20)))
    assert requests[0].url.path == "/v1/search"
    assert requests[0].headers["authorization"] == "Bearer agent-key"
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
        }
    ]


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
