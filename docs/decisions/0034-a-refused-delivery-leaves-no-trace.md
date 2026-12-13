# 0034. A refused delivery leaves no trace

Date: 2026-12-13

## Context

Cloud Tasks sometimes loses track of an attempt that is still running: the
attempt ends with status `UNKNOWN` after a dropped connection (98 s and 62 s
into two links on 2026-12-12, far inside their 1800 s deadline), and the queue
delivers the same task again after its 60 s backoff while the first attempt
keeps working.

One of those was a link in the middle of a refresh run's embeddings chain. The
single-run lease of [decision 0009](0009-embeddings-single-flight-lease.md)
refused the second delivery, as designed. But the refusal happened inside the
worker, after the task runner had already reopened the task's status file, and
the worker returned as if it had finished. The task runner then did what it
does for a finished step: it marked the shared status file completed (clearing
any cancel request and closing the live run's log), wrote a stats row, and
advanced the refresh run. The run went on to rebuild the semantic map, study
definitions and the leaves while the real chain still had 12 batches to embed,
and the real chain's last link advanced the run a second time. No data was
damaged only because those steps read the vectors that were already stored.

The other was a timelines link. Timelines has no guard, so the second delivery
ran its batch again and chained on: two copies of the rest of the chain ran in
parallel to the end. Its batches rewrite their outputs, so this cost compute
and nothing else.

The lease had a second gap. Link 0 minted a random run id, so a redelivered
first link looked like a new run, and the lease was blanked on release. A
one-batch run (the usual shape after a nightly consolidation) that finished
before its redelivery arrived would therefore run again and advance its
refresh run twice.

## Decision

- **The guard runs before the task runner writes anything.** A worker can
  declare a delivery guard (`WorkerSpec.claim`, a function
  `claim(task_args, delivery_id) -> bool` in the worker module). The task
  runner asks it first; a refused delivery is acknowledged (HTTP 200, so the
  queue stops) without touching the status file, the stats row, the run log
  or the refresh run. A guard that cannot decide fails the step through the
  ordinary failure path; it never lets the link run unguarded.
- **A redelivery is recognised by the task's name.** The route passes Cloud
  Tasks' `X-CloudTasks-TaskName`, which every attempt of one task repeats, and
  the embeddings guard derives link 0's run id from it.
- **A released lease keeps its record.** Release marks the lease released
  instead of blanking it: other runs may claim it at once, but the released
  run's own links stay claimed, so a late redelivery is still refused.
- `embeddings_refresh` is the only worker with a guard. Locally the chain loop
  asks the same guard before each link (`chain_locally(claim=...)`); there a
  refusal is still reported as a skipped run with an explicit zero, since the
  local process has a status of its own.

This supersedes the part of decision 0009 that put the claim inside the
worker and blanked the lease on release.

## Consequences

- A refused first link of a run that collides with a different live
  embeddings chain no longer reports "nothing new". The refresh run waits, and
  if nothing else advances it the abandoned-run sweep ends it as partial,
  which keeps "Refresh All Affected" on offer. Before, it pruned the map with
  the claim that no new embeddings were written while the other chain was
  writing them.
- Timelines and the other refresh steps are still delivered twice when a
  connection drops. They are retry-safe, so a guard of the embeddings kind
  (refuse a chunk once it has started) would also refuse the queue's
  legitimate retry after a real failure; a guard for them needs a claim that
  a failure releases.
- Enforced by `tests/unit/test_duplicate_delivery_refused.py` (a refused link
  leaves the run record, stats, status file and lease unchanged; a redelivered
  first link is refused after its run finished; every declared guard
  resolves) and `tests/unit/test_embeddings_chain_guard.py`.
