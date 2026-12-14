from tps.build import matching_embedding_files


def test_matching_embedding_files_only_returns_stems_in_selected_parquet_dir(tmp_path):
    parquet_dir = tmp_path / "catalog"
    embeddings_dir = tmp_path / "embeddings"
    parquet_dir.mkdir()
    embeddings_dir.mkdir()
    for name in ("shard_p00.parquet", "shard_p01.parquet"):
        (parquet_dir / name).touch()
    for name in ("shard_p00.npy", "shard_p01.npy", "shard_000_p0.npy", "shard_p02.npy"):
        (embeddings_dir / name).touch()

    assert [path.name for path in matching_embedding_files(parquet_dir, embeddings_dir)] == [
        "shard_p00.npy",
        "shard_p01.npy",
    ]
