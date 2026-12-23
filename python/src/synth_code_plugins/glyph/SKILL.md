---
name: synth-glyph
description: Follow a Glyph run directory or producer file and write progress from research jobs.
audience: operator
---

Follow a Glyph run directory or producer file using the glyph pack. Use glyph-status
for the complete folded board or glyph-pill for ended and planned counts. Mount the
same source and view in the TUI and Rex. Compare the result with
`glyph watch --no-follow RUN_DIRECTORY`. A measured zero is a real value.

Research jobs receive GLYPH_RUN_DIR and GLYPH_RUN_ID. For a script with detailed
progress, open synth_glyph.Writer with that directory and run ID. Declare a
request, start an attempt for that request, then finish the attempt and publish
its judgment. Use a separate writer incarnation for each process.

Read the bundled guides with `/skills read glyph-emit`, `/skills read glyph-sources`,
`/skills read glyph-views`, and `/skills read tui-control`. The glyph-job and
glyph-job-pill views read the source's declarative display spec.
