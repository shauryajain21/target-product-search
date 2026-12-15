import json
import sqlite3

import httpx
import pytest

from tps.checkout import CheckoutError, CheckoutService, CheckoutStore, HandoffProvider, RyeProvider


class FakeSearch:
    def __init__(self, price=15.97):
        self.product = {
            "tcin": "1011099367",
            "title": "aespa lemonade cd",
            "url": "https://www.target.com/p/aespa",
            "price": price,
        }

    def get_product(self, tcin):
        return dict(self.product) if tcin == self.product["tcin"] else None


def _create(service, quantity=1, key=None):
    return service.create({"items": [{"tcin": "1011099367", "quantity": quantity}]}, key)


def _handoff(service, quantity=1):
    checkout = _create(service, quantity)
    assert checkout["status"] == "ready"
    return service.confirm(checkout["id"])


def test_checkout_store_closes_sqlite_connections_per_operation(tmp_path, monkeypatch):
    closed = []
    write_connection_counts = []
    original_connect = sqlite3.connect

    class TrackingConnection(sqlite3.Connection):
        def close(self):
            closed.append(self)
            return super().close()

    def tracking_connect(*args, **kwargs):
        return original_connect(*args, factory=TrackingConnection, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", tracking_connect)
    store = CheckoutStore(
        tmp_path / "checkouts.db",
        on_write=lambda: write_connection_counts.append(len(closed)),
    )
    assert len(closed) == 1
    assert store.get("missing") is None
    assert len(closed) == 2
    store.create({"id": "checkout-1", "status": "ready"})
    assert len(closed) == 3
    assert write_connection_counts == [3]


def test_ready_confirm_handoff_and_create_confirm_idempotency(tmp_path):
    store = CheckoutStore(tmp_path / "checkouts.db")
    service = CheckoutService(FakeSearch(), store, HandoffProvider())
    checkout = _create(service, key="create-1")
    assert checkout["status"] == "ready"
    assert _create(service, key="create-1")["id"] == checkout["id"]
    confirmed = service.confirm(checkout["id"], "confirm-1")
    assert confirmed["status"] == "handoff"
    assert confirmed["continue_urls"] == ["https://www.target.com/p/aespa"]
    assert service.confirm(checkout["id"], "confirm-1")["id"] == checkout["id"]


def test_approval_and_order_limit(tmp_path):
    store = CheckoutStore(tmp_path / "checkouts.db")
    service = CheckoutService(FakeSearch(), store)
    checkout = _create(service, quantity=4)
    assert checkout["status"] == "needs_approval"
    with pytest.raises(CheckoutError, match="approval") as exc:
        service.confirm(checkout["id"])
    assert exc.value.status_code == 409
    service.approve(checkout["id"])
    assert service.confirm(checkout["id"])["status"] == "handoff"

    too_large = _create(service, quantity=13)
    assert too_large["status"] == "blocked"
    with pytest.raises(CheckoutError) as exc:
        service.confirm(too_large["id"])
    assert exc.value.status_code == 409


def test_daily_cap_is_checked_again_at_confirmation(tmp_path):
    store = CheckoutStore(tmp_path / "checkouts.db")
    service = CheckoutService(FakeSearch(), store, spend_max_per_day=40)
    checkouts = [_create(service) for _ in range(3)]
    assert all(checkout["status"] == "ready" for checkout in checkouts)
    assert service.confirm(checkouts[0]["id"])["status"] == "handoff"
    assert service.confirm(checkouts[1]["id"])["status"] == "handoff"
    blocked = service.confirm(checkouts[2]["id"])
    assert blocked["status"] == "blocked"
    assert blocked["reason"] == "spend_max_per_day"


def test_missing_product_and_unknown_price(tmp_path):
    service = CheckoutService(FakeSearch(price=None), CheckoutStore(tmp_path / "checkouts.db"))
    with pytest.raises(CheckoutError) as exc:
        _create(service)
    assert exc.value.status_code == 409
    with pytest.raises(CheckoutError) as exc:
        service.create({"items": [{"tcin": "missing", "quantity": 1}]})
    assert exc.value.status_code == 404


def test_checkout_uses_upstream_catalog_when_local_product_is_missing(tmp_path):
    product = {
        "tcin": "1015411086",
        "title": "WWE 2K25",
        "url": "https://www.target.com/p/wwe-2k25",
        "price": 24.99,
    }
    requests = []

    def fetch(url, timeout):
        requests.append((url, timeout))
        return httpx.Response(200, json=product)

    service = CheckoutService(
        FakeSearch(),
        CheckoutStore(tmp_path / "checkouts.db"),
        catalog_url="https://catalog.test/",
        catalog_fetch=fetch,
    )

    checkout = service.create({"items": [{"tcin": "1015411086", "quantity": 1}]})

    assert requests == [("https://catalog.test/product/1015411086", 10)]
    assert checkout["estimated_subtotal"] == 24.99
    assert checkout["items"][0] == {
        "tcin": "1015411086",
        "quantity": 1,
        "unit_price": 24.99,
        "line_total": 24.99,
        "title": "WWE 2K25",
        "url": "https://www.target.com/p/wwe-2k25",
    }


def test_checkout_upstream_catalog_404_remains_unknown_product(tmp_path):
    service = CheckoutService(
        FakeSearch(),
        CheckoutStore(tmp_path / "checkouts.db"),
        catalog_url="https://catalog.test",
        catalog_fetch=lambda url, timeout: httpx.Response(404),
    )

    with pytest.raises(CheckoutError, match="Product 1015411086 not found") as exc:
        service.create({"items": [{"tcin": "1015411086", "quantity": 1}]})

    assert exc.value.status_code == 404


def test_checkout_upstream_catalog_error_remains_unknown_product(tmp_path):
    def fetch(url, timeout):
        raise httpx.ConnectError("catalog unavailable")

    service = CheckoutService(
        FakeSearch(),
        CheckoutStore(tmp_path / "checkouts.db"),
        catalog_url="https://catalog.test",
        catalog_fetch=fetch,
    )

    with pytest.raises(CheckoutError, match="Product 1015411086 not found") as exc:
        service.create({"items": [{"tcin": "1015411086", "quantity": 1}]})

    assert exc.value.status_code == 404


def test_checkout_local_product_takes_precedence_over_upstream_catalog(tmp_path):
    requests = []
    service = CheckoutService(
        FakeSearch(),
        CheckoutStore(tmp_path / "checkouts.db"),
        catalog_url="https://catalog.test",
        catalog_fetch=lambda url, timeout: requests.append(url),
    )

    checkout = _create(service)

    assert requests == []
    assert checkout["estimated_subtotal"] == 15.97


def test_final_total_within_tolerance_stays_in_handoff_and_can_be_rerecorded(tmp_path):
    service = CheckoutService(FakeSearch(), CheckoutStore(tmp_path / "checkouts.db"))
    checkout = _handoff(service)

    recorded = service.record_final_total(checkout["id"], 28.36)
    assert recorded["status"] == "handoff"
    assert recorded["final_total_ok"] is True
    assert recorded["final_total"] == 28.36
    assert recorded["final_total_at"]

    updated = service.record_final_total(checkout["id"], 27)
    assert updated["status"] == "handoff"
    assert updated["final_total"] == 27


def test_final_total_just_over_tolerance_blocks_checkout(tmp_path):
    service = CheckoutService(FakeSearch(), CheckoutStore(tmp_path / "checkouts.db"))
    checkout = _handoff(service)

    blocked = service.record_final_total(checkout["id"], 28.37)
    assert blocked["status"] == "blocked"
    assert blocked["reason"] == "final_total_exceeds_estimate"
    assert blocked["final_total"] == 28.37
    assert blocked["final_total_ok"] is False


def test_final_total_per_order_cap_blocks_checkout(tmp_path):
    service = CheckoutService(
        FakeSearch(price=180),
        CheckoutStore(tmp_path / "checkouts.db"),
        spend_approval_above=200,
        final_total_tolerance_pct=0.2,
    )
    checkout = _handoff(service)

    blocked = service.record_final_total(checkout["id"], 201)
    assert blocked["status"] == "blocked"
    assert blocked["reason"] == "spend_max_per_order"


def test_final_total_requires_handoff_and_complete_requires_checked_total(tmp_path):
    service = CheckoutService(FakeSearch(), CheckoutStore(tmp_path / "checkouts.db"))
    ready = _create(service)
    with pytest.raises(CheckoutError) as exc:
        service.record_final_total(ready["id"], 20)
    assert exc.value.status_code == 409

    handoff = service.confirm(ready["id"])
    with pytest.raises(CheckoutError) as exc:
        service.complete(handoff["id"], "ORDER-1", 20)
    assert exc.value.status_code == 409


def test_complete_rejects_total_above_checked_final_total(tmp_path):
    service = CheckoutService(FakeSearch(), CheckoutStore(tmp_path / "checkouts.db"))
    checkout = _handoff(service)
    service.record_final_total(checkout["id"], 20)

    with pytest.raises(CheckoutError, match="Placed total differs from the checked final total") as exc:
        service.complete(checkout["id"], "ORDER-1", 20.02)
    assert exc.value.status_code == 409


def test_complete_places_order_and_is_idempotent_by_key_and_order_id(tmp_path):
    service = CheckoutService(FakeSearch(), CheckoutStore(tmp_path / "checkouts.db"))
    checkout = _handoff(service)
    service.record_final_total(checkout["id"], 20)

    placed = service.complete(checkout["id"], "ORDER-1", 20, "complete-1")
    assert placed["status"] == "placed"
    assert placed["order_id"] == "ORDER-1"
    assert placed["placed_total"] == 20
    assert placed["placed_at"]
    assert service.complete(checkout["id"], "ORDER-2", 25, "complete-1") == placed
    assert service.complete(checkout["id"], "ORDER-1", 19, "complete-2") == placed
    assert service.complete(checkout["id"], "ORDER-1", 20) == placed
    with pytest.raises(CheckoutError, match="different order_id") as exc:
        service.complete(checkout["id"], "ORDER-2", 20)
    assert exc.value.status_code == 409


def test_daily_cap_uses_placed_total(tmp_path):
    store = CheckoutStore(tmp_path / "checkouts.db")
    service = CheckoutService(
        FakeSearch(price=20),
        store,
        spend_max_per_day=59.005,
        final_total_tolerance_pct=1,
        final_total_tolerance_abs=0,
    )
    checkout = _handoff(service)
    service.record_final_total(checkout["id"], 39)
    service.complete(checkout["id"], "ORDER-1", 39.01)

    assert store.confirmed_total_since("2000-01-01T00:00:00Z") == 39.01
    next_checkout = _create(service)
    assert next_checkout["status"] == "blocked"
    assert next_checkout["reason"] == "spend_max_per_day"


def test_rye_checkout_intent_uses_official_request_shape_and_maps_quote():
    requests = []

    def handle(request):
        requests.append(request)
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "id": "intent-1",
                    "state": "awaiting_confirmation",
                    "offer": {
                        "cost": {
                            "subtotal": {"amountSubunits": 1597, "currencyCode": "USD"},
                            "tax": {"amountSubunits": 100, "currencyCode": "USD"},
                            "total": {"amountSubunits": 1697, "currencyCode": "USD"},
                        }
                    },
                },
            )
        return httpx.Response(
            201,
            json={"id": "intent-1", "state": "retrieving_offer"},
        )

    provider = RyeProvider(
        api_key="fake-key",
        transport=httpx.MockTransport(handle),
        poll_interval=0,
    )
    checkout = {
        "id": "checkout-1",
        "items": [{"url": "https://www.target.com/p/aespa", "quantity": 1}],
        "buyer": {"name": "Ada Lovelace", "email": "ada@example.com", "phone": "555"},
        "ship_to": {
            "line1": "1 Main St",
            "line2": "Unit 2",
            "city": "Cincinnati",
            "state": "OH",
            "postal_code": "45202",
            "country": "US",
        },
    }
    result = provider.place(checkout)
    assert len(requests) == 2
    assert requests[0].method == "POST"
    assert requests[0].url.path == "/api/v1/checkout-intents"
    assert requests[1].method == "GET"
    assert requests[0].headers["authorization"] == "Bearer fake-key"
    payload = json.loads(requests[0].content)
    assert payload["productUrl"] == checkout["items"][0]["url"]
    assert payload["quantity"] == 1
    assert payload["buyer"]["firstName"] == "Ada"
    assert payload["buyer"]["lastName"] == "Lovelace"
    assert payload["buyer"]["postalCode"] == "45202"
    assert result["status"] == "handoff"
    assert result["quotes"][0]["subtotal"] == 15.97
    assert result["estimated_total"] == 16.97
    assert all("/confirm" not in request.url.path for request in requests)
