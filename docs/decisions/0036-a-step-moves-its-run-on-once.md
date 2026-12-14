# 0036. A step moves its run on once

Date: 2026-12-14

## Context

Cloud Tasks can deliver one step of a refresh run twice: an attempt whose
connection drops is logged `UNKNOWN` and delivered again after the queue's
60 s backoff while the first attempt keeps running (two cases on 2026-12-12,
see [decision 0034](0034-a-refused-delivery-leaves-no-trace.md)). Decision
0034 stopped this for the embeddings refresh, whose guard refuses the second
copy. The other refresh steps have no guard, so both copies run and both
report to the run when they finish.

For the last steps of a run (timelines, sessions, group stats, PCA) that only
costs compute: they rewrite their own outputs, and the fan-out barrier that
closes the run reads every leaf's status file and is safe to run again. For a
middle step it changes the run. Replaying a run in which the semantic map
finished twice showed that the second report moved the run on while the
study definitions were still being rebuilt: group stats and PCA were pruned
as "study definitions did not run", so their caches stayed stale with the
chart calling it a deliberate skip, and timelines and sessions started before
the study definitions were ready.

A guard of the embeddings kind for these steps would need care: they are
retry-safe, and a guard that refuses a chunk once it has started would also
refuse the queue's retry after a real failure. Drops are rare (two in the 20
days the queue's logs reach back, both on 2026-12-12), so the duplicated work
is acceptable; what is not is the second report.

## Decision

- **The first report wins.** When a step that is not a fan-out leaf finishes
  inside a run, the task runner records it on the step's entry in the run
  record (`reported_ts`, `refresh_pipeline.claim_step_report`) before moving
  the run on. A later report of the same step to the same run, whatever its
  outcome, is logged and ignored: it neither advances, prunes, fails nor
  finishes the run.
- **Leaves are not deduplicated.** Their reports run the barrier, which is
  safe to repeat, and a duplicate leaf finishing last may be the only event
  left to close the run.
- **The check fails open.** If the run record cannot be read or written, the
  run moves on as before: a lost advance stalls a run, while a repeated one is
  the rare case this guards.
- Not a compare-and-swap: the run record is written by a reload, mutate and
  save. Two copies of one step finish a queue backoff apart, a minute or more,
  which the reload covers.

This replaces the conclusion of decision 0034 that the retry-safe steps need
a delivery guard of their own.

## Consequences

- A duplicate delivery of any refresh step still runs twice, which costs
  compute and nothing else.
- A retry-safe step that fails ends its run on the first failure, as before;
  the queue's retry of it, if it succeeds, no longer reopens the run's summary
  as a clean finish, since the step has already reported.
- Enforced by `tests/unit/test_refresh_pipeline_advance.py` (a step delivered
  twice moves the run on once; a failing second copy does not stop the run;
  a leaf reporting twice still closes the fan-out; an unreadable record still
  moves the run on).
