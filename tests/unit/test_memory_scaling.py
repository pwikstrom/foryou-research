"""Peak memory of the map and the sessions must not grow with the corpus (decision 0035).

Builds a synthetic dense store at two corpus sizes and measures the peak of
the batch steps with ``tracemalloc`` (numpy reports its buffers to it). The
rule: going from the smaller corpus to the larger, the peak may grow by at
most the 50 numbers a video the map keeps, plus a fixed allowance per video
for its id and its place in the index. Holding every video's full vector
(here 384 numbers, 1,536 bytes) breaks it by a wide margin.
"""

import gc
import tracemalloc

import numpy as np
import pandas as pd
import pyarrow as pa
import pytest

import fyp.core.data_io as data_io
from fyp.analysis import embedding_store, embeddings, video_map
from fyp.analysis.sessions import inputs

MODEL = "memory-test-model"
DIM = 384
SHARD_ROWS = 5_000
SMALL, LARGE = 15_000, 45_000
# The map keeps 50 float32 numbers a video, and typicality one more.
KEPT_BYTES = 51 * 4
# The video's id (a Python string and an Arrow string), its index row and
# its place in the read order, as the index and the map hold them.
BOOKKEEPING_BYTES = 100


def _write_store(root, n, monkeypatch):
    from fyp.core.fyp_config import fyp_cf

    root.mkdir()
    monkeypatch.setitem(fyp_cf["paths"], "recoded", str(root))
    monkeypatch.setitem(fyp_cf["data_io"], "use_gcs_for_data", False)
    rng = np.random.default_rng(n)
    latent_basis = rng.normal(size=(20, DIM)).astype(np.float32)
    for start in range(0, n, SHARD_ROWS):
        rows = min(SHARD_ROWS, n - start)
        mat = (rng.normal(size=(rows, 20)).astype(np.float32) @ latent_basis).astype(np.float16)
        df = pd.DataFrame(
            {
                "item_id": pd.array(
                    [f"v{start + i:07d}" for i in range(rows)], dtype="string[pyarrow]"
                ),
                "embedding": pd.array(
                    pa.array([r.tobytes() for r in mat], type=pa.large_binary()),
                    dtype=pd.ArrowDtype(pa.large_binary()),
                ),
                "model": pd.array([MODEL] * rows, dtype="string[pyarrow]"),
                "dim": pd.array([DIM] * rows, dtype="int32[pyarrow]"),
            }
        )
        data_io.save_parquet(
            df=df,
            storage_location="recoded",
            filename=f"{embeddings.SHARD_PREFIX}{start:08d}{embeddings.SHARD_SUFFIX}",
        )
    embedding_store.ensure_dense_store(MODEL)


def _peak(fn) -> int:
    gc.collect()
    tracemalloc.start()
    try:
        fn()
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


def _map_step():
    video_map.load_reduced(MODEL, pca_dim=50, pca_sample=4_000, batch_size=4_096)


def _sessions_step():
    # A sessions link: the corpus mean and the index, then one batch of vectors.
    mean, _, _ = embedding_store.get_corpus_mean(MODEL)
    index = embedding_store.load_index(MODEL)
    batch = [f"v{i:07d}" for i in range(0, SMALL, 5)]
    inputs.load_directional_block(MODEL, batch, mean, index)


@pytest.fixture
def stores(tmp_path, monkeypatch):
    monkeypatch.setattr(embeddings, "_resolve_scope", lambda m, v: (m or MODEL, "v1"))
    return tmp_path


@pytest.mark.parametrize("step", [_map_step, _sessions_step], ids=["map", "sessions"])
def test_peak_memory_does_not_grow_with_the_corpus(stores, monkeypatch, step):
    peaks = {}
    for n in (SMALL, LARGE):
        _write_store(stores / f"n{n}", n, monkeypatch)
        step()  # warm imports and caches outside the measurement
        peaks[n] = _peak(step)
    allowed = (LARGE - SMALL) * (KEPT_BYTES + BOOKKEEPING_BYTES)
    grew = peaks[LARGE] - peaks[SMALL]
    full_vectors = (LARGE - SMALL) * DIM * 4
    assert grew <= allowed, (
        f"peak grew by {grew / 1e6:.1f} MB from {SMALL:,} to {LARGE:,} videos; "
        f"allowed {allowed / 1e6:.1f} MB (holding every full vector would add "
        f"{full_vectors / 1e6:.1f} MB)"
    )
