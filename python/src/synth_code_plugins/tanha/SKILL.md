---
name: tanha
description: Adopted standards, design contracts and taste. Retrieve them before you design; propose changes, never write them.
audience: operator
---
Run `synth-code tanha retrieve [--family FAMILY]` at the start of a task to print the adopted
standards and taste that apply, with their revision; every read is journaled. To add or change
one, run `synth-code tanha propose FAMILY ID TITLE BODY [--scope user|project] [--supersedes ID]`:
it files an approval card for the owner and writes nothing. Nothing is adopted until the owner
approves; then `synth-code tanha adopt EFFECT` or `synth-code tanha supersede EFFECT` applies
exactly what was approved.

To retire an adopted standard without replacing it, run
`synth-code tanha propose-withdrawal FAMILY ID --scope user|project`. Apply the approved effect
with `synth-code tanha withdraw EFFECT`. Fresh retrieval omits the entry and the memory history
retains its prior revision.
