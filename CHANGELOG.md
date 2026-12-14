# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Development began in November 2025 and ran privately through August 2026, so
`0.1.0` is the first tagged release rather than a step on from an earlier
public version. Entries below describe the Hub as it stands at that release.

## [Unreleased]

### Changed

- **The map and the sessions no longer hold every video's vector at once.**
  The map learns its 50-number reduction from a fixed sample of 200,000
  videos chosen by video id and reads the vector store in batches, keeping
  only the 50 numbers a video; typicality stays exact. The joined text,
  picture and sound vectors keep one row per video: when they are made again,
  the older rows are deleted once the new ones are complete and read back.
  The sessions' vector cache keeps only each video's current vector. Peak
  memory now stays roughly flat as the corpus grows, and a test fails if it
  does not. Micro-niches after the next map refresh can differ slightly from
  a full-corpus reduction (see
  [decision 0035](docs/decisions/0035-memory-does-not-grow-with-the-corpus.md)).

- **Videos are embedded from a new text.** The text each video's vector is
  built from now has nine lines instead of seven: a Symbols/brands line and a
  People line (main gender and main ethnicity, left out when unknown) follow
  Objects, and the transcript is cut to 300 characters instead of 800, so
  spoken word no longer outweighs what a video shows. It is the text of the
  session-dynamics analyses, so the Hub's map and sessions rest on the same
  vectors as those. **On upgrade, the next embeddings refresh embeds every
  annotated video again** (with the default Gemini backend about USD 0.03
  per thousand videos). Nothing is deleted and nothing goes blank: the map
  and the sessions data keep using the existing vectors until the new ones
  cover every annotated video, then the Hub switches by itself; refresh the
  map and the sessions data after that. To stay on the original text, set
  `doc_variant = "v1"` under `[embedding]` in the config.

### Added

- **A second embedding text, `"b1e1"`.** The nine-line text with type of
  story taken out of the Activity line and the caption's words (without
  hashtags, at most 300 characters) added as a last line. In tests on about
  21,000 videos coded by two annotating models it moved a video less when the
  model changed and carried as much about each video. Not the default: set
  `doc_variant = "b1e1"` under `[embedding]` to embed every annotated video
  with it (the Hub switches when the new vectors are complete, as for any
  change of text).

- **Text, picture and sound in one vector (`"b1e1mix"`).** Each video's
  `"b1e1"` vector joined with its picture and sound vectors at shares set by
  `picture_share` and `sound_share` under `[embedding]` (0.1 each by default).
  Set `doc_variant = "b1e1mix"`: the embeddings refresh embeds `"b1e1"`,
  copies the picture and sound vectors once into a compact file, makes the
  joined vectors, and the Hub switches when they are complete. Changing a
  share makes them again without any embedding. A joined vector is about
  1.8 times as long as a text vector, and so is the memory of every step
  that holds all of them.

- **Picture and sound in the annotation pass.** The annotation contract can
  declare extracted fields (`[[extracted]]`) beside the coded ones: stills
  (one every 4 seconds, at least 8 and at most 32; one from each image of a
  slideshow), the soundtrack, and picture (SigLIP 2) and sound (CLAP) vectors,
  taken from the video file by fixed tools with fixed settings. They have
  their own versions, so every existing annotation version is unchanged. A
  machine with `[extraction] enabled = true` makes them in the same pass as
  the coding, from one fetch of each video; the tools run in a process of
  their own under the Python named in `[extraction] python` (they need torch
  and transformers). Rows go to the new `extracted` location; the stills and
  soundtrack stay on that machine's disk (`raw_folder`), never in the bucket.
  The second machine's weekly drift check compares the vectors too. Off by
  default; the Hub does not read the vectors yet
  ([decision 0030](docs/decisions/0030-extracted-fields-in-the-annotation-contract.md)).
- **Picture and sound for videos annotated elsewhere, made in the cloud.** A
  Cloud Run job (`web_interface/workers/extraction_job.py`, image
  `Dockerfile.extraction`) makes the extracted fields of every annotated video
  that lacks them, beside the videos in the bucket, so Gemini's batch
  annotations and older videos get them too. Its image carries ffmpeg at the
  second machine's version, built from source, so both make the same vectors.
  The stills and soundtrack it makes are sent to the machine with
  `[extraction] collect_sent = true`, which moves them to its disk
  (`backlog_annotator collect`, and in the background during `run`)
  ([decision 0031](docs/decisions/0031-cloud-extraction-job.md)).

- **A second machine fetches videos ahead and checks itself weekly.** The
  backlog annotator downloads each chunk's videos ahead of the local model
  (`--no-media-ahead` to turn it off), takes 200 videos per chunk instead of
  50, and, with a drift folder set (`--drift-dir` or `FYP_BACKLOG_DRIFT_DIR`),
  annotates a fixed set of videos again once a week and reports whether the
  answers still match the first run (`backlog_annotator drift`).
- **The backlog is filled most recently viewed first.** Videos added from all
  collections, a study or a collection are listed by the last time any donor
  watched them (in UTC), newest first, instead of collection by collection.

- **Corrections that bring annotation versions into one embedding space**
  (`fyp/analysis/embedding_correction.py`). Videos annotated by different
  versions (an older Gemini, a local Qwen) sit in slightly different places
  in the embedding space. The module fits one correction per version to a
  reference version on videos annotated by both, chooses its strength by a
  fixed rule, checks that corrected vectors cannot be told from the
  reference's, and stores the result. Once a correction is stored, every
  reader of the embedding store (the map, the corpus mean, the session
  measures) gets corrected vectors for that version, and everything built
  from the vectors is rebuilt. The vectors as embedded are kept. With no
  correction stored the Hub behaves as before.

- **Each embedding records where it came from.** A stored vector now carries
  the text it was built from and the version of the annotation behind it
  (`embedding_provenance()`, and the same alongside the dense store). When a
  video's annotation is replaced by one from another annotation version, the
  next embeddings refresh embeds the video again and readers take the newer
  vector.

- **A second machine's results wait until it is switched on.** While Admin →
  Backends → Second machine is off, the cleaning and consolidation steps
  leave out result files written by a second machine, so the machine can
  annotate ahead without its work reaching the dataset, the embeddings or any
  analysis. Switching it on releases the waiting files to the next
  consolidation. The machine records the videos it has finished
  (`cache/annotate_backlog_done.json`), so a video whose result is waiting is
  not listed in the backlog again.

- **A second machine can annotate the backlog with its own annotator.** A Mac
  running a local model works through the unannotated remainder from a
  separate list while the hosted Hub keeps annotating with the admin-selected
  backend. Off by default: an admin switches it on under Admin → Backends →
  Second machine, and a Hub that runs on one machine is unchanged. The
  backlog has three lanes (urgent, coverage, rest); the admin page adds or
  removes a study's or a collection's videos, pauses, and lists failed videos
  again, and the same actions are commands on the second machine
  (`web_interface/workers/backlog_annotator.py`). The machine takes 50 videos
  at a time under a claim with a heartbeat, so a stopped machine loses
  nothing. The backlog gives way: it passes over videos queued for the hosted
  annotator, and where both have annotated a video, studies read the hosted
  annotation (`[machine] yielding_backends`). The hosted Hub consolidates and
  refreshes once a night when the second machine has added results. A machine
  chooses its annotator with `FYP_ANNOTATION_BACKEND`, and its result files
  carry its name. Progress shows on Data Pipeline → Annotation and in the
  daily operations report. Registering a new annotation version is now safe
  when two machines meet it at the same moment. Runbook in DEVELOPING.md;
  the reasoning is decision 0029 (`docs/decisions/`).
- **Quality-rating tasks for free-text and other open answers.** Agreement
  can't assess a video story, so raters now judge the contract's answers
  against the video: one answer per variable per video, with questions that
  follow the variable's type (accuracy, main point and overall quality for
  free text; fit for short phrases; there / not there for list entries;
  right or wrong for categories and numbers). The source stays hidden: the
  contract's answer, a human-written answer from the run's coding task, or a
  trap (another video's answer, or an edited copy you write in the draft with
  one planted error). Start freezes the answers and plans the assignment:
  every rater sees each video once, never their own coding, and each video
  keeps a rating of the contract's answer. Answers appear only after the
  video has been watched; practice videos open the task; a closing question
  asks raters to guess who wrote a balanced sample of answers. The report
  gives each source's figures with 95% intervals (resampling videos), rater
  agreement (ordinal alpha and percent agreement), contract minus human per
  video, trap catches and the exclusion rule; the CSV has every rating.
- **Coding tasks can cover a random sample of the run's videos.**
- **A test run records the annotation version of every contract it tested.**
  Each contract in a run's record now carries the `av_` identifier it
  annotated under: the one a production annotation would be stamped with for
  that contract, AI model and settings. The contract's text is kept in the
  run's folder as well. Human coding and rating on a run are thereby tied to
  an annotation version, not only to a run; coding results and rating tasks
  name the version too, and the run report shows it on each contract's card.
  Runs made earlier load as before and show no version.
- **Stored human codings can be scored against another run of the same
  videos.** Coders code a run's videos once. When the contract, the model or
  a setting changes, annotate the same test set again in a new run and score
  the stored codings against it: Krippendorff's alpha per variable for the
  coders alone and with each contract of the new run added, calculated as in
  the task's own results (the coders' answers pass through the same recode
  first). The other run must be finished and must hold every coded video.
  `POST /api/manage/human-eval/tasks/<run_id>/coding/score-against/<other_run_id>`
  (admins; `human_eval.score_against_run`); the result is stored with the
  task and names the annotation versions on both sides. There is no button
  for it yet. Coders are shown nothing from either run.
- **The test-set limit is a setting.** A test set held at most 50 videos.
  The limit is now `[machine] test_set_max_items` in `config/config.toml`
  (default 50), so a human-coded reference set of a few hundred videos is
  possible. A long test run no longer has to fit in one background task: it
  saves each contract's answers every eight videos and, after 15 minutes,
  continues in a new task from where it stopped, with the contracts it
  started with. A small run still finishes in one task.
- **Stored annotations can be re-cleaned, one variable at a time.** The
  model's raw answers are kept, but the step that turns an answer into
  columns runs once, when a batch is refined, so an error in that step stays
  in the stored rows. Until 15 April 2026 the label clean-up sent the
  content category the model wrote as "Technology, Design & Reviews" to
  "other category", and for annotations made on 11 to 15 April nearly every
  content category (fixed in `efe86de3`; those rows were never cleaned
  again). The new re-clean refines raw files again with today's code and
  compares the result with the stored rows.
  A **dry run** (the default) reports, for every variable, how many stored
  values would differ, with a table of old against new first content
  category, and writes nothing but its report. A **real run** replaces only
  the variables it is given, keeps a copy of every file it changes, and
  leaves every other column as stored, the annotation version and annotation
  time included: it is a re-clean, not a re-annotation. Rows today's code
  cannot read keep their stored values. Afterwards the next consolidation
  rebuilds the annotation dataset once and reports the changed videos, so
  studies refresh as after any annotation change.
  `GET` / `POST /api/manage/annotation/reclean` (a real run needs
  `dry_run: false`, the `variables` and a confirmation phrase), or
  `python -m web_interface.workers.run_annotation_reclean` locally. No
  button. A long run continues by itself across background tasks. Whole rows
  are deliberately not replaced: today's cleaning differs from the cleaning
  of a year ago in many small ways, and the dry run is there to show them.
  Stored rows whose raw file no longer exists cannot be re-cleaned.
- **The methods note says which cleaning produced a study's columns.** Under
  the annotation versions, each study's Methods panel and its JSON record now
  give the fingerprint of the variable definitions and cleaning rules that
  turned the model's answers into the study's columns
  (`compute_var_schema_hash()`), and the Hub version that built them. An
  annotation version identifies the model call behind a row; this identifies
  the step after it.

### Changed

- **Open answers are no longer folded into "other category" per file.** The
  cleaning step replaced the least frequent 5% of a file's labels for main
  activity, objects, symbols and brands, text overlays, music and sounds. In
  a small file nearly every such label occurs once, so the ones removed were
  an arbitrary pick, and the result depended on the size of the file. The
  answers are now kept as the model gave them. Stored annotations are
  unchanged until re-cleaned.
- **The daily operations report reads the dates of the raw annotation files
  in one request.** It asked storage about every file separately, which grows
  slow once a second machine adds thousands of files
  (`data_io.list_mtimes`).
- **Local Qwen annotation can watch the video, use a separate transcript, and
  run two copies at once.** Three new optional settings in
  `[machine.qwen_local]`, all off by default: `video_input = "video"` gives
  the model the video itself instead of still frames; `speech_model` has a
  separate speech model transcribe the audio first and hands Qwen the text
  (install the new `local_qwen_speech` extra); `copies` runs several copies
  of the model side by side on Macs with enough memory, which was 1.4 times
  as fast with two copies on a 128 GB machine. The first two change the
  annotation version when switched on. With a speech model the
  answer-length limit follows each video's transcript (1,300 tokens plus 0.45
  per character, up to `max_tokens`), so long talking videos are no longer
  cut off and a runaway answer on a music clip fails sooner.

- **Local Qwen annotation hears more than the first 30 seconds.** The
  published model files limit the audio to 30 seconds, so transcripts of
  longer videos stopped there. A new `max_audio_seconds` setting in
  `[machine.qwen_local]` raises the limit (shipped value 120). It is part of
  the annotation-version identity, so local Qwen annotations made from now on
  get a new version. The local backends now need mlx-vlm 0.8.1 or newer:
  older installs crashed the GPU on longer audio. Run
  `pip install -e ".[local_qwen]"` again to upgrade an existing install.
- **Person variables say they are perceived.** Main gender, main ethnicity
  and the gender, age and ethnicity of observed faces now read "Perceived
  gender (main person)", "Average apparent age of observed faces" and so on,
  with descriptions saying the label is judged from the video, not the
  person's identity. The wording lives in a display-only `description` key,
  so the model's instructions and the annotation version are unchanged.
- **Plainer variable descriptions across the Hub.** Most annotation variables
  now have a short definition of their own (story type spells out its four
  types; the scores say what counts as political or sensitive), shown in the
  variable picker, tooltips and the coding form. Display-only, like the above.
- **Human coders can say "Can't tell".** The coding form offers Can't tell
  and Skip on every category question, spells out the codebook's "-" (for
  example "No person in the video"), shows closed lists as radio buttons, and
  takes typed answers for categories without a codebook list (spoken
  language, primary country, main activity). Those used to be a closed list of
  the model's own answers on the run, which showed coders the model's output.
  Numbers are entered on the codebook's scale, with a Can't tell box. A "How
  to code" panel opens the form, each question shows its description, and the
  content categories show the same definitions the model is given.
- **Coders are compared in the database's categories.** Their answers go
  through the same recode as the contract's before any metric, so "Fashion &
  Beauty" now matches the stored "fashion and beauty" and a 0-100 score
  matches its stored 0-1 value. Agreement, kappa and alpha all use this.
  Alpha gains a check figure that treats the merged "can't tell / doesn't
  apply" label as missing, and a column showing how often each side gave it.

### Added

- **Krippendorff's alpha for human coding.** Each coding task now reports
  Krippendorff's alpha per variable, once for the coders pooled with each
  contract and once for the coders alone (from two coders up). Alpha takes
  every answer as given, so "none", "unknown" and "other" are answers of their
  own; the agreement and kappa figures still treat them as no value. Categories
  are nominal, numbers interval, and lists use Jaccard distance; free-text
  variables have no alpha. Results computed earlier gain it on Recompute.
- **Download the codings as a spreadsheet.** A coding task under Admin →
  Reliability Control has a Download CSV button: one row per video, each
  contract's answer next to every submitted coder's, and the coders' notes.

### Fixed

- **A step delivered twice no longer moves a refresh run on twice.** When
  Cloud Tasks delivered a refresh step a second time, both copies finished
  and both moved the run on. After a semantic map that finished twice, the run
  skipped group stats and PCA as "study definitions did not run" while those
  were still being rebuilt, and started timelines and sessions early. Each
  step's first report now wins and a later one is ignored. This also keeps a
  run that stopped at a failed step reading "stopped" when the queue's retry
  of that step succeeds, instead of "nothing downstream needed refreshing"
  (decision 0036).
- **A redelivered embeddings link no longer moves a refresh run on.** When
  Cloud Tasks lost track of a running link and delivered it again, the
  embeddings guard refused the second delivery, but the task runner then
  treated it as a finished step: it marked the live run's status completed,
  wrote a stats row and started the map, study and leaf refreshes while the
  real chain still had batches to embed (2026-12-12). The guard now runs
  before the task runner writes anything, and a refused delivery changes
  nothing. A redelivered first link is recognised by its Cloud Task's name, so
  it is refused even when its run has already finished (decision 0034).
- **The second machine gives its memory back while it has nothing to
  annotate.** The backlog annotator kept its two Qwen copies (about 83 GB on
  the Mac Studio) and the extraction tools (about 4 GB) loaded from its first
  chunk until it stopped, so an empty backlog left the machine about 15 GB
  for everything else. After 15 minutes without a chunk it now stops them;
  the next chunk starts them again (about a minute). `run --unload-after
  MINUTES` changes the wait (0 = never).
- **A dropped connection no longer fails videos on the second machine.** A
  lookup that could not reach the bucket read as "media not found" and was
  remembered, so a Wi-Fi drop during annotation marked videos failed for good
  (two pilot videos on 2026-11-30); a claim that could not read enrichment
  status took up to 4,000 videos out of the backlog; a chunk whose results
  could not be saved was lost; and extracted fields that could not be stored
  were dropped. Now the backlog annotator waits for the connection and tries
  again: a video that still cannot be fetched stays in the backlog with no
  row, the wait does not count towards a video's time limit, results and
  extracted fields are held until they can be saved (extracted fields on the
  machine's disk first), and a claim that cannot read drops nothing
  (`fyp/core/network_wait.py`, decision 0032). The model copies load their
  model without the network once it is on the disk.
- **A local scrape drain waits out an outage however long it lasts.** It gave
  up after 30 minutes and stopped the drain; the drops of 2026-12-10 lasted 30
  to 33 minutes. `[misc] scraper_offline_max_wait_seconds` still sets a limit
  (Cloud Run keeps 120 s), and every local batch now holds before its bucket
  writes while offline.
- **A video's annotation time limit runs from when it starts.** It ran from
  when the whole batch was handed over, so in a slow stretch the last videos
  of a batch were recorded as timed out before they had begun (43 of the
  first 10,000 videos annotated on a second machine).

- **Adding a study's videos to the second machine's backlog now finds them.**
  The lookup read the study's stored dataset, which holds only annotated
  videos, so it never found any that were still waiting. It now reads what
  the donors of the study's collections viewed.
- **A video whose annotation timed out is no longer filed under the legacy
  annotation version.** The row now carries the version that was being used.
- **Failed videos in the backlog can be listed again one group at a time**
  (`backlog_annotator retry-failed --file ids.txt`) instead of all at once.

- **Local annotation no longer fails on videos stored at a very low frame rate.**
  The local Qwen and MiniCPM backends cut still frames at evenly spaced points,
  and a point after the last stored frame (9.5 s into a 10-second clip saved at
  one frame per second) made the whole video fail. Such a point is now skipped,
  and the first frame is used if no point yields one.

- **A video without the preferred version now shows its most recent
  annotation.** When a video had several annotations and none under the
  preferred version (or no version was preferred at all), studies read the
  one that came last in file order, which was not always the newest: a video
  could show a legacy annotation although a newer one existed. The choice is
  now made by annotation time (`inference_ts`); an annotation without a
  timestamp counts as the oldest, and file order only settles ties. The same
  rule applies within a version, to a study pinned to one version, and after
  promoting a version. **After upgrading, the next consolidation rebuilds the
  annotation dataset once, even with no new annotations, and every study's
  cached dataset is refreshed after it. Some videos will change which
  annotation they show, and results that include them can move.** The videos
  affected are reported as changed, so downstream refreshes cover them.
- **A failed annotation no longer hides a successful one.** When a video is
  annotated again and the new attempt fails, the failed row has no answers,
  but it used to be the row studies read whenever it came last. A video now
  shows a successful annotation whenever it has one (`annotated_ok`), and the
  most recent among those; a failed row is shown only for a video with no
  successful annotation at all. This holds inside the preferred version too:
  a failed row of the preferred version does not count as the video's
  preferred annotation, so the video shows its most recent successful
  annotation from another version. If every annotation of a video failed, the
  preferred version's failed row is shown, otherwise the most recent failed
  one. A version's failed re-run also no longer replaces that version's
  successful annotation in the archive. Part of the same one-time rebuild as
  the entry above.
- **Refining an old raw annotation file no longer loses its video ids.** Raw
  files written before April 2026 hold the video id as a number, and the
  cleaning step turned such ids into empty text, which also dropped each
  row's annotation time. Nothing in the stored data is affected, because
  those files were refined when the cleaning still kept the ids; but refining
  one of them again would have collapsed it to a single row. Ids are now kept
  as text. The fixed-response test had the same blind spot: 100 of its 150
  stored answers use numeric ids, so it compared 51 rows. It now compares all
  150 and checks that it does.
- **Test runs get the 30-minute task deadline.** They used the queue's
  default of ten minutes, which a run of 50 videos under several contracts
  can exceed; the queue delivers a task again when it has not answered by
  its deadline. Each task of a run now stops well inside the 30 minutes (see
  the test-set limit above).
- **The version preview for a candidate contract under hosted Qwen used the
  active contract's answer format.** Hosted Qwen writes the answer format
  into its instructions, so a candidate that changes the format gets its own
  instruction text. The predicted `av_` now reflects that.
- **Reliability Control can set up human coding on a single-contract test
  run.** The variable list was read off the run's contract-against-contract
  comparisons, and a run with one contract has none, so the list stayed empty
  ("No compared variables on this run") and no task could be created. A run
  with one contract now lists the variables in that contract's own output,
  scored the same way. Its report now also shows the agreement tables once a
  coder submits; before, they appeared only on runs with two or more
  contracts.

## [0.7.1] — 2026-10-21

### Added

- **Sessions can be built for every collection.** `[sessions]
  build_all_collections = true`, the committed setting, also builds the
  collections that no study selects, each over its whole history. Before,
  only collections in at least one study were built. A study still shows only
  its own collections; the setting widens the artifacts and the admin
  all-sessions view. `scripts/session_campaign.py plan` keeps drawing from the
  collections in a study unless given `--collections-file`.

## [0.7.0] — 2026-10-20

### Added

- **A session campaign can draw a stratified random sample of sessions.**
  `scripts/session_campaign.py plan --mode random` draws, within each
  participant, sessions of two length bands (long: at least 60 plays, of
  which at least 50 on the For You feed; and 12 to 59 plays) across calendar
  quarters, in an order set by `--salt`. A larger draw contains every smaller
  one. `--sizes long:mid ...` prices several sizes in one dry run: the videos
  to scrape, the failures to retry, the videos to annotate, the videos
  annotated under another version than `--current-version`, and the expected
  number of sessions that reach the coverage rule at given yields
  (`--scrape-yield`, `--annotate-yield`). The manifest records each drawn
  session's stratum and inclusion probability. `queue --reannotate` queues
  the manifest's videos annotated under another version for a new annotation
  with the active version, provided their media is still stored.
- **A session campaign can retry failures recorded without a reason.**
  `scripts/session_campaign.py queue --retry-no-reason N` re-queues for
  scraping a random N (or all, with -1) of the selected sessions' videos whose
  failure was recorded before failure reasons were stored. At that time every
  failure, retryable ones included, was recorded as final. The new attempt
  records a reason either way. `report` can apply another coverage rule than
  the manifest's (`--rule`, `--coverage`, `--max-gap`, `--no-gap-rule`).
  `queue --from-sessions` considers every video of the selected sessions, so
  videos that were not on the manifest's lists (such as earlier failures that
  came back on a retry) are queued for annotation too.
- `load_failed_scrapes_detail(consolidate=False)` reads the failed-scrapes
  record without consolidating its files, for read-only callers such as a
  dry run.
- **Failed annotations can be retried where a retry would complete a
  session.** `scripts/session_campaign.py retry-annotations` queues for a new
  annotation attempt the failed annotations of long sessions in which every
  video has been tried and which would reach the annotated share
  (`--coverage`, default 82%) if those annotations succeeded. Videos without
  media are left out. `--sample N` queues a seeded random N for a trial, and
  `--collections-file` limits it to named collections. The annotation queue
  skips failed annotations otherwise.

### Fixed

- **A TikTok queue of dead posts now drains.** When yt-dlp fails on a post,
  the scraper reads the post's own page. If the page says why it cannot show
  the post (deleted, taken down, made private, under review), the failure is
  recorded as `removed` or `private` and counts as final without tripping the
  storm guards. yt-dlp words the most common of these states as "Your IP
  address is blocked", which made a queue of them trip the permanent-storm
  guard on every run.
- **TikTok posts that are shown without a video file no longer stall the
  queue.** TikTok shows some live posts on its website without offering their
  video file. yt-dlp then finds only the soundtrack, and the scraper took the
  post for a failed photo post, a retryable failure. Twenty-five in a row
  stopped every run before it reached the rest of the queue. Such a post now
  keeps its metadata, is marked as having no video (`no_stream`) and leaves the
  queue, provided the same batch downloaded some other video. Otherwise it
  takes the media-retry budget.
- TikTok's age gate ("Log in for access") is recorded as `private`; it was an
  unrecognised, retryable error.

## [0.6.3] — 2026-10-13

### Added

- **Gaps can interrupt focused session episodes.** With
  `[sessions] missing_as_interruption = true`, a play whose video has no
  embedding counts as an interruption instead of being skipped, so a stretch
  of unobserved videos can end an episode but never join two halves into one.
  Off by default. The episode detector (`segment_session`) also accepts such
  plays directly, for analyses that use the same rule.

## [0.6.2] — 2026-10-13

### Added

- **The sessions index records how completely each session is observed.**
  New columns: `n_attempted` and `coverage_attempted` (videos the pipeline
  has tried to scrape, whether or not the scrape succeeded) and
  `max_missing_run` (the longest run of consecutive plays without an
  annotated video). A sessions refresh rebuilds every collection to add them.
- **Session campaigns can use a "tried and mostly annotated" rule.**
  `scripts/session_campaign.py --rule attempted --coverage 0.82 --max-gap 2`
  selects sessions in which every video can be tried and enough of them
  annotated, with no long gap; `--after <earlier campaign>` counts an earlier
  wave's sessions as already selected.

## [0.6.1] — 2026-10-13

### Fixed

- **The two creator-based off-feed signals missed most videos.** "Same
  creator as the previous play" and "posting-order run" read the creator
  from the micro-niche map, which holds annotated videos only, so they never
  fired between videos that were scraped but not yet annotated. They now
  read the creator and posting time of every scraped video. A sessions
  refresh rebuilds every collection to correct the marks.

## [0.6.0] — 2026-10-13

The Sessions tab marks plays the For You feed probably did not serve, and
the app now says "focused session episode" and "micro-niche". A session
campaign tool completes the coverage of whole long sessions.

### Added

- **Off-feed plays are marked on the Sessions tab.** A watch history does not
  say how each video was opened. Plays that the For You feed probably did not
  serve are now marked "likely off-feed": those that came shortly after a
  search or follow, those by the same creator as the previous play, and runs
  of one creator's videos in the order they were posted (the order of a
  profile page). The player and the play list show the signals, each focused
  session episode says how many of its videos are likely off-feed, and the
  session header counts them. Episodes are still detected on all plays. A
  sessions refresh rebuilds every collection once to add the marks.
- **Session campaigns.** `scripts/session_campaign.py` selects long viewing
  sessions that are close to fully scraped and annotated, balanced across
  participants with a per-month cap and a budget, and queues exactly their
  missing videos (annotation through the batch annotator), so that whole
  sessions can be analysed.
- `[sessions] clip_to_study_windows`. The committed config sets it to false:
  the Sessions build now covers each study collection's whole history rather
  than only its studies' date windows. A study still shows only its own
  window; the admin all-sessions view shows more.
- The sessions build records the code version that built it
  (`sessions_meta.json` `code_version`; pass the commit to the app image
  build as `_GIT_SHA`).

### Changed

- **"Focused session episode" replaces "binge"** on the Sessions tab and in
  the docs, and **"micro-niche" replaces "niche"** throughout (Semantic Space,
  variable names, help). Code, config keys and API names are unchanged.
- The Sessions tab says "viewing time" instead of "dwell", and shows looped
  plays as, for example, "(looped, 2.5x)" instead of capping at 100%.
- The "directed" episode badge describes what the test shows (content moving
  away from where it started more directly than chance) and no longer calls it
  the rabbit-hole shape. The help text gives the current minimum episode span.

## [0.5.0] — 2026-10-08

Comment text becomes a per-role permission, and variables are customized
and ordered in one dialog. Scraped media now saves on Linux installs where
`/tmp` is its own filesystem, such as a fresh Ubuntu install.

### Added

- **Comment text is a per-role permission.** A new "Sensitive activity —
  read comment text" row on the User Roles page decides which roles can
  read what donors wrote in their comments. Roles without it still see that
  a comment was made, and can filter and count by it, but the text is
  removed from Video Analysis, Explore and search. No role except admin has
  it at first; tick it for each role that should keep reading comments.
- **Variables can be reordered, and customizing them is one dialog.** My
  Stuff → Preferences → Variable customizations now opens a single dialog
  with a tab for each place variables appear (Filters, Visualized, Detail
  panel, Timelines). Available variables sit on the left and shown ones on
  the right; add or remove them with the arrow buttons, a double-click or
  the keyboard, search or pick a section to find one, and drag (or use ↑/↓)
  to change their order within a section. Admins arrange the default layout
  everyone starts from with the same dialog, from Admin → Variable
  Visibility → Arrange default layout.

### Changed

- **Backstage variables are no longer offered to users.** Pipeline
  bookkeeping fields (scrape and annotation status flags, storage links,
  contract versions and the like) and variables with the `skip` role no
  longer appear in filters, charts, the detail panel, Timelines or the
  customization dialog. Admins still see them in the Variable Visibility
  table.
- **The Variable Visibility table is read-only.** Default visibility and
  order are now set only in Arrange default layout; the table marks each
  variable's default surfaces with a ✓ and stays a reference for the
  contract-owned details.
- **Plainer names and descriptions for scraped variables.** "Fave count" is
  now "Like count" and "Faves per 1K plays" is now "Likes per 1K plays",
  including on the Semantic Space likes overlay. "Desc raw" is now
  "Description (full)", and the engagement and creator descriptions are
  shorter.

### Fixed

- **Comment text no longer appears in summary statistics.** The engagement
  column's Explore statistics listed its most common raw values, which could
  include comment text; they now count likes, saves, comments and shares.
  The column is no longer offered as a Timelines series either, where the
  engagement breakdown already covers it.
- **Scraped media is saved on Linux installs where `/tmp` is its own
  filesystem.** Videos and photo-carousel slideshows are downloaded to the
  temp folder and then moved into the local media folder. On systems where
  `/tmp` is a separate filesystem, such as a fresh Ubuntu install, that move
  failed with "Invalid cross-device link" and no media was saved. The move
  now copies the file across in that case, and a reader still never sees a
  half-written file.

## [0.4.1] — 2026-09-30

A maintenance release. Error messages and confirmations use the Hub's own
dialog throughout, dialogs close on Escape, PCA files keep a stable column
order, and the code picks up a stricter lint bar and a few long functions
split into named steps.

### Changed

- **Messages and confirmations use the Hub's own dialog.** The admin pages,
  Timelines, Video Analysis and coding tasks showed some errors and
  confirmations in the browser's native pop-up; they now use the in-app
  dialog the rest of the Hub already used, with clearer buttons ("Delete
  role", "Mark verified") and destructive actions shown in red. Resetting a
  password still asks in a browser prompt.
- **Escape closes a dialog, and its close button is a real button.** The
  Hub's pop-up dialogs (help, user details, study methods, upload and
  withdraw, reliability previews, contract and version reviews, period
  stats, Edit Collection) now close on Escape, the topmost one first, and
  their x is a keyboard-reachable button with an accessible name. The
  contract editor still closes only from its own button.

### Removed

- **Research analyses and corpus scripts the Hub does not use.**
  `fyp/analysis/experimental/` (text-based niche detection, within-session
  profiling, predictive sequence modelling) with its flat aliases
  `fyp.niche_detection`, `fyp.session_profile` and `fyp.sequence_model`, and
  the snapshot-only scripts `scripts/intake_report.py` and
  `scripts/replay_ingestion.py`. Nothing in the app imported them.

### Fixed

- **PCA files keep the same column order in every run.** The factor
  columns after the grouping keys in each study's `{study}_PCA.parquet`
  (for example `local_week`, `local_weekday`, `is_weekend`,
  `source_platform`) were ordered by the process's string hash seed, so two
  refreshes of the same study could write the same values in a different
  column order. They now follow the variable schema's order. PCA files
  written from now on may have their factor columns in a different order
  from existing ones; the values are unchanged. Nothing in the Hub reads
  these columns by position, so the Correlations tab and its group
  statistics are unaffected.

### Internal

- **A stricter lint bar.** Ruff now also enforces the bugbear, simplify,
  pyupgrade, comprehension and pie rule families, with four rules left off
  on purpose and the reasons recorded in `pyproject.toml`. Clearing the 234
  existing findings turned up no live bug: mutable argument defaults became
  `None`, closures that read a loop variable bind it explicitly, and
  exceptions raised while handling another now chain it. No behaviour change.
- **One home for "now" timestamps.** Eleven module copies of the current-time
  helper are now two functions in `fyp/core/runtime.py`: `utc_now_iso()`
  (optionally to the second) and `local_now_iso()` (the configured time
  zone). Every stored format is unchanged, pinned by a frozen-clock test.
- **One local chain driver.** The embeddings, sessions and batch-annotation
  workers each carried their own loop for running a self-chaining job's links
  in a local subprocess; they now share `chain_locally` in
  `web_interface/tasks/worker_runner.py`.
- **The five longest functions are split into named steps.** The ops
  report's `collect_status` (one function per report section), PCA's
  `calculate_scaled_pca_scores` (load, checks, filters, components, scaling,
  save), `get_timeline_data` and `_analyse_variable` (share matrix, trend
  statistics, per-category results) and the Sessions refresh's setup link.
  Each was checked on the local data: identical output, speed and peak
  memory before and after.
- **Shared JSON fetch helpers.** `static/js/core/api.js` provides `getJSON`
  and `postJSON`; the four admin and coding scripts that carried private
  copies now use them.

## [0.4.0] — 2026-09-30

The ingestion-fidelity release: more of each export is read (TikTok shares
and reposts, Instagram saves and comments) under one engagement vocabulary
across platforms, a replay of every stored export checked the activity table
against its contract, and a run of ingestion, structure-sentinel and scraper
fixes came out of it. New accounts now verify their email address. Underneath,
the code was restructured without changing what it does: one import path per
module, one registry for the background workers, clear package boundaries,
one lint and format bar, a production image about half the size, and API
errors that no longer show their exception text.

### Added

- **More of the export is read.** TikTok share history and reposts become
  `share` rows (the share method, or `repost`, in `extra_data`); Instagram
  saved posts become `save` and the donor's own comments `comment` (text in
  `extra_data`; Instagram names no media for a comment, so these stay
  standalone rows). A TikTok comment whose record names its video
  (`originalPostUrl`, newer exports) now gets that observed id instead of the
  180 s guess. Each new section is a card in the pre-upload review. Stored
  donations uploaded through the review flow do not contain the new sections
  (the browser stripped them), so `share` history will be sparse until new
  donations arrive.

- **A TikTok share sent to several friends counts once, with its fan-out.**
  TikTok exports one send to several friends as that many identical
  ShareHistory records (recipients are not in the export). Ingest keeps one
  `share` row per send and records the number of records on the method:
  `chat_head ×3` (the fold token becomes `share:chat_head ×3`, still one
  share). The merged records are listed in the ingestion report as
  "identical share records merged". Share rows now also key on their method
  when duplicates are removed, so a chat send and a link copy of one video in
  the same second are two shares; the `×n` count is left out of that key, so
  a re-donation still meets its older copy. Stored rows are rebuilt from the
  raw exports with `scripts/migrate_engagement_vocabulary.py --recount-shares`.
  The first `--append-new-sections` pass had stored the identical records as
  separate rows, and the next ingest's dedupe collapsed 828 of them without a
  count, including 14 shares by another method in the same second.

- **Uploader in the ingestion history.** Each file names the account that
  uploaded it (and, for an admin upload on a participant's behalf, the
  account it was linked to) under the filename.

- **Email verification at signup.** A new account is emailed a signed link
  (valid 48 hours) and cannot log in until it is opened; the login page
  offers a resend button, and signing up again with the same address just
  resends the link. When admin approval is also on, the admin is notified
  only once the address is verified, so the New Users list never fills with
  typo'd or borrowed addresses. Admin → New Users badges unverified accounts
  with "Resend link" and "Mark verified" buttons; the daily ops report lists
  unverified signups and deletes self-service ones older than 7 days
  (claimed participant accounts are never pruned). Switch: Admin → Site
  Settings → "Require email verification for new user signups" (on by
  default). Effective only when outgoing mail is configured; otherwise
  signups are admitted with a logged warning and System Information shows
  an "Outgoing mail" warning. Existing accounts are unaffected: a record
  written before the field existed loads as verified.

- **Plays column in the ingestion history.** Each ingested file now records
  how many viewing rows it actually contributed, shown beside "Rows kept" in
  the admin ingestion history and in the live run results, so a donation that
  keeps thousands of rows of favourites and followers but no viewing is
  visible at a glance rather than hidden inside a healthy-looking total. A
  zero is called out; files ingested before the field existed show "—".
  Zeeschuimer captures have no play events by construction, so the count
  there is of observations, which the cell says on hover.
- **`scripts/check_watch_history_missing.py`.** Lists the raw TikTok exports
  in `ddp_raw` that carry no watch history, distinguishing a section the
  donor withheld (present but empty) from one the export never contained,
  and never confusing the donor's own uploads for watched videos.

- **Ledger drop reason `outside_whitelist`.** Records in export sections a
  parser never ingests (TikTok's Off TikTok Activity, ads data, direct
  messages, settings) are now counted per file under their own reason
  instead of inflating `not_parseable`, which is once again only the rows
  the parser failed to read.
- **Parse-rate floor in the structure sentinel.** A file whose parser kept
  less than 10 % of the rows it should have read (raw rows minus the
  sections it excludes by design) is quarantined whatever the baseline's
  maturity: the drift layer needs five accepted files' statistics and had
  fewer when that loss went through. `PARSE_RATE_FLOOR`, finding code
  `parse_rate_floor`; an approval of it sticks like any other. The
  structure-review modal now states "parser kept X of Y rows" and the
  share of ingestible rows kept before the Approve button.
- **Shared-seconds floor for the donor merge.** `identify_similar_file_content`
  never clusters two files that share fewer than three distinct seconds,
  whatever their overlap ratio (`min_shared_seconds=3`). The ratio alone
  let a five-event browser capture coinciding with one second of a large
  export reach the 20 % threshold.

- **`scripts/replay_ingestion.py`.** Re-ingests every raw TikTok export in a
  downloaded snapshot, one file at a time in the order the files were
  donated, into an empty scratch store, and records per file what the ledger
  cannot for the files that predate it: records read per export section,
  records outside the whitelist, records the parser could not read (by
  kind), identical shares merged, too-small files, overlap with what was
  already stored and the rows older files lost to it, and how every like,
  bookmark, comment and share was linked to a play (adjacent, nearest play
  of the same video with the gap between them, or unlinked). Donation order
  comes from the ledger's upload time, the stamp in a generated name, the
  AIO donation date, or the file's first appearance in the table, in that
  order. Checks its own section count against the parser's ledger counts and
  its link count against the tokens `derive_play_duration` wrote, checks
  the comment fill against the comments whose export names the video,
  compares the result with the production table, and with `--order reverse
  --compare-with` measures whether the table depends on arrival order. The
  structure sentinel runs as it would have from the first donation, with a
  simulated operator approving each quarantine; sessions are reported under
  three definitions of activity; AIO donors' postcodes, reduced at once to a
  time zone, check the offset inference. Files that repeat an earlier one
  byte for byte are told apart from re-donations with new content. Refuses
  to run against GCS.
- **`scripts/intake_report.py`.** Ingestion statistics computed from a downloaded snapshot of the `recoded`
  storage location and never from the live bucket: intake attrition per
  route, the ledger outcome distribution, the structure sentinel's
  denominators, false-positive split, time in quarantine and a
  quarantined-versus-accepted comparison by route and donor region,
  time-zone resolution levels with a calibration of the inference against
  supplied zones, and the sensitivity of the session gap, the comment-link
  window and the donor-merge overlap threshold. Writes `report.json`,
  `tables.md`, an attrition figure and a quarantine worksheet for the one
  judgement a person has to make. Refuses to run against GCS. Also
  reconciles the table's files against the ledger, counts rows without an
  activity type, reports the distribution of stored per-file offsets and
  each calibrated file's rows in the other daylight-saving half, the share
  of comments timestamped before the file's first play, and the donor-merge
  sensitivity restricted to within-route pairs with each qualifying pair's
  account relation.

- **`link_method` on every activity row.** How an engagement event was
  linked to a play is now recorded on the row rather than only described in
  the contract: `adjacent`, `nearest_play` or both on the play that received
  the folded token, and `ffill_180s` on a TikTok comment whose video id came
  from the 180-second forward fill. Analyses can now exclude inferred links.
  Adding the column forks a new activity-contract version; historical rows
  read as null until re-ingested.
- **Parser notes on the ledger entry.** What a parser had to resolve while
  reading a file is now written to that file's ledger `notes`, not only to
  the run log: the YouTube HTML history's ambiguous time-zone abbreviations
  (IST, CST, BST, EST read as their most common Takeout meaning) and
  unrecognised labels that fell back to the project time zone.
- **Fixture tests for the Instagram and YouTube ingestion classes.**
  Hand-built export zips now drive `load_single_raw` and `process_single`
  for both, as the extension guide has asked of every platform; only the
  TikTok class had them.

- **Admin's log per user.** The user detail modal on Admin → Active Users
  has a small notebook where admins leave free-text notes about an account
  ("called about consent form", "second donation expected"). Each note
  records who wrote it and when, and can be deleted. Notes live in a
  `{username}_notes.json` sidecar next to the account record, are removed
  with the account, and are never shown to the account holder. Adding or
  deleting a note is recorded in the writer's activity log.
- **Active users in the daily ops report.** The Users & access section
  now lists who used the Hub in the last 24 hours and when: each user's
  last-active time, their login time if they logged in inside the window,
  and the count and span of their logged actions. A person who stays
  logged in for weeks no longer looks idle to the report.

- **Theme toggle and presentation mode.** The dark-theme setting is a
  sun/moon button beside the username, and every chart — including Semantic
  Space and the Data Pipeline charts — re-themes when it is pressed. A chevron
  at the right of the tab menu hides the header and menu for presenting,
  leaving a thin strip that slides them back on hover; Esc restores them.
- **Semantic map dots scale with the zoom**, and a **Dot size** slider beside
  the Niche labels checkbox sets their size at every zoom level.
- **A notice when the semantic map cannot draw its dots.** Without WebGL
  (graphics acceleration off, a blocked GPU driver, a VM without a GPU) the
  map used to show the niche labels over an empty plot with no explanation;
  it now says why and which browser setting to change.

### Changed

- **Unexpected server errors no longer show their exception text.** API
  routes answered many failures with the raw exception message, which can
  carry file paths, bucket names or data. An unexpected error now returns
  `{"error": "Internal error (ref <id>)"}` with status 500, and the server
  log holds the traceback under the same reference id. Validation messages
  (a bad date, an unknown name) are shown as before. Every error response now
  also carries the documented `"error"` key.
- **Pages load faster on repeat visits.** Scripts and stylesheets, whose
  URLs already change with their content, are now cached by the browser
  without a revalidation request each page load (about 40 fewer requests
  per reload). My Studies viewers without the Data Pipeline tab load only the
  two study scripts (318 KB and five requests fewer), and public pages no
  longer load the slider stylesheet.
- **A smaller production image.** 103 packages nothing in the app imports
  (the Jupyter stack, plotting libraries, unused Google and geo clients) left
  `requirements.txt`, and the base image no longer ships the compilers it
  builds with: the app image drops from 1.43 GB to 0.79 GB compressed.
  deno and Node.js are pinned to exact versions, Node from its checksummed
  release tarball. Notebook tooling is available as the `notebook` extra.
- **Documentation reorganised; a decision log.** `docs/decisions/` records,
  with dates and evidence, why the Hub works the way it does; the how-to docs
  keep the rules and link there. Each topic now has one home doc (install,
  configuration, pipeline, web interface, extending), `DEVELOPING.md` is the
  developer-workflow guide, and several statements that no longer matched the
  code were corrected — notably the config import-cycle rule, which now
  describes the lazy boot. Code comments state rules instead of incident
  dates; commented-out code is gone and every module has a docstring.
- **Faster status polling and user lookups.** Hot request paths read their
  JSON in one storage round-trip instead of an existence probe plus a read
  (a task-status read on GCS: ~129 ms → ~62 ms).
- **One engagement vocabulary across platforms.** Donor engagement is now
  stored as `fave` (a like), `save` (a bookmark), `comment` and `share` on
  every platform, and labelled Like / Save / Comment / Share everywhere the
  Hub shows it (Explorer's Engagement activity filter, the Timelines
  engagement series, My Collections). TikTok bookmarks (`FavoriteVideoList`)
  used to be stored as `fave`, the same as likes; they are `save` now, and
  `scripts/migrate_engagement_vocabulary.py` retags the stored data (dry run
  by default, GCS-only apply, snapshot + report). Follows are stored as
  `follow` (was `following`) and are no longer a Timelines series or an
  Explorer facet: a follow names an account, not a video, so it never had a
  play to attach to and the series was always empty. The vocabulary lives in
  `fyp.core.activity_vocabulary` (`KNOWN_ACTIVITY_TYPES`, `ENGAGEMENT_LABELS`); each
  ingester declares what it emits (`emitted_activity_types`) and a registry
  test holds them to it. Timelines caches regenerate (schema 8).

- **The setup wizard asks about storage first, and per surface.** Google
  Cloud Storage was one yes/no that flipped all three `use_gcs_for_*` flags
  together, asked after the local paths. It is now the first question, with
  data, media and cache chosen separately, and the local data and media
  directories are only asked for when something still lands on the disk — a
  fully bucket-backed install is never asked for a path it would not use, and
  its generated overlay overrides no local path. Re-running the wizard over a
  hand-edited mixed overlay now offers each surface's recorded value back
  instead of flattening the mix. Non-interactively, `--gcs-bucket` still means
  all three; the new `--gcs-for data,media,cache` narrows it to a subset.
- **The wizard no longer offers to install what is already installed.** The
  "create the virtualenv and install the dependencies now?" question is
  skipped when the wizard is already running inside a virtualenv that has the
  dependencies — the state `docs/installation.md` leaves you in. The
  environment checks report a `dependencies` row so the state is visible
  either way.

- **Semantic Space legend and labels.** Double-click a category swatch to
  show only that category, and double-click it again to bring the rest back,
  as in a Plotly legend. Niche labels on the map are stacked onto several
  lines (a three-word name takes three lines, a four-word name two), so they
  cover less of the map sideways. The AI-annotated `advertising` variable is
  now labelled **Is it advertising?** (was "Advertising - Gemini"), and the
  filter panels' expand/collapse carets are larger.

- **The Sessions list only shows the study's own sessions.** A day-sampled
  study keeps some of a collection's days inside its window; sessions on the
  dropped days used to be listed anyway, and every video in them showed
  "Media not available in this study". Sampling is now the third scoping
  axis, beside the collection set and the date window. Admins get an **All
  sessions (admin)** toggle that lists the whole index with rows outside the
  study marked, and can play any downloaded video regardless of the study.
  The player slot now says whether a video is outside the study or simply
  has no downloaded media.

- **Compact, two-level filter panels in Explore and Video Analysis.** Each
  variable inside a filter section is now its own collapsible sub-section,
  remembered across visits. A sub-section whose filter is active turns blue
  and shows a badge: the number of ticked values for a checkbox list, or the
  bound range for a slider (`≥ 0.25`, `1–40`). The section header above it
  shows how many of its variables filter. Type is smaller and regular-weight
  throughout, with tighter spacing, so more of a study's filters fit on
  screen. Reset in Explore now also snaps range sliders back to their full
  extent.

- **Both Docker images build in Cloud Build.** `cloudbuild-base.yaml` and
  `cloudbuild-app.yaml` take the image paths as substitutions, so neither
  build needs local Docker.

### Fixed

- **Deleting a collection in a local install refreshes its studies again.**
  The study refreshes a delete started never ran locally, so affected
  studies kept serving the deleted collection's rows until refreshed by
  hand. Locally they now run inside the delete job, one after another, with
  their progress in its log; on Cloud Run each is still its own task.
- **The synchronous annotator refuses batches that cannot finish in time.**
  Its cap was 2,000 videos against a 3,600 s limit Cloud Tasks never
  allowed; batches above 666 were estimated to overrun the real 1,800 s
  deadline. The cap is now derived from that deadline. The default batch of
  500 and the enrichment loop's batches are unaffected.
- **Local saves can no longer leave a half-written file.** JSON, text and
  parquet writes in a local install go to a temporary file that replaces the
  old one in a single step, so an interrupted save keeps the previous
  version. Cloud storage writes were already atomic.
- **The intake report's session counts leave out received activity.** Rows
  of another account following the donor were counted as the donor's own
  activity in the all-activity session series, as `assign_session_ids`
  already avoided; the report now also says how many rows it left out.
- **A collection's `most_active_weekday` is now the weekday.** The
  per-collection stats in `collections_metadata.parquet` stored the event
  count of the busiest weekday (e.g. `412`) instead of its name (`"tuesday"`),
  and a collection whose rows had no weekday was dropped from the stats. No
  page reads this column yet. Stored values are corrected by the next ingest
  refresh or by **Refresh Collections Metadata** on Edit Collections; both
  recompute every collection.
- **HTML escaping no longer depends on which tabs a user can see.** Three
  scripts each defined a global `escapeHtml`, and the one that loaded last won;
  for a role without the Data Pipeline tab that was a version that escaped
  neither quote character, although many call sites place its output inside
  HTML attributes. `showToast` existed only in the Data Pipeline script, so
  parts of the Admin tab raised an error for roles without that tab. Both now
  live once in `static/js/core/dom_utils.js`, loaded on every page, and a test
  fails if two scripts define the same global.
- **Saving a video tag or vote can no longer blank the user's file** after a
  transient storage error: the read-modify-write now fails instead of saving
  over an unread file.
- **Arming consolidation after starting a scrape/annotate queue no longer
  depends on another script's globals for its CSRF token.** Scripts set no
  CSRF header by hand any more; the shared fetch wrapper in `main.js` adds it
  to every write request.
- **Local `docker build` no longer copies `config/config.local.toml`** into the
  image (Cloud Build already excluded it).

- **A scraper waits out a network outage instead of calling it a broken
  platform.** Instagram and YouTube are scraped from the local install, and
  when the machine's network dropped for a few minutes every item failed the
  same retryable way: the transient-storm guard stopped the run and tried to
  raise a scraper alert, which would have held that platform's enrichment
  until someone dismissed it. A failed item now first checks whether the
  machine is online. If it is not, the batch pauses until the connection
  returns and re-runs the items that failed meanwhile; the outage counts
  against no guard, retry budget or alert. An outage longer than
  `[misc] scraper_offline_max_wait_seconds` (default 30 min) stops the run
  cleanly, with the items still queued and no alert.

- **The activity table now matches its contract.** Replaying all three
  platforms' exports against the activity contract found three mismatches.
  `local_hour` was declared but never stored (it was computed only to derive
  the day segment); it is stored now. `local_date` was declared a date but
  stored as a millisecond timestamp, because pandas' `convert_dtypes` widens
  Arrow dates and `save_parquet`, `fast_join`/`fast_vertical_concat` and the
  index converter all run through it; the three converters now leave Arrow
  dates alone (`fyp.core.types.is_arrow_date`). And `tz_offset` was declared
  `int64` while the pipeline stored fractional hours (9.5 for Adelaide, and
  per-row offsets from a supplied zone); the contract now declares
  `double[pyarrow]`. The dtype change is a new activity-contract version and
  changes the var_schema hash, so cached studies rebuild in full once.

- **A retryable scrape failure no longer counts as failed for good.** The
  failed-scrapes record stores every failure with its category, retryable
  ones included, and every recorded id used to set `scrape_fail` in the
  enrichment status table. So an item that timed out, or sat in a batch a
  storm guard aborted, was skipped by the enrichment plan and the study
  scrape-queue builder for good and shown as failed for good on the coverage
  bar, even after it was later scraped. `load_failed_scrapes()` now returns
  only items whose latest record is final (`permanent:*`, or a legacy id
  without a category), and reads the record files oldest first so the latest
  record is the one that counts. In the production record of 2026-09-24,
  2,726 of 118,622 entries were retryable; 2,665 of those items had since
  been scraped.

- **The nearest-play fallback no longer links engagement from before the
  watch history.** A TikTok export's like and bookmark lists reach years
  further back than its watch history, so an engagement older than the
  file's first play belongs to a viewing that is not in the data, and the
  windowless fallback linked it to a later re-watch of the same video. Such
  rows now stay unlinked; adjacency and the Instagram case (a like after the
  one logged view) are unchanged. Stored rows keep their old tokens until
  refolded (`scripts/migrate_engagement_vocabulary.py`).

- **My Collections counts viewing sessions.** Every row carries a session
  id, so a login, a follow or a like from before the watch history formed a
  session of its own, and many sessions held no viewing. The participant's session count, longest session and
  binge share were computed over all of them. They are now computed over
  viewing rows.
- **A follower no longer joins a donor's sittings.** Session assignment
  counted `followed_by` rows, another account following the donor, as
  activity, so a follow arriving between two sittings less than fifteen
  minutes from each joined them. Those
  rows are left out of session assignment and carry no `session_id`
  (`RECEIVED_ACTIVITY_TYPES` in `fyp.core.utils`). Session ids renumber for
  the affected collections on the next ingest refresh. The Sessions tab
  decides staleness from coverage windows and play counts, not session ids,
  so run a full Sessions refresh once after deploying.

- **The structure sentinel no longer reads record ids as structure.**
  TikTok's Watch Live History and Order History are maps keyed by the live
  stream's or the order's id, so every new id was a "previously unseen key
  path": any export with live history warned, and the ids made up most of
  the export baseline's key paths. Keys of six or more
  digits now collapse to `<id>`, as direct-message partner names already
  collapsed to `chat history with *`.
- **The sentinel's kept ratio leaves out records excluded by design.** It
  measured kept rows over every record, so a donor who included a section
  the parser never reads (Off TikTok Activity) looked like a drifted export
  and was quarantined. It now uses the parse-rate denominator (records the
  parser should have read).
- **`scripts/intake_report.py`: the time-zone calibration's difference
  wraps around the day**, so an inferred −10 against a true +10 reads as
  four hours off, not twenty.

- **A re-donation that repeats an older file entirely is ledgered as a
  merge.** The newest copy of a row wins the merge dedupe, so an older file
  that a re-donation repeats keeps no rows, and the per-file summary, which
  looked for siblings among surviving rows, recorded the new file as
  `added_as_new` with no siblings. It now also finds stored files whose
  collection the merge folded into the new file's (`pre_cids` and the
  merge's `last_cid_remap`).
- **A too-small TikTok export is ledgered with its true record count.** The
  parser returned an empty frame for an export with ten or fewer viewing
  records, so the ledger's `raw_rows` read 0. Parsers now report what they
  read before a load-time drop (`record_load_count`), and the structure
  sentinel's parse rate uses that count.
- **Browser captures: an empty file no longer crashes the loader, and
  records from pages outside the feed are counted** (`outside_whitelist`)
  instead of disappearing before the row count was taken.

- **TikTok comments dated "… UTC" were dropped.** Exports uploaded from
  September 2026 write the comment section's dates with the zone spelled
  out (`2026-08-01 12:00:00 UTC`). The parser's strict date format rejected
  them, so every comment in those exports was counted `not_parseable` and
  lost, and exactly the ones that name their video (`originalPostUrl`)
  rather than borrowing one from the forward fill. The suffix is now
  accepted. The ledger had counted the loss, but
  comments are a small share of an export, so each file's parse rate stayed
  far above the sentinel's 10 % floor and nothing flagged it.

- **A scraper storm now actually holds the enrichment loop off.** The
  supervisor was meant to stop restarting a scraper that a permanent storm or
  the rate-limit circuit breaker had stopped, but it looked for status keys
  (`permanent_storm_tripped`, `circuit_breaker_tripped`) the workers never
  wrote — they wrote `permanent_storm_abort` and `rate_limit_abort` — and it
  read the Cloud Run task-status file, which a local drain (where Instagram
  and YouTube run) never writes. So no storm ever held it off: it restarted
  the scraper into the same wall until the no-drain guard parked the plans
  two runs later. The hold now reads the platform's scraper alert, which both
  run paths raise and which the operator's dismissal clears, so "clear the
  alert, then arm again" — the blocked plan's own instruction — now works.
  A transient storm holds too (it is the bot-wall case, 2026-08-10), and the
  circuit breaker, whose throttle verdicts include `bot_check`, now raises an
  alert of its own (`circuit_breaker`). The workers report each abort under
  the batch's own attribute name (`*_tripped`).

- **The ingest results no longer blame a new upload for rows removed
  elsewhere.** The merge removes duplicate events across the whole dataset,
  so a run's net change can be smaller than its files' rows for two reasons:
  a re-donation replacing its own older copies, or duplicates already stored
  in other collections (e.g. left by a data migration). The run now reports
  the two apart, per collection, and the panel explains each in plain words.

- **Instagram logged the scraper's session out, and the scraper kept using
  it.** The first run with the cookie fallback scraped 14 gated posts in
  about a minute — two logged-in API calls each, two threads, no pacing —
  and Instagram then logged the session out, answering the logged-in API
  with its login page. yt-dlp falls back to logged-out extraction only when
  that redirect arrives as an HTTP error, so it surfaced as "Failed to parse
  JSON", a retryable `unknown`, and the scraper sent 87 more attempts into
  the dead session before the transient-storm guard stopped it. Three
  changes: logged-in requests are now spaced across threads
  (`[misc] scraper_instagram_auth_interval`, default 20 s); the media leg
  downloads from the info dict the metadata leg already extracted, so a gated
  post costs one logged-in call instead of two (both legs now select the same
  format — reprocessing a default DASH selection in a second yt-dlp instance
  drew HTTP 403 from the CDN every time); and the login page in place of
  JSON is a new `session_expired` verdict. It stops every further logged-in
  request that run, keeps the items queued without charging either retry
  budget, stops the run, stays out of the storm guards, raises a scraper
  alert asking for a fresh login in Chrome, and holds the enrichment
  supervisor off until a run completes without it.

- **Instagram scraped public posts only, and said nothing about it.** Since
  2026-07 the scraper ran fully anonymously, because attaching cookies then
  made yt-dlp take Instagram's authenticated web API, which 404'd on every
  post. That path works again, and anonymous-only had quietly become the
  binding constraint: a queue drained 10 of 75 posts per run while the other
  65 failed every attempt, 50 of them on Instagram's own ruling ("This
  content isn't available to everyone: It can't be seen by certain
  audiences", which matched no classifier rule and churned as a retryable
  `unknown`) and 15 on yt-dlp's "empty media response". Sampled the day of
  the fix, 13 of 13 such posts failed anonymously and 13 of 13 extracted with
  the operator's cookies. The scraper now goes anonymous first and retries
  once with the session cookies for a post hidden from logged-out viewers —
  immediately, instead of burning three anonymous attempts on a wall it
  cannot pass — and the media leg follows the metadata leg's auth mode. The
  ruling classifies as a login wall; with cookies attached an empty media
  response means throttling again, as it did before. Instagram's health check
  reports the cookies' real state instead of "anonymous access".

- **A YouTube queue of dead videos could never drain.** Every id in the queue
  had already failed, so retries had distilled it down to videos that were
  gone or blocked. Three things then interlocked: the metadata leg runs with
  `ignore_no_formats_error`, so a refused video still returned an info dict
  and was saved as an empty placeholder row (no author, -1 plays, created
  2000-01-01 — 224 such rows in the last 25 scrape files); the media leg then
  answered a bare "Video unavailable", which reads as a removal but is also
  what a throttled session returns, so the verdict is deliberately
  distrusted; and 15 of those in a row tripped the permanent-storm guard,
  which aborts the batch — and an aborted batch charges no retry budget. The
  result was 190 items queued, 45 attempted, 0 drained, run after run, with
  the queue file untouched for two days. Fixed by giving the metadata leg the
  tv player client, the only one that states *why* YouTube will not play a
  video, and capturing the reason the flag otherwise swallows. A video the
  platform has no record of is now a failure rather than a placeholder row,
  and both it and a video whose record is intact but which names a region
  whitelist or a rights claim are treated as *corroborated*: verdicts backed
  by per-item evidence, which neither feed the storm guards nor are demoted
  by them. A bare "Video unavailable" with the record intact is still
  distrusted, so the protection added after 2026-09-18 stands. Replayed
  against the live queue, the next run prunes 187 of 190 and downloads the
  one video that plays.

- **YouTube read two spellings of the same failure oppositely.** "Video
  unavailable" classified as a permanent removal while "This video is
  unavailable" matched no rule and churned as a retryable `unknown` — every
  one of the nine seen was gone for good. Takedown and block phrasings the tv
  client reports are classified too: copyright claim blocks as their own
  `blocked` category (kept distinct from `geo_blocked` and `removed` so a run
  from another vantage point can single them out), copyright *takedowns* as
  removals, and a captcha challenge as a bot check.

- **One item's success reset every other item's retry strikes.** A batch that
  pruned anything deleted the whole per-platform strike sidecar, so a queue
  that trickled forward could carry a tail that failed every run
  indefinitely — no strikes ever accumulated against it. Progress now clears
  only the strikes of the ids it actually pruned, and every id that leaves
  the queue drops its media-retry strikes even when the batch was aborted.

- **Instagram and YouTube scraping is refused on Cloud Run.** Neither works
  from a datacenter IP whatever cookies or PO tokens are attached, and a run
  there would burn the queue and trip guards whose state, shared through the
  bucket, then holds off the local install that can actually drain it. Both
  scrapers are marked `residential_ip_only`: the queue worker declines to
  start and the enrichment supervisor leaves the queue alone without charging
  the plan a stall. TikTok is unaffected.

- **Viability floors counted rows that are not viewing.** A donation was
  admitted on 10+ rows of *any* kind, so an export could become a collection
  with no viewing activity in it at all. TikTok was the clearest case:
  the export uses the same `VideoList` key for watch history
  (`Your Activity → Watch History`) and for the donor's own uploads
  (`Post → Posts`), and the parser named a section after its immediate
  parent key alone, so 80 posted videos carried a donation with no watch
  history whatsoever over the floor — it was ingested, the posted rows were
  then dropped for having no usable video reference, and the result was a
  1,429-row collection with zero plays. The parser's walk now carries the
  parent section and books a posted `VideoList` as excluded by design.
  Instagram (liked posts) and YouTube (engagement CSVs, and ad impressions,
  which every downstream study filters out) fell through to a generic
  total-row floor and had the same hole; both now count viewing rows only.
  The pre-upload review in the browser had all three weaknesses too, and a
  donor with posted videos saw *two* cards both titled "Videos you watched";
  posted videos now get their own card and no longer count toward the
  donor-side minimum.

- **A media-download failure no longer prunes the item from the scrape
  queue.** When metadata scraped but the media download failed with a
  *permanent* verdict, the orchestrator saved the metadata-only row, counted
  it as a success and dropped the item from the queue — nothing would ever
  fetch its media. On 2026-09-18 a rate-limited YouTube session answered a
  bare "Video unavailable" for 187 videos that were all alive; 181 were lost
  that way. Every media failure now keeps the item queued for a media retry,
  bounded by a per-item budget of three healthy runs
  (`scrape_queues.charge_media_retry`); an item that exhausts it keeps its
  metadata-only row and leaves the queue without a failed-scrapes entry.
  The permanent-storm guard, which those media-leg verdicts had tripped,
  now reports them instead of "0 demoted".
- **The scrape batch deadline keeps the work it interrupts.** Waves are
  counted at the throttle ceiling rather than the oversized thread pool, the
  1800 s clamp applies only on Cloud Run (`[misc]
  scraper_local_batch_deadline_seconds` bounds a local drain, default 4 h),
  and on timeout un-started items return to the queue while in-flight
  downloads finish and their rows are saved — previously every unfinished
  item was written off and the batch blocked on them anyway.
- **YouTube pacing.** Concurrency 2, a 5 s per-item delay and a 250-item
  batch cap (`BaseScraper.max_batch_size`), overridable under `[misc]
  scraper_youtube_*`: every YouTube request rides one signed-in session and
  the platform throttles the session, not the videos.

- **A donor timezone supplied at upload was ignored for TikTok exports.**
  The TikTok DDP parser inferred the offset from the activity rhythm even
  when the upload carried an authoritative zone; Instagram and YouTube
  honoured it. All three now go through the same finalisation step.
- **A re-donation with a corrected time zone doubled its rows.** The row
  deduplication key included `tz_offset`, so the same events donated again
  under a different supplied zone survived twice. The offset is out of the
  key; the newest donation's row, and its offset, wins.
- **One deleted post could report a platform as unhealthy for good.** The
  System Health scrape check test-scraped a single item, picked as the newest
  row whose `scraped_ok` was true — but that flag records only that the item
  was fetchable when it was scraped, and nothing re-validates it. A canary
  that had since been deleted therefore failed on every boot. On Instagram it
  also failed *misleadingly*: a removed post returns "empty media response",
  which the scraper classifies as `rate_limited` so genuinely throttled queue
  items keep retrying, so the check reported "throttled/bot-checked — likely
  environmental (datacenter IP)" about a post that simply no longer exists.
  The check now tries up to three previously-scraped items: a failure that
  only proves *that item* is gone moves on to the next, while a platform-level
  failure (throttle, bot check, network, server) is still reported at once
  without burning the rest. When every candidate fails the last verdict
  stands, so the status mapping is unchanged, and the message and the new
  `items_tried` field say how many were tried. The scraper's own error
  classification is untouched — the queue's retry behaviour is the same.

- **Duplicate display IDs you could not find.** The *duplicate* pill and the
  `duplicate` search word were computed from the Edit Collections listing,
  which is the metadata table, while the ops report's check reads the tags
  file. A twin that existed only as a tags entry with no data (leftovers from
  verification signups) left the real collection looking uniquely named and
  the report pointing at a page that showed nothing. The listing now sends
  each row its display-ID twins from the tags file, so the pill shows and its
  tooltip names the twin that has no row; the report marks the no-data side
  of each pair and lists unowned, dataless entries under a new **Leftover
  collection entries** check, with the delete-by-id route to clear them.

- **Semantic-map labels stay white after switching to the dark theme.** The
  theme safety net no longer remaps figures their tab has just re-rendered.

### Internal

- **One import path per module, one lint bar, content-hashed
  assets.** First-party code now imports every `fyp` module by its canonical
  subpackage path (`fyp.core.data_io`, not `fyp.data_io`); the flat
  `fyp/<name>.py` alias shims stay for outside callers, and ruff's banned-api
  rule rejects them inside the repository. `pyproject.toml` is the single
  enforced ruff rule set for CI, pre-commit and `scripts/verify.sh`, which also
  check `ruff format`; the tree was formatted and import-sorted once
  (listed in `.git-blame-ignore-revs`). Templates reference scripts and
  stylesheets through `asset_url()`, which versions each URL by the file's
  content hash, replacing hand-bumped `?v=N` suffixes. The unit gate now also
  checks that `docs/routes.md` matches the URL map and that the release
  version agrees across its five files. No behaviour change.
- **Single sources of truth for workers, accessors and route
  checks.** Every background worker is declared once in
  `web_interface/tasks/worker_registry.py` (module, entry point, Cloud Tasks
  deadline, retry safety, launch surfaces); the nine tables that used to repeat
  those facts, and every chained link's deadline, derive from it, and the
  `fyp` library no longer holds the web app's worker script paths. Shared
  helpers replace copied code: `fyp.core.runtime` (config, labels, Cloud Run
  detection, graceful stop), `VIDEO_VIEW_TYPES` for the play/observe pair,
  the scrapers' download-and-store steps, the stub-login test client, and one
  study-parameter check for the analysis endpoints. No behaviour change;
  verified by before/after snapshots of the worker wiring and of every
  route's anonymous and missing-/denied-study responses.
- **Module boundaries.** `web_interface/` is organised into
  packages: `routes/` (the HTTP surface only), `services/`, `auth/` (accounts
  and access control), `tasks/` (worker registry, launch, status, logs and the
  Cloud Tasks runtime, which used to live in a route module), `workers/` (one
  module per background worker) and `integrations/` (email, Slack); a unit
  test keeps services, tasks and workers from importing route modules. The
  `data_service.py` and `routes/management_routes.py` re-export facades are
  gone. Oversized modules are split along their seams: the Sessions, account
  and Explore routes; in `fyp`, `scrape`, `session_explorer` (now the
  `fyp.analysis.sessions` package), `machine_annotation`, `organize_datasets`
  (the `fyp.analysis.datasets` package) and `ingest/base`, each of which still
  re-exports the names that moved; and the 9,400-line Data Pipeline script
  and `main.js`'s worker controls. `fyp/core` no longer reaches into
  `fyp.annotation` for the var-schema vocabulary, and ingest-only code (the
  structure sentinel, the AIO donation fetch, time-zone inference) lives in
  `fyp/ingest`. 67 CSS rules that could never match are removed. Local worker
  commands change form: `python -m web_interface.workers.run_queue_scraper
  --platform youtube` replaces `python web_interface/run_queue_scraper.py`.
  No behaviour change: every moved definition was checked AST-identical to
  the original, and the var-schema hash is unchanged.
- **Unused research analyses moved to `fyp/analysis/experimental/`**
  (niche detection from annotation text, within-session profiling, sequence
  modelling); dead functions and two unused images were removed.
- **Tests that could not fail now can.** 34 checks in the ab_eval
  and var-schema tests only printed their result; eleven test files ran no
  test under pytest; one golden test was missing from the safety-net runner.
  All now run and pass, guarded by a runner-coverage test. Fourteen scratch
  scripts named like tests are deleted.

## [0.3.0] — 2026-09-10

The automation release: enrichment of a collection now runs itself — an armed
plan scrapes, annotates and consolidates in cycles until a stated target is
met, with a panel that sizes and narrates the work and a history that records
it — and starting any Dataset Assembly card starts a dependency-pruned
refresh run, drawn as a Gantt. Around that, the analysis refresh got several
times faster at the corpus's current scale, uploads are stored under
generated names so a same-named file can never clobber another, and CI is
green again after nine days red.

### Added

- **Refresh runs.** Starting *any* Dataset Assembly card — not only the
  consolidation — starts a *refresh run*: the steps that read what it writes
  are planned as its dependents, and each is dispatched only when an upstream
  step reports that something actually changed (embeddings written, videos
  that moved niche, study datasets rebuilt; a missing signal always runs).
  The graph and its predicates live in one registry
  (`services/refresh_pipeline.py`) instead of four literals kept in sync by
  comment. A start dialog says what the run will do; the run is recorded in
  `process_stats["refresh_pipeline"]` and drawn as a wall-clock Gantt above
  the cards (every step every run, unplanned ones greyed, skipped ones
  saying why, each bar's hover naming the scope it ran with), the transport
  controls are coloured and an armed run is shown, and only one run happens
  at a time. The run's **scope is what the consolidation touched** — its
  affected studies and collections — and that scope wins even when the
  semantic map moved videos between niches (widening every run whenever the
  map moved was tried and reverted: a warm-started rebuild moves a couple of
  percent of the corpus on almost every run).
- **Download CSV on Admin → Active Users.** One row per active account,
  24 flat columns — role, raw ISO dates, origin, the full participant
  profile and collection/annotation counts — exported regardless of the
  search box or participant toggle, with a UTF-8 BOM and formula-safe cells
  so it opens cleanly in Excel, dated by the viewer's own calendar day.
- **Analysis-ready sessions.** The Edit Collections enrichment panel counts
  the collection's sessions the Sessions tab can work with (a sitting of at
  least the tab's minimum plays with every video annotated or failed for
  good), now and after the plan, beside its analysis-ready days.
- **Enrichment History.** One durable, high-level record of what the
  enrichment machinery did, newest first: plans armed, paused or parked (and
  why), scrape queues built from a study, queues emptied, a queue handed to
  a worker split into the armed plans' own slices and everything else, and
  every scraper, annotator, consolidation and analysis refresh that finished
  with its totals — written by the supervisor, the queue endpoints, the
  process starter and the workers' terminal exits into a bounded ring
  (`cache/enrichment_journal.json`). Shown as a card on Dataset Assembly
  (with a collection filter) and, per collection, under a *History*
  disclosure in the Edit Collections panel. Worker logs keep only their
  last few runs and the supervisor's own log is flushed by its hourly
  heartbeat; this keeps weeks.
- **A queue check before a cycle starts.** The platform scrape queue and
  the annotation queue are one file each for the whole site, and the loop
  drains them before it can do its own work — so *Arm*, *Resume* and *Run
  a cycle now* first ask the server what the queues hold; when any of it is
  not the collection's own, a dialog shows how many videos, which
  collections they belong to and the annotation cost, and offers to drain
  them first or empty them now. The Scrape and Annotation pages also say
  which armed plan will drain a queue on its next tick, and *Empty Queue*
  now confirms, naming any armed plan whose current slice it would drop.
- **Automatic per-collection enrichment (the supervisor loop).** An armed
  collection scrapes and annotates itself unattended: a conductor worker
  (`enrichment_supervisor`) ticks one action at a time — start a queue
  worker, consolidate, hand newly scraped items to annotation, or cut the
  next slice — triggered by worker completions, consolidations, and an
  hourly heartbeat, behind a site-wide admin switch that ships off. Slices
  combine two whole-day strategies: a recent-days *deep dive* and a capped
  *spread* sampled backwards through the months.
- **Annotation target.** A plan's goal is a state — "this many unique videos
  annotated" — not a spend meter: work done outside the plan counts toward
  it, nothing is paid for twice, and a finished plan is continued by raising
  the target. The scraped-but-unannotated backlog is always annotated first,
  bounded by the target.
- **The enrichment panel** (Edit Collections modal): per-day activity chart
  stacked by enrichment state with a live plan-estimate line, a zoned
  coverage bar with the target marked on it, three full-width sliders
  (the annotation target, log-scaled; the balance between the deep dive and
  the random daily sample; and the sample's items per sampled day) with a
  readout translating the target into items, cost (the active backend's
  pricing and model) and time, an amber warning when the settings cannot
  reach the chosen target, and an *Auto enrichment* state column in the
  collections table.
- **Tick outcome reporting.** "Run a cycle now" polls the supervisor's
  status and reports what the tick actually decided, instead of only that it
  was dispatched.
- **Cross-run retry budget for scrape queues.** An item whose failures keep
  being classified transient is no longer retried forever: after two scraper
  runs in which the queue as a whole made no progress, the stuck items are
  recorded as permanently failed and pruned, so the queue always drains and
  the enrichment supervisor's no-drain guard no longer parks armed plans
  over a handful of unfetchable videos. Storm and circuit-breaker aborts
  never charge the budget — those verdicts implicate the scraper, not the
  items. TikTok's "No video formats found" (a removed video or missed photo
  post) is also now classified permanent outright.

### Changed

- **Uploads are stored under generated names; display IDs name one
  collection each.** Every TikTok export is called `user_data_tiktok.json`,
  and on 2026-09-06 a participant's upload was silently skipped as "already
  processed" and overwrote an older test collection's raw file. A raw
  upload's stored filename and its collection id are now generated
  (`fyp/ingest/raw_names.py`); the browser's filename survives only as
  provenance and as the default display ID, made unique with a ` (2)`
  suffix. Raw locations and the archive are append-only at the storage
  layer, the ingester reports a pending entry whose name is taken instead of
  skipping it, and an explicit collection id may append to an existing
  collection only under the same account. Renaming a collection onto a name
  another one answers to (its display ID or its collection id, case and
  spacing ignored) is refused and the modal says who holds it; pre-existing
  duplicates carry a *duplicate* pill in Edit Collections and the study
  picker and a line in the daily ops report, and are never renamed behind
  the operator's back.
- **The structure sentinel accepts what a donor chose to donate.** A whole
  section a file leaves out — a category unticked in TikTok's export, a
  section pruned in the browser review, an empty list, an absent zip member
  — is the uploader's choice: noted as withheld on the ledger entry, never a
  finding. A quarantine now needs a change *inside* a section the file
  contains (a known field gone from a present record, a path back with
  another type). Two of the uploads that stalled on 2026-09-07 had been
  quarantined for sections their donors simply had not given.
- **The random daily sample takes whole viewing sessions.** Within each day
  it samples (and in the deep dive's partial last day), the enrichment
  planner takes the day's candidate sessions whole — the session that
  crosses the per-day cap included — and only then single videos, because a
  scattering of single items never adds up to a session anyone can analyse.
  Ready sessions therefore build up across the whole history, not only
  inside the deep-dive window. "Process A / spread" is called the **random
  daily sample** everywhere in the UI and the history; its cap is *Items
  per sampled day*. The estimate line under the sliders follows the
  planner's own rules (a Python re-implementation on a live collection
  agreed with every figure), charging failed-for-good videos against a
  day's cap and drawing days in the planner's own salted order.
- **The enrichment panel was rebuilt around three sliders.** Target, balance
  and items per sampled day run the full width with their values on the
  label line; the earliest date is set on the daily chart itself (a
  draggable start handle, day steppers, *Full history*); the days-per-month
  the sample takes is **derived from the target** rather than asked for
  (two quantity knobs had to agree or one won silently, and a plan idled
  short by construction); the items-per-cycle knob and the *Advanced*
  disclosure are gone. A line under the sliders says what the settings add
  up to — analysis-ready days, deep-dive days and analysis-ready sessions,
  now and after the plan. The time estimate is measured from the
  collection's own recent scrapes, annotation batches and consolidations in
  the enrichment history (a 1,289-video cycle that took 42 min is modelled
  at 44), falling back to the Hub's typical figures until it has runs of its
  own. Arming stamps the run's starting line and a **run meter** reports
  the run — annotated when armed, now, target, how far back each half has
  walked; a finished run's meter stands still at the target it ended with
  while the operator prepares the next one.
- **The Edit Collection modal saves itself.** For one collection there is no
  Save button: a tag tick, an account pick and Hide Collection write on
  change, and the title bar says *Saving…* then *Saved*; the display ID
  commits on blur or Enter. Plan settings autosave too, but only once a plan
  exists — opening the modal prefills a suggested target, and writing that
  would have armed every collection an operator looked at. The multi-
  collection edit keeps an explicit *Apply*. The top block is now
  *Collection settings* (Display ID, User account, Tags, Hide Collection),
  the title bar is sticky with the close button on it, and *Collection
  details* is a closed disclosure so opening the modal no longer costs a
  persona request.
- **A plan stays Running until its last videos are consolidated.** A plan
  with nothing more to scrape used to close in the very tick that handed
  its last batch to the annotator, so its history read "Idle" seconds
  before "Annotator started" and the panel said "Idle · annotating now" for
  half an hour. It now reads *finishing* while any of its videos are queued
  for, or inside, an annotation job, and turns Idle when the owed
  consolidation completes (bounded, so a stale claim cannot hold it open).
- **The semantic map is warm-started.** Rebuilding the niche map re-ran
  k-means from a fresh start every time, so appending 97 vectors to 620,000
  redrew the boundaries enough that 60 of 150 niches lost their names and
  were re-named through Gemini — 244 s of a 466 s run, for no real change.
  The clustering now seeds from the previous build's niches (each old
  niche's members averaged in the current PCA space), so an append refines
  the old partition, niche identity is stable across rebuilds and the
  naming pass is skipped; *reset labels* is the cold-start escape hatch for
  a corpus that has genuinely drifted.
- **A sessions refresh after an annotation batch re-segments only the
  collections the batch touched.** Any enrichment change used to rebuild
  every covered collection (~8 min for 50 annotations), because the
  per-collection staleness fingerprint cannot see enrichment. The embedding
  shards are append-only, so when the previously recorded shards are all
  still present the new vectors and the annotation rows past the last
  build's watermark name exactly the changed items; only their collections
  are refreshed, as a merge. A rewritten shard, a build predating the
  recorded shard set, or more than 5 % of the corpus appended since the
  last full build falls back to a full rebuild.
- **The analysis refresh got faster at the corpus scale it now runs at.**
  Timelines batches run on a forked process pool (the thread pool was
  GIL-bound, 786 s → 99 s), consolidation folds only the new batch files
  into the consolidated frames instead of rebuilding from every file
  (855 s → 42 s on a scrape fold, with a weekly shadow verification against
  the full rebuild), the recode loads each enrichment blob once per run,
  and the sessions refresh segments on a forked pool inside each chain link
  (a full rebuild 40 → 7.4 min).
- **A comment's video is inferred, and the tooltip says so.** TikTok's
  export gives a comment no video ID — only a time and the text — so the
  video a comment row is shown against is the play on screen at that moment
  (the preceding play within 180 s). The caveat is in the field's own
  description, so every surface that reads it carries it.
- **The study editor's design report has a fixed slot** beside the study
  name, so the mosaic, chart and collection list no longer jump when the
  report arrives or clears, and the first study opened after a data change
  explains that it is waiting for the corpus preview cells to build rather
  than showing three silent spinners.
- **The daily ops report reads the structure review queue and the scrape
  failure rate**, not their leftovers. A verdict keeps its entry as
  `approved` for ever, so the report said "Action needed" for a review that
  was done and sent the reader to an empty panel; it now reads the same
  queue the panel does. "New scrape-failure files (24h)" went yellow on a
  file that was the day's failures merged into one ledger — a rewrite, not
  new failures — while dead, private and removed posts are a standing
  ~14 % of every queue; it is now a rate graded from the scraper's own
  journal, Watch only when a platform's day or a 50+-attempt run fails over
  30 %.
- **No more tiny annotation batches.** A Gemini batch job costs about eight
  minutes of turnaround however small it is, so the loop no longer starts
  one for fewer than 500 videos while more scrapes are on their way — the
  queued videos wait for the next handoff and go in one job (never longer
  than 45 minutes, and never when nothing more is coming). The plan's last
  cycle is also more often genuinely the last: the target clamp now counts
  videos already queued for annotation, scrapes carry a 5 % margin, and the
  handoff allows for the ~2 % of annotations that fail, so a plan is not
  left a few dozen short with a whole extra cycle to cover them.
- **The automatic-enrichment messages speak the operator's language.** The
  queue notes, the queue dialog, the Dataset Assembly banner, the panel's
  status strip and tooltips, and every Enrichment History line now use the
  hub's own words — scrape, annotate, consolidate, queue, cycle, plan — in
  place of engineering shorthand ("the loop drains this queue on its next
  tick", "handed to annotation", "results folded in", "slice").
- **Auto cycle sizing reaches the target in fewer cycles.** A cycle is now
  sized for the plan's expected *yield* (scrape success × annotation
  success, measured from its own recent runs), so what comes back annotated
  meets the target instead of falling a few percent short and costing a
  trailing cycle; whatever the spread cannot spend the deep dive walks on
  with (and vice versa) instead of being discarded; the last slice may buy
  part of a day, with the cursor left on that day; and the cap is one
  annotation job (2,000) — the size the scraper can feed during a job's
  turnaround — rather than four. On the 2026-09-05 run this is two cycles
  instead of four, and no orphaned scrapes.
- **The enrichment loop overlaps its work.** The supervisor's all-workers busy
  gate became per-lane: the next cycle's scrape now runs while the current
  cycle's annotation batch is still in flight, and the two consolidations at a
  cycle boundary merge into one. The batch annotator keeps up to four Gemini
  Batch jobs in flight concurrently (turnaround is a fixed cost per job, so
  serial jobs wasted whole turnarounds); the handoff skips any video already
  claimed by an in-flight job, so nothing is ever annotated — or paid for —
  twice. The expensive downstream analysis refresh is deferred while a plan
  runs: mid-plan consolidations are core-only and accumulate their impact,
  and the full chain runs once when the loop goes quiet (with a 24-hour
  staleness backstop); the panel notes the deferral. Cycles are sized
  automatically (an *Auto* mode at first, then — from 2026-09-09 — always:
  the items-per-cycle knob is gone) to fill one annotation job without
  overshooting the target. Together these cut a representative 10,000-video
  plan from ~10 h to ~3 h at the same cost.
- **The enrichment panel narrates itself.** The status line moved down beside
  the buttons and now says what the machinery is doing right now — scraping,
  annotating, or consolidating, with the running worker's own progress note
  (server-derived from the worker statuses) — or, when armed and between
  steps, what the next tick will do; it refreshes itself while work is in
  flight. The buttons became state-aware: the primary button reads
  Arm / Pause / Resume as the plan's state dictates (and, since 2026-09-09,
  names the operator's next step — a met target reads *Raise the target to
  arm* and is disabled, Idle with headroom reads plain *Arm*, only *Needs
  attention* reads *Arm again*), settings on an existing plan save
  themselves (the *Save settings* button is gone; before a plan exists, Arm
  is what stores them), and *Run a cycle now* is disabled when there is no
  plan to run or the target is already met — every tooltip, including the
  disabled states' explanations, now lives on a wrapper so it still shows on
  hover.
- **The annotation queue block** leads with the everyday path — target study,
  the queue button, and the failed-attempts checkbox on one row under the
  title — with the re-annotation selection modes folded behind an *Advanced*
  disclosure. A selection other than the default is named beside the
  collapsed link, so a re-annotation run is never armed out of sight.

### Fixed

- **An approval of a quarantined upload did not stick.** Two uploads on
  2026-09-07 were quarantined by the structure sentinel, approved, and never
  ingested: the approval landed while an ingest run held the ledger in
  memory, the run's save wrote the quarantine straight back, and the larger
  file was re-quarantined by the same finding on every later run because
  one learned file cannot move a 20-file baseline. The sentinel now honours
  a stored approval for findings of the kind it covered, `save_ledger`
  merges this run's changes into the stored ledger instead of overwriting
  it, and approving a warn-only verdict no longer deletes the record of an
  already-ingested file.
- **A dead video was re-queued every 25 seconds.** A scrape batch in which
  every video failed permanently returned before the failed-scrapes record
  was written, so consolidation never marked them failed and the planner
  re-cut the same video into a one-item slice on every tick. The record is
  now written first. Separately, the annotation lane's no-drain guard
  counted ticks on which it had deliberately held a small queue, and parked
  every armed plan after three; the hold is decided first and clears the
  strikes.
- **A plan's tail shrank into a trail of one-video cycles** (134, 51, 59,
  24 … 3, 1, 1, 1 videos on 2026-09-08, each a full scrape–consolidate
  cycle). A slice is never smaller than 200 videos while the plan still
  needs anything, so a plan ends in one cycle and may finish at most 200
  videos past its target.
- **A light viewer's collection was out of reach.** The planner skipped
  every day under the ten-video floor for the deep dive as well as the
  random daily sample, so a donor who watches one or two videos most days
  had most of their collection unreachable (251 videos over 124 days; the
  plan bought 46 and went Idle). The floor belongs to the sample only — a
  one-video day is still a session. New plans also default to automatic
  cycle sizing as intended (the default was never applied), and arming an
  Idle plan again restarts its walk from the newest day instead of finding
  nothing where the last walk ended.
- **An "Everyone & Me" study drew a comb of hairlines for a histogram.**
  A composed study's explorer metadata is base ∪ overlay merged
  generically, which interleaved two histograms' parallel arrays (bin
  centres against heights, tick positions against labels); the base's
  arrays now stand in, flagged provisional, until the filter endpoint
  recomputes the real distribution. Its filter lists also dropped the
  owner's own values — including their own collection id, the one filter
  the study exists for — and the metadata endpoint cold-built and *saved*
  an artifact under the composed name that nothing could ever invalidate;
  both fixed, and a composed study now saves nothing.
- **A healthy enrichment plan was parked after three productive cycles.**
  The handoff reset the plan's stall counter, but the boundary tick's
  planning step read the plan entry snapshotted before the handoff and
  wrote the stale count plus one back over the reset, so the counter climbed
  by one every cycle regardless of progress; the fourth cycle stopped with
  "no scrape progress in 3 cycles". The planning step now reloads the entry
  immediately before its read-modify-write.
- **An Auto-sized plan that reached its target exactly stayed "Running" for
  ever.** The auto sizing returned "nothing to cut" for a met target as well
  as for pending work, and only the pending case was handled; the plan now
  goes Idle (and notifies its owner) the moment the target is met.
- **Arming did not start anything.** A slice cut outside the cycle boundary
  waited for the next trigger before the scraper was started, and with no
  worker running that trigger was the hourly heartbeat — 58 minutes from
  Arm to the first scrape on 2026-09-05. Arm now runs one tick at once, and
  a tick that cuts a slice starts the scraper in the same breath.
- **The Refresh Pipeline chart ignored the loop's own consolidations.** A
  consolidation started by automatic enrichment left no run record, so the
  chart kept showing whichever run came before. They are now recorded as
  consolidate-only runs, exactly like a manual consolidation with the
  refresh box unticked.
- **Worker run logs showed a run twice, one copy "interrupted".** Every
  dispatcher created the Cloud Task first and opened the run log second; a
  hot task runner picked the task up within ~200 ms — before that write
  landed — so the worker found nothing to adopt and opened its own record,
  and the dispatcher's record then marked it "interrupted". Only one job
  ever ran. The run log is now opened before the task is created (and
  closed as failed if the dispatch is refused), at every dispatch site.
- **A plan's last batch waited for the heartbeat to be consolidated.** A
  worker's completion only ticked the loop while a plan was armed, so a
  batch that finished after its plan went Idle sat unconsolidated — and the
  Dataset Assembly page asked for a manual Consolidate — until the hourly
  heartbeat settled it. Completions now tick the loop while it owes a
  consolidation or its deferred refresh, and the page's banner says the loop
  has it in hand.
- **The history's "queued elsewhere" split read the tick's stale snapshot**
  on the boundary tick and reported the plan's own freshly cut slice as
  someone else's; it now reads the ledger.
- **Results from a job the loop started were stranded when its plan stopped
  first.** An annotation batch that finished after its plan was parked had
  no armed plan left to consolidate it, and the deferred analysis refresh
  ran without it. The loop now records a consolidation as owed whenever it
  starts a scraper or annotator, and settles that debt on its next tick even
  with nothing armed.
- **Queueing videos for annotation crashed on any study with a missing video
  duration** ("float() argument must be a string or a real number, not
  'NAType'"): study frames load with the pyarrow dtype backend, so an absent
  duration is `pd.NA`, which the shared annotation predicate fed straight to
  a `float64` Series constructor. One such video failed the whole enqueue.
- Modal close buttons kept their hover colour on the light theme (it was
  hard-coded white).
- Study state remembered per account instead of one browser-wide key, and
  derived study keys are no longer persisted into `studies.json`.

### Internal

- **CI had been red since 2026-09-01.** pytest's `testpaths` is
  `tests/unit`, so the golden suite runs only through
  `tests/golden/run_safety_net.py`; a refactor of the batch annotator's
  submit/poll phases orphaned `test_batch_worker.py` there and every push to
  main failed until the test was rewritten against the job table on
  2026-09-09.
- **The build context no longer carries a worktree's `.git` or the pytest
  cache.** A git worktree's `.git` is a file (a `gitdir:` pointer), which
  the `.git/` pattern never matched, so builds submitted from a worktree
  baked a local path into the image. Both `.dockerignore` and
  `.gcloudignore` now list bare `.git` and `.pytest_cache/`; note that
  `.gcloudignore` is the only filter that reaches Cloud Build, since it
  excludes `.dockerignore` itself.
- Every Cloud Tasks dispatch carries an explicit deadline capped at the
  service's 30-minute maximum (a 3600 s deadline is a 400 at task
  creation), and queue delivery attempts are logged.

## [0.2.0] — 2026-08-27

The participant release: donors get a first-class surface of their own —
self-serve upload with in-browser review, their own persona and studies, and
self-service withdrawal — alongside operational and public-visibility work.

### Added

- **Auto-managed participant studies ("Just Me" / "Everyone & Me").** Every
  user who owns donated collections gets two system studies, kept in sync
  automatically when their collections are ingested, re-linked, or deleted.
  Provisioning is lazy: the pair is first created when the owner actually
  logs in (a cheap idempotent check on every login) — donation-linked
  accounts that never log in (placeholders, participants minted from AIO
  records) get no studies built for them, while an existing pair keeps being
  reconciled regardless. *Just Me* covers only their own collections and is built like any
  other (small) study, but refreshes only when that user's collections change
  — never in the all-studies refresh sweeps. *Everyone & Me* combines their
  collections with the site default study and stores no dataset at all: its
  frame is composed at load time from the default study's dataset plus the
  Just Me dataset (the user's own rows win where a collection appears in
  both), and its PCA/correlations/methods views serve the default study's
  artifacts. Both are shared with exactly their owner (`USER_ACCESS` by
  username), appear in the study picker under their display names, and are
  read-only everywhere: the save/rename endpoints refuse them, the `__` name
  prefix is reserved, the boot access migration skips them, and the
  default-study picker excludes them. The Define Studies table hides them
  behind a "Show participant studies" toggle. Study listings now answer
  artifact-existence from a single cache listing instead of one storage probe
  per study.

- **Default study (Admin → Site Settings).** A new subsection picks one study
  as the site-wide default. That study becomes readable by every role
  regardless of its own Access list, and it is the study the Hub opens on for
  users who have not chosen one themselves (a user's own last selection still
  wins). Setting it back to *None* removes the every-role sharing again — the
  study's Access list is never edited. With no default set, or one naming a
  study that has since been deleted, the previous behaviour applies unchanged:
  users see only the studies shared with them and the Hub opens on the first
  of those. Renaming the default study carries the setting across.

- **Collections belong to user accounts; demographics live on the account,
  not the collection.** Each collection can be linked to one user account
  (n-to-1). The link is set at upload (a "Participant account" picker in the
  upload modal), written automatically at AIO ingest from the donation's
  participant record (matched by email to an existing account, else a
  passwordless *participant* account under that email, else a placeholder
  `p-N@<[site].participant_placeholder_domain>` account for donations with
  demographics but no email), and changed on Edit Collections (single and
  bulk; "unassigned" is remembered so a later ingest does not re-link).
- **Richer user profile.** Full name, age (number or bracket such as
  "21 - 25"), postcode, country, occupation, TikTok handle and consent to
  contact, editable on My stuff → Profile and by admins on Active users. The
  AIO demographic columns are no longer written to the collections metadata
  parquet; donation-level fields (campaign, donation type, consent) remain.
- Participant accounts have no password until an admin sets one (Reset
  Password), and signing up with that email claims the account instead of
  failing on "User already exists". Placeholder accounts can never log in.
- Active users shows account kind, collection counts and profile; deleting an
  account unassigns its collections by default and can optionally delete
  them (runs the existing collection-delete task); placeholder accounts left
  with no collections are flagged with a one-click cleanup.
- `scripts/migrate_collection_accounts.py` — one-off, idempotent migration
  of existing collections (dry run by default; refuses to apply unless the
  configured storage is GCS, snapshots first, writes a report).

- **My Collections (My stuff).** A participant-facing page over the user's own
  donated collections only, including "Your short-video persona" — a profile
  computed exclusively from their own donated data, with per-collection
  checkboxes to combine platforms into one cross-platform persona.
- **Self-serve donation upload with browser-side review.** Participants parse
  their platform export in the browser, review and prune it *before* anything
  is uploaded, and get an instant persona preview of what they are about to
  share. Per-platform how-to guides walk through requesting the export from
  TikTok, Instagram and YouTube.
- **Participant-initiated withdrawal.** A participant can withdraw a processed
  donation themselves; withdrawn donations are restorable for 30 days before
  they are gone for good.
- **Participant recruitment funnel.** A /participate/start wizard leads from
  interest to a working account, signup gains a terms-of-use checkbox, and a
  guided tour of a demo collection greets new participants; the participate
  copy now speaks to all three platforms rather than TikTok alone.
- **Daily ops report.** A background worker compiles a daily operational
  report with an AI-written assessment, emails a copy, and surfaces it under
  Admin → System.
- **SEO for the public pages.** Canonical host handling, `robots.txt`,
  `sitemap.xml` and structured data so the public mini-site is actually
  indexable.

### Changed

- **Edit Collections shows scraped/annotated coverage.** The share of each
  collection's viewing activities whose video is scraped and annotated — the
  same figure a participant reads on their own My Collections page — is now a
  column in the admin table. It arrives on its own request (the listing reads
  the small metadata table; coverage needs a scan of the activity parquet), so
  the table still renders at metadata speed and the column fills a moment
  later. Both tables now compute it from one shared implementation. To make
  room, the table drops **Last Event** (still in the collection's edit modal,
  next to First Event) and renders its two remaining date columns with a
  two-digit year, with the full date on hover and still searchable by the
  four-digit one.
- **FAQ and menus reworked.** The FAQ is restructured around its four
  audiences (participants, researchers, students, operators), My stuff gains
  an Information menu section, and the menu ordering plus the My Studies,
  profile and Active Users pages were tidied along the way.
- Participant first-batch auto-queueing shipped disabled pending a scheduling
  decision, and an annotate-queue ordering hazard is fixed: unscraped items
  are never annotate-queued any more (they only burned as failed) — the
  scrape→annotate handoff now happens at consolidation.

### Removed

- **The synthetic demo-dataset feature.** The generator, its admin worker,
  the `TikTokDemoCollection` ingestion class, the `demo_raw` upload location
  and the study `SYNTHETIC` flag are gone; the 0.1.0 notes below describe it
  as it was. The guided tour's demo collection is a real collection picked
  under Admin → Site Settings instead.

### Security

- **New user signups now require admin approval by default.** A fresh install
  previously shipped `new_user_admin_approval_required = false`, so on any
  hosted instance a stranger who found the URL could self-register into an
  immediately active account — and on an instance whose studies grant access
  to the default role, that account could read donated participant data. New
  signups now land unapproved and the oldest admin is notified. This changes
  only the fallback: an instance that already stores an explicit value keeps
  it, and the first admin is still created at first boot with a one-time
  console password rather than through the signup route, so no install can be
  locked out. Operators who want open registration can turn the setting off
  under Admin → Site Settings.
- `docs/installation.md` and `SECURITY.md` now describe how signup approval,
  the default new-user role and a study's `USER_ACCESS` compose to decide who
  can read a corpus — the three have to be checked together.

### Fixed

- The Admin → New Users page pointed at a "General" sub-page that no longer
  exists under that name; it now names **Site Settings**.
- Three unit-test files that had drifted from the code they cover were
  repaired; the `stale` test marker bucket is now empty.

### Internal

- `.gitignore` now ignores all of `.claude/` rather than only
  `.claude/launch.json`. Both files in that directory can carry live API keys,
  and `settings.local.json` was previously covered only by a machine-global
  ignore, which does not travel with the repository.

## [0.1.0] — 2026-08-18

### Added

**Ingestion.** Parsing of "Download Your Data" exports into a single
platform-agnostic activity table (one row per play, like, comment, share or
save): TikTok data captures, TikTok/Instagram/YouTube zipped donation
exports, Zeeschuimer browser captures, and a synthetic demo source. Adding a
platform is one ingestion class, which self-registers its upload location and
inherits the manifest, dedup, ledger and finalisation machinery. Engagement
events are folded onto the play rows they belong to, per-donor timezone
overrides are honoured, and a per-file intake report records rows read, rows
kept, and plain-language drop reasons.

**Enrichment.** Per-platform scrapers (TikTok, Instagram, YouTube) built on a
common base class with throttling, rate-limit and bot-wall detection,
circuit breakers, permanent/transient storm guards, per-platform queues and
cookie handling. Photo and carousel posts are assembled into slideshow media
with their audio track. Donated item metadata is retained as a
lowest-precedence enrichment fallback for items that cannot be scraped.

**Annotation.** Structured multimodal LLM annotation of item media across
four interchangeable backends — hosted Gemini, hosted Qwen, and local
Qwen3-Omni or MiniCPM-o — selectable as an administrative setting, plus
config-declared backend variants for pinning model versions. Batch mode is
available on Gemini. Prompt and response schema are generated from a
declarative contract rather than hand-maintained.

**Provenance.** Four declarative TOML contracts own the entire variable
schema (activity, scrape, annotation, merge-derived), each with a version
registry that stamps every row with the hash-identified contract version that
produced it. Superseded fields remain readable as "legacy". Model identity and
generation parameters are hashed into the annotation version, so changing
models forks a new version rather than mixing incomparable labels. Every study
emits a methods and provenance note recording its filters, sample sizes and
active contract versions.

**Validation.** An A/B evaluation harness that re-annotates a fixed set under
several prompt, model or backend arms and reports per-variable agreement; a
human-coding workflow with invitations, blind coding, intercoder reliability
(Cohen's kappa) against each machine arm, and blind pairwise preference votes.

**Analysis.** PCA and distance metrics, ANOVA and PERMANOVA, timeline metrics,
within-session profiling, viewing-session and binge-episode detection,
sequence-window analysis, and dense semantic embeddings clustered into
data-driven micro-genres with a 2D map, per-video typicality and niche
isolation measures, and per-collection trajectory overlays.

**Web interface.** Flask dashboard with role-based access control over data
exploration, per-video analysis, correlations with a statistical-rigor layer,
timelines, semantic space, sessions, and administration. Background work runs
as local subprocesses or Google Cloud Tasks against the same worker code, with
durable per-process run logs.

**Safety nets.** A structure sentinel that learns each platform's export
structure and per-file sanity statistics and quarantines deviating uploads for
human review; a golden regression suite that replays saved raw LLM responses
through the parsing pipeline at zero API cost; and a synthetic demo-dataset
generator so the Hub can be installed and exercised end to end without
participant data.

**Project.** MIT license, citation metadata, contributor guide, security
policy, ethics and data-handling documentation, continuous
integration, and a `scripts/verify.sh` gate combining lint, unit tests, the
import-cycle and schema-hash guards, the golden suite, and an app import smoke
test.

[Unreleased]: https://github.com/pwikstrom/foryou-research/compare/v0.7.1...HEAD
[0.7.1]: https://github.com/pwikstrom/foryou-research/releases/tag/v0.7.1
[0.7.0]: https://github.com/pwikstrom/foryou-research/releases/tag/v0.7.0
[0.6.3]: https://github.com/pwikstrom/foryou-research/releases/tag/v0.6.3
[0.6.2]: https://github.com/pwikstrom/foryou-research/releases/tag/v0.6.2
[0.6.1]: https://github.com/pwikstrom/foryou-research/releases/tag/v0.6.1
[0.6.0]: https://github.com/pwikstrom/foryou-research/releases/tag/v0.6.0
[0.5.0]: https://github.com/pwikstrom/foryou-research/releases/tag/v0.5.0
[0.4.1]: https://github.com/pwikstrom/foryou-research/releases/tag/v0.4.1
[0.4.0]: https://github.com/pwikstrom/foryou-research/releases/tag/v0.4.0
[0.3.0]: https://github.com/pwikstrom/foryou-research/releases/tag/v0.3.0
[0.2.0]: https://github.com/pwikstrom/foryou-research/releases/tag/v0.2.0
[0.1.0]: https://github.com/pwikstrom/foryou-research/releases/tag/v0.1.0
