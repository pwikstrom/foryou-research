"""The "h" embedding text, the variant-scoped store, provenance and staleness.

Local-mode tests over a synthetic store in a temp folder, driving the real
``embed_pending`` with a stand-in backend.
"""

import numpy as np
import pandas as pd
import pytest

import fyp.core.data_io as data_io
from fyp.analysis import embedding_store, embeddings

MODEL = "stand-in-model"
DIM = 8


@pytest.fixture
def store(tmp_path, monkeypatch):
    """Point the 'recoded' location at a temp dir (local mode), stand-in backend."""
    from fyp.core.fyp_config import fyp_cf

    monkeypatch.setitem(fyp_cf["paths"], "recoded", str(tmp_path))
    monkeypatch.setitem(fyp_cf["data_io"], "use_gcs_for_data", False)
    monkeypatch.setitem(fyp_cf, "embedding", dict(fyp_cf.get("embedding", {})))

    class _Backend:
        name = "stand-in"
        texts: list = []

        def model_id(self):
            return MODEL

        def dim(self):
            return DIM

        def embed_texts(self, texts, reporter=None):
            _Backend.texts = list(texts)
            # A vector that depends on the text, so a re-embedded video is told apart.
            return np.array(
                [[(len(t) % 97) + 1 + k for k in range(DIM)] for t in texts], dtype=np.float32
            )

    backend = _Backend()
    monkeypatch.setattr(embeddings, "active_embedding_backend", lambda: backend)
    return backend


def _row(item_id, version="av_ref", **over):
    row = {
        "item_id": item_id,
        "annotated_ok": True,
        "annotation_version": version,
        "video_story": f"A story about {item_id}.",
        "transcript_no_repetitions": "hello there",
        "objects": ["cup", "table"],
        "text_overlays": ["SALE"],
        "main_activity": "cooking",
        "type_of_story": "tutorial",
        "notable_sounds": ["sizzle"],
        "background_music": ["upbeat"],
        "symbols_and_brands": ["flag", "Acme"],
        "main_gender": "female",
        "main_ethnicity": "multiple",
    }
    row.update(over)
    return row


def _save_tables(rows):
    data_io.save_parquet(
        df=pd.DataFrame(rows), storage_location="recoded", filename=embeddings.ANNOTATIONS_FILE
    )
    scrapes = pd.DataFrame(
        {
            "item_id": [r["item_id"] for r in rows],
            "music_title": ["original sound"] * len(rows),
            "desc_hashtags": [["fyp", "food"]] * len(rows),
        }
    )
    data_io.save_parquet(df=scrapes, storage_location="recoded", filename=embeddings.SCRAPES_FILE)


def _legacy_shard(item_ids, value=1.0):
    """A shard as written before variants existed: old prefix, no stamps."""
    matrix = np.full((len(item_ids), DIM), value, dtype=np.float32)
    df = pd.DataFrame(
        {
            "item_id": pd.array(item_ids, dtype="string[pyarrow]"),
            "embedding": pd.array(
                embeddings._encode_matrix(matrix), dtype=pd.ArrowDtype(embeddings.pa.large_binary())
            ),
            "model": pd.array([MODEL] * len(item_ids), dtype="string[pyarrow]"),
            "dim": pd.array([DIM] * len(item_ids), dtype="int32[pyarrow]"),
        }
    )
    name = f"{embeddings.SHARD_PREFIX}legacy{len(item_ids)}{embeddings.SHARD_SUFFIX}"
    data_io.save_parquet(df=df, storage_location="recoded", filename=name)
    return name


# ---- the text ---------------------------------------------------------------


def test_h_document_golden():
    row = {
        **_row("v1"),
        "music_title": "original sound",
        "desc_hashtags": ["fyp", "food"],
    }
    assert embeddings.build_document_h(row) == (
        "Story: A story about v1.\n"
        "Activity: cooking; tutorial\n"
        "Spoken: hello there\n"
        "On-screen text: SALE\n"
        "Objects: cup table\n"
        "Symbols/brands: flag Acme\n"
        "People: female; multiple\n"
        "Sounds/music: sizzle; upbeat; original sound\n"
        "Hashtags: fyp food"
    )


def test_h_document_caps_and_missing_values():
    row = _row(
        "v2",
        transcript_no_repetitions="x" * 900,
        symbols_and_brands=np.array(["b" * 200], dtype=object),
        main_gender="-",
        main_ethnicity="Unable to detect",
        text_overlays=None,
    )
    lines = embeddings.document_lines_h(row)
    assert lines["Spoken"] == "x" * 300
    assert lines["Symbols/brands"] == "b" * 150
    assert "People" not in lines
    assert lines["On-screen text"] == "(none)"
    assert list(lines) == [
        "Story",
        "Activity",
        "Spoken",
        "On-screen text",
        "Objects",
        "Symbols/brands",
        "Sounds/music",
        "Hashtags",
    ]


@pytest.mark.parametrize(
    "gender, ethnicity, expected",
    [
        ("female", "other category", "female"),
        (None, "east asian", "east asian"),
        (pd.NA, float("nan"), None),
        ("  male ", "—", "male"),
        ("N/A", "(none)", None),
        ("multiple", "multiple", "multiple; multiple"),
    ],
)
def test_h_people_line_leaves_out_nothing_values(gender, ethnicity, expected):
    lines = embeddings.document_lines_h(_row("v", main_gender=gender, main_ethnicity=ethnicity))
    assert lines.get("People") == expected


@pytest.mark.parametrize("symbols", [None, [], "a plain string", pd.NA, ["  "]])
def test_h_symbols_line_is_none_unless_a_filled_list(symbols):
    lines = embeddings.document_lines_h(_row("v", symbols_and_brands=symbols))
    assert lines["Symbols/brands"] == "(none)"


def test_h_is_the_default_build_variant(store, monkeypatch):
    from fyp.core.fyp_config import fyp_cf

    assert embeddings.build_doc_variant() == "h"
    monkeypatch.setitem(fyp_cf["embedding"], "doc_variant", "v1")
    assert embeddings.build_doc_variant() == "v1"
    monkeypatch.setitem(fyp_cf["embedding"], "doc_variant", "nope")
    with pytest.raises(ValueError):
        embeddings.build_doc_variant()


# ---- scope, provenance ------------------------------------------------------


def test_new_install_embeds_h_with_provenance(store):
    _save_tables([_row("a", "av_ref"), _row("b", "av_other"), _row("c", None)])
    result = embeddings.embed_pending()
    assert result["embedded"] == 3 and result["doc_variant"] == "h" and result["remaining"] == 0
    assert result["shard"].startswith("video_embeddings_h__")
    assert store.texts[0].startswith("Story: A story about a.") and "\nPeople: " in store.texts[0]

    shard = data_io.load_parquet_selective(storage_location="recoded", filename=result["shard"])
    assert set(shard["doc_variant"]) == {"h"}
    assert dict(zip(shard["item_id"], shard["annotation_version"])) == {
        "a": "av_ref",
        "b": "av_other",
        "c": "",
    }

    prov = embeddings.embedding_provenance(model=MODEL)
    assert list(prov.columns) == ["item_id", "annotation_version", "doc_variant", "created_at"]
    assert set(prov["doc_variant"]) == {"h"}
    assert prov["created_at"].notna().all()
    assert embeddings.active_doc_variant(MODEL) == "h"
    # Nothing left to do: a second run writes nothing.
    assert embeddings.embed_pending()["embedded"] == 0


def test_old_text_vectors_are_kept_but_not_mixed_in(store):
    _save_tables([_row("a"), _row("b")])
    legacy = _legacy_shard(["a", "b"])
    # Code that predates variants lists shards by the original prefix only.
    embeddings.embed_pending(batch_size=1)
    old_style = [
        f for f in data_io.listdir(storage_location="recoded") if f.startswith("video_embeddings__")
    ]
    assert old_style == [legacy]

    assert embeddings.embedded_item_ids(MODEL, "v1") == {"a", "b"}
    assert embeddings.embedded_item_ids(MODEL, "h") == {"a"}
    ids, matrix = embeddings.load_embeddings(model=MODEL, doc_variant="v1")
    assert ids == ["a", "b"] and np.all(matrix == 1.0)
    prov = embeddings.embedding_provenance(MODEL, "v1")
    assert prov["annotation_version"].isna().all() and prov["created_at"].isna().all()


def test_readers_stay_on_old_text_until_new_one_is_complete(store):
    _save_tables([_row("a"), _row("b"), _row("c")])
    _legacy_shard(["a", "b", "c"])
    v1_fp = embedding_store.store_fingerprint()
    assert embeddings.active_doc_variant(MODEL) == "v1"

    first = embeddings.embed_pending(batch_size=2)
    assert first["embedded"] == 2 and first["remaining"] == 1 and first["switched"] is False
    embeddings._active_cache.clear()
    assert embeddings.active_doc_variant(MODEL) == "v1"
    # Readers still get the complete old store, and nothing derived from it moved.
    assert len(embeddings.load_embeddings(model=MODEL)[0]) == 3
    assert embedding_store.store_fingerprint() == v1_fp

    last = embeddings.embed_pending(batch_size=2)
    assert last["embedded"] == 1 and last["remaining"] == 0 and last["switched"] is True
    assert embeddings.active_doc_variant(MODEL) == "h"
    ids, _ = embeddings.load_embeddings(model=MODEL)
    assert sorted(ids) == ["a", "b", "c"]
    assert embedding_store.store_fingerprint() != v1_fp
    assert embedding_store.store_fingerprint("v1") == v1_fp
    # The old vectors are still there and can be read by name, or switched back to.
    assert len(embeddings.load_embeddings(model=MODEL, doc_variant="v1")[0]) == 3
    embeddings.switch_doc_variant("v1", model=MODEL)
    assert embeddings.active_doc_variant(MODEL) == "v1"


def test_no_switch_while_new_text_covers_less(store, monkeypatch):
    _save_tables([_row("a"), _row("b")])
    _legacy_shard(["a", "b"])
    backend = embeddings.active_embedding_backend()
    # Every vector comes back all-zero: the batch "failed" and nothing is written.
    monkeypatch.setattr(
        type(backend), "embed_texts", lambda self, texts, reporter=None: np.zeros((len(texts), DIM))
    )
    result = embeddings.embed_pending()
    assert result["embedded"] == 0 and result["switched"] is False
    embeddings._active_cache.clear()
    assert embeddings.active_doc_variant(MODEL) == "v1"


def test_config_pin_wins_and_stops_the_switch(store, monkeypatch):
    from fyp.core.fyp_config import fyp_cf

    _save_tables([_row("a")])
    _legacy_shard(["a"])
    monkeypatch.setitem(fyp_cf["embedding"], "read_doc_variant", "v1")
    result = embeddings.embed_pending()
    assert result["embedded"] == 1 and result["switched"] is False
    assert embeddings.active_doc_variant(MODEL) == "v1"
    monkeypatch.delitem(fyp_cf["embedding"], "read_doc_variant")
    assert embeddings.embed_pending()["switched"] is True
    assert embeddings.active_doc_variant(MODEL) == "h"


# ---- the "b1e1" text --------------------------------------------------------


def test_b1e1_document_golden():
    row = {
        **_row("v1"),
        "music_title": "original sound",
        "desc_hashtags": ["fyp", "food"],
        "desc_not_hashtags": "Dinner in ten minutes",
    }
    assert embeddings.build_document_b1e1(row) == (
        "Story: A story about v1.\n"
        "Activity: cooking\n"
        "Spoken: hello there\n"
        "On-screen text: SALE\n"
        "Objects: cup table\n"
        "Symbols/brands: flag Acme\n"
        "People: female; multiple\n"
        "Sounds/music: sizzle; upbeat; original sound\n"
        "Hashtags: fyp food\n"
        "Caption: Dinner in ten minutes"
    )


@pytest.mark.parametrize(
    "caption, expected",
    [(None, "(none)"), (pd.NA, "(none)"), ("", "(none)"), ("c" * 400, "c" * 300)],
)
def test_b1e1_caption_line(caption, expected):
    lines = embeddings.document_lines_b1e1(_row("v", desc_not_hashtags=caption))
    assert lines["Caption"] == expected
    assert list(lines)[-1] == "Caption"


def test_b1e1_activity_line_has_no_type_of_story():
    lines = embeddings.document_lines_b1e1(_row("v", main_activity="m" * 60, type_of_story="skit"))
    assert lines["Activity"] == "m" * 40
    # Every other line is the "h" line.
    h = embeddings.document_lines_h(_row("v", main_activity="m" * 60, type_of_story="skit"))
    assert {k: v for k, v in lines.items() if k not in ("Activity", "Caption")} == {
        k: v for k, v in h.items() if k != "Activity"
    }


def test_move_from_h_to_b1e1_held_until_the_pin_is_lifted(store, monkeypatch):
    from fyp.core.fyp_config import fyp_cf

    rows = [_row("a"), _row("b")]
    _save_tables(rows)
    assert embeddings.embed_pending()["doc_variant"] == "h"
    assert embeddings.active_doc_variant(MODEL) == "h"
    scrapes = pd.DataFrame(
        {
            "item_id": ["a", "b"],
            "music_title": ["original sound"] * 2,
            "desc_hashtags": [["fyp"]] * 2,
            "desc_not_hashtags": ["Dinner tonight", None],
        }
    )
    data_io.save_parquet(df=scrapes, storage_location="recoded", filename=embeddings.SCRAPES_FILE)

    # The text is set to b1e1 and readers are held on h while it is built.
    monkeypatch.setitem(fyp_cf["embedding"], "doc_variant", "b1e1")
    monkeypatch.setitem(fyp_cf["embedding"], "read_doc_variant", "h")
    embeddings._active_cache.clear()
    result = embeddings.embed_pending()
    assert result["doc_variant"] == "b1e1" and result["embedded"] == 2
    assert result["shard"].startswith("video_embeddings_b1e1__")
    assert result["switched"] is False
    assert sorted(store.texts)[0].endswith("\nCaption: Dinner tonight")
    assert sorted(store.texts)[1].endswith("\nCaption: (none)")
    assert embeddings.active_doc_variant(MODEL) == "h"
    assert embeddings.embedded_item_ids(MODEL, "b1e1") == {"a", "b"}

    # Lifting the hold: the next refresh switches readers to b1e1.
    monkeypatch.delitem(fyp_cf["embedding"], "read_doc_variant")
    embeddings._active_cache.clear()
    assert embeddings.embed_pending()["switched"] is True
    assert embeddings.active_doc_variant(MODEL) == "b1e1"
    assert len(embeddings.load_embeddings(model=MODEL, doc_variant="h")[0]) == 2


# ---- staleness --------------------------------------------------------------


def test_changed_annotation_version_is_embedded_again(store):
    _save_tables([_row("a", "av_qwen"), _row("b", "av_ref")])
    embeddings.embed_pending()
    embedding_store.ensure_dense_store(MODEL)
    before = dict(zip(*embeddings.load_embeddings(model=MODEL)))

    # A reference-version annotation arrives for the video first annotated by another.
    _save_tables(
        [_row("a", "av_ref", video_story="A much longer and different story."), _row("b", "av_ref")]
    )
    result = embeddings.embed_pending()
    assert result["embedded"] == 1 and result["reembedded"] == 1
    assert len(store.texts) == 1 and "much longer" in store.texts[0]

    prov = embeddings.embedding_provenance(MODEL).set_index("item_id")["annotation_version"]
    assert prov.to_dict() == {"a": "av_ref", "b": "av_ref"}
    after = dict(zip(*embeddings.load_embeddings(model=MODEL)))
    assert set(after) == {"a", "b"}
    assert not np.array_equal(after["a"], before["a"])
    np.testing.assert_array_equal(after["b"], before["b"])

    # The dense store follows: newest row indexed, older one out of the mean.
    manifest = embedding_store.ensure_dense_store(MODEL)
    assert manifest["n_rows"] == 3 and manifest["n_live"] == 2
    index = embedding_store.load_index(MODEL, with_provenance=True)
    assert index.doc_variant == "h"
    assert index.ids.to_pylist() == ["a", "b"]
    assert index.annotation_versions.to_pylist() == ["av_ref", "av_ref"]
    rows, found = index.lookup(["a", "b"])
    assert found.all()
    got = embedding_store.read_vectors(MODEL, rows, index)
    np.testing.assert_array_equal(got[0], after["a"])
    np.testing.assert_array_equal(got[1], after["b"])
    mean, count, _ = embedding_store.get_corpus_mean(MODEL)
    np.testing.assert_allclose(mean, np.stack([after["a"], after["b"]]).mean(axis=0))
    assert count == 3  # rows, the superseded one included

    dense = embedding_store.dense_provenance(MODEL)
    assert dense["item_id"].tolist() == ["a", "b"]
    assert dense["annotation_version"].tolist() == ["av_ref", "av_ref"]
    assert dense["row"].tolist() == [2, 1] and set(dense["doc_variant"]) == {"h"}
    # Unchanged versions: nothing more to embed.
    assert embeddings.embed_pending()["embedded"] == 0


def test_dense_rebuild_from_scratch_picks_the_same_winner(store):
    _save_tables([_row("a", "av_one")])
    embeddings.embed_pending()
    _save_tables([_row("a", "av_two", video_story="Another story altogether, longer.")])
    embeddings.embed_pending()
    want = embeddings.load_embeddings(model=MODEL)[1][0]
    # Both shards compacted in one go, in file-name order (not time order).
    manifest = embedding_store.ensure_dense_store(MODEL)
    assert manifest["n_rows"] == 2 and manifest["n_live"] == 1
    index = embedding_store.load_index(MODEL, with_provenance=True)
    assert index.annotation_versions.to_pylist() == ["av_two"]
    rows, _ = index.lookup(["a"])
    np.testing.assert_array_equal(embedding_store.read_vectors(MODEL, rows, index)[0], want)
    mean, _, _ = embedding_store.get_corpus_mean(MODEL)
    np.testing.assert_allclose(mean, want)


def test_vector_without_recorded_version_is_not_stale(store, monkeypatch):
    from fyp.core.fyp_config import fyp_cf

    monkeypatch.setitem(fyp_cf["embedding"], "doc_variant", "v1")
    _save_tables([_row("a", "av_ref")])
    _legacy_shard(["a"])
    assert embeddings.embed_pending()["embedded"] == 0


def test_each_variant_has_its_own_sidecar_files(store):
    _save_tables([_row("a")])
    _legacy_shard(["a"])
    embedding_store.ensure_dense_store(MODEL)  # readers are on v1
    embeddings.embed_pending()  # builds h and switches
    embedding_store.ensure_dense_store(MODEL)
    files = set(data_io.listdir(storage_location="recoded"))
    assert f"embedding_dense_manifest__{MODEL}.json" in files
    assert f"embedding_dense_manifest__{MODEL}__doc-h.json" in files
    assert f"embedding_corpus_mean__{MODEL}__doc-h.json" in files
    assert embedding_store.load_index(MODEL, "v1").doc_variant == "v1"
    assert embedding_store.load_index(MODEL).doc_variant == "h"
