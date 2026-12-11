# 0033. Text, picture and sound in one vector per video

Date: 2026-12-11

## Context

The Hub places videos by one vector each, embedded from a text the annotating
model wrote about the video. Since decision 0030 every annotated video also
has a picture vector (SigLIP 2, from its stills) and a sound vector (CLAP, from
its soundtrack), which need no annotating model. Tests on about 21,000 videos
coded by two annotating models (December 2026) found that a text with type of
story taken out and the caption's words added ("b1e1") moves a video less when
the annotating model changes, and that joining it with picture and sound at
shares of 80, 10 and 10 per cent keeps the grouping by content and brings
videos that share a sound closer together. People's judgements of which
videos are alike may later move the shares.

## Decision

- **A second text.** `"b1e1"` is the nine-line text with type of story taken
  out of the Activity line and a Caption line added. It is embedded and
  corrected like any text.
- **A mix is a text of its own.** `"b1e1mix"` is not embedded from words: each
  of its vectors joins the video's corrected `"b1e1"` vector with its picture
  and sound vectors. Each part is centred on a fixed centre and scaled to
  length 1, multiplied by the square root of its share
  (`[embedding] picture_share` and `sound_share`, 0.1 each by default; the
  text gets the rest), and the three are put side by side. The dot product of
  two mix vectors is then the shares' weighted average of the parts'
  similarities. A part a video lacks is zeros.
- **Stored, not joined on reading.** Mix vectors are written as shards of
  their own, like text vectors, so the readers, the change of text with its
  hold (`read_doc_variant`), the dense store, the map and the sessions use them
  unchanged. The map and the sessions notice changes by the stored files and
  update only what is new; a join made only on reading would change a video's
  vector without a new file when its picture or sound arrived late.
- **Made again from stored vectors.** Each mix row records the text row, the
  parts and their versions, and the shares, centres and corrections it was
  made from. When any of them changes, the video's mix vector is made again,
  with no model call: changing a share costs minutes of computing, not
  embedding.
- **A compact copy of picture and sound.** The embeddings refresh copies the
  picture and sound vectors of each annotation rows file once into
  `picture_sound__*.parquet` beside the rows files, so the mix never reads
  the rows files again. The mix waits until every rows file is copied.
- **Order.** Setting `doc_variant = "b1e1mix"` makes the refresh embed
  `"b1e1"` first, then make the mix vectors. Readers switch to the mix once it
  covers the corpus, unless held.

## Consequences

- A mix vector is longer than a text vector (with gemini-embedding-001 at
  1,536 numbers, SigLIP 2 base and CLAP: 2,816), so every step that holds all
  vectors at once needs about 1.8 times the memory.
- The corrections for `"b1e1"` must be fitted and stored before readers move to
  the mix; until then the refresh makes the mix from uncorrected vectors and
  makes it again once they are stored.
- A video still waiting for its picture or sound sits a little apart from the
  others until they arrive.
- Without picture and sound vectors (an install that does not extract them)
  the mix is the text alone.
