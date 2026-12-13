"""Random-access dense sidecar over the append-only embedding shard store.

The parquet shards (``recoded/video_embeddings__*.parquet``) are the source of
truth but are unsuitable for batch-scoped access: each is a single row group
whose item ids span the whole id space, so reading any subset decodes every
shard in full (~7.7 GB per read at 2.5M vectors). This module maintains a pure
**derived cache** per scope — one embedding model and one document variant
(the text the vectors were built from; see :mod:`fyp.analysis.embeddings`).
``<model>`` in the file names below is the model id for the original "v1"
text and ``<model>__doc-<variant>`` for any other, so each variant has its own
sidecar and the original one keeps its files:

* ``embedding_dense__<model>__part<k>.f16`` — raw little-endian float16 rows,
  byte-identical to what the shards store, **one part per compacted shard** in
  compaction order. Parts are immutable; growth is new parts only (GCS blobs
  are not appendable, and 1:1 shard↔part keeps the append O(new)).
* ``embedding_dense_index__<model>.parquet`` — sorted ``item_id`` → global
  ``row``, with the ``annotation_version`` the vector's text was built from
  and the vector's ``created_ns``. When an item id has several stored rows
  (embedded again after its annotation changed version) the NEWEST wins, the
  same winner ``embeddings.load_embeddings`` picks; superseded rows stay in
  their part but are no longer indexed.
* ``embedding_dense_manifest__<model>.json`` — compacted-shard list with a
  size+mtime fingerprint, part boundaries, and the running float64 vector sum
  over the indexed rows (so the exact corpus mean is available without a
  second pass).

Row vectors are read back via :func:`read_vectors`: ``np.memmap`` in local
mode (RSS = touched pages), coalesced ranged reads in GCS mode — never
``local_copy()``, whose temp dir is memory-backed on Cloud Run.

The manifest's corpus mean is persisted through :func:`save_corpus_mean` with
a ``store_fingerprint`` stamp; :func:`load_corpus_mean` refuses a mean whose
fingerprint no longer matches the shard set, which is the guard that keeps a
batched consumer from ever centring on a stale mean.
"""

import hashlib
import json
import os
import shutil
import tempfile
import time
from dataclasses import dataclass

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc

import fyp.core.data_io as data_io
from fyp.analysis import embedding_correction, embeddings
from fyp.core.logging_setup import get_logger

logger = get_logger(__name__)

STORE_LOCATION = embeddings.STORE_LOCATION
DENSE_BLOB_PREFIX = "embedding_dense__"
DENSE_INDEX_PREFIX = "embedding_dense_index__"
DENSE_MANIFEST_PREFIX = "embedding_dense_manifest__"
CORPUS_MEAN_PREFIX = "embedding_corpus_mean__"

# GCS mode: ranged reads whose byte gap is at most this are merged into one
# request (over-reading the gap). At the corpus's measured ~6% batch density
# most neighbours coalesce; raise to trade bytes for request count.
DEFAULT_COALESCE_BYTES = 65_536


def _safe_model(model: str) -> str:
    """Filesystem-safe form of a model id (mirrors the corpus-mean naming)."""
    return "".join(c if (c.isalnum() or c in "._-") else "_" for c in model)


def _variant(model: str, doc_variant: str | None) -> str:
    """``doc_variant``, or the variant readers get for ``model`` when None."""
    return embeddings._resolve_scope(model, doc_variant)[1]


def _scope_key(model: str, doc_variant: str | None = None) -> str:
    """Filesystem-safe name of one scope's sidecar files.

    The original text keeps the bare model id, so sidecars built before
    variants existed stay valid; any other variant appends ``__doc-<variant>``.
    """
    doc_variant = _variant(model, doc_variant)
    if doc_variant == embeddings.LEGACY_DOC_VARIANT:
        return _safe_model(model)
    return f"{_safe_model(model)}__doc-{doc_variant}"


def _manifest_filename(model: str, doc_variant: str | None = None) -> str:
    return f"{DENSE_MANIFEST_PREFIX}{_scope_key(model, doc_variant)}.json"


def _index_filename(model: str, doc_variant: str | None = None) -> str:
    return f"{DENSE_INDEX_PREFIX}{_scope_key(model, doc_variant)}.parquet"


def _part_filename(model: str, k: int, doc_variant: str | None = None) -> str:
    return f"{DENSE_BLOB_PREFIX}{_scope_key(model, doc_variant)}__part{k:04d}.f16"


def corpus_mean_filename(model: str, doc_variant: str | None = None) -> str:
    """Per-scope corpus-mean cache filename (shared with session_explorer)."""
    return f"{CORPUS_MEAN_PREFIX}{_scope_key(model, doc_variant)}.json"


def _active_variant() -> str:
    """The variant readers get for the active embedding model."""
    return embeddings._resolve_scope(None, None)[1]


def shard_entries(doc_variant: str | None = None) -> list[tuple[str, int, float]]:
    """One document variant's shard set as sorted ``(name, size, mtime)`` triples.

    ``doc_variant`` None means the variant readers get for the active model.
    Shards of other variants are not part of the set, so vectors being built
    from a new text do not disturb anything derived from the current one.

    What :func:`store_fingerprint` hashes, exposed so a consumer can record
    the set it was built against and later tell an append (every old triple
    still present, new ones added) from a rewrite. The shard store is
    append-only by contract, so a changed or vanished triple means a compaction
    or a rebuild — either way, everything derived from it must be redone.
    """
    doc_variant = doc_variant or _active_variant()
    entries = []
    for shard in sorted(embeddings._list_shards(doc_variant)):
        st = data_io.stat(storage_location=STORE_LOCATION, filename=shard)
        if st is not None:
            entries.append((shard, int(st.get("size", 0)), float(st.get("mtime", 0.0))))
    return entries + _corrections_entries(doc_variant)


def _corrections_entries(doc_variant: str) -> list[tuple[str, int, float]]:
    """The corrections stored for a variant, as one more entry of its shard set.

    Readers get corrected vectors (:mod:`fyp.analysis.embedding_correction`),
    so storing a correction changes what every consumer reads exactly as a
    rewritten shard would. Counting it as part of the set makes the
    fingerprint move, and a consumer comparing entry lists sees a rewrite,
    not an append. With no correction stored there is no entry, and the
    fingerprint is what it always was.
    """
    stamp = embedding_correction.state(doc_variant)
    return [(f"corrections:{stamp}", 0, 0.0)] if stamp else []


def fingerprint_of(entries) -> str:
    """The fingerprint :func:`store_fingerprint` would give for ``entries``."""
    normalised = [(str(e[0]), int(e[1]), float(e[2])) for e in entries]
    payload = json.dumps(normalised, sort_keys=True).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def store_fingerprint(doc_variant: str | None = None) -> str:
    """Fingerprint of one variant's shard set: sha256 over sorted (name, size, mtime).

    Scoped to the document variant (None = the variant readers get), because a
    variant's shards are told apart by file name. Within a variant it is
    model-independent by design — shards are shared across models (rows carry
    per-row ``model`` stamps), so any change to the variant's shard set
    conservatively invalidates every model's derived state. Switching readers
    to another variant changes the fingerprint, which is what makes every
    consumer rebuild.
    """
    return fingerprint_of(shard_entries(doc_variant))


def save_corpus_mean(
    model: str,
    mean: np.ndarray,
    count: int,
    store_fp: str | None = None,
    doc_variant: str | None = None,
) -> None:
    """Persist the corpus mean for one scope (optionally fingerprint-stamped).

    Args:
        model: Embedding model id the mean was computed over.
        mean: The ``(d,)`` mean vector.
        count: Number of vectors the mean was computed over (provenance).
        store_fp: The shard-set fingerprint the mean corresponds to; None
            (legacy writers) omits the stamp, and a fingerprint-validating
            reader will then refuse the payload.
        doc_variant: Document variant; None = the one readers get.
    """
    doc_variant = _variant(model, doc_variant)
    payload = {
        "model": model,
        "doc_variant": doc_variant,
        "dim": int(mean.shape[0]),
        "count": int(count),
        "mean": [float(v) for v in mean],
    }
    if store_fp is not None:
        payload["store_fingerprint"] = store_fp
    data_io.save_json(
        data=payload,
        storage_location=STORE_LOCATION,
        filename=corpus_mean_filename(model, doc_variant),
    )


def load_corpus_mean(
    model: str, expected_fp: str | None = None, doc_variant: str | None = None
) -> np.ndarray | None:
    """Load the cached corpus mean for one scope, or None when absent/stale.

    Args:
        model: Embedding model id.
        expected_fp: When given, the payload must carry a matching
            ``store_fingerprint`` — a missing or different stamp returns None
            (stale mean; recompute). A stale mean silently changes every
            downstream cosine distance, so validation is not optional for
            batched consumers.
        doc_variant: Document variant; None = the one readers get.

    Returns:
        The ``(d,)`` float64 mean, or None.
    """
    fname = corpus_mean_filename(model, doc_variant)
    if not data_io.exists(storage_location=STORE_LOCATION, filename=fname):
        return None
    payload = data_io.load_json(storage_location=STORE_LOCATION, filename=fname)
    if not payload or payload.get("model") != model or not payload.get("mean"):
        return None
    if expected_fp is not None and payload.get("store_fingerprint") != expected_fp:
        return None
    return np.asarray(payload["mean"], dtype=np.float64)


class CorpusMeanDrift(RuntimeError):
    """The shard store changed under a consumer pinned to one corpus mean."""


@dataclass
class DenseIndex:
    """In-memory handle on one scope's dense sidecar.

    The only O(corpus) state a batched consumer holds: the sorted id array +
    int32 rows (~27 bytes/vector — 220x smaller than the float32 matrix).
    ``n_rows`` counts every compacted row, superseded ones included (it is
    the next free global row); ``len(ids)`` is the number of videos.
    """

    model: str
    dim: int
    n_rows: int
    ids: pa.Array  # sorted item_ids
    rows: np.ndarray  # int32 global rows, aligned with ids
    parts: list  # [{"filename", "start_row", "rows"}, ...]
    store_fp: str
    doc_variant: str = embeddings.LEGACY_DOC_VARIANT
    # Aligned with ids when loaded with provenance (load_index(...,
    # with_provenance=True)): the annotation version each vector's text was
    # built from (null = stored before versions were recorded).
    annotation_versions: pa.Array | None = None
    _sorted_rows: np.ndarray | None = None

    def live_rows_in(self, start: int, stop: int) -> np.ndarray:
        """The indexed (current) global rows in ``[start, stop)``, ascending.

        A part can hold rows a newer vector of the same video has superseded;
        these are the ones readers can still be asked for.
        """
        if self._sorted_rows is None:
            self._sorted_rows = np.sort(self.rows.astype(np.int64))
        lo, hi = np.searchsorted(self._sorted_rows, [start, stop])
        return self._sorted_rows[lo:hi]

    def lookup(self, item_ids) -> tuple[np.ndarray, np.ndarray]:
        """Map item ids to global rows.

        Args:
            item_ids: Iterable of item ids (stringified for matching).

        Returns:
            ``(rows, found)`` — int64 global rows (only for found ids, in
            input order) and a boolean mask aligned to the input.
        """
        query = pa.array([str(i) for i in item_ids], type=pa.string())
        pos = pc.index_in(query, value_set=self.ids).fill_null(-1)
        pos_np = pos.to_numpy(zero_copy_only=False).astype(np.int64)
        found = pos_np >= 0
        return self.rows[pos_np[found]].astype(np.int64), found


def load_manifest(model: str, doc_variant: str | None = None) -> dict | None:
    """Load one scope's dense-store manifest, or None when absent."""
    fname = _manifest_filename(model, doc_variant)
    if not data_io.exists(storage_location=STORE_LOCATION, filename=fname):
        return None
    manifest = data_io.load_json(storage_location=STORE_LOCATION, filename=fname)
    return manifest if isinstance(manifest, dict) else None


def load_index(
    model: str, doc_variant: str | None = None, with_provenance: bool = False
) -> DenseIndex | None:
    """Load one scope's id → row index plus part layout.

    Args:
        model: Embedding model id.
        doc_variant: Document variant; None = the one readers get.
        with_provenance: Also load each vector's ``annotation_version`` into
            :attr:`DenseIndex.annotation_versions` (aligned with ``ids``), for
            a consumer that treats vectors differently by annotation version.

    Returns:
        A :class:`DenseIndex`, or None when the dense store is not built.
    """
    doc_variant = _variant(model, doc_variant)
    manifest = load_manifest(model, doc_variant)
    if manifest is None or manifest.get("dim") is None:
        return None
    columns = ["item_id", "row"] + ([embeddings.ANNOTATION_VERSION_COL] if with_provenance else [])
    idx_df = data_io.load_parquet_selective(
        storage_location=STORE_LOCATION,
        filename=_index_filename(model, doc_variant),
        columns=columns,
    )
    if idx_df is None:
        return None
    ids = pa.array(idx_df["item_id"].astype(str).tolist(), type=pa.string())
    rows = idx_df["row"].to_numpy(dtype=np.int32)
    versions = None
    if with_provenance:
        if embeddings.ANNOTATION_VERSION_COL in idx_df.columns:
            versions = pa.array(
                idx_df[embeddings.ANNOTATION_VERSION_COL].astype("string").to_numpy(dtype=object),
                type=pa.string(),
                from_pandas=True,
            )
        else:
            versions = pa.nulls(len(idx_df), type=pa.string())
    return DenseIndex(
        model=model,
        dim=int(manifest["dim"]),
        n_rows=int(manifest["n_rows"]),
        ids=ids,
        rows=rows,
        parts=list(manifest.get("parts", [])),
        store_fp=str(manifest.get("store_fingerprint", "")),
        doc_variant=doc_variant,
        annotation_versions=versions,
    )


def dense_provenance(model: str | None = None, doc_variant: str | None = None) -> pd.DataFrame:
    """Where each vector of the dense store came from, one row per video.

    The dense-store counterpart of :func:`embeddings.embedding_provenance`:
    the same videos and versions, plus each vector's global ``row`` in the
    dense parts, so a step that works on the dense store can treat vectors
    by the annotation version their text was built from.

    Args:
        model: Embedding model id; None = the active backend's.
        doc_variant: Document variant; None = the one readers get.

    Returns:
        A frame with ``item_id`` (sorted), ``row``, ``annotation_version`` (NA
        when stored before versions were recorded, "" when the annotation
        carried none) and ``doc_variant``. Empty when no dense store exists.
    """
    model, doc_variant = embeddings._resolve_scope(model, doc_variant)
    index = load_index(model, doc_variant, with_provenance=True)
    n = 0 if index is None else len(index.ids)
    return pd.DataFrame(
        {
            "item_id": pd.array(index.ids.to_pylist() if n else [], dtype="string[pyarrow]"),
            "row": pd.array(index.rows if n else [], dtype="int32[pyarrow]"),
            embeddings.ANNOTATION_VERSION_COL: pd.array(
                index.annotation_versions.to_pylist() if n else [], dtype="string[pyarrow]"
            ),
            "doc_variant": pd.array([doc_variant] * n, dtype="string[pyarrow]"),
        }
    )


def _shard_state(doc_variant: str) -> list[dict]:
    """Current (name, size, mtime, ...) state of a variant's shards, sorted by name."""
    out = []
    for shard in sorted(embeddings._list_shards(doc_variant)):
        st = data_io.stat(storage_location=STORE_LOCATION, filename=shard)
        if st is not None:
            out.append(
                {
                    "name": shard,
                    "size": int(st.get("size", 0)),
                    "mtime": float(st.get("mtime", 0.0)),
                }
            )
    return out


def _load_shard_for_scope(shard: str, model: str, doc_variant: str):
    """One shard's rows for a scope (possibly empty).

    Returns:
        ``(item_ids, float16 matrix, annotation_versions, created_ns)`` — the
        last two aligned with the ids: the annotation version each vector's
        text was built from (NA when unstamped) and its ``created_at`` as
        int64 nanoseconds. ``([], None, [], [])`` when the shard holds nothing
        for the scope.
    """
    df = data_io.load_parquet_selective(
        storage_location=STORE_LOCATION,
        filename=shard,
        columns=[
            "item_id",
            "embedding",
            "model",
            "doc_variant",
            embeddings.ANNOTATION_VERSION_COL,
            "created_at",
        ],
    )
    if df is None or len(df) == 0:
        return [], None, [], []
    mask = embeddings._scope_mask(df, model, doc_variant).to_numpy(dtype=bool)
    if not mask.any():
        return [], None, [], []
    ids = df["item_id"].astype(str).to_numpy(dtype=object)[mask].tolist()
    if embeddings.ANNOTATION_VERSION_COL in df.columns:
        versions = df[embeddings.ANNOTATION_VERSION_COL].astype("string").to_numpy(dtype=object)
    else:
        versions = np.full(len(df), pd.NA, dtype=object)
    created_ns = embeddings._created_ns(df)
    # Unpacked in slices into one float16 matrix: a joined-vector shard holds
    # 100,000 rows of 2,816 numbers, and filtering the binary column whole
    # would copy all of it (decision 0035).
    column = getattr(df["embedding"].array, "_pa_array", None)
    if column is None:
        column = pa.chunked_array([pa.array(df["embedding"].tolist(), type=pa.large_binary())])
    keep = np.flatnonzero(mask)
    probe = embeddings.decode_embeddings_arrow(column.slice(int(keep[0]), 1), dtype=np.float16)
    mat = np.empty((len(keep), probe.shape[1]), dtype=np.float16)
    for lo in range(0, len(df), UNPACK_SLICE_ROWS):
        hi = min(len(df), lo + UNPACK_SLICE_ROWS)
        sel = mask[lo:hi]
        if not sel.any():
            continue
        block = embeddings.decode_embeddings_arrow(column.slice(lo, hi - lo), dtype=np.float16)
        first = int(mask[:lo].sum())
        n_sel = int(sel.sum())
        mat[first : first + n_sel] = block if n_sel == hi - lo else block[sel]
        del block
    del df, column
    return ids, mat, versions[mask], created_ns[mask]


# Rows unpacked from a shard at a time (see _load_shard_for_scope).
UNPACK_SLICE_ROWS = 16_384
# A dense part whose shard was retired (every row in it superseded) is kept
# this long after it leaves the manifest, so a reader still holding the older
# index can finish; the next build after that deletes the file.
RETIRED_PART_GRACE_S = 6 * 3600

_INDEX_COLUMNS = ["item_id", "row", embeddings.ANNOTATION_VERSION_COL, "created_ns"]
# Superseded rows are read back in blocks of this many to take them out of the
# running vector sum (float64, so a block is rows x dim x 8 bytes).
_SUPERSEDED_BLOCK = 4096


def _drop_retired_parts(manifest: dict, log, now: float | None = None) -> bool:
    """Delete the retired parts whose grace period is over; True when any went."""
    now = time.time() if now is None else now
    retired = list(manifest.get("retired_parts", []))
    due = [r for r in retired if now - float(r.get("retired_at", 0.0)) >= RETIRED_PART_GRACE_S]
    if not due:
        return False
    for r in due:
        data_io.remove(storage_location=STORE_LOCATION, filename=r["filename"])
    manifest["retired_parts"] = [r for r in retired if r not in due]
    log(f"[DENSE] deleted {len(due)} retired part(s)")
    return True


def ensure_dense_store(
    model: str, reporter=None, doc_variant: str | None = None, _rebuild: bool = False
) -> dict:
    """Build or extend one scope's dense sidecar; idempotent and O(new shards).

    Compares the manifest's compacted-shard list against the store. Fresh →
    no-op. New shards only (every compacted shard still present with the same
    size+mtime) → append one part per new shard. A compacted shard that
    vanished because it was retired (every row in it superseded by a newer
    row of the same video, see :func:`fyp.analysis.embedding_mix.retire_superseded`)
    → its part leaves the manifest and is deleted after
    :data:`RETIRED_PART_GRACE_S`; nothing is rebuilt. A compacted shard
    changed, or one vanished while it still held a video's current row → full
    rebuild with a loud warning (the shard store is meant to be append-only;
    a mutated shard means that invariant broke).

    Also maintains the manifest's running float64 vector sum and persists the
    exact corpus mean via :func:`save_corpus_mean`, fingerprint-stamped. The
    sum and the mean cover the indexed rows only: when a video is embedded
    again, its older vector is taken out of the sum as its newer one comes in.

    Args:
        model: Embedding model id.
        reporter: Optional status reporter for progress logs.
        doc_variant: Document variant; None = the one readers get.

    Returns:
        The up-to-date manifest dict.
    """

    def _log(msg: str) -> None:
        if reporter is not None:
            reporter.log(msg)
        else:
            logger.info(msg)

    doc_variant = _variant(model, doc_variant)
    label = (
        model if doc_variant == embeddings.LEGACY_DOC_VARIANT else f"{model} (text {doc_variant})"
    )
    index_file = _index_filename(model, doc_variant)
    current = _shard_state(doc_variant)
    corrections = _corrections_entries(doc_variant)
    corrections_stamp = corrections[0][0] if corrections else None
    scope = embedding_correction.scope_of(model, doc_variant)
    fp = fingerprint_of([(s["name"], s["size"], s["mtime"]) for s in current] + corrections)
    manifest = load_manifest(model, doc_variant)

    if manifest is not None and manifest.get("store_fingerprint") == fp:
        if _drop_retired_parts(manifest, _log):
            data_io.save_json(
                data=manifest,
                storage_location=STORE_LOCATION,
                filename=_manifest_filename(model, doc_variant),
            )
        return manifest

    compacted = list(manifest.get("compacted_shards", [])) if manifest else []
    current_by_name = {s["name"]: s for s in current}
    vanished = [c for c in compacted if c["name"] not in current_by_name]
    changed = [
        c
        for c in compacted
        if c["name"] in current_by_name
        and (
            current_by_name[c["name"]]["size"] != c["size"]
            or current_by_name[c["name"]]["mtime"] != c["mtime"]
        )
    ]
    intact = not vanished and not changed

    # Parts hold corrected vectors, so a correction stored or changed since
    # they were written means writing them all again from the shards.
    recorrect = manifest is not None and manifest.get("corrections") != corrections_stamp
    # Vanished shards alone may be retired ones: carry on appending, and check
    # below that none of them held a current row.
    retiring = manifest is not None and vanished and not changed and not recorrect and not _rebuild
    if manifest is None or (not intact and not retiring) or recorrect or _rebuild:
        if recorrect and intact:
            _log(
                f"[DENSE] {label}: the stored corrections changed; rebuilding the dense "
                f"store from the shards."
            )
        elif manifest is not None:
            logger.warning(
                f"[DENSE] {label}: a compacted shard changed or vanished — the "
                f"shard store is append-only, so this should not happen. "
                f"Rebuilding the dense store from scratch."
            )
        for part in (manifest or {}).get("parts", []) + (manifest or {}).get("retired_parts", []):
            data_io.remove(storage_location=STORE_LOCATION, filename=part["filename"])
        manifest = {
            "model": model,
            "doc_variant": doc_variant,
            "dim": None,
            "n_rows": 0,
            "n_live": 0,
            "parts": [],
            "compacted_shards": [],
            "mean_sum": None,
        }
        compacted = []

        vanished = []
    vanished_names = {c["name"] for c in vanished}
    compacted = [c for c in compacted if c["name"] not in vanished_names]
    # Global row ranges of the retired shards' parts.
    retired_ranges = [
        (int(c["start_row"]), int(c["start_row"]) + int(c["rows"]))
        for c in vanished
        if c.get("rows") and c.get("start_row") is not None
    ]
    written_parts: list[str] = []

    done_names = {c["name"] for c in compacted}
    new_shards = [s for s in current if s["name"] not in done_names]

    n_rows = int(manifest["n_rows"])
    # Manifests written before superseded rows were tracked summed every row.
    n_live = int(manifest.get("n_live", n_rows))
    dim = manifest["dim"]
    mean_sum = (
        np.asarray(manifest["mean_sum"], dtype=np.float64) if manifest.get("mean_sum") else None
    )
    parts = list(manifest["parts"])
    id_frames = []
    next_part = (
        max(
            (
                int(p["filename"].rsplit("part", 1)[1].split(".")[0])
                for p in parts + list(manifest.get("retired_parts", []))
            ),
            default=-1,
        )
        + 1
    )

    for state in new_shards:
        shard = state["name"]
        ids, mat, versions, created_ns = _load_shard_for_scope(shard, model, doc_variant)
        entry = dict(state)
        entry["rows"] = len(ids)
        if ids:
            if dim is None:
                dim = int(mat.shape[1])
            elif mat.shape[1] != dim:
                raise ValueError(
                    f"[DENSE] {label}: shard '{shard}' has dim {mat.shape[1]}, "
                    f"store has {dim} — refusing to mix widths."
                )
            # Before the part is written and before the sum: both must hold
            # what readers get.
            mat, corrected = embedding_correction.correct_stored(mat, versions, scope)
            if corrected.get("corrected"):
                _log(f"[DENSE] {label}: corrected in {shard}: {corrected['corrected']}")
            part_name = _part_filename(model, next_part, doc_variant)
            data_io.save_bytes(
                data=mat.tobytes(), storage_location=STORE_LOCATION, filename=part_name
            )
            written_parts.append(part_name)
            parts.append({"filename": part_name, "start_row": n_rows, "rows": len(ids)})
            entry["start_row"] = n_rows
            id_frames.append(
                pd.DataFrame(
                    {
                        "item_id": ids,
                        "row": np.arange(n_rows, n_rows + len(ids), dtype=np.int32),
                        embeddings.ANNOTATION_VERSION_COL: versions,
                        "created_ns": created_ns,
                    }
                )
            )
            s = mat.sum(axis=0, dtype=np.float64)
            mean_sum = s if mean_sum is None else mean_sum + s
            n_rows += len(ids)
            n_live += len(ids)
            next_part += 1
            _log(f"[DENSE] {label}: compacted {shard} ({len(ids):,} rows)")
        compacted.append(entry)
        del mat

    # Index: existing rows + new, one row per item_id — the newest vector wins
    # (embeddings.latest_row_mask, the rule load_embeddings applies), sorted
    # by item_id.
    if (
        id_frames
        or vanished
        or manifest.get("n_rows", 0) != n_rows
        or not data_io.exists(storage_location=STORE_LOCATION, filename=index_file)
    ):
        old_idx = None
        if manifest.get("n_rows", 0) and data_io.exists(
            storage_location=STORE_LOCATION, filename=index_file
        ):
            old_idx = data_io.load_parquet_selective(
                storage_location=STORE_LOCATION, filename=index_file, columns=_INDEX_COLUMNS
            )
            # An index written before provenance was kept has ids and rows only.
            old_idx = pd.DataFrame(
                {
                    "item_id": old_idx["item_id"].astype(str).to_numpy(dtype=object),
                    "row": old_idx["row"].to_numpy(dtype=np.int32),
                    embeddings.ANNOTATION_VERSION_COL: (
                        old_idx[embeddings.ANNOTATION_VERSION_COL]
                        .astype("string")
                        .to_numpy(dtype=object)
                        if embeddings.ANNOTATION_VERSION_COL in old_idx.columns
                        else np.full(len(old_idx), pd.NA, dtype=object)
                    ),
                    "created_ns": (
                        old_idx["created_ns"].to_numpy(dtype=np.int64)
                        if "created_ns" in old_idx.columns
                        else np.full(len(old_idx), np.iinfo(np.int64).min, dtype=np.int64)
                    ),
                }
            )
        frames = ([old_idx] if old_idx is not None else []) + id_frames
        if frames:
            idx = pd.concat(frames, ignore_index=True)
            # Rows are numbered in compaction order, so sorting on them gives
            # latest_row_mask its tie-break: the later-compacted row wins.
            idx = idx.sort_values("row", kind="stable").reset_index(drop=True)
            keep = embeddings.latest_row_mask(
                idx["item_id"].to_numpy(dtype=object), idx["created_ns"].to_numpy(dtype=np.int64)
            )
            if retired_ranges:
                kept_rows = idx.loc[keep, "row"].to_numpy(dtype=np.int64)
                if any(((kept_rows >= lo) & (kept_rows < hi)).any() for lo, hi in retired_ranges):
                    # A vanished shard still held a video's current row: it was
                    # not a retirement. Undo this call's parts and rebuild.
                    logger.warning(
                        f"[DENSE] {label}: a vanished shard still held current vectors; "
                        f"rebuilding the dense store from scratch."
                    )
                    for name in written_parts:
                        data_io.remove(storage_location=STORE_LOCATION, filename=name)
                    return ensure_dense_store(
                        model, reporter=reporter, doc_variant=doc_variant, _rebuild=True
                    )
            superseded = idx.loc[~keep, "row"].to_numpy(dtype=np.int64)
            if len(superseded) and mean_sum is not None:
                # Take the superseded vectors out of the running sum, so the
                # corpus mean stays the mean of the vectors readers get.
                handle = DenseIndex(
                    model=model,
                    dim=int(dim),
                    n_rows=n_rows,
                    ids=pa.array([], type=pa.string()),
                    rows=np.empty(0, dtype=np.int32),
                    parts=parts,
                    store_fp=fp,
                    doc_variant=doc_variant,
                )
                for start in range(0, len(superseded), _SUPERSEDED_BLOCK):
                    block = read_vectors(
                        model, superseded[start : start + _SUPERSEDED_BLOCK], handle
                    )
                    mean_sum = mean_sum - block.sum(axis=0, dtype=np.float64)
                n_live -= len(superseded)
                _log(
                    f"[DENSE] {label}: {len(superseded):,} older vector(s) superseded by a "
                    f"newer one for the same video"
                )
            idx = idx[keep].sort_values("item_id", kind="stable")
            idx = idx.astype(
                {
                    "item_id": "string[pyarrow]",
                    "row": "int32[pyarrow]",
                    embeddings.ANNOTATION_VERSION_COL: "string[pyarrow]",
                    "created_ns": "int64[pyarrow]",
                }
            )
            data_io.save_parquet(
                df=idx.reset_index(drop=True), storage_location=STORE_LOCATION, filename=index_file
            )

    # The retired shards' parts leave the manifest now, and their files go
    # after the grace period (a reader may still hold the older index).
    retired_parts = list(manifest.get("retired_parts", []))
    if retired_ranges:
        starts = {lo for lo, _ in retired_ranges}
        now = time.time()
        retired_parts += [
            {"filename": p["filename"], "retired_at": now}
            for p in parts
            if int(p["start_row"]) in starts
        ]
        parts = [p for p in parts if int(p["start_row"]) not in starts]
        _log(f"[DENSE] {label}: {len(vanished)} retired shard(s) left the store")
    manifest["retired_parts"] = retired_parts
    _drop_retired_parts(manifest, _log)

    manifest.update(
        {
            "model": model,
            "doc_variant": doc_variant,
            "dim": int(dim) if dim is not None else None,
            "n_rows": n_rows,
            "n_live": n_live,
            "parts": parts,
            "compacted_shards": compacted,
            "mean_sum": [float(v) for v in mean_sum] if mean_sum is not None else None,
            "store_fingerprint": fp,
            "corrections": corrections_stamp,
            "built_at": pd.Timestamp.now(tz="UTC").isoformat(),
        }
    )
    data_io.save_json(
        data=manifest,
        storage_location=STORE_LOCATION,
        filename=_manifest_filename(model, doc_variant),
    )

    if mean_sum is not None and n_live:
        save_corpus_mean(model, mean_sum / n_live, n_live, store_fp=fp, doc_variant=doc_variant)
    _log(
        f"[DENSE] {label}: dense store up to date — {n_live:,} videos in {n_rows:,} rows, "
        f"{len(parts)} part(s), dim={dim}"
    )
    return manifest


def _dense_cache_dir() -> str:
    """Root of the per-machine dense-part cache (see :func:`_cached_part_path`)."""
    return os.environ.get("FYP_DENSE_CACHE_DIR") or os.path.join(
        tempfile.gettempdir(), "fyp_dense_cache"
    )


# Rows fetched per ranged read when a part's current rows are cached.
CACHE_SLICE_ROWS = 16_384


def _fetch_live_rows(filename: str, live_local: np.ndarray, dim: int, fh) -> None:
    """Write one part's current rows to ``fh``, read by range in slices.

    Only the rows the index points at are fetched, so the cache never holds a
    superseded vector, and at most :data:`CACHE_SLICE_ROWS` rows are in memory.
    """
    row_bytes = dim * 2
    for lo in range(0, len(live_local), CACHE_SLICE_ROWS):
        chunk = live_local[lo : lo + CACHE_SLICE_ROWS]
        buf = np.empty((len(chunk), dim), dtype=np.float16)
        _read_part_ranged(
            filename, chunk, np.arange(len(chunk)), buf, row_bytes, dim, DEFAULT_COALESCE_BYTES
        )
        fh.write(buf.tobytes())
        del buf


# Below this share of a part's rows, a ranged read is cheaper than caching the
# part, and the cache is skipped for that part on that call. Measured: a
# one-collection sessions refresh wanted 3,299 vectors — ~0.5% of
# each of 34 parts — and the cache pulled 1.4 GB in 21 s to serve ~10 MB; the
# link's actual segmentation took 2 s. A full-rebuild link 0 sits at ~1.3%
# (10k vectors over ~40 parts) and stays on the cache path, so the 7-minute
# rebuild is unchanged. A part already in the cache is always used regardless.
CACHE_MIN_PART_DENSITY = 0.01


def _cache_file(scope_key: str, part: dict, store_fp: str) -> tuple[str, str]:
    root = os.path.join(_dense_cache_dir(), scope_key, (store_fp or "nofp")[:16])
    return root, os.path.join(root, f"{part['filename']}.live")


def _cached_part_if_present(scope_key: str, part: dict, store_fp: str, n_live: int, dim: int):
    """Local path of a part's cached current rows if the cache holds them intact, else None.

    The presence probe :func:`_cached_part_path` uses before fetching, split
    out so :func:`read_vectors` can prefer a warm part without triggering a
    fetch for a cold one.
    """
    _, path = _cache_file(scope_key, part, store_fp)
    if os.path.exists(path) and os.path.getsize(path) == n_live * dim * 2:
        return path
    return None


def _cached_part_path(
    scope_key: str, part: dict, store_fp: str, live_local: np.ndarray, dim: int
) -> str:
    """Local path of one part's current rows, fetching them into the cache if absent.

    Why a cache exists next to the ranged reads: a sessions link asks for
    3-15% of the corpus rows scattered over every part, and at that density
    the coalesced ranges cover nearly the whole store — ~30 s per link
    however small the batch (measured). A task-runner instance serves many
    links in a row, so paying that once per instance and memory-mapping
    thereafter takes the phase to ~0 for every later link.

    The cache holds each part's current rows only (the rows the index points
    at, in row order), never the rows a newer vector superseded, so it is the
    size of one vector per video however often vectors were made again
    (decision 0035).

    Layout: ``<cache>/<scope key>/<fingerprint>/<part filename>.live`` (the
    scope key is the model id, plus the document variant when not "v1"). The
    index is fixed for a store fingerprint, so a present file of the right
    size is trusted; other fingerprints' directories for the scope are
    evicted so the cache holds one store at a time. Fetches go to a temp file
    and are renamed into place, so a concurrent reader never sees a partial
    file.
    """
    path = _cached_part_if_present(scope_key, part, store_fp, len(live_local), dim)
    if path is not None:
        return path
    root, path = _cache_file(scope_key, part, store_fp)
    os.makedirs(root, exist_ok=True)
    t0 = time.perf_counter()
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "wb") as fh:
        _fetch_live_rows(part["filename"], live_local, dim, fh)
    size = os.path.getsize(tmp)
    if size != len(live_local) * dim * 2:
        os.remove(tmp)
        raise OSError(
            f"[DENSE] {part['filename']}: fetched {size} bytes, expected "
            f"{len(live_local) * dim * 2} ({len(live_local)} rows x dim {dim})"
        )
    os.replace(tmp, path)
    logger.info(
        f"[DENSE] cached {len(live_local):,} current rows of {part['filename']} locally "
        f"({size / 1e6:.0f} MB in {time.perf_counter() - t0:.1f}s)"
    )
    # Evict other fingerprints' files for this scope: the store moved on, and
    # the cache lives in memory-backed /tmp on Cloud Run.
    model_root = os.path.join(_dense_cache_dir(), scope_key)
    for entry in os.listdir(model_root):
        if entry != os.path.basename(root):
            shutil.rmtree(os.path.join(model_root, entry), ignore_errors=True)
    return path


def read_vectors(
    model: str,
    rows: np.ndarray,
    index: DenseIndex,
    dtype=np.float32,
    coalesce_bytes: int = DEFAULT_COALESCE_BYTES,
    local_cache: bool = False,
) -> np.ndarray:
    """Fetch specific global rows from the dense store.

    Local mode memory-maps each part (RSS = touched pages); GCS mode issues
    coalesced ranged reads — adjacent requested rows whose byte gap is at most
    ``coalesce_bytes`` share one request, over-reading the gap — unless
    ``local_cache`` is set, in which case each touched part's current rows
    are fetched into the per-machine cache once and memory-mapped (see
    :func:`_cached_part_path`; for dense, many-part reads of current rows
    only).

    Args:
        model: Embedding model id.
        rows: Global row numbers (any order, duplicates allowed).
        index: The scope's :class:`DenseIndex` (for dim + part layout; its
            ``doc_variant`` says which variant's parts these are).
        dtype: Output dtype (vectors are stored float16).
        coalesce_bytes: GCS-mode gap threshold.
        local_cache: GCS mode: serve parts from the current-rows cache.

    Returns:
        ``(len(rows), dim)`` array of ``dtype``, aligned to ``rows`` order.
    """
    rows = np.asarray(rows, dtype=np.int64)
    dim = index.dim
    row_bytes = dim * 2
    out = np.empty((len(rows), dim), dtype=dtype)
    if len(rows) == 0:
        return out
    scope_key = _scope_key(model, index.doc_variant)

    order = np.argsort(rows, kind="stable")
    starts = np.array([p["start_row"] for p in index.parts], dtype=np.int64)
    ends = starts + np.array([p["rows"] for p in index.parts], dtype=np.int64)

    sparse_skipped = 0
    pos = 0
    while pos < len(order):
        row = rows[order[pos]]
        part_i = int(np.searchsorted(ends, row, side="right"))
        if part_i >= len(index.parts) or row < starts[part_i]:
            raise IndexError(f"[DENSE] {model}: row {row} outside all parts")
        part = index.parts[part_i]
        # All requested rows falling in this part (sorted order is contiguous).
        stop = pos
        while stop < len(order) and rows[order[stop]] < ends[part_i]:
            stop += 1
        local = rows[order[pos:stop]] - starts[part_i]
        dest = order[pos:stop]

        primary, _, mode, _ = data_io.resolve_paths(STORE_LOCATION, part["filename"])
        if mode == "gcs" and local_cache:
            # A warm part is free; a cold one is only worth caching when this
            # call wants a real share of it (CACHE_MIN_PART_DENSITY). The cache
            # holds the part's current rows only, so a row is found by its
            # place among them.
            live = index.live_rows_in(int(starts[part_i]), int(ends[part_i])) - starts[part_i]
            at = np.searchsorted(live, local)
            cached_ok = len(live) > 0 and bool(
                (at < len(live)).all() and (live[np.minimum(at, len(live) - 1)] == local).all()
            )
            warm = (
                _cached_part_if_present(scope_key, part, index.store_fp, len(live), dim)
                if cached_ok
                else None
            )
            wanted_share = len(local) / max(1, len(live))
            if cached_ok and (warm is not None or wanted_share >= CACHE_MIN_PART_DENSITY):
                path = warm or _cached_part_path(scope_key, part, index.store_fp, live, dim)
                mm = np.memmap(path, dtype=np.float16, mode="r", shape=(len(live), dim))
                out[dest] = mm[at]
                del mm
                pos = stop
                continue
            sparse_skipped += 1
        if mode == "gcs":
            _read_part_ranged(part["filename"], local, dest, out, row_bytes, dim, coalesce_bytes)
        else:
            mm = np.memmap(primary, dtype=np.float16, mode="r", shape=(part["rows"], dim))
            out[dest] = mm[local]
            del mm
        pos = stop
    if sparse_skipped:
        logger.info(
            f"[DENSE] {model}: {sparse_skipped} part(s) read by range instead of "
            f"cached (each wanted <{CACHE_MIN_PART_DENSITY:.0%} of its rows)."
        )
    return out


def _read_part_ranged(
    filename: str,
    local_rows: np.ndarray,
    dest: np.ndarray,
    out: np.ndarray,
    row_bytes: int,
    dim: int,
    coalesce_bytes: int,
) -> None:
    """Fill ``out[dest]`` from one part via coalesced GCS ranged reads."""
    # Coalesce sorted local rows into runs whose byte gap <= coalesce_bytes.
    runs: list[tuple[int, int]] = []  # (first_row, last_row) inclusive
    run_start = prev = int(local_rows[0])
    for r in local_rows[1:]:
        r = int(r)
        if (r - prev - 1) * row_bytes <= coalesce_bytes:
            prev = r
        else:
            runs.append((run_start, prev))
            run_start = prev = r
    runs.append((run_start, prev))

    ranges = [(first * row_bytes, (last - first + 1) * row_bytes) for first, last in runs]
    blobs = data_io.read_byte_ranges(
        storage_location=STORE_LOCATION, filename=filename, ranges=ranges
    )

    run_i = 0
    first, last = runs[0]
    block = np.frombuffer(blobs[0], dtype=np.float16).reshape(-1, dim)
    for local, d in zip(local_rows, dest):
        local = int(local)
        while local > last:
            run_i += 1
            first, last = runs[run_i]
            block = np.frombuffer(blobs[run_i], dtype=np.float16).reshape(-1, dim)
        out[d] = block[local - first]


def get_corpus_mean(
    model: str, expected_fp: str | None = None, reporter=None, doc_variant: str | None = None
) -> tuple[np.ndarray, int, str]:
    """The validated global corpus mean for one scope.

    Args:
        model: Embedding model id.
        expected_fp: A fingerprint the store must still match — raises
            :class:`CorpusMeanDrift` when the store moved (e.g. an
            embeddings_refresh appended a shard mid-chain).
        reporter: Optional status reporter for a rebuild's progress.
        doc_variant: Document variant; None = the one readers get.

    Returns:
        ``(mean, count, fingerprint)``. ``count`` is the number of rows in
        the dense store (the next free global row), which exceeds the number
        of videos by the superseded rows; the mean covers the videos only.
    """
    doc_variant = _variant(model, doc_variant)
    fp = store_fingerprint(doc_variant)
    if expected_fp is not None and fp != expected_fp:
        raise CorpusMeanDrift(
            f"embedding store changed (fingerprint {expected_fp[:12]} -> "
            f"{fp[:12]}) — the pinned corpus mean no longer matches"
        )
    mean = load_corpus_mean(model, expected_fp=fp, doc_variant=doc_variant)
    if mean is None:
        manifest = ensure_dense_store(model, reporter=reporter, doc_variant=doc_variant)
        if not manifest.get("n_rows") or not manifest.get("mean_sum"):
            raise ValueError(f"[DENSE] {model}: no vectors in store")
        live = int(manifest.get("n_live", manifest["n_rows"]))
        mean = np.asarray(manifest["mean_sum"], dtype=np.float64) / live
    count = (load_manifest(model, doc_variant) or {}).get("n_rows", 0)
    return mean, int(count), fp
