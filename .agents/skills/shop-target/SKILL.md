---
name: shop-target
description: Find and buy Target products for a user through this repo's search and guarded checkout API, never by browsing target.com.
---

# Shop Target through the product API

Use this when someone asks you to find, compare or buy a product. You shop only through
this repo's API. Never open, fetch or scrape target.com or redsky.target.com, and never run
crawl or enrichment scripts.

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

After confirming, a `handoff` result has `continue_urls`. Give the user those links and
say the purchase isn't complete until they finish it on target.com. Never claim an order
was placed unless the status is `placed`.

## 4. Report the cost of the task

End each shopping reply with one line: the number of API calls you made and the total
time from first search to the last response, e.g. `3 API calls, 1.4 s`. This is the
comparison point against browser agents.
