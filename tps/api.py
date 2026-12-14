"""Versioned authenticated API and backwards-compatible legacy routes."""

from __future__ import annotations

import os
from datetime import UTC, datetime
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from .checkout import CheckoutError, CheckoutService, CheckoutStore, HandoffProvider, ProviderRouter, RyeProvider
from .search import LEGACY_FIELDS


def _as_of(search) -> str:
    value = search.meta.get("built_at")
    if value:
        return value
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _legacy_result(result: dict[str, Any]) -> dict[str, Any]:
    output = {key: value for key, value in result.items() if key not in {"parsed", "excluded_unknown_price"}}
    output["results"] = []
    for row in result["results"]:
        legacy_row = {key: row.get(key) for key in LEGACY_FIELDS}
        if legacy_row["rating_avg"] is None:
            legacy_row["rating_avg"] = 0.0
        output["results"].append(legacy_row)
    return output


def create_app(search, store: CheckoutStore, settings: dict[str, Any] | None = None) -> FastAPI:
    settings = settings or {}

    def setting(name: str, default=None):
        return settings.get(name, os.getenv(name, default))

    api_keys = {value.strip() for value in str(setting("API_KEYS", "") or "").split(",") if value.strip()}
    admin_key = str(setting("ADMIN_KEY", "") or "")
    allow_no_auth = str(setting("ALLOW_NO_AUTH", "0")) == "1"
    rye_key = str(setting("RYE_API_KEY", "") or "")
    provider = settings.get("provider") or ProviderRouter(
        RyeProvider(api_key=rye_key, base_url=setting("RYE_BASE_URL")),
        HandoffProvider(),
    )
    service = settings.get("checkout_service") or CheckoutService(
        search,
        store,
        provider=provider,
        spend_approval_above=setting("SPEND_APPROVAL_ABOVE", 50),
        spend_max_per_order=setting("SPEND_MAX_PER_ORDER", 200),
        spend_max_per_day=setting("SPEND_MAX_PER_DAY", 500),
        final_total_tolerance_pct=setting("FINAL_TOTAL_TOLERANCE_PCT", 0.15),
        final_total_tolerance_abs=setting("FINAL_TOTAL_TOLERANCE_ABS", 10.00),
    )

    api = FastAPI(title="Target Product Search")

    def agent_auth(authorization: str | None = Header(default=None)):
        if not api_keys:
            if allow_no_auth:
                return None
            raise HTTPException(503, "API keys are not configured")
        token = (
            authorization.removeprefix("Bearer ").strip()
            if authorization and authorization.startswith("Bearer ")
            else ""
        )
        if token not in api_keys:
            raise HTTPException(401, "Invalid or missing bearer token")
        return token

    def admin_auth(authorization: str | None = Header(default=None)):
        token = (
            authorization.removeprefix("Bearer ").strip()
            if authorization and authorization.startswith("Bearer ")
            else ""
        )
        if not admin_key:
            raise HTTPException(503, "Admin key is not configured")
        if token == admin_key:
            return token
        if token in api_keys:
            raise HTTPException(403, "Admin key required")
        raise HTTPException(401, "Invalid or missing bearer token")

    def checkout_error(exc: CheckoutError):
        raise HTTPException(exc.status_code, str(exc)) from exc

    @api.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        body = {"detail": exc.detail}
        if request.url.path.startswith("/v1"):
            body["as_of"] = _as_of(search)
        return JSONResponse(status_code=exc.status_code, content=body, headers=exc.headers)

    @api.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        body = {"detail": jsonable_encoder(exc.errors())}
        if request.url.path.startswith("/v1"):
            body["as_of"] = _as_of(search)
        return JSONResponse(status_code=422, content=body)

    @api.get("/health")
    def health():
        return {
            "ok": True,
            "docs": search.meta["total_docs"],
            "hybrid": search.vec_index is not None,
        }

    @api.get("/stats")
    def stats():
        return search.meta

    @api.get("/search")
    def legacy_search(
        q: str = Query(..., min_length=1),
        mode: str = "hybrid",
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
        filters = {
            "brand": brand,
            "department": department,
            "category": category,
            "seller": seller,
            "min_rating": min_rating,
            "min_reviews": min_reviews,
            "min_price": min_price,
            "max_price": max_price,
            "on_sale": True if on_sale else None,
        }
        return _legacy_result(search.search(q, mode=mode, k=k, filters=filters))

    @api.get("/product/{tcin}")
    def legacy_product(tcin: str):
        product = search.get_product(tcin)
        if product is None:
            raise HTTPException(404, "Product not found")
        legacy_product = {key: product.get(key) for key in LEGACY_FIELDS}
        if legacy_product["rating_avg"] is None:
            legacy_product["rating_avg"] = 0.0
        return legacy_product

    @api.get("/v1/search")
    def versioned_search(
        q: str = Query(..., min_length=1),
        mode: str = "hybrid",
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
        in_stock: bool | None = None,
        parse_query: bool = Query(True, alias="parse"),
        rerank: bool = False,
        sort: str | None = None,
        _: str | None = Depends(agent_auth),
    ):
        filters = {
            "brand": brand,
            "department": department,
            "category": category,
            "seller": seller,
            "min_rating": min_rating,
            "min_reviews": min_reviews,
            "min_price": min_price,
            "max_price": max_price,
            "on_sale": on_sale,
            "in_stock": in_stock,
        }
        return {**search.search(q, mode, k, filters, parse_query, rerank, sort), "as_of": _as_of(search)}

    @api.get("/v1/products/{tcin}")
    def versioned_product(tcin: str, _: str | None = Depends(agent_auth)):
        product = search.get_product(tcin)
        if product is None:
            raise HTTPException(404, "Product not found")
        return {**product, "as_of": _as_of(search)}

    @api.post("/v1/checkouts")
    def create_checkout(
        payload: dict,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        _: str | None = Depends(agent_auth),
    ):
        try:
            checkout = service.create(payload, idempotency_key)
        except CheckoutError as exc:
            checkout_error(exc)
        return {**checkout, "as_of": _as_of(search)}

    @api.get("/v1/checkouts/{checkout_id}")
    def get_checkout(checkout_id: str, _: str | None = Depends(agent_auth)):
        try:
            checkout = service.status(checkout_id)
        except CheckoutError as exc:
            checkout_error(exc)
        return {**checkout, "as_of": _as_of(search)}

    @api.post("/v1/checkouts/{checkout_id}/confirm")
    def confirm_checkout(
        checkout_id: str,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        _: str | None = Depends(agent_auth),
    ):
        try:
            checkout = service.confirm(checkout_id, idempotency_key)
        except CheckoutError as exc:
            checkout_error(exc)
        return {**checkout, "as_of": _as_of(search)}

    @api.post("/v1/checkouts/{checkout_id}/final-total")
    def record_final_total(
        checkout_id: str,
        payload: dict,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        _: str | None = Depends(agent_auth),
    ):
        try:
            checkout = service.record_final_total(checkout_id, payload.get("total"), idempotency_key)
        except CheckoutError as exc:
            checkout_error(exc)
        return {**checkout, "as_of": _as_of(search)}

    @api.post("/v1/checkouts/{checkout_id}/complete")
    def complete_checkout(
        checkout_id: str,
        payload: dict,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        _: str | None = Depends(agent_auth),
    ):
        try:
            checkout = service.complete(
                checkout_id,
                payload.get("order_id"),
                payload.get("total"),
                idempotency_key,
            )
        except CheckoutError as exc:
            checkout_error(exc)
        return {**checkout, "as_of": _as_of(search)}

    @api.post("/v1/checkouts/{checkout_id}/cancel")
    def cancel_checkout(checkout_id: str, _: str | None = Depends(agent_auth)):
        try:
            checkout = service.get(checkout_id)
            if checkout["status"] in {"placed", "handoff"}:
                raise CheckoutError(409, "Confirmed checkout cannot be cancelled")
            checkout["status"] = "cancelled"
            checkout["reason"] = "cancelled by caller"
            checkout = store.save(checkout)
        except CheckoutError as exc:
            checkout_error(exc)
        return {**checkout, "as_of": _as_of(search)}

    @api.get("/v1/approvals")
    def list_approvals(_: str | None = Depends(admin_auth)):
        return {"approvals": store.approvals(), "as_of": _as_of(search)}

    @api.post("/v1/approvals/{checkout_id}/approve")
    def approve(checkout_id: str, _: str | None = Depends(admin_auth)):
        try:
            checkout = service.approve(checkout_id)
        except CheckoutError as exc:
            checkout_error(exc)
        return {**checkout, "as_of": _as_of(search)}

    @api.post("/v1/approvals/{checkout_id}/deny")
    def deny(checkout_id: str, payload: dict | None = None, _: str | None = Depends(admin_auth)):
        try:
            checkout = service.deny(checkout_id, payload.get("reason") if payload else None)
        except CheckoutError as exc:
            checkout_error(exc)
        return {**checkout, "as_of": _as_of(search)}

    return api
