from typing import ClassVar

import httpx
from fastapi.testclient import TestClient

from tps.api import create_app
from tps.browser.runs import MemoryBrowserRunner, MemoryRunStore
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


def test_checkout_uses_catalog_url_from_environment(tmp_path, monkeypatch):
    catalog_url = "https://catalog.test"
    monkeypatch.setenv("TPS_CATALOG_URL", catalog_url)
    requests = []

    def fetch(url, timeout):
        requests.append((url, timeout))
        return httpx.Response(
            200,
            json={
                "tcin": "1015411086",
                "title": "WWE 2K25",
                "url": "https://www.target.com/p/wwe-2k25",
                "price": 24.99,
            },
        )

    app = create_app(
        FakeSearch(),
        CheckoutStore(tmp_path / "state.db"),
        {"API_KEYS": "agent-key", "catalog_fetch": fetch},
    )
    client = TestClient(app)
    response = client.post(
        "/v1/checkouts",
        headers={"Authorization": "Bearer agent-key"},
        json={"items": [{"tcin": "1015411086", "quantity": 1}]},
    )

    assert response.status_code == 200
    assert response.json()["estimated_subtotal"] == 24.99
    assert response.json()["items"][0]["unit_price"] == 24.99
    assert requests == [(f"{catalog_url}/product/1015411086", 10)]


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


def _create_handoff(client, headers):
    created = client.post(
        "/v1/checkouts",
        headers=headers,
        json={"items": [{"tcin": PRODUCT["tcin"], "quantity": 1}]},
    )
    checkout_id = created.json()["id"]
    confirmed = client.post(f"/v1/checkouts/{checkout_id}/confirm", headers=headers)
    assert confirmed.json()["status"] == "handoff"
    return checkout_id


def test_browser_run_start_idempotency_active_guard_and_get(tmp_path):
    runner = MemoryBrowserRunner()
    run_store = MemoryRunStore()
    headers = {"Authorization": "Bearer agent-key"}
    client = TestClient(
        create_app(
            FakeSearch(),
            CheckoutStore(tmp_path / "state.db"),
            {"API_KEYS": "agent-key", "ADMIN_KEY": "admin-key"},
            browser_runner=runner,
            run_store=run_store,
        )
    )
    assert (
        client.post(
            "/v1/checkouts/not-handoff/browser-runs",
            json={"dry_run": False},
        ).status_code
        == 401
    )
    created = client.post(
        "/v1/checkouts",
        headers=headers,
        json={"items": [{"tcin": PRODUCT["tcin"], "quantity": 1}]},
    )
    checkout_id = created.json()["id"]
    not_handoff = client.post(
        f"/v1/checkouts/{checkout_id}/browser-runs",
        headers=headers,
        json={"dry_run": False},
    )
    assert not_handoff.status_code == 409

    assert client.post(f"/v1/checkouts/{checkout_id}/confirm", headers=headers).json()["status"] == "handoff"
    start = client.post(
        f"/v1/checkouts/{checkout_id}/browser-runs",
        headers={**headers, "Idempotency-Key": "run-1"},
        json={"dry_run": False},
    )
    assert start.status_code == 200
    run_id = start.json()["run_id"]
    state = run_store.get(run_id)
    assert start.json()["as_of"] == AS_OF
    assert runner.calls == [(run_id, checkout_id, created.json()["items"], False, False)]

    replay = client.post(
        f"/v1/checkouts/{checkout_id}/browser-runs",
        headers={**headers, "Idempotency-Key": "run-1"},
        json={"dry_run": True},
    )
    assert replay.json()["run_id"] == run_id
    assert replay.json()["dry_run"] is False
    assert len(runner.calls) == 1
    assert (
        client.post(
            f"/v1/checkouts/{checkout_id}/browser-runs",
            headers=headers,
            json={"dry_run": False},
        ).status_code
        == 409
    )

    fetched = client.get(f"/v1/browser-runs/{run_id}", headers=headers)
    assert fetched.status_code == 200
    assert fetched.json()["status"] == "starting"
    assert fetched.json()["live_view_url"] is None
    assert fetched.json()["as_of"] == AS_OF
    assert client.get(f"/v1/browser-runs/{run_id}").status_code == 401
    malformed_run_id = f"{run_id}:cmd"
    assert client.get(f"/v1/browser-runs/{malformed_run_id}", headers=headers).status_code == 404
    assert (
        client.post(
            f"/v1/browser-runs/{malformed_run_id}/code",
            headers=headers,
            json={"code": "123456"},
        ).status_code
        == 404
    )
    assert (
        client.post(
            f"/v1/browser-runs/{malformed_run_id}/place",
            headers={"Authorization": "Bearer admin-key"},
            json={"expected_total": 1},
        ).status_code
        == 404
    )
    assert client.post(f"/v1/browser-runs/{malformed_run_id}/cancel", headers=headers).status_code == 404

    state["status"] = "needs_human"
    state["reason"] = "captcha"
    state["live_view_url"] = "https://live-view.example"
    run_store.put(run_id, state)
    needs_human = client.get(f"/v1/browser-runs/{run_id}", headers=headers)
    assert needs_human.json()["live_view_url"] == "https://live-view.example"
    state["status"] = "starting"
    run_store.put(run_id, state)
    hidden_live_view = client.get(f"/v1/browser-runs/{run_id}", headers=headers)
    assert hidden_live_view.json()["live_view_url"] is None
    assert run_store.get(run_id)["live_view_url"] == "https://live-view.example"


def test_guest_browser_run_is_dry_run_only_and_propagates_guest(tmp_path):
    runner = MemoryBrowserRunner()
    run_store = MemoryRunStore()
    headers = {"Authorization": "Bearer agent-key"}
    client = TestClient(
        create_app(
            FakeSearch(),
            CheckoutStore(tmp_path / "state.db"),
            {"API_KEYS": "agent-key"},
            browser_runner=runner,
            run_store=run_store,
        )
    )
    checkout_id = _create_handoff(client, headers)

    rejected = client.post(
        f"/v1/checkouts/{checkout_id}/browser-runs",
        headers=headers,
        json={"dry_run": False, "guest": True},
    )

    assert rejected.status_code == 422
    assert rejected.json()["detail"] == "Guest mode is dry-run only"
    assert runner.calls == []

    started = client.post(
        f"/v1/checkouts/{checkout_id}/browser-runs",
        headers=headers,
        json={"dry_run": True, "guest": True},
    )

    assert started.status_code == 200
    run_id = started.json()["run_id"]
    assert started.json()["guest"] is True
    assert run_store.get(run_id)["guest"] is True
    assert runner.calls[0][0:2] == (run_id, checkout_id)
    assert runner.calls[0][3:] == (True, True)


def test_browser_run_returns_live_view_for_sign_in_handoff(tmp_path):
    runner = MemoryBrowserRunner()
    run_store = MemoryRunStore()
    headers = {"Authorization": "Bearer agent-key"}
    client = TestClient(
        create_app(
            FakeSearch(),
            CheckoutStore(tmp_path / "state.db"),
            {"API_KEYS": "agent-key", "ADMIN_KEY": "admin-key"},
            browser_runner=runner,
            run_store=run_store,
        )
    )
    checkout_id = _create_handoff(client, headers)
    run_id = client.post(
        f"/v1/checkouts/{checkout_id}/browser-runs",
        headers=headers,
        json={"dry_run": True},
    ).json()["run_id"]
    state = run_store.get(run_id)
    state.update(
        status="needs_human",
        reason="sign_in_required",
        live_view_url="https://live-view.example",
    )
    run_store.put(run_id, state)

    response = client.get(f"/v1/browser-runs/{run_id}", headers=headers)

    assert response.status_code == 200
    assert response.json()["status"] == "needs_human"
    assert response.json()["reason"] == "sign_in_required"
    assert response.json()["live_view_url"] == "https://live-view.example"


def test_browser_run_code_place_and_cancel_guards(tmp_path):
    runner = MemoryBrowserRunner()
    run_store = MemoryRunStore()
    headers = {"Authorization": "Bearer agent-key"}
    client = TestClient(
        create_app(
            FakeSearch(),
            CheckoutStore(tmp_path / "state.db"),
            {"API_KEYS": "agent-key", "ADMIN_KEY": "admin-key"},
            browser_runner=runner,
            run_store=run_store,
        )
    )
    checkout_id = _create_handoff(client, headers)
    run_id = client.post(
        f"/v1/checkouts/{checkout_id}/browser-runs",
        headers=headers,
        json={"dry_run": False},
    ).json()["run_id"]
    state = run_store.get(run_id)
    assert client.post(f"/v1/browser-runs/{run_id}/code", json={"code": "123456"}).status_code == 401
    assert client.post(f"/v1/browser-runs/{run_id}/cancel").status_code == 401
    state.update(status="needs_human", reason="captcha")
    run_store.put(run_id, state)
    assert client.post(f"/v1/browser-runs/{run_id}/code", headers=headers, json={"code": "123456"}).status_code == 409

    state.update(status="needs_human", reason="sign_in_code")
    run_store.put(run_id, state)
    code = client.post(f"/v1/browser-runs/{run_id}/code", headers=headers, json={"code": "123456"})
    assert code.status_code == 200
    code_command = run_store.pop_commands(run_id)[0]
    assert code_command["type"] == "code"
    assert code_command["code"] == "123456"

    state.update(status="awaiting_approval", reason=None, totals={"total": 43.44})
    run_store.put(run_id, state)
    assert (
        client.post(
            f"/v1/browser-runs/{run_id}/place",
            headers=headers,
            json={"expected_total": 43.44},
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/v1/browser-runs/{run_id}/place",
            json={"expected_total": 43.44},
        ).status_code
        == 401
    )
    admin_headers = {"Authorization": "Bearer admin-key"}
    assert (
        client.post(
            f"/v1/browser-runs/{run_id}/place",
            headers=admin_headers,
            json={"expected_total": 43.46},
        ).status_code
        == 409
    )
    boundary = client.post(
        f"/v1/browser-runs/{run_id}/place",
        headers=admin_headers,
        json={"expected_total": 43.45},
    )
    assert boundary.status_code == 200
    place_command = run_store.pop_commands(run_id)[0]
    assert place_command["type"] == "place"
    assert place_command["expected_total"] == 43.45
    lower_boundary = client.post(
        f"/v1/browser-runs/{run_id}/place",
        headers=admin_headers,
        json={"expected_total": 43.43},
    )
    assert lower_boundary.status_code == 200
    assert run_store.pop_commands(run_id)[0]["expected_total"] == 43.43
    assert (
        client.post(
            f"/v1/browser-runs/{run_id}/place",
            headers=admin_headers,
            json={"expected_total": 43.42},
        ).status_code
        == 409
    )

    state.update(dry_run=True)
    run_store.put(run_id, state)
    assert (
        client.post(
            f"/v1/browser-runs/{run_id}/place",
            headers=admin_headers,
            json={"expected_total": 43.44},
        ).status_code
        == 409
    )
    state.update(dry_run=False, status="awaiting_approval")
    run_store.put(run_id, state)
    cancelled = client.post(f"/v1/browser-runs/{run_id}/cancel", headers=headers)
    assert cancelled.status_code == 200
    assert run_store.pop_commands(run_id)[0]["type"] == "cancel"


def test_browser_run_refuses_checkout_after_place_was_clicked(tmp_path):
    runner = MemoryBrowserRunner()
    run_store = MemoryRunStore()
    headers = {"Authorization": "Bearer agent-key"}
    client = TestClient(
        create_app(
            FakeSearch(),
            CheckoutStore(tmp_path / "state.db"),
            {"API_KEYS": "agent-key"},
            browser_runner=runner,
            run_store=run_store,
        )
    )
    checkout_id = _create_handoff(client, headers)
    idempotent_headers = {**headers, "Idempotency-Key": "run-once"}
    run_id = client.post(
        f"/v1/checkouts/{checkout_id}/browser-runs",
        headers=idempotent_headers,
        json={"dry_run": False},
    ).json()["run_id"]
    state = run_store.get(run_id)
    for status in ("starting", "awaiting_approval", "placed", "failed", "dry_run_complete"):
        state.update(status=status, place_clicked=True)
        run_store.put(run_id, state)
        response = client.post(
            f"/v1/checkouts/{checkout_id}/browser-runs",
            headers=headers,
            json={"dry_run": True},
        )
        assert response.status_code == 409
        assert response.json()["detail"] == "An order may already have been placed for this checkout"

    replay = client.post(
        f"/v1/checkouts/{checkout_id}/browser-runs",
        headers=idempotent_headers,
        json={"dry_run": True},
    )
    assert replay.status_code == 200
    assert replay.json()["run_id"] == run_id
    different_key = client.post(
        f"/v1/checkouts/{checkout_id}/browser-runs",
        headers={**headers, "Idempotency-Key": "run-again"},
        json={"dry_run": True},
    )
    assert different_key.status_code == 409
    assert different_key.json()["detail"] == "An order may already have been placed for this checkout"


def test_stale_browser_run_expires_and_allows_a_new_run(tmp_path):
    runner = MemoryBrowserRunner()
    run_store = MemoryRunStore()
    headers = {"Authorization": "Bearer agent-key"}
    client = TestClient(
        create_app(
            FakeSearch(),
            CheckoutStore(tmp_path / "state.db"),
            {"API_KEYS": "agent-key"},
            browser_runner=runner,
            run_store=run_store,
        )
    )
    checkout_id = _create_handoff(client, headers)
    old_run_id = client.post(
        f"/v1/checkouts/{checkout_id}/browser-runs",
        headers=headers,
        json={"dry_run": True},
    ).json()["run_id"]
    state = run_store.get(old_run_id)
    state["updated_at"] = "2020-01-01T00:00:00Z"
    run_store.put(old_run_id, state)

    response = client.post(
        f"/v1/checkouts/{checkout_id}/browser-runs",
        headers=headers,
        json={"dry_run": True},
    )

    assert response.status_code == 200
    assert response.json()["run_id"] != old_run_id
    stale = run_store.get(old_run_id)
    assert stale["status"] == "expired"
    assert stale["reason"] == "worker_lost"
    assert run_store.get(f"browser-active:{checkout_id}") == response.json()["run_id"]


def test_get_browser_run_expires_stale_worker(tmp_path):
    runner = MemoryBrowserRunner()
    run_store = MemoryRunStore()
    headers = {"Authorization": "Bearer agent-key"}
    client = TestClient(
        create_app(
            FakeSearch(),
            CheckoutStore(tmp_path / "state.db"),
            {"API_KEYS": "agent-key"},
            browser_runner=runner,
            run_store=run_store,
        )
    )
    checkout_id = _create_handoff(client, headers)
    run_id = client.post(
        f"/v1/checkouts/{checkout_id}/browser-runs",
        headers=headers,
        json={"dry_run": True},
    ).json()["run_id"]
    state = run_store.get(run_id)
    state["updated_at"] = "2020-01-01T00:00:00Z"
    run_store.put(run_id, state)

    response = client.get(f"/v1/browser-runs/{run_id}", headers=headers)

    assert response.status_code == 200
    assert response.json()["status"] == "expired"
    assert response.json()["reason"] == "worker_lost"
    assert run_store.get(run_id)["status"] == "expired"


def test_idempotent_browser_run_replay_expires_stale_worker(tmp_path):
    runner = MemoryBrowserRunner()
    run_store = MemoryRunStore()
    headers = {"Authorization": "Bearer agent-key", "Idempotency-Key": "same-run"}
    client = TestClient(
        create_app(
            FakeSearch(),
            CheckoutStore(tmp_path / "state.db"),
            {"API_KEYS": "agent-key"},
            browser_runner=runner,
            run_store=run_store,
        )
    )
    checkout_id = _create_handoff(client, {"Authorization": "Bearer agent-key"})
    run_id = client.post(
        f"/v1/checkouts/{checkout_id}/browser-runs",
        headers=headers,
        json={"dry_run": True},
    ).json()["run_id"]
    state = run_store.get(run_id)
    state["updated_at"] = "2020-01-01T00:00:00Z"
    run_store.put(run_id, state)
    run_store.put(f"browser-active:{checkout_id}", "f" * 32)

    response = client.post(
        f"/v1/checkouts/{checkout_id}/browser-runs",
        headers=headers,
        json={"dry_run": False},
    )

    assert response.status_code == 200
    assert response.json()["run_id"] == run_id
    assert response.json()["status"] == "expired"
    assert response.json()["reason"] == "worker_lost"
    assert run_store.get(run_id)["status"] == "expired"


def test_browser_run_routes_return_501_without_dependencies(tmp_path):
    headers = {"Authorization": "Bearer agent-key"}
    client = TestClient(create_app(FakeSearch(), CheckoutStore(tmp_path / "state.db"), {"API_KEYS": "agent-key"}))
    response = client.get("/v1/browser-runs/00000000000000000000000000000000", headers=headers)
    assert response.status_code == 501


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
