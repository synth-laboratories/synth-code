---
name: synth-dspy
description: Show a DSPy compilation's evaluation progress from its Glyph producer directory.
audience: operator
---

# DSPy compilation

Enable the DSPy pack to mount `dspy-compile` or the compact `dspy-pill`. In the producer's DSPy
environment, import `CompilationTrace` from `synth_code.dspy_callback` and wrap the optimizer
invocation in `with CompilationTrace(path, program_name) as trace` and
`with dspy.context(callbacks=[*dspy.settings.callbacks, trace])`. The trace writes Glyph rows to
the run directory `path` through `synth_code.glyph_progress`; give each concurrent compile its own
directory.

Attach the directory with `synth-code source-feed dspy SOURCE --endpoint GLYPH_DIRECTORY`. The
positional `SOURCE` is the stream id the panel mounts; `--endpoint` is the same directory the
trace writes.

The panel displays the most recent 32 evaluation calls in start order, total ended and active
calls, and the best measured validation percentage across the compile. Selecting an evaluation
reveals its DSPy call ID and elapsed time. A compile with no evaluation callbacks has no measured
best score. This guide is for the owner; core builds and launches a compile with the
`dspy-build` guide.
