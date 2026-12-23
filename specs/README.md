# Engine V2 specifications

The eleven Temper automata define the durable lifecycle phases from Engine V2 §5.
Each defines an initial state and explicit source and destination phases.
A phase listed in `allow_indefinite_states` waits for a command, the external
actor, or reconciliation. The Turn automaton declares a `stopping` timeout.
Its five-second local default describes the timeout edge. The runtime
supplies the actual deadline on each turn.

Plugin packages share one lifecycle specification with the Rust dispatcher and
the SDK host. Run `python3 scripts/generate_plugin_lifecycle.py --check` to
verify the bundled Python transition table. Discovery and validation precede
mount, activation depends on a successful mount, and a degraded package can
recover or unmount without blocking healthy siblings.

The view-state machine stages preview, write, and undo separately. A preview
is discarded without advancing the committed revision. Writes and undo both
check the observed revision, and undo requires an available layout. The native
writer holds its immediate transaction from layout validation through storage
CAS, which advances the committed revision exactly once.

Run the Rust equality test from the repository root. It uses Temper's
`verify_specs` parsing and liveness policy, translates each action with
`translate_actions`, and checks the production table and dispatcher in both
directions, including typed refusals. It also evaluates the force-cancel and
effect lease guards with `predicate::eval` and compares admission before,
at, and after the relevant deadlines to the typed Rust lifecycle. The
Temper evaluator samples small exact integers. Rust keeps full-width
timestamps and owns lease identity, operation correlation, payload and
transaction ordering.

```sh
cargo test --test engine_spec_equality
```

Run the protocol gate with Quint 0.35.0 and Java 21 or later on `PATH`. Apalache
0.62.4 is compiled for class file version 65, so with JDK 17 `quint verify` fails
with `UnsupportedClassVersionError`. Quint uses Apalache
for bounded safety checking through eight steps. The gate also requires the
named race outcomes to appear in seeded 18-step simulations. A model selection
can be passed with `--model`. Use `--simulate` for the seeded checks alone.

```sh
python3 scripts/verify_engine_protocols.py
```

| Model | Race explored | Invariant |
| --- | --- | --- |
| `subscribe_resync` | Journal commit between snapshot capture and installation after delivery lag | The rendered durable prefix matches the cursor. Catch-up matches a fresh subscriber. |
| `turn_handoff` | Two agents race for a requeued steer while the original adapter replies | A pending steer returns to the queue on finish. A stale reply cannot deliver a second time. |
| `ui_layout_cas` | Two writers hold previews while layout, approval, or viewport changes | A stale write has no layout effect. Composer visibility, approval focus, and visible focus targets are preserved. |
| `rex_split_custody` | Rex settles around timeouts, and a rename races close dispatch | Retry requires a definitive absence receipt. The installed CLI's missing-pane result stays unresolved and automatic close is refused. |
| `hotswap_recovery` | Old snapshot delivery crosses viewer restart while engine commits continue | Client generations fence old responses. A fresh render at the same journal and view revisions is identical, including active turn and approval. |

The Rex model treats `DefinitelyAbsent` as a conclusive inspection outcome
even in the presence of delayed execution. It assumes compare-and-close at
effect execution, so a rename between dispatch and execution still prevents
the close. The protocol requires proof of both properties from the adapter.

## Terminal observations

The [mode table](ui_mode.toml) covers composer entry, picker navigation, confirmed
selection, asynchronous catalogue updates, Escape and interrupt. The
[approval table](ui_approval.toml) covers queue refresh, card and full-diff views,
stale previews, approval and denial. Keyboard decisions require the same
effect and digest that the terminal painted. The [agent UI table](ui_agent.toml)
covers revisioned receipts, confirmation, protected paint and the panel, pill
and turn budgets. The daemon effect lifecycle remains in [effect.ioa.toml](effect.ioa.toml).

Pytest checks the actual observations produced by each test at teardown.
For coverage across a suite, use `pytest --ui-spec-trace <fresh.ndjson>`.
The standalone qualification runner checks replay traces and retains each
group's coverage alongside its receipt. The public agent UI replay writes
`ui-spec.ndjson` together with its terminal frames and checks both successful
mutations and typed refusals.

To inspect an existing trace, run `python scripts/check_ui_spec.py --layer replay <trace.ndjson>`.
The command fails on an empty trace or an illegal observation. Observations
contain state names, counters and boolean witnesses. Input text, file contents
and approval digests stay out of the trace.

The existing standalone nightly command `python scripts/sim_nightly.py --out <dir>`
writes `ui-spec-coverage.json` for each run. Pass retained test and replay traces
with repeatable `--test-ui-trace` and `--replay-ui-trace` options. The report lists
reached and missing transitions per layer. A layer that supplies no observations
has zero coverage, and an illegal simulated-user transition fails the session
even when its user goal passes.
