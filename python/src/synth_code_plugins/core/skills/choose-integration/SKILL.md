---
name: choose-integration
description: Pick the one pack that would move the current research question forward, or say none fits; offer it once through the owner's approval card.
audience: agent
tools: [enable_pack]
---

# Choose an integration

Use this when the user asks what would help, or when the task in hand matches a row
below. For a routine edit, or when the evidence is already in the session, offer nothing
and keep working.

## 1. Match the goal

| The user wants to | Offer | It needs first |
| --- | --- | --- |
| Watch a run, or compare its candidates on screen | `glyph` | A run that writes a Glyph source |
| Run an agent benchmark and read each trial | `harbor` | A Harbor task or dataset |
| Improve a policy against its own evaluation, with a spend cap | `hillclimb` | A target, an evaluation and a USD cap |
| Run or inspect a containerized environment | `containers` | A task image |
| Work on a question in mathematical economics, with a checked proof | `econ` | The question or the statement to prove |
| Tune a prompt or text with upstream gepa | `gepa-ai` | The text, scored examples and a metric |
| Compile a DSPy program | `dspy` | The program, examples and a metric |

If what it needs first is missing, name the missing thing and stop. Do not offer the pack.

A `hillclimb` run with one worker suits a question where each step depends on the last
result. A swarm suits independent trials that can run side by side, and costs more.

## 2. Offer it once

Say in one sentence what the pack is and what the user gets back. Then:

- For `glyph`, `harbor`, `hillclimb`, `containers` or `econ`, call `enable_pack` with the
  pack. The owner sees an approval card. `already_enabled: true` means there was nothing to
  ask: use the pack.
- For `gepa-ai` or `dspy`, only the owner can switch it on. Say `/plugins` is where.

One offer at a time. Enabling a pack approves nothing else: a launch, a write or spend
asks again.

## 3. Take the answer

- **Approved:** go back to the question you were on and use the pack.
- **Declined, or no answer:** carry on without it. Do not offer the same pack again for
  this task unless the user asks or the task's inputs change.
- **Later** (`status: deferred`): the pack stays off, and it is not a no. Carry on. Call
  `enable_pack` for it again only when the user asks (`again: "owner_asked"`) or the task's
  inputs changed (`again: "inputs_changed"`), and only after the user has written.
- **Refused by the tool:** say the reason it gave. Do not try another pack in its place.

The owner can switch a pack off again in `/plugins`.
