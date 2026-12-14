import json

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
