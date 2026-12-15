# Target Product Search

A local-first search API around the delivered product snapshots. Target crawler and Redsky enrichment code are intentionally not part of this project: the service only reads files provided to `incoming/` or passed to the local development command.

## Architecture

```text
Target-delivered JSON / JSONL / Parquet
                |
                v
        /data/incoming/
                |
       tps.refresh.run_refresh
                |
                +--> /data/catalog/shard_pNN.parquet + manifest.json
                |           |
                |           +--> Tantivy BM25 index
                |           +--> BGE embeddings --> USearch HNSW
                |
                v
      legacy API + authenticated /v1 API
                |
         MCP stdio tools
                |
 guarded checkout --> human handoff (or Rye intent/quote)
```

The `tps` package contains plain Python logic and can be imported without Modal. `index.py`, `serve.py`, and `refresh.py` are Modal wrappers.

## Delivered-file refresh contract

Place `.json` files containing a list of records, `.jsonl` files containing one record per line, or `.parquet` files in `/data/incoming/`. Records are normalized against the existing product fields; `tcin`, `title`, and `url` are required. No Target or Redsky request is made to fill in missing data.

Refresh partitions records into 64 stable `shard_pNN.parquet` files. A later `observed_at` wins for duplicate TCINs; when timestamps cannot be compared, files are applied in modification-time and filename order. Each changed partition is atomically replaced. Text-hash changes invalidate only that partition's embedding files; offer-only changes keep embeddings. Successfully parsed deliveries move to `incoming/processed/<UTC timestamp>/`; invalid rows are counted and whole-file parse failures remain in `incoming/` for inspection.

The catalog manifest records each partition's row count and combined text/offer hashes. `refresh/last.json` and `refresh/history.jsonl` contain the most recent and append-only refresh reports.

## Local development

```bash
python3.11 -m venv .venv
. .venv/bin/activate
pip install -e ".[dev]"
pytest -q

python -m tps.dev \
  --data sample_100_target_1p.json \
  --data sample_100.json \
  --port 8000
```

The local server builds a temporary BM25 index and uses the handoff checkout provider. When `API_KEYS` is unset, it permits unauthenticated `/v1` requests only for local development (`ALLOW_NO_AUTH=1`). Existing routes remain available at `/health`, `/stats`, `/search`, and `/product/{tcin}`. New authenticated routes are under `/v1`.

## Configuration

| Variable | Purpose |
| --- | --- |
| `API_KEYS` | Comma-separated Bearer keys for `/v1` agent requests. |
| `ADMIN_KEY` | Bearer key required for listing, approving, and denying spend approvals. |
| `ALLOW_NO_AUTH` | Set to `1` only for trusted local development when `API_KEYS` is unset; otherwise `/v1` returns 503 if keys are missing. |
| `TPS_STATE_DIR` | Directory for `checkouts.db`; defaults to `<data>/state` on Modal. |
| `SPEND_APPROVAL_ABOVE` | USD subtotal requiring administrator approval; default `50`. |
| `SPEND_MAX_PER_ORDER` | Maximum USD subtotal per checkout; default `200`. |
| `SPEND_MAX_PER_DAY` | Maximum USD subtotal across confirmed checkouts in the last 24 hours; default `500`. |
| `FINAL_TOTAL_TOLERANCE_PCT` | Allowed percentage increase from the estimated subtotal before browser completion is blocked; default `0.15`. |
| `FINAL_TOTAL_TOLERANCE_ABS` | Additional USD tolerance for browser checkout totals; default `10.00`. |
| `REFRESH_HOURS` | Modal refresh schedule interval in hours; default `1`. |
| `RYE_API_KEY` | Enables Rye checkout-intent/quote requests when a checkout has buyer and shipping details. |
| `RYE_BASE_URL` | Rye API base URL; defaults to the documented staging API URL. |
| `TPS_API_URL` | Base URL used by the MCP server and browser worker; default `http://127.0.0.1:8000`. |
| `TPS_API_KEY` | Agent Bearer key used by the MCP server and browser worker. |
| `TPS_SEARCH_URL` | Optional base URL used by MCP `search_products` and `get_product` instead of `TPS_API_URL`. |
| `TPS_SEARCH_KEY` | Optional Bearer key for `TPS_SEARCH_URL`; checkout and browser-run tools continue using `TPS_API_KEY`. |
| `TPS_ADMIN_KEY` | Administrator Bearer key used by the human-approved browser `/place` request. |

The Modal serve app reads `API_KEYS` and `ADMIN_KEY` from the `target-search-keys` Modal secret.

## Modal operations

Create the volume `target-poc-data` and the `target-search-keys` secret before deployment. Upload only delivered files; the upload entrypoint immediately runs the refresh and index rebuild if the catalog changed.

```bash
modal run refresh.py --upload sample_100_target_1p.json,sample_100.json
modal deploy serve.py
modal deploy refresh.py
```

`refresh.py` also runs on its `REFRESH_HOURS` schedule. Embeddings are generated only for text-changed partitions, and the vector index is rebuilt after the BM25 index.

## Browser sandboxes

The serve API starts one Modal browser function per checkout run. The worker drives ordinary headful Chromium under Xvfb, streams a per-run noVNC view, and persists the signed-in browser profile separately from the catalog. On first use or after a Target session expires, the run pauses for a human to sign in through the live view; credentials are never auto-submitted. CAPTCHA and one-time-code steps also pause for a human. The worker saves existing cart items for later, adds only the requested items, checks Target's displayed total through the final-total API gate, and waits for an administrator's explicit `/place` command. It never fills address or payment forms or clicks Place your order during a dry run.

Create these Modal resources before deployment:

- Secret `target-account` with `TARGET_EMAIL` and `TARGET_PASSWORD`; these values are used only to redact diagnostics and are never auto-submitted.
- Secret `tps-browser-config` with `TPS_API_URL` and `TPS_API_KEY`.
- Secret `tps-shopper-keys` with `API_KEYS` and `ADMIN_KEY` for the deployed API.
- Volume `tps-shopper-data` for the catalog and index, separate from the existing `target-poc-data`.
- Volume `tps-browser-profiles` for the persistent `/profiles/default` Chromium profile.
- Modal Dict `tps-browser-runs` is created on demand for run state and commands.

`TPS_VOLUME` selects the catalog volume (default `target-poc-data`); `TPS_APP_NAME` selects the serve app (default `target-product-search`); `TPS_INDEX_APP` selects the index app (default `target-product-search`); `TPS_REFRESH_APP` selects the refresh app (default `target-product-refresh`); `TPS_KEYS_SECRET` selects the serve key secret (default `target-search-keys`); and `TPS_BROWSER_APP` selects the browser app (default `tps-browser`). Resolved Modal names are baked into the images so container imports reference the same resources as deployment.

For an isolated shopper deployment, set the names before building/deploying:

```bash
export TPS_VOLUME=tps-shopper-data TPS_APP_NAME=tps-shopper-api TPS_REFRESH_APP=tps-shopper-refresh TPS_INDEX_APP=tps-shopper-index TPS_KEYS_SECRET=tps-shopper-keys
modal run refresh.py --upload sample_100_target_1p.json sample_100.json
modal deploy serve.py && modal deploy browser_worker.py
```

## MCP client

Run `mcp_server.py` as a stdio process after starting the API. Example MCP configuration:

```json
{
  "mcpServers": {
    "target-product-search": {
      "command": "python",
      "args": ["/path/to/target-product-search/mcp_server.py"],
      "env": {
        "TPS_API_URL": "http://127.0.0.1:8000",
        "TPS_API_KEY": "your-agent-api-key",
        "TPS_SEARCH_URL": "https://your-search-index",
        "TPS_SEARCH_KEY": "your-search-index-key"
      }
    }
  }
}
```

`TPS_SEARCH_URL` and `TPS_SEARCH_KEY` are optional. When configured, only MCP search and
product lookup tools use them; checkout and browser-run tools continue using
`TPS_API_URL` and `TPS_API_KEY`. Omit `TPS_SEARCH_KEY` when the search index does not
require authentication.

The MCP tools search products, retrieve a product, create/get/confirm/cancel checkouts, and start/get/cancel browser runs or submit a sign-in code. There is no approval or Place order tool.

## Checkout safety and known gaps

Checkout requests use USD price guardrails and SQLite idempotency keys. The default provider returns product URLs for a human to finish checkout. The optional Rye adapter creates checkout intents and reads available quotes only; it does not submit a payment-bearing confirmation or claim that an order was purchased. Tests use a fake HTTP transport and never call Rye.

### Browser completion

After the browser agent reaches Target's checkout page, it records the displayed total with `POST /v1/checkouts/{id}/final-total`. The API keeps the checkout in `handoff` only when that total is within the configured percentage and absolute tolerance and both spend caps pass. The browser agent must still ask the human before clicking Place order. After the human-authorized order is placed, it records the order number and total with `POST /v1/checkouts/{id}/complete`; the checkout then becomes `placed`. Both routes accept an optional `Idempotency-Key`.

The delivered samples contain no stock field, so availability remains unknown. The benchmark/efficiency report is not built yet. Rye availability and quote prices depend on its API and the supplied buyer/shipping details.
