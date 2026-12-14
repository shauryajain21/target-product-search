---
name: shop-target
description: Find and buy Target products for a user through this repo's search and guarded checkout API, then complete the purchase in the browser with the requester's Target account after they approve.
---

# Shop Target through the product API

Use this when someone asks you to find, compare or buy a product. You shop only through
this repo's API. Never fetch or scrape target.com or redsky.target.com, and never run crawl
or enrichment scripts. The only time you open target.com is in the browser in step 4, to
check out one approved order.

## 1. Start the local API (once per session)

```bash
cd ~/repos/target-product-search 2>/dev/null || { git clone https://github.com/shauryajain21/target-product-search ~/repos/target-product-search && cd ~/repos/target-product-search; }
pip install uv >/dev/null 2>&1; uv venv -p 3.11 .venv && . .venv/bin/activate && uv pip install -e .
export AGENT_KEY=$(openssl rand -hex 16) ADMIN_KEY=$(openssl rand -hex 16)
API_KEYS=$AGENT_KEY ADMIN_KEY=$ADMIN_KEY nohup python -m tps.dev \
  --data sample_100_target_1p.json --data sample_100.json --port 8000 > /tmp/tps.log 2>&1 &
until curl -sf localhost:8000/health >/dev/null; do sleep 1; done
```

The catalog is a 200-product sample (100 sold by Target, 100 by Target Plus sellers).
Prices come from a snapshot: quote the response's `as_of` when you give prices.
There is no stock data yet.

## 2. Search

```bash
curl -s -G localhost:8000/v1/search -H "Authorization: Bearer $AGENT_KEY" \
  --data-urlencode "q=kpop cd under \$20" --data-urlencode k=10
```

Phrases like "under $20", "4+ stars", "on sale" and "cheapest" become filters
automatically; check `parsed` in the response. Explicit params override them:
`min_price`, `max_price`, `min_rating`, `brand` (hard filter), `on_sale`, `sort`
(`price_asc` or `rating_desc`). Product details: `GET /v1/products/{tcin}`.

Reply with your top 1-3 picks: title, price (and the regular price if it's on sale),
rating with review count, seller, and the product URL. Say why each fits the request.
If nothing fits, say so. Don't stretch a near-miss into a match.

## 3. Checkout (only when the user asked to buy)

```bash
curl -s localhost:8000/v1/checkouts -H "Authorization: Bearer $AGENT_KEY" \
  -H "Content-Type: application/json" -H "Idempotency-Key: $(uuidgen)" \
  -d '{"items":[{"tcin":"<tcin>","quantity":1}]}'
```

Act on `status`:

- `ready`: confirm with `POST /v1/checkouts/{id}/confirm` (agent key).
- `needs_approval` (estimated subtotal is over $50): ask the person who asked you, in
  plain words, "Approve $X for <item>?" Only after an explicit yes from them, call
  `POST /v1/approvals/{id}/approve` with `$ADMIN_KEY`, then confirm. If they say no, call
  `POST /v1/approvals/{id}/deny`. Never approve on your own judgment.
- `blocked`: a spend limit was hit ($200 per order, $500 per day). Tell the user which
  limit applied. Don't split the order or change limits to get around it.

After confirming, a `handoff` result has `continue_urls`. Then finish the purchase in
your browser (step 4). If you can't, give the user those links and say the purchase isn't
complete until they finish it on target.com. Never claim an order was placed unless the
API status is `placed`.

## 4. Complete the purchase on target.com (browser)

Use your own Chrome browser, acting for the requester with their Target account. Only
do this for a checkout that is in `handoff` status.

1. **Sign in.** Open https://www.target.com. If you aren't signed in, sign in with
   `$TARGET_EMAIL` and `$TARGET_PASSWORD`. Type them only into Target's sign-in form.
   Never print, log or repeat them. If Target asks for a one-time code, ask the requester
   for it.
2. **CAPTCHA or "verify you're human".** Stop and ask the requester to solve it in your
   browser (Computer tab), then continue. Never try to solve, skip or get around it. Don't
   retry in a loop.
3. **Cart.** If the cart already has items that aren't in this checkout, move them to
   "Save for later". Don't delete them. Open each `continue_urls` link, choose
   **Shipping** (not pickup or same-day delivery), set the quantity, and click
   **Add to cart**. If Target says an item can't ship to the saved address, or the order
   is under Target's shipping minimum ($35), stop and tell the requester. Don't switch
   items or add things to reach the minimum without asking.
4. **Checkout page.** Go to the cart, then **Check out**. Check that the items and
   quantities match the API checkout exactly. Use only the saved shipping address and the
   saved card. Never enter new card details, change the address, or accept sign-ups,
   subscriptions or offers (RedCard, Circle 360, protection plans).
5. **Gate the final total.** Read the order total, including tax and shipping, then call:
   ```bash
   curl -s localhost:8000/v1/checkouts/<id>/final-total -H "Authorization: Bearer $AGENT_KEY" \
     -H "Content-Type: application/json" -d '{"total": 12.34}'
   ```
   If the status is no longer `handoff` (for example `blocked`), stop and tell the
   requester why. Don't place the order.
6. **Ask before the final click, every time.** Send the requester: "Place order on
   Target: <items and quantities>. Total $X (subtotal $A, tax $B, shipping $C), shipping to
   <city>, card ending <last 4>. Reply yes to place it." Click **Place your order** only
   after an explicit yes to this message. Anything else means don't place it.
**Dry run.** If the request says "dry run" or "test without buying", do steps 1-6 for
real, starting the step 6 question with "DRY RUN:". Whatever the reply, never click
**Place your order**. Instead, remove the items you added from the cart and move back
any items you put in "Save for later". Then reply "Dry run complete, no order placed"
with Target's total breakdown, how it compared with the API estimate, and the final-total
check result. Skip steps 7-8.

7. **Place once.** Click **Place your order** a single time. If the page errors or hangs,
   check the account's order history before trying again, so you never place two orders.
8. **Record the order.** Read the order number and the charged total from the
   confirmation page, then call:
   ```bash
   curl -s localhost:8000/v1/checkouts/<id>/complete -H "Authorization: Bearer $AGENT_KEY" \
     -H "Content-Type: application/json" -H "Idempotency-Key: $(uuidgen)" \
     -d '{"order_id": "<Target order number>", "total": 12.34}'
   ```
   Then reply with the order number, the total, and the delivery estimate Target shows.

## 5. Report the cost of the task

End each shopping reply with one line: the number of API calls you made and the total
time from first search to the last response, e.g. `3 API calls, 1.4 s`. This is the
comparison point against browser agents.
