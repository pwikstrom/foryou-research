"""The mix: one vector per video from its text, picture and sound vectors.

Local-mode tests over a synthetic store in temp folders, driving the real
``embed_pending`` with a stand-in text backend.
"""

import numpy as np
import pandas as pd
import pytest

import fyp.core.data_io as data_io
from fyp.analysis import embedding_mix, embeddings

MODEL = "stand-in-model"
DIM = 8
PIC, SND = 4, 3
VERSIONS = {"picture": "ex_pic", "sound": "ex_snd"}


@pytest.fixture
def store(tmp_path, monkeypatch):
    """Temp 'recoded' and 'extracted' locations (local mode), stand-in backend."""
    from fyp.core.fyp_config import fyp_cf

    (tmp_path / "recoded").mkdir()
    (tmp_path / "extracted").mkdir()
    monkeypatch.setitem(fyp_cf["paths"], "recoded", str(tmp_path / "recoded"))
    monkeypatch.setitem(fyp_cf["paths"], "extracted", str(tmp_path / "extracted"))
    monkeypatch.setitem(fyp_cf["data_io"], "use_gcs_for_data", False)
    monkeypatch.setitem(fyp_cf, "embedding", dict(fyp_cf.get("embedding", {})))
    monkeypatch.setitem(fyp_cf["embedding"], "doc_variant", "b1e1mix")
    fyp_cf["embedding"].pop("read_doc_variant", None)
    fyp_cf["embedding"].pop("picture_share", None)
    fyp_cf["embedding"].pop("sound_share", None)
    monkeypatch.setattr(embedding_mix, "part_versions", lambda: dict(VERSIONS))
    embeddings._active_cache.clear()

    class _Backend:
        name = "stand-in"
        texts: list = []

        def model_id(self):
            return MODEL

        def dim(self):
            return DIM

        def embed_texts(self, texts, reporter=None):
            _Backend.texts = list(texts)
            rng = np.random.default_rng(len(texts))
            return rng.normal(size=(len(texts), DIM)).astype(np.float32) + 0.5

    backend = _Backend()
    monkeypatch.setattr(embeddings, "active_embedding_backend", lambda: backend)
    yield backend
    embeddings._active_cache.clear()


def _save_tables(ids):
    rows = [
        {
            "item_id": i,
            "annotated_ok": True,
            "annotation_version": "av_ref",
            "video_story": f"A story about {i}.",
            "transcript_no_repetitions": "hello",
            "objects": ["cup"],
            "text_overlays": ["SALE"],
            "main_activity": "cooking",
            "type_of_story": "tutorial",
            "notable_sounds": ["sizzle"],
            "background_music": ["upbeat"],
            "symbols_and_brands": ["Acme"],
            "main_gender": "female",
            "main_ethnicity": "multiple",
        }
        for i in ids
    ]
    data_io.save_parquet(
        df=pd.DataFrame(rows), storage_location="recoded", filename=embeddings.ANNOTATIONS_FILE
    )
    scrapes = pd.DataFrame(
        {
            "item_id": list(ids),
            "music_title": ["original sound"] * len(ids),
            "desc_hashtags": [["fyp"]] * len(ids),
            "desc_not_hashtags": [f"caption {i}" for i in ids],
        }
    )
    data_io.save_parquet(df=scrapes, storage_location="recoded", filename=embeddings.SCRAPES_FILE)


def _rows_file(name, entries, seed=0):
    """A rows file of the annotation pass: entries = [(item_id, part, version), ...]."""
    rng = np.random.default_rng(seed)
    out = []
    for item_id, part, version in entries:
        width = PIC if part == "picture" else SND
        out.append(
            {
                "item_id": item_id,
                "field": embedding_mix.PART_FIELDS[part],
                "extraction_version": version,
                "ok": True,
                "created_at": pd.Timestamp.now(tz="UTC"),
                "dim": width,
                "vector": (rng.normal(size=width) + 1).astype(np.float16).tobytes(),
            }
        )
    # A row of another field, and a failed row, which the fold leaves out.
    out.append({**out[0], "field": "stills", "vector": None})
    out.append({**out[0], "ok": False, "vector": None})
    data_io.save_parquet(
        df=pd.DataFrame(out), storage_location="extracted", filename=f"extracted__{name}.parquet"
    )


# ---- joining -----------------------------------------------------------------


def test_join_gives_the_weighted_average_of_part_similarities():
    rng = np.random.default_rng(1)
    text, pic, snd = rng.normal(size=(3, 6)), rng.normal(size=(3, 4)), rng.normal(size=(3, 5))
    snd[2] = 0  # the third video has no sound
    centres = {"id": "x", "text": [0.0] * 6, "picture": [0.0] * 4, "sound": [0.0] * 5}
    share = {"text": 0.8, "picture": 0.1, "sound": 0.1}
    mixed = embedding_mix.join(text, pic, snd, centres, share)
    assert mixed.shape == (3, 15)

    def cos(m, i, j):
        return m[i] @ m[j] / np.linalg.norm(m[i]) / np.linalg.norm(m[j])

    expected = 0.8 * cos(text, 0, 1) + 0.1 * cos(pic, 0, 1) + 0.1 * cos(snd, 0, 1)
    assert mixed[0] @ mixed[1] == pytest.approx(expected, abs=1e-6)
    assert np.linalg.norm(mixed[0]) == pytest.approx(1.0, abs=1e-6)
    assert np.all(mixed[2, 10:] == 0)
    assert np.linalg.norm(mixed[2]) == pytest.approx(np.sqrt(0.9), abs=1e-6)


def test_shares_default_and_validation(store, monkeypatch):
    from fyp.core.fyp_config import fyp_cf

    assert embedding_mix.shares() == pytest.approx({"text": 0.8, "picture": 0.1, "sound": 0.1})
    monkeypatch.setitem(fyp_cf["embedding"], "picture_share", 0.6)
    monkeypatch.setitem(fyp_cf["embedding"], "sound_share", 0.4)
    with pytest.raises(ValueError):
        embedding_mix.shares()


# ---- the compact copy ----------------------------------------------------------


def test_fold_reads_each_rows_file_once_and_keeps_the_newest(store):
    _rows_file("a", [("a", "picture", "ex_pic"), ("a", "sound", "ex_snd")], seed=1)
    _rows_file("b", [("b", "picture", "ex_pic"), ("a", "picture", "ex_old")], seed=2)
    first = embedding_mix.fold_new()
    assert first == {"folded": 2, "vectors": 4, "left": 0}
    assert embedding_mix.fold_new()["folded"] == 0

    _rows_file("c", [("a", "picture", "ex_pic")], seed=3)  # a newer picture of a
    assert embedding_mix.fold_new()["folded"] == 1
    parts = embedding_mix.load_parts(VERSIONS)
    ids, matrix = parts["picture"]
    assert sorted(ids) == ["a", "b"] and matrix.shape == (2, PIC) and matrix.dtype == np.float16
    newest = data_io.load_parquet_selective(
        storage_location="extracted", filename="extracted__c.parquet"
    )
    want = np.frombuffer(newest["vector"].iloc[0], dtype=np.float16)
    assert np.array_equal(matrix[list(ids).index("a")], want)
    assert list(parts["sound"][0]) == ["a"]


# ---- end to end ----------------------------------------------------------------


def _run_until_quiet(limit=6):
    results = []
    for _ in range(limit):
        result = embeddings.embed_pending()
        results.append(result)
        if result["remaining"] == 0 and not result["embedded"] and not result.get("folded"):
            break
    return results


def test_text_first_then_the_mix_then_the_switch(store):
    _save_tables(["a", "b", "c"])
    _rows_file(
        "1",
        [
            ("a", "picture", "ex_pic"),
            ("b", "picture", "ex_pic"),
            ("c", "picture", "ex_pic"),
            ("a", "sound", "ex_snd"),
            ("b", "sound", "ex_snd"),
        ],
    )

    first = embeddings.embed_pending()
    assert first["doc_variant"] == "b1e1" and first["embedded"] == 3 and first["remaining"] >= 1
    assert first["shard"].startswith("video_embeddings_b1e1__")
    assert store.texts[0].endswith("\nCaption: caption a")

    second = embeddings.embed_pending()
    assert second["doc_variant"] == "b1e1mix" and second["folded"] == 1
    assert second["embedded"] == 3 and second["remaining"] == 0
    assert second["shard"].startswith("video_embeddings_b1e1mix__")
    # A new install reads its build text from the start: nothing to switch from.
    embeddings._active_cache.clear()
    assert embeddings.active_doc_variant(MODEL) == "b1e1mix"

    ids, matrix = embeddings.load_embeddings(model=MODEL)
    assert sorted(ids) == ["a", "b", "c"] and matrix.shape == (3, DIM + PIC + SND)
    row = dict(zip(ids, matrix))
    assert np.all(row["c"][DIM + PIC :] == 0)  # no sound yet
    assert np.linalg.norm(row["a"]) == pytest.approx(1.0, abs=2e-3)

    third = embeddings.embed_pending()
    assert third["embedded"] == 0 and third["remaining"] == 0 and not third["folded"]


def test_late_sound_remakes_only_that_video_and_a_new_share_remakes_all(store, monkeypatch):
    from fyp.core.fyp_config import fyp_cf

    _save_tables(["a", "b", "c"])
    _rows_file(
        "1", [("a", "picture", "ex_pic"), ("b", "picture", "ex_pic"), ("a", "sound", "ex_snd")]
    )
    _run_until_quiet()
    embeddings._active_cache.clear()
    assert embeddings.active_doc_variant(MODEL) == "b1e1mix"

    _rows_file("2", [("c", "sound", "ex_snd")], seed=5)
    result = embeddings.embed_pending()
    assert result["folded"] == 1 and result["embedded"] == 1
    assert len(store.texts) == 3  # no text was embedded again

    monkeypatch.setitem(fyp_cf["embedding"], "picture_share", 0.2)
    result = embeddings.embed_pending()
    assert result["embedded"] == 3 and result["folded"] == 0
    assert embeddings.embed_pending()["embedded"] == 0


def test_the_hold_keeps_readers_on_their_text(store, monkeypatch):
    from fyp.core.fyp_config import fyp_cf

    _save_tables(["a", "b"])
    _rows_file("1", [("a", "picture", "ex_pic"), ("b", "picture", "ex_pic")])
    monkeypatch.setitem(fyp_cf["embedding"], "doc_variant", "h")
    embeddings.embed_pending()
    embeddings._active_cache.clear()
    assert embeddings.active_doc_variant(MODEL) == "h"

    monkeypatch.setitem(fyp_cf["embedding"], "doc_variant", "b1e1mix")
    monkeypatch.setitem(fyp_cf["embedding"], "read_doc_variant", "h")
    results = _run_until_quiet()
    assert sum(r["embedded"] for r in results if r["doc_variant"] == "b1e1mix") == 2
    assert not any(r["switched"] for r in results)
    assert embeddings.active_doc_variant(MODEL) == "h"
    assert len(embeddings.load_embeddings(model=MODEL)[0]) == 2

    monkeypatch.delitem(fyp_cf["embedding"], "read_doc_variant")
    embeddings._active_cache.clear()
    assert embeddings.embed_pending()["switched"] is True
    assert embeddings.active_doc_variant(MODEL) == "b1e1mix"


def test_the_mix_waits_while_rows_files_are_left_to_fold(store, monkeypatch):
    _save_tables(["a"])
    _rows_file("1", [("a", "picture", "ex_pic")])
    _rows_file("2", [("a", "sound", "ex_snd")])
    monkeypatch.setattr(embedding_mix, "FOLD_SECONDS", -1)  # one file per fold
    embeddings.embed_pending()  # the text
    waiting = embeddings.embed_pending()
    assert waiting["folded"] == 1 and waiting["embedded"] == 0 and waiting["remaining"] > 0
    done = embeddings.embed_pending()
    assert done["folded"] == 1 and done["embedded"] == 1 and done["remaining"] == 0


def test_the_mix_goes_on_from_where_it_stopped(store, monkeypatch):
    """Batches smaller than the corpus make new videos each time, never the same ones.

    While some videos have no mix row yet, lining the stored rows up against all
    videos leaves gaps; the stored text times (nanoseconds, about 1.8e18) must
    stay exact through that, or every stored row looks out of date and the
    first batch is made again for ever.
    """
    monkeypatch.setattr(embedding_mix, "MIX_BATCH", 2)
    ids = ["a", "b", "c", "d", "e"]
    _save_tables(ids)
    _rows_file("1", [(i, "picture", "ex_pic") for i in ids])
    made = []
    for _ in range(12):
        result = embeddings.embed_pending(batch_size=2)
        if result["doc_variant"] == "b1e1mix" and result["embedded"]:
            made.append(result["embedded"])
        if result["remaining"] == 0 and not result["embedded"] and not result.get("folded"):
            break
    assert made == [2, 2, 1]
    assert embeddings.embed_pending(batch_size=2)["embedded"] == 0


def test_stored_source_times_are_read_exactly():
    ns = 1797049913001737000  # not representable as a float
    assert embedding_mix._as_ns(pd.Series([str(ns), None, ""], dtype="string")).tolist() == [
        ns,
        -1,
        -1,
    ]
    assert embedding_mix._as_ns(pd.Series([ns, ns + 1], dtype="int64")).tolist() == [ns, ns + 1]


# ---- one row per video (decision 0035) ------------------------------------------


def _mix_rows():
    """item_id per stored mix row, over every mix shard."""
    ids = []
    for shard in embeddings._list_shards("b1e1mix"):
        df = data_io.load_parquet_selective(
            storage_location="recoded", filename=shard, columns=["item_id"]
        )
        ids += df["item_id"].astype(str).tolist()
    return sorted(ids)


def test_remakes_leave_one_row_per_video(store, monkeypatch):
    from fyp.analysis import embedding_store
    from fyp.core.fyp_config import fyp_cf

    _save_tables(["a", "b", "c"])
    _rows_file(
        "1", [("a", "picture", "ex_pic"), ("b", "picture", "ex_pic"), ("a", "sound", "ex_snd")]
    )
    _run_until_quiet()
    embeddings._active_cache.clear()
    assert _mix_rows() == ["a", "b", "c"]
    dense = embedding_store.ensure_dense_store(MODEL, doc_variant="b1e1mix")
    first_part = dense["parts"][0]

    # A late sound remakes c only: c's old row sits in a shard with current
    # rows of a and b, which are copied out before that shard goes.
    _rows_file("2", [("c", "sound", "ex_snd")], seed=5)
    assert embeddings.embed_pending()["embedded"] == 1
    assert _mix_rows() == ["a", "b", "c"]
    text_rows = sum(
        len(
            data_io.load_parquet_selective(
                storage_location="recoded", filename=s, columns=["item_id"]
            )
        )
        for s in embeddings._list_shards("b1e1")
    )
    assert text_rows == 3  # text stores are never touched

    # A new share remakes every video; the older set is retired.
    monkeypatch.setitem(fyp_cf["embedding"], "picture_share", 0.2)
    assert embeddings.embed_pending()["embedded"] == 3
    assert _mix_rows() == ["a", "b", "c"]
    ids, matrix = embeddings.load_embeddings(model=MODEL, doc_variant="b1e1mix")
    assert sorted(ids) == ["a", "b", "c"]

    # The dense store follows without a rebuild: its first part is retired,
    # not rewritten, and it serves the same vectors the shards hold.
    after = embedding_store.ensure_dense_store(MODEL, doc_variant="b1e1mix")
    assert first_part["filename"] in [r["filename"] for r in after["retired_parts"]]
    assert after["n_live"] == 3
    index = embedding_store.load_index(MODEL, "b1e1mix")
    rows, found = index.lookup(ids)
    assert found.all()
    np.testing.assert_array_equal(embedding_store.read_vectors(MODEL, rows, index), matrix)


def test_a_retirement_stopped_half_way_leaves_both_rows(store, monkeypatch):
    from fyp.core.fyp_config import fyp_cf

    _save_tables(["a", "b", "c"])
    _rows_file("1", [(i, "picture", "ex_pic") for i in "abc"])
    monkeypatch.setattr(embedding_mix, "MIX_BATCH", 2)  # two shards per set
    for _ in range(6):
        embeddings.embed_pending(batch_size=2)
    assert len(embeddings._list_shards("b1e1mix")) == 2
    before = _mix_rows()
    assert before == ["a", "b", "c"]

    real_remove = data_io.remove
    calls = []

    def _drop(*args, **kw):
        calls.append(kw.get("filename"))
        if len(calls) == 1:
            real_remove(*args, **kw)  # the first deletion lands
            return None
        raise ConnectionError("connection dropped")

    monkeypatch.setitem(fyp_cf["embedding"], "picture_share", 0.2)
    monkeypatch.setattr(data_io, "remove", _drop)
    for _ in range(4):
        embeddings.embed_pending(batch_size=2)
    rows = _mix_rows()
    assert set(rows) == {"a", "b", "c"}  # every video still has a row
    assert len(rows) > 3  # and the older set is not all gone
    ids, _ = embeddings.load_embeddings(model=MODEL, doc_variant="b1e1mix")
    assert sorted(ids) == ["a", "b", "c"]

    # Connection back: the next call finishes the job.
    monkeypatch.setattr(data_io, "remove", real_remove)
    assert embedding_mix.retire_superseded(MODEL, "b1e1mix")["retired"] >= 1
    assert _mix_rows() == ["a", "b", "c"]


def test_shards_holding_the_same_rows_never_both_go(store):
    """Two shards with the same rows at the same time: exactly one stays."""
    _save_tables(["a", "b"])
    _rows_file("1", [("a", "picture", "ex_pic"), ("b", "picture", "ex_pic")])
    _run_until_quiet()
    (shard,) = embeddings._list_shards("b1e1mix")
    df = data_io.load_parquet_selective(storage_location="recoded", filename=shard)
    twin = shard.replace(".parquet", "_twin.parquet")
    data_io.save_parquet(df=df, storage_location="recoded", filename=twin)

    out = embedding_mix.retire_superseded(MODEL, "b1e1mix")
    assert out["retired"] == 1 and out["kept"] == 1
    assert _mix_rows() == ["a", "b"]


def test_text_stores_are_never_retired(store):
    with pytest.raises(ValueError):
        embedding_mix.retire_superseded(MODEL, "b1e1")
