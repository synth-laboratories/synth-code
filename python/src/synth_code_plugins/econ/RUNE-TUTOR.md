# Rune tutor in Synth Code

Run `synth-code rune-tutor` to choose a puzzle or `synth-code rune-tutor robot-javelin`
to open one directly. Use the same state, workspace and run flags as your Synth
Code session. The optional matching Econ pack supplies the tutor. The help is
available from the installed CLI.

The coach uses Rune's Pi provider integration with the existing
`openai-codex` subscription and Astra. A fresh Discuss opens Rune's five-part
walkthrough. **T** requests Rune's diagnostic. **B** requests a complete
teach-back. **C** becomes available after a sound and complete reconstruction
and asks a new changed-assumption question. In closed book, the puzzle, earlier
conversation and skill map are hidden. **P** returns to the puzzle. Rune's
provisional mastery judgment uses its own assessment and transfer rules. The
tutorial provides no benchmark or publication credit.

**R** asks Rune to propose a single exact replacement in the local text draft.
**[ / ]** inspect earlier drafts. Saved revisions and transcripts resume by
lesson and participant. Revisions reset affected skill evidence. **F** flags
the previous tutor reply. **H** opens the private transcript. **N** twice
starts a fresh session and preserves the previous snapshots. The original
puzzle remains draft 0.

## Sources

The Rune port carries the actual coach prompt, Pi transport, answer assessments,
skill map limits, feedback and mastery transitions from
`rune-clone/scripts/proof-tutor`. The source hashes are recorded in
[rune_assets/RUNE_SOURCE_SHA256](rune_assets/RUNE_SOURCE_SHA256). It includes the
unmodified [Jane Street Socratic Tutor skill](rune_assets/vendor/socratic-tutor/SKILL.md)
and [MIT license](rune_assets/vendor/LICENSE.md) that Rune pins.

Rune's local proof library used research papers. The three puzzle lessons
are new adaptations of published Jane Street problems. Each lesson keeps links
to its original statement and solution.

- [Robot Javelin](https://www.janestreet.com/puzzles/robot-javelin-index/)
- [Single-Cross](https://www.janestreet.com/puzzles/single-cross-index/)
- [Robot Long Jump](https://www.janestreet.com/puzzles/robot-long-jump-index/)

## Local boundaries

Native Synth Code handles terminal rendering, closed-book visibility, state and
draft storage. The puzzle drafts are plain text. Rune's WebKit interface, PDF
compiler and private manuscript files stay in the original Rune
app. The original inputs stay read-only. Session state is private under
`<Synth Code state>/rune-tutor`. The tutor sends the active puzzle, discussion
and draft to the explicitly invoked subscription coach. It registers no
shared run source. A `persona.md` in the participant's lesson directory is
read by Rune's original coach profile hook.
