"""Backlog annotator: a machine's own annotator works through the annotation backlog.

Runs on a machine that shares the Hub's storage but is not the hosted Hub (a
Mac with a local model). It claims a chunk of the backlog, annotates it with
this machine's annotator, writes the raw and refined result files to the
shared storage, and repeats. It never consolidates: the hosted Hub does, and
picks the new files up on its next consolidation.

    FYP_FORCE_GCS=1 FYP_ANNOTATION_BACKEND=qwen_local \\
        python -m web_interface.workers.backlog_annotator run

``FYP_ANNOTATION_BACKEND`` is required for ``run``: this tool is for a
machine's own annotator, and refuses to run on the shared, admin-selected one.
Several copies may run against one backlog (claims keep them apart). Ctrl-C or
SIGTERM stops after the chunk in progress; a killed process loses only that
chunk, which returns to the backlog when its claim goes stale. With an empty
or paused backlog ``run`` waits and looks again.

The other commands inspect and steer the backlog from the same machine::

    ... backlog_annotator status
    ... backlog_annotator add --study "My study" [--lane urgent] [--front]
    ... backlog_annotator add --collection <id> | --file ids.txt | --all
    ... backlog_annotator remove --file ids.txt
    ... backlog_annotator empty [--lane urgent]
    ... backlog_annotator pause | resume | retry-failed
    ... backlog_annotator drift [--init ids.txt | --now]
    ... backlog_annotator collect

On the machine that keeps the stills and soundtrack (``[extraction]
collect_sent``), ``run`` also collects, in the background, the ones the cloud
extraction job sent (``web_interface/workers/extraction_job.py``); ``collect``
does it once, until none are waiting.

``run`` fetches each chunk's videos ahead of the model (``--no-media-ahead``
turns that off) and, with ``--drift-dir``, runs the weekly drift check between
chunks (``web_interface/services/backlog_drift.py``).

A dropped connection is waited out (``fyp/core/network_wait.py``): a claim
that cannot read the backlog tries again later, a video that cannot be fetched
stays listed rather than failing, and a chunk's results are held until they
can be saved. Nothing an outage causes counts against a video or stops the run.

After ``--unload-after`` minutes (15) without a chunk, the model copies and
the extraction tools are stopped to give back their memory; the next chunk
starts them again.

Not a registered Hub worker (hence no ``run_`` prefix): it is started by hand
or as a service on the second machine, never from the web UI or Cloud Tasks.

See ``web_interface/services/annotation_backlog.py`` for the files involved
and the DEVELOPING.md runbook for operating it.
"""

import functools
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time

# A chunk that brings back no result at all (its results could not be read
# back) is retried later; this many in a row stop the run.
MAX_EMPTY_CHUNKS = 3
# Seconds to wait before looking again when there is nothing to take: every id
# in reach is spoken for, the backlog is paused, or it is empty.
IDLE_WAIT_S = 120
# Minutes without a chunk after which the model copies and the extraction
# tools are stopped to give back their memory (about 85 GB on the Mac Studio,
# held even while idle). The next chunk starts them again (about a minute).
IDLE_UNLOAD_MINUTES = 15
# Videos per claim. Each chunk ends with the copies idle while its results are
# written and the next chunk is claimed (about 30 s in the first pilot, more as
# the backlog's lists grow), so larger chunks lose less time. A process that is
# killed loses at most one chunk, which returns to the backlog.
DEFAULT_CHUNK = 200
DEFAULT_MEDIA_AHEAD_DIR = os.path.join(tempfile.gettempdir(), "fyp_media_ahead")
# Seconds between looks for sent stills and soundtrack when none were waiting.
COLLECT_WAIT_S = 60


def collect_until_empty(log=None, stop_requested=None) -> dict:
    """Collect sent stills and soundtrack until none are waiting.

    Returns:
        ``{"moved", "failed", "bytes"}`` over all rounds.
    """
    from fyp.annotation.extraction import store

    say = log or functools.partial(print)
    stop_requested = stop_requested or (lambda: False)
    totals = {"moved": 0, "failed": 0, "bytes": 0}
    while not stop_requested():
        got = store.collect_sent()
        for key in totals:
            totals[key] += got[key]
        if got["moved"] or got["failed"]:
            say(
                f"Collected {got['moved']:,} sent file(s) ({got['bytes'] / 1e6:,.1f} MB)"
                + (f"; {got['failed']:,} failed" if got["failed"] else "")
                + "."
            )
        # Every file failing means something is wrong here: stop and try later.
        if not got["more"] or not got["moved"]:
            break
    return totals


def start_collecting(stop_requested, log=None, sleep=time.sleep):
    """Collect sent stills and soundtrack in a background thread, if this machine does.

    Returns:
        The thread, or None when this machine does not collect
        (``[extraction] collect_sent`` off, or no ``raw_folder``).
    """
    import threading

    from fyp.annotation.extraction.runner import extraction_cf

    cf = extraction_cf()
    if not (cf.get("collect_sent") and str(cf.get("raw_folder") or "").strip()):
        return None
    say = log or functools.partial(print)

    def _loop():
        while not stop_requested():
            try:
                collect_until_empty(log=say, stop_requested=stop_requested)
            except Exception as exc:
                say(f"Collecting sent files failed, trying again later: {exc!r}")
            for _ in range(COLLECT_WAIT_S):
                if stop_requested():
                    return
                sleep(1)

    thread = threading.Thread(target=_loop, name="collect-sent", daemon=True)
    thread.start()
    return thread


def unload_models() -> list[str]:
    """Stop the model copies and the extraction tools, to give back their memory.

    Both start again by themselves on their next video. A model loaded inside
    this process (one copy, no child processes) stays loaded: MLX cannot
    reliably free it.

    Returns:
        What was stopped, for the log (empty when nothing was running).
    """
    from fyp.annotation.backends import qwen_copies
    from fyp.annotation.extraction import runner

    freed = []
    copies = qwen_copies.unload_pool()
    if copies:
        freed.append(f"{copies} model {'copy' if copies == 1 else 'copies'}")
    if runner.stop_engine():
        freed.append("the extraction tools")
    return freed


def run(
    chunk: int = DEFAULT_CHUNK,
    max_chunks: int | None = None,
    stop_requested=None,
    annotate=None,
    sleep=time.sleep,
    wait_when_empty: bool = False,
    log=None,
    media_ahead_dir: str | None = None,
    drift_dir: str | None = None,
    drift_check=None,
    unload_after: float | None = IDLE_UNLOAD_MINUTES * 60,
    unload=None,
    clock=time.monotonic,
) -> dict:
    """Work through the backlog until a limit is hit or a stop is asked.

    Args:
        chunk: Videos per claim.
        max_chunks: Stop after this many annotated chunks (``None`` = no limit).
        stop_requested: ``() -> bool``; checked between chunks and while waiting.
        annotate: ``(ids) -> (ok_ids, fail_ids)``; defaults to the Hub's
            ``annotate_from_video_id_list`` (injected in tests).
        sleep: Injected in tests.
        wait_when_empty: Keep waiting for new ids when the backlog is empty
            (a service); otherwise an empty backlog ends the run.
        log: ``(line) -> None`` for the run's own lines (default: print).
        media_ahead_dir: Fetch each chunk's videos ahead of the model into this
            folder (``None`` = each video is downloaded when it is needed).
        drift_dir: The weekly drift check's folder (``None`` = no check).
        drift_check: ``() -> summary``; runs the drift check (injected in tests).
        unload_after: Seconds without a chunk (or drift check) after which the
            model copies and the extraction tools are stopped to give back
            their memory; the next chunk starts them again. ``None`` or 0 =
            never.
        unload: ``() -> list of what was stopped``; defaults to
            :func:`unload_models` (injected in tests).
        clock: Seconds, for the idle time (injected in tests).

    Returns:
        ``{"chunks", "ok", "fail", "dropped", "remaining", "reason"}``.
    """
    from fyp.annotation import annotation_versioning
    from fyp.annotation.backends import active_backend_name, media_ahead
    from fyp.core import network_wait
    from web_interface.services import annotation_backlog as backlog
    from web_interface.services import backlog_drift

    stop_requested = stop_requested or (lambda: False)
    say = log or functools.partial(print)
    backend = active_backend_name()

    if media_ahead_dir:
        # Set before the model copies start, so they inherit it; anything a
        # killed run left behind is cleared first.
        os.makedirs(media_ahead_dir, exist_ok=True)
        for name in os.listdir(media_ahead_dir):
            if name.endswith((".mp4", ".part")):
                os.unlink(os.path.join(media_ahead_dir, name))
        os.environ[media_ahead.MEDIA_AHEAD_ENV] = media_ahead_dir

    if annotate is None:
        from fyp.annotation.machine_annotation import annotate_from_video_id_list, platform_map_for

        def annotate(ids):
            platforms = platform_map_for(ids)
            # A video already coded is in the claim only for its extracted
            # fields. Read strictly: a file read as empty would code it again.
            code_ids = network_wait.keep_trying(
                lambda: backlog.needing_coding(ids, strict=True),
                what="reading which videos still need coding",
                retry_on=(backlog.BacklogUnreadable,),
            )
            if not media_ahead_dir:
                return annotate_from_video_id_list(
                    fine_list=ids,
                    verbose=False,
                    dry_run=False,
                    platform_by_id=platforms,
                    code_ids=code_ids,
                )
            with media_ahead.Prefetcher(ids, platforms, media_ahead_dir):
                return annotate_from_video_id_list(
                    fine_list=ids,
                    verbose=False,
                    dry_run=False,
                    platform_by_id=platforms,
                    code_ids=code_ids,
                )

    if drift_check is None and drift_dir:

        def drift_check():
            from fyp.annotation.backends import get_backend
            from fyp.annotation.extraction import annotation_pass
            from fyp.annotation.machine_annotation import platform_map_for

            annotator = get_backend(backend)
            return backlog_drift.run(
                drift_dir,
                annotator.annotate_one,
                platform_map_for(backlog_drift.drift_ids(drift_dir)),
                workers=getattr(annotator, "max_workers", 1),
                # The same videos' picture and sound vectors, when this machine makes them.
                extract_one=annotation_pass.remake_vectors if annotation_pass.enabled() else None,
            )

    previous = backlog_drift.summaries(drift_dir) if drift_dir else []
    drift = {"last": previous[-1] if previous else None}
    started = backlog._now()
    totals = {"chunks": 0, "ok": 0, "fail": 0, "dropped": 0}
    empty_in_a_row = 0
    reason = ""
    last_chunk_at = None  # when this run last wrote result files
    unload = unload or unload_models
    # Since when nothing has used the models, and whether they were unloaded since.
    idle = {"since": clock(), "unloaded": False}

    def _status(state: str, **extra) -> None:
        elapsed = max((backlog._now() - started).total_seconds(), 1.0)
        done = totals["ok"] + totals["fail"]
        backlog.write_status(
            state=state,
            backend=backend,
            annotation_version=annotation_versioning.active_annotation_version(),
            started_at=started.isoformat(),
            chunk_size=chunk,
            seconds_per_video=round(elapsed / done, 2) if done else None,
            last_chunk_at=last_chunk_at,
            drift=drift["last"],
            **totals,
            **extra,
        )

    def _busy() -> None:
        """The models were just used: the idle time starts again."""
        idle["since"], idle["unloaded"] = clock(), False

    def _unload_due_in() -> float | None:
        """Seconds until the models are unloaded (None = not due: off, or already done)."""
        if not unload_after or idle["unloaded"]:
            return None
        return max(0.0, unload_after - (clock() - idle["since"]))

    def _maybe_unload() -> None:
        """Unload the models once they have been idle long enough."""
        if _unload_due_in() != 0.0:
            return
        idle["unloaded"] = True
        try:
            freed = unload()
        except Exception as exc:
            say(f"Could not unload the models ({exc!r}); they stay loaded.")
            return
        if freed:
            say(
                f"Nothing to annotate for {unload_after / 60:.0f} min: stopped "
                f"{' and '.join(freed)} to give back their memory; the next chunk "
                "starts them again."
            )

    def _maybe_check_drift(remaining) -> None:
        if not drift_check or not backlog_drift.due(drift_dir):
            return
        _status("running", remaining=remaining, note="weekly drift check")
        say("Weekly drift check: annotating its videos again (nothing is written to storage).")
        try:
            drift["last"] = drift_check()
        except Exception as exc:
            say(f"Drift check failed (the backlog carries on): {exc!r}")
            return
        finally:
            _busy()
        line = backlog_drift.describe(drift["last"])
        say(f"Drift check: {line}")
        if drift["last"].get("drifted") or drift["last"].get("failed"):
            notify(f"Drift check: {line}")

    def _release(claim_id) -> None:
        """Drop a claim, best effort: a stale claim frees its ids by itself."""
        try:
            backlog.release(claim_id)
        except Exception as exc:
            say(f"Could not release claim {claim_id} ({exc!r}); its videos free up on their own.")

    def _wait_for_connection(what: str) -> bool:
        """Wait for the connection when it is down; True when it was down."""
        if network_wait.is_online():
            return False
        # No status write here: it would only time out while offline.
        say(f"Offline while {what}: waiting for the connection.")
        due = _unload_due_in()
        if due is not None:
            # A long outage is idle time too: wake when the models are due
            # to be unloaded, unload them, and wait on.
            woke = threading.Event()
            timer = threading.Timer(due, woke.set)
            timer.daemon = True
            timer.start()
            try:
                back = network_wait.wait_until_online(what, stop_event=woke)
            finally:
                timer.cancel()
            if not back:
                _maybe_unload()
        network_wait.wait_until_online(what)
        say("Connection back: carrying on.")
        return True

    remaining = len(backlog.load_backlog()["items"])
    _status("running", remaining=remaining)
    say(f"Backlog annotator on {backend}: {remaining:,} video(s) listed.")

    while True:
        if stop_requested():
            reason = "stopped by request"
            break
        if max_chunks is not None and totals["chunks"] >= max_chunks:
            reason = f"reached the {max_chunks}-chunk limit"
            break
        _maybe_check_drift(remaining)
        try:
            claimed = backlog.claim(chunk)
        except Exception as exc:
            # A backlog that cannot be read is not an empty one: nothing is
            # claimed or dropped, and the claim is tried again.
            if not (isinstance(exc, backlog.BacklogUnreadable) or network_wait.maybe_network(exc)):
                raise
            say(f"Could not claim a chunk ({exc}); trying again.")
            if not _wait_for_connection("claiming a chunk"):
                _maybe_unload()
                _status("running", remaining=remaining, note="waiting: the backlog cannot be read")
                sleep(IDLE_WAIT_S)
            continue
        if claimed is None:
            state = backlog.load_backlog()
            remaining = len(state["items"])
            if state["paused"]:
                note = "paused"
            elif state["items"]:
                # All ids in reach are claimed elsewhere or with the hosted annotator.
                note = "waiting: remaining videos are spoken for"
            elif wait_when_empty:
                note = "waiting: the backlog is empty"
            else:
                reason = "backlog empty"
                break
            _maybe_unload()
            _status("running", remaining=remaining, note=note)
            sleep(IDLE_WAIT_S)
            continue
        totals["dropped"] += len(claimed["dropped"])
        if not claimed["items"]:
            continue  # this pass only cleared ids that no longer need annotating

        claim_id, ids = claimed["claim_id"], claimed["items"]
        try:
            beat = functools.partial(_status, "running", remaining=remaining, in_progress=len(ids))
            with backlog.ClaimHeartbeat(claim_id, on_beat=beat):
                ok_ids, fail_ids = annotate(ids)
            _busy()
        except BaseException as exc:
            _release(claim_id)
            _status("stopped", remaining=remaining, note=f"stopped on an error: {exc!r}"[:300])
            raise

        if not ok_ids and not fail_ids:
            _release(claim_id)
            say(f"Chunk of {len(ids)} returned nothing readable; left in the backlog.")
            # A chunk lost to a dropped connection does not count towards stopping.
            if _wait_for_connection("annotating a chunk"):
                continue
            empty_in_a_row += 1
            if empty_in_a_row >= MAX_EMPTY_CHUNKS:
                reason = f"stopped: {MAX_EMPTY_CHUNKS} chunks in a row returned nothing"
                break
            continue
        empty_in_a_row = 0
        # Safe to repeat; a dropped connection is waited out.
        remaining = network_wait.keep_trying(
            lambda claim_id=claim_id, ok_ids=ok_ids, fail_ids=fail_ids: backlog.complete(
                claim_id, ok_ids, fail_ids
            ),
            what="recording the finished chunk",
        )
        last_chunk_at = backlog._now().isoformat()
        totals["chunks"] += 1
        totals["ok"] += len(ok_ids)
        totals["fail"] += len(fail_ids)
        _status("running", remaining=remaining)
        say(
            f"{backlog._now().astimezone():%Y-%m-%d %H:%M} chunk {totals['chunks']}: "
            f"{len(ok_ids)} annotated, {len(fail_ids)} failed; {remaining:,} left."
        )

    _status("stopped", remaining=remaining, note=reason)
    say(f"Backlog annotator finished: {reason}.")
    return {**totals, "remaining": remaining, "reason": reason}


def daily_log(folder: str):
    """A ``(line) -> None`` that prints and appends to ``<folder>/backlog_annotator_<date>.log``."""
    os.makedirs(folder, exist_ok=True)

    def _log(line: str) -> None:
        print(line, flush=True)
        name = f"backlog_annotator_{time.strftime('%Y-%m-%d')}.log"
        with open(os.path.join(folder, name), "a", encoding="utf-8") as handle:
            handle.write(f"{time.strftime('%H:%M:%S')} {line}\n")

    return _log


def notify(message: str) -> None:
    """A desktop notification on macOS (best effort; silent elsewhere)."""
    if sys.platform != "darwin":
        return
    try:
        script = f'display notification "{message[:200]}" with title "For You Data Hub"'
        subprocess.run(["osascript", "-e", script.replace("\\", "")], timeout=10, check=False)
    except Exception:
        pass


def status_text() -> str:
    """The backlog and the worker's last report, as plain lines."""
    from web_interface.services import annotation_backlog as backlog

    s = backlog.read_status()
    worker = s["worker"] or {}
    lines = [
        f"Backlog: {s['remaining']:,} video(s) left"
        + (" (PAUSED)" if s["paused"] else "")
        + f"; {s['claimed']:,} being annotated now; {s['failed']:,} failed.",
        "Lanes:   " + ", ".join(f"{lane} {n:,}" for lane, n in s["lanes"].items()),
    ]
    if not worker:
        lines.append("Worker:  has never reported.")
        return "\n".join(lines)
    done = int(worker.get("ok") or 0) + int(worker.get("fail") or 0)
    lines.append(
        f"Worker:  {'RUNNING' if s['running'] else 'NOT RUNNING'} on {worker.get('host')} "
        f"({worker.get('backend')}, version {worker.get('annotation_version')})"
    )
    lines.append(
        f"         since {str(worker.get('started_at'))[:16]} UTC: {done:,} done "
        f"({worker.get('fail', 0):,} failed, {worker.get('dropped', 0):,} no longer needed)"
    )
    speed = worker.get("seconds_per_video")
    if speed:
        days = s["remaining"] * float(speed) / 86400
        lines.append(f"         {speed} s per video; about {days:.1f} day(s) for what is left")
    lines.append(f"         last heard {str(worker.get('heartbeat_at'))[:19]} UTC")
    if worker.get("note"):
        lines.append(f"         note: {worker['note']}")
    if worker.get("drift"):
        from web_interface.services import backlog_drift

        lines.append(f"Drift:   {backlog_drift.describe(worker['drift'])}")
    return "\n".join(lines)


def _read_ids(path: str) -> list[str]:
    with open(path, encoding="utf-8") as handle:
        return [line.split(",")[0].strip() for line in handle if line.strip()]


def main(argv=None) -> int:
    import argparse

    from fyp.annotation import gemini_calls
    from fyp.annotation.backends import MACHINE_BACKEND_ENV, machine_backend_override
    from web_interface.services import annotation_backlog as backlog
    from web_interface.services import backlog_drift

    parser = argparse.ArgumentParser(description="The annotation backlog on a second machine")
    sub = parser.add_subparsers(dest="command", required=True)
    p_run = sub.add_parser("run", help="Annotate the backlog with this machine's annotator")
    p_run.add_argument("--chunk", type=int, default=DEFAULT_CHUNK, help="Videos per claim")
    p_run.add_argument("--max-chunks", type=int, default=None, help="Stop after this many chunks")
    p_run.add_argument(
        "--exit-when-empty", action="store_true", help="Stop when the backlog is empty"
    )
    p_run.add_argument(
        "--log-dir", default=None, help="Also write the run's lines to a dated file here"
    )
    p_run.add_argument(
        "--media-ahead-dir",
        default=DEFAULT_MEDIA_AHEAD_DIR,
        help="Folder each chunk's videos are fetched ahead into",
    )
    p_run.add_argument(
        "--no-media-ahead", action="store_true", help="Download each video only when it is needed"
    )
    p_run.add_argument(
        "--drift-dir",
        default=backlog_drift.default_dir(),
        help=f"Run the weekly drift check with this folder (or set {backlog_drift.DRIFT_DIR_ENV})",
    )
    p_run.add_argument(
        "--unload-after",
        type=float,
        default=IDLE_UNLOAD_MINUTES,
        metavar="MINUTES",
        help="Stop the model copies and extraction tools after this many minutes without a "
        f"chunk, to give back their memory (default {IDLE_UNLOAD_MINUTES}; 0 = never)",
    )
    sub.add_parser("status", help="Show the backlog and the worker's last report")
    p_add = sub.add_parser("add", help="Put videos in the backlog")
    source = p_add.add_mutually_exclusive_group(required=True)
    source.add_argument("--study", help="A study's videos that still need annotating")
    source.add_argument("--collection", help="A collection's videos that still need annotating")
    source.add_argument("--file", help="A text file with one video id per line")
    source.add_argument(
        "--all",
        action="store_true",
        help="Every video that may be annotated, most recently viewed first",
    )
    p_add.add_argument("--lane", choices=backlog.LANES, default=None)
    p_add.add_argument("--front", action="store_true", help="Put them at the front of the lane")
    p_remove = sub.add_parser("remove", help="Take videos out of the backlog")
    p_remove.add_argument("--file", required=True, help="A text file with one video id per line")
    p_empty = sub.add_parser("empty", help="Empty one lane, or the whole backlog")
    p_empty.add_argument("--lane", choices=backlog.LANES, default=None)
    sub.add_parser("pause", help="Workers stop taking new chunks")
    sub.add_parser("resume", help="Workers carry on")
    retry = sub.add_parser("retry-failed", help="List the failed videos again")
    retry.add_argument("--file", help="Only the failed videos in this file, one video id per line")
    p_drift = sub.add_parser(
        "drift", help="The weekly drift check: set it up, ask for a run, show runs"
    )
    p_drift.add_argument(
        "--dir",
        default=backlog_drift.default_dir(),
        help=f"The check's folder (or set {backlog_drift.DRIFT_DIR_ENV})",
    )
    action = p_drift.add_mutually_exclusive_group()
    action.add_argument(
        "--init", metavar="IDS_FILE", help="Use these videos; the next run is the baseline"
    )
    action.add_argument("--now", action="store_true", help="Run at the next chunk boundary")
    sub.add_parser(
        "collect", help="Collect the stills and soundtrack the cloud sent, until none are waiting"
    )
    args = parser.parse_args(argv)

    if args.command == "status":
        print(status_text())
    elif args.command == "add":
        if args.all:
            out = backlog.add(
                backlog.all_eligible_by_recent_viewing(), lane=args.lane or "rest", front=args.front
            )
            print(f"Added {out['added']:,} video(s). Lanes: {out['lanes']}")
        else:
            out = backlog.add_from(
                study=args.study,
                collection=args.collection,
                item_ids=_read_ids(args.file) if args.file else None,
                lane=args.lane or "urgent",
                front=args.front,
            )
            print(
                f"{out['source']}: {out['candidates']:,} video(s), {out['eligible']:,} may be "
                f"annotated, {out['added']:,} added. Lanes: {out['lanes']}"
            )
    elif args.command == "remove":
        print(f"{backlog.remove(_read_ids(args.file)):,} video(s) left in the backlog.")
    elif args.command == "empty":
        backlog.empty(args.lane)
        print(f"Emptied {args.lane or 'every lane'}.")
    elif args.command in ("pause", "resume"):
        backlog.set_paused(args.command == "pause")
        print("Paused." if args.command == "pause" else "Resumed.")
    elif args.command == "drift":
        if not args.dir:
            print(f"Give the check's folder with --dir or {backlog_drift.DRIFT_DIR_ENV}.")
            return 2
        if args.init:
            n = backlog_drift.init(args.dir, _read_ids(args.init))
            print(f"Drift check set up with {n} video(s); the next run makes the baseline.")
        elif args.now:
            backlog_drift.request(args.dir)
            print(
                "Drift check asked for; the running annotator does it at its next chunk boundary."
            )
        else:
            runs = backlog_drift.summaries(args.dir)
            print(
                f"{len(backlog_drift.drift_ids(args.dir))} video(s) in the check; {len(runs)} run(s)."
            )
            for summary in runs:
                print("  " + backlog_drift.describe(summary))
            due_at = backlog_drift.next_due(args.dir)
            if due_at:
                print(f"Next run due {due_at.astimezone():%Y-%m-%d %H:%M}.")
    elif args.command == "collect":
        from fyp.annotation.extraction.runner import extraction_cf

        cf = extraction_cf()
        if not (cf.get("collect_sent") and str(cf.get("raw_folder") or "").strip()):
            print("This machine does not collect: set [extraction] collect_sent and raw_folder.")
            return 2
        out = collect_until_empty()
        print(f"Collected {out['moved']:,} file(s), {out['failed']:,} failed.")
    elif args.command == "retry-failed":
        only = _read_ids(args.file) if args.file else None
        print(f"{backlog.retry_failed(item_ids=only):,} failed video(s) listed again.")
    else:
        if machine_backend_override() is None:
            print(
                f"{MACHINE_BACKEND_ENV} is not set (or names no known annotator). This tool runs "
                f"a machine's own annotator, never the shared one. Example: "
                f"{MACHINE_BACKEND_ENV}=qwen_local"
            )
            return 2
        # Tag this machine's result files unless the operator chose a tag.
        os.environ.setdefault(gemini_calls.MACHINE_TAG_ENV, socket.gethostname().split(".")[0])

        stop = {"asked": False}

        def _ask_stop(signum, frame):
            if stop["asked"]:
                raise KeyboardInterrupt
            stop["asked"] = True
            print(
                "Stop requested: finishing the chunk in progress (again to stop now).", flush=True
            )

        signal.signal(signal.SIGINT, _ask_stop)
        signal.signal(signal.SIGTERM, _ask_stop)
        log = daily_log(args.log_dir) if args.log_dir else None
        start_collecting(lambda: stop["asked"], log=log)
        try:
            out = run(
                chunk=args.chunk,
                max_chunks=args.max_chunks,
                stop_requested=lambda: stop["asked"],
                wait_when_empty=not args.exit_when_empty,
                log=log,
                media_ahead_dir=None if args.no_media_ahead else args.media_ahead_dir,
                drift_dir=args.drift_dir,
                unload_after=args.unload_after * 60 if args.unload_after > 0 else None,
            )
        except BaseException as exc:
            notify(f"Backlog annotation stopped on an error: {exc!r}")
            raise
        if out["reason"] not in ("stopped by request", "backlog empty") and not (
            args.max_chunks and out["reason"].startswith("reached")
        ):
            notify(f"Backlog annotation stopped: {out['reason']}")
    return 0


if __name__ == "__main__":
    code = main()
    # os._exit skips the usual flush, so output going to a pipe or a file
    # (``status | less``, a log) would be lost without these.
    sys.stdout.flush()
    sys.stderr.flush()
    # A stuck worker thread must not keep the process alive (as in run_queue_annotator).
    os._exit(code)
