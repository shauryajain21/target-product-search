"""Persistent, guarded checkout requests and provider adapters."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

RYE_STAGING_URL = "https://staging.api.rye.com"


class CheckoutError(Exception):
    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _money(value: Any) -> float | None:
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return None
    return round(amount, 2) if amount >= 0 else None


class CheckoutStore:
    def __init__(self, path: str | Path, on_write=None):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.on_write = on_write
        self.lock = threading.RLock()
        with self._connect() as conn:
            conn.executescript(
                """
                create table if not exists checkouts (
                    id text primary key,
                    status text not null,
                    payload text not null,
                    created_at text not null,
                    updated_at text not null,
                    confirmed_at text,
                    approved integer not null default 0,
                    reason text
                );
                create table if not exists idempotency (
                    operation text not null,
                    key text not null,
                    checkout_id text not null,
                    primary key (operation, key)
                );
                """
            )

    def _connect(self):
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        return conn

    def _changed(self) -> None:
        if self.on_write:
            self.on_write()

    @staticmethod
    def _encode(checkout: dict[str, Any]) -> str:
        return json.dumps(checkout, separators=(",", ":"), sort_keys=True)

    @staticmethod
    def _decode(row) -> dict[str, Any] | None:
        if row is None:
            return None
        checkout = json.loads(row["payload"])
        checkout.update(
            status=row["status"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            confirmed_at=row["confirmed_at"],
            approved=bool(row["approved"]),
            reason=row["reason"],
        )
        return checkout

    def get(self, checkout_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            return self._decode(conn.execute("select * from checkouts where id = ?", (checkout_id,)).fetchone())

    def by_idempotency(self, operation: str, key: str | None) -> dict[str, Any] | None:
        if not key:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "select c.* from idempotency i join checkouts c on c.id = i.checkout_id "
                "where i.operation = ? and i.key = ?",
                (operation, key),
            ).fetchone()
            return self._decode(row)

    def create(self, checkout: dict[str, Any], idempotency_key: str | None = None) -> dict[str, Any]:
        with self.lock, self._connect() as conn:
            if idempotency_key:
                found = conn.execute(
                    "select c.* from idempotency i join checkouts c on c.id = i.checkout_id "
                    "where i.operation = 'create' and i.key = ?",
                    (idempotency_key,),
                ).fetchone()
                if found:
                    return self._decode(found)
            timestamp = _now()
            checkout = {
                **checkout,
                "created_at": timestamp,
                "updated_at": timestamp,
                "confirmed_at": None,
                "approved": False,
                "reason": checkout.get("reason"),
            }
            conn.execute(
                "insert into checkouts (id,status,payload,created_at,updated_at,confirmed_at,approved,reason) "
                "values (?,?,?,?,?,?,?,?)",
                (
                    checkout["id"],
                    checkout["status"],
                    self._encode(checkout),
                    timestamp,
                    timestamp,
                    None,
                    0,
                    checkout.get("reason"),
                ),
            )
            if idempotency_key:
                conn.execute(
                    "insert into idempotency (operation,key,checkout_id) values ('create',?,?)",
                    (idempotency_key, checkout["id"]),
                )
        self._changed()
        return checkout

    def save(self, checkout: dict[str, Any], confirm_key: str | None = None) -> dict[str, Any]:
        with self.lock, self._connect() as conn:
            if confirm_key:
                found = conn.execute(
                    "select c.* from idempotency i join checkouts c on c.id = i.checkout_id "
                    "where i.operation = 'confirm' and i.key = ?",
                    (confirm_key,),
                ).fetchone()
                if found:
                    return self._decode(found)
            timestamp = _now()
            checkout = {**checkout, "updated_at": timestamp}
            conn.execute(
                "update checkouts set status=?,payload=?,updated_at=?,confirmed_at=?,approved=?,reason=? where id=?",
                (
                    checkout["status"],
                    self._encode(checkout),
                    timestamp,
                    checkout.get("confirmed_at"),
                    int(bool(checkout.get("approved"))),
                    checkout.get("reason"),
                    checkout["id"],
                ),
            )
            if confirm_key:
                conn.execute(
                    "insert into idempotency (operation,key,checkout_id) values ('confirm',?,?)",
                    (confirm_key, checkout["id"]),
                )
        self._changed()
        return checkout

    def set_approval(self, checkout_id: str, approved: bool, reason: str | None = None) -> dict[str, Any]:
        with self.lock, self._connect() as conn:
            row = conn.execute("select * from checkouts where id = ?", (checkout_id,)).fetchone()
            checkout = self._decode(row)
            if checkout is None:
                raise CheckoutError(404, "Checkout not found")
            if checkout["status"] != "needs_approval":
                raise CheckoutError(409, "Checkout does not need approval")
            checkout["approved"] = approved
            if not approved:
                checkout["status"] = "blocked"
                checkout["reason"] = reason or "admin denied approval"
            checkout["updated_at"] = _now()
            conn.execute(
                "update checkouts set status=?,payload=?,updated_at=?,approved=?,reason=? where id=?",
                (
                    checkout["status"],
                    self._encode(checkout),
                    checkout["updated_at"],
                    int(approved),
                    checkout.get("reason"),
                    checkout_id,
                ),
            )
        self._changed()
        return checkout

    def approvals(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "select * from checkouts where status = 'needs_approval' order by created_at"
            ).fetchall()
            return [self._decode(row) for row in rows]

    def confirmed_total_since(self, timestamp: str) -> float:
        with self._connect() as conn:
            rows = conn.execute(
                "select payload from checkouts where status in ('placed','handoff') and confirmed_at >= ?",
                (timestamp,),
            ).fetchall()
        return sum(float(json.loads(row["payload"]).get("estimated_subtotal") or 0) for row in rows)


class HandoffProvider:
    def place(self, checkout: dict[str, Any]) -> dict[str, Any]:
        return {
            "status": "handoff",
            "continue_urls": list(dict.fromkeys(item["url"] for item in checkout["items"] if item.get("url"))),
        }

    def status(self, checkout: dict[str, Any]) -> dict[str, Any]:
        return {"status": checkout["status"], "continue_urls": checkout.get("continue_urls", [])}


class RyeProvider:
    """Create Rye checkout intents and retrieve quotes; no payment confirmation is submitted."""

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        transport=None,
        timeout: float = 15,
        poll_attempts: int = 30,
        poll_interval: float = 1,
    ):
        self.api_key = api_key if api_key is not None else os.getenv("RYE_API_KEY", "")
        self.base_url = (base_url or os.getenv("RYE_BASE_URL") or RYE_STAGING_URL).rstrip("/")
        self.transport = transport
        self.timeout = timeout
        self.poll_attempts = poll_attempts
        self.poll_interval = poll_interval

    def _client(self) -> httpx.Client:
        return httpx.Client(
            base_url=self.base_url,
            headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
            transport=self.transport,
            timeout=self.timeout,
        )

    @staticmethod
    def _buyer(checkout: dict[str, Any]) -> dict[str, str]:
        buyer = checkout.get("buyer") or {}
        ship_to = checkout.get("ship_to") or {}
        name = str(buyer.get("name") or "").strip().split()
        first_name = name[0] if name else ""
        last_name = " ".join(name[1:]) if len(name) > 1 else ""
        return {
            "firstName": first_name,
            "lastName": last_name,
            "email": str(buyer.get("email") or ""),
            "phone": str(buyer.get("phone") or ""),
            "address1": str(ship_to.get("line1") or ""),
            "address2": str(ship_to.get("line2") or ""),
            "city": str(ship_to.get("city") or ""),
            "province": str(ship_to.get("state") or ""),
            "postalCode": str(ship_to.get("postal_code") or ""),
            "country": str(ship_to.get("country") or "US"),
        }

    @staticmethod
    def _offer(intent: dict[str, Any]) -> dict[str, Any] | None:
        offer = intent.get("offer")
        if not isinstance(offer, dict):
            return None
        cost = offer.get("cost") or {}
        output = {"state": intent.get("state"), "id": intent.get("id"), "currency": "USD"}
        for key in ("subtotal", "tax", "total"):
            value = cost.get(key)
            if isinstance(value, dict):
                amount = _money(value.get("amountSubunits"))
                if amount is not None:
                    output[key] = round(amount / 100, 2)
                    output["currency"] = value.get("currencyCode") or output["currency"]
        output["shipping"] = offer.get("shipping")
        return output

    def _get_intent(self, client: httpx.Client, intent_id: str) -> dict[str, Any]:
        response = client.get(f"/api/v1/checkout-intents/{intent_id}")
        response.raise_for_status()
        return response.json()

    def place(self, checkout: dict[str, Any]) -> dict[str, Any]:
        if not self.api_key:
            raise RuntimeError("RYE_API_KEY is required")
        intents = []
        with self._client() as client:
            for index, item in enumerate(checkout["items"]):
                response = client.post(
                    "/api/v1/checkout-intents",
                    json={
                        "buyer": self._buyer(checkout),
                        "productUrl": item["url"],
                        "quantity": item["quantity"],
                        "referenceId": f"{checkout['id']}-{index}",
                    },
                )
                response.raise_for_status()
                intent = response.json()
                intent_id = intent.get("id")
                for attempt in range(self.poll_attempts):
                    if (
                        not intent_id
                        or intent.get("offer")
                        or intent.get("state")
                        in {
                            "awaiting_confirmation",
                            "failed",
                            "cancelled",
                            "expired",
                        }
                    ):
                        break
                    if attempt:
                        time.sleep(self.poll_interval)
                    intent = self._get_intent(client, str(intent_id))
                intents.append(intent)
        offers = [offer for intent in intents if (offer := self._offer(intent))]
        quote_missing = any(
            intent.get("state") not in {"awaiting_confirmation", "completed"} and not intent.get("offer")
            for intent in intents
        )
        state = (
            "failed"
            if quote_missing or any(intent.get("state") in {"failed", "cancelled", "expired"} for intent in intents)
            else "handoff"
        )
        result: dict[str, Any] = {"status": state, "provider": "rye", "intents": intents, "quotes": offers}
        if quote_missing:
            result["error"] = "Rye quote was not available before the polling limit"
        if offers:
            result["estimated_total"] = round(sum(offer.get("total", 0) for offer in offers), 2)
        return result

    def status(self, checkout: dict[str, Any]) -> dict[str, Any]:
        result = checkout.get("provider_result") or {}
        ids = [intent.get("id") for intent in result.get("intents", []) if intent.get("id")]
        if not ids or not self.api_key:
            return result
        with self._client() as client:
            intents = [self._get_intent(client, str(intent_id)) for intent_id in ids]
        offers = [offer for intent in intents if (offer := self._offer(intent))]
        return {"provider": "rye", "intents": intents, "quotes": offers}


class ProviderRouter:
    def __init__(self, rye: RyeProvider, handoff: HandoffProvider | None = None):
        self.rye = rye
        self.handoff = handoff or HandoffProvider()

    def _select(self, checkout: dict[str, Any]):
        if self.rye.api_key and checkout.get("buyer") and checkout.get("ship_to"):
            return self.rye
        return self.handoff

    def place(self, checkout: dict[str, Any]) -> dict[str, Any]:
        return self._select(checkout).place(checkout)

    def status(self, checkout: dict[str, Any]) -> dict[str, Any]:
        result = checkout.get("provider_result") or {}
        if result.get("provider") == "rye":
            return self.rye.status(checkout)
        return self.handoff.status(checkout)


class CheckoutService:
    def __init__(
        self,
        search,
        store: CheckoutStore,
        provider=None,
        spend_approval_above: float = 50,
        spend_max_per_order: float = 200,
        spend_max_per_day: float = 500,
    ):
        self.search = search
        self.store = store
        self.provider = provider or HandoffProvider()
        self.spend_approval_above = float(spend_approval_above)
        self.spend_max_per_order = float(spend_max_per_order)
        self.spend_max_per_day = float(spend_max_per_day)

    def create(self, body: dict[str, Any], idempotency_key: str | None = None) -> dict[str, Any]:
        cached = self.store.by_idempotency("create", idempotency_key)
        if cached:
            return cached
        items = body.get("items")
        if not isinstance(items, list) or not items:
            raise CheckoutError(422, "items must be a non-empty list")
        lines = []
        subtotal = 0.0
        for item in items:
            try:
                tcin = str(item["tcin"])
                quantity = int(item["quantity"])
            except (KeyError, TypeError, ValueError) as exc:
                raise CheckoutError(422, "each item needs tcin and quantity") from exc
            if quantity < 1:
                raise CheckoutError(422, "quantity must be positive")
            product = self.search.get_product(tcin)
            if product is None:
                raise CheckoutError(404, f"Product {tcin} not found")
            price = _money(product.get("price"))
            if price is None:
                raise CheckoutError(409, f"Price is unknown for product {tcin}")
            line_total = round(price * quantity, 2)
            subtotal += line_total
            lines.append(
                {
                    "tcin": tcin,
                    "quantity": quantity,
                    "unit_price": price,
                    "line_total": line_total,
                    "title": product.get("title", ""),
                    "url": product.get("url", ""),
                }
            )
        subtotal = round(subtotal, 2)
        status, reason = "ready", None
        if subtotal > self.spend_max_per_order:
            status, reason = "blocked", "spend_max_per_order"
        else:
            since = (datetime.now(UTC) - timedelta(hours=24)).isoformat(timespec="seconds").replace("+00:00", "Z")
            if self.store.confirmed_total_since(since) + subtotal > self.spend_max_per_day:
                status, reason = "blocked", "spend_max_per_day"
            elif subtotal > self.spend_approval_above:
                status = "needs_approval"
        checkout = {
            "id": str(uuid.uuid4()),
            "status": status,
            "items": lines,
            "buyer": body.get("buyer"),
            "ship_to": body.get("ship_to"),
            "estimated_subtotal": subtotal,
            "provider_result": None,
            "reason": reason,
        }
        return self.store.create(checkout, idempotency_key)

    def get(self, checkout_id: str) -> dict[str, Any]:
        checkout = self.store.get(checkout_id)
        if checkout is None:
            raise CheckoutError(404, "Checkout not found")
        return checkout

    def confirm(self, checkout_id: str, idempotency_key: str | None = None) -> dict[str, Any]:
        with self.store.lock:
            cached = self.store.by_idempotency("confirm", idempotency_key)
            if cached:
                return cached
            checkout = self.get(checkout_id)
            if checkout["status"] == "blocked":
                raise CheckoutError(409, checkout.get("reason") or "Checkout is blocked")
            if checkout["status"] == "needs_approval" and not checkout.get("approved"):
                raise CheckoutError(409, "Checkout needs admin approval")
            if checkout["status"] not in {"ready", "needs_approval"}:
                return checkout
            since = (datetime.now(UTC) - timedelta(hours=24)).isoformat(timespec="seconds").replace("+00:00", "Z")
            if self.store.confirmed_total_since(since) + checkout["estimated_subtotal"] > self.spend_max_per_day:
                checkout["status"] = "blocked"
                checkout["reason"] = "spend_max_per_day"
                return self.store.save(checkout, idempotency_key)
            try:
                result = self.provider.place(checkout)
                checkout["provider_result"] = result
                checkout["status"] = result.get("status", "placed")
                if checkout["status"] not in {"placed", "handoff"}:
                    checkout["status"] = "failed"
                    checkout["reason"] = result.get("error", "provider failed")
                if result.get("estimated_total") is not None:
                    checkout["estimated_total"] = float(result["estimated_total"])
                checkout["continue_urls"] = result.get("continue_urls", [])
                checkout["confirmed_at"] = _now()
            except Exception as exc:  # noqa: BLE001
                checkout["status"] = "failed"
                message = str(exc)
                secrets = (
                    getattr(self.provider, "api_key", ""),
                    getattr(getattr(self.provider, "rye", None), "api_key", ""),
                )
                for secret in secrets:
                    if secret:
                        message = message.replace(secret, "[REDACTED]")
                checkout["reason"] = f"{type(exc).__name__}: {message[:200]}"
            return self.store.save(checkout, idempotency_key)

    def approve(self, checkout_id: str) -> dict[str, Any]:
        return self.store.set_approval(checkout_id, True)

    def deny(self, checkout_id: str, reason: str | None = None) -> dict[str, Any]:
        return self.store.set_approval(checkout_id, False, reason)

    def status(self, checkout_id: str) -> dict[str, Any]:
        checkout = self.get(checkout_id)
        try:
            result = self.provider.status(checkout)
        except Exception as exc:  # noqa: BLE001
            result = {"status": "unavailable", "error": type(exc).__name__}
        if result:
            checkout["provider_status"] = result
        return checkout
