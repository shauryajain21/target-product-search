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
