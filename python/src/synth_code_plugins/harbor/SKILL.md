---
name: synth-harbor-status
description: Launch an approved Harbor job and follow its Glyph board.
audience: operator
offer: a Harbor task or dataset; an agent benchmark, read trial by trial
---

The Harbor pack consumes Glyph's shared Harbor bridge. `harbor-progress` and
`harbor-matrix` show folded attempt counts and judgments. An errored or
unscored attempt stays in the denominator and an unavailable reward stays
unknown.

After enabling Harbor and registering its service with the host, use the approved `harbor_manage launch` action with
`dataset` pinned as `name@version`, a local agent (`nop` or `oracle`), and
`tasks` from 1 to 8. The receipt gives the scoped job ID, service state, and rollout counts.
Use that ID for `follow`, `reattach` and the approved `cancel` action.
Reattaching reads the existing service job. `follow` returns the scoped
rollouts and their counts. The service reports `cancel_requested` while
cancellation is settling. A lost response with no verified result is
`runtime_effect_in_doubt`.

To attach a retained directory, run
`synth-code --run RUN source-feed harbor craftax --endpoint ./jobs/RESULT`
and enter `/layout mount craftax-board craftax harbor-progress right.bottom`
in the owning terminal. Compare counters with `glyph watch --no-follow` at
the same directory.

Mount `harbor-overview` to follow completed versus judged trials, verifier errors and per-trial rewards. Select a row for its trial identity and reward.
