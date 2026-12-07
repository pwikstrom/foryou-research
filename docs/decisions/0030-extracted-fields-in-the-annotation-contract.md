# 0030. Extracted fields in the annotation contract

Date: 2026-12-07

## Context

The Hub learns about a video in two ways. An annotating model watches it and
answers the questions of the annotation contract (the story, the categories,
the scores). Fixed tools can also take things from the video file itself: a
few stills, the soundtrack, and picture and sound vectors made from them. Such
vectors place videos by how they look and sound, not only by what the model
wrote about them. Adding them as a separate step beside the annotation would
mean a second list of videos, a second download of every file and a second
place where the Hub's knowledge about a video is defined.

## Decision

- **The contract stays the single source.** Beside its coded fields
  (`[[fields]]`, answered by the model and turned into its prompt), the
  annotation contract declares extracted fields (`[[extracted]]`): each names
  a fixed tool (`stills`, `soundtrack`, `siglip2`, `clap`) and its settings.
  The model never sees them.
- **Two kinds of version.** The coded fields make the annotation version
  (`av_`) exactly as before, so adding extracted fields changes no existing
  version. Each extracted field has its own version (`ex_`), made from its
  tool, the tool's revision, its settings and the version of the field it is
  made from. A new question for the model remakes no vectors; a new stills
  setting remakes the stills and the vectors made from them.
- **One pass per video.** On a machine that makes them, the annotation pass
  fetches each video once; the tools (in a process of their own, restarted
  after a crash or a stuck video) and the model work on the same file at the
  same time. A failed extraction never fails the coding, and the reverse.
- **Complete means both parts.** With extraction switched on, a video needs
  work until its coded and its extracted fields exist for the current
  versions. A video already coded is fetched for its extracted fields only.
- **Stored like the text vectors.** Rows (vectors, versions, machine, library
  versions, time taken) are only ever added, in the `extracted` location.
- **The stills and soundtrack stay on the machine that made them.** They are
  kept in `[extraction] raw_folder` (or with the Hub's own data on a local
  install) and never put in the bucket, so later tools can run on them
  without fetching the videos again.
- **Checked weekly.** The second machine's weekly drift check makes the same
  videos' vectors again and compares them with the first time.
- **Off by default** (`[extraction] enabled = false`).

## Consequences

- The tools need torch and transformers (and ffmpeg), which the Hub's own
  environment does not have; `[extraction] python` names an interpreter that
  does. The cloud image does not include them, so the hosted annotator makes
  no extracted fields.
- Objects and symbols stay coded. A comparison on 200 videos found the
  model's lists more accurate and more complete than lists made from the
  stills by open tools, which mostly added background things at a real cost.
  A tool can be added later as an extracted field, working on the kept stills.
- The Hub does not yet read the picture and sound vectors.
