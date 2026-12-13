# 0035. Memory does not grow with the corpus

Date: 2026-12-13

## Context

Some batch steps of the Hub held every video's vector in memory at once. The
cloud task runner that runs them has 32 GiB. Measured on 13 December 2026 at
813,707 videos, the map's reduction held about three copies of all vectors
(15.7 GB with text vectors of 1,536 numbers, about 28 GB with the joined text,
picture and sound vectors of 2,816 numbers, decision 0033), and reading every
joined vector at once peaked at 20.4 GB. The sessions' cached copy of the
vector store kept every row ever made, including rows a newer vector had
replaced: 5.7 GB for the joined vectors, growing with each remake. All of this
grows with the number of videos, and the annotated corpus will keep growing.

## Decision

- **The map learns its reduction from a sample and goes through all videos in
  batches.** The PCA(50) is learned from a fixed sample of 200,000 videos
  chosen by a hash of the video id, so the same video is always in or out and
  the same corpus always gives the same sample. The map then reads the dense
  store in batches twice: the first pass sums the length-1 vectors and gathers
  the sample, the second reduces every video to its 50 numbers and scores its
  typicality. Only the 50 numbers a video are kept. Centring uses the exact
  corpus mean from the dense store's running total, and typicality is exact;
  only the PCA directions come from the sample. Clustering is unchanged.
- **No batch step reads the whole store.** The map reads the dense store in
  batches; the sessions already read it per batch of videos; the unused
  whole-store loader of the sessions is removed. The dense store unpacks a
  shard in slices of 16,384 rows, so a joined-vector shard of 100,000 rows is
  not copied whole on the way in.
- **The sessions' vector cache holds current rows only.** A cached part is
  each part's current rows, fetched by range in slices, never the rows a newer
  vector replaced.
- **A mix store keeps one row per video.** Once every video has a current mix
  row, `embedding_mix.retire_superseded()` takes the older rows out. A shard
  holding current and superseded rows first has its current rows copied,
  unchanged, into a fresh shard that is read back and checked. A shard is
  deleted only when every row in it is held, as new or newer, by the shards
  that stay; the check is made against what is left before each deletion, so
  two shards holding the same rows never both go. A dropped connection half
  way leaves both rows, never neither, and the next call finishes. Text
  stores keep their older rows, because those cost money to make again; mix
  rows are made from stored vectors and can always be made again.
- **The dense store drops a retired shard's part without a rebuild.** Before
  this decision a vanished shard meant a full rebuild with a loud warning.
  Now a vanished shard whose rows are all superseded in the new index leaves
  the manifest, its part is listed under `retired_parts` and its file is
  deleted six hours later, so a reader still holding the older index can
  finish. A vanished shard that still held a video's current row is not a
  retirement: the dense store undoes the call's new parts and rebuilds, as
  before. A new part never takes a retired part's file name.
- **A test keeps it so.** `tests/unit/test_memory_scaling.py` runs the map's
  reduction and a sessions batch on a synthetic dense store at 15,000 and
  45,000 videos and fails when the peak grows by more than the 51 numbers a
  video the map keeps (its 50 numbers and typicality) plus 100 bytes a video
  for its id and index row.

## Consequences

- The map's peak memory grows with the corpus only by its 50 numbers a video
  (about 2 GB at 10 million videos) plus the sample, which is fixed. The
  measured comparison of the full and the sample reduction on production's
  vectors is in the results note of the local-models paper folder
  (`memory-scaling-results-2026-12-13.md`).
- The map's micro-niches can move slightly when the sample is redrawn as the
  corpus grows, as the full reduction moved when videos were added.
- A mix remake now ends with the older shards deleted. The sessions planner
  sees a missing shard and rebuilds in full, which a remake needs anyway
  because every vector changed; copying the current rows out of a partly
  superseded shard (a remake of some videos only) also leads to a full
  sessions rebuild, which is correct but does more than needed.
- Still growing with the corpus: the map's 50 numbers a video, the dense
  index (ids and rows), the picture and sound vectors read whole when a mix's
  centres are made (`embedding_mix.load_parts`), and the bucket itself.
