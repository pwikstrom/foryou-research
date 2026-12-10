# 0032. A dropped connection is never an answer

Date: 2026-12-10

## Context

The second machine (a Mac Studio on Wi-Fi) annotates the backlog against the
bucket. On 2026-12-10 its connection dropped six times, for 30 to 33 minutes
each. An audit of everything the Mac runs found that the idle service and the
collector of sent files rode the drops out, but that annotating would not
have:

- A media lookup that could not reach the bucket returned "not found", and
  the answer was cached. The video got a `DNF - media not found` row, was
  recorded as failed, and its extracted fields counted as made ("media not
  found"). Only `retry-failed` brought it back. A video whose worker waited
  on the network past its deadline was marked failed too. On 2026-11-30 four
  chunks lost 44 videos (42 timed out, 2 "not found"), against 0 to 3 per
  chunk at every other hour; no network log covers that day, so the outage is
  inferred. The two "not found" videos are still marked failed although both
  are in the bucket.
- A chunk whose raw results could not be saved crashed the run and lost up to
  200 videos of work.
- A claim that could not read enrichment status read it as "nothing is
  eligible" and removed up to 4,000 ids from the backlog.
- Extracted-field rows that could not be stored were logged and lost.
- The local scraper's outage gate gave up after 30 minutes and stopped the
  drain for good, shorter than these drops.
- A model copy restarted offline asked Hugging Face for the newest model files
  and stalled until its start time ran out.

The rule since then: everything that runs on the Hub's machines waits out a
drop and carries on by itself when the connection returns.

## Decision

- **"Could not ask" is not "no".** `fyp/core/network_wait.py` probes the
  bucket's host (and the configured probe host) and tells the two apart. A
  lookup that could not reach the bucket raises (`MediaLookupError`,
  `MediaUnavailable`, `BacklogUnreadable`, or a strict listing) and is never
  cached; only an answer is.
- **Wait, then try again.** Fetching a video, saving the raw and refined
  results, storing extracted fields, reading what a chunk still needs and
  recording a finished chunk go through `network_wait.keep_trying`: offline,
  it waits for the connection without a limit on a local machine (two minutes
  on Cloud Run); online, it tries three more times and then lets the error
  stand, so a fault that is not the network still surfaces.
- **The wait is not the video's time.** Time spent waiting for the connection
  is left out of each video's deadline and the batch deadline
  (`network_wait.offline_seconds`). The annotation pass fetches every video a
  local model reads, so the wait happens where the deadlines can see it; a
  model copy never waits (its own time limit would run) and reports the video
  unavailable instead.
- **An unfetched video has not failed.** A video that still cannot be fetched
  gets no row, coded or extracted, and stays in the backlog for a later pass.
  A video whose worker ran into its deadline while the connection was down is
  treated the same way. A video that is not in the bucket still fails.
- **A claim that cannot read drops nothing.** It raises, and the run waits for
  the connection (or two minutes) and claims again. A chunk that came back
  empty while offline does not count towards the three-empty-chunks stop.
- **Extracted fields go to disk first.** A rows file is written to the
  machine's disk (`pending_rows`, beside its raw folder) and then stored; it
  leaves the disk once stored. A file that could not be stored is stored at
  the start of the next batch. Videos that needed only their extracted fields
  count as done only once their rows are stored.
- **The local scraper waits as long as the outage lasts** (decision 0027,
  amended), and every local batch holds before its bucket writes while
  offline, not only one that saw an outage.
- **Model copies load offline** when their models are already on this disk
  (`HF_HUB_OFFLINE` in the copy's environment).

## Consequences

- No outage, however long, marks a video failed, removes it from the backlog,
  charges a strike, raises an alert or stops the annotation run.
- A run offline for hours holds a chunk open that long; its claim goes stale
  after 15 minutes and is renewed when the connection returns.
- The two pilot videos marked failed on 2026-11-30 (7426691317725449489 and
  7427185414705777962) need one `retry-failed --file`.
- The weekly drift check and the collector of sent files are unchanged:
  a drift run that meets an outage still reads as failed, and the collector
  still counts the files it could not move during a drop.
- Tested with a faked outage in `tests/unit/test_network_outages.py`.
