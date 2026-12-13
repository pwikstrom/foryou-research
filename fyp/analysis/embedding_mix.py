"""Picture and sound beside the text: one vector per video from three parts.

A *mix* text (:data:`fyp.analysis.embeddings.MIX_VARIANTS`, e.g. ``"b1e1mix"``)
is not embedded from words. Each of its vectors joins three parts of a video:

* **text**: the video's vector under the mix's base text (``"b1e1"`` for
  ``"b1e1mix"``), corrected to the reference annotation version as every text
  vector is (:mod:`fyp.analysis.embedding_correction`);
* **picture**: its SigLIP 2 vector, the contract's ``picture_vector`` field;
* **sound**: its CLAP vector, the contract's ``sound_vector`` field.

Each part is centred on a fixed centre and scaled to length 1, multiplied by
the square root of its share, and the three are put side by side. The dot
product of two such vectors is then the shares' weighted average of the
parts' cosine similarities: with shares 0.8/0.1/0.1, 0.8 times the text
similarity plus 0.1 times the picture similarity plus 0.1 times the sound
similarity. A part a video lacks (no soundtrack, a failed field, not made yet)
is zeros. The shares are ``[embedding] picture_share`` and ``sound_share``;
the text gets the rest.

Mix vectors are stored like text vectors, in shards of their own
(``video_embeddings_<mix>__*.parquet``), so the readers, the switch from one
text to another, the hold (``read_doc_variant``), the dense store, the map and
the sessions use them as they use any text. Each row records what it was made
from: the text row (``source_ns``), the parts it had and their versions
(``parts``), and the shares, centres and stored corrections (``basis``). When
any of that changes, the video's mix vector is made again from stored vectors:
nothing is embedded again, so changing a share costs no model calls.

The centres are fixed per mix (``embedding_mix_centres__<model>__doc-<mix>.json``
in ``recoded``): the corpus mean of the corrected text vectors and the mean
picture and sound vectors when they are first needed. They are made again,
and with them every mix vector, when the stored corrections or a part's
version change.

The mix's store keeps one row per video (decision 0035). Text vectors keep
their older rows, because they cost money to make again; mix rows are made
from stored vectors and can always be made again. So once every video has a
current mix row, :func:`retire_superseded` takes the older rows out: a shard
holding only superseded rows is deleted, and a shard holding some current
rows has them copied into a fresh shard first. A shard is deleted only when
every row in it is held, as new or newer, by a shard that stays and was read
back, so a dropped connection half way leaves both rows, never neither.

Picture and sound vectors are read from a compact copy, folded from the
annotation rows files (``extracted__*.parquet``, read once each) into
``picture_sound__*.parquet`` in the ``extracted`` location, with
``picture_sound_folded.json`` naming the rows files already folded. Both only
ever grow. A fold that stops half way (a dropped connection, a deadline)
leaves files unnamed, and the next fold reads them again; a vector folded
twice is the same vector.
"""

import hashlib
import json
import time
import uuid

import numpy as np
import pandas as pd
import pyarrow as pa

import fyp.core.data_io as data_io
from fyp.analysis import embedding_correction, embedding_store, embeddings
from fyp.core.logging_setup import get_logger

logger = get_logger(__name__)

# The contract's extracted fields that make each part.
PART_FIELDS = {"picture": "picture_vector", "sound": "sound_vector"}
PARTS = ("picture", "sound")

# The compact copy of the picture and sound vectors, beside the rows files.
PARTS_LOCATION = "extracted"
ROWS_PREFIX = "extracted__"
COMPACT_PREFIX = "picture_sound__"
COMPACT_SUFFIX = ".parquet"
FOLDED_FILE = "picture_sound_folded.json"

CENTRES_PREFIX = "embedding_mix_centres__"
DEFAULT_SHARES = {"picture": 0.1, "sound": 0.1}

# One fold reads rows files for at most this long, so a refresh link stays
# well inside its deadline; the next link carries on.
FOLD_SECONDS = 600
# Mix vectors made per call. They are made from stored vectors only, so a
# call is bounded by memory, not by model calls.
MIX_BATCH = 100_000

_MIX_COLUMNS = ["item_id", "model", "created_at", "source_ns", "parts", "basis"]


# ---- settings ---------------------------------------------------------------


def shares() -> dict[str, float]:
    """The share of each part: ``{"text", "picture", "sound"}``, summing to 1.

    Read from ``[embedding] picture_share`` and ``sound_share`` (0.1 each when
    unset); the text gets the rest.

    Raises:
        ValueError: When a share is negative or picture and sound leave the
            text nothing.
    """
    cf = embeddings._embedding_cf()
    out = {}
    for part in PARTS:
        value = cf.get(f"{part}_share")
        out[part] = float(DEFAULT_SHARES[part] if value is None else value)
        if out[part] < 0:
            raise ValueError(f"[embedding] {part}_share must not be negative")
    out["text"] = 1.0 - out["picture"] - out["sound"]
    if out["text"] <= 0:
        raise ValueError("[embedding] picture_share and sound_share must leave the text a share")
    return out


def part_versions() -> dict[str, str | None]:
    """The current version of each part's field in the contract (None = not declared)."""
    from fyp.annotation.extraction import spec

    try:
        fields = {f["name"]: f["version"] for f in spec.extracted_fields()}
    except Exception as exc:  # an unreadable contract: no picture or sound
        logger.warning(f"Extracted fields unavailable ({exc}); mixing text only")
        fields = {}
    return {part: fields.get(field) for part, field in PART_FIELDS.items()}


# ---- the compact copy of picture and sound -----------------------------------


def _rows_files() -> list[str]:
    return sorted(
        n
        for n in data_io.listdir(storage_location=PARTS_LOCATION)
        if n.startswith(ROWS_PREFIX) and n.endswith(COMPACT_SUFFIX)
    )


def _compact_files() -> list[str]:
    return sorted(
        n
        for n in data_io.listdir(storage_location=PARTS_LOCATION)
        if n.startswith(COMPACT_PREFIX) and n.endswith(COMPACT_SUFFIX)
    )


def folded_files() -> set[str]:
    """The rows files whose picture and sound vectors are in the compact copy."""
    if not data_io.exists(storage_location=PARTS_LOCATION, filename=FOLDED_FILE):
        return set()
    record = data_io.load_json(storage_location=PARTS_LOCATION, filename=FOLDED_FILE)
    return set(record.get("files", [])) if isinstance(record, dict) else set()


def fold_new(max_seconds: float = FOLD_SECONDS, log=logger.info) -> dict:
    """Copy the picture and sound vectors of rows files not yet folded.

    Reads rows files for at most ``max_seconds`` (at least one), writes their
    vectors as one new compact file, then names the files as folded.

    Returns:
        ``{"folded": files read, "vectors": vectors copied, "left": files
        still to fold}``.
    """
    done = folded_files()
    todo = [n for n in _rows_files() if n not in done]
    if not todo:
        return {"folded": 0, "vectors": 0, "left": 0}
    start = time.monotonic()
    frames, used = [], []
    for name in todo:
        if used and time.monotonic() - start > max_seconds:
            break
        df = data_io.load_parquet_selective(
            storage_location=PARTS_LOCATION,
            filename=name,
            columns=["item_id", "field", "extraction_version", "ok", "created_at", "dim", "vector"],
            filters=[("field", "in", list(PART_FIELDS.values()))],
        )
        if df is not None and len(df):
            df = df[df["ok"].fillna(False).astype(bool) & df["vector"].notna()]
            if len(df):
                frames.append(df.drop(columns=["ok"]))
        used.append(name)
    vectors = 0
    if frames:
        table = pd.concat(frames, ignore_index=True)
        vectors = len(table)
        stamp = pd.Timestamp.now(tz="UTC").strftime("%Y%m%dT%H%M%S")
        data_io.save_parquet(
            df=table,
            storage_location=PARTS_LOCATION,
            filename=f"{COMPACT_PREFIX}{stamp}_{uuid.uuid4().hex[:12]}{COMPACT_SUFFIX}",
        )
    names = sorted(used)

    def _mutate(record):
        record = record if isinstance(record, dict) else {}
        files = sorted(set(record.get("files", [])) | set(names))
        return {"files": files, "updated_at": pd.Timestamp.now(tz="UTC").isoformat()}

    data_io.update_json(
        storage_location=PARTS_LOCATION, filename=FOLDED_FILE, mutate=_mutate, default={}
    )
    left = len(todo) - len(used)
    log(f"Picture and sound: folded {len(used):,} rows files ({vectors:,} vectors), {left:,} left.")
    return {"folded": len(used), "vectors": vectors, "left": left}


def load_parts(versions: dict[str, str | None]) -> dict[str, tuple[pd.Index, np.ndarray]]:
    """The newest picture and sound vector per video, at the given versions.

    Returns:
        ``{part: (item_ids, float16 matrix)}`` for each part with a version
        and at least one vector.
    """
    wanted = {PART_FIELDS[p]: (p, v) for p, v in versions.items() if v}
    if not wanted:
        return {}
    frames = []
    for name in _compact_files():
        df = data_io.load_parquet_selective(
            storage_location=PARTS_LOCATION,
            filename=name,
            columns=["item_id", "field", "extraction_version", "created_at", "vector"],
            filters=[("field", "in", list(wanted))],
        )
        if df is None or len(df) == 0:
            continue
        keep = np.zeros(len(df), dtype=bool)
        for field, (_, version) in wanted.items():
            keep |= ((df["field"] == field) & (df["extraction_version"] == version)).to_numpy(
                dtype=bool
            )
        if keep.any():
            frames.append(df[keep])
    out = {}
    if not frames:
        return out
    table = pd.concat(frames, ignore_index=True)
    table["item_id"] = table["item_id"].astype(str)
    for field, (part, _) in wanted.items():
        rows = table[table["field"] == field]
        if len(rows) == 0:
            continue
        rows = rows.iloc[
            embeddings.latest_row_mask(rows["item_id"].to_numpy(), embeddings._created_ns(rows))
        ]
        out[part] = (
            pd.Index(rows["item_id"].to_numpy(dtype=object), dtype=object),
            embeddings.decode_embeddings_arrow(rows["vector"], dtype=np.float16),
        )
    return out


# ---- centres ----------------------------------------------------------------


def _scope_name(model: str, mix_variant: str) -> str:
    safe = "".join(c if (c.isalnum() or c in "._-") else "_" for c in model)
    return f"{safe}__doc-{mix_variant}"


def _centres_filename(model: str, mix_variant: str) -> str:
    return f"{CENTRES_PREFIX}{_scope_name(model, mix_variant)}.json"


def load_centres(model: str, mix_variant: str) -> dict | None:
    """The stored centres of a mix (lists of floats), or None."""
    name = _centres_filename(model, mix_variant)
    if not data_io.exists(storage_location=embeddings.STORE_LOCATION, filename=name):
        return None
    record = data_io.load_json(storage_location=embeddings.STORE_LOCATION, filename=name)
    return record if isinstance(record, dict) and record.get("id") else None


def _centres_fit(record: dict | None, stamp: str, versions: dict, parts: dict) -> bool:
    """Whether stored centres still belong to the corrections and parts in force."""
    if record is None or record.get("corrections") != stamp:
        return False
    for part in PARTS:
        has = part in parts
        if record.get("versions", {}).get(part) != (versions.get(part) if has else None):
            return False
    return True


def make_centres(model: str, mix_variant: str, stamp: str, versions: dict, parts: dict) -> dict:
    """Compute and store a mix's centres from the vectors stored now."""
    base = embeddings.MIX_VARIANTS[mix_variant]
    text_mean, count, _ = embedding_store.get_corpus_mean(model, doc_variant=base)
    record = {
        "corrections": stamp,
        "versions": {p: (versions.get(p) if p in parts else None) for p in PARTS},
        "text": np.asarray(text_mean, dtype=np.float64).tolist(),
        "videos": {"text": int(count)},
        "made_at": pd.Timestamp.now(tz="UTC").isoformat(),
    }
    for part in PARTS:
        if part in parts:
            matrix = parts[part][1]
            record[part] = matrix.astype(np.float64).mean(axis=0).tolist()
            record["videos"][part] = int(len(matrix))
        else:
            record[part] = None
    digest = hashlib.sha256(
        json.dumps({k: record[k] for k in ("text", "picture", "sound")}).encode("utf-8")
    ).hexdigest()
    record["id"] = digest[:16]
    data_io.save_json(
        data=record,
        storage_location=embeddings.STORE_LOCATION,
        filename=_centres_filename(model, mix_variant),
    )
    return record


# ---- joining ----------------------------------------------------------------


def _unit_rows(matrix: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    return np.divide(matrix, norms, out=np.zeros_like(matrix), where=norms > 0)


def join(
    text: np.ndarray,
    picture: np.ndarray | None,
    sound: np.ndarray | None,
    centres: dict,
    share: dict,
) -> np.ndarray:
    """Join the parts of a batch of videos into mix vectors.

    Args:
        text: Corrected text vectors, ``(n, d_text)``.
        picture: Picture vectors ``(n, d_picture)`` with a zero row where a
            video has none, or None when the mix has no picture part.
        sound: The same for sound.
        centres: :func:`make_centres`'s record.
        share: :func:`shares`.

    Returns:
        ``(n, d)`` float32: each part centred, at length 1, times the square
        root of its share, side by side.
    """
    blocks = [
        _unit_rows(text.astype(np.float64) - np.asarray(centres["text"], dtype=np.float64))
        * np.sqrt(share["text"])
    ]
    for part, matrix in (("picture", picture), ("sound", sound)):
        if matrix is None or centres.get(part) is None:
            continue
        present = np.abs(matrix).sum(axis=1) > 0
        block = np.zeros(matrix.shape, dtype=np.float64)
        block[present] = _unit_rows(
            matrix[present].astype(np.float64) - np.asarray(centres[part], dtype=np.float64)
        )
        blocks.append(block * np.sqrt(share[part]))
    return np.hstack(blocks).astype(np.float32)


def _basis(share: dict, centres: dict, stamp: str) -> str:
    return (
        f"shares={share['text']:.4f}/{share['picture']:.4f}/{share['sound']:.4f};"
        f"centres={centres['id']};corrections={stamp or '-'}"
    )


def _as_ns(values) -> np.ndarray:
    """Exact int64 nanoseconds from stored ints or digit strings; -1 where missing.

    Times in nanoseconds (about 1.8e18) do not fit a float exactly, so they are
    never allowed to pass through one.
    """
    series = pd.Series(values)
    if pd.api.types.is_integer_dtype(series.dtype) and not series.isna().any():
        return series.to_numpy(dtype=np.int64)
    out = np.full(len(series), -1, dtype=np.int64)
    for i, value in enumerate(series.to_numpy(dtype=object)):
        if value is None or value is pd.NA or value == "":
            continue
        if isinstance(value, float):
            if np.isnan(value):
                continue
            raise ValueError("a stored source time was a float and may have lost precision")
        out[i] = int(value)
    return out


def _scan_mix(model: str, mix_variant: str) -> pd.DataFrame:
    """The newest mix row per video: ``item_id`` → ``source_ns``, ``parts``, ``basis``."""
    frames = []
    for shard in embeddings._list_shards(mix_variant):
        df = data_io.load_parquet_selective(
            storage_location=embeddings.STORE_LOCATION, filename=shard, columns=_MIX_COLUMNS
        )
        if df is None or len(df) == 0:
            continue
        df = df[embeddings._model_mask(df, model)]
        if len(df):
            frames.append(
                pd.DataFrame(
                    {
                        "item_id": df["item_id"].astype(str).to_numpy(dtype=object),
                        "created_ns": embeddings._created_ns(df),
                        "source_ns": _as_ns(df["source_ns"]),
                        "parts": df["parts"].astype("string").fillna("").to_numpy(dtype=object),
                        "basis": df["basis"].astype("string").fillna("").to_numpy(dtype=object),
                    }
                )
            )
    if not frames:
        return pd.DataFrame(
            columns=["source_ns", "parts", "basis"], index=pd.Index([], dtype=object)
        )
    table = pd.concat(frames, ignore_index=True)
    table = table[
        embeddings.latest_row_mask(table["item_id"].to_numpy(), table["created_ns"].to_numpy())
    ]
    return table.set_index("item_id")[["source_ns", "parts", "basis"]]


def _write_mix_shard(
    item_ids, matrix, model, mix_variant, versions, source_ns, parts, basis
) -> str:
    created = pd.Timestamp.now(tz="UTC")
    n = len(item_ids)
    df = pd.DataFrame(
        {
            "item_id": pd.array(list(item_ids), dtype="string[pyarrow]"),
            "embedding": pd.array(
                embeddings._encode_matrix(matrix), dtype=pd.ArrowDtype(pa.large_binary())
            ),
            "model": pd.array([model] * n, dtype="string[pyarrow]"),
            "dim": pd.array([int(matrix.shape[1])] * n, dtype="int32[pyarrow]"),
            "created_at": pd.array(
                [created] * n, dtype=pd.ArrowDtype(pa.timestamp("ns", tz="UTC"))
            ),
            "doc_variant": pd.array([mix_variant] * n, dtype="string[pyarrow]"),
            embeddings.ANNOTATION_VERSION_COL: pd.array(list(versions), dtype="string[pyarrow]"),
            "source_ns": pd.array(list(source_ns), dtype="int64[pyarrow]"),
            "parts": pd.array(list(parts), dtype="string[pyarrow]"),
            "basis": pd.array([basis] * n, dtype="string[pyarrow]"),
        }
    )
    shard = f"{embeddings.shard_prefix(mix_variant)}{uuid.uuid4().hex}{embeddings.SHARD_SUFFIX}"
    data_io.save_parquet(df=df, storage_location=embeddings.STORE_LOCATION, filename=shard)
    return shard


def _shard_rows(model: str, shard: str) -> pd.DataFrame | None:
    """A mix shard's ``item_id`` and ``created_ns`` per row; None when it holds another model's rows."""
    df = data_io.load_parquet_selective(
        storage_location=embeddings.STORE_LOCATION,
        filename=shard,
        columns=["item_id", "model", "created_at"],
    )
    if df is None:
        return pd.DataFrame({"item_id": [], "created_ns": []})
    if not embeddings._model_mask(df, model).all():
        return None
    return pd.DataFrame(
        {
            "item_id": df["item_id"].astype(str).to_numpy(dtype=object),
            "created_ns": embeddings._created_ns(df),
        }
    )


def _covered(rows: pd.DataFrame, others: pd.DataFrame) -> bool:
    """Whether every row in ``rows`` is held, as new or newer, by a row in ``others``."""
    if len(rows) == 0:
        return True
    if len(others) == 0:
        return False
    best = others.groupby("item_id", sort=False)["created_ns"].max()
    theirs = best.reindex(rows["item_id"].to_numpy()).to_numpy(dtype=float)
    return bool((~np.isnan(theirs) & (theirs >= rows["created_ns"].to_numpy(dtype=float))).all())


def retire_superseded(model: str, mix_variant: str, log=logger.info) -> dict:
    """Keep one row per video in a mix's store: retire the rows a newer one replaced.

    Called once every video has a current mix row. Steps, each safe to stop
    after:

    1. Every shard holding both current and superseded rows has its current
       rows copied, unchanged (same vectors, same times), into a fresh shard,
       which is read back and checked.
    2. Each shard is deleted only if every row in it is held, as new or
       newer, by the shards that stay. The check is made again before each
       deletion against what is left, so two shards holding the same rows
       never both go.

    Text stores never come here: their older rows cost money to make again.
    The dense store sees a retired shard vanish and drops its part without a
    rebuild (:func:`fyp.analysis.embedding_store.ensure_dense_store`).

    Returns:
        ``{"copied": rows copied, "retired": shards deleted, "kept": shards left}``.
    """
    if mix_variant not in embeddings.MIX_VARIANTS:
        raise ValueError(f"'{mix_variant}' is not a mix; its older rows are kept")
    out = {"copied": 0, "retired": 0, "kept": 0}
    tables: dict[str, pd.DataFrame] = {}
    for shard in sorted(embeddings._list_shards(mix_variant)):
        rows = _shard_rows(model, shard)
        if rows is not None:
            tables[shard] = rows
    if not tables:
        return out
    names = list(tables)
    table = pd.concat(
        [t.assign(shard=name) for name, t in tables.items()], ignore_index=True, copy=False
    )
    win = embeddings.latest_row_mask(table["item_id"].to_numpy(), table["created_ns"].to_numpy())
    table["win"] = win
    per_shard = table.groupby("shard", sort=False)["win"].agg(["sum", "size"])
    partial = [n for n in names if 0 < per_shard.loc[n, "sum"] < per_shard.loc[n, "size"]]
    stale = [n for n in names if per_shard.loc[n, "sum"] < per_shard.loc[n, "size"]]
    if not stale:
        out["kept"] = len(names)
        return out

    # 1. Copy the current rows out of shards that also hold superseded ones.
    for shard in partial:
        full = data_io.load_parquet_selective(
            storage_location=embeddings.STORE_LOCATION, filename=shard
        )
        keep = table.loc[table["shard"] == shard, "win"].to_numpy(dtype=bool)
        if full is None or len(full) != len(keep):
            log(f"Mix '{mix_variant}': {shard} changed while being read; left as it is.")
            continue
        copy = full[keep].reset_index(drop=True)
        name = f"{embeddings.shard_prefix(mix_variant)}{uuid.uuid4().hex}{embeddings.SHARD_SUFFIX}"
        data_io.save_parquet(df=copy, storage_location=embeddings.STORE_LOCATION, filename=name)
        back = data_io.load_parquet_selective(
            storage_location=embeddings.STORE_LOCATION, filename=name
        )
        same = (
            back is not None
            and len(back) == len(copy)
            and (
                back["item_id"].astype(str).to_numpy() == copy["item_id"].astype(str).to_numpy()
            ).all()
            and (embeddings._created_ns(back) == embeddings._created_ns(copy)).all()
            and back["embedding"].tolist() == copy["embedding"].tolist()
        )
        if not same:
            data_io.remove(storage_location=embeddings.STORE_LOCATION, filename=name)
            log(f"Mix '{mix_variant}': the copy of {shard} did not read back; left as it is.")
            continue
        tables[name] = _shard_rows(model, name)
        out["copied"] += len(copy)
        del full, copy, back

    # 2. Read every shard back once, then delete each stale shard whose rows
    # the shards left still hold.
    fresh = {n: _shard_rows(model, n) for n in tables}
    if any(t is None or len(t) != len(tables[n]) for n, t in fresh.items()):
        log(f"Mix '{mix_variant}': the store changed during retirement; nothing retired.")
        out["kept"] = len(tables)
        return out
    for shard in stale:
        others = [n for n in tables if n != shard]
        present = set(embeddings._list_shards(mix_variant))
        if not all(n in present for n in others):
            log(f"Mix '{mix_variant}': a shard went missing during retirement; stopping.")
            break
        if not _covered(tables[shard], pd.concat([fresh[n] for n in others], ignore_index=True)):
            continue
        data_io.remove(storage_location=embeddings.STORE_LOCATION, filename=shard)
        del tables[shard]
        out["retired"] += 1
    out["kept"] = len(tables)
    log(
        f"Mix '{mix_variant}': retired {out['retired']} shard(s) of superseded rows "
        f"({out['copied']:,} current rows copied first); {out['kept']} shard(s) kept."
    )
    return out


def mix_pending(model: str, mix_variant: str, batch_size: int = MIX_BATCH, log=logger.info) -> dict:
    """Make the mix vectors that are missing or out of date, up to ``batch_size``.

    Folds new picture and sound vectors first; while rows files are left to
    fold, no mix vector is made (it would be made again once its parts
    arrive). A video needs a mix vector when it has a text vector under the
    base text and no mix vector, or one made from another text vector, other
    parts, or other shares, centres or corrections. When none is left,
    readers are switched to the mix once it covers the corpus
    (:func:`fyp.analysis.embeddings._maybe_switch`, which also honours the
    hold).

    Returns:
        ``{"mixed", "remaining", "folded", "switched", "shard", "retired"}``.
    """
    base = embeddings.MIX_VARIANTS[mix_variant]
    result = {
        "mixed": 0,
        "remaining": 0,
        "folded": 0,
        "switched": False,
        "shard": None,
        "retired": 0,
    }
    fold = fold_new(max_seconds=FOLD_SECONDS, log=log)
    result["folded"] = fold["folded"]
    versions = embeddings.annotated_ok_versions()
    if fold["left"]:
        result["remaining"] = len(versions)
        log("The mix waits until every rows file is folded.")
        return result

    text = embeddings._scan_scope(model, base)
    text = text[text["latest"]].set_index("item_id")
    have_text = versions.index[versions.index.isin(text.index)]
    pv = part_versions()
    parts = load_parts(pv)
    stamp = embedding_correction.state(base) or ""
    centres = load_centres(model, mix_variant)
    if not _centres_fit(centres, stamp, pv, parts):
        log(f"Making the centres of '{mix_variant}'...")
        centres = make_centres(model, mix_variant, stamp, pv, parts)
    share = shares()
    basis = _basis(share, centres, stamp)

    # Which parts each video has now, as recorded on its mix row.
    has = {}
    labels = np.full(len(have_text), "", dtype=object)
    for part in PARTS:
        if centres.get(part) is None or part not in parts:
            continue
        has[part] = have_text.isin(parts[part][0])
        tag = f"{part}={centres['versions'][part]}"
        labels = np.where(has[part], np.where(labels == "", tag, labels + ";" + tag), labels)
    current = pd.DataFrame(
        {
            "source_ns": text["created_ns"].reindex(have_text).to_numpy(dtype=np.int64),
            "parts": labels,
        },
        index=have_text,
    )
    # Lined up with fill values, never NaN: a gap would turn the stored
    # nanosecond times into floats, which cannot hold them exactly, and every
    # stored row would then look out of date.
    stored = _scan_mix(model, mix_variant)
    present = have_text.isin(stored.index)
    stored_ns = stored["source_ns"].reindex(have_text, fill_value=-1).to_numpy(dtype=np.int64)
    stored_basis = stored["basis"].reindex(have_text, fill_value="").to_numpy(dtype=object)
    stored_parts = stored["parts"].reindex(have_text, fill_value="").to_numpy(dtype=object)
    need = (
        ~present
        | (stored_basis != basis)
        | (stored_ns != current["source_ns"].to_numpy(dtype=np.int64))
        | (stored_parts != current["parts"].to_numpy(dtype=object))
    )
    todo = have_text[need][:batch_size]
    pending_after = int(need.sum()) - len(todo)
    log(
        f"Mix '{mix_variant}': {len(have_text):,} videos with a '{base}' vector, "
        f"{int(need.sum()):,} need a mix vector; making {len(todo):,}."
    )

    if len(todo):
        embedding_store.ensure_dense_store(model, doc_variant=base)
        index = embedding_store.load_index(model, base)
        rows, found = index.lookup(todo)
        ids = todo[found]
        text_vectors = embedding_store.read_vectors(model, rows, index)
        blocks = {}
        for part in PARTS:
            if part not in has:
                blocks[part] = None
                continue
            part_ids, matrix = parts[part]
            pos = part_ids.get_indexer(ids)
            block = np.zeros((len(ids), matrix.shape[1]), dtype=np.float32)
            block[pos >= 0] = matrix[pos[pos >= 0]]
            blocks[part] = block
        mixed = join(text_vectors, blocks["picture"], blocks["sound"], centres, share)
        cur = current.reindex(ids)
        result["shard"] = _write_mix_shard(
            ids.tolist(),
            mixed,
            model,
            mix_variant,
            versions.reindex(ids).fillna("").tolist(),
            cur["source_ns"].tolist(),
            cur["parts"].tolist(),
            basis,
        )
        result["mixed"] = len(ids)
        missing = len(todo) - len(ids)
        if missing:
            log(f"WARNING: {missing:,} videos had no vector in the '{base}' dense store.")
        log(
            f"Wrote {result['shard']} with {len(ids):,} mix vectors ({mixed.shape[1]} numbers each)."
        )

    lacking = len(versions) - len(have_text) + pending_after
    result["remaining"] = pending_after
    if pending_after == 0:
        # Every video has a current mix row: the older ones can go. A clean-up
        # that stops half way (a dropped connection) leaves both rows and is
        # finished by the next call, so it never fails the run.
        try:
            result["retired"] = retire_superseded(model, mix_variant, log=log)["retired"]
        except Exception as exc:
            log(f"WARNING: retiring superseded mix rows stopped ({exc}); the next run goes on.")
        result["switched"] = embeddings._maybe_switch(model, mix_variant, versions, lacking, log)
    return result
