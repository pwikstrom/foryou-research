# 0031. Extracted fields for videos annotated elsewhere, made in the cloud

Date: 2026-12-08

## Context

The annotation pass makes the extracted fields (stills, soundtrack, picture
and sound vectors; [decision 0030](0030-extracted-fields-in-the-annotation-contract.md))
only where it holds the video file. Bulk annotation goes to Gemini's batch
service, where Google annotates on its own machines and the Hub never holds
the file, and most annotated videos were annotated before the fields existed.
Without another route those videos would never get picture and sound.

Three routes were weighed for the roughly 800,000 videos annotated so far
(December 2026): list them on the second machine (each video downloaded from
the bucket once, about 5 TB), have a new local model code them all again
(the second machine's own long run), or run the tools in the cloud beside the
videos. A test on 200 videos measured the cloud at about USD 0.38 to 0.46 per
thousand videos on 2 processors, cheaper than the downloads, and leaving the
second machine free for coding.

The same test found the cloud's sound vectors close to the second machine's
but not equal for short videos (lowest similarity 0.86). The likeliest cause
was the version of ffmpeg, the program that reads the picture and sound: the
cloud had Debian's 7.1, the second machine Homebrew's 9.0.2.

## Decision

- **A Cloud Run job beside the videos** (`web_interface/workers/extraction_job.py`)
  makes the extracted fields of every successfully annotated video that lacks
  them, at the contract's current versions. Each task takes its own share of
  the videos, split by a checksum of the id, and stores rows every 500 videos;
  running the job again carries on where it stopped. Rows say
  `machine = cloud`.
- **The same tools, the same versions.** The job's image
  (`Dockerfile.extraction`) is the Hub's base image plus the tools in a
  Python of their own with the second machine's library versions
  (`requirements-extraction.txt`), the two models at the same revisions, and
  ffmpeg at the second machine's version, compiled from the same source file
  (checked against the same checksum). The tools run on the processors.
- **The stills and soundtrack go to the second machine.** The job keeps none
  itself (`[extraction] send_raw`). Each file waits in the bucket under
  `extracted/sent/` until the machine with `[extraction] collect_sent`
  moves it to its own raw folder; it is removed from the bucket only once it
  is in place with the right size. The row says `raw_where = sent`, and
  reading such a file looks in the collecting machine's raw folder first, then
  in the bucket. So all raw files end up on one machine, as decided in 0030,
  and the bucket holds them only in passing.
- **The second machine's ffmpeg is held at its version** (`brew pin ffmpeg`),
  so a Homebrew upgrade cannot move its vectors away from the cloud's.

## Consequences

- Gemini's batch annotations and older videos get picture and sound without
  downloading them anywhere. The job is run by hand for now; running it after
  each Gemini batch comes back is a later step.
- Moving ffmpeg to a new version means changing it in two places: the second
  machine and `Dockerfile.extraction` (version and checksum), and checking
  that both still make the same vectors.
- Sending the stills and soundtrack to the second machine costs Google's
  download charge once (about 0.47 MB a video) and needs room on its disk.
- A video the second machine and the cloud make at the same time gets two
  rows; readers take the newest, so nothing breaks.
