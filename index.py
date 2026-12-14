"""
Build the product search index (Tantivy BM25 + optional GPU embeddings + USearch HNSW)
on Modal Volume `target-poc-data` from crawled Parquet shards.

Usage:
  # 1. Build BM25 + structured attribute index (fast, ~3 min for 2.6M products)
  modal run index.py --bm25

  # 2. Generate 384d embeddings across 10x L4 GPUs (~6 min for 2.6M products)
  modal run index.py --embed

  # 3. Build USearch HNSW vector index from embeddings (~3 min)
  modal run index.py --vector-index

  # Or run everything end-to-end:
  modal run index.py --all
"""

from __future__ import annotations

import json
import shutil
import time
from pathlib import Path
from typing import Any

import modal

APP_NAME = "target-product-search"
VOLUME_NAME = "target-poc-data"
DATA_DIR = Path("/data")
MODEL_NAME = "BAAI/bge-small-en-v1.5"
EMBED_DIM = 384

cpu_image = (
    modal.Image.debian_slim(python_version="3.11")
    .pip_install(
        "pyarrow>=17.0",
        "tantivy>=0.22",
        "usearch>=2.16",
        "numpy>=1.26",
        "orjson>=3.10",
    )
)

gpu_image = (
    modal.Image.debian_slim(python_version="3.11")
    .pip_install(
        "torch>=2.4",
        "transformers>=4.45",
        "pyarrow>=17.0",
        "numpy>=1.26",
    )
)

app = modal.App(APP_NAME)
vol = modal.Volume.from_name(VOLUME_NAME, create_if_missing=True)


def _product_embed_text(row: dict[str, Any]) -> str:
    parts = []
    if row.get("brand"):
        parts.append(row["brand"])
    if row.get("title"):
        parts.append(row["title"])
    cats = row.get("categories") or []
    if cats:
        parts.append(" > ".join(cats))
    hl = row.get("highlights") or []
    if hl:
        parts.append(" ".join(hl[:3]))
    elif row.get("description"):
        parts.append(row["description"][:300])
    return " | ".join(parts)[:1000]


@app.function(
    image=cpu_image,
    volumes={str(DATA_DIR): vol},
    cpu=8.0,
    memory=32768,
    timeout=3600,
)
def build_bm25_index(input_subdir: str = "parquet") -> dict[str, Any]:
    """Build Tantivy BM25 + fast-field filter index across all crawled Parquet shards."""
    import pyarrow.parquet as pq
    import tantivy

    vol.reload()
    t0 = time.monotonic()
    pq_dir = DATA_DIR / input_subdir
    files = sorted(pq_dir.glob("shard_*.parquet"))
    if not files:
        raise RuntimeError(f"No parquet files found in {pq_dir}")

    idx_dir = DATA_DIR / "index" / "tantivy"
    tmp_dir = Path("/tmp/tantivy_build")
    if tmp_dir.exists():
        shutil.rmtree(tmp_dir)
    tmp_dir.mkdir(parents=True, exist_ok=True)

    # Build schema optimized for product search
    sb = tantivy.SchemaBuilder()
    sb.add_unsigned_field("doc_id", stored=True, fast=True, indexed=True)
    sb.add_text_field("tcin", stored=True, tokenizer_name="raw", fast=True)
    sb.add_text_field("url", stored=True, tokenizer_name="raw")
    sb.add_text_field("image_url", stored=True, tokenizer_name="raw")
    sb.add_text_field("title", stored=True, tokenizer_name="en_stem")
    sb.add_text_field("brand", stored=True, tokenizer_name="en_stem")
    sb.add_text_field("brand_exact", stored=False, tokenizer_name="raw", fast=True)
    sb.add_text_field("department", stored=True, tokenizer_name="en_stem")
    sb.add_text_field("department_exact", stored=False, tokenizer_name="raw", fast=True)
    sb.add_text_field("product_type", stored=True, tokenizer_name="raw", fast=True)
    sb.add_text_field("item_type", stored=True, tokenizer_name="en_stem")
    sb.add_text_field("categories", stored=True, tokenizer_name="en_stem")
    sb.add_text_field("category_leaf", stored=True, tokenizer_name="raw", fast=True)
    sb.add_text_field("seller", stored=True, tokenizer_name="raw", fast=True)
    sb.add_text_field("upc", stored=True, tokenizer_name="raw")
    sb.add_text_field("highlights", stored=True, tokenizer_name="en_stem")
    sb.add_text_field("specs", stored=False, tokenizer_name="en_stem")
    sb.add_text_field("description", stored=False, tokenizer_name="en_stem")
    sb.add_float_field("rating_avg", stored=True, fast=True, indexed=True)
    sb.add_unsigned_field("rating_count", stored=True, fast=True, indexed=True)
    sb.add_unsigned_field("review_count", stored=True, fast=True, indexed=True)
    sb.add_float_field("price", stored=True, fast=True, indexed=True)
    sb.add_float_field("price_max", stored=True, fast=True, indexed=True)
    sb.add_float_field("reg_price", stored=True, fast=True, indexed=True)
    sb.add_text_field("price_display", stored=True, tokenizer_name="raw")
    sb.add_unsigned_field("on_sale", stored=True, fast=True, indexed=True)
    schema = sb.build()

    index = tantivy.Index(schema, path=str(tmp_dir))
    writer = index.writer(heap_size=2_000_000_000, num_threads=8)

    seen_tcins: set[str] = set()
    doc_id = 0
    brand_counts: dict[str, int] = {}
    dept_counts: dict[str, int] = {}
    cat_counts: dict[str, int] = {}

    # Also write a compact doc_id -> tcin mapping aligned for vector search
    doc_id_map: list[str] = []

    for fi, f in enumerate(files):
        table = pq.read_table(f)
        cols = table.to_pydict()
        n = table.num_rows
        for i in range(n):
            tcin = cols["tcin"][i] or ""
            if not tcin or tcin in seen_tcins:
                continue
            seen_tcins.add(tcin)

            brand = cols["brand"][i] or ""
            dept = cols["department"][i] or ""
            cats = cols["categories"][i] or []
            cat_leaf = cols["category_leaf"][i] or ""
            hl = cols["highlights"][i] or []
            specs = cols["specs"][i] or []
            rating_avg = cols["rating_avg"][i]
            rating_count = cols["rating_count"][i] or 0
            review_count = cols["review_count"][i] or 0

            if brand:
                brand_counts[brand] = brand_counts.get(brand, 0) + 1
            if dept:
                dept_counts[dept] = dept_counts.get(dept, 0) + 1
            if cat_leaf:
                cat_counts[cat_leaf] = cat_counts.get(cat_leaf, 0) + 1

            doc = tantivy.Document(
                doc_id=doc_id,
                tcin=tcin,
                url=cols["url"][i] or "",
                image_url=cols["image_url"][i] or "",
                title=cols["title"][i] or "",
                brand=brand,
                brand_exact=brand.lower(),
                department=dept,
                department_exact=dept.lower(),
                product_type=(cols["product_type"][i] or "").lower(),
                item_type=cols["item_type"][i] or "",
                categories=" > ".join(cats),
                category_leaf=cat_leaf.lower(),
                seller=(cols["seller"][i] or "Target").lower(),
                upc=cols["upc"][i] or "",
                highlights=" | ".join(hl[:6]),
                specs=" ".join(specs),
                description=cols["description"][i] or "",
                rating_avg=float(rating_avg) if rating_avg is not None else 0.0,
                rating_count=max(0, int(rating_count)),
                review_count=max(0, int(review_count)),
                price=float(cols["price"][i]) if cols.get("price") and cols["price"][i] is not None else -1.0,
                price_max=float(cols["price_max"][i]) if cols.get("price_max") and cols["price_max"][i] is not None else -1.0,
                reg_price=float(cols["reg_price"][i]) if cols.get("reg_price") and cols["reg_price"][i] is not None else -1.0,
                price_display=(cols["price_display"][i] or "") if cols.get("price_display") else "",
                on_sale=1 if (cols.get("on_sale") and cols["on_sale"][i]) else 0,
            )
            writer.add_document(doc)
            doc_id_map.append(tcin)
            doc_id += 1

        if (fi + 1) % 10 == 0 or fi == len(files) - 1:
            print(
                f"Indexed {fi+1}/{len(files)} shards -> {doc_id:,} unique products ({time.monotonic()-t0:.1f}s)",
                flush=True,
            )

    print("Committing & merging Tantivy index...", flush=True)
    writer.commit()
    writer.wait_merging_threads()

    # Copy built index to Modal Volume atomically
    idx_dir.parent.mkdir(parents=True, exist_ok=True)
    if idx_dir.exists():
        shutil.rmtree(idx_dir)
    shutil.copytree(tmp_dir, idx_dir)

    meta = {
        "total_docs": doc_id,
        "shards_indexed": len(files),
        "input_subdir": input_subdir,
        "top_brands": sorted(brand_counts.items(), key=lambda x: -x[1])[:100],
        "top_departments": sorted(dept_counts.items(), key=lambda x: -x[1])[:100],
        "top_categories": sorted(cat_counts.items(), key=lambda x: -x[1])[:100],
        "built_at": time.time(),
        "elapsed_s": round(time.monotonic() - t0, 1),
    }
    (DATA_DIR / "index" / "meta.json").write_text(json.dumps(meta, indent=2))
    (DATA_DIR / "index" / "doc_id_to_tcin.json").write_text(json.dumps(doc_id_map))
    vol.commit()

    print(f"BM25 index complete: {doc_id:,} docs in {time.monotonic()-t0:.1f}s")
    return meta


@app.function(
    image=gpu_image,
    volumes={str(DATA_DIR): vol},
    gpu="L4",
    cpu=4.0,
    memory=16384,
    timeout=1800,
    max_containers=10,
)
def embed_shard(shard_stem: str, input_subdir: str = "parquet", resume: bool = True) -> dict[str, Any]:
    """Compute normalized fp16 embeddings for one Parquet shard on an L4 GPU."""
    import numpy as np
    import pyarrow.parquet as pq
    import torch
    from transformers import AutoModel, AutoTokenizer

    vol.reload()
    src = DATA_DIR / input_subdir / f"{shard_stem}.parquet"
    if not src.exists():
        return {"shard": shard_stem, "count": 0, "skipped": True}

    emb_dir = DATA_DIR / "embeddings"
    emb_dir.mkdir(parents=True, exist_ok=True)
    out_vec = emb_dir / f"{shard_stem}.npy"
    out_ids = emb_dir / f"{shard_stem}_tcins.json"

    if resume and out_vec.exists() and out_ids.exists():
        tcins = json.loads(out_ids.read_text())
        return {"shard": shard_stem, "count": len(tcins), "skipped": True}

    t0 = time.monotonic()
    table = pq.read_table(src)
    rows = table.to_pylist()
    tcins = [r["tcin"] for r in rows]
    texts = [_product_embed_text(r) for r in rows]

    device = "cuda"
    tokenizer = AutoTokenizer.from_pretrained(MODEL_NAME)
    model = AutoModel.from_pretrained(MODEL_NAME, torch_dtype=torch.float16).to(device)
    model.eval()

    batch_size = 512
    vecs = np.empty((len(texts), EMBED_DIM), dtype=np.float16)

    with torch.inference_mode():
        for start in range(0, len(texts), batch_size):
            batch = texts[start : start + batch_size]
            enc = tokenizer(
                batch,
                padding=True,
                truncation=True,
                max_length=128,
                return_tensors="pt",
            ).to(device)
            out = model(**enc)
            # BGE uses CLS pooling + L2 normalization
            cls_emb = out.last_hidden_state[:, 0]
            cls_emb = torch.nn.functional.normalize(cls_emb, p=2, dim=1)
            vecs[start : start + len(batch)] = cls_emb.cpu().numpy().astype(np.float16)

    np.save(out_vec, vecs)
    out_ids.write_text(json.dumps(tcins))
    vol.commit()
    dt = time.monotonic() - t0
    print(f"[embed {shard_stem}] {len(texts):,} docs in {dt:.1f}s ({len(texts)/dt:.0f} docs/s)")
    return {"shard": shard_stem, "count": len(texts), "elapsed_s": round(dt, 1), "skipped": False}


@app.function(image=cpu_image, volumes={str(DATA_DIR): vol}, cpu=1.0, memory=512)
def list_parquet_stems(input_subdir: str = "parquet") -> list[str]:
    vol.reload()
    return sorted(p.stem for p in (DATA_DIR / input_subdir).glob("shard_*.parquet"))


@app.function(
    image=cpu_image,
    volumes={str(DATA_DIR): vol},
    cpu=16.0,
    memory=32768,
    timeout=3600,
)
def build_vector_index() -> dict[str, Any]:
    """Build USearch int8 cosine HNSW index aligned to Tantivy doc_ids."""
    import numpy as np
    from usearch.index import Index

    vol.reload()
    t0 = time.monotonic()
    doc_id_to_tcin: list[str] = json.loads(
        (DATA_DIR / "index" / "doc_id_to_tcin.json").read_text()
    )
    tcin_to_doc_id = {t: i for i, t in enumerate(doc_id_to_tcin)}

    emb_dir = DATA_DIR / "embeddings"
    vec_files = sorted(emb_dir.glob("shard_*.npy"))
    if not vec_files:
        raise RuntimeError("No embedding shards found. Run --embed first.")

    idx = Index(
        ndim=EMBED_DIM,
        metric="cos",
        dtype="i8",
        connectivity=16,
        expansion_add=64,
        expansion_search=64,
    )

    added = 0
    seen: set[int] = set()
    for fi, vf in enumerate(vec_files):
        id_file = vf.with_name(vf.stem + "_tcins.json")
        tcins = json.loads(id_file.read_text())
        vecs = np.load(vf)

        keys = []
        keep_idx = []
        for i, t in enumerate(tcins):
            did = tcin_to_doc_id.get(t)
            if did is not None and did not in seen:
                seen.add(did)
                keys.append(did)
                keep_idx.append(i)

        if keys:
            k_arr = np.array(keys, dtype=np.uint64)
            v_arr = vecs[keep_idx].astype(np.float32)
            idx.add(k_arr, v_arr, threads=16)
            added += len(keys)

        if (fi + 1) % 10 == 0 or fi == len(vec_files) - 1:
            print(
                f"Added {fi+1}/{len(vec_files)} emb shards -> {added:,} vectors ({time.monotonic()-t0:.1f}s)",
                flush=True,
            )

    out_path = DATA_DIR / "index" / "products.usearch"
    tmp_path = Path("/tmp/products.usearch")
    idx.save(str(tmp_path))
    shutil.copy2(tmp_path, out_path)
    vol.commit()

    dt = time.monotonic() - t0
    print(f"USearch vector index saved ({added:,} vectors, {out_path.stat().st_size/1e9:.2f} GB) in {dt:.1f}s")
    return {"vectors": added, "elapsed_s": round(dt, 1), "size_gb": round(out_path.stat().st_size / 1e9, 2)}


@app.local_entrypoint()
def main(
    bm25: bool = False,
    embed: bool = False,
    vector_index: bool = False,
    all: bool = False,
    input_subdir: str = "parquet",
):
    if all:
        bm25 = embed = vector_index = True

    if bm25:
        res = build_bm25_index.remote(input_subdir=input_subdir)
        print("BM25 summary:", {k: res[k] for k in ("total_docs", "shards_indexed", "elapsed_s")})

    if embed:
        stems = list_parquet_stems.remote(input_subdir=input_subdir)
        print(f"Embedding {len(stems)} parquet shards on 10x L4 GPUs...")
        res = list(embed_shard.starmap([(st, input_subdir, True) for st in stems]))
        tot = sum(r["count"] for r in res)
        print(f"Embedded {tot:,} products across {len(res)} shards")

    if vector_index:
        res = build_vector_index.remote()
        print("Vector index summary:", res)
