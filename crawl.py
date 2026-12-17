"""
Sandboxed Target.com PDP crawler running on Modal (standalone, zero external deps).

Usage:
  modal run crawl.py --full
"""

from __future__ import annotations

import asyncio
import html as html_lib
import json
import os
import random
import re
import time
from pathlib import Path
from typing import Any

import modal

APP_NAME = "target-crawler-pool"
VOLUME_NAME = "target-poc-data"
DATA_DIR = Path("/data")

image = (
    modal.Image.debian_slim(python_version="3.11")
    .pip_install(
        "httpx[http2]>=0.27",
        "pyarrow>=17.0",
        "orjson>=3.10",
    )
)

app = modal.App(APP_NAME, image=image)
vol = modal.Volume.from_name(VOLUME_NAME, create_if_missing=True)

USER_AGENTS = [
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 Safari/605.1.15",
]

NEXT_DATA_RE = re.compile(
    r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.DOTALL
)
TAG_RE = re.compile(r"<[^>]+>")
TCIN_RE = re.compile(r"/-/A-(\d+)")
SCENE7_RE = re.compile(
    r"https://target\.scene7\.com/is/image/Target/GUEST_[a-zA-Z0-9_-]+"
)
TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.DOTALL)
SELLER_RE = re.compile(r"Sold &amp; shipped by\s+([^<\"']+)", re.IGNORECASE)


def _clean_text(s: str | None) -> str:
    if not s:
        return ""
    s = html_lib.unescape(TAG_RE.sub(" ", s))
    return " ".join(s.split())


def _find_product_node(obj: Any) -> dict[str, Any] | None:
    if isinstance(obj, dict):
        if "tcin" in obj and isinstance(obj.get("item"), dict):
            return obj
        for v in obj.values():
            if isinstance(v, (dict, list)):
                res = _find_product_node(v)
                if res is not None:
                    return res
    elif isinstance(obj, list):
        for v in obj:
            if isinstance(v, (dict, list)):
                res = _find_product_node(v)
                if res is not None:
                    return res
    return None


def parse_pdp_html(url: str, body: str) -> dict[str, Any] | None:
    import orjson

    tcin_m = TCIN_RE.search(url)
    fallback_tcin = tcin_m.group(1) if tcin_m else ""

    m = NEXT_DATA_RE.search(body)
    if not m:
        return None

    try:
        nd = orjson.loads(m.group(1))
    except Exception:
        return None

    prod = _find_product_node(nd)
    if not prod:
        return None

    item = prod.get("item") or {}
    pd = item.get("product_description") or {}

    tcin = str(prod.get("tcin") or fallback_tcin)
    title = _clean_text(pd.get("title"))
    if not title:
        tm = TITLE_RE.search(body)
        if tm:
            title = _clean_text(tm.group(1)).removesuffix(": Target").strip()

    brand = _clean_text((item.get("primary_brand") or {}).get("name"))
    mc = item.get("merchandise_classification") or {}
    department = _clean_text(mc.get("department_name"))

    pc = item.get("product_classification") or {}
    product_type = _clean_text(pc.get("product_type_name"))
    item_type = _clean_text((pc.get("item_type") or {}).get("name"))
    upc = str(item.get("primary_barcode") or "")

    cat = prod.get("category") or {}
    breadcrumbs_raw = cat.get("breadcrumbs") or []
    categories = [
        _clean_text(b.get("name"))
        for b in breadcrumbs_raw
        if isinstance(b, dict)
        and b.get("name")
        and b.get("name").lower() != "target"
    ]
    category_leaf = _clean_text(cat.get("name")) or (
        categories[-1] if categories else ""
    )

    spec_bullets = [
        _clean_text(b)
        for b in (pd.get("bullet_descriptions") or [])
        if isinstance(b, str)
    ]
    soft_bullets = [
        _clean_text(b)
        for b in ((pd.get("soft_bullets") or {}).get("bullets") or [])
        if isinstance(b, str)
    ]
    description = _clean_text(pd.get("downstream_description"))

    rr = prod.get("ratings_and_reviews") or {}
    stats = rr.get("statistics") or {}
    rating_obj = stats.get("rating") or {}
    rating_avg = rating_obj.get("average")
    rating_count = rating_obj.get("count")
    review_count = stats.get("review_count")
    recommended_pct = stats.get("recommended_percentage")

    enrichment = item.get("enrichment") or {}
    images_obj = enrichment.get("images") or {}
    primary_image = images_obj.get("primary_image_url") or ""
    if not primary_image:
        prod_blob = orjson.dumps(prod).decode("utf-8", errors="ignore")
        sm = SCENE7_RE.search(prod_blob)
        if sm and "GUEST_a453b2d0-2860-48ad-9958-f2624e901957" not in sm.group(0):
            primary_image = sm.group(0)

    seller = ""
    vendors = item.get("product_vendors") or []
    if isinstance(vendors, list) and vendors and isinstance(vendors[0], dict):
        seller = _clean_text(vendors[0].get("vendor_name"))
    if not seller:
        sm = SELLER_RE.search(body)
        if sm:
            seller = _clean_text(sm.group(1))
    if not seller:
        seller = "Target"

    price_obj = prod.get("price") or {}
    price = price_obj.get("current_retail")
    if price is not None:
        try:
            price = float(price)
        except Exception:
            price = None

    return {
        "tcin": tcin,
        "url": url,
        "title": title,
        "brand": brand,
        "department": department,
        "product_type": product_type,
        "item_type": item_type,
        "category_leaf": category_leaf,
        "categories": categories,
        "upc": upc,
        "seller": seller,
        "highlights": soft_bullets,
        "specs": spec_bullets,
        "description": description,
        "rating_avg": float(rating_avg) if rating_avg is not None else None,
        "rating_count": int(rating_count) if rating_count is not None else 0,
        "review_count": int(review_count) if review_count is not None else 0,
        "recommended_pct": (
            int(recommended_pct) if recommended_pct is not None else None
        ),
        "price": price,
        "image_url": primary_image,
    }


def _write_parquet(rows: list[dict[str, Any]], path: Path) -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq

    schema = pa.schema(
        [
            ("tcin", pa.string()),
            ("url", pa.string()),
            ("title", pa.string()),
            ("brand", pa.string()),
            ("department", pa.string()),
            ("product_type", pa.string()),
            ("item_type", pa.string()),
            ("category_leaf", pa.string()),
            ("categories", pa.list_(pa.string())),
            ("upc", pa.string()),
            ("seller", pa.string()),
            ("highlights", pa.list_(pa.string())),
            ("specs", pa.list_(pa.string())),
            ("description", pa.string()),
            ("rating_avg", pa.float32()),
            ("rating_count", pa.int32()),
            ("review_count", pa.int32()),
            ("recommended_pct", pa.int32()),
            ("price", pa.float32()),
            ("image_url", pa.string()),
        ]
    )
    table = pa.Table.from_pylist(rows, schema=schema)
    tmp = path.with_suffix(".parquet.tmp")
    pq.write_table(table, tmp, compression="zstd")
    tmp.replace(path)


@app.function(
    volumes={str(DATA_DIR): vol},
    cpu=2.0,
    memory=2048,
    timeout=600,
)
def fetch_all_sitemaps(force: bool = False) -> dict[str, Any]:
    """Download Target's PDP sitemap index and all 115 sub-sitemaps onto the Modal Volume."""
    import httpx

    sm_dir = DATA_DIR / "sitemaps"
    sm_dir.mkdir(parents=True, exist_ok=True)
    meta_path = sm_dir / "index.json"

    if meta_path.exists() and not force:
        meta = json.loads(meta_path.read_text())
        if meta.get("total_urls", 0) > 2_000_000:
            print(
                f"Reusing cached sitemaps: {meta['num_shards']} shards, {meta['total_urls']:,} URLs"
            )
            return meta

    headers = {"User-Agent": USER_AGENTS[0], "Accept-Encoding": "gzip"}
    with httpx.Client(headers=headers, timeout=30.0, follow_redirects=True) as client:
        r = client.get("https://www.target.com/sitemap_pdp-index.xml.gz")
        r.raise_for_status()
        sub_urls = re.findall(r"<loc>(.*?)</loc>", r.text)

    async def _download_all(urls: list[str]) -> list[tuple[int, str, int]]:
        sem = asyncio.Semaphore(16)

        async def _one(i: int, u: str, client: httpx.AsyncClient) -> tuple[int, str, int]:
            out = sm_dir / f"shard_{i:03d}.txt"
            async with sem:
                for attempt in range(4):
                    try:
                        resp = await client.get(u)
                        resp.raise_for_status()
                        locs = re.findall(
                            r"<loc>(https://www\.target\.com/p/[^<]+)</loc>",
                            resp.text,
                        )
                        out.write_text("\n".join(locs))
                        return (i, u, len(locs))
                    except Exception:
                        if attempt == 3:
                            raise
                        await asyncio.sleep(1.5 * (attempt + 1))
            return (i, u, 0)

        async with httpx.AsyncClient(
            headers=headers, timeout=30.0, follow_redirects=True
        ) as client:
            return await asyncio.gather(
                *[_one(i, u, client) for i, u in enumerate(urls)]
            )

    results = asyncio.run(_download_all(sub_urls))
    total_urls = sum(c for _, _, c in results)
    meta = {
        "num_shards": len(results),
        "total_urls": total_urls,
        "shards": [{"shard": i, "sitemap_url": u, "count": c} for i, u, c in results],
    }
    meta_path.write_text(json.dumps(meta, indent=2))
    vol.commit()
    print(f"Saved {len(results)} sub-sitemaps with {total_urls:,} total PDP URLs")
    return meta


@app.function(
    volumes={str(DATA_DIR): vol},
    cpu=0.25,
    memory=768,
    timeout=3600,
    max_containers=220,
    single_use_containers=True,
    retries=modal.Retries(max_retries=1, initial_delay=2.0),
)
def crawl_subshard(
    shard_idx: int,
    part_idx: int,
    num_parts: int = 4,
    concurrency: int = 8,
    target_rps: float = 6.5,
    output_subdir: str = "parquet",
    resume: bool = True,
) -> dict[str, Any]:
    """Crawl one slice (~5.8k URLs) of a Target sub-sitemap with smooth AIMD pacing."""
    import httpx

    vol.reload()
    sm_file = DATA_DIR / "sitemaps" / f"shard_{shard_idx:03d}.txt"
    all_urls = [u.strip() for u in sm_file.read_text().splitlines() if u.strip()]
    chunk_len = (len(all_urls) + num_parts - 1) // num_parts
    urls = all_urls[part_idx * chunk_len : (part_idx + 1) * chunk_len]

    label = f"shard_{shard_idx:03d}_p{part_idx}"
    out_dir = DATA_DIR / output_subdir
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{label}.parquet"

    if resume and out_path.exists():
        import pyarrow.parquet as pq

        n = pq.read_metadata(out_path).num_rows
        if n > len(urls) * 0.7:
            return {
                "label": label,
                "skipped": True,
                "total": len(urls),
                "parsed": n,
                "status_counts": {},
                "elapsed_s": 0.0,
            }

    proxy_url = os.environ.get("PROXY_URL") or None
    t0 = time.monotonic()

    async def _run() -> tuple[list[dict[str, Any]], dict[str, int]]:
        sem = asyncio.Semaphore(concurrency)
        status_counts: dict[str, int] = {}
        rows: list[dict[str, Any]] = []

        # Smooth AIMD token pacer
        current_rps = target_rps
        next_slot = time.monotonic()
        pace_lock = asyncio.Lock()
        cooldown_until = 0.0

        async def _acquire_slot() -> None:
            nonlocal next_slot
            while True:
                now = time.monotonic()
                if now < cooldown_until:
                    await asyncio.sleep(cooldown_until - now + random.random() * 0.3)
                    continue
                async with pace_lock:
                    now = time.monotonic()
                    interval = 1.0 / max(current_rps, 0.5)
                    if next_slot <= now:
                        next_slot = now + interval
                        return
                    wait = next_slot - now
                    next_slot += interval
                await asyncio.sleep(wait)
                return

        limits = httpx.Limits(
            max_connections=concurrency + 8,
            max_keepalive_connections=concurrency,
            keepalive_expiry=30.0,
        )
        headers = {
            "User-Agent": random.choice(USER_AGENTS),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Accept-Encoding": "gzip, deflate, br",
        }

        async with httpx.AsyncClient(
            headers=headers,
            limits=limits,
            timeout=httpx.Timeout(20.0, connect=10.0),
            follow_redirects=True,
            http2=True,
            proxy=proxy_url,
        ) as client:

            async def _fetch_one(url: str) -> None:
                nonlocal current_rps, cooldown_until
                async with sem:
                    last_code = "err"
                    for attempt in range(5):
                        await _acquire_slot()
                        try:
                            resp = await client.get(url)
                            code = str(resp.status_code)
                            last_code = code
                            if resp.status_code == 200:
                                parsed = parse_pdp_html(url, resp.text)
                                if parsed is not None:
                                    rows.append(parsed)
                                    status_counts["200"] = status_counts.get("200", 0) + 1
                                else:
                                    status_counts["200_no_data"] = (
                                        status_counts.get("200_no_data", 0) + 1
                                    )
                                if current_rps < target_rps:
                                    current_rps = min(target_rps, current_rps + 0.02)
                                return
                            if resp.status_code in (404, 410):
                                status_counts[code] = status_counts.get(code, 0) + 1
                                return
                            if resp.status_code in (429, 403):
                                status_counts["429_hits"] = status_counts.get("429_hits", 0) + 1
                                current_rps = max(1.5, current_rps * 0.5)
                                wait = min(25.0, 3.0 * (2**attempt))
                                cooldown_until = max(cooldown_until, time.monotonic() + wait)
                                await asyncio.sleep(wait + random.random() * 1.5)
                            else:
                                await asyncio.sleep(min(10.0, 1.0 * (2**attempt)))
                        except Exception as e:
                            last_code = type(e).__name__
                            await asyncio.sleep(min(10.0, 1.0 * (2**attempt)))
                    status_counts[last_code] = status_counts.get(last_code, 0) + 1

            # Clean 45-second IP check on first 100 URLs (~15s on clean 6.5 rps IP).
            # Because max_inputs=1, returning throttled=True cleanly discards this IP without crashing.
            probe_n = min(100, len(urls))
            try:
                await asyncio.wait_for(
                    asyncio.gather(*[_fetch_one(u) for u in urls[:probe_n]]),
                    timeout=45.0,
                )
            except asyncio.TimeoutError:
                print(f"[{label}] Slow IP (>45s for 100 URLs) -> will retry next wave", flush=True)
                return [], {"throttled": 1}

            if status_counts.get("429_hits", 0) >= 6:
                print(f"[{label}] Throttled IP (429_hits={status_counts.get('429_hits')}) -> will retry next wave", flush=True)
                return [], {"throttled": 1}

            batch_sz = 500
            for start in range(probe_n, len(urls), batch_sz):
                batch = urls[start : start + batch_sz]
                await asyncio.gather(*[_fetch_one(u) for u in batch])
                done = min(start + batch_sz, len(urls))
                dt = time.monotonic() - t0
                eff_rps = done / max(dt, 0.1)
                if done - probe_n <= 500 or done % 2000 < batch_sz or done == len(urls):
                    print(
                        f"[{label}] {done:,}/{len(urls):,} parsed={len(rows):,} "
                        f"eff_rps={eff_rps:.1f} cur_rps={current_rps:.1f} statuses={status_counts}",
                        flush=True,
                    )

        return rows, status_counts

    rows, status_counts = asyncio.run(_run())
    if status_counts.get("throttled"):
        return {
            "label": label,
            "skipped": False,
            "throttled": True,
            "total": len(urls),
            "parsed": 0,
            "status_counts": status_counts,
            "elapsed_s": round(time.monotonic() - t0, 1),
        }
    elapsed = time.monotonic() - t0
    if rows:
        _write_parquet(rows, out_path)
        for attempt in range(5):
            try:
                vol.commit()
                break
            except Exception:
                time.sleep(1.0 + random.random() * 2.0)

    return {
        "label": label,
        "skipped": False,
        "total": len(urls),
        "parsed": len(rows),
        "status_counts": status_counts,
        "elapsed_s": round(elapsed, 1),
    }


@app.function(volumes={str(DATA_DIR): vol}, cpu=1.0, memory=512)
def list_completed_labels(output_subdir: str = "parquet") -> list[str]:
    vol.reload()
    out_dir = DATA_DIR / output_subdir
    if not out_dir.exists():
        return []
    return sorted(p.stem for p in out_dir.glob("shard_*.parquet"))


@app.function(volumes={str(DATA_DIR): vol}, cpu=0.5, memory=1024, timeout=14400)
def orchestrate_crawl(
    num_parts: int = 4,
    concurrency: int = 8,
    target_rps: float = 6.5,
    start_shard: int = 0,
    end_shard: int = -1,
    resume: bool = True,
    max_in_flight: int = 200,
) -> dict[str, Any]:
    """Cloud-side coordinator so laptop sleep/Wi-Fi drops never interrupt the crawl."""
    from collections import deque

    meta = fetch_all_sitemaps.remote()
    num_shards = meta["num_shards"]
    hi = num_shards if end_shard < 0 else min(end_shard, num_shards)
    done_labels = set(list_completed_labels.remote("parquet")) if resume else set()

    pending = deque(
        (s, p)
        for s in range(start_shard, hi)
        for p in range(num_parts)
        if f"shard_{s:03d}_p{p}" not in done_labels
    )
    print(
        f"Cloud pool starting: {len(done_labels)} already done, {len(pending)} remaining "
        f"(max_in_flight={max_in_flight}, target_rps={target_rps})",
        flush=True,
    )

    t0 = time.monotonic()
    in_flight: dict[Any, tuple[int, int]] = {}
    completed = 0
    throttled_total = 0
    parsed_total = 0
    last_log = 0.0

    while pending or in_flight:
        while pending and len(in_flight) < max_in_flight:
            s, p = pending.popleft()
            call = crawl_subshard.spawn(s, p, num_parts, concurrency, target_rps, "parquet", resume)
            in_flight[call] = (s, p)

        finished = []
        for call in list(in_flight.keys()):
            try:
                res = call.get(timeout=0)
                finished.append((call, res, None))
            except TimeoutError:
                continue
            except Exception as e:
                finished.append((call, None, e))

        for call, res, err in finished:
            s, p = in_flight.pop(call)
            if err is not None or not isinstance(res, dict) or res.get("throttled"):
                throttled_total += 1
                pending.append((s, p))
            else:
                completed += 1
                parsed_total += res.get("parsed", 0)

        now = time.monotonic()
        if now - last_log >= 30.0 or not (pending or in_flight):
            print(
                f"[pool {(now-t0)/60:.1f}m] done={len(done_labels)+completed}/{len(done_labels)+completed+len(pending)+len(in_flight)} "
                f"(+{completed} this run, {parsed_total:,} products) in_flight={len(in_flight)} "
                f"pending={len(pending)} rotated_ips={throttled_total}",
                flush=True,
            )
            last_log = now

        if not finished:
            time.sleep(2.0)

    print(
        f"\n=== ALL SHARDS COMPLETE in {(time.monotonic()-t0)/60:.1f} min | "
        f"+{completed} shards, {parsed_total:,} products (total={len(done_labels)+completed}) ===",
        flush=True,
    )
    return {
        "total_shards": len(done_labels) + completed,
        "added_shards": completed,
        "parsed_products": parsed_total,
        "elapsed_min": round((time.monotonic() - t0) / 60, 1),
    }


@app.local_entrypoint()
def main(
    full: bool = True,
    num_parts: int = 4,
    concurrency: int = 8,
    target_rps: float = 6.5,
    start_shard: int = 0,
    end_shard: int = -1,
    resume: bool = True,
    max_in_flight: int = 200,
):
    res = orchestrate_crawl.remote(
        num_parts=num_parts,
        concurrency=concurrency,
        target_rps=target_rps,
        start_shard=start_shard,
        end_shard=end_shard,
        resume=resume,
        max_in_flight=max_in_flight,
    )
    print("Cloud orchestrator finished:", res)
