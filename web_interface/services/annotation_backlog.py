"""The annotation backlog: videos a machine's own annotator works through.

The hosted Hub annotates with the admin-selected backend from
``cache/to_annotate.json``. A second machine (a Mac running a local model)
annotates the large remainder from a separate list, the backlog, so the two
never share a queue. Both write to the same storage; the hosted Hub alone
consolidates.

Three small files in ``cache``:

``annotate_backlog.json``
    ``{"lanes": {"urgent": [...], "coverage": [...], "rest": [...]}, "failed":
    [...], "retry": [...], "paused": bool}``. The ids still to annotate. A
    worker empties a more urgent lane before it takes from the next, and
    takes a lane from its front. An id leaves its lane only when it is
    finished (annotated, failed, or found to need no annotation any more).

``annotate_backlog_claims.json``
    ``{"claims": {claim_id: {...}}}``. A claim marks the ids one worker is
    annotating right now, with a heartbeat. A claim never removes ids from the
    backlog, so a worker that dies loses nothing: its claim goes stale after
    :data:`CLAIM_STALE_S` and the ids are taken again. Claims are written with
    ``data_io.update_json`` (compare-and-swap), so two workers claiming at the
    same moment cannot take the same id.

``annotate_backlog_status.json``
    What the worker last reported (progress, speed, heartbeat), for the Hub.

The backlog gives way to the hosted Hub. A claim skips ids that are queued for
or in flight with the hosted annotator, and drops ids that enrichment status
shows as annotated since they were listed. Where both still annotate a video,
the views show the other annotator's row (``annotation_versioning.newest_row_mask``).

A claim reads every file it depends on strictly: a file that cannot be read
(the connection dropped) raises :class:`BacklogUnreadable` rather than being
read as empty, which would drop every id in reach as "no longer needed".
"""

import getpass
import os
import socket
import threading
import uuid
from datetime import UTC, datetime

import fyp.core.data_io as data_io
from fyp.core.logging_setup import get_logger

logger = get_logger(__name__)

LOCATION = "cache"
BACKLOG_FILENAME = "annotate_backlog.json"
CLAIMS_FILENAME = "annotate_backlog_claims.json"
STATUS_FILENAME = "annotate_backlog_status.json"
# What the workers have finished. Their result files can wait a long time before
# they join the dataset (see ``annotation_refinement.files_to_consolidate``), and
# until then enrichment status still shows these videos as not annotated.
DONE_FILENAME = "annotate_backlog_done.json"

# A claim whose heartbeat is older than this is treated as abandoned.
CLAIM_STALE_S = 900
HEARTBEAT_INTERVAL_S = 60
# A worker that has not reported for this long is shown as not running.
STATUS_STALE_S = 900
# How far past the chunk size a claim looks for ids that are still wanted.
_SCAN_FACTOR = 20


def _now() -> datetime:
    return datetime.now(UTC)


def _age_s(stamp, now: datetime | None = None) -> float | None:
    try:
        return ((now or _now()) - datetime.fromisoformat(str(stamp))).total_seconds()
    except (TypeError, ValueError):
        return None


class BacklogUnreadable(RuntimeError):
    """A file a claim depends on could not be read (not the same as: it is empty)."""


def _load(filename: str, strict: bool = False):
    try:
        return data_io.load_json_optional(storage_location=LOCATION, filename=filename)
    except Exception as exc:
        if strict:
            raise BacklogUnreadable(f"could not read {filename}: {exc!r}") from exc
        logger.warning(f"[BACKLOG] could not read {filename}: {exc}")
        return None


# ---- the backlog ------------------------------------------------------------


# Lanes, most urgent first. A worker empties a lane before it takes from the next.
LANES = ("urgent", "coverage", "rest")


def _norm(data) -> dict:
    """A stored backlog (either format, or nothing) as lanes / failed / retry / paused."""
    data = data if isinstance(data, dict) else {}
    stored = data.get("lanes") if isinstance(data.get("lanes"), dict) else {}
    lanes = {lane: [str(i) for i in stored.get(lane) or []] for lane in LANES}
    # The first format had one list, ``items``: it is the last lane.
    lanes["rest"] += [str(i) for i in data.get("items") or []]
    return {
        "version": 2,
        "created_at": data.get("created_at") or _now().isoformat(),
        "updated_at": data.get("updated_at"),
        "lanes": lanes,
        "failed": [str(i) for i in data.get("failed") or []],
        "retry": [str(i) for i in data.get("retry") or []],
        "paused": bool(data.get("paused")),
    }


def _ordered(lanes: dict) -> list[str]:
    return list(dict.fromkeys(i for lane in LANES for i in lanes[lane]))


def load_backlog(strict: bool = False) -> dict:
    """The backlog: ``lanes`` (ids per lane), ``items`` (all ids in the order they
    are taken), ``failed``, ``retry`` (failed ids being tried again) and ``paused``.

    ``strict`` raises :class:`BacklogUnreadable` when the file cannot be read."""
    backlog = _norm(_load(BACKLOG_FILENAME, strict=strict))
    return {**backlog, "items": _ordered(backlog["lanes"])}


def _update(change) -> dict:
    """Apply ``change(backlog)`` (in place, on the normalised form) atomically."""
    result: dict = {}

    def _mutate(current):
        backlog = _norm(current)
        change(backlog)
        backlog["updated_at"] = _now().isoformat()
        result["backlog"] = backlog
        return backlog

    data_io.update_json(storage_location=LOCATION, filename=BACKLOG_FILENAME, mutate=_mutate)
    return result["backlog"]


def eligible_ids(item_ids=None, retry_ids=(), strict: bool = False) -> list[str]:
    """Ids that may be annotated, by the Hub's one eligibility rule.

    Args:
        item_ids: Candidates in the order to keep; ``None`` means every item
            in enrichment status, in its stored order.
        retry_ids: Candidates whose earlier failed annotation is to be ignored.
        strict: Raise :class:`BacklogUnreadable` when enrichment status, the
            done record or the extracted fields cannot be read, instead of
            reading that as "nothing is eligible" (the claim drops what is
            not eligible).

    Returns:
        The eligible ids (scraped, media downloaded, not annotated, and not
        failed unless listed in ``retry_ids``). When this machine makes the
        contract's extracted fields, a video counts as annotated only when it
        also has those at their current versions, so annotated videos that
        lack them are eligible too.
    """
    from web_interface.services import collection_enrichment as ce

    try:
        status = ce.load_status(item_ids, strict=strict)
    except Exception as exc:
        raise BacklogUnreadable(f"could not read enrichment status: {exc!r}") from exc
    if status is None:
        return []
    candidates = list(status.index.astype(str)) if item_ids is None else [str(i) for i in item_ids]
    keep = set(ce.annotation_eligible(candidates, status))
    again = [i for i in candidates if i in set(retry_ids)]
    if again:
        keep |= set(ce.annotation_eligible(again, status, retry_failed=True))
    # Videos a worker has already finished, whose results have not joined the
    # dataset yet: done ones are never listed again, failed ones only on a retry.
    done = done_ids(strict=strict)
    keep -= done["ok"] | (done["fail"] - set(again))
    keep |= _missing_extracted_fields(candidates, status, strict=strict)
    return [i for i in candidates if i in keep]


def _missing_extracted_fields(candidates, status, strict: bool = False) -> set[str]:
    """Annotatable videos that lack extracted fields (when this machine makes them).

    Only videos that can be annotated at all (scraped, media downloaded) count;
    whether their coded part is done does not matter here. ``strict`` raises
    :class:`BacklogUnreadable` when the rows files cannot be listed.
    """
    from fyp.annotation.extraction import annotation_pass, spec, store

    if not candidates or not annotation_pass.enabled():
        return set()
    try:
        fields = spec.extracted_fields()
    except Exception as exc:
        logger.warning(f"[BACKLOG] extracted fields left out: {exc}")
        return set()
    if not fields:
        return set()

    def _flag(name: str) -> set[str]:
        if name not in status.columns:
            return set()
        col = status[name].fillna(False).astype(bool)
        return set(col.index[col.to_numpy()].astype(str))

    usable = set(candidates) & _flag("scraped_ok")
    if "video_downloaded" in status.columns:
        usable &= _flag("video_downloaded")
    try:
        return set(store.needs(sorted(usable), fields, strict=strict))
    except Exception as exc:
        if not strict:
            raise
        raise BacklogUnreadable(f"could not read the extracted fields: {exc!r}") from exc


def needing_coding(item_ids, strict: bool = False) -> set[str]:
    """Of these videos, the ones whose coded fields are still wanted.

    A video's coding is settled once enrichment status shows it annotated or
    failed, or a worker has finished or failed it; a failure is unsettled again
    when the video is listed for a retry. The other videos in a claim are there
    only for their extracted fields. ``strict`` raises
    :class:`BacklogUnreadable` when a file cannot be read, instead of reading
    it as empty (which codes settled videos again).
    """
    from web_interface.services import collection_enrichment as ce

    ids = [str(i) for i in item_ids]
    retry = {str(i) for i in load_backlog(strict=strict)["retry"]}
    done = done_ids(strict=strict)
    settled = set(done["ok"]) | (set(done["fail"]) - retry)
    try:
        status = ce.load_status(ids, strict=strict)
    except Exception as exc:
        raise BacklogUnreadable(f"could not read enrichment status: {exc!r}") from exc
    if status is not None:
        for name, retried in (("annotated_ok", False), ("annotated_fail", True)):
            if name in status.columns:
                flag = status[name].fillna(False).astype(bool)
                hit = set(flag.index[flag.to_numpy()].astype(str))
                settled |= hit - retry if retried else hit
    return {i for i in ids if i not in settled}


def done_ids(strict: bool = False) -> dict:
    """What the workers have finished so far: ``{"ok": set, "fail": set}`` of ids."""
    data = _load(DONE_FILENAME, strict=strict)
    data = data if isinstance(data, dict) else {}
    return {
        "ok": {str(i) for i in data.get("ok") or []},
        "fail": {str(i) for i in data.get("fail") or []},
    }


def _record_done(ok_ids, fail_ids) -> None:
    """Add a finished chunk to the record (a later success clears an earlier failure)."""
    ok_new = [str(i) for i in ok_ids]
    fail_new = [str(i) for i in fail_ids]
    if not ok_new and not fail_new:
        return

    def _mutate(current):
        current = current if isinstance(current, dict) else {}
        ok = list(dict.fromkeys([str(i) for i in current.get("ok") or []] + ok_new))
        ok_set = set(ok)
        fail = [str(i) for i in current.get("fail") or []] + fail_new
        fail = [i for i in dict.fromkeys(fail) if i not in ok_set]
        return {"ok": ok, "fail": fail, "updated_at": _now().isoformat()}

    data_io.update_json(storage_location=LOCATION, filename=DONE_FILENAME, mutate=_mutate)


def add(item_ids, lane: str = "rest", front: bool = False) -> dict:
    """Put ids in a lane (at its end, or at its front).

    An id already in a more urgent lane stays there; one in a less urgent lane
    moves up. Ids recorded as failed are left out (see :func:`retry_failed`).
    The ids are taken as given: pass them through :func:`eligible_ids` first.

    Returns:
        ``{"added": n, "lanes": {lane: size}}``.
    """
    if lane not in LANES:
        raise ValueError(f"Unknown lane {lane!r} (lanes: {', '.join(LANES)})")
    wanted = list(dict.fromkeys(str(i) for i in item_ids))
    out: dict = {}

    def _change(backlog):
        lanes = backlog["lanes"]
        above = {i for name in LANES[: LANES.index(lane)] for i in lanes[name]}
        skip = above | set(backlog["failed"]) - set(backlog["retry"])
        new = [i for i in wanted if i not in skip]
        moving = set(new)
        for name in LANES[LANES.index(lane) + 1 :]:
            lanes[name] = [i for i in lanes[name] if i not in moving]
        if front:
            lanes[lane] = new + [i for i in lanes[lane] if i not in moving]
        else:
            here = set(lanes[lane])
            lanes[lane] += [i for i in new if i not in here]
        out["added"] = len(new)

    backlog = _update(_change)
    return {"added": out["added"], "lanes": {k: len(v) for k, v in backlog["lanes"].items()}}


def set_backlog(item_ids, append: bool = False) -> int:
    """Write the last lane from an ordered id list (replacing it unless ``append``).

    The ids are taken as given: pass them through :func:`eligible_ids` first.
    The more urgent lanes are left as they are; ids recorded as failed stay
    recorded and are not listed again.

    Returns:
        The number of ids in the backlog after the write.
    """
    if not append:
        _update(lambda backlog: backlog["lanes"].__setitem__("rest", []))
    add(item_ids, lane="rest")
    return len(load_backlog()["items"])


def remove(item_ids) -> int:
    """Take ids out of every lane (they are not recorded as failed). Returns ids left."""
    gone = {str(i) for i in item_ids}

    def _change(backlog):
        for name in LANES:
            backlog["lanes"][name] = [i for i in backlog["lanes"][name] if i not in gone]

    return len(_ordered(_update(_change)["lanes"]))


def empty(lane: str | None = None) -> None:
    """Empty one lane, or every lane when ``lane`` is None. Failures stay recorded."""
    if lane is not None and lane not in LANES:
        raise ValueError(f"Unknown lane {lane!r} (lanes: {', '.join(LANES)})")

    def _change(backlog):
        for name in LANES if lane is None else (lane,):
            backlog["lanes"][name] = []

    _update(_change)


def set_paused(paused: bool) -> None:
    """Ask workers to stop taking new chunks (or to carry on)."""
    _update(lambda backlog: backlog.__setitem__("paused", bool(paused)))


def retry_failed(lane: str = "rest", item_ids=None) -> int:
    """List failed ids again; their earlier failure is ignored when they are claimed.

    Args:
        lane: The lane they are listed in.
        item_ids: Only these failed ids (None = every failed id). Ids that are
            not recorded as failed are left alone, so a list may be given freely.

    Returns:
        The number of ids listed again.
    """
    if lane not in LANES:
        raise ValueError(f"Unknown lane {lane!r} (lanes: {', '.join(LANES)})")
    only = None if item_ids is None else {str(i) for i in item_ids}
    out: dict = {}

    def _change(backlog):
        again = [i for i in backlog["failed"] if only is None or i in only]
        out["n"] = len(again)
        taken = set(again)
        backlog["retry"] = list(dict.fromkeys(backlog["retry"] + again))
        backlog["failed"] = [i for i in backlog["failed"] if i not in taken]
        listed = {i for name in LANES for i in backlog["lanes"][name]}
        backlog["lanes"][lane] += [i for i in again if i not in listed]

    _update(_change)
    return out["n"]


def viewed_item_ids(collections=None) -> list[str]:
    """Videos the donors viewed, most recently viewed first.

    The backlog's order: a video's place is the last time any donor watched it,
    in UTC, so donors in different time zones are ranked on one clock.

    Args:
        collections: Only these collections' viewing (``None`` = every
            collection; an empty collection gives an empty list).

    Returns:
        Video ids, each once.
    """
    from fyp.core.activity_vocabulary import VIDEO_VIEW_TYPES
    from web_interface.services import collection_enrichment as ce

    read = {}
    if collections is not None:
        collections = sorted(str(c) for c in collections)
        if not collections:
            return []
        read["filters"] = [("collection_id", "in", collections)]
    frame = data_io.load_parquet_selective(
        storage_location="recoded",
        filename=ce.RECODED_FILENAME,
        columns=["item_id", "activity_type", "utc_timestamp"],
        **read,
    )
    if frame is None or frame.empty:
        return []
    ids = frame["item_id"].astype(str)
    views = frame["activity_type"].astype(str).isin(VIDEO_VIEW_TYPES) & frame["item_id"].notna()
    views &= ids != ""
    last = frame.loc[views, "utc_timestamp"].groupby(ids[views], sort=False).max()
    return list(last.sort_values(ascending=False, kind="stable").index)


def study_item_ids(study_name: str) -> list[str]:
    """Every video the donors of a study's collections viewed, most recent first.

    A study's stored dataset holds only annotated videos, so it can never name
    the ones still waiting. The videos come from the viewing activity of the
    collections in the study's frame instead, read in one pass.

    Returns:
        Video ids (see :func:`viewed_item_ids`); empty when the study has not
        been built.
    """
    from web_interface.services import study_data

    collections = study_data.get_study_frame_collections(study_name)
    if not collections:
        return []
    return viewed_item_ids(collections)


def collection_item_ids(collection_id: str) -> list[str]:
    """Every video a collection's donor viewed, most recent first."""
    return viewed_item_ids([collection_id])


def all_eligible_by_recent_viewing() -> list[str]:
    """Every video that may be annotated, most recently viewed first.

    Videos that may be annotated but that no donor viewed (only liked, say)
    come last, in the stored order.
    """
    rank = {item_id: k for k, item_id in enumerate(viewed_item_ids())}
    last = len(rank)
    eligible = eligible_ids()
    return sorted(eligible, key=lambda item_id: rank.get(item_id, last))


def add_from(
    study: str | None = None,
    collection: str | None = None,
    item_ids=None,
    lane: str = "urgent",
    front: bool = False,
) -> dict:
    """Put a study's, a collection's or a list's annotatable videos in a lane.

    Exactly one source is given. Only videos that may be annotated are added
    (scraped, media downloaded, not annotated, not failed).

    Returns:
        ``{"source", "candidates", "eligible", "added", "lanes"}``.
    """
    given = [x for x in (study, collection, item_ids) if x is not None]
    if len(given) != 1:
        raise ValueError("Give exactly one of study, collection or item_ids")
    if study is not None:
        source, candidates = f"study {study}", study_item_ids(study)
    elif collection is not None:
        source, candidates = f"collection {collection}", collection_item_ids(collection)
    else:
        source, candidates = "list", list(dict.fromkeys(str(i) for i in item_ids))
    wanted = eligible_ids(candidates) if candidates else []
    result = add(wanted, lane=lane, front=front)
    return {"source": source, "candidates": len(candidates), "eligible": len(wanted), **result}


# ---- claims -----------------------------------------------------------------


def _fresh_claims(claims_doc, now: datetime | None = None) -> dict:
    claims = (claims_doc or {}).get("claims") if isinstance(claims_doc, dict) else None
    out = {}
    for claim_id, claim in (claims or {}).items():
        age = _age_s((claim or {}).get("heartbeat_at"), now)
        if age is not None and age <= CLAIM_STALE_S:
            out[claim_id] = claim
    return out


def claimed_ids(now: datetime | None = None, strict: bool = False) -> set[str]:
    """Ids held by a claim whose heartbeat is fresh."""
    return {
        str(i)
        for claim in _fresh_claims(_load(CLAIMS_FILENAME, strict=strict), now).values()
        for i in claim["items"]
    }


def hosted_annotator_ids(strict: bool = False) -> set[str]:
    """Ids the hosted annotator has queued or in flight (the backlog gives way)."""
    from web_interface.services import collection_enrichment as ce

    ids: set[str] = set()
    queue = _load(ce.ANNOTATE_QUEUE_FILENAME, strict=strict)
    if isinstance(queue, list):
        ids.update(str(i) for i in queue)
    state = _load("annotate_batch_job.json", strict=strict)
    if isinstance(state, dict):
        jobs = state.get("jobs")
        if isinstance(jobs, list):
            for job in jobs:
                if isinstance(job, dict):
                    ids.update(str(i) for i in job.get("submitted_ids") or [])
        ids.update(str(i) for i in state.get("submitted_ids") or [])
    return ids


def _holder() -> dict:
    return {"host": socket.gethostname(), "user": getpass.getuser(), "pid": os.getpid()}


def claim(n: int, check_eligibility: bool = True) -> dict | None:
    """Claim up to ``n`` ids from the head of the backlog.

    Ids already claimed by a live worker, or queued or in flight with the
    hosted annotator, are passed over. Ids that no longer need annotating (or
    cannot be annotated: never scraped, no media) are removed from the backlog.

    Args:
        n: The most ids to claim.
        check_eligibility: Check candidates against enrichment status. Off only
            in tests that have no status table.

    Returns:
        ``{"claim_id", "items", "dropped"}``, or ``None`` when nothing is left
        to claim right now.

    Raises:
        BacklogUnreadable: When a file the claim depends on cannot be read
            (nothing is claimed or dropped; try again later). A failed write
            raises the storage error.
    """
    backlog = load_backlog(strict=True)
    items = backlog["items"]
    if not items or n <= 0 or backlog["paused"]:
        return None
    taken = claimed_ids(strict=True) | hosted_annotator_ids(strict=True)
    candidates = [i for i in items[: n * _SCAN_FACTOR + len(taken)] if i not in taken]
    candidates = candidates[: n * _SCAN_FACTOR]
    dropped: list[str] = []
    if check_eligibility and candidates:
        wanted = set(eligible_ids(candidates, retry_ids=backlog["retry"], strict=True))
        dropped = [i for i in candidates if i not in wanted]
        candidates = [i for i in candidates if i in wanted]
        if dropped:
            _remove_from_backlog(dropped, failed=[])
    candidates = candidates[:n]
    if not candidates:
        # Everything scanned was dropped or is spoken for; the caller may try again.
        return {"claim_id": None, "items": [], "dropped": dropped} if dropped else None

    claim_id = uuid.uuid4().hex[:12]
    stamp = _now().isoformat()
    granted: dict = {}

    def _mutate(current):
        fresh = _fresh_claims(current)
        held = {str(i) for c in fresh.values() for i in c["items"]}
        mine = [i for i in candidates if i not in held]
        granted["items"] = mine
        if not mine:
            return None if fresh == ((current or {}).get("claims") or {}) else {"claims": fresh}
        fresh[claim_id] = {**_holder(), "items": mine, "claimed_at": stamp, "heartbeat_at": stamp}
        return {"claims": fresh}

    data_io.update_json(storage_location=LOCATION, filename=CLAIMS_FILENAME, mutate=_mutate)
    if not granted.get("items"):
        return {"claim_id": None, "items": [], "dropped": dropped}
    return {"claim_id": claim_id, "items": granted["items"], "dropped": dropped}


def heartbeat(claim_id: str) -> bool:
    """Refresh a claim's heartbeat. False when the claim no longer exists."""
    alive: dict = {}

    def _mutate(current):
        claims = dict((current or {}).get("claims") or {})
        if claim_id not in claims:
            alive["ok"] = False
            return None
        alive["ok"] = True
        claims[claim_id] = {**claims[claim_id], "heartbeat_at": _now().isoformat()}
        return {"claims": claims}

    try:
        data_io.update_json(storage_location=LOCATION, filename=CLAIMS_FILENAME, mutate=_mutate)
    except Exception as exc:
        logger.warning(f"[BACKLOG] heartbeat failed (continuing): {exc}")
        return True
    return bool(alive.get("ok"))


def release(claim_id: str) -> None:
    """Drop a claim without finishing its ids (they stay in the backlog)."""

    def _mutate(current):
        claims = dict((current or {}).get("claims") or {})
        if claim_id not in claims:
            return None
        del claims[claim_id]
        return {"claims": claims}

    data_io.update_json(storage_location=LOCATION, filename=CLAIMS_FILENAME, mutate=_mutate)


def _remove_from_backlog(done, failed) -> int:
    gone = {str(i) for i in done} | {str(i) for i in failed}

    def _change(backlog):
        for name in LANES:
            backlog["lanes"][name] = [i for i in backlog["lanes"][name] if i not in gone]
        backlog["retry"] = [i for i in backlog["retry"] if i not in gone]
        seen = set(backlog["failed"])
        backlog["failed"] += [str(i) for i in failed if str(i) not in seen]

    return len(_ordered(_update(_change)["lanes"]))


def complete(claim_id: str, ok_ids, fail_ids) -> int:
    """Finish a claim: its annotated and failed ids leave the backlog.

    Ids of the claim that are in neither list (a chunk whose results could not
    be read back) stay in the backlog and are taken again later.

    Returns:
        The number of ids left in the backlog.
    """
    _record_done(ok_ids, fail_ids)
    remaining = _remove_from_backlog(ok_ids, fail_ids)
    release(claim_id)
    return remaining


class ClaimHeartbeat:
    """Keeps a claim's heartbeat fresh while its chunk is annotated.

    Use as a context manager around the annotation call. ``on_beat`` (optional)
    runs after each heartbeat, for the status file.
    """

    def __init__(self, claim_id: str, on_beat=None, interval_s: float = HEARTBEAT_INTERVAL_S):
        self.claim_id = claim_id
        self._on_beat = on_beat
        self._interval_s = interval_s
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _loop(self) -> None:
        while not self._stop.wait(self._interval_s):
            heartbeat(self.claim_id)
            if self._on_beat is not None:
                try:
                    self._on_beat()
                except Exception as exc:
                    logger.warning(f"[BACKLOG] status update failed (continuing): {exc}")

    def __enter__(self) -> "ClaimHeartbeat":
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)


# ---- status -----------------------------------------------------------------


def write_status(**fields) -> None:
    """Record what the worker is doing (best effort; never raises)."""
    try:
        data_io.save_json(
            data={**_holder(), **fields, "heartbeat_at": _now().isoformat()},
            storage_location=LOCATION,
            filename=STATUS_FILENAME,
        )
    except Exception as exc:
        logger.warning(f"[BACKLOG] status write failed (continuing): {exc}")


def worker_status() -> dict | None:
    """The worker's last report with a ``running`` flag, or ``None`` if it never ran.

    Reads only the small status file (not the backlog), so it is cheap enough
    for the Data Management status poll.
    """
    worker = _load(STATUS_FILENAME)
    if not isinstance(worker, dict):
        return None
    age = _age_s(worker.get("heartbeat_at"))
    running = worker.get("state") == "running" and age is not None and age <= STATUS_STALE_S
    return {**worker, "running": bool(running)}


def read_status() -> dict:
    """The backlog as the Hub shows it.

    Returns:
        ``{"exists", "remaining", "lanes", "paused", "failed", "claimed",
        "running", "worker"}``.
        ``worker`` is the last status the worker wrote (or ``None``);
        ``running`` is True while that status is fresh and not marked stopped.
    """
    backlog = load_backlog()
    worker = worker_status()
    return {
        "exists": bool(backlog["items"] or backlog["failed"] or worker),
        "remaining": len(backlog["items"]),
        "lanes": {lane: len(ids) for lane, ids in backlog["lanes"].items()},
        "paused": backlog["paused"],
        "failed": len(backlog["failed"]),
        "claimed": len(claimed_ids()),
        "running": bool(worker and worker["running"]),
        "worker": worker,
    }
