---
name: paired-run-review
description: Check whether two runs support a paired comparison before reporting a change in score.
audience: operator
---

# Review a paired run comparison

1. Record each run ID, the source cursor used for the comparison, and the SHA-256
   of the baseline and candidate artifacts. Use the pinned artifact revisions
   when you replay.
2. Check that the runs use the same split, scoring definition, and seed list.
   Match each candidate measurement to its baseline measurement by seed.
3. Put missing or failed measurements in a separate list with their run IDs and
   reasons. Compute score changes only on complete pairs.
4. Report the number of complete pairs, the number requested, the score change
   for each pair, and the mean paired change in the original score units.
5. Open the cited revisions and replay at the original source cursors before
   accepting the comparison. Record any disagreement with the saved numbers.
