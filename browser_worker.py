"""Modal browser worker for human-gated Target checkout runs."""

from __future__ import annotations

import asyncio
import os
import secrets
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
import modal

from tps.browser.runs import is_terminal_status
from tps.browser.target_flow import TargetCheckoutFlow
from tps.modal_names import modal_names

MODAL_NAMES = modal_names()
DATA_DIR = Path("/profiles")
PROFILES_VOLUME = modal.Volume.from_name("tps-browser-profiles", create_if_missing=True)
RUNS = modal.Dict.from_name("tps-browser-runs", create_if_missing=True)

browser_image = (
    modal.Image.debian_slim(python_version="3.11")
    .apt_install("xvfb", "x11vnc", "novnc", "websockify")
    .pip_install("playwright>=1.48", "httpx>=0.27")
    .run_commands("playwright install --with-deps chromium")
    .env(MODAL_NAMES)
    .add_local_python_source("tps")
)
app = modal.App(MODAL_NAMES["TPS_BROWSER_APP"])


class TargetApiClient:
    def __init__(self, client: httpx.AsyncClient, base_url: str, api_key: str):
        self.client = client
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key

    async def _post(self, path: str, body: dict[str, Any], idempotency_key: str) -> dict[str, Any]:
        response = await self.client.post(
            f"{self.base_url}/v1/{path.lstrip('/')}",
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Idempotency-Key": idempotency_key,
            },
            json=body,
        )
        if response.is_error:
            return {"status": "error", "reason": f"http_{response.status_code}"}
        return response.json()

    async def record_final_total(self, checkout_id: str, total: float, idempotency_key: str):
        return await self._post(
            f"checkouts/{checkout_id}/final-total",
            {"total": total},
            idempotency_key,
        )

    async def complete(self, checkout_id: str, order_id: str, total: float, idempotency_key: str):
        return await self._post(
            f"checkouts/{checkout_id}/complete",
            {"order_id": order_id, "total": total},
            idempotency_key,
        )


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _write_state(run_id: str, state: dict[str, Any]) -> None:
    state["updated_at"] = _now()
    RUNS.put(run_id, state)


def _read_commands(run_id: str) -> list[dict[str, Any]]:
    return list(RUNS.pop(f"{run_id}:cmd", []) or [])


def _start_process(args: list[str]) -> subprocess.Popen:
    return subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


async def _run_browser(
    run_id: str,
    checkout_id: str,
    items: list[dict[str, Any]],
    dry_run: bool,
    guest: bool,
    live_view_url: str,
    email: str,
    password: str,
    api_url: str,
    api_key: str,
) -> dict[str, Any]:
    from playwright.async_api import async_playwright

    state = RUNS.get(run_id) or {
        "run_id": run_id,
        "checkout_id": checkout_id,
        "dry_run": dry_run,
        "guest": guest,
        "status": "starting",
        "reason": None,
        "live_view_url": live_view_url,
        "totals": {"subtotal": None, "shipping": None, "tax": None, "total": None},
        "final_total_check": {"status": None, "reason": None},
        "order_id": None,
        "charged_total": None,
        "place_clicked": False,
        "cart_restored": False,
        "updated_at": _now(),
        "log": [],
    }
    state["guest"] = guest
    if state.get("place_clicked"):
        state.update(status="failed", reason="place_already_clicked")
        _write_state(run_id, state)
        return state
    if not api_url or not api_key:
        state.update(status="failed", reason="api_config_missing")
        state["log"] = [*state.get("log", []), "Browser API configuration is missing"][-20:]
        _write_state(run_id, state)
        return state

    os.environ["DISPLAY"] = ":99"
    async with async_playwright() as playwright:
        launch_args = ["--no-sandbox", "--disable-dev-shm-usage", "--window-size=1920,1080"]
        browser = None
        context = None
        try:
            if guest:
                browser = await playwright.chromium.launch(headless=False, args=launch_args)
                context = await browser.new_context()
            else:
                context = await playwright.chromium.launch_persistent_context(
                    user_data_dir=str(DATA_DIR / "default"),
                    headless=False,
                    args=launch_args,
                )
            page = context.pages[0] if context.pages else await context.new_page()
            async with httpx.AsyncClient(timeout=30) as client:
                flow = TargetCheckoutFlow(
                    page,
                    lambda updated: _write_state(run_id, updated),
                    lambda: _read_commands(run_id),
                    TargetApiClient(client, api_url, api_key),
                    state,
                    items,
                    email,
                    password,
                    DATA_DIR / "default",
                )
                return await flow.run()
        finally:
            if context is not None:
                await context.close()
            if browser is not None:
                await browser.close()


@app.function(
    image=browser_image,
    secrets=[
        modal.Secret.from_name("target-account", required_keys=["TARGET_EMAIL", "TARGET_PASSWORD"]),
        modal.Secret.from_name("tps-browser-config", required_keys=["TPS_API_URL", "TPS_API_KEY"]),
    ],
    volumes={str(DATA_DIR): PROFILES_VOLUME},
    timeout=3600,
    max_containers=1,
)
def run_checkout(run_id: str, checkout_id: str, items: list[dict], dry_run: bool, guest: bool = False) -> None:
    existing_state = RUNS.get(run_id) or {}
    if is_terminal_status(existing_state.get("status")):
        return
    if existing_state.get("place_clicked"):
        existing_state.update(status="failed", reason="place_already_clicked")
        _write_state(run_id, existing_state)
        return

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    xvfb = x11vnc = websockify = None
    auth_file = Path(f"/tmp/x11vnc-{run_id}.passwd")
    password = secrets.token_urlsafe(8)[:8]
    try:
        xvfb = _start_process(["Xvfb", ":99", "-screen", "0", "1920x1080x24", "-nolisten", "tcp"])
        time.sleep(0.5)
        if xvfb.poll() is not None:
            raise RuntimeError("Display startup failed")
        subprocess.run(
            ["x11vnc", "-storepasswd", password, str(auth_file)],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        x11vnc = _start_process(
            [
                "x11vnc",
                "-display",
                ":99",
                "-rfbauth",
                str(auth_file),
                "-forever",
                "-shared",
                "-localhost",
                "-rfbport",
                "5900",
            ]
        )
        websockify = _start_process(["websockify", "--web", "/usr/share/novnc", "6080", "localhost:5900"])
        time.sleep(0.5)
        if x11vnc.poll() is not None or websockify.poll() is not None:
            raise RuntimeError("Live-view startup failed")

        with modal.forward(6080) as tunnel:
            live_view_url = (
                f"{tunnel.url.rstrip('/')}/vnc.html?autoconnect=1&resize=scale&password={quote(password, safe='')}"
            )
            state = RUNS.get(run_id) or {}
            state.update(live_view_url=live_view_url, status="starting")
            _write_state(run_id, state)
            PROFILES_VOLUME.reload()
            asyncio.run(
                _run_browser(
                    run_id,
                    checkout_id,
                    items,
                    dry_run,
                    guest,
                    live_view_url,
                    os.environ.get("TARGET_EMAIL", ""),
                    os.environ.get("TARGET_PASSWORD", ""),
                    os.environ.get("TPS_API_URL", ""),
                    os.environ.get("TPS_API_KEY", ""),
                )
            )
    except Exception:  # noqa: BLE001
        state = RUNS.get(run_id) or {}
        if state.get("status") not in {"placed", "dry_run_complete", "cancelled", "expired"}:
            state.update(status="failed", reason="worker_error")
            state["log"] = [*state.get("log", []), "Browser worker could not complete the run"][-20:]
            _write_state(run_id, state)
    finally:
        for process in (websockify, x11vnc, xvfb):
            if process is None:
                continue
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
        auth_file.unlink(missing_ok=True)
        PROFILES_VOLUME.commit()
