"""Automatic per-collection enrichment: the plan ledger and the slice cutter.

A donated collection is fully explorable on the My Collections page the moment it
is ingested (that page reads donated activity only), but every analysis tab needs
its videos scraped and annotated. This module owns the *decision* half of doing
that automatically: which videos of an armed collection to enrich next. The
*execution* half stays entirely with the existing global machinery — the
per-platform scrape queues, ``to_annotate.json``, the queue workers and the
consolidation pipeline. Nothing here scrapes, annotates or consolidates;
:mod:`web_interface.workers.run_enrichment_supervisor` drives those.

TWO PROCESSES, AND WHY BOTH BUY WHOLE DAYS
------------------------------------------
The Hub's analyses are floored on the **collection-day**, so a thin
few-videos-on-every-day spread is worth almost nothing:

* Correlations groups by (collection_id, local_date), drops any day with fewer
  than ``correlations.minimum_group_size`` (10) enriched rows, and refuses to run
  at all below 10 surviving days (``fyp/analysis/pca.py``).
* Sessions segments binges from *contiguous* plays in one sitting and needs at
  least 4 embedded videos over a 6-member window (``fyp/analysis/session_explorer``).
* Timelines admits only rows that are scraped AND annotated AND have a play
  duration, then needs >= 14 active days with real per-day denominators.

So both processes buy days; they differ only in *which* days:

* **Process B (deep dive)** — every view item of consecutive days, most recent
  first, uncapped, and INCLUDING days below the Correlations floor: a
  one-video day is still a sitting for Sessions and an honest zero-ish
  denominator for Timelines, and a light viewer's history is mostly such days
  (a DDP with 251 videos over 124 days had only 4 days of 10+, so a floored
  deep dive could reach 46 of them and would declare itself done). The
  only thing that buys Sessions, and it gives Timelines and Correlations honest
  denominators on a recent window.
* **Process A (spread)** — a couple of *whole* days per calendar month, each
  enriched up to a cap, walking backwards month by month. Buys the long arc for
  Timelines, breadth for Semantic Space, ellipsed periods for the participant's
  own trajectory, and extra qualifying cells for Correlations.

``sample_share`` splits each cycle's item budget between them.

THE LEDGER
----------
``cache/collection_enrichment.json``, one entry per collection, holding settings,
the two cursors, the spend counter, and the plan's ``in_flight`` item ids (what it
has queued for scraping and not yet seen resolve — the handoff's scope, bounded by
cycle size). No other per-item state: what has actually been scraped or annotated
is already in ``enrichment_status.parquet``, and a second copy would only drift. Every write goes through
``data_io.update_json`` (compare-and-set) because the supervisor runs on both the
hub and the task-runner.

Related: :mod:`web_interface.services.participant_enrichment` owns the one-shot
*welcome* batch, which is a different job and is currently switched off.
"""

from __future__ import annotations

import hashlib
import logging
import math
from datetime import datetime

import numpy as np
import pandas as pd

import fyp.core.data_io as data_io
from fyp.analysis.organize_datasets import COLLECTIONS_LABEL
from fyp.core.activity_vocabulary import VIDEO_VIEW_TYPES
from fyp.core.artifacts import ENRICHMENT_STATUS_FILE
from fyp.core.runtime import utc_now_iso

logger = logging.getLogger(__name__)

RECODED_FILENAME = f"{COLLECTIONS_LABEL}_recoded.parquet"
STATUS_FILENAME = ENRICHMENT_STATUS_FILE

# The smallest slice a plan cuts while it still needs anything at all. A cycle
# has a fixed cost whatever its size (a scraper boot, a consolidation with its
# ~20 s save floor, a supervisor tick), and sizing the last slice to exactly
# what the target still needs converged geometrically toward one-video cycles:
# each scrape's failures left a residual, the next slice covered just that
# residual, and so on (observed: 134, 51, 59, 24, 27, 11, 13, 5, 7, 3, 3, 1,
# 1, 1, ... videos, 25 s apart). The floor ends a plan in one cycle and lets
# it overshoot its target by at most this many annotations. Applied by the
# plan's cut AND its handoff, so what the floor scrapes also gets annotated.
MIN_CYCLE_ITEMS = 200
LEDGER_FILENAME = "collection_enrichment.json"
ANNOTATE_QUEUE_FILENAME = "to_annotate.json"
# The worker whose task-status file `last_tick` reads.
SUPERVISOR_TASK = "enrichment_supervisor"

_VIEW_TYPES = VIDEO_VIEW_TYPES

# Status columns the planner and the handoff need. A superset of
# preview_cache's three-column projection: the planner must also skip items whose
# scrape permanently failed, or it would re-queue TikTok's ip_blocked tail every
# cycle forever.
_STATUS_COLUMNS = [
    "item_id",
    "scraped_ok",
    "scrape_fail",
    "video_downloaded",
    "annotated_ok",
    "annotated_fail",
]

# Defaults for a freshly armed collection. The day-shaped ones come straight from
# the shipped study-sampler defaults (organize_datasets.simple_sample_collection_events),
# which encode what a useful study looks like: 30-50 videos/day over >= 20 days.
DEFAULT_SETTINGS = {
    # The state to reach: keep enriching until this many of the collection's
    # unique videos are annotated. 0 = no target set, which the engine reads as
    # "nothing to do" — an armed plan must state its goal, or it would run to
    # 100%. A target is idempotent: annotation done by any other means counts
    # toward it, and re-opening a finished plan is just raising the number.
    "annotation_target": 0,
    "cycle_items": 400,  # the cutter's budget; the supervisor overwrites
    # it with the automatic size every cycle
    # Auto: the supervisor sizes each cycle itself — min(target headroom, one
    # full set of concurrent annotation jobs) — so a cycle's annotation is
    # ~one batch-job turnaround. True is the default the panel shows for a
    # collection with no plan yet (the GET route hands it DEFAULT_SETTINGS
    # verbatim, so a False here would make every new plan manual). A
    # saved plan always stores its own value, so save_plan's re-seeding of
    # defaults cannot flip an existing plan's choice.
    "cycle_items_auto": True,
    "sample_share": 0.5,  # fraction of the cycle given to Process A
    # A: the ceiling on one sampled day. How many days a month the spread
    # samples is not a setting: it is derived from the target — see
    # spread_days_per_month — because two quantity knobs (a target and a
    # days-per-month limit) would have to agree or one wins silently; a
    # 4,400 target above what 9 x 40 over six months could ever buy left a
    # plan idling short by construction. A stored
    # ``a_days_per_month`` in an old ledger entry is inert.
    "a_day_cap": 50,
    "min_day_items": 10,  # the spread skips days below this (the
    # Correlations floor); the deep dive never does
    "earliest_date": None,  # optional floor; None = the whole history
}

# A collection becomes analytically alive somewhere around here: Timelines gates
# at 14 active days and Correlations needs 10 qualifying collection-days.
MILESTONE_DAYS = 14

# The smallest viewing session worth taking whole: the Sessions tab's own play
# floor (``[sessions] min_session_plays``, admin-adjustable), so the sessions
# the planner completes are the sessions that tab will list. The shipped
# default; :func:`session_min_plays` resolves the live value.
DEFAULT_SESSION_MIN_PLAYS = 10


def session_min_plays() -> int:
    """The Sessions tab's play floor — the admin override if one was ever
    saved, else the config seed — never below 1 (a floor of 0 means "no
    floor" on that tab; here it would make every one-play sitting a session
    to take whole, which is just the item-level cut with extra steps).

    Resolved by the callers with a world to read (the supervisor, the
    panel's progress figures) and passed into the pure planner."""
    try:
        from web_interface.services.admin_settings import get_session_floors

        return max(1, int(get_session_floors()["sessions_min_plays"]))
    except Exception:
        return DEFAULT_SESSION_MIN_PLAYS


# Consecutive cycles that enqueue work but yield no newly scraped item before the
# plan parks itself. Stops a permanently unscrapeable tail burning cycles.
MAX_STALLS = 3

STATE_RUNNING = "running"
STATE_PAUSED = "paused"
STATE_DONE = "done"
STATE_BLOCKED = "blocked"


# --------------------------------------------------------------------------- #
# Ledger
# --------------------------------------------------------------------------- #


def load_plans() -> dict:
    """Every enrichment plan, keyed by collection id. Never raises."""
    try:
        plans = data_io.load_json(storage_location="cache", filename=LEDGER_FILENAME)
        return plans if isinstance(plans, dict) else {}
    except Exception:
        return {}


def get_plan(collection_id: str) -> dict | None:
    """One plan, or None when the collection has never been armed."""
    cid = str(collection_id)
    if cid == META_KEY:
        return None
    entry = load_plans().get(cid)
    return entry if isinstance(entry, dict) else None


def save_plan(collection_id: str, patch: dict) -> dict:
    """Merge ``patch`` into one plan entry atomically.

    Nested ``settings`` are merged key-by-key so a partial settings update does
    not drop the keys it omits. Everything else is a shallow overwrite.

    Args:
        collection_id: The collection whose plan to update.
        patch: Keys to set. ``{"__delete__": True}`` removes the entry.

    Returns:
        The whole ledger as written.
    """
    cid = str(collection_id)

    def _mutate(current):
        current = current if isinstance(current, dict) else {}
        if patch.get("__delete__"):
            current.pop(cid, None)
            return current
        entry = dict(current.get(cid) or {})
        settings = dict(entry.get("settings") or {})
        for key, value in patch.items():
            if key == "settings" and isinstance(value, dict):
                settings.update(value)
            else:
                entry[key] = value
        entry["settings"] = {**DEFAULT_SETTINGS, **settings}
        current[cid] = entry
        return current

    return data_io.update_json(
        storage_location="cache", filename=LEDGER_FILENAME, mutate=_mutate, default={}
    )


def drop_plan(collection_id: str) -> None:
    """Forget a collection's plan — called when it is deleted or withdrawn."""
    try:
        save_plan(collection_id, {"__delete__": True})
    except Exception as exc:
        logger.error(f"collection_enrichment: could not drop plan for {collection_id}: {exc}")


def armed_plans() -> dict:
    """Plans in the running state, i.e. the ones the supervisor should serve."""
    return {
        cid: e
        for cid, e in load_plans().items()
        if cid != META_KEY and isinstance(e, dict) and e.get("state") == STATE_RUNNING
    }


# Reserved ledger key for supervisor bookkeeping that belongs to no single
# collection (currently the annotate-stall guard). Filtered out of armed_plans
# by name, and no collection id can collide with it.
META_KEY = "__meta__"


def get_meta(key: str, default=None):
    entry = load_plans().get(META_KEY)
    if isinstance(entry, dict):
        return entry.get(key, default)
    return default


def set_meta(key: str, value) -> None:
    def _mutate(current):
        current = current if isinstance(current, dict) else {}
        meta = dict(current.get(META_KEY) or {})
        if value is None:
            meta.pop(key, None)
        else:
            meta[key] = value
        if meta:
            current[META_KEY] = meta
        else:
            current.pop(META_KEY, None)
        return current

    data_io.update_json(
        storage_location="cache", filename=LEDGER_FILENAME, mutate=_mutate, default={}
    )


def normalize_settings(raw: dict | None) -> dict:
    """Coerce a settings payload from the UI into safe, bounded values.

    Every knob is clamped rather than rejected: this runs unattended, so a
    nonsensical value must degrade to something harmless instead of raising
    somewhere in the middle of a cycle.
    """
    raw = raw if isinstance(raw, dict) else {}
    out = dict(DEFAULT_SETTINGS)

    def _int(key, lo, hi):
        try:
            out[key] = max(lo, min(hi, int(raw.get(key, DEFAULT_SETTINGS[key]))))
        except (TypeError, ValueError):
            out[key] = DEFAULT_SETTINGS[key]

    _int("annotation_target", 0, 10_000_000)
    _int("cycle_items", 1, 20_000)
    # Always automatic: the panel has no items-per-cycle knob, and a stored
    # False in an older ledger entry is ignored on save.
    out["cycle_items_auto"] = True
    # Floor 10: a cap under the min_day_items analysis floor would buy spread
    # days that can never qualify. Ceiling 1,000: one day's cap, not a budget.
    _int("a_day_cap", 10, 1_000)
    _int("min_day_items", 1, 10_000)

    try:
        out["sample_share"] = max(
            0.0, min(1.0, float(raw.get("sample_share", DEFAULT_SETTINGS["sample_share"])))
        )
    except (TypeError, ValueError):
        out["sample_share"] = DEFAULT_SETTINGS["sample_share"]

    earliest = raw.get("earliest_date") or None
    if earliest:
        try:
            out["earliest_date"] = pd.Timestamp(earliest).normalize().strftime("%Y-%m-%d")
        except (TypeError, ValueError):
            out["earliest_date"] = None
    else:
        out["earliest_date"] = None
    return out


# --------------------------------------------------------------------------- #
# Data access
# --------------------------------------------------------------------------- #


def load_status(item_ids=None, strict: bool = False) -> pd.DataFrame | None:
    """Enrichment status projected to the columns the planner and handoff need.

    Args:
        item_ids: Optional ids to restrict the read to.
        strict: Raise when the file cannot be read (the connection dropped),
            instead of returning None as for a file that does not exist.

    Returns:
        A DataFrame indexed by item_id with boolean columns, or None when
        ``enrichment_status.parquet`` does not exist yet (a corpus that has never
        been consolidated — every item then reads as unenriched).
    """
    try:
        if not data_io.exists(storage_location="recoded", filename=STATUS_FILENAME):
            return None
        filters = None
        if item_ids is not None:
            ids = [str(i) for i in item_ids]
            if not ids:
                return None
            filters = [("item_id", "in", ids)]
        df = data_io.load_parquet_selective(
            storage_location="recoded",
            filename=STATUS_FILENAME,
            columns=_STATUS_COLUMNS,
            filters=filters,
        )
        if df is None or df.empty:
            return None
        for col in _STATUS_COLUMNS[1:]:
            if col not in df.columns:
                df[col] = False
            df[col] = df[col].fillna(False).astype(bool)
        df["item_id"] = df["item_id"].astype(str)
        return df.drop_duplicates(subset=["item_id"]).set_index("item_id")
    except Exception as exc:
        if strict:
            raise
        logger.error(f"collection_enrichment: enrichment status read failed: {exc}")
        return None


def load_activity(collection_id: str) -> pd.DataFrame | None:
    """One collection's viewing activity, one row per (item, day).

    Deliberately does not go through ``preview_cache._prepare_preview_frame``:
    that cache is keyed by collection *set* and holds only two frames in memory,
    so driving it per-collection would evict the study-preview frames the admin
    UI depends on. A single filtered six-column read is cheap enough.

    Two of the columns tie each row to a **viewing session** — a run of
    activity with no gap over ``[sessions] session_gap_s``, stamped on every
    row at ingest as ``session_id`` (``ingest_transforms.assign_session_ids``),
    so the session frame exists before anything is scraped. ``session`` is
    the session's local start time as an ISO string, the key the planner
    samples by: stable across a re-ingest, where the positional
    ``session_id`` renumbers. ``session_plays`` is how many play rows the
    whole session holds — the Sessions tab's own size measure, so the two
    agree on which sessions are big enough to analyse. Each (item, day) row
    belongs to the session of the item's FIRST play that day; an item played
    in two sittings on one day is attributed to the earlier one (the later
    sitting's need is short by that item, and if the earlier sitting is taken
    the item is annotated either way). Rows without a session id carry NaN /
    0 and the planner treats them item by item.

    Returns:
        A DataFrame with columns item_id, day (normalised Timestamp),
        source_platform, session (str or NaN) and session_plays (int),
        deduplicated per (item_id, day), or None.
    """
    try:
        df = data_io.load_parquet_selective(
            storage_location="recoded",
            filename=RECODED_FILENAME,
            columns=[
                "collection_id",
                "item_id",
                "activity_type",
                "local_timestamp",
                "source_platform",
                "session_id",
            ],
            filters=[("collection_id", "in", [str(collection_id)])],
        )
        if df is None or df.empty:
            return None
        kind = df["activity_type"].astype(str)
        df = df[kind.isin(_VIEW_TYPES)]
        if df.empty:
            return None
        ts = pd.to_datetime(df["local_timestamp"], errors="coerce")
        out = pd.DataFrame(
            {
                "item_id": df["item_id"].astype(str).to_numpy(),
                "day": ts.dt.normalize().to_numpy(),
                "source_platform": df["source_platform"].astype(str).to_numpy(),
                "_ts": ts.to_numpy(),
                "_is_play": (kind.loc[df.index] == "play").to_numpy(),
                # A parquet written before session ids existed simply lacks the
                # column (load_parquet_selective skips what the schema has not).
                "_sid": (
                    df["session_id"].to_numpy()
                    if "session_id" in df.columns
                    else np.full(len(df), None)
                ),
            }
        )
        out = out[out["day"].notna() & (out["item_id"] != "")]
        if out.empty:
            return None
        return _collapse_to_item_days(out)
    except Exception as exc:
        logger.error(f"collection_enrichment: activity read for {collection_id} failed: {exc}")
        return None


def _collapse_to_item_days(rows: pd.DataFrame) -> pd.DataFrame:
    """One row per (item, day) with the session columns attached.

    ``rows`` are view rows with ``_ts``, ``_is_play`` and ``_sid``. Session
    facts (start, play count) are aggregated over ALL of a session's rows
    first, then the rows collapse to the earliest play of each (item, day) —
    the same video replayed twice in a day is one unit of enrichment work,
    not two, and it belongs to the sitting it was first seen in.
    """
    rows = rows.sort_values("_ts", kind="mergesort")
    sid = rows["_sid"]
    has = sid.notna()
    if has.any():
        per_session = rows.loc[has].groupby("_sid", sort=False)
        start = per_session["_ts"].min()
        plays = per_session["_is_play"].sum()
        start_iso = pd.to_datetime(start).dt.strftime("%Y-%m-%dT%H:%M:%S")
        rows = rows.assign(
            session=sid.map(start_iso), session_plays=sid.map(plays).fillna(0).astype(int)
        )
    else:
        rows = rows.assign(session=np.nan, session_plays=0)
    out = rows.drop_duplicates(subset=["item_id", "day"])
    return out[["item_id", "day", "source_platform", "session", "session_plays"]].reset_index(
        drop=True
    )


def collection_platform(activity: pd.DataFrame) -> str:
    """The collection's modal platform — which scrape queue its items belong in."""
    try:
        return str(activity["source_platform"].mode().iloc[0])
    except Exception:
        return ""


# --------------------------------------------------------------------------- #
# Eligibility
# --------------------------------------------------------------------------- #


def annotation_eligible(
    item_ids, df_status, durations=None, retry_failed: bool = False, max_duration=None
) -> list[str]:
    """The ids among ``item_ids`` that may be put in the annotation queue.

    The single definition of that predicate. An item is annotatable when it is
    scraped, its media actually downloaded, and it has not already succeeded or
    permanently failed annotation:

        scraped_ok & video_downloaded & !annotated_ok & !annotated_fail

    This must not be duplicated anywhere. An unscraped id in ``to_annotate.json``
    resolves no media, is refined as ``annotated_fail``, and is then pruned as
    permanently failed — the item is burnt and no queue builder will ever pick it
    up again. The same hazard is why the participant first-batch auto-queue is
    off.

    Args:
        item_ids: Candidate ids.
        df_status: Enrichment status indexed by item_id (see :func:`load_status`),
            or a frame carrying an ``item_id`` column, or None.
        durations: Optional {item_id: seconds} for the secondary duration guard.
            ``video_downloaded`` already encodes the platform media cap, so this
            only matters where a duration is at hand.
        retry_failed: Ignore ``annotated_fail`` so past failures are re-queued.
        max_duration: Override for ``machine.max_duration_for_annotation``.

    Returns:
        Eligible ids, order-preserving and deduplicated.
    """
    ids = list(dict.fromkeys(str(i) for i in item_ids if str(i)))
    if not ids or df_status is None or df_status.empty:
        return []

    # Accept the status table however it arrives: item_id as a named index, as
    # a column, or (a legacy load_parquet shape) as an unnamed index.
    status = df_status
    if status.index.name != "item_id":
        if "item_id" not in status.columns:
            status = status.reset_index()
            if "index" in status.columns and "item_id" not in status.columns:
                status = status.rename(columns={"index": "item_id"})
            if "item_id" not in status.columns:
                return []
        status = status.copy()
        status["item_id"] = status["item_id"].astype(str)
        status = status.drop_duplicates(subset=["item_id"]).set_index("item_id")

    if max_duration is None:
        try:
            from fyp.core.fyp_config import fyp_cf

            max_duration = fyp_cf.get("machine", {}).get("max_duration_for_annotation", 600)
        except Exception:
            max_duration = 600

    # Vectorised: one reindex per flag (unknown ids read as False, so an item
    # absent from enrichment status is never annotatable). Order-preserving.
    idx = pd.Index(ids)

    def _flag(name: str) -> np.ndarray:
        if name not in status.columns:
            return np.zeros(len(ids), dtype=bool)
        return status[name].reindex(idx).fillna(False).to_numpy(dtype=bool)

    keep = _flag("scraped_ok") & ~_flag("annotated_ok")
    if "video_downloaded" in status.columns:
        # Annotation needs an mp4: metadata-only items (e.g. YouTube long-form
        # past the media duration cap) are not annotatable.
        keep &= _flag("video_downloaded")
    if not retry_failed:
        keep &= ~_flag("annotated_fail")
    if durations:
        # Coerce rather than construct as float64: study frames load with the
        # pyarrow dtype backend, so a missing duration arrives as ``pd.NA``,
        # which a float64 Series constructor refuses outright ("float()
        # argument must be ... not 'NAType'"). Unparseable values read as NaN
        # and are kept, matching the unknown-duration branch below.
        dur = pd.to_numeric(
            pd.Series([durations.get(i) for i in ids], index=idx, dtype="object"),
            errors="coerce",
        )
        keep &= (dur.isna() | (dur < float(max_duration))).to_numpy()

    return [iid for iid, ok in zip(ids, keep) if ok]


def _scrapeable_mask(item_ids: np.ndarray, status: pd.DataFrame | None) -> np.ndarray:
    """True where an item still needs (and can still get) a scrape.

    Excludes both the already-scraped and the permanently failed, so a cycle never
    re-queues a video the scraper has given up on.
    """
    if status is None or status.empty:
        return np.ones(len(item_ids), dtype=bool)
    scraped = status["scraped_ok"].reindex(item_ids).fillna(False).to_numpy(dtype=bool)
    failed = status["scrape_fail"].reindex(item_ids).fillna(False).to_numpy(dtype=bool)
    return ~(scraped | failed)


def _annotated_unique(activity: pd.DataFrame, status: pd.DataFrame | None) -> int:
    """How many of the collection's unique videos are annotated — the number an
    annotation target is measured against."""
    if status is None or status.empty or "annotated_ok" not in status.columns:
        return 0
    unique_ids = pd.Index(pd.unique(activity["item_id"].to_numpy()))
    return int(status["annotated_ok"].reindex(unique_ids).fillna(False).sum())


# --------------------------------------------------------------------------- #
# Deterministic sampling
# --------------------------------------------------------------------------- #


def stable_sample(keys, k: int, salt: str = "") -> list:
    """Pick ``k`` of ``keys`` deterministically, independent of input order.

    Sorts by a blake2b digest of ``salt + key`` and takes the head. Order
    independence is the point: a cycle re-plans from a persisted cursor, and the
    same cursor must always yield the same slice however the rows came back from
    parquet.

    Deliberately NOT ``organize_datasets.simple_sample_collection_events``, whose
    thresholds come from ``fyp_cf["study_defs"][study_name]`` (there is no study
    here) and whose ``RandomState(42)`` is consumed sequentially by
    ``groupby.apply``, making its output depend on row order. Do not "fix" this
    by switching to that sampler.
    """
    keys = list(keys)
    if k <= 0:
        return []
    if k >= len(keys):
        return keys
    return stable_rank(keys, salt)[:k]


def stable_rank(keys, salt: str = "") -> list:
    """Every key in the order :func:`stable_sample` draws them — so a draw of
    ``k`` is always a prefix of a draw of ``k + 1``: raising the spread's
    density adds days to a month, it never reshuffles the ones already taken."""
    salted = salt.encode("utf-8")
    return sorted(
        keys,
        key=lambda key: hashlib.blake2b(salted + str(key).encode("utf-8"), digest_size=8).digest(),
    )


# --------------------------------------------------------------------------- #
# The slice cutter
# --------------------------------------------------------------------------- #


def _day_key(day) -> str:
    return pd.Timestamp(day).strftime("%Y-%m-%d")


def _month_key(day) -> str:
    return pd.Timestamp(day).strftime("%Y-%m")


def plan_cycle(
    collection_id: str,
    entry: dict,
    activity: pd.DataFrame | None = None,
    status: pd.DataFrame | None = None,
    expected_yield: float = 1.0,
    pending: int = 0,
    margin: float = 0.0,
    session_min_plays: int | None = None,
) -> dict:
    """Cut the next slice of work for one collection.

    Runs Process B and Process A against the collection's own budget share, then
    reports the item ids to scrape and where the two cursors now stand. Pure: it
    reads data and returns a decision, it does not touch a queue or the ledger.

    Three sizing rules; without them a plan 391 videos short of its target
    can take four one-day cycles to close the gap:

    * **Yield.** Scrapes and annotations each lose a share on the way (TikTok
      ~12% of scrapes, ~2% of annotations), so a slice cut to exactly what the
      target still needs always leaves a shortfall — and the shortfall costs a
      whole extra cycle. ``expected_yield`` (the supervisor measures the plan's
      own recent runs) inflates the target clamp; annotation is never
      over-bought because the handoff clamps to the target on its own.
    * **Reallocation.** Whatever the spread cannot spend (its cursor past the
      first month, thin months) the deep dive walks on with, and vice versa.
      A share of zero still disables a process outright.
    * **The last day may be partial.** A day is never split mid-plan (Sessions
      must not see a half-covered sitting) — except on the plan's last slice,
      when what the target still needs is smaller than the next day: that much
      of the day is bought and the cursor is left ON the day, so raising the
      target later completes it before anything older is touched.
    * **Within a day, whole viewing sessions first.** Wherever
      a day is cut rather than taken whole — the spread's capped days, the
      deep dive's partial last day — the cut takes the day's candidate
      sessions (at least ``session_min_plays`` plays, the Sessions tab's own
      floor) whole, the one that crosses the line included, and only then
      fills the remaining room item by item. A sample of scattered items
      never yields a session anyone can analyse; a sample of whole sittings
      does, across the whole history and not only in the deep-dive window.
      The spread's sessions follow a salted ranking of their own (raising
      the cap adds sessions, it never swaps them); the deep dive's partial
      day takes its sessions newest first, as it walks. See
      :func:`_pick_in_day`. Rows without a session id fall back to the
      item draw.

    Args:
        collection_id: The collection being served.
        entry: Its ledger entry.
        activity: Pre-loaded activity (see :func:`load_activity`), else loaded here.
        status: Pre-loaded enrichment status, else loaded here.
        expected_yield: Fraction of cut videos expected to come back annotated,
            in (0, 1]; 1.0 keeps the raw clamp.
        pending: This collection's videos already queued or claimed for
            annotation — counted toward the target here, because enrichment
            status cannot see them yet (without this the last slice can be cut
            against a target hundreds of videos further away than it is).
        margin: Extra share to cut on top of the yield, for variance.
        session_min_plays: The smallest session taken whole; None means the
            shipped default. The planner is pure, so the live admin floor is
            resolved by the caller (:func:`session_min_plays`).

    Returns:
        ``{"item_ids", "a_cursor", "b_cursor", "a", "b", "exhausted", "platform",
        "last_slice", "partial_day", "yield", "spread_days", "sessions"}``.
        ``exhausted`` is True when both processes have walked off the end of
        the collection's history and there is nothing left to buy;
        ``last_slice`` when the target, not the cycle size, bounded the
        slice; ``partial_day`` names a day bought in part; ``sessions`` is
        how many candidate sessions this slice takes the last unscraped
        items of.
    """
    settings = {**DEFAULT_SETTINGS, **(entry.get("settings") or {})}
    empty = {
        "item_ids": [],
        "a_cursor": entry.get("a_cursor"),
        "b_cursor": entry.get("b_cursor"),
        "a": 0,
        "b": 0,
        "exhausted": False,
        "platform": "",
        "last_slice": False,
        "partial_day": None,
        "yield": 1.0,
        "sessions": 0,
    }
    session_floor = (
        DEFAULT_SESSION_MIN_PLAYS if session_min_plays is None else max(1, int(session_min_plays))
    )

    if activity is None:
        activity = load_activity(collection_id)
    if activity is None or activity.empty:
        return {**empty, "exhausted": True}
    if status is None:
        status = load_status(activity["item_id"].unique())

    platform = collection_platform(activity)

    # The cycle is clamped by how far the collection still is from its
    # annotation target. Measured against the truth (unique annotated videos in
    # enrichment status), not a spend meter, so annotation done by any other
    # means moves the plan closer to done rather than being paid for twice.
    # Ticks run one at a time and PLAN only fires with the queues drained and
    # results consolidated, so the count is current to within one cycle — the
    # documented worst-case overshoot.
    target = int(settings.get("annotation_target") or 0)
    remaining_target = max(
        0, target - _annotated_unique(activity, status) - max(0, int(pending or 0))
    )
    try:
        yield_ = min(1.0, max(0.5, float(expected_yield or 1.0)))
    except (TypeError, ValueError):
        yield_ = 1.0
    try:
        margin_ = max(0.0, float(margin or 0.0))
    except (TypeError, ValueError):
        margin_ = 0.0
    # What must be CUT for the remaining target to come back annotated — never
    # less than MIN_CYCLE_ITEMS while anything is still needed (see the
    # constant), and never more than the cycle size.
    target_room = (
        max(int(math.ceil(remaining_target / yield_ * (1.0 + margin_))), int(MIN_CYCLE_ITEMS))
        if remaining_target
        else 0
    )
    budget = min(int(settings["cycle_items"]), target_room)
    if budget <= 0:
        return {**empty, "platform": platform, "exhausted": True, "yield": yield_}
    # The target, not the cycle size, bounds this slice: if the yields hold it
    # is the plan's last, and the only slice allowed to buy part of a day.
    last_slice = target_room <= int(settings["cycle_items"])

    a_share = int(round(budget * float(settings["sample_share"])))
    b_share = budget - a_share

    by_day = _by_day(activity, status, _earliest_ts(settings), session_min_plays=session_floor)
    if not by_day:
        return {**empty, "platform": platform, "exhausted": True}

    all_days = sorted(by_day, reverse=True)
    min_day = int(settings["min_day_items"])
    # The spread's density: what the supervisor derived and stored for this
    # run, else derived here from the same inputs (a plan cut before the
    # supervisor stored one, or a direct call).
    days_per_month = entry.get("spread_days_per_month")
    if days_per_month is None:
        days_per_month = spread_days_per_month(
            collection_id,
            entry,
            activity=activity,
            status=status,
            expected_yield=expected_yield,
            pending=pending,
            margin=margin,
            by_day=by_day,
        )["days"]
    days_per_month = int(days_per_month or 0)
    item_day = {i: _day_key(day) for day, info in by_day.items() for i in info["need"]}

    # ---- Process B: whole days, uncapped, newest first ---------------------
    def take_b(b_budget: int):
        """Walk B from the saved cursor with this budget.

        Returns ``(picked, days_walked, done, partial_day)``; ``done`` means B
        walked off the end of the history (exhaustion is decided by the other
        process alone when a share is zero).
        """
        cursor = entry.get("b_cursor")
        picked: list[str] = []
        days: list[pd.Timestamp] = []
        if b_budget <= 0:
            return picked, days, True, None
        for day in all_days:
            if cursor and _day_key(day) >= str(cursor):
                continue  # already walked past this day in an earlier cycle
            info = by_day[day]
            if not info["need"]:
                days.append(day)  # nothing left on this day; the cursor still advances
                continue
            room = b_budget - len(picked)
            if len(info["need"]) > room:
                if last_slice:
                    # The plan's last step: buy what the target still needs of
                    # this day and leave the cursor on it (not in `days`), so a
                    # later target raise completes the day first. Whole
                    # sessions first, newest first — the walk's own order.
                    picked.extend(
                        _pick_in_day(
                            info["need"],
                            sorted(info["sessions"], key=lambda s: s[0], reverse=True),
                            room,
                            salt=f"{collection_id}:{_day_key(day)}:tail",
                            taken=set(picked),
                        )
                    )
                    return picked, days, False, _day_key(day)
                if picked:
                    # Never split a day mid-plan: Sessions must not see a
                    # half-covered sitting. A day too big for what is left of
                    # the budget waits for the next cycle.
                    return picked, days, False, None
                # A single oversized first day is still taken whole.
            picked.extend(info["need"])
            days.append(day)
            if len(picked) >= b_budget:
                return picked, days, False, None
        return picked, days, True, None

    # ---- Process A: whole sampled days, newest month first -----------------
    def take_a(a_budget: int, covered: set[str], taken: set[str]):
        """Walk A from the saved cursor. Returns ``(picked, months_walked, done)``.

        ``taken`` — what the deep dive already holds — keeps a sampled
        session's next-day items, or a day the deep dive took whole, from
        being counted twice."""
        cursor = entry.get("a_cursor")
        picked: list[str] = []
        months_walked: list[str] = []
        if a_budget <= 0:
            return picked, months_walked, True
        full = False
        months = sorted({_month_key(d) for d in all_days}, reverse=True)
        for month in months:
            if full:
                break
            if cursor and month >= str(cursor):
                continue
            # A only ever buys days that clear the Correlations floor, and never
            # a day B has already taken whole — B's day is complete, so there is
            # nothing to add and a smaller sample would be pure waste.
            eligible = [
                d
                for d in all_days
                if _month_key(d) == month
                and by_day[d]["total"] >= min_day
                and by_day[d]["need"]
                and _day_key(d) not in covered
            ]
            # Seeded draw among qualifying days rather than "the busiest days":
            # picking the busiest would bias Timelines' trends toward heavy-usage days.
            for day in stable_sample(eligible, days_per_month, salt=f"{collection_id}:{month}"):
                info = by_day[day]
                quota = int(settings["a_day_cap"]) - info["scraped"]
                if quota <= 0:
                    continue
                # The day's candidate sessions in a salted order of their
                # own — keyed by the session, not its contents, so the
                # order holds from cycle to cycle as the need shrinks — then
                # the day's other items up to the cap.
                by_key = dict(info["sessions"])
                order = [
                    (key, by_key[key])
                    for key in stable_rank(by_key, salt=f"{collection_id}:{_day_key(day)}:sessions")
                ]
                picked.extend(
                    _pick_in_day(
                        info["need"],
                        order,
                        quota,
                        salt=f"{collection_id}:{_day_key(day)}",
                        taken=taken,
                    )
                )
                if len(picked) >= a_budget:
                    full = True
                    break
            months_walked.append(month)
        else:
            return picked, months_walked, True
        return picked, months_walked, False

    picked_b, b_days, b_done, partial_day = take_b(b_share)
    b_covered = {_day_key(d) for d in b_days}
    # Whatever B did not use is the spread's to spend (B's own overshoot never
    # eats into the spread's share); a zero share stays zero.
    a_alloc = max(a_share, budget - len(picked_b)) if a_share > 0 else 0
    picked_a, a_months, a_done = take_a(a_alloc, b_covered, set(picked_b))

    spare = budget - len(picked_b) - len(picked_a)
    if spare > 0 and b_share > 0 and not b_done and partial_day is None:
        # The spread left budget on the table (its cursor is past the first
        # month, or its months are thin): the deep dive walks on with it. Re-cut
        # from the same cursor — the same days plus more — then drop any A
        # sample of a day B now holds whole.
        more_b, more_days, more_done, more_partial = take_b(len(picked_b) + spare)
        if len(more_b) > len(picked_b):
            picked_b, b_days, b_done, partial_day = more_b, more_days, more_done, more_partial
            b_covered = {_day_key(d) for d in b_days}
            picked_a = [i for i in picked_a if item_day.get(i) not in b_covered]

    b_cursor = _day_key(b_days[-1]) if b_days else entry.get("b_cursor")
    a_cursor = a_months[-1] if a_months else entry.get("a_cursor")

    # Neither process's contribution is trimmed to the cycle budget: the DAY is
    # the unit of value (a half-covered sitting is worth nothing to Sessions; a
    # thinned A-day can fall under the Correlations floor), so a cycle may
    # overshoot cycle_items by at most one B day plus one A day. The
    # annotation target still clamps the handoff, so overshoot is bounded.
    seen = set(picked_b)
    extra_a = [i for i in picked_a if i not in seen and not seen.add(i)]

    picked = picked_b + extra_a
    # The candidate sessions this slice finishes the scraping of — whole
    # days and cut days alike — for the journal and the panel.
    sessions_done = sum(
        1
        for info in by_day.values()
        for _key, ids in info["sessions"]
        if ids and all(i in seen for i in ids)
    )
    return {
        "item_ids": picked,
        "a_cursor": a_cursor,
        "b_cursor": b_cursor,
        "a": len(extra_a),
        "b": len(picked_b),
        "exhausted": bool(a_done and b_done and not picked),
        "platform": platform,
        "last_slice": bool(last_slice),
        "partial_day": partial_day,
        "yield": yield_,
        "spread_days": days_per_month,
        "sessions": int(sessions_done),
    }


def _earliest_ts(settings: dict):
    if not settings.get("earliest_date"):
        return None
    try:
        return pd.Timestamp(settings["earliest_date"]).normalize()
    except (TypeError, ValueError):
        return None


def _by_day(
    activity: pd.DataFrame,
    status: pd.DataFrame | None,
    floor_ts=None,
    session_min_plays: int = DEFAULT_SESSION_MIN_PLAYS,
) -> dict:
    """Per-day view of a collection: total size (for the ``min_day_items``
    floor), how many are already scraped, the ids still worth scraping, and
    the day's **candidate sessions** — the viewing sessions starting that
    day with at least ``session_min_plays`` plays and something left to
    scrape, each as ``(key, need ids)`` with the session's need across ALL
    its days (a sitting that runs past midnight is listed under the day it
    started, whole). Sessions are listed in key order; the callers decide
    the order they are taken in. A session starting before ``floor_ts`` is
    not a candidate: its in-window items are still in their day's ``need``
    and go item by item. Shared by both processes of :func:`plan_cycle` and
    by the spread's density derivation, so they see one and the same
    collection."""
    items = activity["item_id"].to_numpy()
    activity = activity.assign(_need=_scrapeable_mask(items, status))
    by_day: dict[pd.Timestamp, dict] = {}
    for day, grp in activity.groupby("day", observed=True):
        day = pd.Timestamp(day)
        if floor_ts is not None and day < floor_ts:
            continue
        by_day[day] = {
            "total": int(len(grp)),
            "scraped": int((~grp["_need"]).sum()),
            # Sorted so a re-plan from the same cursor yields a byte-identical
            # slice regardless of parquet row order.
            "need": sorted(str(i) for i in grp.loc[grp["_need"], "item_id"]),
            "sessions": [],
        }
    if by_day and "session" in activity.columns:
        floor = max(1, int(session_min_plays or 1))
        rows = activity[
            activity["_need"] & activity["session"].notna() & (activity["session_plays"] >= floor)
        ]
        for key, grp in rows.groupby("session", sort=True):
            try:
                start_day = pd.Timestamp(str(key)[:10])
            except (TypeError, ValueError):
                continue
            info = by_day.get(start_day)
            if info is None:
                continue
            info["sessions"].append((str(key), sorted(str(i) for i in grp["item_id"])))
    return by_day


def _pick_in_day(need: list, sessions: list, k: int, salt: str, taken: set) -> list:
    """Cut about ``k`` of a day's remaining items, whole viewing sessions first.

    ``sessions`` are the day's candidate sessions in the order to take them,
    each ``(key, need ids)``. They are taken whole, one after another, until
    ``k`` is met — the session that crosses the line included, so the cut
    itself never leaves a sitting half-covered (the overshoot is bounded by
    one session, the same class as an oversized deep-dive day). Any
    shortfall is filled from the day's other items by the salted draw — the
    sittings below the floor, and items of sessions listed under another
    day — so a sampled day still reaches its cap for the day-shaped
    analyses. ``taken`` holds the ids this cut already has (a straddling
    session brings its next-day items with it) and is honoured and extended.
    """
    picked: list[str] = []
    if k <= 0:
        return picked
    for _key, ids in sessions:
        if len(picked) >= k:
            break
        fresh = [i for i in ids if i not in taken]
        if not fresh:
            continue
        picked.extend(fresh)
        taken.update(fresh)
    short = k - len(picked)
    if short > 0:
        fill = stable_sample([i for i in need if i not in taken], short, salt=salt)
        picked.extend(fill)
        taken.update(fill)
    return picked


# The spread never samples more days a month than this, whatever the target.
MAX_SPREAD_DAYS = 31


# How long the steps of a cycle take until a collection has runs of its own
# to measure: observed production figures (1,289 scraped in 18 min; a
# 1,055-video batch job in 20 min, a 14-video one in 6; consolidations
# 1-2.5 min).
DEFAULT_TIMING = {
    "scrape_per_min": 70.0,  # videos the scraper gets through per minute
    "annotate_fixed_min": 8.0,  # a batch job's turnaround however small
    "annotate_per_video_min": 0.01,  # ...plus about a minute per 100 videos
    "consolidate_min": 2.0,  # one core-only consolidation
}
_TIMING_RUNS = 3
_TIMING_MIN_SCRAPE = 100  # a retry batch of 4 says nothing about the rate
_TIMING_MIN_ANNOTATE = 10


def expected_timing(collection_id: str, platform: str | None) -> dict:
    """How long each step of a cycle takes, measured from the collection's
    recent runs in the enrichment history — the panel's time estimate.

    Three measurements, each over the last few runs and falling back to
    :data:`DEFAULT_TIMING` when there are too few: the scraper's rate (a
    ``scrape.finished`` paired with the ``queue.drained`` that started it),
    the batch annotator's turnaround (its ``queue.drained`` to
    ``annotate.finished``; the fixed part is what is left after the per-video
    slope, which stays at the default), and a core-only consolidation
    (``refresh.finished`` events of origin "Consolidate enrichment data" that
    skipped the downstream steps carry their own ``started_ts``).

    Returns:
        ``{**DEFAULT_TIMING keys, "measured": {"scrape", "annotate",
        "consolidate"}}`` — the figures in minutes, and which of them came
        from this collection's own runs. Never raises.
    """
    out = dict(DEFAULT_TIMING)
    out["measured"] = {"scrape": False, "annotate": False, "consolidate": False}
    try:
        from web_interface.services import enrichment_journal as journal

        events = list(
            reversed(journal.read(collection_id=collection_id, platform=platform, limit=160))
        )

        def when(value):
            try:
                return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            except (TypeError, ValueError):
                return None

        def detail(e):
            d = e.get("detail")
            return d if isinstance(d, dict) else {}

        def paired(finish_kind, is_start, attempts_of, floor):
            """(attempts, minutes) for each finish paired with its start."""
            found = []
            for i, e in enumerate(events):
                if e.get("kind") != finish_kind:
                    continue
                for s in reversed(events[:i]):
                    if s.get("kind") == finish_kind:
                        break  # the previous run's finish: no start in between
                    if s.get("kind") == "queue.drained" and is_start(s):
                        t0, t1 = when(s.get("ts")), when(e.get("ts"))
                        n = attempts_of(e)
                        if t0 and t1 and t1 > t0 and n >= floor:
                            found.append((n, (t1 - t0).total_seconds() / 60))
                        break
            return found[-_TIMING_RUNS:]

        worker = lambda e: str(detail(e).get("worker") or "")  # noqa: E731
        scrapes = paired(
            "scrape.finished",
            lambda s: (
                (not platform or str(s.get("platform") or "") == platform)
                and not worker(s).startswith("queue_annotator")
            ),
            lambda e: sum(int(detail(e).get(k) or 0) for k in ("ok", "permanent", "transient")),
            _TIMING_MIN_SCRAPE,
        )
        if scrapes:
            minutes = sum(m for _, m in scrapes)
            if minutes > 0:
                out["scrape_per_min"] = round(
                    max(5.0, min(500.0, sum(n for n, _ in scrapes) / minutes)), 1
                )
                out["measured"]["scrape"] = True

        annotates = paired(
            "annotate.finished",
            lambda s: worker(s).startswith("queue_annotator"),
            lambda e: int(detail(e).get("ok") or 0) + int(detail(e).get("fail") or 0),
            _TIMING_MIN_ANNOTATE,
        )
        if annotates:
            slope = out["annotate_per_video_min"]
            fixed = sorted(m - n * slope for n, m in annotates)[len(annotates) // 2]
            out["annotate_fixed_min"] = round(max(3.0, min(30.0, fixed)), 1)
            out["measured"]["annotate"] = True

        consolidations = []
        for e in events:
            d = detail(e)
            if (
                e.get("kind") != "refresh.finished"
                or d.get("origin") != "Consolidate enrichment data"
            ):
                continue
            if int(d.get("studies") or 0):
                continue  # a full downstream refresh, not a consolidation
            t0, t1 = when(d.get("started_ts")), when(e.get("ts"))
            if t0 and t1 and t1 > t0:
                consolidations.append((t1 - t0).total_seconds() / 60)
        consolidations = consolidations[-_TIMING_RUNS:]
        if consolidations:
            median = sorted(consolidations)[len(consolidations) // 2]
            out["consolidate_min"] = round(max(0.5, min(15.0, median)), 1)
            out["measured"]["consolidate"] = True
    except Exception as exc:
        logger.error(f"collection_enrichment.expected_timing failed: {exc}")
    return out


def spread_days_per_month(
    collection_id: str,
    entry: dict,
    activity: pd.DataFrame | None = None,
    status: pd.DataFrame | None = None,
    expected_yield: float = 1.0,
    pending: int = 0,
    margin: float = 0.0,
    by_day: dict | None = None,
) -> dict:
    """How many days a month the spread must sample to deliver its share of
    the target — the density that used to be the "max days / month" setting.

    The target says how much to buy and the balance says what share of it
    the spread buys; the per-day cap says what one sampled day is worth. The
    days per month follow: the smallest uniform density at which the months
    still ahead of the spread's cursor hold enough capped videos. Uniform,
    so Timelines sees the same sampling density across the whole history,
    and the smallest, so the spread spends no more days than the target
    needs. Walks the same salted ranking :func:`plan_cycle` draws from, so a
    density of ``n`` takes exactly the first ``n`` of that ranking in every
    month, and a later raise adds days rather than replacing them.

    Args:
        collection_id: Salts the per-month ranking, as in :func:`plan_cycle`.
        entry: The ledger entry (settings and ``a_cursor``).
        activity, status: Pre-loaded, else loaded here.
        expected_yield, pending, margin: As for :func:`plan_cycle` — the
            spread's share is measured against what must be CUT for the
            target to come back annotated.
        by_day: A pre-built :func:`_by_day` view, when the caller has one.

    Returns:
        ``{"days", "videos", "capacity", "months", "exhausted"}``: the
        density; the videos the spread is asked for; what the months ahead
        can supply at that density; how many months lie ahead; and whether
        even the densest walk falls short (the deep dive covers the rest
        when it has any share — at 100% spread the plan will stop short).
    """
    settings = {**DEFAULT_SETTINGS, **(entry.get("settings") or {})}
    out = {"days": 0, "videos": 0, "capacity": 0, "months": 0, "exhausted": False}
    share = float(settings.get("sample_share") or 0.0)
    target = int(settings.get("annotation_target") or 0)
    if share <= 0 or target <= 0:
        return out
    if activity is None:
        activity = load_activity(collection_id)
    if activity is None or activity.empty:
        return out
    if status is None:
        status = load_status(activity["item_id"].unique())
    remaining = max(0, target - _annotated_unique(activity, status) - max(0, int(pending or 0)))
    try:
        yield_ = min(1.0, max(0.5, float(expected_yield or 1.0)))
    except (TypeError, ValueError):
        yield_ = 1.0
    try:
        margin_ = max(0.0, float(margin or 0.0))
    except (TypeError, ValueError):
        margin_ = 0.0
    videos = int(math.ceil(remaining / yield_ * (1.0 + margin_) * share))
    out["videos"] = videos
    if videos <= 0:
        return out

    if by_day is None:
        by_day = _by_day(activity, status, _earliest_ts(settings))
    cursor = entry.get("a_cursor")
    min_day = int(settings["min_day_items"])
    cap = int(settings["a_day_cap"])
    # The months the spread has still to walk, each with its qualifying days
    # in draw order and what each day can still supply under the cap.
    per_month: dict[str, list] = {}
    for day, info in by_day.items():
        month = _month_key(day)
        if cursor and month >= str(cursor):
            continue
        if info["total"] < min_day or not info["need"]:
            continue
        per_month.setdefault(month, []).append(day)
    if not per_month:
        out["exhausted"] = True
        return out
    quotas = {
        month: [
            max(0, min(cap - by_day[d]["scraped"], len(by_day[d]["need"])))
            for d in stable_rank(days, salt=f"{collection_id}:{month}")
        ]
        for month, days in per_month.items()
    }
    out["months"] = len(quotas)
    densest = min(MAX_SPREAD_DAYS, max(len(q) for q in quotas.values()))
    capacity = 0
    for n in range(1, densest + 1):
        capacity = sum(sum(q[:n]) for q in quotas.values())
        if capacity >= videos:
            out.update(days=n, capacity=capacity)
            return out
    out.update(days=densest, capacity=capacity, exhausted=True)
    return out


# --------------------------------------------------------------------------- #
# Scrape -> annotate handoff
# --------------------------------------------------------------------------- #


def handoff_scraped(
    collection_id: str,
    entry: dict,
    activity: pd.DataFrame | None = None,
    status: pd.DataFrame | None = None,
    annotation_yield: float = 1.0,
) -> dict:
    """What of this collection may enter annotation, and the surviving in-flight set.

    Called only after a consolidation, which is the moment scrape outcomes become
    visible in ``enrichment_status.parquet``. Never at plan time — see
    :func:`annotation_eligible` for why an unscraped id in the annotation queue is
    unrecoverable.

    Scope: every scraped-but-unannotated video in the collection, bounded by
    the plan's annotation target. Annotating an already-scraped video is the
    cheapest step toward the target, so the loop always clears that backlog
    before any new scraping — and because the handoff outranks the plan step
    in the tick, that ordering needs no extra machinery. The target is what
    bounds the sweep; a legacy ``annotate_existing`` key in a stored plan is
    inert. The ``in_flight`` set does not scope the handoff; it is the plan's
    record of queued scrapes, which is what stall detection reads.

    Returns:
        ``{"ready": [ids to queue now], "in_flight": [ids still awaiting a
        scrape outcome]}``. Resolved ids (annotated, permanently failed either
        way) leave in_flight so it cannot grow without bound.
    """
    settings = {**DEFAULT_SETTINGS, **(entry.get("settings") or {})}
    in_flight = [str(i) for i in (entry.get("in_flight") or [])]
    target = int(settings.get("annotation_target") or 0)

    if activity is None:
        activity = load_activity(collection_id)
    if activity is None or activity.empty:
        return {"ready": [], "in_flight": in_flight}
    ids = list(dict.fromkeys(activity["item_id"].astype(str)))

    if status is None:
        status = load_status(activity["item_id"].unique())

    eligible = annotation_eligible(ids, status)
    # Clamp to what the target still needs. No target = nothing may be handed
    # off: the plan's goal has been unset, so it must not keep spending on the
    # strength of items queued under an earlier goal. The clamp allows for the
    # share of annotations expected to fail (``annotation_yield``, ~0.98 on
    # TikTok): handing off exactly the shortfall left the plan a few dozen
    # short every time and cost a whole extra cycle — the over-buy is at most
    # that share of one handoff, and the plan closes in one.
    try:
        ann_yield = min(1.0, max(0.5, float(annotation_yield or 1.0)))
    except (TypeError, ValueError):
        ann_yield = 1.0
    need = max(0, target - _annotated_unique(activity, status))
    room = int(math.ceil(need / ann_yield)) if need else 0
    # What the plan itself cut is annotated even past what the target still
    # needs, up to the floor: a slice is never smaller than MIN_CYCLE_ITEMS,
    # so its tail may overshoot the target, and clamping it here would leave
    # those videos scraped for nothing. The overshoot stays bounded by the
    # floor (a target lowered mid-plan does not annotate a whole in-flight
    # slice), and the backlog sweep (videos scraped by anything else) is
    # bounded by the target alone. No target = nothing at all, as above.
    flight = set(in_flight)
    own = [i for i in eligible if i in flight][: max(room, int(MIN_CYCLE_ITEMS))] if target else []
    rest = [i for i in eligible if i not in flight]
    eligible = own + rest[: max(0, room - len(own))]

    # Prune in_flight: an id leaves once its outcome is known — handed off now,
    # already annotated (ok or fail), or its scrape permanently failed. What
    # remains is still genuinely awaiting a scrape.
    resolved = set(eligible)
    if status is not None and not status.empty:
        for iid in in_flight:
            if iid in resolved:
                continue
            if iid in status.index:
                row = status.loc[iid]
                if (
                    bool(row.get("annotated_ok"))
                    or bool(row.get("annotated_fail"))
                    or bool(row.get("scrape_fail"))
                ):
                    resolved.add(iid)
    remaining = [i for i in in_flight if i not in resolved]
    return {"ready": eligible, "in_flight": remaining}


def classify_for_enrichment(
    item_ids, status: pd.DataFrame | None, default_platform: str, platform_of: dict | None = None
) -> tuple[dict[str, list[str]], list[str]]:
    """Split ids into what still needs a scrape and what can be annotated now.

    The one classification behind every "queue these videos" action: an id
    not yet scraped (and not permanently failed) goes to its platform's scrape
    queue; a scraped id with media that is neither annotated nor permanently
    failed goes to annotation (the :func:`annotation_eligible` rule). Anything
    else is done or dead and is left alone.

    Args:
        item_ids: Candidate ids.
        status: Enrichment status indexed by item_id (or with an ``item_id``
            column); None means nothing has been scraped.
        default_platform: Scrape queue for ids whose platform is unknown.
        platform_of: Optional {item_id: platform}, taking precedence over the
            status's ``source_platform``.

    Returns:
        ``({platform: [ids to scrape]}, [ids to annotate])``, each sorted.
    """
    ids = list(dict.fromkeys(str(i) for i in item_ids if str(i)))
    if status is not None and status.index.name != "item_id" and "item_id" in status.columns:
        status = status.assign(item_id=status["item_id"].astype(str)).drop_duplicates("item_id")
        status = status.set_index("item_id")
    platform_of = platform_of or {}
    to_annotate = set(annotation_eligible(ids, status)) if status is not None else set()
    idx = pd.Index(ids)

    def _flag(name: str) -> np.ndarray:
        if status is None or name not in status.columns:
            return np.zeros(len(ids), dtype=bool)
        return status[name].reindex(idx).fillna(False).to_numpy(dtype=bool)

    needs_scrape = ~_flag("scraped_ok") & ~_flag("scrape_fail")
    status_platform = (
        status["source_platform"].reindex(idx).to_numpy()
        if status is not None and "source_platform" in status.columns
        else np.full(len(ids), None)
    )
    to_scrape: dict[str, list[str]] = {}
    for iid, need, plat in zip(ids, needs_scrape, status_platform):
        if not need:
            continue
        p = platform_of.get(iid) or (plat if isinstance(plat, str) and plat else default_platform)
        to_scrape.setdefault(p, []).append(iid)
    return {p: sorted(v) for p, v in to_scrape.items()}, sorted(to_annotate)


def queue_for_annotation(item_ids: list[str]) -> int:
    """Append ids to the global annotation queue atomically. Returns how many."""
    ids = [str(i) for i in item_ids if str(i)]
    if not ids:
        return 0
    data_io.update_json(
        storage_location="cache",
        filename=ANNOTATE_QUEUE_FILENAME,
        mutate=lambda current: sorted(
            {str(v) for v in (current if isinstance(current, list) else [])} | set(ids)
        ),
        default=[],
    )
    return len(ids)


# --------------------------------------------------------------------------- #
# Progress, for the modal
# --------------------------------------------------------------------------- #


def progress(collection_id: str, entry: dict | None = None) -> dict:
    """Coverage and milestone figures for one collection's enrichment panel.

    Reads the truth (activity + enrichment status) rather than the ledger, so the
    numbers stay right even if a plan is re-armed, edited or hand-queued around.

    Two different denominators come back, and mixing them up is the easy mistake:

    * ``total_items`` counts **video-days** — one row per (video, day), because a
      video replayed twice in one day is one unit of work but the same video seen
      on three days is three days' worth of viewing to explain.
    * ``unique_items`` counts **videos**. This is what the target is measured
      in: a video is scraped and annotated once, however often it was watched.

    ``target_floor`` / ``target_ceiling`` bound the useful annotation target:
    at or below the floor (what is already annotated) the target is already
    met, and above the ceiling (everything not permanently failed) it can never
    be reached.
    """
    entry = entry if isinstance(entry, dict) else (get_plan(collection_id) or {})
    settings = {**DEFAULT_SETTINGS, **(entry.get("settings") or {})}
    out = {
        "state": entry.get("state"),
        "cycles": int(entry.get("cycles") or 0),
        "spent_items": int(entry.get("spent_items") or 0),
        "annotation_target": int(settings.get("annotation_target") or 0),
        "a_cursor": entry.get("a_cursor"),
        "b_cursor": entry.get("b_cursor"),
        # The current run's starting line: when it was armed, and how many of
        # the collection's videos were annotated at that moment. The panel
        # reports progress against it — without a recorded start there is no
        # way to say how far a run has come, only how far the collection has.
        # None on a plan armed before this was recorded.
        "run_started_at": entry.get("run_started_at"),
        "run_start_annotated": entry.get("run_start_annotated"),
        # Where the LAST run ended, stamped when the plan closed: the meter of
        # a finished run reads these and stands still while the operator moves
        # the target to prepare the next one.
        "run_finished_at": entry.get("run_finished_at"),
        "run_end_annotated": entry.get("run_end_annotated"),
        "run_end_target": entry.get("run_end_target"),
        "stall_count": int(entry.get("stall_count") or 0),
        "last_error": entry.get("last_error"),
        "last_cycle_at": entry.get("last_cycle_at"),
        "last_batch": entry.get("last_batch"),
        # The plan's measured yield (scraped and annotated per video cut),
        # for the panel's time estimate; None until a cycle has run.
        "last_yield": entry.get("last_yield"),
        # What Auto resolved cycle_items to last cycle (None in manual mode) —
        # the panel's disabled input displays it.
        "last_auto_cycle_items": entry.get("last_auto_cycle_items"),
        # {since, pending} while the plan has nothing more to scrape and waits
        # for its last queued videos to be annotated; None otherwise.
        "finishing": entry.get("finishing") or None,
        # The spread's derived density for the current run (None before the
        # first cycle) — the panel shows it beside the per-day cap.
        "spread_days_per_month": entry.get("spread_days_per_month"),
        "milestone_days": MILESTONE_DAYS,
        "total_items": 0,
        "scraped_items": 0,
        "annotated_items": 0,
        "unique_items": 0,
        "unique_scraped": 0,
        "unique_annotated": 0,
        "unique_failed": 0,
        "unique_awaiting": 0,
        "total_days": 0,
        "qualifying_days": 0,
        "milestone_pct": 0.0,
        "oldest_day": None,
        "newest_day": None,
        "target_floor": 0,
        "target_ceiling": 0,
        "sessions": _session_figures(None, [], DEFAULT_SESSION_MIN_PLAYS),
    }
    try:
        activity = load_activity(collection_id)
        if activity is None or activity.empty:
            return out
        status = load_status(activity["item_id"].unique())
        items = activity["item_id"].to_numpy()
        if status is not None and not status.empty:
            scraped = status["scraped_ok"].reindex(items).fillna(False).to_numpy(dtype=bool)
            annotated = status["annotated_ok"].reindex(items).fillna(False).to_numpy(dtype=bool)
        else:
            scraped = np.zeros(len(items), dtype=bool)
            annotated = np.zeros(len(items), dtype=bool)

        # Per-video (not per video-day) coverage: what the budget actually pays
        # for. `u_failed` is the permanently unprocessable tail — annotation
        # failed for good, or the scrape failed and will never be retried — so
        # it belongs in neither the "done" nor the "still to do" figure.
        unique_ids = pd.Index(pd.unique(items))
        if status is not None and not status.empty:

            def _uflag(name):
                if name not in status.columns:
                    return np.zeros(len(unique_ids), dtype=bool)
                return status[name].reindex(unique_ids).fillna(False).to_numpy(dtype=bool)

            u_scraped = _uflag("scraped_ok")
            u_annotated = _uflag("annotated_ok")
            u_failed = ~u_annotated & (
                _uflag("annotated_fail") | (_uflag("scrape_fail") & ~u_scraped)
            )
            # The backlog the handoff annotates first: scraped, not yet
            # annotated, and not burnt (a failed annotation never re-queues).
            u_awaiting = u_scraped & ~u_annotated & ~_uflag("annotated_fail")
        else:
            u_scraped = np.zeros(len(unique_ids), dtype=bool)
            u_annotated = np.zeros(len(unique_ids), dtype=bool)
            u_failed = np.zeros(len(unique_ids), dtype=bool)
            u_awaiting = np.zeros(len(unique_ids), dtype=bool)

        # Per-row failed mask, day-aligned like `scraped`/`annotated` above.
        if status is not None and not status.empty:

            def _rflag(name):
                if name not in status.columns:
                    return np.zeros(len(items), dtype=bool)
                return status[name].reindex(items).fillna(False).to_numpy(dtype=bool)

            row_failed = ~annotated & (
                _rflag("annotated_fail") | (_rflag("scrape_fail") & ~scraped)
            )
        else:
            row_failed = np.zeros(len(items), dtype=bool)

        # Four states that partition a row: annotated, awaiting annotation,
        # failed for good, or still to scrape. A scraped video whose
        # annotation burnt out is failed, not awaiting (counting it as both
        # would leave the chart's "not yet scraped" remainder short by that
        # many).
        frame = activity.assign(
            _ann=annotated,
            _await=scraped & ~annotated & ~row_failed,
            _fail=row_failed,
            _need=_scrapeable_mask(items, status),
        )
        grouped = frame.groupby("day", observed=True)
        per_day = grouped["_ann"].sum()
        min_day = int(settings["min_day_items"])
        # A "qualifying" day is one Correlations would actually keep: at least
        # min_day_items of it annotated.
        qualifying = int((per_day >= min_day).sum())

        # The stacked daily series for the panel's activity chart: per active
        # day, how the day's video-days split by enrichment state. One row per
        # active day (~a few hundred) — small enough to ride on every load.
        agg = grouped.agg(
            _n=("_ann", "size"), _a=("_ann", "sum"), _w=("_await", "sum"), _f=("_fail", "sum")
        )
        agg = agg.sort_index()
        # Each day's place in its month's salted draw — the very ranking the
        # random daily sample takes its days from (plan_cycle's take_a), so
        # the panel's estimate can land on the planner's own days rather
        # than the newest ones. Ranked over every active day: a hash order
        # keeps its relative order on any subset, so the planner's draw
        # among the eligible days is this order restricted to them.
        draw: dict = {}
        for month, days in pd.Series(list(agg.index), index=agg.index).groupby(
            [_month_key(d) for d in agg.index]
        ):
            for pos, day in enumerate(stable_rank(list(days), salt=f"{collection_id}:{month}")):
                draw[day] = pos
        daily = {
            "dates": [_day_key(d) for d in agg.index],
            "annotated": [int(v) for v in agg["_a"]],
            "awaiting": [int(v) for v in agg["_w"]],
            "failed": [int(v) for v in agg["_f"]],
            "total": [int(v) for v in agg["_n"]],
            "draw": [int(draw.get(d, 0)) for d in agg.index],
        }

        out.update(
            {
                "sessions": _session_figures(frame, daily["dates"], session_min_plays()),
                "total_items": int(len(items)),
                "scraped_items": int(scraped.sum()),
                "annotated_items": int(annotated.sum()),
                "unique_items": int(len(unique_ids)),
                "unique_scraped": int(u_scraped.sum()),
                "unique_annotated": int(u_annotated.sum()),
                "unique_failed": int(u_failed.sum()),
                "unique_awaiting": int(u_awaiting.sum()),
                # The window of targets that do anything: below what is already
                # annotated the plan is instantly complete, above everything that
                # has not permanently failed it can never finish. Still a ceiling,
                # not a promise — videos can keep failing on the way there.
                "target_floor": int(u_annotated.sum()),
                "target_ceiling": int(len(unique_ids) - int(u_failed.sum())),
                "total_days": int(frame["day"].nunique()),
                "qualifying_days": qualifying,
                "milestone_pct": round(min(1.0, qualifying / MILESTONE_DAYS) * 100, 1),
                "oldest_day": _day_key(frame["day"].min()),
                "newest_day": _day_key(frame["day"].max()),
                "daily": daily,
                "min_day_items": min_day,
            }
        )
    except Exception as exc:
        logger.error(f"collection_enrichment.progress({collection_id}) failed: {exc}")
    return out


def _session_figures(frame: pd.DataFrame | None, dates: list, min_plays: int) -> dict:
    """The panel's viewing-session figures, from the day-aligned status frame
    :func:`progress` builds (``_ann``, ``_await``, ``_fail``, ``_need`` per
    (item, day) row, plus the ``session`` columns of :func:`load_activity`).

    A **candidate** session has at least ``min_plays`` plays (the Sessions
    tab's floor); it is **analysis-ready** once every item in it is
    annotated or has failed for good — whole-session coverage, the mirror of
    a deep-dive day. ``per`` carries the candidates NOT yet ready, newest
    first, as three parallel int lists the panel's estimate needs and
    nothing more (it is polled while a run is active): ``d`` the index of
    the session's start day in ``dates``, ``n`` the items still to scrape,
    ``w`` the items scraped and awaiting annotation.
    """
    out = {
        "min_plays": int(min_plays),
        "total": 0,
        "candidates": 0,
        "ready": 0,
        "per": {"d": [], "n": [], "w": []},
    }
    if frame is None or frame.empty or "session" not in frame.columns:
        return out
    rows = frame[frame["session"].notna()]
    if rows.empty:
        return out
    agg = rows.groupby("session", sort=True).agg(
        _plays=("session_plays", "first"),
        _distinct=("item_id", "size"),
        _a=("_ann", "sum"),
        _f=("_fail", "sum"),
        _w=("_await", "sum"),
        _n=("_need", "sum"),
    )
    out["total"] = int(len(agg))
    cand = agg[agg["_plays"] >= int(min_plays)]
    ready = (cand["_a"] + cand["_f"]) >= cand["_distinct"]
    out["candidates"] = int(len(cand))
    out["ready"] = int(ready.sum())
    todo = cand[~ready].sort_index(ascending=False)
    day_idx = {d: i for i, d in enumerate(dates)}
    out["per"] = {
        "d": [day_idx.get(str(k)[:10], -1) for k in todo.index],
        "n": [int(v) for v in todo["_n"]],
        "w": [int(v) for v in todo["_w"]],
    }
    return out


def last_tick() -> dict:
    """The supervisor's most recent tick, as the modal needs to report it.

    On Cloud Run a tick is a dispatched Cloud Task, so the POST that starts one
    can only say it was dispatched — it cannot say what the tick decided. Without
    this the panel reads the same whether the loop queued a slice or found the
    budget already spent, which is exactly how a plan that is silently complete
    looks like a broken loop.

    Returns:
        ``{"state", "action", "message", "error", "start_time", "updated_at"}``,
        or ``{}`` when the supervisor has never run (or the status is unreadable).
    """
    try:
        from web_interface.tasks.task_status import read_task_status

        status = read_task_status(SUPERVISOR_TASK) or {}
    except Exception as exc:
        logger.error(f"collection_enrichment.last_tick failed: {exc}")
        return {}
    if not isinstance(status, dict) or not status:
        return {}
    data = status.get("data") if isinstance(status.get("data"), dict) else {}
    progress_msg = (
        (status.get("progress") or {}).get("message")
        if isinstance(status.get("progress"), dict)
        else None
    )
    return {
        "state": status.get("state"),
        "action": data.get("action"),
        "message": data.get("message") or progress_msg,
        "error": status.get("error"),
        "start_time": status.get("start_time"),
        "updated_at": status.get("updated_at"),
    }


def activity(platform: str | None = None) -> dict:
    """What the enrichment machinery is doing right now, for the panel's
    status strip.

    Answers "what is actually happening" from the worker task statuses — the
    same files the supervisor's busy gate reads — rather than from anything
    the client remembers, so the strip can never disagree with the workers.
    One running worker is enough: the machinery is serial by design, and the
    strip is a summary, not a scheduler view.

    Args:
        platform: The plan's platform, to name the right scraper queue. When
            unknown (no plan yet), only the shared annotator / consolidation
            workers are reported.

    Returns:
        ``{"kind", "worker", "message", "started_at"}`` where ``kind`` is one
        of ``"scraping"``, ``"annotating"``, ``"consolidating"`` or
        ``"waiting"``; ``message`` is the running worker's own latest progress
        line (None when it has not reported one).
    """
    candidates = []
    if platform:
        candidates.append((f"queue_scraper_{platform}", "scraping"))
    candidates += [
        ("queue_annotator_batch", "annotating"),
        ("queue_annotator", "annotating"),
        ("consolidate_enrichment", "consolidating"),
    ]
    try:
        from web_interface.services.worker_status import is_worker_running
        from web_interface.tasks.task_status import read_task_status

        for name, kind in candidates:
            if not is_worker_running(name):
                continue
            status = read_task_status(name) or {}
            progress_msg = (
                (status.get("progress") or {}).get("message")
                if isinstance(status.get("progress"), dict)
                else None
            )
            return {
                "kind": kind,
                "worker": name,
                "message": progress_msg,
                "started_at": status.get("start_time"),
            }
        # A downstream refresh run (embeddings, map, studies…) gates every
        # tick just like a worker does, but no single worker names it —
        # without this the strip reads "waiting for the next tick" for the
        # whole of a pipeline run, which can take 15 minutes.
        from web_interface.services import refresh_pipeline

        if refresh_pipeline.run_in_flight():
            run = refresh_pipeline.load_run(reload=False) or {}
            return {
                "kind": "refreshing",
                "worker": "refresh_pipeline",
                "message": run.get("origin_label") or None,
                "started_at": run.get("started_ts"),
            }
    except Exception as exc:
        logger.error(f"collection_enrichment.activity failed: {exc}")
    return {"kind": "waiting", "worker": None, "message": None, "started_at": None}


now_iso = utc_now_iso
