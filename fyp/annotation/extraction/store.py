"""Where extracted fields are kept, and what each video still needs.

Kept like the text vectors (:mod:`fyp.analysis.embeddings`): files are only
ever added, never rewritten. In the ``extracted`` storage location:

* ``extracted__<stamp>_<id>.parquet``: one file per annotation batch, one row
  per video and field: the field's name, tool and extraction version, whether
  it was made (``ok``) or why not (``error``), the vectors as float16 bytes
  (``vector``, and ``per_still`` for the picture), where its raw material is
  (``raw_file``), how long it took, the machine and the library versions.
* ``raw/<field>/<xx>/<platform>__<item_id>__<version>.<ext>``: the raw
  material (``.zip`` of the stills, ``.ogg`` soundtrack), so later tools can
  run without fetching the video again. ``xx`` is the id's last two
  characters, which keeps folders small on a local disk.

The raw material stays on the disk of the machine that made it, never in the
bucket (:func:`raw_place`): in ``[extraction] raw_folder`` when that is set,
with the Hub's own data on a local install, and not at all when the Hub's data
is in the bucket and no folder is set. Each row says where its raw file is
(``raw_where``: ``disk`` = the raw folder of the machine in ``machine``,
``data`` = the Hub's local data, empty = not kept).

Readers take, per video, field and version, the newest row. A field a video
still **needs** is one with no row at all for its current version; a failed
row counts as done unless failures are retried (failures are recorded and kept
apart from the coded fields' failures).
"""

import io
import json
import os
import socket
import threading
import uuid
import zipfile

import numpy as np
import pandas as pd
import pyarrow as pa

import fyp.core.data_io as data_io
from fyp.core.logging_setup import get_logger

logger = get_logger(__name__)

LOCATION = "extracted"
SHARD_PREFIX = "extracted__"
SHARD_SUFFIX = ".parquet"
RAW_FOLDER = "raw"
_INDEX_COLUMNS = ["item_id", "field", "extraction_version", "ok", "created_at"]


def machine_name() -> str:
    """The name rows are stamped with (``FYP_ANNOTATION_MACHINE`` or the host)."""
    return os.environ.get("FYP_ANNOTATION_MACHINE") or socket.gethostname()


def raw_name(field: str, item_id: str, platform: str | None, version: str, ext: str) -> str:
    """The storage name of one video's raw material for one field."""
    item_id = str(item_id)
    safe = "".join(c if c.isalnum() or c in "_-" else "_" for c in f"{platform or 'default'}")
    return f"{RAW_FOLDER}/{field}/{item_id[-2:].rjust(2, '_')}/{safe}__{item_id}__{version}.{ext}"


def zip_files(paths: list[str]) -> bytes:
    """The files in one uncompressed zip (JPEG does not compress further)."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_STORED) as archive:
        for path in paths:
            archive.write(path, arcname=os.path.basename(path))
    return buffer.getvalue()


def raw_place() -> tuple[str, str | None]:
    """Where this machine keeps the stills and soundtrack.

    Returns:
        ``("disk", folder)`` when ``[extraction] raw_folder`` is set;
        ``("data", None)`` with the Hub's own data when that is on this
        machine's disk; ``("", None)`` when they are not kept: ``keep_raw`` is
        off, or the Hub's data is in the bucket and no folder is set.
    """
    from fyp.annotation.extraction.runner import extraction_cf
    from fyp.core.fyp_config import get_config

    cf = extraction_cf()
    if not cf.get("keep_raw", True):
        return "", None
    folder = str(cf.get("raw_folder") or "").strip()
    if folder:
        return "disk", os.path.abspath(os.path.expanduser(folder))
    if get_config().get("data_io", {}).get("use_gcs_for_data"):
        return "", None
    return "data", None


def save_raw(name: str, data: bytes) -> tuple[str, int]:
    """Keep one raw file where this machine keeps them (:func:`raw_place`).

    Returns:
        ``(where, size)``; ``where`` is ``""`` and size 0 when it is not kept.
    """
    where, folder = raw_place()
    if where == "disk":
        path = os.path.join(folder, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        part = f"{path}.part"
        with open(part, "wb") as handle:
            handle.write(data)
        os.replace(part, path)  # same folder, so never across file systems
        return where, len(data)
    if where == "data":
        return where, int(data_io.save_bytes(data=data, storage_location=LOCATION, filename=name))
    return "", 0


def load_raw(name: str, where: str = "data") -> bytes | None:
    """One raw file's bytes, or None when it is not here.

    Args:
        name: The row's ``raw_file``.
        where: The row's ``raw_where``. A ``disk`` file is read from this
            machine's raw folder, so only on the machine that made it.
    """
    if where == "disk":
        _, folder = raw_place()
        path = os.path.join(folder, name) if folder else ""
        if not path or not os.path.exists(path):
            return None
        with open(path, "rb") as handle:
            return handle.read()
    if where == "data":
        return data_io.load_bytes(storage_location=LOCATION, filename=name)
    return None


def _f16(values) -> bytes | None:
    if values is None:
        return None
    return np.asarray(values, dtype=np.float32).astype(np.float16).tobytes()


def write_rows(rows: list[dict]) -> str | None:
    """Add one batch's rows as a new file; returns its name (None when no rows).

    Each row: ``item_id``, ``source_platform``, ``field``, ``tool``,
    ``extraction_version``, ``ok``, ``error``, ``seconds``, ``duration``,
    ``has_sound``, ``vector`` and ``per_still`` (float arrays or None),
    ``count``, ``raw_file``, ``raw_where``, ``raw_bytes`` and ``libraries``
    (a dict).
    """
    if not rows:
        return None
    created = pd.Timestamp.now(tz="UTC")
    machine = machine_name()

    def column(key, default=None):
        return [row.get(key, default) for row in rows]

    vectors = [_f16(v) for v in column("vector")]
    per_still = [_f16(v) for v in column("per_still")]
    dims = [int(np.asarray(v).shape[-1]) if v is not None else 0 for v in column("vector")]
    df = pd.DataFrame(
        {
            "item_id": pd.array([str(i) for i in column("item_id")], dtype="string[pyarrow]"),
            "source_platform": pd.array(column("source_platform"), dtype="string[pyarrow]"),
            "field": pd.array(column("field"), dtype="string[pyarrow]"),
            "tool": pd.array(column("tool"), dtype="string[pyarrow]"),
            "extraction_version": pd.array(column("extraction_version"), dtype="string[pyarrow]"),
            "ok": pd.array([bool(v) for v in column("ok", False)], dtype="bool[pyarrow]"),
            "error": pd.array([v or "" for v in column("error")], dtype="string[pyarrow]"),
            "created_at": pd.array(
                [created] * len(rows), dtype=pd.ArrowDtype(pa.timestamp("ns", tz="UTC"))
            ),
            "seconds": pd.array(column("seconds"), dtype="double[pyarrow]"),
            "duration": pd.array(column("duration"), dtype="double[pyarrow]"),
            "has_sound": pd.array(column("has_sound"), dtype="bool[pyarrow]"),
            "dim": pd.array(dims, dtype="int32[pyarrow]"),
            "vector": pd.array(vectors, dtype=pd.ArrowDtype(pa.large_binary())),
            "per_still": pd.array(per_still, dtype=pd.ArrowDtype(pa.large_binary())),
            "count": pd.array(column("count"), dtype="int32[pyarrow]"),
            "raw_file": pd.array([v or "" for v in column("raw_file")], dtype="string[pyarrow]"),
            "raw_where": pd.array([v or "" for v in column("raw_where")], dtype="string[pyarrow]"),
            "raw_bytes": pd.array(column("raw_bytes"), dtype="int64[pyarrow]"),
            "machine": pd.array([machine] * len(rows), dtype="string[pyarrow]"),
            "libraries": pd.array(
                [json.dumps(v or {}, sort_keys=True) for v in column("libraries")],
                dtype="string[pyarrow]",
            ),
        }
    )
    stamp = created.strftime("%Y%m%dT%H%M%S")
    name = f"{SHARD_PREFIX}{stamp}_{uuid.uuid4().hex[:12]}{SHARD_SUFFIX}"
    data_io.save_parquet(df=df, storage_location=LOCATION, filename=name)
    return name


def list_shards() -> list[str]:
    """The names of every rows file, oldest first."""
    return sorted(
        name
        for name in data_io.listdir(storage_location=LOCATION)
        if name.startswith(SHARD_PREFIX) and name.endswith(SHARD_SUFFIX)
    )


# Rows files never change once written, so each is read once per process.
_INDEX_CACHE: dict[str, pd.DataFrame] = {}
_INDEX_LOCK = threading.Lock()


def index(columns: list[str] | None = None) -> pd.DataFrame:
    """Every row's index columns (``item_id``, ``field``, ``extraction_version``,
    ``ok``, ``created_at``), all files together."""
    names = list_shards()
    with _INDEX_LOCK:
        for name in names:
            if name not in _INDEX_CACHE:
                _INDEX_CACHE[name] = data_io.load_parquet_selective(
                    storage_location=LOCATION, filename=name, columns=_INDEX_COLUMNS
                )
        frames = [_INDEX_CACHE[n] for n in names]
    if not frames:
        return pd.DataFrame({c: pd.Series(dtype="object") for c in _INDEX_COLUMNS})
    df = pd.concat(frames, ignore_index=True)
    df["item_id"] = df["item_id"].astype(str)
    return df


def needs(item_ids, fields: list[dict], retry_failed: bool = False) -> dict[str, list[str]]:
    """The fields each video still needs at their current versions.

    Args:
        item_ids: The videos.
        fields: The contract's extracted fields (``spec.extracted_fields``).
        retry_failed: Count a field that failed as still needed.

    Returns:
        ``{item_id: [field names]}`` for the videos that need any.
    """
    ids = [str(i) for i in item_ids]
    if not ids or not fields:
        return {}
    df = index()
    current = {f["name"]: f["version"] for f in fields}
    df = df[df["item_id"].isin(set(ids))]
    df = df[df["field"].map(current) == df["extraction_version"]]
    if retry_failed:
        df = df[df["ok"].fillna(False).astype(bool)]
    have: dict[str, set] = {}
    for item_id, field in zip(df["item_id"], df["field"]):
        have.setdefault(item_id, set()).add(field)
    order = [f["name"] for f in fields]
    out = {}
    for item_id in ids:
        missing = [name for name in order if name not in have.get(item_id, set())]
        if missing:
            out[item_id] = missing
    return out


def load_vectors(field: str, version: str, item_ids=None) -> tuple[list[str], np.ndarray]:
    """The newest vector of one field and version per video.

    Returns:
        ``(item_ids, matrix)``; videos without a vector (failed, or no sound)
        are left out.
    """
    wanted = None if item_ids is None else {str(i) for i in item_ids}
    frames = []
    for name in list_shards():
        df = data_io.load_parquet_selective(
            storage_location=LOCATION,
            filename=name,
            columns=["item_id", "field", "extraction_version", "ok", "created_at", "dim", "vector"],
        )
        df = df[(df["field"] == field) & (df["extraction_version"] == version)]
        df = df[df["ok"].fillna(False).astype(bool) & df["vector"].notna()]
        if wanted is not None:
            df = df[df["item_id"].astype(str).isin(wanted)]
        if len(df):
            frames.append(df)
    if not frames:
        return [], np.empty((0, 0), dtype=np.float32)
    df = pd.concat(frames, ignore_index=True).sort_values("created_at", kind="stable")
    df = df.drop_duplicates(subset=["item_id"], keep="last")
    dim = int(df["dim"].iloc[0])
    matrix = np.empty((len(df), dim), dtype=np.float32)
    for row, raw in enumerate(df["vector"]):
        matrix[row] = np.frombuffer(raw, dtype=np.float16)
    return df["item_id"].astype(str).tolist(), matrix
