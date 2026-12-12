//! Test-only loader for the scrubbed Craftax 0.0.5 recorded run (SYN-6715) in
//! `tests/fixtures/craftax-005/`. Replay tests feed its recorded inputs to today's code, so a
//! regression of SYN-6694, SYN-6707 or SYN-6709 fails here rather than only in the recording.
#![allow(clippy::expect_used)]

use std::path::PathBuf;

#[expect(clippy::disallowed_types, reason = "replay tests read recorded journal rows at the JSON wire boundary")]
pub(crate) type Value = serde_json::Value;

/// sha256 of `team.py` at session start: the pre-image of the run's first applied edit.
pub(crate) const SESSION_START_SHA: &str = "afb2a2c50172938f9e4d46a1b5a4fca52d23d8d3fb8dbd2f5e0c4dd85dd2cd46";
/// The Manager's first review covered seq `0..FIRST_DIGEST_SEQ`.
pub(crate) const FIRST_DIGEST_SEQ: i64 = 118;
pub(crate) const TEAM_PY: &str = "benchmarks/additions-coop/team.py";

fn dir() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/craftax-005")
}

/// Every recorded journal event (`{seq, kind, cause, payload}`), in file order.
pub(crate) fn events() -> Vec<Value> {
    let path = dir().join("journal.jsonl");
    let text = std::fs::read_to_string(&path).unwrap_or_else(|error| panic!("read {}: {error}", path.display()));
    text.lines()
        .map(|line| serde_json::from_str(line).unwrap_or_else(|error| panic!("parse journal line: {error}: {line}")))
        .collect()
}

pub(crate) fn of_kind(kind: &str) -> Vec<Value> {
    events().into_iter().filter(|event| event["kind"] == kind).collect()
}

pub(crate) fn seq(event: &Value) -> i64 {
    event["seq"].as_i64().expect("event seq")
}

/// The saved session-start bytes of `team.py`.
pub(crate) fn session_start_team_py() -> String {
    let path = dir().join(format!("team.py.{}.orig", &SESSION_START_SHA[..16]));
    std::fs::read_to_string(&path).unwrap_or_else(|error| panic!("read {}: {error}", path.display()))
}
