//! SYN-6717: property test over [`plan`]. Seeded, deterministic sequences of applied edits,
//! denied proposals, outside changes and restores across three paths. A small model tracks
//! what each path may be restored to; `plan` must agree with it on every restore.
//!
//! Invariants:
//! * Allowed: a restore succeeds only when the target is a stored pre-image or applied content
//!   of an edit to the same path in this run, and it returns exactly those bytes.
//! * Refused: anything else (another path, a denied proposal, content never seen) is
//!   `RecordedRevisionUnavailable`.
//! * Stale: after an outside change, a restore is refused with `FileChangedOutsideRun` unless
//!   the target equals the current content.
use super::{AppliedEdit, RestoreRefusal, plan, sha256_hex};
use crate::domain_refusal::DomainRefusalCode;
use std::collections::BTreeSet;

/// Fixed seeds: the gate runs exactly these cases, the same way every time.
const SEED_COUNT: u64 = 500;
const STEPS_PER_CASE: usize = 40;
const PATHS: usize = 3;
/// A small alphabet forces collisions across paths and trailing-newline near-misses.
const CONTENTS: [&str; 10] = ["", "a", "a\n", "a\n\n", "b\n", "c\n", "a\r\n", "line1\nline2", "line1\nline2\n", "\u{e9}\n"];

/// xorshift64*: deterministic, dependency-free.
struct Rng(u64);

impl Rng {
    fn new(seed: u64) -> Self {
        Self(seed.wrapping_mul(0x9E37_79B9_7F4A_7C15) | 1)
    }

    fn next(&mut self) -> u64 {
        self.0 ^= self.0 >> 12;
        self.0 ^= self.0 << 25;
        self.0 ^= self.0 >> 27;
        self.0.wrapping_mul(0x2545_F491_4F6C_DD1D)
    }

    fn below(&mut self, n: usize) -> usize {
        (self.next() % n as u64) as usize
    }

    fn content(&mut self) -> String {
        CONTENTS[self.below(CONTENTS.len())].to_owned()
    }
}

/// One path as the run sees it.
#[derive(Default)]
struct PathState {
    /// The bytes on disk now; `None` before the file exists.
    disk: Option<String>,
    history: Vec<AppliedEdit>,
    /// Content proposed and denied for this path: never a restore target by itself.
    denied: Vec<String>,
}

impl PathState {
    /// Exactly the contents `plan` may return for this path.
    fn allowed(&self) -> BTreeSet<String> {
        self.history
            .iter()
            .flat_map(|edit| edit.before.iter().cloned().chain(std::iter::once(edit.after.clone())))
            .collect()
    }

    fn apply(&mut self, after: String) {
        let before = self.disk.replace(after.clone());
        self.history.push(AppliedEdit { before, after });
    }
}

#[derive(Clone, Copy, Debug)]
enum Outcome {
    Restored,
    Unavailable,
    Stale,
}

/// What the model says a restore of PATH to TARGET (a sha256) must do.
fn expected(state: &PathState, target: &str) -> Outcome {
    if !state.allowed().iter().any(|content| sha256_hex(content) == target) {
        return Outcome::Unavailable;
    }
    let current = sha256_hex(state.disk.as_deref().unwrap_or(""));
    let last = state.history.last().map(|edit| sha256_hex(&edit.after));
    if Some(&current) != last.as_ref() && current != target {
        return Outcome::Stale;
    }
    Outcome::Restored
}

/// A restore target drawn from every pool the ticket names, valid or not.
fn pick_target(rng: &mut Rng, paths: &[PathState], path: usize) -> String {
    let own: Vec<String> = paths[path].allowed().into_iter().collect();
    let other = &paths[(path + 1 + rng.below(PATHS - 1)) % PATHS];
    let others: Vec<String> = other.allowed().into_iter().collect();
    let denied = &paths[path].denied;
    let content = match rng.below(4) {
        0 if !own.is_empty() => own[rng.below(own.len())].clone(),
        1 if !others.is_empty() => others[rng.below(others.len())].clone(),
        2 if !denied.is_empty() => denied[rng.below(denied.len())].clone(),
        _ => rng.content(),
    };
    sha256_hex(&content)
}

fn restore(rng: &mut Rng, paths: &mut [PathState], path: usize, seed: u64, counts: &mut [usize; 3]) {
    let target = pick_target(rng, paths, path);
    let state = &mut paths[path];
    let current = sha256_hex(state.disk.as_deref().unwrap_or(""));
    let outcome = plan(&state.history, &current, &target);
    match (expected(state, &target), outcome) {
        (Outcome::Restored, Ok(content)) => {
            assert_eq!(sha256_hex(&content), target, "seed {seed}: restored bytes differ from the target");
            assert!(state.allowed().contains(&content), "seed {seed}: restored content the run never held");
            counts[0] += 1;
            // Executing the restore card is itself an applied replace of the path.
            state.apply(content);
        }
        (Outcome::Unavailable, Err(refusal @ RestoreRefusal::Unavailable { .. })) => {
            assert_eq!(refusal.code(), DomainRefusalCode::RecordedRevisionUnavailable, "seed {seed}");
            counts[1] += 1;
        }
        (Outcome::Stale, Err(refusal @ RestoreRefusal::ChangedOutsideRun { .. })) => {
            assert_eq!(refusal.code(), DomainRefusalCode::FileChangedOutsideRun, "seed {seed}");
            counts[2] += 1;
        }
        (want, got) => panic!("seed {seed}: model expects {want:?}, plan returned {got:?}"),
    }
}

fn run_case(seed: u64, counts: &mut [usize; 3]) {
    let mut rng = Rng::new(seed);
    let mut paths: Vec<PathState> = (0..PATHS).map(|_| PathState::default()).collect();
    for _ in 0..STEPS_PER_CASE {
        let path = rng.below(PATHS);
        match rng.below(10) {
            // Create or replace, approved and executed.
            0..=3 => {
                let after = rng.content();
                paths[path].apply(after);
            }
            // Proposed, then denied (or never executed): no history entry.
            4 | 5 => {
                let content = rng.content();
                paths[path].denied.push(content);
            }
            // Someone edits the file outside the run.
            6 => paths[path].disk = Some(rng.content()),
            _ => restore(&mut rng, &mut paths, path, seed, counts),
        }
    }
}

#[test]
fn restore_only_returns_a_path_to_content_this_run_held() {
    let mut counts = [0usize; 3];
    for seed in 0..SEED_COUNT {
        run_case(seed, &mut counts);
    }
    // Every outcome is exercised, so the property is not vacuous.
    let [restored, unavailable, stale] = counts;
    assert!(restored > 1000 && unavailable > 2000 && stale > 200, "outcomes {counts:?}");
}

/// The ticket's ordered chain: replace A→B, replace B→C, restore A, restore C.
#[test]
fn restore_chain_holds_in_order() {
    let mut state = PathState { disk: Some("A\n".to_owned()), ..PathState::default() };
    state.apply("B\n".to_owned());
    state.apply("C\n".to_owned());
    for target in ["A\n", "C\n", "B\n", "A\n"] {
        let current = sha256_hex(state.disk.as_deref().unwrap_or(""));
        let restored = plan(&state.history, &current, &sha256_hex(target));
        assert_eq!(restored.as_deref(), Ok(target));
        state.apply(target.to_owned());
    }
    // After an outside edit only the current content is accepted.
    state.disk = Some("hand edit\n".to_owned());
    let current = sha256_hex("hand edit\n");
    assert!(matches!(plan(&state.history, &current, &sha256_hex("C\n")), Err(RestoreRefusal::ChangedOutsideRun { .. })));
}
