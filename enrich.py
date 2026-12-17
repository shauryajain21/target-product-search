"""
Batch-enrich crawled Target Parquet shards with live Redsky prices (28 TCINs per HTTP request).
Writes enriched Parquet shards to /data/parquet_enriched/ on Modal Volume `target-poc-data`.

Usage:
  modal run enrich.py
"""

from __future__ import annotations

import asyncio
import random
import re
import time
from pathlib import Path
from typing import Any

import modal

APP_NAME = "target-enricher-pool"
VOLUME_NAME = "target-poc-data"
DATA_DIR = Path("/data")
REDSKY_KEY = "9f36aeafbe60771e321a7cc95a78140772ab3e96"
PRICE_RE = re.compile(r"\$([0-9,]+\.[0-9]{2})")
BAD_BANNER_IMG = "https://target.scene7.com/is/image/Target/GUEST_a453b2d0-2860-48ad-9958-f2624e901957"


def _has_real_images(table) -> bool:
    if "image_url" not in table.column_names or table.num_rows == 0:
        return False
    vals = table["image_url"].to_pylist()
    real = sum(1 for v in vals if v and v != BAD_BANNER_IMG)
    return (real / len(vals)) >= 0.80

image = modal.Image.debian_slim(python_version="3.11").pip_install(
    "httpx[http2]>=0.27",
    "pyarrow>=17.0",
    "orjson>=3.10",
)

app = modal.App(APP_NAME, image=image)
vol = modal.Volume.from_name(VOLUME_NAME, create_if_missing=True)


def _parse_price(pobj: dict[str, Any] | None) -> dict[str, Any]:
    if not pobj:
        return {
            "price": None,
            "price_max": None,
            "reg_price": None,
            "price_display": "",
            "on_sale": False,
        }
    disp = pobj.get("formatted_current_price") or ""
    comp = pobj.get("formatted_comparison_price") or ""
    ptype = pobj.get("formatted_current_price_type") or ""
    nums = [float(x.replace(",", "")) for x in PRICE_RE.findall(disp)]
    comp_nums = [float(x.replace(",", "")) for x in PRICE_RE.findall(comp)]
    cur = pobj.get("current_retail")
    reg = pobj.get("reg_retail")
    p_min = float(cur) if cur is not None else (nums[0] if nums else None)
    p_max = float(cur) if cur is not None else (nums[-1] if nums else p_min)
    reg_p = float(reg) if reg is not None else (comp_nums[0] if comp_nums else p_min)
    on_sale = (ptype == "sale") or (
        reg_p is not None and p_min is not None and p_min < reg_p
    )
    return {
        "price": p_min,
        "price_max": p_max,
        "reg_price": reg_p,
        "price_display": disp,
        "on_sale": bool(on_sale),
    }


@app.function(
    image=image,
    volumes={str(DATA_DIR): vol},
    cpu=0.25,
    memory=768,
    timeout=180,
    max_containers=100,
    single_use_containers=True,
    retries=modal.Retries(max_retries=1, initial_delay=1.0),
)
def enrich_shard(
    shard_stem: str,
    input_subdir: str = "parquet",
    output_subdir: str = "parquet_enriched",
    concurrency: int = 4,
    resume: bool = True,
) -> dict[str, Any]:
    import httpx
    import orjson
    import pyarrow as pa
    import pyarrow.parquet as pq

    vol.reload()
    src = DATA_DIR / input_subdir / f"{shard_stem}.parquet"
    out_dir = DATA_DIR / output_subdir
    out_dir.mkdir(parents=True, exist_ok=True)
    dst = out_dir / f"{shard_stem}.parquet"

    if not src.exists():
        return {"shard": shard_stem, "count": 0, "priced": 0, "skipped": True}

    if resume and dst.exists():
        tbl = pq.read_table(dst, columns=["price", "image_url"])
        n = tbl.num_rows
        non_null = n - tbl["price"].null_count
        if n > 0 and non_null / n >= 0.85 and _has_real_images(tbl):
            return {"shard": shard_stem, "count": n, "priced": non_null, "skipped": True}

    t0 = time.monotonic()
    rows = pq.read_table(src).to_pylist()
    tcins = [str(r["tcin"]) for r in rows if r.get("tcin")]

    batches = [tcins[i : i + 28] for i in range(0, len(tcins), 28)]
    by_tcin: dict[str, dict[str, Any]] = {}
    status_counts: dict[str, int] = {}

    async def _run() -> bool:
        sem = asyncio.Semaphore(concurrency)
        headers = {
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Accept": "application/json",
            "Origin": "https://www.target.com",
            "Referer": "https://www.target.com/",
        }
        async with httpx.AsyncClient(
            headers=headers, timeout=12.0, http2=False, follow_redirects=True
        ) as client:
            # Preflight 1 batch: if blocked (e.g. HTTP 435), return cleanly so single-use pool rotates VM/IP
            probe_url = (
                f"https://redsky.target.com/redsky_aggregations/v1/web_registry/get_items_by_tcin_v1"
                f"?key={REDSKY_KEY}&tcins={','.join(batches[0])}&pricing_store_id=3991&store_id=3991&zip=10001&channel=WEB"
            )
            pr = await client.get(probe_url)
            if pr.status_code not in (200, 206):
                return False
            data0 = orjson.loads(pr.content)
            for ps in data0.get("data", {}).get("product_summaries", []):
                by_tcin[str(ps.get("tcin"))] = ps
            status_counts[str(pr.status_code)] = 1

            async def _fetch_batch(b: list[str]) -> None:
                url = (
                    f"https://redsky.target.com/redsky_aggregations/v1/web_registry/get_items_by_tcin_v1"
                    f"?key={REDSKY_KEY}&tcins={','.join(b)}&pricing_store_id=3991&store_id=3991&zip=10001&channel=WEB"
                )
                async with sem:
                    last = "err"
                    for attempt in range(3):
                        try:
                            resp = await client.get(url)
                            last = str(resp.status_code)
                            if resp.status_code in (200, 206):
                                data = orjson.loads(resp.content)
                                for ps in data.get("data", {}).get("product_summaries", []):
                                    by_tcin[str(ps.get("tcin"))] = ps
                                status_counts[last] = status_counts.get(last, 0) + 1
                                return
                            await asyncio.sleep(1.0 * (attempt + 1))
                        except Exception as e:
                            last = type(e).__name__
                            await asyncio.sleep(1.0 * (attempt + 1))
                    status_counts[last] = status_counts.get(last, 0) + 1

            await asyncio.gather(*[_fetch_batch(b) for b in batches[1:]])
            return True

    ok = asyncio.run(_run())
    if not ok:
        return {"shard": shard_stem, "count": len(rows), "priced": 0, "blocked": True, "skipped": False}

    priced = 0
    imaged = 0
    for r in rows:
        ps = by_tcin.get(str(r["tcin"]))
        pinfo = _parse_price(ps.get("price") if ps else None)
        r["price"] = pinfo["price"]
        r["price_max"] = pinfo["price_max"]
        r["reg_price"] = pinfo["reg_price"]
        r["price_display"] = pinfo["price_display"]
        r["on_sale"] = pinfo["on_sale"]
        if pinfo["price"] is not None:
            priced += 1
        real_img = ""
        if ps:
            enr = (ps.get("item") or {}).get("enrichment") or {}
            real_img = (
                (enr.get("images") or {}).get("primary_image_url")
                or ((enr.get("image_info") or {}).get("primary_image") or {}).get("url")
                or ""
            )
            rr = (ps.get("ratings_and_reviews") or {}).get("statistics") or {}
            if r.get("rating_avg") is None and (rr.get("rating") or {}).get("average") is not None:
                r["rating_avg"] = float(rr["rating"]["average"])
            if not r.get("review_count") and rr.get("review_count"):
                r["review_count"] = int(rr["review_count"])
        if real_img:
            r["image_url"] = real_img
            imaged += 1
        elif r.get("image_url") == BAD_BANNER_IMG:
            r["image_url"] = ""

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
            ("price_max", pa.float32()),
            ("reg_price", pa.float32()),
            ("price_display", pa.string()),
            ("on_sale", pa.bool_()),
            ("image_url", pa.string()),
        ]
    )
    table = pa.Table.from_pylist(rows, schema=schema)
    tmp = dst.with_suffix(".parquet.tmp")
    pq.write_table(table, tmp, compression="zstd")
    tmp.replace(dst)
    for _ in range(5):
        try:
            vol.commit()
            break
        except Exception:
            time.sleep(1.0 + random.random() * 2.0)

    dt = time.monotonic() - t0
    print(f"[enrich {shard_stem}] {priced:,}/{len(rows):,} priced, {imaged:,} real imgs in {dt:.1f}s statuses={status_counts}")
    return {"shard": shard_stem, "count": len(rows), "priced": priced, "imaged": imaged, "elapsed_s": round(dt, 1), "skipped": False}


@app.function(image=image, volumes={str(DATA_DIR): vol}, cpu=1.0, memory=1024, timeout=600)
def list_pending_stems(input_subdir: str = "parquet", output_subdir: str = "parquet_enriched") -> tuple[list[str], int]:
    import pyarrow.parquet as pq

    vol.reload()
    src_stems = sorted(p.stem for p in (DATA_DIR / input_subdir).glob("shard_*.parquet"))
    out_dir = DATA_DIR / output_subdir
    pending = []
    done = 0
    for st in src_stems:
        dst = out_dir / f"{st}.parquet"
        if dst.exists():
            tbl = pq.read_table(dst, columns=["price", "image_url"])
            n = tbl.num_rows
            if n > 0 and (n - tbl["price"].null_count) / n >= 0.85 and _has_real_images(tbl):
                done += 1
                continue
        pending.append(st)
    return pending, done


@app.function(image=image, volumes={str(DATA_DIR): vol}, cpu=0.5, memory=1024, timeout=7200)
def orchestrate_enrich(
    input_subdir: str = "parquet",
    output_subdir: str = "parquet_enriched",
    concurrency: int = 4,
    max_in_flight: int = 100,
) -> dict[str, Any]:
    from collections import deque

    pending_list, already_done = list_pending_stems.remote(input_subdir, output_subdir)
    pending = deque(pending_list)
    print(
        f"Cloud Redsky price+image pool: {already_done} already done, {len(pending)} remaining "
        f"(max_in_flight={max_in_flight})",
        flush=True,
    )

    t0 = time.monotonic()
    in_flight: dict[Any, str] = {}
    completed = 0
    priced_total = 0
    imaged_total = 0
    rows_total = 0
    rotated = 0
    last_log = 0.0

    while pending or in_flight:
        while pending and len(in_flight) < max_in_flight:
            st = pending.popleft()
            call = enrich_shard.spawn(st, input_subdir, output_subdir, concurrency, True)
            in_flight[call] = st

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
            st = in_flight.pop(call)
            if err is not None or not isinstance(res, dict) or res.get("blocked"):
                rotated += 1
                pending.append(st)
            elif res.get("count", 0) > 0 and res.get("priced", 0) / res["count"] < 0.85:
                rotated += 1
                pending.append(st)
            else:
                completed += 1
                priced_total += res.get("priced", 0)
                imaged_total += res.get("imaged", 0)
                rows_total += res.get("count", 0)

        now = time.monotonic()
        if now - last_log >= 20.0 or not (pending or in_flight):
            print(
                f"[enrich {(now-t0)/60:.1f}m] done={already_done+completed}/{already_done+completed+len(pending)+len(in_flight)} "
                f"(+{completed}, priced={priced_total:,}, imgs={imaged_total:,}/{rows_total:,}) "
                f"in_flight={len(in_flight)} rotated_ips={rotated}",
                flush=True,
            )
            last_log = now

        if not finished:
            time.sleep(1.5)

    summary = {
        "total_done": already_done + completed,
        "added_shards": completed,
        "priced": priced_total,
        "imaged": imaged_total,
        "rows": rows_total,
        "elapsed_min": round((time.monotonic() - t0) / 60, 1),
    }
    print(f"Enrichment complete: {summary}", flush=True)
    return summary


@app.local_entrypoint()
def main(
    input_subdir: str = "parquet",
    output_subdir: str = "parquet_enriched",
    concurrency: int = 4,
    max_in_flight: int = 100,
):
    print(orchestrate_enrich.remote(input_subdir, output_subdir, concurrency, max_in_flight))
