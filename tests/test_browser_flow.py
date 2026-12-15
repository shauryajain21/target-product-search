import asyncio
import json
import time
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from tps.browser.selectors import TargetSelectors as Selectors
from tps.browser.target_flow import TargetCheckoutFlow, _FlowStop

pytest.importorskip("playwright.async_api")

SITE_HTML = r"""<!doctype html>
<html><body><main id="app"></main><script>
const app = document.getElementById("app");
const readState = () => JSON.parse(sessionStorage.getItem("cart-state") || '{"cart":[],"saved":[],"place_count":0}');
const writeState = (state) => sessionStorage.setItem("cart-state", JSON.stringify(state));
const price = (value) => "$" + value.toFixed(2);
const path = window.location.pathname;
const product = path.match(/A-(\d+)/);
const scenario = sessionStorage.getItem("scenario") || "normal";
const makeRow = (item, saved, saveAvailable = true) => {
  const actions = saved
    ? '<button type="button" data-move>Move to cart</button>'
    : `${saveAvailable ? '<button type="button" data-save>Save for later</button>' : ''}<button type="button" data-remove>Remove</button>`;
  return `<li>
    <a href="/p/-/A-${item.tcin}">Item ${item.tcin}</a>
    <select aria-label="Quantity">${[1,2,3,4,5].map(n => `<option value="${n}" ${n === item.quantity ? "selected" : ""}>${n}</option>`).join("")}</select>
    ${actions}
  </li>`;
};
function renderCart() {
  const state = readState();
  const subtotal = state.cart.reduce((sum, item) => sum + item.quantity * 10, 0);
  const total = subtotal + Math.round(subtotal * 0.08 * 100) / 100;
  const guestTotals = scenario === "guest-cart-shipping-free-tax"
    ? "<p>Subtotal $10.00</p><p>Shipping  Free</p><p>Estimated tax $3.45</p><p>Order total $13.45</p>"
    : scenario === "guest-cart-total"
    ? `<p>Subtotal ${price(subtotal)}</p><p>Order total ${price(total)}</p>`
    : scenario === "guest-cart-subtotal"
      ? `<p>Subtotal ${price(subtotal)}</p>`
      : "";
  const navItem = scenario === "nav-cart-item"
    ? '<nav><ul><li><a href="/account">My account</a></li></ul></nav>'
    : "";
  const unexpectedItem = scenario === "extra-cart"
    ? '<li><a href="/p/-/A-999">Unexpected item</a><button type="button">Remove</button></li>'
    : "";
  app.innerHTML = `${navItem}<h1>Your cart</h1>
    ${state.cart.length || unexpectedItem ? `<ul id="cart-items">${state.cart.map(item => makeRow(item, false, !(scenario === "unsaveable-requested" && item.tcin === "1"))).join("")}${unexpectedItem}</ul>` : "<p>Your cart is empty</p>"}
    <h2>Saved for later</h2>${guestTotals}
    <ul id="saved-items">${state.saved.map(item => makeRow(item, true)).join("")}</ul>`;
  app.querySelectorAll("[data-save]").forEach(button => button.onclick = () => {
    const row = button.closest("li");
    const tcin = row.querySelector("a").getAttribute("href").match(/A-(\d+)/)[1];
    const quantity = Number(row.querySelector("select").value);
    const next = readState();
    next.cart = next.cart.filter(item => item.tcin !== tcin);
    next.saved.push({tcin, quantity});
    writeState(next);
    renderCart();
  });
  app.querySelectorAll("[data-remove]").forEach(button => button.onclick = () => {
    const row = button.closest("li");
    const tcin = row.querySelector("a").getAttribute("href").match(/A-(\d+)/)[1];
    const next = readState();
    next.cart = next.cart.filter(item => item.tcin !== tcin);
    writeState(next);
    renderCart();
  });
  app.querySelectorAll("[data-move]").forEach(button => button.onclick = () => {
    const row = button.closest("li");
    const tcin = row.querySelector("a").getAttribute("href").match(/A-(\d+)/)[1];
    const next = readState();
    const item = next.saved.find(value => value.tcin === tcin);
    next.saved = next.saved.filter(value => value.tcin !== tcin);
    if (item) next.cart.push(item);
    writeState(next);
    renderCart();
  });
}
if (path === "/account") {
  if (scenario === "code-captcha" && !sessionStorage.getItem("code-submitted")) {
    app.innerHTML = '<h1>Sign in</h1><label>Email or phone <input aria-label="Email or phone"></label><button id="continue">Continue</button>';
    document.getElementById("continue").onclick = () => {
      app.innerHTML = '<h1>Verification</h1><label>Verification code <input aria-label="Verification code"></label><button id="continue">Continue</button>';
      setTimeout(() => {
        if (!sessionStorage.getItem("captcha-cleared")) {
          app.insertAdjacentHTML("beforeend", '<p id="challenge">Verify you are human</p>');
        }
      }, 100);
      document.getElementById("continue").onclick = () => {
        sessionStorage.setItem("code-submitted", "1");
        sessionStorage.setItem("account-signed-in", "1");
        app.innerHTML = '<h1>My account</h1><button>Sign out</button>';
      };
    };
  } else if (
    [
      "account-direct-password",
      "account-password-choice",
      "account-login-rejected",
      "account-delayed-password",
      "account-health-consent",
      "account-health-consent-fallback",
      "account-no-next-email",
      "account-password-home-redirect",
      "account-human-sign-in",
      "account-human-sign-in-captcha",
    ].includes(scenario)
  ) {
    if (sessionStorage.getItem("account-signed-in")) {
      app.innerHTML = '<h1>My account</h1><button>Sign out</button>';
    } else if (scenario === "account-login-rejected" && sessionStorage.getItem("account-password-submitted")) {
      app.innerHTML = '<h1>Sign in</h1><label>Email or phone <input aria-label="Email or phone"></label>';
    } else if (!sessionStorage.getItem("account-email-submitted")) {
      app.innerHTML = '<h1>Sign in</h1><label>Email or phone <input aria-label="Email or phone"></label><button id="continue">Continue</button>';
      if (scenario === "account-health-consent" || scenario === "account-health-consent-fallback") {
        const consentButtonId = scenario === "account-health-consent" ? "VA_HEALTH_CONSENT_BUTTON" : "health-consent-fallback";
        app.insertAdjacentHTML(
          "beforeend",
          `<div id="health-consent" role="dialog" aria-labelledby="health-consent-title" style="position:fixed;inset:0;background:#fff;z-index:9999">
            <h2 id="health-consent-title">Health Data Consent</h2>
            <button type="button" id="${consentButtonId}">Continue shopping</button>
          </div>`
        );
        document.getElementById(consentButtonId).onclick = () => {
          const state = readState();
          state.health_consent_dismissed = true;
          writeState(state);
          document.getElementById("health-consent").remove();
        };
      }
      document.getElementById("continue").onclick = () => {
        sessionStorage.setItem("account-email-submitted", "1");
        if (scenario === "account-no-next-email") {
          app.innerHTML = "<h1>Checking your credentials</h1><div>Loading</div>";
        } else if (scenario === "account-delayed-password") {
          app.innerHTML = '<h1>Sign in</h1><div>Loading</div>';
          setTimeout(showPassword, 150);
        } else if (scenario === "account-password-choice") {
          app.innerHTML = '<h1>Sign in</h1><button id="password-choice">Enter your password</button>';
          document.getElementById("password-choice").onclick = () => {
            sessionStorage.setItem("account-password-choice", "1");
            showPassword();
          };
        } else {
          showPassword();
        }
      };
      const showPassword = () => {
        app.innerHTML = '<h1>Sign in</h1><label>Password <input type="password" aria-label="Password"></label><button id="submit">Sign in</button>';
        document.getElementById("submit").onclick = () => {
          if (scenario === "account-password-home-redirect") {
            const state = readState();
            state.password_redirected = true;
            writeState(state);
            sessionStorage.setItem("account-signed-in", "1");
            window.location.href = "/";
          } else if (scenario === "account-login-rejected") {
            sessionStorage.setItem("account-password-submitted", "1");
            app.innerHTML = '<h1>Sign in</h1><label>Email or phone <input aria-label="Email or phone"></label>';
          } else {
            sessionStorage.setItem("account-signed-in", "1");
            app.innerHTML = '<h1>My account</h1><button>Sign out</button>';
          }
        };
      };
    } else if (scenario === "account-password-choice" && !sessionStorage.getItem("account-password-choice")) {
      app.innerHTML = '<h1>Sign in</h1><button id="password-choice">Enter your password</button>';
    } else {
      app.innerHTML = '<h1>Sign in</h1><label>Password <input type="password" aria-label="Password"></label><button id="submit">Sign in</button>';
      document.getElementById("submit").onclick = () => {
        if (scenario === "account-login-rejected") {
          sessionStorage.setItem("account-password-submitted", "1");
          app.innerHTML = '<h1>Sign in</h1><label>Email or phone <input aria-label="Email or phone"></label>';
        } else {
          sessionStorage.setItem("account-signed-in", "1");
          app.innerHTML = '<h1>My account</h1><button>Sign out</button>';
        }
      };
    }
  } else if (scenario === "account-signin-security") {
    app.innerHTML = '<h1>Account</h1><a href="#">Sign in &amp; security</a>';
  } else if (scenario === "account-sign-in-button") {
    if (sessionStorage.getItem("account-signed-in")) {
      app.innerHTML = '<h1>My account</h1><button>Sign out</button>';
    } else {
      app.innerHTML = '<h1>Welcome</h1><button id="open-sign-in">Sign in</button>';
      document.getElementById("open-sign-in").onclick = () => {
        const state = readState();
        state.sign_in_clicks = (state.sign_in_clicks || 0) + 1;
        writeState(state);
        app.innerHTML = '<h1>Sign in</h1><label>Email or phone <input aria-label="Email or phone"></label><button id="continue">Continue</button>';
        document.getElementById("continue").onclick = () => {
          app.innerHTML = '<h1>Sign in</h1><label>Password <input type="password" aria-label="Password"></label><button id="submit">Sign in</button>';
          document.getElementById("submit").onclick = () => {
            sessionStorage.setItem("account-signed-in", "1");
            app.innerHTML = '<h1>My account</h1><button>Sign out</button>';
          };
        };
      };
    }
  } else if (scenario === "account-slow-signed-in") {
    app.innerHTML = "<div>Loading account</div>";
    setTimeout(() => {
      app.innerHTML = "<h1>Hi, Shopper</h1>";
    }, 700);
  } else if (scenario === "account-unknown") {
    app.innerHTML = "<div>Loading account</div>";
  } else {
    app.innerHTML = '<h1>My account</h1><button>Sign out</button>';
  }
  if (scenario === "captcha" && !sessionStorage.getItem("captcha-cleared")) {
    app.innerHTML += '<div id="challenge">Verify you are human</div>';
  }
  if (["captcha-frame", "captcha-frame-late", "captcha-frame-stale"].includes(scenario) && !sessionStorage.getItem("captcha-cleared")) {
    const attachChallenge = () => {
      const source = scenario === "captcha-frame-stale" ? "/captcha-challenge" : "/verification";
      app.innerHTML += `<iframe id="challenge-frame" src="${source}"></iframe>`;
    };
    if (scenario === "captcha-frame-late") {
      setTimeout(attachChallenge, 300);
    } else {
      attachChallenge();
    }
  }
} else if (path === "/verification" || path === "/captcha-challenge") {
  app.innerHTML = '<h1>Quick verification</h1><p>Press &amp; Hold to continue</p>';
} else if (path === "/" || path === "") {
  if (scenario === "code-captcha" && !sessionStorage.getItem("code-submitted")) {
    app.innerHTML = '<h1>Sign in</h1><button id="sign-in">Sign in</button>';
    document.getElementById("sign-in").onclick = () => {
      app.innerHTML = '<h1>Verification</h1><label>Verification code <input aria-label="Verification code"></label><button id="continue">Continue</button>';
      setTimeout(() => {
        if (!sessionStorage.getItem("captcha-cleared")) {
          app.insertAdjacentHTML("beforeend", '<p id="challenge">Verify you are human</p>');
        }
      }, 100);
      document.getElementById("continue").onclick = () => {
        sessionStorage.setItem("code-submitted", "1");
        app.innerHTML = '<h1>Target</h1><a href="/cart">Cart</a>';
      };
    };
  } else {
    app.innerHTML = `<h1>Target</h1><a href="/cart">Cart</a>`;
  }
  if (scenario === "captcha" && !sessionStorage.getItem("captcha-cleared")) {
    app.innerHTML += '<div id="challenge">Verify you are human</div>';
  }
  if (["captcha-frame", "captcha-frame-late", "captcha-frame-stale"].includes(scenario) && !sessionStorage.getItem("captcha-cleared")) {
    const attachChallenge = () => {
      const source = scenario === "captcha-frame-stale" ? "/captcha-challenge" : "/verification";
      app.innerHTML += `<iframe id="challenge-frame" src="${source}"></iframe>`;
    };
    if (scenario === "captcha-frame-late") {
      setTimeout(attachChallenge, 300);
    } else {
      attachChallenge();
    }
  }
} else if (product) {
  const tcin = product[1];
  if (tcin === "2") {
    app.innerHTML = "<h1>Item 2</h1><p>Shipping Not available for this item</p>";
  } else if (tcin === "3") {
    app.innerHTML = "<h1>Item 3</h1><p>This order has a $35 minimum</p>";
  } else {
    const shippingControlAbsent = [
      "implicit-shipping",
      "remote-shipping-signal",
      "remote-shipping-signal-deep",
    ].includes(scenario);
    const shippingOption = shippingControlAbsent
      ? ""
      : '<input type="radio" id="shipping" name="fulfillment" value="shipping" checked><label for="shipping">Shipping</label>';
    const shippingSignals = scenario === "implicit-shipping"
      ? "<p>Ship to 43230</p><p>Arrives by Wednesday</p><p>Ships free</p>"
      : "";
    const protectionPlan = scenario === "implicit-shipping"
      ? '<label><input id="protection" type="checkbox"> Protection plan</label>'
      : "";
    const wrapperOpen = scenario === "remote-shipping-signal-deep" ? "<div>".repeat(6) : "";
    const wrapperClose = scenario === "remote-shipping-signal-deep" ? "</div>".repeat(6) : "";
    app.innerHTML = `${wrapperOpen}<h1>Item ${tcin}</h1><section id="buy-box">
      ${shippingOption}${shippingSignals}
      <label>Quantity <select aria-label="Quantity">${[1,2,3,4,5].map(n => `<option value="${n}">${n}</option>`).join("")}</select></label>
      ${protectionPlan}<button id="add">Add to cart</button>
    </section>${wrapperClose}`;
    if (scenario === "remote-shipping-signal") {
      app.insertAdjacentHTML("beforeend", `<p>${"x".repeat(3001)} Other product ships free</p>`);
    } else if (scenario === "remote-shipping-signal-deep") {
      app.insertAdjacentHTML("beforeend", "<p>Other product ships free</p>");
    }
    app.querySelector("#protection")?.addEventListener("change", () => {
      const state = readState();
      state.protection_ticked = app.querySelector("#protection").checked;
      writeState(state);
    });
    document.getElementById("add").onclick = () => {
      const state = readState();
      state.cart.push({tcin, quantity: Number(app.querySelector('[aria-label="Quantity"]').value)});
      writeState(state);
      if (scenario === "add-captcha-cancel") {
        app.innerHTML += '<iframe id="challenge-frame" src="/captcha-challenge"></iframe>';
      }
    };
  }
} else if (path === "/cart") {
  if (scenario === "restore-captcha" && !sessionStorage.getItem("captcha-cleared")) {
    app.innerHTML = '<iframe id="challenge-frame" src="/verification"></iframe>';
  } else {
    renderCart();
  }
} else if (path === "/checkout") {
  const state = readState();
  const subtotal = state.cart.reduce((sum, item) => sum + item.quantity * 10, 0);
  const tax = Math.round(subtotal * 0.08 * 100) / 100;
  const total = subtotal + tax;
  app.innerHTML = `<h1>Checkout</h1>
    <p>Subtotal ${price(subtotal)}</p><p>Shipping $0.00</p><p>Tax ${price(tax)}</p>
    <p id="order-total">Order total ${price(total)}</p><p>Shipping address: Saved address</p>
    <p>Payment method: Visa ending 1234</p><button id="place">Place your order</button>`;
  document.getElementById("place").onclick = async () => {
    await window.__tpsPlaceClick?.();
    const next = readState();
    next.place_count += 1;
    next.cart = [];
    writeState(next);
    window.location.href = "/confirmation";
  };
} else if (path === "/confirmation") {
  app.innerHTML = "<h1>Order placed</h1><p>Order number: 123-4567890-1234567</p><p>Total charged $10.80</p>";
}
</script></body></html>"""


class FakeApi:
    def __init__(self, final_status="handoff", final_reason=None, change_total=False, page=None):
        self.final_status = final_status
        self.final_reason = final_reason
        self.change_total = change_total
        self.page = page
        self.final_calls = []
        self.complete_calls = []

    async def record_final_total(self, checkout_id, total, idempotency_key):
        self.final_calls.append((checkout_id, total, idempotency_key))
        if self.change_total:
            changed_total = 11.25 if self.change_total is True else self.change_total
            await self.page.evaluate(
                """total => {
                  document.querySelector("#order-total").textContent = `Order total $${total.toFixed(2)}`;
                }""",
                changed_total,
            )
        return {"status": self.final_status, "reason": self.final_reason}

    async def complete(self, checkout_id, order_id, total, idempotency_key):
        self.complete_calls.append((checkout_id, order_id, total, idempotency_key))
        return {"status": "placed"}


def _initial_state(dry_run=False, guest=False):
    return {
        "run_id": "run-test",
        "checkout_id": "checkout-test",
        "dry_run": dry_run,
        "guest": guest,
        "status": "starting",
        "reason": None,
        "live_view_url": "https://live.test/vnc.html",
        "totals": {"subtotal": None, "shipping": None, "tax": None, "total": None},
        "final_total_check": {"status": None, "reason": None},
        "order_id": None,
        "charged_total": None,
        "place_clicked": False,
        "cart_restored": False,
        "updated_at": "2025-01-02T03:04:05Z",
        "log": [],
    }


async def _run_flow(
    tmp_path: Path,
    *,
    tcin="1",
    dry_run=False,
    guest=False,
    initial_cart=None,
    initial_saved=None,
    final_status="handoff",
    final_reason=None,
    auto_place=False,
    challenge=False,
    scenario=None,
    clock=None,
    sleep=None,
    human_sign_in=False,
    captcha_during_human_sign_in=False,
):
    from playwright.async_api import Error as PlaywrightError
    from playwright.async_api import async_playwright

    async with async_playwright() as playwright:
        try:
            browser = await playwright.chromium.launch(headless=True)
        except PlaywrightError:
            pytest.skip("Playwright Chromium is not installed")
        context = await browser.new_context()
        state = _initial_state(dry_run, guest=guest)
        place_state_at_click = []
        main_frame_urls = []
        await context.expose_function(
            "__tpsPlaceClick",
            lambda: place_state_at_click.append(state.get("place_clicked")),
        )
        human_action = {"captcha_cleared": False}
        scenario_value = json.dumps(scenario or ("captcha" if challenge else "normal"))
        cart_value = json.dumps(
            json.dumps({"cart": initial_cart or [], "saved": initial_saved or [], "place_count": 0})
        )
        await context.add_init_script(
            f"""if (sessionStorage.getItem("cart-state") === null) {{
              sessionStorage.setItem("cart-state", {cart_value});
            }}
            if (sessionStorage.getItem("scenario") === null) {{
              sessionStorage.setItem("scenario", {scenario_value});
            }}"""
        )
        page = await context.new_page()
        page.on(
            "framenavigated",
            lambda frame: main_frame_urls.append(frame.url) if frame.parent_frame is None else None,
        )

        async def fulfill_target(route):
            if scenario == "captcha-frame-late" and route.request.url.endswith("/verification"):
                await asyncio.sleep(0.3)
            await route.fulfill(status=200, content_type="text/html", body=SITE_HTML)

        await page.route("https://www.target.com/**", fulfill_target)
        writes = []

        def state_writer(updated):
            state.clear()
            state.update(updated)
            writes.append(json.loads(json.dumps(updated)))

        commands = []
        sent_place = False
        sent_code = False
        sent_cancel = False

        def command_reader():
            nonlocal sent_place, sent_code, sent_cancel
            result = list(commands)
            commands.clear()
            if (
                scenario == "code-captcha"
                and human_action["captcha_cleared"]
                and state.get("status") == "needs_human"
                and state.get("reason") == "sign_in_code"
                and not sent_code
            ):
                sent_code = True
                result.append({"type": "code", "code": "123456"})
            if scenario == "add-captcha-cancel" and state.get("status") == "needs_human" and not sent_cancel:
                sent_cancel = True
                result.append({"type": "cancel"})
            if auto_place and state["status"] == "awaiting_approval" and not sent_place:
                sent_place = True
                expected_total = 10.81 if scenario == "approved-total-drift" else 10.8
                result.extend(
                    [
                        {"type": "place", "expected_total": expected_total},
                        {"type": "place", "expected_total": expected_total},
                    ]
                )
            return result

        change_total = 10.82 if scenario == "approved-total-drift" else scenario == "total-changes"
        api = FakeApi(final_status, final_reason, change_total=change_total, page=page)
        flow = TargetCheckoutFlow(
            page,
            state_writer,
            command_reader,
            api,
            state,
            [{"tcin": tcin, "quantity": 1}],
            "buyer@example.com",
            "not-logged-to-output",
            tmp_path,
            sleep=sleep or asyncio.sleep,
            clock=clock or time.monotonic,
            poll_interval=0.01,
            captcha_timeout=60
            if scenario == "account-human-sign-in-captcha"
            else 5
            if scenario == "code-captcha"
            else 15
            if human_sign_in
            else 1,
            captcha_detection_timeout=0.75 if scenario == "captcha-frame-late" else 0.05,
            code_timeout=2 if scenario == "code-captcha" else 0.05,
            approval_timeout=0.1,
        )
        restore_only = scenario == "restore-captcha"
        if restore_only:
            flow._added_tcins.add("1")
        task = asyncio.create_task(flow._restore_cart() if restore_only else flow.run())
        if challenge:
            for _ in range(100):
                if state.get("status") == "needs_human":
                    break
                await asyncio.sleep(0.01)
            assert state["status"] == "needs_human"
            assert state["reason"] == "captcha"
            await page.evaluate(
                """() => {
                  sessionStorage.setItem("captcha-cleared", "1");
                  document.getElementById("challenge")?.remove();
                }"""
            )
        elif scenario == "code-captcha":
            for _ in range(300):
                if state.get("status") == "needs_human" and state.get("reason") == "captcha":
                    break
                await asyncio.sleep(0.01)
            assert state["status"] == "needs_human"
            assert state["reason"] == "captcha"
            await page.evaluate(
                """() => {
                  sessionStorage.setItem("captcha-cleared", "1");
                  document.getElementById("challenge")?.remove();
                }"""
            )
            human_action["captcha_cleared"] = True
            for _ in range(100):
                if state.get("status") == "needs_human" and state.get("reason") == "sign_in_code":
                    break
                await asyncio.sleep(0.01)
            assert state["status"] == "needs_human"
            assert state["reason"] == "sign_in_code"
        elif human_sign_in:
            for _ in range(300):
                if state.get("status") == "needs_human" and state.get("reason") == "sign_in_required":
                    break
                await asyncio.sleep(0.01)
            assert state["status"] == "needs_human"
            assert state["reason"] == "sign_in_required"
            if captcha_during_human_sign_in:
                await page.evaluate(
                    """() => {
                      document.querySelector("#app").insertAdjacentHTML(
                        "beforeend",
                        '<div id="challenge">Verify you are human</div>'
                      );
                    }"""
                )
                for _ in range(100):
                    if state.get("status") == "needs_human" and state.get("reason") == "captcha":
                        break
                    await asyncio.sleep(0.01)
                assert state["status"] == "needs_human"
                assert state["reason"] == "captcha"
                await page.evaluate("document.getElementById('challenge')?.remove()")
                for _ in range(100):
                    if any(
                        write.get("status") == "needs_human"
                        and write.get("reason") == "sign_in_required"
                        and "Human verification cleared" in write.get("log", [])
                        for write in writes
                    ):
                        break
                    await asyncio.sleep(0.01)
                assert any(
                    write.get("status") == "needs_human"
                    and write.get("reason") == "sign_in_required"
                    and "Human verification cleared" in write.get("log", [])
                    for write in writes
                )
            sign_in_submissions = await page.evaluate(
                """() => ({
                  email: sessionStorage.getItem("account-email-submitted"),
                  password: sessionStorage.getItem("account-password-submitted"),
                  code: sessionStorage.getItem("code-submitted")
                })"""
            )
            await page.evaluate(
                """() => {
                  sessionStorage.setItem("account-signed-in", "1");
                  window.location.href = "/";
                }"""
            )
        elif scenario in {"captcha-frame", "captcha-frame-late", "captcha-frame-stale"}:
            for _ in range(300):
                if state.get("status") == "needs_human":
                    break
                await asyncio.sleep(0.01)
            assert state["status"] == "needs_human"
            assert state["reason"] == "captcha"
            if scenario == "captcha-frame-stale":
                await page.locator("#challenge-frame").evaluate(
                    """frame => {
                      frame.style.display = "none";
                      frame.contentDocument.body.textContent = "";
                    }"""
                )
            else:
                await page.locator("#challenge-frame").evaluate("frame => frame.remove()")
        elif scenario == "restore-captcha":
            for _ in range(100):
                if state.get("status") == "needs_human":
                    break
                await asyncio.sleep(0.01)
            assert state["status"] == "needs_human"
            assert state["reason"] == "captcha"
            assert any("Waiting for verification to restore the cart" in line for line in state["log"])
            await page.locator("#challenge-frame").evaluate("frame => frame.remove()")
        result = await task
        if restore_only:
            result = dict(flow.state)
        cart_state = await page.evaluate('() => JSON.parse(sessionStorage.getItem("cart-state"))')
        if human_sign_in:
            cart_state["sign_in_submissions"] = sign_in_submissions
        cart_state["main_frame_urls"] = main_frame_urls
        await context.close()
        await browser.close()
        return result, api, cart_state, writes, place_state_at_click


def test_target_flow_places_once_after_approval(tmp_path):
    result, api, cart, writes, place_state_at_click = asyncio.run(_run_flow(tmp_path, auto_place=True))
    assert result["status"] == "placed"
    assert result["place_clicked"] is True
    assert result["order_id"] == "123-4567890-1234567"
    assert result["charged_total"] == 10.8
    assert cart["place_count"] == 1
    assert place_state_at_click == [True]
    assert any(write["status"] == "awaiting_approval" for write in writes)
    assert api.final_calls == [("checkout-test", 10.8, "run-test-final")]
    assert api.complete_calls == [("checkout-test", "123-4567890-1234567", 10.8, "run-test-complete")]
    assert any(write["place_clicked"] for write in writes)


def test_target_flow_rechecks_total_before_placing(tmp_path):
    result, api, cart, _, place_state_at_click = asyncio.run(
        _run_flow(tmp_path, auto_place=True, scenario="total-changes")
    )

    assert result["status"] == "failed"
    assert result["reason"] == "total_changed"
    assert result["place_clicked"] is False
    assert result["cart_restored"] is True
    assert cart["place_count"] == 0
    assert place_state_at_click == []
    assert "$10.80" in "\n".join(result["log"])
    assert "$11.25" in "\n".join(result["log"])
    assert api.complete_calls == []


def test_target_flow_compares_drift_with_checked_final_total(tmp_path):
    result, api, cart, _, place_state_at_click = asyncio.run(
        _run_flow(tmp_path, auto_place=True, scenario="approved-total-drift")
    )

    assert result["status"] == "failed"
    assert result["reason"] == "total_changed"
    assert result["place_clicked"] is False
    assert result["cart_restored"] is True
    assert cart["place_count"] == 0
    assert place_state_at_click == []
    assert "$10.80" in "\n".join(result["log"])
    assert "$10.82" in "\n".join(result["log"])
    assert api.complete_calls == []


def test_target_flow_dry_run_restores_cart_without_placing(tmp_path):
    existing = [{"tcin": "9", "quantity": 2}]
    result, api, cart, _, place_state_at_click = asyncio.run(_run_flow(tmp_path, dry_run=True, initial_cart=existing))
    assert result["status"] == "dry_run_complete"
    assert result["cart_restored"] is True
    assert result["place_clicked"] is False
    assert cart["place_count"] == 0
    assert place_state_at_click == []
    assert cart["cart"] == existing
    assert api.final_calls
    assert api.complete_calls == []


def test_guest_dry_run_uses_cart_total_without_sign_in_or_checkout(tmp_path):
    result, api, cart, _, place_state_at_click = asyncio.run(
        _run_flow(tmp_path, dry_run=True, guest=True, scenario="guest-cart-total")
    )

    assert result["status"] == "dry_run_complete"
    assert result["totals"] == {"subtotal": 10.0, "shipping": None, "tax": None, "total": 10.8}
    assert result["totals_source"] == "cart_total"
    assert "Guest mode: skipping Target sign-in" in result["log"]
    assert not any("/account" in url or "/checkout" in url for url in cart["main_frame_urls"])
    assert result["cart_restored"] is True
    assert result["place_clicked"] is False
    assert api.final_calls == [("checkout-test", 10.8, "run-test-final")]
    assert api.complete_calls == []
    assert cart["cart"] == []
    assert cart["place_count"] == 0
    assert place_state_at_click == []


def test_guest_dry_run_uses_cart_subtotal_when_no_total_is_shown(tmp_path):
    result, api, cart, _, place_state_at_click = asyncio.run(
        _run_flow(tmp_path, dry_run=True, guest=True, scenario="guest-cart-subtotal")
    )

    assert result["status"] == "dry_run_complete"
    assert result["totals"]["subtotal"] == 10.0
    assert result["totals"]["total"] == 10.0
    assert result["totals_source"] == "cart_subtotal"
    assert "Guest dry run using cart subtotal as total" in result["log"]
    assert not any("/account" in url or "/checkout" in url for url in cart["main_frame_urls"])
    assert result["cart_restored"] is True
    assert api.final_calls == [("checkout-test", 10.0, "run-test-final")]
    assert api.complete_calls == []
    assert cart["place_count"] == 0
    assert place_state_at_click == []


def test_guest_cart_free_shipping_does_not_use_estimated_tax_as_shipping(tmp_path):
    result, _, _, _, place_state_at_click = asyncio.run(
        _run_flow(tmp_path, dry_run=True, guest=True, scenario="guest-cart-shipping-free-tax")
    )

    assert result["totals"]["shipping"] == 0.0
    assert result["totals"]["tax"] == 3.45
    assert result["totals"]["total"] == 13.45
    assert place_state_at_click == []


def test_guest_dry_run_fails_when_cart_has_no_readable_total_or_subtotal(tmp_path):
    result, _, cart, _, place_state_at_click = asyncio.run(
        _run_flow(tmp_path, dry_run=True, guest=True, scenario="guest-cart-no-total")
    )

    assert result["status"] == "failed"
    assert result["reason"] == "page_changed"
    assert "Target page did not match the expected checkout step" in result["log"]
    assert result["screenshot_path"].endswith("-cart.png")
    assert not any("/account" in url or "/checkout" in url for url in cart["main_frame_urls"])
    assert result["cart_restored"] is True
    assert cart["place_count"] == 0
    assert place_state_at_click == []


@pytest.mark.parametrize("scenario", ["account-direct-password", "account-password-choice"])
def test_target_flow_hands_signed_out_account_to_human(tmp_path, scenario):
    result, _, cart, writes, place_state_at_click = asyncio.run(
        _run_flow(tmp_path, dry_run=True, scenario=scenario, human_sign_in=True)
    )

    assert result["status"] == "dry_run_complete"
    assert "Target sign-in step complete" in result["log"]
    assert "buyer@example.com" not in str(result["log"])
    assert "not-logged-to-output" not in str(result["log"])
    assert any(write["status"] == "needs_human" and write["reason"] == "sign_in_required" for write in writes)
    assert cart["sign_in_submissions"] == {"email": None, "password": None, "code": None}
    assert result["cart_restored"] is True
    assert cart["place_count"] == 0
    assert place_state_at_click == []


def test_target_flow_waits_for_human_instead_of_submitting_delayed_login_fields(tmp_path):
    result, _, cart, writes, place_state_at_click = asyncio.run(
        _run_flow(tmp_path, dry_run=True, scenario="account-delayed-password", human_sign_in=True)
    )

    assert result["status"] == "dry_run_complete"
    assert "Target sign-in step complete" in result["log"]
    assert any(write["status"] == "needs_human" and write["reason"] == "sign_in_required" for write in writes)
    assert cart["sign_in_submissions"] == {"email": None, "password": None, "code": None}
    assert cart["place_count"] == 0
    assert place_state_at_click == []


@pytest.mark.parametrize("scenario", ["account-health-consent", "account-health-consent-fallback"])
def test_target_flow_dismisses_health_consent_before_sign_in(tmp_path, scenario):
    result, _, cart, writes, place_state_at_click = asyncio.run(
        _run_flow(tmp_path, dry_run=True, scenario=scenario, human_sign_in=True)
    )

    assert result["status"] == "dry_run_complete"
    assert result["log"].count("Dismissed Target health-data notice") == 1
    assert any(write["status"] == "needs_human" and write["reason"] == "sign_in_required" for write in writes)
    assert cart["health_consent_dismissed"] is True
    assert cart["sign_in_submissions"] == {"email": None, "password": None, "code": None}
    assert cart["place_count"] == 0
    assert place_state_at_click == []


def test_target_flow_skips_login_for_signed_in_account_page(tmp_path):
    result, _, cart, writes, place_state_at_click = asyncio.run(
        _run_flow(tmp_path, dry_run=True, scenario="account-already-signed-in")
    )

    assert result["status"] == "dry_run_complete"
    assert "Target sign-in step complete" in result["log"]
    assert not any(write["status"] == "needs_human" and write["reason"] == "sign_in_required" for write in writes)
    assert result["cart_restored"] is True
    assert cart["place_count"] == 0
    assert place_state_at_click == []


def test_target_flow_opens_exact_sign_in_control_when_no_fields_are_visible(tmp_path):
    result, _, cart, writes, place_state_at_click = asyncio.run(
        _run_flow(tmp_path, dry_run=True, scenario="account-sign-in-button", human_sign_in=True)
    )

    assert result["status"] == "dry_run_complete"
    assert "Target sign-in step complete" in result["log"]
    assert any(write["status"] == "needs_human" and write["reason"] == "sign_in_required" for write in writes)
    assert cart["sign_in_clicks"] == 1
    assert cart["sign_in_submissions"] == {"email": None, "password": None, "code": None}
    assert cart["place_count"] == 0
    assert place_state_at_click == []


def test_target_flow_waits_for_human_sign_in_and_verifies_the_account_page(tmp_path):
    result, _, cart, writes, place_state_at_click = asyncio.run(
        _run_flow(tmp_path, dry_run=True, scenario="account-human-sign-in", human_sign_in=True)
    )

    assert result["status"] == "dry_run_complete"
    assert "Waiting for the user to sign in to Target in the live view" in result["log"]
    assert "Target sign-in step complete" in result["log"]
    assert any(write["status"] == "needs_human" and write["reason"] == "sign_in_required" for write in writes)
    assert cart["sign_in_submissions"] == {"email": None, "password": None, "code": None}
    assert cart["place_count"] == 0
    assert place_state_at_click == []


def test_human_sign_in_wait_requires_two_stable_redirect_polls(tmp_path):
    class FastClock:
        def __init__(self):
            self.now = 0

        def __call__(self):
            return self.now

        async def sleep(self, seconds):
            self.now += seconds
            await asyncio.sleep(0)

    clock = FastClock()
    page = type(
        "Page",
        (),
        {"url": "https://www.target.com/", "get_by_role": lambda self, *args, **kwargs: object()},
    )()
    flow = TargetCheckoutFlow(
        page,
        lambda _: None,
        list,
        FakeApi(),
        _initial_state(dry_run=True),
        [],
        "buyer@example.com",
        "not-logged-to-output",
        tmp_path,
        sleep=clock.sleep,
        clock=clock,
        captcha_timeout=10,
    )
    flow._dismiss_notices = AsyncMock()
    flow._wait_for_captcha = AsyncMock()
    flow._current_sign_in_field = AsyncMock(return_value=None)
    flow._first_visible = AsyncMock(return_value=None)

    asyncio.run(flow._wait_for_human_sign_in())

    assert flow._current_sign_in_field.await_count == 2
    assert flow._first_visible.await_count == 4
    assert clock.now == 5
    assert flow.state["status"] == "needs_human"
    assert flow.state["reason"] == "sign_in_required"


def test_human_sign_in_wait_returns_immediately_for_signed_in_indicator(tmp_path):
    class FastClock:
        def __init__(self):
            self.now = 0

        def __call__(self):
            return self.now

        async def sleep(self, seconds):
            self.now += seconds
            await asyncio.sleep(0)

    clock = FastClock()
    page = type(
        "Page",
        (),
        {"url": "https://www.target.com/login", "get_by_role": lambda self, *args, **kwargs: object()},
    )()
    flow = TargetCheckoutFlow(
        page,
        lambda _: None,
        list,
        FakeApi(),
        _initial_state(dry_run=True),
        [],
        "buyer@example.com",
        "not-logged-to-output",
        tmp_path,
        sleep=clock.sleep,
        clock=clock,
        captcha_timeout=10,
    )
    flow._dismiss_notices = AsyncMock()
    flow._wait_for_captcha = AsyncMock()
    flow._current_sign_in_field = AsyncMock(side_effect=AssertionError("field should not be checked"))
    flow._first_visible = AsyncMock(return_value=object())

    asyncio.run(flow._wait_for_human_sign_in())

    assert flow._first_visible.await_count == 1
    assert flow._current_sign_in_field.await_count == 0
    assert flow._wait_for_captcha.await_count == 0
    assert clock.now == 0


def test_target_flow_waits_for_account_page_to_finish_rendering(tmp_path):
    result, _, cart, _, place_state_at_click = asyncio.run(
        _run_flow(tmp_path, dry_run=True, scenario="account-slow-signed-in")
    )

    assert result["status"] == "dry_run_complete"
    assert "Target sign-in step complete" in result["log"]
    assert cart["place_count"] == 0
    assert place_state_at_click == []


def test_target_flow_ignores_sign_in_and_security_link(tmp_path):
    result, _, cart, _, place_state_at_click = asyncio.run(
        _run_flow(tmp_path, dry_run=True, scenario="account-signin-security")
    )

    assert result["status"] == "dry_run_complete"
    assert "Target sign-in step complete" in result["log"]
    assert cart["place_count"] == 0
    assert place_state_at_click == []


def test_sign_in_controls_match_only_the_exact_name():
    class PageProbe:
        def get_by_role(self, role, *, name):
            return role, name

    controls = Selectors.sign_in_controls(PageProbe())
    assert controls[0][1].fullmatch("Sign in")
    assert not controls[0][1].fullmatch("Sign in & security")
    assert not controls[1][1].fullmatch("Sign in & security")


def test_target_flow_fails_unknown_account_state_with_injected_clock(tmp_path):
    class FastClock:
        def __init__(self):
            self.now = 0

        def __call__(self):
            return self.now

        async def sleep(self, seconds):
            self.now += seconds
            await asyncio.sleep(0)

    clock = FastClock()
    result, _, cart, _, place_state_at_click = asyncio.run(
        _run_flow(
            tmp_path,
            dry_run=True,
            scenario="account-unknown",
            clock=clock,
            sleep=clock.sleep,
        )
    )

    assert result["status"] == "failed"
    assert result["reason"] == "sign_in_failed"
    assert clock.now >= 20
    assert "unknown after 20s" in "\n".join(result["log"])
    screenshot_path = tmp_path / "run-screenshots" / "run-test-sign_in.png"
    html_path = tmp_path / "run-screenshots" / "run-test-sign_in.html"
    aria_path = tmp_path / "run-screenshots" / "run-test-sign_in.aria.txt"
    assert result["screenshot_path"] == str(screenshot_path)
    assert result["html_path"] == str(html_path)
    assert result["aria_snapshot_path"] == str(aria_path)
    assert screenshot_path.is_file()
    assert "Loading account" in html_path.read_text()
    assert "Loading account" in aria_path.read_text()
    assert cart["place_count"] == 0
    assert place_state_at_click == []


def test_target_flow_does_not_auto_submit_credentials_on_signed_out_page(tmp_path):
    result, _, cart, writes, place_state_at_click = asyncio.run(
        _run_flow(tmp_path, dry_run=True, scenario="account-login-rejected", human_sign_in=True)
    )

    assert result["status"] == "dry_run_complete"
    assert any(write["status"] == "needs_human" and write["reason"] == "sign_in_required" for write in writes)
    assert cart["sign_in_submissions"] == {"email": None, "password": None, "code": None}
    assert "buyer@example.com" not in str(result["log"])
    assert "not-logged-to-output" not in str(result["log"])
    assert result["cart_restored"] is True
    assert cart["place_count"] == 0
    assert place_state_at_click == []


def test_target_flow_times_out_waiting_for_human_sign_in(tmp_path):
    class FastClock:
        def __init__(self):
            self.now = 0

        def __call__(self):
            return self.now

        async def sleep(self, seconds):
            self.now += seconds
            await asyncio.sleep(0)

    clock = FastClock()
    result, _, cart, _, place_state_at_click = asyncio.run(
        _run_flow(
            tmp_path,
            dry_run=True,
            scenario="account-no-next-email",
            clock=clock,
            sleep=clock.sleep,
        )
    )

    assert result["status"] == "failed"
    assert result["reason"] == "sign_in_timeout"
    assert "user sign-in timed out" in "\n".join(result["log"])
    assert result["screenshot_path"] == str(tmp_path / "run-screenshots" / "run-test-sign_in.png")
    assert result["html_path"] == str(tmp_path / "run-screenshots" / "run-test-sign_in.html")
    assert result["aria_snapshot_path"] == str(tmp_path / "run-screenshots" / "run-test-sign_in.aria.txt")
    assert Path(result["screenshot_path"]).is_file()
    assert Path(result["html_path"]).is_file()
    assert Path(result["aria_snapshot_path"]).is_file()
    assert cart["place_count"] == 0
    assert place_state_at_click == []


def test_target_flow_verifies_account_after_human_sign_in_redirect_without_indicator(tmp_path):
    result, _, cart, writes, place_state_at_click = asyncio.run(
        _run_flow(
            tmp_path,
            dry_run=True,
            scenario="account-password-home-redirect",
            human_sign_in=True,
        )
    )

    assert result["status"] == "dry_run_complete"
    assert "Waiting for the user to sign in to Target in the live view" in result["log"]
    assert "Target sign-in step complete" in result["log"]
    assert any(write["status"] == "needs_human" and write["reason"] == "sign_in_required" for write in writes)
    assert cart["sign_in_submissions"] == {"email": None, "password": None, "code": None}
    assert cart["place_count"] == 0
    assert place_state_at_click == []


def test_target_flow_logs_timeout_details_and_saves_error_screenshot(tmp_path):
    from playwright.async_api import TimeoutError as PlaywrightTimeoutError

    email = "buyer@example.com"
    password = "not-logged-to-output"

    class TimeoutBody:
        async def aria_snapshot(self):
            return f"Email {email}; password {password}"

    class TimeoutPage:
        url = "https://www.target.com/signin?session=hidden"

        async def goto(self, *args, **kwargs):
            raise PlaywrightTimeoutError(f"Navigation timed out for {password}: {'x' * 400}")

        async def content(self):
            return f"<p>{email}</p><input value='{password}'>"

        def locator(self, selector):
            assert selector == "body"
            return TimeoutBody()

        async def screenshot(self, *, path, full_page):
            assert full_page is True
            Path(path).write_bytes(b"fixture screenshot")

    writes = []
    flow = TargetCheckoutFlow(
        TimeoutPage(),
        writes.append,
        list,
        None,
        _initial_state(),
        [],
        email,
        password,
        tmp_path,
    )

    result = asyncio.run(flow.run())

    screenshot_path = tmp_path / "run-screenshots" / "run-test-error.png"
    html_path = tmp_path / "run-screenshots" / "run-test-error.html"
    aria_path = tmp_path / "run-screenshots" / "run-test-error.aria.txt"
    error_log = next(line for line in result["log"] if "TimeoutError:" in line)
    summary = error_log.split("TimeoutError: ", 1)[1].split("; page=", 1)[0]
    assert result["status"] == "failed"
    assert result["reason"] == "page_changed"
    assert "TimeoutError" in error_log
    assert "[REDACTED]" in error_log
    assert password not in error_log
    assert email not in error_log
    assert len(summary) == 300
    assert "https://www.target.com/signin" in error_log
    assert "session=hidden" not in error_log
    assert result["screenshot_path"] == str(screenshot_path)
    assert screenshot_path.read_bytes() == b"fixture screenshot"
    assert result["html_path"] == str(html_path)
    assert result["aria_snapshot_path"] == str(aria_path)
    assert "[REDACTED]" in html_path.read_text()
    assert email not in html_path.read_text()
    assert password not in html_path.read_text()
    assert "[REDACTED]" in aria_path.read_text()
    assert email not in aria_path.read_text()
    assert password not in aria_path.read_text()


def test_unknown_page_saves_html_and_aria_diagnostics(tmp_path):
    email = "buyer@example.com"
    password = "not-logged-to-output"

    class DiagnosticBody:
        async def aria_snapshot(self):
            return f"Email {email}; password {password}"

    class DiagnosticPage:
        url = "https://www.target.com/product"

        async def screenshot(self, *, path, full_page):
            assert full_page is True
            Path(path).write_bytes(b"fixture screenshot")

        async def content(self):
            return f"<p>{email}</p><input value='{password}'>"

        def locator(self, selector):
            assert selector == "body"
            return DiagnosticBody()

    flow = TargetCheckoutFlow(
        DiagnosticPage(),
        list,
        list,
        None,
        _initial_state(),
        [],
        email,
        password,
        tmp_path,
    )

    with pytest.raises(_FlowStop):
        asyncio.run(flow._unknown_page("product"))

    screenshot_path = tmp_path / "run-screenshots" / "run-test-product.png"
    html_path = tmp_path / "run-screenshots" / "run-test-product.html"
    aria_path = tmp_path / "run-screenshots" / "run-test-product.aria.txt"
    assert flow.state["reason"] == "page_changed"
    assert flow.state["screenshot_path"] == str(screenshot_path)
    assert flow.state["html_path"] == str(html_path)
    assert flow.state["aria_snapshot_path"] == str(aria_path)
    assert screenshot_path.read_bytes() == b"fixture screenshot"
    assert "[REDACTED]" in html_path.read_text()
    assert email not in html_path.read_text()
    assert password not in html_path.read_text()
    assert "[REDACTED]" in aria_path.read_text()
    assert email not in aria_path.read_text()
    assert password not in aria_path.read_text()


def test_requested_item_left_in_cart_is_not_removed_during_restore(tmp_path):
    existing = [{"tcin": "1", "quantity": 1}]
    result, api, cart, _, place_state_at_click = asyncio.run(
        _run_flow(tmp_path, initial_cart=existing, scenario="unsaveable-requested")
    )

    assert result["status"] == "failed"
    assert result["reason"] == "item_already_in_cart"
    assert result["cart_restored"] is True
    assert cart["cart"] == existing
    assert cart["place_count"] == 0
    assert place_state_at_click == []
    assert api.final_calls == []


def test_requested_item_in_saved_for_later_does_not_block_run(tmp_path):
    saved = [{"tcin": "1", "quantity": 1}]
    result, api, cart, _, place_state_at_click = asyncio.run(_run_flow(tmp_path, dry_run=True, initial_saved=saved))

    assert result["status"] == "dry_run_complete"
    assert result["reason"] is None
    assert result["cart_restored"] is True
    assert cart["cart"] == []
    assert cart["saved"] == saved
    assert cart["place_count"] == 0
    assert place_state_at_click == []
    assert api.final_calls


def test_cart_navigation_list_item_is_ignored(tmp_path):
    result, _, cart, _, place_state_at_click = asyncio.run(_run_flow(tmp_path, dry_run=True, scenario="nav-cart-item"))

    assert result["status"] == "dry_run_complete"
    assert result["cart_restored"] is True
    assert cart["cart"] == []
    assert cart["place_count"] == 0
    assert place_state_at_click == []


def test_target_flow_captcha_waits_for_human_then_clears(tmp_path):
    result, _, _, _, _ = asyncio.run(_run_flow(tmp_path, dry_run=True, challenge=True))
    assert result["status"] == "dry_run_complete"
    assert any("Human verification cleared" in line for line in result["log"])


def test_target_flow_detects_quick_verification_in_frame(tmp_path):
    result, _, cart, writes, place_state_at_click = asyncio.run(
        _run_flow(tmp_path, dry_run=True, scenario="captcha-frame")
    )

    assert result["status"] == "dry_run_complete"
    assert any("Human verification required" in line for line in result["log"])
    assert any(write["status"] == "needs_human" and write["reason"] == "captcha" for write in writes)
    assert result["cart_restored"] is True
    assert cart["place_count"] == 0
    assert place_state_at_click == []


def test_target_flow_detects_late_quick_verification_in_frame(tmp_path):
    result, _, cart, writes, place_state_at_click = asyncio.run(
        _run_flow(tmp_path, dry_run=True, scenario="captcha-frame-late")
    )

    assert result["status"] == "dry_run_complete"
    assert any("Human verification required" in line for line in result["log"])
    assert any(write["status"] == "needs_human" and write["reason"] == "captcha" for write in writes)
    assert result["cart_restored"] is True
    assert cart["place_count"] == 0
    assert place_state_at_click == []


def test_cancellation_after_add_wait_restores_new_item(tmp_path):
    result, _, cart, _, place_state_at_click = asyncio.run(_run_flow(tmp_path, scenario="add-captcha-cancel"))

    assert result["status"] == "cancelled"
    assert result["reason"] == "cancelled"
    assert result["added_tcins"] == ["1"]
    assert result["cart_restored"] is True
    assert cart["cart"] == []
    assert cart["place_count"] == 0
    assert place_state_at_click == []


def test_hidden_challenge_frame_does_not_block_resuming_run(tmp_path):
    result, _, cart, _, place_state_at_click = asyncio.run(
        _run_flow(tmp_path, dry_run=True, scenario="captcha-frame-stale")
    )

    assert result["status"] == "dry_run_complete"
    assert result["reason"] is None
    assert result["cart_restored"] is True
    assert cart["place_count"] == 0
    assert place_state_at_click == []


def test_restore_cart_without_changes_skips_target_navigation(tmp_path):
    from tps.browser.target_flow import TargetCheckoutFlow

    class UnexpectedPage:
        async def goto(self, *args, **kwargs):
            raise AssertionError("cart navigation should be skipped")

    writes = []
    flow = TargetCheckoutFlow(
        UnexpectedPage(),
        writes.append,
        list,
        None,
        _initial_state(),
        [],
        "",
        "",
        tmp_path,
    )

    asyncio.run(flow._restore_cart())

    assert flow.state["cart_restored"] is True
    assert "Cart restoration skipped; no cart changes were made" in flow.state["log"]


def test_restore_cart_waits_for_verification_when_cart_was_changed(tmp_path):
    result, _, cart, writes, place_state_at_click = asyncio.run(
        _run_flow(tmp_path, dry_run=True, scenario="restore-captcha")
    )

    assert result["cart_restored"] is True
    assert any(
        write["status"] == "needs_human" and "Waiting for verification to restore the cart" in write["log"]
        for write in writes
    )
    assert cart["place_count"] == 0
    assert place_state_at_click == []


def test_target_flow_captcha_during_human_sign_in_restores_sign_in_reason(tmp_path):
    result, _, cart, writes, place_state_at_click = asyncio.run(
        _run_flow(
            tmp_path,
            dry_run=True,
            scenario="account-human-sign-in-captcha",
            human_sign_in=True,
            captcha_during_human_sign_in=True,
        )
    )

    assert result["status"] == "dry_run_complete"
    assert result["reason"] is None
    assert any(write["status"] == "needs_human" and write["reason"] == "captcha" for write in writes)
    assert any(
        write["status"] == "needs_human"
        and write["reason"] == "sign_in_required"
        and any("Human verification cleared" in line for line in write["log"])
        for write in writes
    )
    assert cart["sign_in_submissions"] == {"email": None, "password": None, "code": None}
    assert cart["place_count"] == 0
    assert place_state_at_click == []


def test_target_flow_rejects_unexpected_cart_items_and_restores(tmp_path):
    result, api, cart, _, _ = asyncio.run(_run_flow(tmp_path, dry_run=True, scenario="extra-cart"))

    assert result["status"] == "failed"
    assert result["reason"] == "unexpected_cart_items"
    assert result["cart_restored"] is True
    assert cart["cart"] == []
    assert api.final_calls == []


def test_target_flow_accepts_buy_box_shipping_without_explicit_control(tmp_path):
    result, api, cart, _, place_state_at_click = asyncio.run(
        _run_flow(tmp_path, dry_run=True, scenario="implicit-shipping")
    )

    assert result["status"] == "dry_run_complete"
    assert result["cart_restored"] is True
    assert cart["cart"] == []
    assert cart.get("protection_ticked") is not True
    assert cart["place_count"] == 0
    assert place_state_at_click == []
    assert api.final_calls


@pytest.mark.parametrize("scenario", ["remote-shipping-signal", "remote-shipping-signal-deep"])
def test_target_flow_ignores_shipping_text_outside_buy_box(tmp_path, scenario):
    result, api, cart, _, place_state_at_click = asyncio.run(_run_flow(tmp_path, dry_run=True, scenario=scenario))

    assert result["status"] == "failed"
    assert result["reason"] == "page_changed"
    assert result["cart_restored"] is True
    assert cart["cart"] == []
    assert cart["place_count"] == 0
    assert place_state_at_click == []
    assert api.final_calls == []


@pytest.mark.parametrize(
    ("tcin", "reason"),
    [("2", "not_shippable"), ("3", "below_shipping_minimum")],
)
def test_target_flow_shipping_restrictions_restore_cart(tmp_path, tcin, reason):
    result, api, cart, _, _ = asyncio.run(_run_flow(tmp_path, tcin=tcin))
    assert result["status"] == "failed"
    assert result["reason"] == reason
    assert result["cart_restored"] is True
    assert cart["cart"] == []
    assert api.final_calls == []


def test_target_flow_final_total_block_restores_cart(tmp_path):
    result, api, cart, _, _ = asyncio.run(
        _run_flow(tmp_path, dry_run=True, final_status="blocked", final_reason="spend_max_per_day")
    )
    assert result["status"] == "failed"
    assert result["reason"] == "final_total_blocked"
    assert result["final_total_check"] == {"status": "blocked", "reason": "spend_max_per_day"}
    assert result["cart_restored"] is True
    assert result["place_clicked"] is False
    assert cart["cart"] == []
    assert api.complete_calls == []
