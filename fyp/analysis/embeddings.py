"""Dense semantic embeddings for annotated videos.

Builds one labelled text document per annotated video from the machine
annotation fields (``recoded/machine_annotations_recoded.parquet``) plus a few
scrape metadata fields (``recoded/scrapes_recoded.parquet``), embeds it with
the active embedding backend (see :mod:`fyp.analysis.embedding_backends` —
Gemini by default, or a local Qwen3-Embedding model), and persists the vectors
as append-only sharded parquet files in the ``recoded`` store.

Design notes:
    * Vectors are stored **raw** (not mean-centred). Mean-centring and
      L2-normalisation depend on the whole corpus and belong to the downstream
      analysis/clustering step, so keeping the store raw lets it stay
      append-only and stable as new videos are annotated over time.
    * Storage is **sharded**: each embedding run writes one new shard
      (``video_embeddings__<uuid>.parquet``) holding only its newly-embedded
      rows. This keeps every incremental run O(new items) instead of rewriting
      the full store, and makes the backfill restartable.
    * Each vector is stored as float16 raw bytes in a binary column
      (``dim * 2`` bytes/row) — about half the size of float32 lists and a
      clean round-trip through :mod:`fyp.core.data_io`.
    * The store is **scoped by model and by document variant**: every row
      carries the ``model`` and ``dim`` that produced it and the
      ``doc_variant`` (the text it was built from), and all readers filter to
      one model and one variant. Switching the embedding backend or the text
      therefore re-embeds the corpus into new shards while the old shards
      stay untouched. Shards of the original text ("v1") keep their original
      file names; every other variant has its own file-name prefix, so code
      that predates variants never sees them.
    * Each row also records the ``annotation_version`` of the annotation its
      text was built from. A video whose preferred annotation later changes
      version is embedded again, and readers take the newest row per video.
    * Readers follow the **active** variant, the writer the **build** variant
      (``[embedding] doc_variant``). They differ only while a store built from
      an older text is being replaced: readers stay on the old vectors until
      the new variant covers the corpus, then switch in one step (see
      :func:`active_doc_variant`).
"""

import re
import time
import uuid

import numpy as np
import pandas as pd
import pyarrow as pa

import fyp.core.data_io as data_io
from fyp.analysis import embedding_correction
from fyp.analysis.embedding_backends import active_backend_name, get_backend
from fyp.core.fyp_config import get_config
from fyp.core.logging_setup import get_logger

logger = get_logger(__name__)


# Store layout in the "recoded" named location.
STORE_LOCATION = "recoded"
SHARD_BASE = "video_embeddings"
SHARD_PREFIX = f"{SHARD_BASE}__"  # shards of the original ("v1") text
SHARD_SUFFIX = ".parquet"
# Which variant readers follow, per model, once a store has been switched
# from one text to another (see active_doc_variant / switch_doc_variant).
VARIANT_RECORD_FILE = "embedding_doc_variant.json"
ANNOTATIONS_FILE = "machine_annotations_recoded.parquet"
SCRAPES_FILE = "scrapes_recoded.parquet"

# Annotation columns pulled into each document, and the scrape columns merged
# in by item_id. Three classes of field are deliberately excluded: author
# identity (makes videos cluster by creator), the boilerplate CRA/IA/FA fields
# (heavy LLM boilerplate that fabricates clusters), and content_category — an
# annotation-assigned label that is kept out so it stays an independent
# yardstick for validating the map and a clean colour overlay, rather than a
# circular input the embedding is partly built from.
ANNO_DOC_COLS = [
    "item_id",
    "annotated_ok",
    "video_story",
    "transcript_no_repetitions",
    "objects",
    "text_overlays",
    "main_activity",
    "type_of_story",
    "notable_sounds",
    "background_music",
]
SCRAPE_DOC_COLS = ["item_id", "music_title", "desc_hashtags"]

# Additional columns for the EXPERIMENTAL "docv2" document (see
# build_document_v2): visible symbols/brands, the dominant on-screen
# gender/ethnicity, and the caption text (minus hashtags, which have their own
# line). docv2 is not wired into the live pipeline — it exists for the
# side-by-side shard experiment driven by a local pilot script (unpublished).
ANNO_DOC_COLS_V2 = ANNO_DOC_COLS + [
    "symbols_and_brands",
    "main_gender",
    "main_ethnicity",
]
SCRAPE_DOC_COLS_V2 = SCRAPE_DOC_COLS + ["desc_not_hashtags"]

# Columns for the "h" document (see build_document_h), the text the
# session-dynamics paper settled on: the v1 fields plus symbols/brands and the
# dominant on-screen gender/ethnicity. Scrape columns are the v1 ones.
ANNO_DOC_COLS_H = ANNO_DOC_COLS + [
    "symbols_and_brands",
    "main_gender",
    "main_ethnicity",
]
SCRAPE_DOC_COLS_H = SCRAPE_DOC_COLS

# The annotation column recording which annotation version a row came from;
# stamped on every stored vector (see _write_shard).
ANNOTATION_VERSION_COL = "annotation_version"

# Per-field character caps keep each document well under the model's
# per-instance token limit and stop any single long transcript / overlay list
# from dominating the vector.
_CAP_STORY = 1200
_CAP_SPOKEN = 800
_CAP_OVERLAYS = 400
_CAP_OBJECTS = 300
_CAP_HASHTAGS = 200
_CAP_SHORT = 120

# docv2 rebalances the transcript: at 800 chars the spoken word dominated the
# few-word fields (objects, symbols, hashtags), pulling talk-heavy videos
# together regardless of what they showed. Audio caps stay unchanged.
_CAP_SPOKEN_V2 = 300
_CAP_DESC_V2 = 300
_CAP_SYMBOLS_V2 = 150

# "h" document caps: transcript 300, symbols/brands 150, gender 40, ethnicity 60.
_CAP_SPOKEN_H = 300
_CAP_SYMBOLS_H = 150
_CAP_GENDER_H = 40
_CAP_ETHNICITY_H = 60

# Values that mean "nothing" in the People line of the "h" document. A value
# is compared after its whitespace, dashes (hyphen-minus, U+2010 to U+2015,
# U+2212), quotes, brackets and punctuation are folded to single spaces,
# stripped and lowercased.
_H_FOLD = re.compile("[\\s\\-\u2010-\u2015\u2212\"'`{}\\[\\]().,;:!?]+")
_H_NOTHING = frozenset(
    {
        "",
        "none",
        "n/a",
        "na",
        "nan",
        "null",
        "unable to detect",
        "unknown",
        "unclear",
        "nothing",
        "no",
        "other category",
    }
)


def active_embedding_backend():
    """Return the admin-selected embedding backend instance.

    Returns:
        The active :class:`fyp.analysis.embedding_backends.EmbeddingBackend`.
    """
    return get_backend(active_backend_name())


def _text(value, cap: int) -> str:
    """Flatten a scalar annotation cell to a capped plain string."""
    if value is None or value is pd.NA:
        return ""
    try:
        if pd.isna(value):
            return ""
    except (TypeError, ValueError):
        pass
    return str(value)[:cap]


def _list(value, cap: int) -> str:
    """Flatten a list/array annotation cell to a capped space-joined string."""
    if value is None or not hasattr(value, "__len__") or isinstance(value, str):
        return _text(value, cap)
    return " ".join(str(v) for v in value if v is not None)[:cap]


def build_document(row: pd.Series) -> str:
    """Build one labelled embedding document from a merged annotation+scrape row.

    A labelled template (``Story: … / Spoken: … / Objects: …``) is used rather
    than the bag-of-words "repeat text to upweight" trick, so the dense model
    sees field structure and gracefully handles missing modalities.

    Args:
        row: A row carrying :data:`ANNO_DOC_COLS` and :data:`SCRAPE_DOC_COLS`.

    Returns:
        The assembled document string.
    """
    story = _text(row.get("video_story"), _CAP_STORY)
    activity = f"{_text(row.get('main_activity'), 40)}; {_text(row.get('type_of_story'), 40)}"
    spoken = _text(row.get("transcript_no_repetitions"), _CAP_SPOKEN) or "(none)"
    overlays = _list(row.get("text_overlays"), _CAP_OVERLAYS) or "(none)"
    objects = _list(row.get("objects"), _CAP_OBJECTS)
    sounds = (
        f"{_list(row.get('notable_sounds'), _CAP_SHORT)}; "
        f"{_list(row.get('background_music'), 60)}; "
        f"{_text(row.get('music_title'), 80)}"
    )
    hashtags = _list(row.get("desc_hashtags"), _CAP_HASHTAGS)
    return (
        f"Story: {story}\nActivity: {activity}\n"
        f"Spoken: {spoken}\nOn-screen text: {overlays}\nObjects: {objects}\n"
        f"Sounds/music: {sounds}\nHashtags: {hashtags}"
    )


def build_document_v2(row: pd.Series) -> str:
    """EXPERIMENTAL document variant ("docv2") — not used by the live pipeline.

    Differences from :func:`build_document` (motivated by binge boundaries
    disagreeing with human perceptual grouping on session AIO-00060):

    * Adds ``Symbols/brands`` (flags and brands carry scene/topic context the
      story often omits), ``People`` (dominant on-screen gender/ethnicity —
      perceptual continuity the text fields cannot see), and ``Description``
      (the caption minus hashtags).
    * The transcript cap drops 800 → 300 so spoken word stops drowning the
      few-word visual fields. Story and the audio fields are unchanged.

    Vectors from this document are only comparable to other docv2 vectors —
    the pilot script stamps them under a ``<model>+docv2`` store key so the
    model-scoped shard store keeps the two spaces fully separate.

    Args:
        row: A row carrying :data:`ANNO_DOC_COLS_V2` and
            :data:`SCRAPE_DOC_COLS_V2`.

    Returns:
        The assembled document string.
    """
    story = _text(row.get("video_story"), _CAP_STORY)
    activity = f"{_text(row.get('main_activity'), 40)}; {_text(row.get('type_of_story'), 40)}"
    spoken = _text(row.get("transcript_no_repetitions"), _CAP_SPOKEN_V2) or "(none)"
    overlays = _list(row.get("text_overlays"), _CAP_OVERLAYS) or "(none)"
    objects = _list(row.get("objects"), _CAP_OBJECTS)
    symbols = _list(row.get("symbols_and_brands"), _CAP_SYMBOLS_V2) or "(none)"
    people = f"{_text(row.get('main_gender'), 40)}; {_text(row.get('main_ethnicity'), 60)}"
    sounds = (
        f"{_list(row.get('notable_sounds'), _CAP_SHORT)}; "
        f"{_list(row.get('background_music'), 60)}; "
        f"{_text(row.get('music_title'), 80)}"
    )
    hashtags = _list(row.get("desc_hashtags"), _CAP_HASHTAGS)
    desc = _list(row.get("desc_not_hashtags"), _CAP_DESC_V2) or "(none)"
    return (
        f"Story: {story}\nActivity: {activity}\n"
        f"Spoken: {spoken}\nOn-screen text: {overlays}\nObjects: {objects}\n"
        f"Symbols/brands: {symbols}\nPeople: {people}\n"
        f"Sounds/music: {sounds}\nHashtags: {hashtags}\nDescription: {desc}"
    )


def _is_listlike(value) -> bool:
    """True for a list/array annotation cell (not a string, not missing)."""
    return value is not None and hasattr(value, "__len__") and not isinstance(value, str)


def _h_nothing(value) -> bool:
    """True when a People value of the "h" document means "nothing".

    Missing, empty, a dash in any form, ``unable to detect``, ``other
    category`` and the like (see :data:`_H_NOTHING`).
    """
    if value is None or value is pd.NA:
        return True
    try:
        if pd.isna(value):
            return True
    except (TypeError, ValueError):
        pass
    return _H_FOLD.sub(" ", str(value)).strip().lower() in _H_NOTHING


def _h_present(value, cap: int) -> str | None:
    """A capped, stripped People value, or None when it means "nothing"."""
    if _h_nothing(value):
        return None
    return _text(value, cap).strip() or None


def document_lines_h(row) -> dict:
    """The labelled lines of the "h" document, in order (label -> content).

    Args:
        row: A mapping or Series carrying :data:`ANNO_DOC_COLS_H` and
            :data:`SCRAPE_DOC_COLS_H`.

    Returns:
        An ordered dict of eight or nine lines; ``People`` is absent when
        neither gender nor ethnicity carries a value.
    """
    raw_symbols = row.get("symbols_and_brands")
    symbols = _list(raw_symbols, _CAP_SYMBOLS_H).strip() if _is_listlike(raw_symbols) else ""
    people = "; ".join(
        part
        for part in (
            _h_present(row.get("main_gender"), _CAP_GENDER_H),
            _h_present(row.get("main_ethnicity"), _CAP_ETHNICITY_H),
        )
        if part
    )
    lines = {
        "Story": _text(row.get("video_story"), _CAP_STORY),
        "Activity": f"{_text(row.get('main_activity'), 40)}; {_text(row.get('type_of_story'), 40)}",
        "Spoken": _text(row.get("transcript_no_repetitions"), _CAP_SPOKEN_H) or "(none)",
        "On-screen text": _list(row.get("text_overlays"), _CAP_OVERLAYS) or "(none)",
        "Objects": _list(row.get("objects"), _CAP_OBJECTS),
        "Symbols/brands": symbols or "(none)",
    }
    if people:
        lines["People"] = people
    lines["Sounds/music"] = (
        f"{_list(row.get('notable_sounds'), _CAP_SHORT)}; "
        f"{_list(row.get('background_music'), 60)}; "
        f"{_text(row.get('music_title'), 80)}"
    )
    lines["Hashtags"] = _list(row.get("desc_hashtags"), _CAP_HASHTAGS)
    return lines


def build_document_h(row: pd.Series) -> str:
    """The "h" document: the text the Hub embeds.

    It is the text the session-dynamics paper settled on ("version H"), so the
    Hub's vectors and the paper's are built from the same words. Compared with
    :func:`build_document` (the original "v1" text):

    * the transcript is cut to 300 characters instead of 800, so spoken word
      stops outweighing the short visual fields;
    * a ``Symbols/brands`` line follows ``Objects`` (150 characters; ``(none)``
      when the list is empty or missing);
    * a ``People`` line follows it: main gender (40 characters) and main
      ethnicity (60), joined by ``"; "``. A value that means "nothing"
      (missing, a dash, ``unable to detect``, ``other category``...) is left
      out, and the whole line is left out when both are.

    Args:
        row: A row carrying :data:`ANNO_DOC_COLS_H` and
            :data:`SCRAPE_DOC_COLS_H`.

    Returns:
        The assembled document string (eight or nine labelled lines).
    """
    return "\n".join(f"{label}: {content}" for label, content in document_lines_h(row).items())


# Columns for the "b1e1" document (see build_document_b1e1): the "h" columns
# plus the caption's words without hashtags.
ANNO_DOC_COLS_B1E1 = ANNO_DOC_COLS_H
SCRAPE_DOC_COLS_B1E1 = SCRAPE_DOC_COLS_H + ["desc_not_hashtags"]


def document_lines_b1e1(row) -> dict:
    """The labelled lines of the "b1e1" document, in order (label -> content).

    The "h" lines with type of story taken out of the ``Activity`` line (it
    keeps the main activity only) and a ``Caption`` line added last.

    Args:
        row: A mapping or Series carrying :data:`ANNO_DOC_COLS_B1E1` and
            :data:`SCRAPE_DOC_COLS_B1E1`.

    Returns:
        An ordered dict of nine or ten lines.
    """
    lines = document_lines_h(row)
    lines["Activity"] = _text(row.get("main_activity"), 40)
    lines["Caption"] = _list(row.get("desc_not_hashtags"), _CAP_DESC_V2) or "(none)"
    return lines


def build_document_b1e1(row: pd.Series) -> str:
    """The "b1e1" document: the "h" text, type of story out, caption in.

    Design B1E1 of the embeddings tests (December 2026): steadier than "h"
    when the annotating model changes, while carrying as much about each
    video. Type of story is a codebook category; leaving it out keeps
    categories borrowed from look-alike videos from echoing the model's own.
    The caption is the uploader's own words (hashtags have their own line),
    at most 300 characters, ``(none)`` when there is none.

    Args:
        row: A row carrying :data:`ANNO_DOC_COLS_B1E1` and
            :data:`SCRAPE_DOC_COLS_B1E1`.

    Returns:
        The assembled document string (nine or ten labelled lines).
    """
    return "\n".join(f"{label}: {content}" for label, content in document_lines_b1e1(row).items())


# Document variants: name -> (builder, annotation columns, scrape columns).
# "h" is the text the Hub embeds by default; "b1e1" is its successor (type of
# story out, caption in); "v1" is the original text, kept so its stored
# vectors stay readable; "v2" is a retired experiment (its pilot stamped
# vectors under a "<model>+docv2" model key).
DOC_VARIANTS = {
    "v1": (build_document, ANNO_DOC_COLS, SCRAPE_DOC_COLS),
    "v2": (build_document_v2, ANNO_DOC_COLS_V2, SCRAPE_DOC_COLS_V2),
    "h": (build_document_h, ANNO_DOC_COLS_H, SCRAPE_DOC_COLS_H),
    "b1e1": (build_document_b1e1, ANNO_DOC_COLS_B1E1, SCRAPE_DOC_COLS_B1E1),
    # A mix (see MIX_VARIANTS) is listed with the text it is built from.
    "b1e1mix": (build_document_b1e1, ANNO_DOC_COLS_B1E1, SCRAPE_DOC_COLS_B1E1),
}

# Mix "texts": each vector joins the video's vector under the base text with
# its picture and sound vectors (:mod:`fyp.analysis.embedding_mix`). Mix name
# -> base text. Setting a mix as ``[embedding] doc_variant`` makes the refresh
# embed the base text first, then make the mix vectors from stored vectors.
MIX_VARIANTS = {"b1e1mix": "b1e1"}


def text_variant_of(doc_variant: str) -> str:
    """The text a variant's vectors are embedded from (a mix's base text)."""
    return MIX_VARIANTS.get(doc_variant, doc_variant)


# The variant of every vector stored before variants existed (rows without a
# ``doc_variant`` stamp, in shards with the original file-name prefix).
LEGACY_DOC_VARIANT = "v1"
# The variant new vectors are built from unless ``[embedding] doc_variant``
# says otherwise.
DEFAULT_DOC_VARIANT = "h"


def build_documents(df: pd.DataFrame, variant: str | None = None) -> pd.Series:
    """Build labelled embedding documents for every row of ``df``.

    Args:
        df: Merged annotation+scrape frame containing the document columns.
        variant: Document variant name from :data:`DOC_VARIANTS`; None = the
            build variant (:func:`build_doc_variant`).

    Returns:
        A string Series aligned to ``df.index``.
    """
    builder = DOC_VARIANTS[variant or build_doc_variant()][0]
    if len(df) == 0:
        return pd.Series([], index=df.index, dtype=object)
    return df.apply(builder, axis=1)


def _encode_matrix(matrix: np.ndarray) -> list[bytes]:
    """Encode an ``(n, dim)`` float matrix to a list of float16 byte strings."""
    m16 = matrix.astype(np.float16)
    return [row.tobytes() for row in m16]


def decode_embeddings(byte_values, dim: int | None = None) -> np.ndarray:
    """Decode a column of float16 byte strings back to an ``(n, dim)`` float32 array.

    Args:
        byte_values: Iterable of ``bytes`` (the stored ``embedding`` column).
        dim: Vector dimensionality; None takes it from the first row.

    Returns:
        A float32 array of shape ``(n, dim)``.
    """
    byte_values = list(byte_values)
    if not byte_values:
        return np.empty((0, dim or 0), dtype=np.float32)
    if dim is None:
        dim = len(byte_values[0]) // 2
    # Preallocate-and-fill: the historical list-of-rows -> vstack -> astype
    # chain held ~3.6x the result transiently.
    out = np.empty((len(byte_values), dim), dtype=np.float32)
    for i, b in enumerate(byte_values):
        out[i] = np.frombuffer(b, dtype=np.float16)
    return out


def decode_embeddings_arrow(
    embedding_col, out: np.ndarray | None = None, offset: int = 0, dtype=np.float32
) -> np.ndarray:
    """Decode a pyarrow-backed binary embedding column into float32 rows.

    Fast path: every real shard stores fixed-width float16 blobs, so the
    Arrow ``large_binary`` offsets are uniform and the whole column is one
    zero-copy ``frombuffer``/``reshape`` view upcast directly into the output
    — no per-row bytes objects, no intermediate matrix. Non-uniform offsets
    (never observed; a hypothetical mixed-dim shard) fall back to a per-row
    loop that still writes straight into the output.

    Args:
        embedding_col: A pandas Series with ``ArrowDtype`` (large_)binary
            values, or a pyarrow (Chunked)Array of them.
        out: Optional preallocated ``(>= offset+n, dim)`` array to fill;
            None allocates one exactly ``(n, dim)`` of ``dtype``.
        offset: First row of ``out`` to write.
        dtype: Output dtype when allocating (``out``'s own dtype wins when
            given). float16 lets the dense-sidecar compaction extract the
            stored width without a float32 round-trip.

    Returns:
        The filled array (``out`` when given).
    """
    arr = getattr(getattr(embedding_col, "array", None), "_pa_array", embedding_col)
    if isinstance(arr, pa.ChunkedArray):
        arr = arr.combine_chunks()
    n = len(arr)
    if n == 0:
        return out if out is not None else np.empty((0, 0), dtype=np.float32)

    buffers = arr.buffers()
    validity = buffers[0]
    offsets_dtype = np.int64 if pa.types.is_large_binary(arr.type) else np.int32
    offs = np.frombuffer(buffers[1], dtype=offsets_dtype)[arr.offset : arr.offset + n + 1]
    row_bytes = int(offs[1] - offs[0]) if n else 0
    uniform = (
        validity is None
        and row_bytes > 0
        and row_bytes % 2 == 0
        and bool(np.all(np.diff(offs) == row_bytes))
    )

    if uniform:
        data = np.frombuffer(buffers[2], dtype=np.uint8)
        flat = data[offs[0] : offs[-1]].view(np.float16).reshape(n, row_bytes // 2)
        if out is None:
            # astype always copies here, so the result never aliases the
            # (refcounted, possibly short-lived) Arrow buffer.
            return flat.astype(dtype)
        out[offset : offset + n] = flat  # implicit upcast to out's dtype
        return out

    # Fallback: per-row decode straight into the output.
    first = next(v for v in arr if v.is_valid)
    dim = len(first.as_py()) // 2
    if out is None:
        out = np.empty((n, dim), dtype=dtype)
        offset = 0
    for i, v in enumerate(arr):
        out[offset + i] = np.frombuffer(v.as_py(), dtype=np.float16)
    return out


_VARIANT_NAME = re.compile(r"^[a-z0-9]+$")


def _check_variant(doc_variant: str) -> str:
    """Return ``doc_variant`` if it names a known document variant, else raise."""
    if doc_variant not in DOC_VARIANTS or not _VARIANT_NAME.match(doc_variant):
        raise ValueError(
            f"Unknown embedding document variant: {doc_variant!r} (known: {sorted(DOC_VARIANTS)})"
        )
    return doc_variant


def _embedding_cf() -> dict:
    """The ``[embedding]`` config block (empty when absent)."""
    block = get_config().get("embedding", {})
    return block if isinstance(block, dict) else {}


def build_doc_variant() -> str:
    """The document variant new vectors are built from.

    ``[embedding] doc_variant`` in the config; :data:`DEFAULT_DOC_VARIANT`
    when unset.

    Returns:
        A variant name from :data:`DOC_VARIANTS`.
    """
    return _check_variant(str(_embedding_cf().get("doc_variant") or DEFAULT_DOC_VARIANT))


def shard_prefix(doc_variant: str) -> str:
    """File-name prefix of the shards holding ``doc_variant``'s vectors.

    The original text keeps the original prefix (``video_embeddings__``);
    every other variant gets ``video_embeddings_<variant>__``, which the
    original prefix does not match, so a shard file holds one variant only
    and an install running older code never reads a newer text's vectors.
    """
    _check_variant(doc_variant)
    if doc_variant == LEGACY_DOC_VARIANT:
        return SHARD_PREFIX
    return f"{SHARD_BASE}_{doc_variant}__"


def _list_shards(doc_variant: str = LEGACY_DOC_VARIANT) -> list[str]:
    """Return the filenames of the embedding shards of one document variant."""
    prefix = shard_prefix(doc_variant)
    return [
        fn
        for fn in data_io.listdir(storage_location=STORE_LOCATION)
        if fn.startswith(prefix) and fn.endswith(SHARD_SUFFIX)
    ]


# active_doc_variant() is asked on every store read; its answer changes once
# in a store's lifetime, so it is remembered for a short while per process.
_ACTIVE_TTL_S = 60.0
_active_cache: dict = {}


def _load_variant_record() -> dict:
    """The per-model switch record (``{model: {"doc_variant": ...}}``), or {}."""
    try:
        if not data_io.exists(storage_location=STORE_LOCATION, filename=VARIANT_RECORD_FILE):
            return {}
        record = data_io.load_json(storage_location=STORE_LOCATION, filename=VARIANT_RECORD_FILE)
    except Exception:
        return {}
    return record if isinstance(record, dict) else {}


def _resolve_active_variant(model: str) -> str:
    """Uncached :func:`active_doc_variant` (without the config pin)."""
    entry = _load_variant_record().get(model)
    recorded = entry.get("doc_variant") if isinstance(entry, dict) else None
    if recorded in DOC_VARIANTS:
        return recorded
    build = build_doc_variant()
    if build != LEGACY_DOC_VARIANT and _list_shards(LEGACY_DOC_VARIANT):
        return LEGACY_DOC_VARIANT
    return build


def active_doc_variant(model: str | None = None) -> str:
    """The document variant readers get for ``model``.

    Resolution, first match wins:

    1. ``[embedding] read_doc_variant`` in the config, when set (a pin; it
       also stops the automatic switch).
    2. The variant recorded for the model by the last switch
       (:func:`switch_doc_variant`; :func:`embed_pending` switches on its own
       once the build variant covers the corpus).
    3. No switch recorded: the original text ("v1") when the store holds
       shards of it, so an install that upgrades keeps its map and sessions
       on the vectors it has until the new ones are complete; otherwise the
       build variant (a new install starts on it directly).

    The answer is remembered per process for :data:`_ACTIVE_TTL_S` seconds.

    Args:
        model: Embedding model id; None = the active backend's.

    Returns:
        A variant name from :data:`DOC_VARIANTS`.
    """
    pinned = _embedding_cf().get("read_doc_variant")
    if pinned:
        return _check_variant(str(pinned))
    if model is None:
        model = active_embedding_backend().model_id()
    hit = _active_cache.get(model)
    now = time.monotonic()
    if hit is not None and hit[0] > now:
        return hit[1]
    variant = _resolve_active_variant(model)
    _active_cache[model] = (now + _ACTIVE_TTL_S, variant)
    return variant


def switch_doc_variant(doc_variant: str, model: str | None = None, vectors: int | None = None):
    """Make ``doc_variant`` the variant readers get for ``model`` from now on.

    Writes the switch record; nothing is deleted, so switching back is the
    same call with the other name. The map and the sessions data are built
    files and keep showing the previous variant until they are refreshed.
    Other running processes follow within :data:`_ACTIVE_TTL_S` seconds.

    Args:
        doc_variant: The variant to read from.
        model: Embedding model id; None = the active backend's.
        vectors: Number of videos the variant covers (kept for the record).
    """
    _check_variant(doc_variant)
    if model is None:
        model = active_embedding_backend().model_id()
    entry = {"doc_variant": doc_variant, "switched_at": pd.Timestamp.now(tz="UTC").isoformat()}
    if vectors is not None:
        entry["vectors"] = int(vectors)

    def _mutate(record):
        record = record if isinstance(record, dict) else {}
        record[model] = entry
        return record

    data_io.update_json(
        storage_location=STORE_LOCATION, filename=VARIANT_RECORD_FILE, mutate=_mutate, default=None
    )
    _active_cache.pop(model, None)


def _model_mask(df: pd.DataFrame, model: str) -> pd.Series:
    """Boolean mask of the shard rows produced by ``model``.

    Every shard written since the store's introduction stamps ``model``
    per-row; a hypothetical shard without the column is attributed to the
    original Gemini model rather than dropped.

    Args:
        df: A shard frame (or its column subset) to filter.
        model: The embedding model id to match.

    Returns:
        A boolean Series aligned to ``df``.
    """
    if "model" not in df.columns:
        return pd.Series(model == "gemini-embedding-001", index=df.index)
    return df["model"].astype("string") == model


def _scope_mask(df: pd.DataFrame, model: str, doc_variant: str) -> pd.Series:
    """Boolean mask of the shard rows of one model AND one document variant.

    Rows without a ``doc_variant`` stamp (every vector stored before variants
    existed) count as :data:`LEGACY_DOC_VARIANT`.

    Args:
        df: A shard frame (or its column subset) to filter.
        model: The embedding model id to match.
        doc_variant: The document variant to match.

    Returns:
        A boolean Series aligned to ``df``.
    """
    mask = _model_mask(df, model)
    if "doc_variant" in df.columns:
        stamped = df["doc_variant"].astype("string").fillna(LEGACY_DOC_VARIANT)
        return mask & (stamped == doc_variant).astype(bool)
    if doc_variant != LEGACY_DOC_VARIANT:
        return mask & False
    return mask


def _created_ns(df: pd.DataFrame) -> np.ndarray:
    """``created_at`` as int64 nanoseconds; missing (or no column) sorts first."""
    if "created_at" not in df.columns:
        return np.full(len(df), np.iinfo(np.int64).min, dtype=np.int64)
    col = df["created_at"]
    arr = getattr(getattr(col, "array", None), "_pa_array", None)
    if arr is not None and pa.types.is_timestamp(arr.type):
        # Arrow-backed (every real shard): cast in Arrow, no per-row boxing.
        ns = arr.cast(pa.timestamp("ns", tz=arr.type.tz)).cast(pa.int64())
        return ns.fill_null(np.iinfo(np.int64).min).to_numpy(zero_copy_only=False).astype(np.int64)
    return pd.DatetimeIndex(pd.to_datetime(col, utc=True)).asi8


def latest_row_mask(item_ids, created_ns) -> np.ndarray:
    """Mark the one stored row per item_id that readers take.

    The newest ``created_at`` wins, so a video embedded again (its annotation
    changed version) is read from the later vector; among equal or missing
    timestamps the last row in the given order wins.

    Args:
        item_ids: Item ids, one per stored row.
        created_ns: Each row's ``created_at`` as int64 nanoseconds.

    Returns:
        A boolean array aligned to the input, True for the winning rows.
    """
    n = len(item_ids)
    keep = np.zeros(n, dtype=bool)
    if n == 0:
        return keep
    order = np.lexsort((np.arange(n), np.asarray(created_ns, dtype=np.int64)))
    ids_sorted = np.asarray(item_ids, dtype=object)[order]
    keep[order[~pd.Index(ids_sorted).duplicated(keep="last")]] = True
    return keep


_SCAN_COLUMNS = ["item_id", "model", "dim", "doc_variant", ANNOTATION_VERSION_COL, "created_at"]


def _scan_scope(model: str, doc_variant: str) -> pd.DataFrame:
    """Every stored row of one scope, without the vectors, in shard listing order.

    Args:
        model: Embedding model id.
        doc_variant: Document variant.

    Returns:
        A frame with ``item_id``, ``annotation_version`` (NA when the row
        predates the stamp), ``created_ns``, ``dim`` (NA when unstamped),
        ``shard`` and ``latest`` (see :func:`latest_row_mask`). All
        occurrences are kept; filter on ``latest`` for one row per video.
    """
    frames = []
    for shard in _list_shards(doc_variant):
        df = data_io.load_parquet_selective(
            storage_location=STORE_LOCATION, filename=shard, columns=_SCAN_COLUMNS
        )
        if df is None or len(df) == 0:
            continue
        df = df[_scope_mask(df, model, doc_variant)]
        if len(df) == 0:
            continue
        frames.append(
            pd.DataFrame(
                {
                    "item_id": df["item_id"].astype(str).to_numpy(dtype=object),
                    ANNOTATION_VERSION_COL: (
                        df[ANNOTATION_VERSION_COL].astype("string").to_numpy(dtype=object)
                        if ANNOTATION_VERSION_COL in df.columns
                        else np.full(len(df), pd.NA, dtype=object)
                    ),
                    "created_ns": _created_ns(df),
                    "dim": (
                        df["dim"].to_numpy(dtype="int64", na_value=-1)
                        if "dim" in df.columns
                        else np.full(len(df), -1, dtype=np.int64)
                    ),
                    "shard": shard,
                }
            )
        )
    if not frames:
        return pd.DataFrame(
            {
                "item_id": pd.Series(dtype=object),
                ANNOTATION_VERSION_COL: pd.Series(dtype=object),
                "created_ns": pd.Series(dtype=np.int64),
                "dim": pd.Series(dtype=np.int64),
                "shard": pd.Series(dtype=object),
                "latest": pd.Series(dtype=bool),
            }
        )
    out = pd.concat(frames, ignore_index=True)
    out["latest"] = latest_row_mask(out["item_id"].to_numpy(), out["created_ns"].to_numpy())
    return out


def _resolve_scope(model: str | None, doc_variant: str | None) -> tuple[str, str]:
    """Fill in the active backend's model and the active variant for None."""
    if model is None:
        model = active_embedding_backend().model_id()
    if doc_variant is None:
        doc_variant = active_doc_variant(model)
    return model, _check_variant(doc_variant)


def embedding_provenance(model: str | None = None, doc_variant: str | None = None) -> pd.DataFrame:
    """Where each stored vector of a scope came from, one row per video.

    Args:
        model: Embedding model id; None = the active backend's.
        doc_variant: Document variant; None = the active one (what readers
            get).

    Returns:
        A frame with ``item_id``, ``annotation_version``, ``doc_variant`` and
        ``created_at`` (UTC) for the vector readers take for each video.
        ``annotation_version`` is the version of the annotation the text was
        built from: NA when the vector was stored before versions were
        recorded, an empty string when the annotation itself carried none.
    """
    model, doc_variant = _resolve_scope(model, doc_variant)
    scan = _scan_scope(model, doc_variant)
    scan = scan[scan["latest"]]
    return pd.DataFrame(
        {
            "item_id": pd.array(scan["item_id"], dtype="string[pyarrow]"),
            ANNOTATION_VERSION_COL: pd.array(scan[ANNOTATION_VERSION_COL], dtype="string[pyarrow]"),
            "doc_variant": pd.array([doc_variant] * len(scan), dtype="string[pyarrow]"),
            "created_at": pd.to_datetime(scan["created_ns"].to_numpy(), utc=True).where(
                scan["created_ns"].to_numpy() != np.iinfo(np.int64).min
            ),
        }
    )


def embedded_item_ids(model: str | None = None, doc_variant: str | None = None) -> set[str]:
    """Return the item_ids that have a stored vector in one scope.

    Args:
        model: Embedding model id to scope to; None = the active backend's.
            Scoping means a backend switch sees an empty store and re-embeds
            the corpus under the new model (old shards are kept).
        doc_variant: Document variant to scope to; None = the active one.

    Returns:
        The set of item_ids with a stored vector from ``model`` built from
        ``doc_variant``'s text.
    """
    model, doc_variant = _resolve_scope(model, doc_variant)
    return set(_scan_scope(model, doc_variant)["item_id"].tolist())


def annotated_ok_item_ids() -> list[str]:
    """Return the item_ids of all successfully-annotated videos.

    An install where annotation has never run has no annotations parquet yet —
    that is an empty backlog, not an error.
    """
    return annotated_ok_versions().index.tolist()


def annotated_ok_versions() -> pd.Series:
    """Each successfully-annotated video's current annotation version.

    Read from the preferred view (:data:`ANNOTATIONS_FILE`), which holds the
    one annotation per video that the rest of the Hub uses.

    Returns:
        A string Series indexed by item_id, in file order; the value is the
        row's ``annotation_version``, or an empty string when the row (or the
        whole file) carries none. Empty when annotation has never run.
    """
    empty = pd.Series([], index=pd.Index([], dtype=object), dtype=object)
    if not data_io.exists(storage_location=STORE_LOCATION, filename=ANNOTATIONS_FILE):
        return empty
    df = data_io.load_parquet_selective(
        storage_location=STORE_LOCATION,
        filename=ANNOTATIONS_FILE,
        columns=["item_id", "annotated_ok", ANNOTATION_VERSION_COL],
    )
    if df is None or "item_id" not in df.columns or "annotated_ok" not in df.columns:
        return empty
    ok = df[df["annotated_ok"] == True]  # noqa: E712
    return _versions_by_item(ok)


def _versions_by_item(df: pd.DataFrame) -> pd.Series:
    """``annotation_version`` ("" when absent) indexed by item_id, one row per id."""
    ids = df["item_id"].astype(str).to_numpy(dtype=object)
    if ANNOTATION_VERSION_COL in df.columns:
        versions = df[ANNOTATION_VERSION_COL].astype("string").fillna("").to_numpy(dtype=object)
    else:
        versions = np.full(len(df), "", dtype=object)
    out = pd.Series(versions, index=pd.Index(ids, dtype=object), dtype=object)
    return out[~out.index.duplicated(keep="last")]


def _needs_embedding(versions: pd.Series, scan: pd.DataFrame) -> np.ndarray:
    """Which annotated videos lack an up-to-date vector.

    A video needs embedding when it has no stored vector in the scope, or when
    its newest stored vector records an annotation version that differs from
    the video's current one. A vector stored before versions were recorded
    (NA) is taken as up to date.

    Args:
        versions: :func:`annotated_ok_versions` (or a subset of it).
        scan: :func:`_scan_scope` of the scope.

    Returns:
        A boolean array aligned to ``versions``.
    """
    latest = scan[scan["latest"]]
    stored = pd.Series(
        latest[ANNOTATION_VERSION_COL].to_numpy(dtype=object),
        index=pd.Index(latest["item_id"].to_numpy(dtype=object), dtype=object),
        dtype=object,
    )
    have = versions.index.isin(stored.index)
    stored_for = stored.reindex(versions.index)
    recorded = stored_for.notna().to_numpy()
    # NA is replaced before comparing (comparing NA itself has no truth value);
    # the unrecorded rows are masked out by ``recorded`` anyway.
    differs = stored_for.where(recorded, "").to_numpy(dtype=object) != versions.to_numpy(
        dtype=object
    )
    return ~have | (have & recorded & differs)


def _write_shard(
    item_ids: list[str],
    matrix: np.ndarray,
    model: str,
    dim: int,
    doc_variant: str = LEGACY_DOC_VARIANT,
    annotation_versions: list | None = None,
) -> str:
    """Persist one batch of embeddings as a new shard; return its filename.

    The frame is built with explicit Arrow dtypes so :func:`data_io.save_parquet`
    takes its all-ArrowDtype fast path (the float16 vectors live in a binary
    column).

    Args:
        item_ids: Item ids aligned to ``matrix`` rows.
        matrix: The ``(n, dim)`` embedding matrix.
        model: Embedding model id stamped per-row (scopes the store).
        dim: Vector dimensionality stamped per-row.
        doc_variant: Document variant stamped per-row (scopes the store, and
            picks the shard's file-name prefix).
        annotation_versions: Per row, the version of the annotation the text
            was built from ("" when the annotation carries none); None stamps
            NA (unknown).

    Returns:
        The new shard's filename.
    """
    created = pd.Timestamp.now(tz="UTC")
    n = len(item_ids)
    if annotation_versions is None:
        annotation_versions = [None] * n
    df = pd.DataFrame(
        {
            "item_id": pd.array(item_ids, dtype="string[pyarrow]"),
            "embedding": pd.array(_encode_matrix(matrix), dtype=pd.ArrowDtype(pa.large_binary())),
            "model": pd.array([model] * n, dtype="string[pyarrow]"),
            "dim": pd.array([dim] * n, dtype="int32[pyarrow]"),
            "created_at": pd.array(
                [created] * n, dtype=pd.ArrowDtype(pa.timestamp("ns", tz="UTC"))
            ),
            "doc_variant": pd.array([doc_variant] * n, dtype="string[pyarrow]"),
            ANNOTATION_VERSION_COL: pd.array(list(annotation_versions), dtype="string[pyarrow]"),
        }
    )
    shard = f"{shard_prefix(doc_variant)}{uuid.uuid4().hex}{SHARD_SUFFIX}"
    data_io.save_parquet(df=df, storage_location=STORE_LOCATION, filename=shard)
    return shard


def _maybe_switch(model: str, doc_variant: str, versions: pd.Series, pending: int, log) -> bool:
    """Switch readers to ``doc_variant`` once it covers the corpus.

    Called when a run has worked through the whole backlog. Readers move when
    the build variant leaves no more annotated videos without an up-to-date
    vector than the variant they read now, so the map and the sessions data
    are never rebuilt from a half-filled store, and a handful of videos that
    cannot be embedded does not hold the switch back for ever.

    Args:
        model: Embedding model id.
        doc_variant: The build variant.
        versions: :func:`annotated_ok_versions`.
        pending: Annotated videos still without an up-to-date vector in
            ``doc_variant``.
        log: Callable taking one message.

    Returns:
        True when this call switched readers over.
    """
    if _embedding_cf().get("read_doc_variant"):
        return False
    entry = _load_variant_record().get(model)
    recorded = entry.get("doc_variant") if isinstance(entry, dict) else None
    if recorded == doc_variant:
        return False
    current = _resolve_active_variant(model)
    covered = len(versions) - pending
    if covered <= 0:
        return False
    if current != doc_variant:
        current_scan = _scan_scope(model, current)
        current_pending = int((~versions.index.isin(current_scan["item_id"])).sum())
        if pending > current_pending:
            log(
                f"Not switching readers from text '{current}' to '{doc_variant}' yet: "
                f"{pending:,} annotated videos still lack a vector under '{doc_variant}' "
                f"({current_pending:,} lack one under '{current}')."
            )
            return False
    switch_doc_variant(doc_variant, model=model, vectors=covered)
    if current != doc_variant:
        log(
            f"Text '{doc_variant}' now covers {covered:,} annotated videos: readers switched "
            f"from '{current}' to '{doc_variant}'. Refresh the map and the sessions data."
        )
    return current != doc_variant


def embed_pending(batch_size: int = 20000, reporter=None) -> dict:
    """Embed up to ``batch_size`` annotated videos that lack an up-to-date vector.

    The backlog is every successfully-annotated video with no vector from the
    active model under the build variant (:func:`build_doc_variant`), plus
    every video whose stored vector was built from another annotation version
    than the video's current one. The head slice is embedded with the active
    backend and written as a new shard. Items whose batch failed (all-zero
    vectors) are skipped so they retry on a later run. When the backlog is
    worked through and readers are still on another variant, they are
    switched over (see :func:`_maybe_switch`).

    When the build variant is a mix (:data:`MIX_VARIANTS`), the backlog is
    its base text's; once that is worked through, the calls make the mix
    vectors instead (:func:`fyp.analysis.embedding_mix.mix_pending`), and
    ``embedded`` counts those, ``folded`` the rows files whose picture and
    sound vectors were copied.

    Args:
        batch_size: Maximum number of videos to embed in this call.
        reporter: Optional status reporter.

    Returns:
        Dict with ``embedded`` (count written), ``reembedded`` (how many of
        those replace a vector from an older annotation version),
        ``remaining`` (backlog left after this call), ``total`` (annotated_ok
        population), ``shard``, ``doc_variant`` and ``switched`` (readers
        moved to the build variant in this call).
    """

    def _log(msg: str) -> None:
        if reporter is not None:
            reporter.log(msg)
        else:
            logger.info(msg)

    backend = active_embedding_backend()
    model = backend.model_id()
    dim = backend.dim()
    target = build_doc_variant()
    # A mix is made from its base text's vectors: embed that text first.
    doc_variant = text_variant_of(target)
    _, anno_cols, scrape_cols = DOC_VARIANTS[doc_variant]

    versions = annotated_ok_versions()
    scan = _scan_scope(model, doc_variant)
    needs = _needs_embedding(versions, scan)
    todo = versions.index[needs].tolist()
    n_have = int(scan["latest"].sum())
    _log(
        f"Annotated={len(versions):,}  embedded={n_have:,}  pending={len(todo):,}  "
        f"(model={model}, text={doc_variant})"
    )
    result = {
        "embedded": 0,
        "reembedded": 0,
        "remaining": 0,
        "total": len(versions),
        "shard": None,
        "doc_variant": doc_variant,
        "switched": False,
    }

    if not todo:
        if target != doc_variant:
            from fyp.analysis import embedding_mix

            mix = embedding_mix.mix_pending(
                model, target, batch_size=max(batch_size, embedding_mix.MIX_BATCH), log=_log
            )
            result.update(
                {
                    "embedded": mix["mixed"],
                    "remaining": mix["remaining"],
                    "shard": mix["shard"],
                    "doc_variant": target,
                    "switched": mix["switched"],
                    "folded": mix["folded"],
                }
            )
            return result
        result["switched"] = _maybe_switch(model, doc_variant, versions, 0, _log)
        return result

    slice_ids = todo[:batch_size]
    slice_set = set(slice_ids)

    # Load just the document columns for the whole corpus, then filter to this
    # slice — cheaper than a huge pyarrow `in` filter on the item_id column.
    anno = data_io.load_parquet_selective(
        storage_location=STORE_LOCATION,
        filename=ANNOTATIONS_FILE,
        columns=list(dict.fromkeys([*anno_cols, ANNOTATION_VERSION_COL])),
    )
    anno["item_id"] = anno["item_id"].astype("string")
    anno = anno[anno["item_id"].isin(slice_set) & (anno["annotated_ok"] == True)]  # noqa: E712
    anno = anno.drop_duplicates("item_id", keep="last")

    scrape = data_io.load_parquet_selective(
        storage_location=STORE_LOCATION,
        filename=SCRAPES_FILE,
        columns=scrape_cols,
    )
    scrape["item_id"] = scrape["item_id"].astype("string")
    scrape = scrape.drop_duplicates("item_id")
    merged = anno.merge(scrape, on="item_id", how="left")
    # The version stamped on each vector is the one of the row its text is
    # built from here, not the one read when the backlog was computed.
    merged_versions = _versions_by_item(merged)

    _log(f"Building documents for {len(merged):,} videos...")
    docs = build_documents(merged, variant=doc_variant)

    _log(f"Embedding {len(docs):,} documents with {model}@{dim}...")
    matrix = backend.embed_texts(docs.tolist(), reporter=reporter)

    # Drop rows whose batch failed (all-zero vectors) so they retry next run.
    nonzero = np.abs(matrix).sum(axis=1) > 0
    kept_ids = merged["item_id"].to_numpy()[nonzero].tolist()
    kept_matrix = matrix[nonzero]
    failed = int((~nonzero).sum())
    if failed:
        _log(f"WARNING: {failed} videos failed embedding; will retry on next run.")

    # Re-read the store just before writing: a concurrent run (e.g. a Cloud
    # Tasks redelivery of a still-running batch) may have landed the same
    # slice while this one was embedding. Dropping what no longer needs a
    # vector narrows the duplicate-shard window to the seconds between this
    # check and the write; readers additionally dedupe as a backstop.
    if len(kept_ids) > 0:
        kept_versions = merged_versions.reindex(kept_ids)
        fresh = _needs_embedding(kept_versions, _scan_scope(model, doc_variant))
        n_overlap = len(kept_ids) - int(fresh.sum())
        if n_overlap:
            _log(
                f"WARNING: {n_overlap:,} of this batch's items were embedded "
                f"by a concurrent run while this one worked; dropping them "
                f"from the shard."
            )
            kept_ids = [i for i, f in zip(kept_ids, fresh) if f]
            kept_matrix = kept_matrix[fresh]

    shard = None
    if len(kept_ids) > 0:
        shard = _write_shard(
            kept_ids,
            kept_matrix,
            model=model,
            dim=dim,
            doc_variant=doc_variant,
            annotation_versions=merged_versions.reindex(kept_ids).tolist(),
        )
        _log(f"Wrote shard {shard} with {len(kept_ids):,} embeddings.")

    had_vector = set(scan["item_id"].tolist())
    remaining = len(todo) - len(slice_ids)
    result.update(
        {
            "embedded": len(kept_ids),
            "reembedded": sum(1 for i in kept_ids if i in had_vector),
            "remaining": remaining,
            "shard": shard,
        }
    )
    if remaining == 0:
        if target != doc_variant:
            # The text is done; the next call makes the mix vectors.
            _log(f"Text '{doc_variant}' done; the mix '{target}' is made next.")
            result["remaining"] = max(1, len(todo) - len(kept_ids))
            return result
        result["switched"] = _maybe_switch(
            model, doc_variant, versions, len(todo) - len(kept_ids), _log
        )
    return result


def load_embeddings(
    reporter=None, model: str | None = None, doc_variant: str | None = None
) -> tuple[list[str], np.ndarray]:
    """Load the embedding store for one scope as ``(item_ids, matrix)``.

    Only shards (and rows) whose ``model`` and ``doc_variant`` stamps match
    are loaded — mixing vectors from different embedding models or different
    texts in one matrix would be geometrically meaningless. Each shard decodes
    at its own stored ``dim``.

    Args:
        reporter: Optional status reporter.
        model: Embedding model id to load; None = the active backend's.
        doc_variant: Document variant to load; None = the active one.

    A video with several stored rows (embedded again after its annotation
    changed version, or two concurrent embed runs writing the same backlog
    slice) is read from its newest row (:func:`latest_row_mask`) — the same
    winner the dense sidecar's index picks, so both read paths return the
    same vector.

    Returns:
        A tuple of the item_id list and an ``(n, dim)`` float32 matrix.
        Returns ``([], empty array)`` when the store holds nothing for the
        scope.
    """
    backend = active_embedding_backend()
    model, doc_variant = _resolve_scope(model, doc_variant)
    empty_dim = backend.dim() if model == backend.model_id() else 0

    # Pass 1 — sizes and ids only (a few MB even at millions of rows), so the
    # result matrix can be preallocated once. The historical accumulate-then-
    # vstack held every per-shard matrix AND the concatenated result at the
    # return (exactly 2x), on top of a ~3.6x per-shard decode transient.
    scan = _scan_scope(model, doc_variant)
    if len(scan) == 0:
        return [], np.empty((0, empty_dim), dtype=np.float32)
    plan = [(str(shard), len(group)) for shard, group in scan.groupby("shard", sort=False)]
    stamped = scan.loc[scan["dim"] > 0, "dim"]
    if len(stamped):
        dim = int(stamped.iloc[0])
    else:
        # Hypothetical pre-`dim`-column shard: derive the width from one row.
        probe = data_io.load_parquet_selective(
            storage_location=STORE_LOCATION,
            filename=plan[0][0],
            columns=["embedding", "model", "doc_variant"],
        )
        probe = probe[_scope_mask(probe, model, doc_variant)]
        dim = len(probe["embedding"].iloc[0]) // 2
        del probe

    # The mask is computed up front so the result matrix is allocated at its
    # final, deduplicated size.
    keep = scan["latest"].to_numpy()
    n_dupes = int(len(keep) - keep.sum())
    if n_dupes:
        logger.info(
            f"Embedding store holds {n_dupes:,} superseded rows for model {model} "
            f"(text {doc_variant}); reading the newest row of each video."
        )

    # Pass 2 — decode each shard's vectors straight into the preallocated
    # matrix (zero-copy Arrow view on the uniform-offset fast path). A shard
    # containing superseded rows decodes via a shard-sized temp instead.
    kept_ids = scan["item_id"].to_numpy(dtype=object)[keep].tolist()
    out = np.empty((len(kept_ids), dim), dtype=np.float32)
    row = 0
    wrote = 0
    for shard, n_rows in plan:
        df = data_io.load_parquet_selective(
            storage_location=STORE_LOCATION,
            filename=shard,
            columns=["embedding", "model", "doc_variant"],
        )
        df = df[_scope_mask(df, model, doc_variant)]
        shard_keep = keep[row : row + n_rows]
        n_kept = int(shard_keep.sum())
        if n_kept == n_rows:
            decode_embeddings_arrow(df["embedding"], out=out, offset=wrote)
        elif n_kept:
            tmp = np.empty((n_rows, dim), dtype=np.float32)
            decode_embeddings_arrow(df["embedding"], out=tmp, offset=0)
            out[wrote : wrote + n_kept] = tmp[shard_keep]
            del tmp
        row += n_rows
        wrote += n_kept
        del df
        if reporter is not None:
            reporter.log(f"Loaded shard {shard} ({n_rows:,} rows)")
    # One space for every annotation version: rows whose version has a stored
    # correction are moved to the reference version's place (a no-op, without
    # a copy, when nothing is stored for the scope).
    if ANNOTATION_VERSION_COL in scan.columns:
        kept_versions = scan[ANNOTATION_VERSION_COL].to_numpy(dtype=object)[keep]
        out, counts = embedding_correction.correct_stored(
            out, kept_versions, embedding_correction.scope_of(model, doc_variant)
        )
        if counts.get("corrected") and reporter is not None:
            reporter.log(f"Corrected to the reference annotation version: {counts['corrected']}")
    return kept_ids, out
