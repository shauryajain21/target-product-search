"""Versioned authenticated API and backwards-compatible legacy routes."""

from __future__ import annotations

import os
import re
import threading
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .browser.runs import TERMINAL_RUN_STATUSES, BrowserRunner, RunStore
from .checkout import CheckoutError, CheckoutService, CheckoutStore, HandoffProvider, ProviderRouter, RyeProvider
from .search import LEGACY_FIELDS


class BrowserRunRequest(BaseModel):
    dry_run: bool = False
    guest: bool = False


class BrowserCodeRequest(BaseModel):
    code: str = Field(min_length=1)


class BrowserPlaceRequest(BaseModel):
    expected_total: float


_BROWSER_RUN_ID = re.compile(r"^[0-9a-f]{32}$")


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


def create_app(
    search,
    store: CheckoutStore,
    settings: dict[str, Any] | None = None,
    browser_runner: BrowserRunner | None = None,
    run_store: RunStore | None = None,
) -> FastAPI:
    settings = settings or {}

    def setting(name: str, default=None):
        return settings.get(name, os.getenv(name, default))

    api_keys = {value.strip() for value in str(setting("API_KEYS", "") or "").split(",") if value.strip()}
    admin_key = str(setting("ADMIN_KEY", "") or "")
    allow_no_auth = str(setting("ALLOW_NO_AUTH", "0")) == "1"
    browser_run_lock = threading.RLock()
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
        catalog_url=setting("TPS_CATALOG_URL", ""),
        catalog_fetch=settings.get("catalog_fetch"),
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

    def browser_runs_required():
        if browser_runner is None or run_store is None:
            raise HTTPException(501, "Browser runs are not configured")

    def validate_browser_run_id(run_id: str):
        if not _BROWSER_RUN_ID.fullmatch(run_id):
            raise HTTPException(404, "Browser run not found")

    def browser_run_is_stale(state: dict[str, Any]) -> bool:
        try:
            updated_at = datetime.fromisoformat(str(state.get("updated_at")))
        except ValueError:
            return False
        if updated_at.tzinfo is None:
            updated_at = updated_at.replace(tzinfo=UTC)
        return datetime.now(UTC) - updated_at > timedelta(minutes=45)

    def expire_if_lost(run_id: str, state: dict[str, Any] | None) -> dict[str, Any] | None:
        if (
            state is None
            or state.get("status") in TERMINAL_RUN_STATUSES
            or state.get("place_clicked")
            or not browser_run_is_stale(state)
        ):
            return state
        log = list(state.get("log", []))
        log.append("Browser worker considered lost after 45 minutes")
        state.update(
            status="expired",
            reason="worker_lost",
            updated_at=datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z"),
            log=log[-20:],
        )
        run_store.put(run_id, state)
        return state

    def browser_run_response(state: dict[str, Any]) -> dict[str, Any]:
        response = {**state, "as_of": _as_of(search)}
        if response.get("status") != "needs_human":
            response["live_view_url"] = None
        return response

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

    @api.post("/v1/checkouts/{checkout_id}/browser-runs")
    def start_browser_run(
        checkout_id: str,
        payload: BrowserRunRequest,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        _: str | None = Depends(agent_auth),
    ):
        browser_runs_required()
        if payload.guest and not payload.dry_run:
            raise HTTPException(422, "Guest mode is dry-run only")
        with browser_run_lock:
            active_slot = f"browser-active:{checkout_id}"
            active_id = run_store.get(active_slot)
            active_state = run_store.get(active_id) if active_id else None
            active_state = expire_if_lost(active_id, active_state) if active_id else active_state

            idempotency_slot = f"browser-run-idempotency:{checkout_id}:{idempotency_key}" if idempotency_key else None
            if idempotency_slot:
                existing_id = run_store.get(idempotency_slot)
                if existing_id:
                    existing_state = run_store.get(existing_id)
                    if existing_state:
                        existing_state = expire_if_lost(existing_id, existing_state)
                        return browser_run_response(existing_state)

            if active_state and active_state.get("place_clicked"):
                raise HTTPException(409, "An order may already have been placed for this checkout")

            try:
                checkout = service.get(checkout_id)
            except CheckoutError as exc:
                checkout_error(exc)
            if checkout["status"] != "handoff":
                raise HTTPException(409, "Checkout must be in handoff before starting a browser run")

            if active_state and active_state.get("status") not in TERMINAL_RUN_STATUSES:
                raise HTTPException(409, "Another browser run is active for this checkout")

            run_id = uuid.uuid4().hex
            state = {
                "run_id": run_id,
                "checkout_id": checkout_id,
                "dry_run": payload.dry_run,
                "guest": payload.guest,
                "status": "starting",
                "reason": None,
                "live_view_url": None,
                "totals": {"subtotal": None, "shipping": None, "tax": None, "total": None},
                "final_total_check": {"status": None, "reason": None},
                "order_id": None,
                "charged_total": None,
                "place_clicked": False,
                "cart_restored": False,
                "updated_at": datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z"),
                "log": [],
            }
            run_store.put(run_id, state)
            run_store.put(active_slot, run_id)
            if idempotency_slot:
                run_store.put(idempotency_slot, run_id)
            try:
                browser_runner.start(
                    run_id,
                    checkout_id,
                    checkout.get("items", []),
                    payload.dry_run,
                    guest=payload.guest,
                )
            except Exception:  # noqa: BLE001
                state.update(status="failed", reason="worker_start_failed")
                state["log"] = ["Browser worker could not be started"]
                run_store.put(run_id, state)
            return browser_run_response(state)

    @api.get("/v1/browser-runs/{run_id}")
    def get_browser_run(run_id: str, _: str | None = Depends(agent_auth)):
        validate_browser_run_id(run_id)
        browser_runs_required()
        state = run_store.get(run_id)
        if state is None:
            raise HTTPException(404, "Browser run not found")
        state = expire_if_lost(run_id, state)
        return browser_run_response(state)

    @api.post("/v1/browser-runs/{run_id}/code")
    def submit_sign_in_code(
        run_id: str,
        payload: BrowserCodeRequest,
        _: str | None = Depends(agent_auth),
    ):
        validate_browser_run_id(run_id)
        browser_runs_required()
        state = run_store.get(run_id)
        if state is None:
            raise HTTPException(404, "Browser run not found")
        if state.get("status") != "needs_human" or state.get("reason") != "sign_in_code":
            raise HTTPException(409, "Browser run is not waiting for a sign-in code")
        code = payload.code.strip()
        if not code:
            raise HTTPException(422, "Sign-in code must be non-empty")
        run_store.push_command(run_id, {"type": "code", "code": code})
        return browser_run_response(state)

    @api.post("/v1/browser-runs/{run_id}/place")
    def approve_browser_place(
        run_id: str,
        payload: BrowserPlaceRequest,
        _: str | None = Depends(admin_auth),
    ):
        validate_browser_run_id(run_id)
        browser_runs_required()
        state = run_store.get(run_id)
        if state is None:
            raise HTTPException(404, "Browser run not found")
        if state.get("status") != "awaiting_approval":
            raise HTTPException(409, "Browser run is not awaiting approval")
        if state.get("dry_run"):
            raise HTTPException(409, "Dry runs cannot place orders")
        try:
            total = float(state.get("totals", {}).get("total"))
        except (TypeError, ValueError):
            raise HTTPException(409, "Browser run has no verified total") from None
        try:
            total_difference = abs(Decimal(str(payload.expected_total)) - Decimal(str(total)))
        except InvalidOperation:
            raise HTTPException(409, "Browser run has no verified total") from None
        if total_difference > Decimal("0.01"):
            raise HTTPException(409, "Expected total does not match the Target checkout total")
        run_store.push_command(
            run_id,
            {"type": "place", "expected_total": payload.expected_total},
        )
        return browser_run_response(state)

    @api.post("/v1/browser-runs/{run_id}/cancel")
    def cancel_browser_run(run_id: str, _: str | None = Depends(agent_auth)):
        validate_browser_run_id(run_id)
        browser_runs_required()
        state = run_store.get(run_id)
        if state is None:
            raise HTTPException(404, "Browser run not found")
        if state.get("status") in {"placed", "dry_run_complete", "cancelled", "expired", "failed"}:
            raise HTTPException(409, "Browser run is already complete")
        run_store.push_command(run_id, {"type": "cancel"})
        return browser_run_response(state)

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
