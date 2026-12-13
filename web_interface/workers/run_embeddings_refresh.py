"""Embeddings refresh: embed not-yet-embedded annotated videos.

On Cloud Run this runs as a single-batch Cloud Task that self-chains to the
next batch until the embedding backlog is exhausted, the user's max_batches
limit is reached, or the user cancels. Each batch writes one new shard to the
``recoded`` store (see :mod:`fyp.embeddings`).

Locally it loops over batches in a single subprocess until the backlog is
empty.
"""

import os
import time
import uuid

from web_interface.tasks import worker_registry
from web_interface.tasks.task_status import TaskStatusReporter

# Items embedded per Cloud Task invocation. ~112 videos/s with 8 workers, so
# 20k ≈ 3 min of embedding plus shard I/O — comfortably inside the 3600s
# Cloud Tasks timeout.
DEFAULT_BATCH_SIZE = 20000

# Single-flight lease: one shared CAS-guarded file names the live run and the
# links it has executed. Guards the three dispatch paths that bypass
# process_manager's busy check (Cloud Tasks redelivery of a live task, the
# consolidate pipeline's raw dispatch, and self-chaining) — without it two
# concurrent runs can embed the same backlog slice and write twin shards.
_LEASE_FILE = "embeddings_run_lease.json"
_LEASE_LOCATION = "cache"
# A crashed run's lease stops blocking after this long — matches the Cloud
# Tasks task timeout, past which the original execution cannot still be alive.
_LEASE_STALE_S = 3600


def _claim_link(run_id: str, chunk: int) -> bool:
    """Atomically claim the right to execute link ``chunk`` of ``run_id``.

    Link 0 of a new run claims the whole run: it loses when a live lease names
    another run (a live chain — however it was dispatched). Every other claim
    loses when the lease moved to another run, when this run already finished,
    or when the chunk was already executed (a Cloud Tasks redelivery of a link
    whose first attempt is still running or already done — the duplicate-shard
    failure mode, and on 2026-12-12 the run that advanced while its chain still
    had 12 batches to go).

    A released lease keeps its run id and executed chunks, so a redelivery that
    arrives after the run finished is still recognised as one; it stops
    blocking other runs the moment it is released.

    Args:
        run_id: This execution's run id.
        chunk: The link index it wants to execute.

    Returns:
        True when this execution won the claim.
    """
    import fyp.core.data_io as data_io

    claimed = {"won": False}

    def _mutate(lease):
        lease = lease if isinstance(lease, dict) else {}
        owner = lease.get("run_id")
        live = (
            owner is not None
            and not lease.get("released")
            and time.time() - float(lease.get("updated_at") or 0) <= _LEASE_STALE_S
        )
        if owner != run_id:
            if chunk != 0 or live:
                return lease
            lease = {"run_id": run_id, "executed": {}}
        elif lease.get("released"):
            return lease
        executed = lease.setdefault("executed", {})
        if str(chunk) in executed:
            return lease
        executed[str(chunk)] = True
        lease["updated_at"] = time.time()
        claimed["won"] = True
        return lease

    data_io.update_json(
        storage_location=_LEASE_LOCATION, filename=_LEASE_FILE, mutate=_mutate, default=None
    )
    return claimed["won"]


def _release_lease(run_id: str) -> None:
    """Mark the lease released if this run still owns it (best-effort).

    The record stays (see :func:`_claim_link`); only the block on other runs
    lifts. A run that dies without releasing goes stale after
    ``_LEASE_STALE_S`` and stops blocking on its own.
    """
    import fyp.core.data_io as data_io

    def _mutate(lease):
        if isinstance(lease, dict) and lease.get("run_id") == run_id:
            return {**lease, "released": True, "updated_at": time.time()}
        return lease

    try:
        data_io.update_json(
            storage_location=_LEASE_LOCATION, filename=_LEASE_FILE, mutate=_mutate, default=None
        )
    except Exception:
        pass


def claim_delivery(task_args: dict, delivery_id: str | None = None) -> bool:
    """Decide whether this delivery of a link may run (the single-run guard).

    Called before the link touches anything: by the Cloud Tasks runtime before
    it writes the status file (``WorkerSpec.claim``), and by the local chain
    loop before each link. A refused delivery must leave no trace — the live
    chain owns the status file, the stats row and the refresh run.

    Link 0 gets its run id here when the dispatcher sent none. On Cloud Run it
    is derived from the Cloud Task's name, which a redelivery repeats, so a
    redelivered first link is recognised as the same run; a fresh uuid would
    make it look like a new run, and once the original released the lease it
    would run (and advance the refresh run) a second time.

    Args:
        task_args: The link's arguments; ``run_id`` is set in place when absent.
        delivery_id: The Cloud Task's name (``X-CloudTasks-TaskName``), or
            None outside Cloud Tasks.

    Returns:
        True when this delivery won the claim and should run.
    """
    if not task_args.get("run_id"):
        task_args["run_id"] = f"task-{delivery_id}" if delivery_id else uuid.uuid4().hex
    return _claim_link(str(task_args["run_id"]), int(task_args.get("chunk_index", 0)))


def _report_skipped(reporter: TaskStatusReporter, embedded_so_far: int) -> None:
    """Close a local run whose link lost the claim to another live run.

    Local mode only: the subprocess has its own status, so nothing live is
    overwritten. On Cloud Run a refused delivery never reaches the reporter.
    """
    reporter.log(
        "Another embeddings refresh is already live (or this link already "
        "ran) — skipping this run to avoid duplicate shards."
    )
    reporter.update_progress(100, "Skipped — refresh already running")
    # An explicit zero: a skipped link wrote nothing, so a pipeline built on
    # this step must not rebuild the map off it. Absent signals mean "unknown"
    # downstream and would (correctly) refresh everything.
    reporter.emit_data({"embeddings_embedded_run": embedded_so_far, "embeddings_skipped": True})


def run_locally(reporter: TaskStatusReporter, task_args: dict) -> int:
    """Run the whole chain in this process, claiming each link first.

    Args:
        reporter: The local status reporter.
        task_args: The first link's arguments.

    Returns:
        The number of links that ran.
    """
    from web_interface.tasks.worker_runner import chain_locally

    def _claim(link_args: dict) -> bool:
        if claim_delivery(link_args):
            return True
        _report_skipped(reporter, int(link_args.get("embedded_so_far", 0)))
        return False

    return chain_locally(run_embeddings_refresh, reporter, task_args, claim=_claim)


def run_embeddings_refresh(
    reporter: TaskStatusReporter, task_args: dict | None = None
) -> dict | None:
    """Embed one batch of pending videos and optionally chain to the next.

    Args:
        reporter: Status reporter (GCS or local).
        task_args: Optional ``batch_size``, ``max_batches``, ``chunk_index``,
            ``initial_total``. Chain-internal: ``run_id`` (the single-flight
            lease owner, set by :func:`claim_delivery`) and ``embedded_so_far``
            (the running total this chain has written, carried across links so
            the refresh pipeline can ask "did this step produce anything?" —
            the last link is the only one the pipeline sees).

    Returns:
        Dict with ``chain=True`` and ``next_task_args`` if more batches remain,
        else ``None``.

    The caller has already won this link's claim (:func:`claim_delivery`):
    the Cloud Tasks runtime through ``WorkerSpec.claim``, local mode through
    :func:`run_locally`.
    """
    from fyp.analysis.embeddings import active_embedding_backend, embed_pending

    task_args = task_args or {}
    batch_size = int(task_args.get("batch_size") or DEFAULT_BATCH_SIZE)
    max_batches = task_args.get("max_batches")
    if max_batches is not None:
        max_batches = int(max_batches)
    chunk_index = int(task_args.get("chunk_index", 0))
    initial_total = int(task_args.get("initial_total", 0))
    embedded_so_far = int(task_args.get("embedded_so_far", 0))
    run_id = str(task_args.get("run_id") or uuid.uuid4().hex)

    backend = active_embedding_backend()
    reporter.log(
        f"Embeddings refresh batch {chunk_index + 1} "
        f"(backend={backend.name}, {backend.model_id()}@{backend.dim()})..."
    )

    result = embed_pending(batch_size=batch_size, reporter=reporter)
    embedded = result["embedded"]
    remaining = result["remaining"]
    total = result["total"]

    # Keep the dense random-access sidecar (and the fingerprint-stamped corpus
    # mean) current — O(new shards), so this is one part per batch. A derived
    # cache must never fail the embedding run itself. The sidecar kept current
    # is the one of the text this batch was built from, so that while a store
    # is being rebuilt from a new text its sidecar is ready the moment readers
    # switch over.
    try:
        from fyp.analysis import embedding_store

        embedding_store.ensure_dense_store(
            backend.model_id(), reporter=reporter, doc_variant=result.get("doc_variant")
        )
    except Exception as exc:
        reporter.log(f"Dense-store compaction failed (non-fatal): {exc}")

    # Captured on the first chain so progress framing stays stable as the
    # backlog shrinks across chains.
    already = total - remaining - embedded
    if initial_total <= 0:
        initial_total = total
    done = max(0, total - remaining)
    pct = int(done / total * 100) if total else 100
    reporter.update_progress(pct, f"Embedded {done:,}/{total:,} videos")
    embedded_so_far += embedded
    reporter.emit_data(
        {
            "embeddings_total": done,
            "embeddings_remaining": remaining,
            "embeddings_embedded_run": embedded_so_far,
            "embeddings_skipped": False,
        }
    )
    reporter.log(
        f"Batch {chunk_index + 1} complete: +{embedded:,} embedded, "
        f"{remaining:,} remaining of {total:,}."
    )

    if remaining <= 0:
        reporter.log("Embedding backlog exhausted.")
        _release_lease(run_id)
        return None

    if embedded == 0 and not result.get("folded"):
        # Nothing was written (e.g. the whole batch failed); stop rather than
        # spin a chain that re-attempts the same failing head slice forever.
        reporter.log("No new embeddings written this batch; stopping chain.")
        _release_lease(run_id)
        return None

    if reporter.check_cancelled():
        reporter.log("Cancellation requested. Stopping after this batch.")
        _release_lease(run_id)
        return None

    next_chunk = chunk_index + 1
    if max_batches is not None and next_chunk >= max_batches:
        reporter.log(f"Reached max_batches limit ({max_batches}).")
        _release_lease(run_id)
        return None

    next_task_args = {
        "batch_size": batch_size,
        "max_batches": max_batches,
        "chunk_index": next_chunk,
        "initial_total": initial_total,
        "run_id": run_id,
        "embedded_so_far": embedded_so_far,
    }
    reporter.log(f"Chaining to next batch (chunk_index={next_chunk})...")
    return {
        "chain": True,
        "next_task_args": next_task_args,
        "dispatch_deadline_seconds": worker_registry.deadline_for("embeddings_refresh"),
    }


if __name__ == "__main__":
    import argparse

    from web_interface.tasks.task_status import LocalStatusReporter

    parser = argparse.ArgumentParser(description="Embed pending annotated videos")
    parser.add_argument(
        "--batch-size", type=int, default=DEFAULT_BATCH_SIZE, help="Videos embedded per batch"
    )
    parser.add_argument(
        "--max-batches",
        type=int,
        default=None,
        help="Max batches to run (default: until backlog empty)",
    )
    args = parser.parse_args()

    reporter = LocalStatusReporter("embeddings_refresh")
    task_args = {"batch_size": args.batch_size, "max_batches": args.max_batches}
    try:
        run_locally(reporter, task_args)
        reporter.complete()
        print("Embeddings refresh completed.")
        os._exit(0)
    except Exception as e:
        reporter.fail(str(e))
        print(f"Embeddings refresh failed: {e}")
        import traceback

        traceback.print_exc()
        os._exit(1)
