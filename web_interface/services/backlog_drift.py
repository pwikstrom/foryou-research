"""A weekly check that a machine's annotator still answers as it did.

A second machine annotates the backlog for months. If anything under the model
changes (a library update, a different model file, a changed setting that does
not change the annotation version), its answers can drift without any error.
This check catches that: once a week the backlog annotator annotates the same
small set of videos again and compares the answers with the first time it did.

The local model answers with temperature 0, so the same video should get the
same answer, field for field. The check counts how many answers are identical,
the share of fields that agree, and how similar the free-text fields are.

Everything stays on the machine, in one folder (``--drift-dir`` or
``FYP_BACKLOG_DRIFT_DIR``); nothing is written to the shared storage except a
summary in the worker's status::

    drift_ids.txt     the videos, one id per line (written by ``drift --init``)
    baseline.jsonl    the first run's answers, compared with from then on
    runs/<stamp>.jsonl  each run's answers
    summaries.jsonl   one line per run
    state.json        when the last run was, and whether one was asked for

When the machine also makes the contract's extracted fields, the same videos'
picture and sound vectors are made again too, and compared with the first time
by how similar each video's vector is (``extracted_baseline.jsonl``; the run's
vectors in ``runs/<stamp>_extracted.jsonl``). The tools are fixed, so on one
machine the vectors should come out the same; a new tool version starts a new
baseline.

The check runs between chunks, never alongside one, so the machine's model
copies are never asked to hold more than they do for the backlog.
"""

import difflib
import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

DRIFT_DIR_ENV = "FYP_BACKLOG_DRIFT_DIR"
IDS_FILE = "drift_ids.txt"
BASELINE_FILE = "baseline.jsonl"
SUMMARIES_FILE = "summaries.jsonl"
STATE_FILE = "state.json"
RUNS_DIR = "runs"
INTERVAL = timedelta(days=7)
# Below this share of agreeing fields a run is reported as drifted (provisional:
# set before the first weekly runs show how much a stable model varies).
AGREEMENT_FLOOR = 0.9
# A run in which fewer than this share of the videos got an answer compares
# nothing and is reported as failed; a baseline is never made from one.
MIN_ANSWERED_SHARE = 0.5
# Free-text fields compared by how similar their text is, besides exact equality.
TEXT_FIELDS = ("transcript", "video_story", "main_activity")
EXTRACTED_BASELINE_FILE = "extracted_baseline.jsonl"
# Below this similarity (cosine) between a video's vector now and in the
# baseline, the extracted fields are reported as drifted (provisional, like
# AGREEMENT_FLOOR: fixed tools on one machine should give 1.0 or very near it).
VECTOR_FLOOR = 0.999


def default_dir() -> str | None:
    return os.environ.get(DRIFT_DIR_ENV) or None


def _now() -> datetime:
    return datetime.now(UTC)


def _path(directory: str, name: str) -> str:
    return os.path.join(directory, name)


def _read_json(path: str, default):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return default


def _write_json(path: str, data) -> None:
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=1)
    os.replace(tmp, path)


def _read_rows(path: str) -> dict:
    rows = {}
    try:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                if line.strip():
                    row = json.loads(line)
                    rows[str(row.get("item_id"))] = row
    except OSError:
        pass
    return rows


def _write_rows(path: str, rows) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, default=str) + "\n")


def drift_ids(directory: str) -> list[str]:
    """The videos of the check, or an empty list when it has not been set up."""
    try:
        with open(_path(directory, IDS_FILE), encoding="utf-8") as handle:
            return [line.split(",")[0].strip() for line in handle if line.strip()]
    except OSError:
        return []


def init(directory: str, item_ids) -> int:
    """Set up the check with these videos. The next run becomes the baseline.

    An earlier baseline is kept under a dated name, not deleted.

    Returns:
        The number of videos.
    """
    ids = list(dict.fromkeys(str(i).strip() for i in item_ids if str(i).strip()))
    os.makedirs(directory, exist_ok=True)
    with open(_path(directory, IDS_FILE), "w", encoding="utf-8") as handle:
        handle.write("\n".join(ids) + "\n")
    baseline = _path(directory, BASELINE_FILE)
    if os.path.exists(baseline):
        os.replace(baseline, _path(directory, f"baseline_until_{_now():%Y%m%dT%H%M%S}.jsonl"))
    state = _read_json(_path(directory, STATE_FILE), {})
    state.update({"requested": True, "initialised_at": _now().isoformat()})
    _write_json(_path(directory, STATE_FILE), state)
    return len(ids)


def request(directory: str) -> None:
    """Ask for a run at the next chunk boundary, whenever the last one was."""
    os.makedirs(directory, exist_ok=True)
    state = _read_json(_path(directory, STATE_FILE), {})
    state["requested"] = True
    _write_json(_path(directory, STATE_FILE), state)


def due(directory: str | None, now: datetime | None = None) -> bool:
    """True when the check is set up and a run was asked for or a week has passed."""
    if not directory or not drift_ids(directory):
        return False
    state = _read_json(_path(directory, STATE_FILE), {})
    if state.get("requested"):
        return True
    try:
        last = datetime.fromisoformat(str(state.get("last_run_at")))
    except (TypeError, ValueError):
        return True
    return (now or _now()) - last >= INTERVAL


def _answer(row: dict) -> dict | None:
    if str(row.get("finish_reason")) != "STOP":
        return None
    try:
        parsed = json.loads(row.get("response") or "null")
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _same(a, b) -> bool:
    return json.dumps(a, sort_keys=True, default=str) == json.dumps(b, sort_keys=True, default=str)


def compare(baseline: dict, current: dict) -> dict:
    """Compare two runs' rows, by video.

    Args:
        baseline: ``{item_id: raw row}`` of the first run.
        current: ``{item_id: raw row}`` of this run.

    Returns:
        ``{"videos", "identical", "field_agreement", "fields", "text_similarity"}``
        over the videos answered in both runs: how many answers are identical
        as a whole, the share of fields with the same value, the agreement per
        field, and the median similarity (0 to 1) of each free-text field.
    """
    pairs = []
    for item_id, row in current.items():
        old, new = _answer(baseline.get(item_id) or {}), _answer(row)
        if old is not None and new is not None:
            pairs.append((old, new))
    fields: dict[str, list[bool]] = {}
    texts: dict[str, list[float]] = {name: [] for name in TEXT_FIELDS}
    identical = 0
    for old, new in pairs:
        identical += _same(old, new)
        for name in set(old) | set(new):
            fields.setdefault(name, []).append(_same(old.get(name), new.get(name)))
        for name in TEXT_FIELDS:
            if isinstance(old.get(name), str) and isinstance(new.get(name), str):
                texts[name].append(
                    difflib.SequenceMatcher(None, old[name], new[name], autojunk=False).ratio()
                )
    agree = [ok for values in fields.values() for ok in values]

    def _median(values):
        values = sorted(values)
        return values[len(values) // 2] if values else None

    return {
        "videos": len(pairs),
        "identical": identical,
        "field_agreement": round(sum(agree) / len(agree), 4) if agree else None,
        "fields": {name: round(sum(v) / len(v), 3) for name, v in sorted(fields.items())},
        "text_similarity": {name: _median(v) for name, v in texts.items() if v},
    }


def _cosine(a, b) -> float | None:
    import numpy as np

    a, b = np.asarray(a, dtype=np.float64), np.asarray(b, dtype=np.float64)
    if a.shape != b.shape or not a.size:
        return None
    norm = float(np.linalg.norm(a) * np.linalg.norm(b))
    return float(a @ b / norm) if norm else None


def _versions(rows: dict) -> dict:
    out = {}
    for row in rows.values():
        for name, made in (row.get("fields") or {}).items():
            if made.get("version"):
                out[name] = made["version"]
    return out


def compare_vectors(baseline: dict, current: dict) -> dict:
    """Compare two runs' extracted vectors, by video and field.

    Args:
        baseline: ``{item_id: {"fields": {name: {"version", "vector"}}}}``.
        current: The same for this run.

    Returns:
        ``{name: {"videos", "lowest", "median"}}``: how many videos have the
        field in both runs at the same version, and the lowest and median
        similarity of their vectors.
    """
    sims: dict[str, list[float]] = {}
    for item_id, row in current.items():
        old_fields = (baseline.get(item_id) or {}).get("fields") or {}
        for name, made in (row.get("fields") or {}).items():
            old = old_fields.get(name) or {}
            if not made.get("vector") or not old.get("vector"):
                continue
            if made.get("version") != old.get("version"):
                continue
            sim = _cosine(made["vector"], old["vector"])
            if sim is not None:
                sims.setdefault(name, []).append(sim)
    out = {}
    for name, values in sorted(sims.items()):
        values = sorted(values)
        out[name] = {
            "videos": len(values),
            "lowest": round(values[0], 6),
            "median": round(values[len(values) // 2], 6),
        }
    return out


def run_extracted(directory: str, extract_one, platform_by_id: dict | None = None) -> dict:
    """Make the check's videos' extracted vectors again and compare with the baseline.

    Args:
        directory: The check's folder.
        extract_one: ``(item_id, platform=...) -> {name: {"version", "ok",
            "vector", "error"}}``; nothing is written to the shared storage.
        platform_by_id: Each video's platform.

    Returns:
        The extracted part of the run's summary. The first run (or the first
        after a field's version changed, when the old baseline is kept under a
        dated name) makes the baseline; ``"drifted"`` is True when a video's
        vector is less similar than :data:`VECTOR_FLOOR` to its baseline.
    """
    ids = drift_ids(directory)
    started = _now()
    platforms = platform_by_id or {}
    rows = []
    for item_id in ids:
        try:
            made = extract_one(item_id, platform=platforms.get(item_id)) or {}
            rows.append({"item_id": item_id, "fields": made})
        except Exception as exc:
            rows.append({"item_id": item_id, "fields": {}, "error": f"{exc!r}"[:300]})
    run_path = os.path.join(RUNS_DIR, f"{started:%Y%m%dT%H%M%S}_extracted.jsonl")
    _write_rows(_path(directory, run_path), rows)

    current = {r["item_id"]: r for r in rows}
    made_ok = sum(any(f.get("vector") for f in r["fields"].values()) for r in rows)
    versions = _versions(current)
    summary = {"videos": len(ids), "made": made_ok, "versions": versions}
    baseline_path = _path(directory, EXTRACTED_BASELINE_FILE)
    baseline = _read_rows(baseline_path)
    if baseline and _versions(baseline) != versions and made_ok:
        os.replace(
            baseline_path,
            _path(directory, f"extracted_baseline_until_{_now():%Y%m%dT%H%M%S}.jsonl"),
        )
        baseline = {}
    if made_ok < max(1, MIN_ANSWERED_SHARE * len(ids)):
        summary.update({"baseline": False, "failed": True, "drifted": None})
    elif not baseline:
        _write_rows(baseline_path, rows)
        summary.update({"baseline": True, "drifted": False})
    else:
        fields = compare_vectors(baseline, current)
        lowest = min((f["lowest"] for f in fields.values()), default=None)
        summary.update(
            {
                "baseline": False,
                "fields": fields,
                "lowest": lowest,
                "drifted": lowest is None or lowest < VECTOR_FLOOR,
            }
        )
    return summary


def run(
    directory: str,
    annotate_one,
    platform_by_id: dict | None = None,
    workers: int = 1,
    extract_one=None,
):
    """Annotate the check's videos once and compare with the baseline.

    Args:
        directory: The check's folder.
        annotate_one: ``(item_id, platform=...) -> raw row``, the machine's own
            annotator (nothing is written to the shared storage).
        platform_by_id: Each video's platform.
        workers: Videos annotated at the same time (the model copies).
        extract_one: When this machine makes extracted fields, ``(item_id,
            platform=...) -> {name: {...}}`` making a video's vectors again
            (:func:`run_extracted`); its result is the summary's ``extracted``.

    Returns:
        The run's summary (also appended to ``summaries.jsonl``); ``"drifted"``
        is True when the share of agreeing fields falls below
        :data:`AGREEMENT_FLOOR`. The first run makes the baseline and compares
        with nothing. A run in which too few videos got an answer
        (:data:`MIN_ANSWERED_SHARE`) is ``"failed"``: it neither makes the
        baseline nor counts as a comparison, and the next one is due a week
        later as usual (``drift --now`` to try again sooner).
    """
    ids = drift_ids(directory)
    started = _now()
    platforms = platform_by_id or {}
    lock = threading.Lock()
    rows: dict = {}

    def _one(item_id):
        row = annotate_one(item_id, platform=platforms.get(item_id))
        with lock:
            rows[item_id] = row

    with ThreadPoolExecutor(max_workers=max(1, int(workers))) as pool:
        list(pool.map(_one, ids))
    ordered = [rows[i] for i in ids if i in rows]
    _write_rows(_path(directory, os.path.join(RUNS_DIR, f"{started:%Y%m%dT%H%M%S}.jsonl")), ordered)

    answered = sum(_answer(r) is not None for r in ordered)
    versions = sorted(
        {str(r.get("annotation_version")) for r in ordered if r.get("annotation_version")}
    )
    summary = {
        "at": started.isoformat(),
        "minutes": round((_now() - started).total_seconds() / 60, 1),
        "videos": len(ids),
        "answered": answered,
        "annotation_versions": versions,
    }
    baseline_path = _path(directory, BASELINE_FILE)
    baseline = _read_rows(baseline_path)
    if answered < max(1, MIN_ANSWERED_SHARE * len(ids)):
        summary.update({"baseline": False, "failed": True, "drifted": None})
    elif not baseline:
        _write_rows(baseline_path, ordered)
        summary.update({"baseline": True, "drifted": False})
    else:
        result = compare(baseline, {str(r.get("item_id")): r for r in ordered})
        agreement = result["field_agreement"]
        summary.update(
            {
                "baseline": False,
                **result,
                "drifted": agreement is None or agreement < AGREEMENT_FLOOR,
            }
        )
    if extract_one is not None:
        try:
            extracted = run_extracted(directory, extract_one, platforms)
        except Exception as exc:
            extracted = {"failed": True, "drifted": None, "error": f"{exc!r}"[:300]}
        summary["extracted"] = extracted
        if extracted.get("drifted"):
            summary["drifted"] = True
    with open(_path(directory, SUMMARIES_FILE), "a", encoding="utf-8") as handle:
        handle.write(json.dumps(summary, default=str) + "\n")
    _write_json(
        _path(directory, STATE_FILE),
        {
            **_read_json(_path(directory, STATE_FILE), {}),
            "requested": False,
            "last_run_at": started.isoformat(),
        },
    )
    return summary


def summaries(directory: str) -> list[dict]:
    """Every run's summary, oldest first."""
    out = []
    try:
        with open(_path(directory, SUMMARIES_FILE), encoding="utf-8") as handle:
            for line in handle:
                if line.strip():
                    out.append(json.loads(line))
    except OSError:
        pass
    return out


def describe_extracted(extracted: dict | None) -> str:
    """The extracted fields' part of a run, in plain words ("" when none)."""
    if not extracted:
        return ""
    if extracted.get("failed"):
        return f"vectors FAILED ({extracted.get('made', 0)} of {extracted.get('videos', 0)} made)"
    if extracted.get("baseline"):
        return f"vectors baseline made from {extracted.get('made', 0)} videos"
    lowest = extracted.get("lowest")
    low = f"{lowest:.4f}" if isinstance(lowest, float) else "n/a"
    return f"vectors lowest similarity {low}" + ("  DRIFTED" if extracted.get("drifted") else "")


def describe(summary: dict | None) -> str:
    """One plain line about a run."""
    if not summary:
        return "no run yet"
    extra = describe_extracted(summary.get("extracted"))
    if extra:
        return f"{_describe_coded(summary)}; {extra}"
    return _describe_coded(summary)


def _describe_coded(summary: dict) -> str:
    day = str(summary.get("at", ""))[:10]
    if summary.get("failed"):
        return (
            f"{day}: FAILED, only {summary.get('answered', 0)} of {summary.get('videos', 0)} "
            f"videos answered; nothing compared"
        )
    if summary.get("baseline"):
        return (
            f"{day}: baseline made from {summary.get('answered', 0)} of "
            f"{summary.get('videos', 0)} videos"
        )
    agreement = summary.get("field_agreement")
    share = f"{agreement:.1%}" if isinstance(agreement, float) else "n/a"
    return (
        f"{day}: {summary.get('identical', 0)} of {summary.get('videos', 0)} answers identical, "
        f"{share} of fields agree" + ("  DRIFTED" if summary.get("drifted") else "")
    )


def next_due(directory: str) -> datetime | None:
    state = _read_json(_path(directory, STATE_FILE), {})
    try:
        return datetime.fromisoformat(str(state.get("last_run_at"))) + INTERVAL
    except (TypeError, ValueError):
        return None
