"""Stdio MCP tools for the versioned Target product-search API."""

from __future__ import annotations

import json
import os
from typing import Any

import httpx
from mcp.server.fastmcp import FastMCP

mcp = FastMCP("Target Product Search")
_transport = None
PRODUCT_FIELDS = (
    "tcin",
    "title",
    "brand",
    "price",
    "reg_price",
    "on_sale",
    "rating_avg",
    "review_count",
    "url",
    "image_url",
)


async def _request(
    method: str,
    path: str,
    *,
    base_url_override: str | None = None,
    api_key_override: str | None = None,
    **kwargs,
) -> dict[str, Any]:
    base_url = (base_url_override or os.getenv("TPS_API_URL", "http://127.0.0.1:8000")).rstrip("/")
    api_key = api_key_override if api_key_override is not None else os.getenv("TPS_API_KEY", "")
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    async with httpx.AsyncClient(transport=_transport, timeout=20) as client:
        response = await client.request(method, f"{base_url}/v1/{path.lstrip('/')}", headers=headers, **kwargs)
    if response.is_error:
        raise RuntimeError(f"Target Product Search API returned HTTP {response.status_code}")
    return response.json()


async def _search_request(method: str, path: str, **kwargs) -> dict[str, Any]:
    search_url = os.getenv("TPS_SEARCH_URL", "").strip()
    if search_url:
        return await _request(
            method,
            path,
            base_url_override=search_url,
            api_key_override=os.getenv("TPS_SEARCH_KEY", ""),
            **kwargs,
        )
    return await _request(method, path, **kwargs)


def _compact_product(product: dict[str, Any]) -> dict[str, Any]:
    return {key: product.get(key) for key in PRODUCT_FIELDS}


def _compact_checkout(checkout: dict[str, Any]) -> dict[str, Any]:
    fields = (
        "id",
        "status",
        "estimated_subtotal",
        "estimated_total",
        "final_total",
        "final_total_at",
        "final_total_ok",
        "order_id",
        "placed_total",
        "placed_at",
        "created_at",
        "updated_at",
        "confirmed_at",
        "approved",
        "reason",
        "continue_urls",
        "as_of",
    )
    output = {key: checkout.get(key) for key in fields if key in checkout}
    provider = checkout.get("provider_result")
    if provider:
        output["provider_result"] = {
            key: provider.get(key)
            for key in ("provider", "status", "estimated_total", "quotes", "continue_urls")
            if key in provider
        }
    output["items"] = [
        {key: item.get(key) for key in ("tcin", "quantity", "unit_price", "line_total", "title", "url")}
        for item in checkout.get("items", [])
    ]
    return output


def _compact_browser_run(run: dict[str, Any]) -> dict[str, Any]:
    fields = (
        "run_id",
        "checkout_id",
        "dry_run",
        "guest",
        "status",
        "reason",
        "live_view_url",
        "totals",
        "final_total_check",
        "order_id",
        "charged_total",
        "place_clicked",
        "cart_restored",
        "updated_at",
        "log",
        "as_of",
    )
    return {key: run.get(key) for key in fields if key in run}


@mcp.tool()
async def search_products(
    query: str,
    min_price: float | None = None,
    max_price: float | None = None,
    min_rating: float | None = None,
    brand: str | None = None,
    on_sale: bool | None = None,
    k: int = 10,
) -> str:
    """Search Target products and return compact matching results."""
    params = {
        "q": query,
        "min_price": min_price,
        "max_price": max_price,
        "min_rating": min_rating,
        "brand": brand,
        "on_sale": on_sale,
        "k": k,
        "parse": True,
    }
    payload = await _search_request(
        "GET", "search", params={key: value for key, value in params.items() if value is not None}
    )
    return json.dumps(
        {"as_of": payload.get("as_of"), "results": [_compact_product(row) for row in payload.get("results", [])]},
        separators=(",", ":"),
    )


@mcp.tool()
async def get_product(tcin: str) -> str:
    """Fetch a single Target product by TCIN."""
    payload = await _search_request("GET", f"products/{tcin}")
    return json.dumps({"as_of": payload.get("as_of"), "product": _compact_product(payload)}, separators=(",", ":"))


@mcp.tool()
async def create_checkout(
    items: list[dict[str, Any]],
    buyer: dict[str, Any] | None = None,
    ship_to: dict[str, Any] | None = None,
) -> str:
    """Create a guarded checkout request."""
    payload = await _request(
        "POST",
        "checkouts",
        json={"items": items, "buyer": buyer, "ship_to": ship_to},
    )
    return json.dumps(_compact_checkout(payload), separators=(",", ":"))


@mcp.tool()
async def get_checkout(checkout_id: str) -> str:
    """Get the status of a checkout request."""
    return json.dumps(_compact_checkout(await _request("GET", f"checkouts/{checkout_id}")), separators=(",", ":"))


@mcp.tool()
async def confirm_checkout(checkout_id: str) -> str:
    """Confirm a ready checkout request using its guarded provider."""
    payload = await _request("POST", f"checkouts/{checkout_id}/confirm")
    return json.dumps(_compact_checkout(payload), separators=(",", ":"))


@mcp.tool()
async def record_final_total(checkout_id: str, total: float) -> str:
    """Call with Target's order total before placing the order; do not place the order unless status is still handoff."""
    payload = await _request("POST", f"checkouts/{checkout_id}/final-total", json={"total": total})
    return json.dumps(_compact_checkout(payload), separators=(",", ":"))


@mcp.tool()
async def complete_checkout(checkout_id: str, order_id: str, total: float) -> str:
    """Record the Target order number after the order was placed."""
    payload = await _request(
        "POST",
        f"checkouts/{checkout_id}/complete",
        json={"order_id": order_id, "total": total},
    )
    return json.dumps(_compact_checkout(payload), separators=(",", ":"))


@mcp.tool()
async def cancel_checkout(checkout_id: str) -> str:
    """Cancel a checkout request that has not been confirmed."""
    payload = await _request("POST", f"checkouts/{checkout_id}/cancel")
    return json.dumps(_compact_checkout(payload), separators=(",", ":"))


@mcp.tool()
async def start_browser_run(checkout_id: str, dry_run: bool = False, guest: bool = False) -> str:
    """Start a managed Target browser run after confirming the checkout."""
    payload = await _request(
        "POST",
        f"checkouts/{checkout_id}/browser-runs",
        json={"dry_run": dry_run, "guest": guest},
    )
    return json.dumps(_compact_browser_run(payload), separators=(",", ":"))


@mcp.tool()
async def get_browser_run(run_id: str) -> str:
    """Get the latest status of a managed Target browser run."""
    payload = await _request("GET", f"browser-runs/{run_id}")
    return json.dumps(_compact_browser_run(payload), separators=(",", ":"))


@mcp.tool()
async def submit_sign_in_code(run_id: str, code: str) -> str:
    """Submit a user-provided one-time Target sign-in code."""
    payload = await _request("POST", f"browser-runs/{run_id}/code", json={"code": code})
    return json.dumps(_compact_browser_run(payload), separators=(",", ":"))


@mcp.tool()
async def cancel_browser_run(run_id: str) -> str:
    """Cancel a managed Target browser run before an order is placed."""
    payload = await _request("POST", f"browser-runs/{run_id}/cancel")
    return json.dumps(_compact_browser_run(payload), separators=(",", ":"))


if __name__ == "__main__":
    mcp.run(transport="stdio")
