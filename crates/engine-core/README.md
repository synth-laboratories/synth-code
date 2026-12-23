# Engine core

`decide` proposes facts, effects and wakes for one run. The shell commits the entire fact batch,
applies the committed facts to its projection and handles effects and wakes. `apply` is the same
transition validation used in replay. Effects that may already have been dispatched are recovered
by passing a lookup request back through the core.

`lifecycle::TRANSITIONS` is checked against the Temper automata under `specs/`. `ports` defines
the contracts for a journal, clock, adapter and spawner. The memory journal serves deterministic
simulations. The SQLite implementation lives in `engine-store-sqlite`.

From the repository root:

```sh
python3 scripts/check_engine_core_boundary.py
cargo test --locked -p engine-core -p engine-store-sqlite
```

When Kani is available through an approved build lane, it can check the input transition and
append range proofs in `src/proofs.rs`.
