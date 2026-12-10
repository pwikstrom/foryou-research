"""Extraction job: the extracted fields of videos already annotated, made in the cloud.

The annotation pass makes the contract's extracted fields (stills, soundtrack,
picture and sound vectors) only where it holds the video file: on the Mac and
on local installs. Videos annotated in Gemini's batch service, and every video
annotated before the fields existed, get them from this job instead. It runs as
a Cloud Run job beside the videos (image: ``Dockerfile.extraction``), so
reading them costs no download charge.

Each task of the job takes its own share of the annotated videos that still
need any extracted field (split by a checksum of the id, so the shares never
overlap), fetches each video from the bucket, makes the fields with the Hub's
tools (:mod:`fyp.annotation.extraction`) and stores the rows every ``--chunk``
videos. The stills and soundtrack are sent to the machine that keeps them
(``[extraction] send_raw``; that machine collects them, see
``store.collect_sent``). A task that stops loses at most the chunk in
progress: a video that has its fields is never listed again, so running the
job again carries on where it stopped.

    python -m web_interface.workers.extraction_job run [--limit N] [--ids-file F]
    python -m web_interface.workers.extraction_job count

Not a registered Hub worker (hence no ``run_`` prefix): it is started as a
Cloud Run job (DEVELOPING.md, "Extraction job"), never from the web UI or
Cloud Tasks.
"""

import json
import os
import signal
import sys
import time
import zlib

# Videos per rows file. A task that stops loses at most this many videos' work.
DEFAULT_CHUNK = 500
TASK_INDEX_ENV = "CLOUD_RUN_TASK_INDEX"
TASK_COUNT_ENV = "CLOUD_RUN_TASK_COUNT"


def share(item_ids, index: int, count: int) -> list[str]:
    """The ids that belong to task ``index`` of ``count``, in the order given.

    Split by a checksum of the id, so every task computes the same split
    without talking to the others, and a video keeps its task between runs.
    """
    if count <= 1:
        return [str(i) for i in item_ids]
    return [str(i) for i in item_ids if zlib.crc32(str(i).encode("utf-8")) % count == index]


def work_list(item_ids=None) -> list[str]:
    """The annotated videos that still need any extracted field, in a fixed order.

    Largest id first, which for TikTok is the newest video.

    Args:
        item_ids: Look only at these (``None`` = every successfully annotated
            video).
    """
    from fyp.analysis.embeddings import annotated_ok_item_ids
    from fyp.annotation.extraction import spec, store

    fields = spec.extracted_fields()
    if not fields:
        return []
    ids = [str(i) for i in (annotated_ok_item_ids() if item_ids is None else item_ids)]
    needed = store.needs(ids, fields)
    return sorted(needed, reverse=True)


def run(
    item_ids: list[str],
    chunk: int = DEFAULT_CHUNK,
    stop_requested=None,
    log=None,
    fetch=None,
    platforms=None,
) -> dict:
    """Make the extracted fields of these videos, storing rows every ``chunk``.

    Args:
        item_ids: This task's videos.
        chunk: Videos per rows file.
        stop_requested: ``() -> bool``; checked between videos.
        log: ``(dict) -> None`` for progress lines (default: one JSON line).
        fetch: ``(item_id, platform) -> (path, cleanup)`` (injected in tests;
            default ``media_ahead.fetch``, a download from the bucket). A video
            it raises ``media_ahead.MediaUnavailable`` for is skipped, with no
            row, so the next run takes it up.
        platforms: ``(ids) -> {item_id: platform}`` (injected in tests).

    Returns:
        ``{"videos", "fields_made", "fields_failed", "files", "reason"}``.
    """
    from fyp.annotation.backends import media_ahead
    from fyp.annotation.extraction.annotation_pass import BatchExtraction

    stop_requested = stop_requested or (lambda: False)
    say = log or (lambda line: print(json.dumps(line), flush=True))
    if fetch is None:
        fetch = media_ahead.fetch
    if platforms is None:
        from fyp.annotation.machine_annotation import platform_map_for

        platforms = platform_map_for

    totals = {"videos": 0, "fields_made": 0, "fields_failed": 0, "files": 0, "reason": "done"}
    started = time.time()
    for at in range(0, len(item_ids), max(1, chunk)):
        if stop_requested():
            totals["reason"] = "stopped by request"
            break
        part = item_ids[at : at + chunk]
        batch = BatchExtraction.plan(part, workers=1)
        if batch is None:
            # Nothing needed (another run made them meanwhile), or the tools
            # cannot run here, which BatchExtraction.plan has logged.
            continue
        by_id = platforms(part)
        for item_id in part:
            if stop_requested():
                totals["reason"] = "stopped by request"
                break
            if not batch.fields_for(item_id):
                continue
            platform = by_id.get(item_id)
            try:
                path, cleanup = fetch(item_id, platform)
            except media_ahead.MediaUnavailable as exc:
                # Not a failure: no row, so the video is taken up again later.
                say({"event": "unavailable", "item_id": item_id, "error": str(exc)[:300]})
                continue
            try:
                batch.submit(item_id, platform, path).result()
            finally:
                if cleanup is not None:
                    cleanup()
        summary = batch.finish()
        totals["videos"] += summary["videos"]
        totals["fields_made"] += summary["fields_made"]
        totals["fields_failed"] += summary["fields_failed"]
        totals["files"] += 1 if summary["file"] else 0
        say(
            {
                "event": "chunk",
                **summary,
                "done": min(at + len(part), len(item_ids)),
                "of": len(item_ids),
                "seconds": round(time.time() - started, 1),
            }
        )
    return totals


def _read_ids(path: str) -> list[str]:
    with open(path) as handle:
        return [line.strip() for line in handle if line.strip()]


def main(argv=None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Extracted fields for annotated videos")
    sub = parser.add_subparsers(dest="command", required=True)
    p_run = sub.add_parser("run", help="Make the fields of this task's share of the videos")
    p_run.add_argument("--chunk", type=int, default=DEFAULT_CHUNK, help="Videos per rows file")
    p_run.add_argument("--limit", type=int, default=None, help="At most this many videos")
    p_run.add_argument("--ids-file", default=None, help="Only these videos, one id per line")
    p_count = sub.add_parser("count", help="How many annotated videos still need fields")
    p_count.add_argument("--ids-file", default=None, help="Only these videos, one id per line")
    args = parser.parse_args(argv)

    from fyp.annotation.extraction import annotation_pass, runner

    ids = _read_ids(args.ids_file) if args.ids_file else None
    if args.command == "count":
        print(json.dumps({"event": "count", "need": len(work_list(ids))}), flush=True)
        return 0

    if not annotation_pass.enabled():
        print("[extraction] enabled is off in this machine's config: nothing to do.", flush=True)
        return 2
    index = int(os.environ.get(TASK_INDEX_ENV, "0"))
    count = int(os.environ.get(TASK_COUNT_ENV, "1"))
    # The tools must run here; a task that cannot fails, so the job shows it.
    engine = runner.get_engine()
    engine.ensure_started()
    mine = share(work_list(ids), index, count)
    if args.limit is not None:
        mine = mine[: args.limit]
    print(
        json.dumps(
            {
                "event": "start",
                "task": index,
                "tasks": count,
                "videos": len(mine),
                "libraries": (engine.hello or {}).get("libraries", {}),
            }
        ),
        flush=True,
    )

    stop = {"asked": False}

    def _ask_stop(signum, frame):
        stop["asked"] = True

    signal.signal(signal.SIGTERM, _ask_stop)
    signal.signal(signal.SIGINT, _ask_stop)
    out = run(mine, chunk=args.chunk, stop_requested=lambda: stop["asked"])
    print(json.dumps({"event": "end", "task": index, **out}), flush=True)
    return 0


if __name__ == "__main__":
    code = main()
    sys.stdout.flush()
    sys.stderr.flush()
    # A stuck worker thread must not keep the task alive.
    os._exit(code)
