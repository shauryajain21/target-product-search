---
name: shop-target
description: Find Target products through this repo's API and manage guarded checkout runs with explicit human approval.
---

# Shop Target through the product API

Use this when someone asks you to find, compare or buy a product. You shop only through
this repo's API. Never fetch, scrape, or open target.com or redsky.target.com yourself, and
never run crawl or enrichment scripts. Checkout is handled by the managed browser-run API;
the human may use its live-view link to solve a challenge.

## 1. Configure the API (once per session)

Browser runs require a deployed API and browser worker. If `TPS_API_URL` is already set,
use that deployed API and set both keys:

```bash
: "${TPS_API_URL:?Set the deployed API URL}"
: "${TPS_API_KEY:?Set the agent key}"
: "${TPS_ADMIN_KEY:?Set the human approval key}"
```

When `TPS_API_URL` is unset, the local server remains available for search and checkout
fallbacks. Local mode does not provide browser runs; use a deployed API for those:

```bash
cd ~/repos/target-product-search 2>/dev/null || { git clone https://github.com/shauryajain21/target-product-search ~/repos/target-product-search && cd ~/repos/target-product-search; }
pip install uv >/dev/null 2>&1; uv venv -p 3.11 .venv && . .venv/bin/activate && uv pip install -e .
export AGENT_KEY=$(openssl rand -hex 16) ADMIN_KEY=$(openssl rand -hex 16)
API_KEYS=$AGENT_KEY ADMIN_KEY=$ADMIN_KEY nohup python -m tps.dev \
  --data sample_100_target_1p.json --data sample_100.json --port 8000 > /tmp/tps.log 2>&1 &
until curl -sf localhost:8000/health >/dev/null; do sleep 1; done
export TPS_API_URL=http://127.0.0.1:8000 TPS_API_KEY=$AGENT_KEY TPS_ADMIN_KEY=$ADMIN_KEY
```

The catalog is a 200-product sample (100 sold by Target, 100 by Target Plus sellers).
Prices come from a snapshot: quote the response's `as_of` when you give prices.
There is no stock data yet.

## 2. Search

If `TPS_SEARCH_URL` is set, search that index instead. Send `TPS_SEARCH_KEY` if that
index has keys configured (an index without keys ignores the header):

```bash
curl -s -G "$TPS_SEARCH_URL/v1/search" -H "Authorization: Bearer $TPS_SEARCH_KEY" \
  --data-urlencode "q=kpop cd under \$20" --data-urlencode k=10
curl -s "$TPS_SEARCH_URL/v1/products/<tcin>" -H "Authorization: Bearer $TPS_SEARCH_KEY"
```

Otherwise, use the authenticated shopper API:

```bash
curl -s -G "$TPS_API_URL/v1/search" -H "Authorization: Bearer $TPS_API_KEY" \
  --data-urlencode "q=kpop cd under \$20" --data-urlencode k=10
```

Phrases like "under $20", "4+ stars", "on sale" and "cheapest" become filters
automatically; check `parsed` in the response. Explicit params override them:
`min_price`, `max_price`, `min_rating`, `brand` (hard filter), `on_sale`, `sort`
(`price_asc` or `rating_desc`). Without `TPS_SEARCH_URL`, product details are available
at `GET $TPS_API_URL/v1/products/{tcin}`. Use `$TPS_API_URL` with `$TPS_API_KEY` for all
checkout and browser-run requests regardless of the search URL. The MCP server also
uses `TPS_SEARCH_URL` and optional `TPS_SEARCH_KEY` for `search_products` and `get_product`.

Before searching, turn the request into a clean product query: drop filler such as "buy",
"get me" or "find", and fix obvious misspellings (e.g. "mario card deulux" becomes
"mario kart 8 deluxe"). Search with `k=20`. If the right product isn't among the results,
try one or two rewordings (full product name, brand plus model) and merge the results.

When the user names a product to buy, reply with a numbered list of up to 6 options that
match what they asked for (editions, bundles, used/new), skipping unrelated items such as
clothing or toys that only share a word. Lead each option with its price (`$X.XX`), adding
`(was $Y.YY)` when `on_sale` is true and `reg_price` is set. Include title, rating with
review count, seller, and the product URL. Then ask "Which one should I buy?" and start
checkout only for the option the user picks. For a general question that isn't a buy request,
give your top 1-3 picks in the same format and say why each fits.
Don't show `image_url`: the current index returns the same placeholder image for every
product. If nothing fits, say so. Don't stretch a near-miss into a match.

## 3. Checkout (only when the user asked to buy)

```bash
curl -s "$TPS_API_URL/v1/checkouts" -H "Authorization: Bearer $TPS_API_KEY" \
  -H "Content-Type: application/json" -H "Idempotency-Key: $(uuidgen)" \
  -d '{"items":[{"tcin":"<tcin>","quantity":1}]}'
```

Act on `status`:

- `ready`: confirm with `POST /v1/checkouts/{id}/confirm` (agent key).
- `needs_approval` (estimated subtotal is over $50): ask the person who asked you, in
  plain words, "Approve $X for <item>?" Only after an explicit yes from them, call
  `POST /v1/approvals/{id}/approve` with `$TPS_ADMIN_KEY`, then confirm. If they say no, call
  `POST /v1/approvals/{id}/deny`. Never approve on your own judgment.
- `blocked`: a spend limit was hit ($200 per order, $500 per day). Tell the user which
  limit applied. Don't split the order or change limits to get around it.

After confirming, continue only if the checkout is in `handoff`:

```bash
curl -s -X POST "$TPS_API_URL/v1/checkouts/<id>/browser-runs" \
  -H "Authorization: Bearer $TPS_API_KEY" -H "Content-Type: application/json" \
  -H "Idempotency-Key: $(uuidgen)" -d '{"dry_run":false}'
```

For a dry run that does not use the Target account session, start with
`{"dry_run":true,"guest":true}`. Guest mode uses a fresh browser context and reads the
cart total, falling back to the cart subtotal when no total is shown. The API rejects
guest mode unless `dry_run` is true.

The browser worker uses the account stored in a Modal secret. The agent must never open
Target itself. Poll the returned `run_id` about every five seconds:

```bash
curl -s "$TPS_API_URL/v1/browser-runs/<run_id>" \
  -H "Authorization: Bearer $TPS_API_KEY"
```

- `needs_human` with reason `sign_in_required`: immediately send the user the returned
  `live_view_url` so they can sign in there, then keep polling every five seconds until
  the run is terminal.
- `needs_human` with reason `captcha`: immediately send the user the returned
  `live_view_url` and ask them to solve the challenge there, then keep polling every five
  seconds until the run is terminal. Never interact with, solve, skip, or automate a
  CAPTCHA, "verify you're human", or "Press & hold" challenge.
- `needs_human` with reason `sign_in_code`: ask the user for the one-time code and submit
  it with `POST /v1/browser-runs/<run_id>/code` using `$TPS_API_KEY`.
  ```bash
  curl -s -X POST "$TPS_API_URL/v1/browser-runs/<run_id>/code" \
    -H "Authorization: Bearer $TPS_API_KEY" -H "Content-Type: application/json" \
    -d '{"code":"<user-provided-code>"}'
  ```
- If Shipping is unavailable or the order is below Target's $35 shipping minimum, stop.
  Do not switch items or add products to meet the minimum. The worker uses only the saved
  address and card; it never fills address/payment forms or accepts protection plans,
  subscriptions, RedCard, or Circle 360.
- `awaiting_approval`: show the user the items and displayed total, then ask **"Place order
  for $X?"** For a dry run, prefix the question with **"DRY RUN:"**. Only after an explicit
  yes on a non-dry-run may you call `POST /v1/browser-runs/<run_id>/place` with
  `$TPS_ADMIN_KEY` and the exact `totals.total` from the run:
  ```bash
  curl -s -X POST "$TPS_API_URL/v1/browser-runs/<run_id>/place" \
    -H "Authorization: Bearer $TPS_ADMIN_KEY" -H "Content-Type: application/json" \
    -d '{"expected_total": 43.44}'
  ```
  Never call `/place` for a dry run, even after a yes. A dry run restores the cart and
  normally ends directly as `dry_run_complete`; report that no order was placed, the
  subtotal/shipping/tax/total, the final-total check result and how the total compares with
  the checkout estimate.
- If the user declines or asks to stop, call
  `POST /v1/browser-runs/<run_id>/cancel` with `$TPS_API_KEY`:
  ```bash
  curl -s -X POST "$TPS_API_URL/v1/browser-runs/<run_id>/cancel" \
    -H "Authorization: Bearer $TPS_API_KEY"
  ```
  On `placed`, report the returned `order_id` and `charged_total`. Never claim an order was
  placed unless the run reaches `placed`.

## 5. Report the cost of the task

End each shopping reply with one line: the number of API calls you made and the total
time from first search to the last response, e.g. `3 API calls, 1.4 s`. This is the
comparison point against browser agents.
