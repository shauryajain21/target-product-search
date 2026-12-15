"""Centralized accessible selectors for the Target checkout flow."""

from __future__ import annotations

import re


class TargetSelectors:
    @staticmethod
    def body(page):
        return page.locator("body")

    @classmethod
    async def body_text(cls, page) -> str:
        return await cls.body(page).inner_text()

    @staticmethod
    def sign_in_controls(page):
        pattern = re.compile(r"^sign in$", re.IGNORECASE)
        return [
            page.get_by_role("button", name=pattern),
            page.get_by_role("link", name=pattern),
        ]

    @staticmethod
    def health_consent_button(page):
        consent_dialog = page.get_by_role("dialog", name=re.compile(r"health data consent", re.IGNORECASE))
        return [
            page.locator("#VA_HEALTH_CONSENT_BUTTON"),
            consent_dialog.get_by_role("button", name=re.compile(r"^continue shopping$", re.IGNORECASE)),
        ]

    @staticmethod
    def signed_in_indicators(page):
        return [
            page.get_by_role("link", name=re.compile(r"^sign out$", re.IGNORECASE)),
            page.get_by_role("button", name=re.compile(r"^sign out$", re.IGNORECASE)),
            page.get_by_role("heading", name=re.compile(r"^(?:hi|hello),?\s", re.IGNORECASE)),
            page.get_by_role("heading", name=re.compile(r"^account$", re.IGNORECASE)),
        ]

    @staticmethod
    def email_field(page):
        return page.get_by_label(re.compile(r"email|phone|mobile", re.IGNORECASE))

    @staticmethod
    def password_field(page):
        return page.get_by_label(re.compile(r"password", re.IGNORECASE))

    @staticmethod
    def password_choice(page):
        return page.get_by_role(
            "button",
            name=re.compile(
                r"enter (?:your )?password|use (?:a )?password|sign in with password",
                re.IGNORECASE,
            ),
        )

    @staticmethod
    def verification_field(page):
        return page.get_by_label(re.compile(r"(one[- ]time|verification|security)?\s*code", re.IGNORECASE))

    @staticmethod
    def sign_in_submit(page):
        return page.get_by_role("button", name=re.compile(r"^(sign in|continue|verify)$", re.IGNORECASE))

    @staticmethod
    def cart_item_rows(page):
        return page.get_by_role("listitem").filter(has=page.locator('a[href*="/p/"]'))

    @staticmethod
    def row_links(row):
        return row.get_by_role("link")

    @staticmethod
    def save_for_later(row):
        return row.get_by_role("button", name=re.compile(r"save for later", re.IGNORECASE))

    @staticmethod
    def move_to_cart(row):
        return row.get_by_role("button", name=re.compile(r"move to cart", re.IGNORECASE))

    @staticmethod
    def remove_item(row):
        return row.get_by_role("button", name=re.compile(r"remove", re.IGNORECASE))

    @staticmethod
    def shipping_option(page):
        return page.get_by_role("radio", name=re.compile(r"^shipping$", re.IGNORECASE))

    @staticmethod
    def shipping_button(page):
        return page.get_by_role("button", name=re.compile(r"^shipping$", re.IGNORECASE))

    @staticmethod
    def quantity_control(scope):
        return scope.get_by_role("combobox", name=re.compile(r"quantity|qty", re.IGNORECASE))

    @staticmethod
    def add_to_cart(page):
        return page.get_by_role("button", name=re.compile(r"add to cart", re.IGNORECASE))

    @classmethod
    async def buy_box_text(cls, page) -> str:
        add_button = cls.add_to_cart(page)
        if not await add_button.count():
            return ""
        return await add_button.first.evaluate(
            """button => {
      const signal = /ship to \\d{5}|arrives by|ships free/i;
      let node = button.parentElement;
      for (let level = 0; node && level < 6; level++) {
        const text = node.innerText || "";
        if (text.length <= 3000 && signal.test(text)) return text;
        if (node === document.body) break;
        node = node.parentElement;
      }
              return "";
            }"""
        )

    @staticmethod
    def place_order(page):
        return page.get_by_role("button", name=re.compile(r"^place your order$", re.IGNORECASE))
