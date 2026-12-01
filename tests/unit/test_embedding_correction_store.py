"""Stored corrections reach every reader of the embedding store.

Real ``embed_pending`` and dense store over a temp folder; the correction is
a known one (a fixed offset), so the expected vectors can be written down.
"""

import numpy as np
import pandas as pd
import pytest

import fyp.core.data_io as data_io
from fyp.analysis import embedding_correction as ec
from fyp.analysis import embedding_store, embeddings

MODEL = "stand-in-model"
DIM = 8


@pytest.fixture
def store(tmp_path, monkeypatch):
    from fyp.core.fyp_config import fyp_cf

    monkeypatch.setitem(fyp_cf["paths"], "recoded", str(tmp_path))
    monkeypatch.setitem(fyp_cf["data_io"], "use_gcs_for_data", False)
    monkeypatch.setitem(fyp_cf, "embedding", dict(fyp_cf.get("embedding", {})))
    monkeypatch.setattr(ec, "_loaded", {})

    class _Backend:
        name = "stand-in"

        def model_id(self):
            return MODEL

        def dim(self):
            return DIM

        def embed_texts(self, texts, reporter=None):
            return np.array(
                [
                    [(len(t) % 7) + 1 + (k * (i + 2)) % 5 for k in range(DIM)]
                    for i, t in enumerate(texts)
                ],
                dtype=np.float32,
            )

    backend = _Backend()
    monkeypatch.setattr(embeddings, "active_embedding_backend", lambda: backend)
    return backend


def _tables(versions: dict):
    rows = [
        {
            "item_id": item,
            "annotated_ok": True,
            "annotation_version": version,
            "video_story": f"A story about {item}.",
            "main_activity": "cooking",
        }
        for item, version in versions.items()
    ]
    data_io.save_parquet(
        df=pd.DataFrame(rows), storage_location="recoded", filename=embeddings.ANNOTATIONS_FILE
    )
    data_io.save_parquet(
        df=pd.DataFrame({"item_id": list(versions), "music_title": "", "desc_hashtags": ""}),
        storage_location="recoded",
        filename=embeddings.SCRAPES_FILE,
    )


def _offset_correction(version="av_new", reference="av_ref", step=0.4):
    """A correction that pushes every vector the same way (weights zero)."""
    offset = np.zeros(DIM, dtype=np.float32)
    offset[0] = step
    return ec.Correction(
        version=version,
        reference=reference,
        weights=np.zeros((DIM, DIM), dtype=np.float32),
        offset=offset,
        centre=np.full(DIM, 0.5),
        strength=30,
        videos=100,
        fitted_at="2026-12-01T00:00:00+00:00",
    )


def _dense(ids):
    """The dense store's vectors of the given videos, in the given order."""
    index = embedding_store.load_index(MODEL)
    rows = embedding_store.dense_provenance(MODEL).set_index("item_id").loc[ids, "row"]
    return embedding_store.read_vectors(MODEL, rows.to_numpy(dtype=np.int64), index)


def test_a_stored_correction_reaches_both_read_paths_and_moves_the_fingerprint(store):
    _tables({"a": "av_ref", "b": "av_new", "c": "av_new", "d": "av_other"})
    embeddings.embed_pending()
    scope = ec.scope_of(MODEL, embeddings.active_doc_variant(MODEL))
    ids, raw = embeddings.load_embeddings(model=MODEL)
    embedding_store.ensure_dense_store(MODEL)
    fp_before = embedding_store.store_fingerprint()
    assert ec.state("h") is None
    assert np.allclose(_dense(ids), raw, atol=1e-2)  # nothing stored: vectors as embedded

    correction = _offset_correction()
    ec.save(correction, scope)
    assert ec.state("h") is not None
    assert embedding_store.store_fingerprint() != fp_before

    ids2, corrected = embeddings.load_embeddings(model=MODEL)
    assert ids2 == ids
    new = [i for i, item in enumerate(ids) if item in ("b", "c")]
    same = [i for i, item in enumerate(ids) if item in ("a", "d")]
    assert np.array_equal(corrected[same], raw[same])  # reference and uncorrected versions
    assert np.allclose(corrected[new], correction.apply_raw(raw[new]), atol=1e-5)
    assert not np.allclose(corrected[new], raw[new], atol=1e-3)

    manifest = embedding_store.ensure_dense_store(MODEL)  # rebuilt because the corrections changed
    assert manifest["corrections"].startswith("corrections:")
    assert manifest["store_fingerprint"] == embedding_store.store_fingerprint()
    assert np.allclose(_dense(ids), corrected, atol=2e-2)  # float16 parts
    mean, count, _ = embedding_store.get_corpus_mean(MODEL)
    assert count == 4 and np.allclose(mean, _dense(ids).astype(np.float64).mean(axis=0), atol=1e-3)


def test_corrections_towards_two_references_are_refused(store):
    _tables({"a": "av_ref", "b": "av_new", "c": "av_old"})
    embeddings.embed_pending()
    scope = ec.scope_of(MODEL, embeddings.active_doc_variant(MODEL))
    ec.save(_offset_correction("av_new", "av_ref"), scope)
    ec.save(_offset_correction("av_old", "av_elsewhere"), scope)
    with pytest.raises(ValueError):
        embeddings.load_embeddings(model=MODEL)


def test_a_correction_for_another_text_changes_nothing(store):
    _tables({"a": "av_ref", "b": "av_new"})
    embeddings.embed_pending()
    fp = embedding_store.store_fingerprint()
    _, raw = embeddings.load_embeddings(model=MODEL)
    ec.save(_offset_correction(), ec.scope_of(MODEL, "v1"))
    assert embedding_store.store_fingerprint() == fp
    assert np.array_equal(embeddings.load_embeddings(model=MODEL)[1], raw)
