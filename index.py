"""Modal build and embedding jobs for the delivered product catalog."""

from __future__ import annotations

import json
import shutil
import time
from pathlib import Path
from typing import Any

import modal

from tps.catalog import load_records, normalize
from tps.catalog import product_embed_text as _product_embed_text
from tps.modal_names import modal_names

MODAL_NAMES = modal_names()
APP_NAME = MODAL_NAMES["TPS_INDEX_APP"]
VOLUME_NAME = MODAL_NAMES["TPS_VOLUME"]
DATA_DIR = Path("/data")
MODEL_NAME = "BAAI/bge-small-en-v1.5"
EMBED_DIM = 384

cpu_image = (
    modal.Image.debian_slim(python_version="3.11")
    .pip_install("pyarrow>=17.0", "tantivy>=0.22", "usearch>=2.16", "numpy>=1.26", "orjson>=3.10")
    .env(MODAL_NAMES)
    .add_local_python_source("tps", "index")
)
gpu_image = (
    modal.Image.debian_slim(python_version="3.11")
    .pip_install("torch>=2.4", "transformers>=4.45", "pyarrow>=17.0", "numpy>=1.26")
    .env(MODAL_NAMES)
    .add_local_python_source("tps")
)
app = modal.App(APP_NAME)
vol = modal.Volume.from_name(VOLUME_NAME, create_if_missing=True)


@app.function(image=cpu_image, volumes={str(DATA_DIR): vol}, cpu=8.0, memory=32768, timeout=3600)
def build_bm25_index(input_subdir: str = "parquet") -> dict[str, Any]:
    """Build the Tantivy and structured-attribute index from delivered Parquet shards."""
    from tps.build import build_tantivy

    vol.reload()
    directory = DATA_DIR / input_subdir
    files = sorted(directory.glob("shard_*.parquet"))
    if not files:
        raise RuntimeError(f"No parquet files found in {directory}")
    rows = (normalize(row) for path in files for row in load_records(path))
    meta = build_tantivy(rows, DATA_DIR / "index")
    meta["shards_indexed"] = len(files)
    meta["input_subdir"] = input_subdir
    (DATA_DIR / "index" / "meta.json").write_text(json.dumps(meta, indent=2) + "\n")
    vol.commit()
    print(f"BM25 index complete: {meta['total_docs']:,} docs")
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

    started = time.monotonic()
    rows = pq.read_table(src).to_pylist()
    tcins = [str(row["tcin"]) for row in rows]
    texts = [_product_embed_text(row) for row in rows]
    device = "cuda"
    tokenizer = AutoTokenizer.from_pretrained(MODEL_NAME)
    model = AutoModel.from_pretrained(MODEL_NAME, torch_dtype=torch.float16).to(device)
    model.eval()
    batch_size = 512
    vectors = np.empty((len(texts), EMBED_DIM), dtype=np.float16)
    with torch.inference_mode():
        for start in range(0, len(texts), batch_size):
            batch = texts[start : start + batch_size]
            encoded = tokenizer(
                batch,
                padding=True,
                truncation=True,
                max_length=128,
                return_tensors="pt",
            ).to(device)
            output = model(**encoded)
            cls_emb = torch.nn.functional.normalize(output.last_hidden_state[:, 0], p=2, dim=1)
            vectors[start : start + len(batch)] = cls_emb.cpu().numpy().astype(np.float16)
    np.save(out_vec, vectors)
    out_ids.write_text(json.dumps(tcins))
    vol.commit()
    elapsed = time.monotonic() - started
    print(f"[embed {shard_stem}] {len(texts):,} docs in {elapsed:.1f}s")
    return {"shard": shard_stem, "count": len(texts), "elapsed_s": round(elapsed, 1), "skipped": False}


@app.function(image=cpu_image, volumes={str(DATA_DIR): vol}, cpu=1.0, memory=512)
def list_parquet_stems(input_subdir: str = "parquet") -> list[str]:
    vol.reload()
    return sorted(path.stem for path in (DATA_DIR / input_subdir).glob("shard_*.parquet"))


@app.function(image=cpu_image, volumes={str(DATA_DIR): vol}, cpu=16.0, memory=32768, timeout=3600)
def build_vector_index(input_subdir: str = "parquet") -> dict[str, Any]:
    """Build USearch int8 cosine HNSW aligned to Tantivy doc IDs."""
    import numpy as np
    from usearch.index import Index

    from tps.build import matching_embedding_files

    vol.reload()
    started = time.monotonic()
    tcin_to_doc_id = {
        tcin: index for index, tcin in enumerate(json.loads((DATA_DIR / "index" / "doc_id_to_tcin.json").read_text()))
    }
    emb_dir = DATA_DIR / "embeddings"
    vec_files = matching_embedding_files(DATA_DIR / input_subdir, emb_dir)
    if not vec_files:
        raise RuntimeError("No embedding shards found. Run --embed first.")
    index = Index(ndim=EMBED_DIM, metric="cos", dtype="f16", connectivity=16, expansion_add=64, expansion_search=64)
    seen: set[int] = set()
    added = 0
    for path in vec_files:
        tcins = json.loads(path.with_name(f"{path.stem}_tcins.json").read_text())
        vectors = np.load(path)
        keys, keep = [], []
        for offset, tcin in enumerate(tcins):
            doc_id = tcin_to_doc_id.get(tcin)
            if doc_id is not None and doc_id not in seen:
                seen.add(doc_id)
                keys.append(doc_id)
                keep.append(offset)
        if keys:
            index.add(np.asarray(keys, dtype=np.uint64), vectors[keep].astype(np.float32), threads=16)
            added += len(keys)
    output = DATA_DIR / "index" / "products.usearch"
    temp = Path("/tmp/products.usearch")
    index.save(str(temp))
    shutil.copy2(temp, output)
    built_at = json.loads((DATA_DIR / "index" / "meta.json").read_text())["built_at"]
    (DATA_DIR / "index" / "vector_meta.json").write_text(json.dumps({"built_at": built_at}) + "\n")
    vol.commit()
    return {
        "vectors": added,
        "elapsed_s": round(time.monotonic() - started, 1),
        "size_gb": round(output.stat().st_size / 1e9, 2),
    }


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
        result = build_bm25_index.remote(input_subdir=input_subdir)
        print("BM25 summary:", {key: result[key] for key in ("total_docs", "shards_indexed", "elapsed_s")})
    if embed:
        stems = list_parquet_stems.remote(input_subdir=input_subdir)
        print(f"Embedding {len(stems)} Parquet shards on L4 GPUs...")
        results = list(embed_shard.starmap([(stem, input_subdir, True) for stem in stems]))
        print(f"Embedded {sum(result['count'] for result in results)} products across {len(results)} shards")
    if vector_index:
        print("Vector index summary:", build_vector_index.remote(input_subdir=input_subdir))
