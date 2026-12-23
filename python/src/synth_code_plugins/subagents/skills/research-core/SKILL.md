---
name: research-core
description: Plan a matched comparison and judge a research result.
audience: agent
tools: [read_file]
---

Read the task contract and baseline receipts with read_file when workspace access is granted.
Define the primary metric, preservation criteria and one falsifiable hypothesis before an edit.
Distinguish observations from causes. If delegation is available and authorized, assign independent
read-only questions with fresh IDs and explicit deliverables. Continue independent work or end
the turn to await inbox results. Use only supported wake conditions. Otherwise perform the checks
in sequence. Verify receipts, join results once and serialize candidate edits.
Wait for measured results. Distinguish development from confirmation. Avoid retrying failed
branches without a changed input or promoting a training-only win.

## Competing explanations

Use this when a result has two or more plausible causes, such as a better policy, an easier seed
mix or a changed grader.

1. Name each explanation and one thing it predicts that the others do not, before anyone looks.
2. Delegate one assignment per explanation in a single call. State the explanation, its
   prediction, the files to read, and when to stop.
3. In the same call, delegate one verifier. Give it the raw evidence and the question. Do not
   tell it which explanations the others hold.
4. When all have settled, write one review file. For each explanation give the prediction, the
   evidence for it, the evidence against it, and what is missing, each with its file. Then give the
   verifier's answer, any member that failed, and the cheapest check left.

Several members agreeing is not evidence: weigh what each one read. A failed member answered
nothing, so its explanation stays open. A finished member may still have found nothing. Leave the
decision to the owner.
