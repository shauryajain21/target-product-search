"""Human-gated Target browser checkout with best-effort cart restoration."""

from __future__ import annotations

import asyncio
import inspect
import re
import time
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from .selectors import TargetSelectors as Selectors

TARGET_HOME = "https://www.target.com"
TARGET_ACCOUNT = f"{TARGET_HOME}/account"
TARGET_CART = f"{TARGET_HOME}/cart"
TARGET_CHECKOUT = f"{TARGET_HOME}/checkout"
CAPTCHA_TEXT = re.compile(
    r"captcha|quick verification|verify\s+(?:you're|you are)\s+human|press\s*(?:&|and)\s*hold",
    re.IGNORECASE,
)


class _FlowStop(Exception):
    pass


class TargetCheckoutFlow:
    def __init__(
        self,
        page,
        state_writer,
        command_reader,
        api_client,
        state: dict[str, Any],
        items: list[dict[str, Any]],
        email: str,
        password: str,
        profile_dir: str | Path,
        *,
        sleep=asyncio.sleep,
        clock=time.monotonic,
        poll_interval: float = 3,
        captcha_timeout: float = 600,
        captcha_detection_timeout: float = 2,
        code_timeout: float = 600,
        approval_timeout: float = 900,
    ):
        self.page = page
        self.state_writer = state_writer
        self.command_reader = command_reader
        self.api_client = api_client
        self.state = dict(state)
        self.items = items
        self.email = email
        self.password = password
        self.profile_dir = Path(profile_dir)
        self.sleep = sleep
        self.clock = clock
        self.poll_interval = poll_interval
        self.captcha_timeout = captcha_timeout
        self.captcha_detection_timeout = captcha_detection_timeout
        self.code_timeout = code_timeout
        self.approval_timeout = approval_timeout
        self._saved_for_later: list[dict[str, str]] = []
        self._added_tcins: set[str] = set()
        self._preexisting_tcins: set[str] = set()

    async def _update(self, **fields) -> None:
        self.state.update(fields)
        self.state["updated_at"] = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
        result = self.state_writer(dict(self.state))
        if inspect.isawaitable(result):
            await result

    async def _log(self, message: str, **fields) -> None:
        lines = [*self.state.get("log", []), message]
        await self._update(log=lines[-20:], **fields)

    async def _stop(self, status: str, reason: str, message: str) -> None:
        await self._log(message, status=status, reason=reason)
        raise _FlowStop

    async def _commands(self) -> list[dict[str, Any]]:
        result = self.command_reader()
        if inspect.isawaitable(result):
            result = await result
        return list(result or [])

    async def _wait_for_command(
        self,
        command_type: str,
        timeout: float,
        expected_total: float | None = None,
    ) -> dict[str, Any] | None:
        deadline = self.clock() + timeout
        while self.clock() < deadline:
            for command in await self._commands():
                if command.get("type") == "cancel":
                    await self._stop("cancelled", "cancelled", "Cancellation requested")
                if command.get("type") != command_type:
                    continue
                if expected_total is not None:
                    try:
                        supplied_total = Decimal(str(command["expected_total"]))
                        checked_total = Decimal(str(expected_total))
                    except (KeyError, TypeError, ValueError, InvalidOperation):
                        continue
                    if not supplied_total.is_finite() or abs(supplied_total - checked_total) > Decimal("0.01"):
                        continue
                return command
            await self._wait_for_captcha(self.state.get("status", "starting"), detection_timeout=0)
            await self.sleep(min(self.poll_interval, max(0, deadline - self.clock())))
        return None

    async def _captcha_present(self) -> bool:
        for frame in self.page.frames:
            frame_url = frame.url.lower()
            if any(marker in frame_url for marker in ("captcha", "challenge", "quick-verification")):
                if frame == self.page.main_frame:
                    return True
                try:
                    frame_element = await frame.frame_element()
                    frame_visible = await frame_element.is_visible()
                except Exception:  # noqa: BLE001
                    frame_visible = False
                if frame_visible:
                    return True
            try:
                challenge_text = frame.get_by_text(CAPTCHA_TEXT)
                if await challenge_text.count() and await challenge_text.first.is_visible():
                    return True
                text = (await frame.locator("body").inner_text(timeout=500)).lower()
            except Exception:  # noqa: BLE001
                text = ""
            if CAPTCHA_TEXT.search(text):
                return True
        return False

    async def _wait_for_captcha(
        self,
        resume_status: str,
        *,
        detection_timeout: float | None = None,
        deadline: float | None = None,
        waiting_message: str = "Human verification required; waiting for the challenge to clear",
    ) -> None:
        detection_window = self.captcha_detection_timeout if detection_timeout is None else detection_timeout
        detection_deadline = self.clock() + detection_window
        if deadline is not None:
            detection_deadline = min(detection_deadline, deadline)
        while True:
            if await self._captcha_present():
                break
            remaining = detection_deadline - self.clock()
            if remaining <= 0:
                return
            await self.sleep(min(0.25, remaining))
        resume_status = self.state.get("status", resume_status)
        resume_reason = self.state.get("reason")
        await self._log(waiting_message, status="needs_human", reason="captcha")
        captcha_deadline = self.clock() + self.captcha_timeout
        if deadline is not None:
            captcha_deadline = min(captcha_deadline, deadline)
        while self.clock() < captcha_deadline:
            for command in await self._commands():
                if command.get("type") == "cancel":
                    await self._stop("cancelled", "cancelled", "Cancellation requested")
            if not await self._captcha_present():
                await self._log(
                    "Human verification cleared",
                    status=resume_status,
                    reason=resume_reason,
                )
                return
            await self.sleep(min(self.poll_interval, max(0, captcha_deadline - self.clock())))
        if deadline is not None and self.clock() >= deadline:
            await self._fail_sign_in("user sign-in timed out", reason="sign_in_timeout")
        await self._stop("failed", "timeout", "Human verification timed out")

    async def _visible(self, locator) -> bool:
        return await locator.count() > 0 and await locator.first.is_visible()

    async def _first_visible(self, locators):
        for locator in locators:
            if await self._visible(locator):
                return locator.first
        return None

    async def _dismiss_notices(self) -> None:
        consent_button = await self._first_visible(Selectors.health_consent_button(self.page))
        if consent_button is not None:
            await consent_button.click()
            await self._log("Dismissed Target health-data notice")

    async def _current_sign_in_field(self) -> str | None:
        fields = (
            ("email", Selectors.email_field(self.page)),
            ("password", Selectors.password_field(self.page)),
            ("password_choice", Selectors.password_choice(self.page)),
            ("verification", Selectors.verification_field(self.page)),
        )
        for name, locator in fields:
            if await self._visible(locator):
                return name
        return None

    async def _account_state(self) -> str:
        deadline = self.clock() + 20
        sign_in_control_clicked = False
        while True:
            await self._dismiss_notices()
            remaining = deadline - self.clock()
            await self._wait_for_captcha("signing_in", detection_timeout=min(0.5, max(0, remaining)))
            if await self._first_visible(Selectors.signed_in_indicators(self.page)) is not None:
                return "signed_in"
            if await self._current_sign_in_field() is not None:
                return "signed_out"
            if not sign_in_control_clicked:
                sign_in_control = await self._first_visible(Selectors.sign_in_controls(self.page))
                if sign_in_control is not None:
                    await sign_in_control.click()
                    sign_in_control_clicked = True
            remaining = deadline - self.clock()
            if remaining <= 0:
                return "unknown"

    async def _wait_for_next_sign_in_field(self, current_field: str, timeout: float = 15) -> str | None:
        fields = (
            ("email", Selectors.email_field(self.page)),
            ("password", Selectors.password_field(self.page)),
            ("password_choice", Selectors.password_choice(self.page)),
            ("verification", Selectors.verification_field(self.page)),
        )
        deadline = self.clock() + timeout
        while True:
            await self._dismiss_notices()
            remaining = deadline - self.clock()
            await self._wait_for_captcha("signing_in", detection_timeout=min(0.5, max(0, remaining)))
            if await self._first_visible(Selectors.signed_in_indicators(self.page)) is not None:
                return "signed_in"
            for name, locator in fields:
                if name != current_field and await self._visible(locator):
                    return name
            remaining = deadline - self.clock()
            if remaining <= 0:
                return None

    async def _goto_account(self) -> None:
        await self.page.goto(TARGET_ACCOUNT, wait_until="domcontentloaded")
        try:
            await self.page.wait_for_load_state("networkidle", timeout=10000)
        except Exception:  # noqa: BLE001
            await self._log("Target account page did not reach network idle")

    async def _fail_sign_in(self, state: str, *, reason: str = "sign_in_failed") -> None:
        fields = {}
        screenshot_path = await self._save_screenshot("sign_in")
        if screenshot_path:
            fields["screenshot_path"] = screenshot_path
        fields.update(await self._save_page_diagnostics("sign_in"))
        if fields:
            await self._update(**fields)
        await self._stop(
            "failed",
            reason,
            f"Target sign-in could not be confirmed: {state}",
        )

    async def _wait_for_human_sign_in(self) -> None:
        deadline = self.clock() + self.captcha_timeout
        stable_redirect_polls = 0
        await self._log(
            "Waiting for the user to sign in to Target in the live view",
            status="needs_human",
            reason="sign_in_required",
        )
        while self.clock() < deadline:
            iteration_started = self.clock()
            for command in await self._commands():
                if command.get("type") == "cancel":
                    await self._stop("cancelled", "cancelled", "Cancellation requested")
            await self._dismiss_notices()
            if await self._first_visible(Selectors.signed_in_indicators(self.page)) is not None:
                return
            remaining = deadline - self.clock()
            await self._wait_for_captcha(
                "needs_human",
                detection_timeout=min(0.5, max(0, remaining)),
                deadline=deadline,
            )
            if self.clock() >= deadline:
                break
            if await self._first_visible(Selectors.signed_in_indicators(self.page)) is not None:
                return
            if await self._current_sign_in_field() is None and "/login" not in self.page.url.lower():
                stable_redirect_polls += 1
                if stable_redirect_polls >= 2:
                    return
            else:
                stable_redirect_polls = 0
            remaining = deadline - self.clock()
            if remaining <= 0:
                break
            sleep_for = max(0, 5 - (self.clock() - iteration_started))
            if sleep_for:
                await self.sleep(min(sleep_for, remaining))
        await self._fail_sign_in("user sign-in timed out", reason="sign_in_timeout")

    async def _sign_in(self) -> None:
        await self._log("Opening Target", status="signing_in", reason=None)
        await self._goto_account()
        account_state = await self._account_state()
        if account_state == "signed_in":
            await self._log("Target sign-in step complete", status="starting", reason=None)
            return
        if account_state == "unknown":
            await self._fail_sign_in("unknown after 20s")
        await self._wait_for_human_sign_in()
        await self._goto_account()
        account_state = await self._account_state()
        if account_state != "signed_in":
            failure_state = "login form still visible" if account_state == "signed_out" else "unknown after 20s"
            await self._fail_sign_in(failure_state)
        await self._log("Target sign-in step complete", status="starting", reason=None)

    async def _save_screenshot(self, suffix: str) -> str | None:
        screenshot_dir = self.profile_dir / "run-screenshots"
        screenshot = screenshot_dir / f"{self.state['run_id']}-{suffix}.png"
        try:
            screenshot_dir.mkdir(parents=True, exist_ok=True)
            await self.page.screenshot(path=str(screenshot), full_page=True)
        except Exception:  # noqa: BLE001
            return None
        return str(screenshot)

    def _redact_credentials(self, value: str) -> str:
        for credential in (self.email, self.password):
            if credential:
                value = value.replace(credential, "[REDACTED]")
        return value

    async def _save_page_diagnostics(self, suffix: str) -> dict[str, str]:
        diagnostics_dir = self.profile_dir / "run-screenshots"
        try:
            diagnostics_dir.mkdir(parents=True, exist_ok=True)
        except Exception:  # noqa: BLE001
            return {}

        paths = {}
        html_path = diagnostics_dir / f"{self.state['run_id']}-{suffix}.html"
        paths["html_path"] = str(html_path)
        try:
            html = self._redact_credentials(await self.page.content())
            html_path.write_text(html, encoding="utf-8")
        except Exception:  # noqa: BLE001
            paths.pop("html_path", None)

        aria_path = diagnostics_dir / f"{self.state['run_id']}-{suffix}.aria.txt"
        paths["aria_snapshot_path"] = str(aria_path)
        try:
            aria_snapshot = await self.page.locator("body").aria_snapshot()
            aria_path.write_text(self._redact_credentials(aria_snapshot), encoding="utf-8")
        except Exception:  # noqa: BLE001
            paths.pop("aria_snapshot_path", None)
        return paths

    def _page_url_without_query(self) -> str:
        try:
            parsed = urlsplit(str(self.page.url))
            page_url = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
        except Exception:  # noqa: BLE001
            return "unavailable"
        return self._redact_credentials(page_url)

    def _safe_exception_message(self, error: Exception) -> str:
        message = self._redact_credentials(str(error))
        return " ".join(message.split())[:300]

    async def _unknown_page(self, step: str) -> None:
        fields = {}
        screenshot_path = await self._save_screenshot(step)
        if screenshot_path:
            fields["screenshot_path"] = screenshot_path
        fields.update(await self._save_page_diagnostics(step))
        if fields:
            await self._update(**fields)
        await self._stop(
            "failed",
            "page_changed",
            "Target page did not match the expected checkout step",
        )

    async def _open_cart(self, *, restoring: bool = False) -> None:
        await self.page.goto(TARGET_CART, wait_until="domcontentloaded")
        await self._wait_for_captcha(
            self.state.get("status", "adding_items"),
            waiting_message=(
                "Waiting for verification to restore the cart"
                if restoring
                else "Human verification required; waiting for the challenge to clear"
            ),
        )

    async def _save_existing_cart_items(self) -> None:
        rows = Selectors.cart_item_rows(self.page)
        initial_count = await rows.count()
        for index in range(initial_count - 1, -1, -1):
            row = rows.nth(index)
            save_button = Selectors.save_for_later(row)
            if not await self._visible(save_button):
                continue
            links = Selectors.row_links(row)
            href = await links.first.get_attribute("href") if await links.count() else ""
            title = (await links.first.inner_text()).strip() if await links.count() else ""
            await save_button.first.click()
            self._saved_for_later.append({"href": href or "", "title": title})
            await self._update(saved_for_later=list(self._saved_for_later))
        requested_tcins = {str(item.get("tcin", "")) for item in self.items}
        rows = Selectors.cart_item_rows(self.page)
        for index in range(await rows.count()):
            row = rows.nth(index)
            if await self._visible(Selectors.move_to_cart(row)):
                continue
            tcin = await self._row_tcin(row)
            if tcin in requested_tcins:
                self._preexisting_tcins.add(tcin)
        if self._preexisting_tcins:
            await self._stop(
                "failed",
                "item_already_in_cart",
                "A requested item is already in the cart and could not be saved for later",
            )

    async def _add_item(self, item: dict[str, Any]) -> None:
        tcin = str(item.get("tcin", ""))
        try:
            quantity = int(item.get("quantity", 0))
        except (TypeError, ValueError):
            quantity = 0
        if not tcin.isdigit() or quantity < 1:
            await self._stop("failed", "page_changed", "Checkout item data was invalid")
        await self.page.goto(f"{TARGET_HOME}/p/-/A-{tcin}", wait_until="domcontentloaded")
        await self._wait_for_captcha("adding_items")
        body = (await Selectors.body_text(self.page)).lower()
        if any(text in body for text in ("out of stock", "currently unavailable", "sold out")):
            await self._stop("failed", "out_of_stock", "A requested item is out of stock")
        if re.search(r"shipping.{0,40}not available|not available.{0,40}shipping", body):
            await self._stop("failed", "not_shippable", "Shipping is not available for a requested item")
        if re.search(r"\$35\s*minimum|minimum.{0,30}\$35", body):
            await self._stop("failed", "below_shipping_minimum", "Target requires a $35 shipping minimum")

        shipping = Selectors.shipping_option(self.page)
        if await self._visible(shipping):
            await shipping.first.click()
        else:
            shipping_button = Selectors.shipping_button(self.page)
            if await self._visible(shipping_button):
                await shipping_button.first.click()
            else:
                buy_box_text = await Selectors.buy_box_text(self.page)
                if not re.search(r"ship to \d{5}|arrives by|ships free", buy_box_text, re.IGNORECASE):
                    await self._unknown_page("product")
        quantity_control = Selectors.quantity_control(self.page)
        if await self._visible(quantity_control):
            await quantity_control.first.select_option(str(quantity))
        add_button = Selectors.add_to_cart(self.page)
        if not await self._visible(add_button):
            await self._unknown_page("product")
        await add_button.first.click()
        self._added_tcins.add(tcin)
        await self._update(added_tcins=sorted(self._added_tcins))
        await self._wait_for_captcha("adding_items")

    async def _row_href(self, row) -> str:
        links = Selectors.row_links(row)
        return (await links.first.get_attribute("href") or "") if await links.count() else ""

    async def _row_tcin(self, row) -> str | None:
        match = re.search(r"A-(\d+)(?:[/?#]|$)", await self._row_href(row))
        return match.group(1) if match else None

    async def _row_quantity(self, row) -> int | None:
        control = Selectors.quantity_control(row)
        if await self._visible(control):
            try:
                return int(await control.first.input_value())
            except (TypeError, ValueError):
                return None
        text = await row.inner_text()
        match = re.search(r"(?:quantity|qty)\s*:?\s*(\d+)", text, re.IGNORECASE)
        return int(match.group(1)) if match else None

    async def _verify_cart(self) -> None:
        expected: dict[str, int] = {}
        for item in self.items:
            tcin = str(item["tcin"])
            expected[tcin] = expected.get(tcin, 0) + int(item["quantity"])
        found = {tcin: 0 for tcin in expected}
        rows = Selectors.cart_item_rows(self.page)
        for index in range(await rows.count()):
            row = rows.nth(index)
            if await self._visible(Selectors.move_to_cart(row)):
                continue
            href = await self._row_href(row)
            tcin = next((tcin for tcin in expected if f"A-{tcin}" in href), None)
            if tcin is None:
                await self._stop("failed", "unexpected_cart_items", "Unexpected items were found in the cart")
            quantity = await self._row_quantity(row)
            if quantity is None:
                await self._unknown_page("cart")
            found[tcin] += quantity
        if found != expected:
            await self._unknown_page("cart")

    @staticmethod
    def _money_after(text: str, labels: tuple[str, ...]) -> float | None:
        for label in labels:
            match = re.search(
                rf"(?<![A-Za-z])(?:{label})(?![A-Za-z])[^$]*\$\s*([\d,]+(?:\.\d{{2}})?)",
                text,
                re.IGNORECASE,
            )
            if match:
                try:
                    return round(float(match.group(1).replace(",", "")), 2)
                except ValueError:
                    return None
        return None

    async def _read_totals(self) -> dict[str, float | None]:
        text = await Selectors.body_text(self.page)
        if re.search(r"shipping[^\n$]{0,20}free", text, re.IGNORECASE):
            shipping = 0.0
        else:
            shipping_line = next(
                (line for line in text.splitlines() if re.search(r"shipping", line, re.IGNORECASE)),
                "",
            )
            shipping = self._money_after(shipping_line, (r"shipping",))
        return {
            "subtotal": self._money_after(text, (r"subtotal",)),
            "shipping": shipping,
            "tax": self._money_after(text, (r"tax",)),
            "total": self._money_after(text, (r"order total", r"total")),
        }

    async def _record_final_total(self) -> None:
        response = await self.api_client.record_final_total(
            self.state["checkout_id"],
            self.state["totals"]["total"],
            idempotency_key=f"{self.state['run_id']}-final",
        )
        status = response.get("status")
        reason = response.get("reason")
        await self._update(final_total_check={"status": status, "reason": reason})
        if status != "handoff":
            await self._stop(
                "failed",
                "final_total_blocked",
                "Target's displayed total did not pass the checkout guardrail",
            )

    async def _remove_run_items(self) -> None:
        rows = Selectors.cart_item_rows(self.page)
        for index in range(await rows.count() - 1, -1, -1):
            row = rows.nth(index)
            if await self._visible(Selectors.move_to_cart(row)):
                continue
            tcin = await self._row_tcin(row)
            if tcin in self._preexisting_tcins or tcin not in self._added_tcins:
                continue
            remove_button = Selectors.remove_item(row)
            if await self._visible(remove_button):
                await remove_button.first.click()

    async def _move_saved_items_back(self) -> None:
        if not self._saved_for_later:
            return
        rows = Selectors.cart_item_rows(self.page)
        for saved in self._saved_for_later:
            for index in range(await rows.count()):
                row = rows.nth(index)
                move_button = Selectors.move_to_cart(row)
                if not await self._visible(move_button):
                    continue
                href = await self._row_href(row)
                links = Selectors.row_links(row)
                title = (await links.first.inner_text()).strip() if await links.count() else ""
                if saved["href"] and href != saved["href"] and not href.endswith(saved["href"]):
                    continue
                if not saved["href"] and title != saved["title"]:
                    continue
                await move_button.first.click()
                break

    async def _restore_cart(self) -> None:
        if self.state.get("cart_restored"):
            return
        if not self._added_tcins and not self._saved_for_later:
            await self._log("Cart restoration skipped; no cart changes were made", cart_restored=True)
            return
        try:
            await self._open_cart(restoring=True)
            await self._remove_run_items()
            await self._move_saved_items_back()
            await self._update(cart_restored=True)
            await self._log("Cart restored")
        except Exception:  # noqa: BLE001
            await self._update(cart_restored=False)

    async def _place(self) -> None:
        if self.state.get("dry_run"):
            await self._stop("dry_run_complete", None, "Dry run complete; order was not placed")
        if self.state.get("place_clicked"):
            await self._stop("failed", "place_already_clicked", "Refusing a second Place your order click")
        checked_total = self.state.get("totals", {}).get("total")
        latest_totals = await self._read_totals()
        latest_total = latest_totals.get("total")
        await self._update(totals=latest_totals)
        try:
            checked = Decimal(str(checked_total))
            current = Decimal(str(latest_total))
            total_changed = (
                not checked.is_finite() or not current.is_finite() or abs(current - checked) > Decimal("0.01")
            )
        except (TypeError, ValueError, InvalidOperation):
            total_changed = True
        if total_changed:
            previous_label = f"${checked_total:.2f}" if isinstance(checked_total, (int, float)) else "unavailable"
            latest_label = f"${latest_total:.2f}" if isinstance(latest_total, (int, float)) else "unavailable"
            await self._log(f"Checkout total changed from {previous_label} to {latest_label}; no order placed")
            await self._restore_cart()
            await self._stop("failed", "total_changed", "Checkout total changed after approval")
        await self._update(status="placing", reason=None, place_clicked=True)
        await self._log("Human approval received; placing the order")
        button = Selectors.place_order(self.page)
        if not await self._visible(button):
            await self._unknown_page("place-order")
        await button.first.click()
        await self._wait_for_captcha("placing")
        body = await Selectors.body_text(self.page)
        order_match = re.search(
            r"(?:order(?:\s+number)?\s*#?\s*[:#]?\s*)(?=[A-Z0-9-]*\d)([A-Z0-9-]{6,})",
            body,
            re.IGNORECASE,
        )
        order_id = order_match.group(1) if order_match else None
        charged_total = self._money_after(body, (r"total charged", r"order total", r"total"))
        if not order_id or charged_total is None:
            await self._unknown_page("confirmation")
        await self._update(order_id=order_id, charged_total=charged_total)
        response = await self.api_client.complete(
            self.state["checkout_id"],
            order_id,
            charged_total,
            idempotency_key=f"{self.state['run_id']}-complete",
        )
        if response.get("status") != "placed":
            await self._stop("failed", "order_record_failed", "Target order was placed but could not be recorded")
        try:
            await self.page.goto(TARGET_CART, wait_until="domcontentloaded")
            await self._move_saved_items_back()
            await self._update(cart_restored=True)
        except Exception:  # noqa: BLE001
            await self._update(cart_restored=False)
        await self._log("Target order recorded", status="placed", reason=None)

    async def _run_steps(self) -> None:
        guest = bool(self.state.get("guest"))
        if guest:
            await self._log("Guest mode: skipping Target sign-in")
        else:
            await self._sign_in()
        await self._log("Checking existing cart", status="adding_items", reason=None)
        await self._open_cart()
        await self._save_existing_cart_items()
        for item in self.items:
            for command in await self._commands():
                if command.get("type") == "cancel":
                    await self._stop("cancelled", "cancelled", "Cancellation requested")
            await self._add_item(item)
        await self._open_cart()
        await self._verify_cart()
        await self._log("Cart items verified", status="at_cart" if guest else "at_checkout")
        if guest:
            totals = await self._read_totals()
            if totals["total"] is None:
                if totals["subtotal"] is None:
                    await self._unknown_page("cart")
                totals["total"] = totals["subtotal"]
                await self._log(
                    "Guest dry run using cart subtotal as total",
                    totals=totals,
                    totals_source="cart_subtotal",
                )
            else:
                await self._log("Guest dry run using cart total", totals=totals, totals_source="cart_total")
            await self._record_final_total()
            await self._restore_cart()
            await self._log("Dry run complete; no order placed", status="dry_run_complete", reason=None)
            return
        await self.page.goto(TARGET_CHECKOUT, wait_until="domcontentloaded")
        await self._wait_for_captcha("at_checkout")
        body = (await Selectors.body_text(self.page)).lower()
        totals = await self._read_totals()
        await self._update(totals=totals)
        if any(phrase in body for phrase in ("add shipping address", "no saved address", "select an address")):
            await self._stop("failed", "no_saved_address", "No saved shipping address is available")
        if any(
            phrase in body for phrase in ("add a payment method", "add payment method", "no saved card", "add a card")
        ):
            await self._stop("failed", "no_saved_payment", "No saved payment method is available")
        if totals["total"] is None:
            await self._unknown_page("checkout")
        await self._record_final_total()
        if self.state.get("dry_run"):
            await self._restore_cart()
            await self._log("Dry run complete; no order placed", status="dry_run_complete", reason=None)
            return
        await self._log("Waiting for human approval", status="awaiting_approval", reason=None)
        command = await self._wait_for_command("place", self.approval_timeout, totals["total"])
        if command is None:
            await self._restore_cart()
            await self._stop("expired", "timeout", "Approval window expired; no order was placed")
        await self._place()

    async def run(self) -> dict[str, Any]:
        try:
            await self._log("Browser run started", status="starting", reason=None)
            await self._run_steps()
        except _FlowStop:
            pass
        except Exception as error:  # noqa: BLE001
            screenshot_path = await self._save_screenshot("error")
            fields = {"status": "failed", "reason": "page_changed"}
            if screenshot_path:
                fields["screenshot_path"] = screenshot_path
            fields.update(await self._save_page_diagnostics("error"))
            await self._log(
                f"Browser flow stopped after {type(error).__name__}: "
                f"{self._safe_exception_message(error)}; page={self._page_url_without_query()}",
                **fields,
            )
        finally:
            if self.state.get("status") != "placed" and not self.state.get("cart_restored"):
                await self._restore_cart()
        return dict(self.state)
