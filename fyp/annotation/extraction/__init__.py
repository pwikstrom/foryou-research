"""Extracted fields: what the annotation pass takes from the video file itself.

The annotation contract has two kinds of field. Coded fields are answered by
the annotating model; they make its prompt and its answer format, and they
define the annotation version. Extracted fields are taken from the video file
by a fixed tool with fixed settings (stills, the soundtrack, picture and sound
vectors). The contract declares them in ``[[extracted]]``; the model never
sees them, so they never change the annotation version. Each has its own
extraction version instead.

* :mod:`.spec`: reads and checks ``[[extracted]]`` and computes the versions.
* :mod:`.engine`: the tools. Runs in its own process, possibly under another
  Python that has the tools' libraries.
* :mod:`.runner`: starts that process and talks to it.
* :mod:`.store`: where the results are kept, and what each video still needs.
* :mod:`.annotation_pass`: makes the extracted fields inside the annotation
  pass, from the same video file as the coded ones.

Like the rest of ``fyp.annotation``, this package ``__init__`` imports nothing.
"""
