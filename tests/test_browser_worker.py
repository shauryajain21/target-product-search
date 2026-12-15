import asyncio
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import playwright.async_api
import pytest

module_path = Path(__file__).resolve().parents[1] / "browser_worker.py"
module_spec = importlib.util.spec_from_file_location("browser_worker", module_path)
browser_worker = importlib.util.module_from_spec(module_spec)
module_spec.loader.exec_module(browser_worker)


class MemoryRunStore(dict):
    def put(self, key, value):
        self[key] = dict(value)


@pytest.mark.parametrize("guest", [True, False])
def test_run_browser_uses_a_fresh_context_for_guest_runs(monkeypatch, guest):
    calls = []
    run_store = MemoryRunStore()
    run_store["run-test"] = {
        "run_id": "run-test",
        "checkout_id": "checkout-test",
        "dry_run": True,
        "guest": guest,
        "status": "starting",
        "log": [],
    }
    monkeypatch.setattr(browser_worker, "RUNS", run_store)

    class Context:
        def __init__(self):
            self.pages = []

        async def new_page(self):
            calls.append("new_page")
            return object()

        async def close(self):
            calls.append("context.close")

    context = Context()

    class Browser:
        async def new_context(self):
            calls.append("browser.new_context")
            return context

        async def close(self):
            calls.append("browser.close")

    browser = Browser()

    class Chromium:
        async def launch(self, **kwargs):
            calls.append(("launch", kwargs))
            return browser

        async def launch_persistent_context(self, **kwargs):
            calls.append(("launch_persistent_context", kwargs))
            return context

    class PlaywrightManager:
        async def __aenter__(self):
            return SimpleNamespace(chromium=Chromium())

        async def __aexit__(self, *args):
            return False

    class Flow:
        def __init__(self, *args):
            self.state = args[4]

        async def run(self):
            return dict(self.state)

    monkeypatch.setattr(playwright.async_api, "async_playwright", PlaywrightManager)
    monkeypatch.setattr(browser_worker, "TargetCheckoutFlow", Flow)

    result = asyncio.run(
        browser_worker._run_browser(
            "run-test",
            "checkout-test",
            [],
            True,
            guest,
            "https://live.test/vnc.html",
            "",
            "",
            "https://api.test",
            "api-key",
        )
    )

    assert result["guest"] is guest
    assert "new_page" in calls
    if guest:
        assert calls[0][0] == "launch"
        assert "browser.new_context" in calls
        assert "launch_persistent_context" not in [call[0] for call in calls if isinstance(call, tuple)]
        assert calls[-1] == "browser.close"
    else:
        assert calls[0][0] == "launch_persistent_context"
        assert "browser.new_context" not in calls
        assert "browser.close" not in calls
