//! Replay recorded monitor failures against current retry handling.
#![cfg(not(feature = "public-edition"))]

use super::{BTreeMap, MonitorState, ProbeObservationError};

/// SYN-6709 on the recorded Craftax 0.0.5 run: replaying each quarantined monitor's recorded
/// `probe_non_zero_exit` refusals through today's failure recording leaves `last_failure` with
/// the exit code and the stderr tail (the recording kept only `last_error_code`).
#[test]
fn craftax_005_quarantined_probes_keep_exit_code_and_stderr() {
    use crate::monitors::evaluate::record_probe_failure;
    use crate::monitors::probe_stderr::stderr_tail;
    use crate::craftax_005_fixture::of_kind;
    let mut states: BTreeMap<String, MonitorState> = BTreeMap::new();
    for event in of_kind(crate::monitors::facts::MONITOR_PROBE_REFUSED) {
        let payload = &event["payload"];
        let error = &payload["error"];
        if error["code"] != "probe_non_zero_exit" {
            continue;
        }
        let stderr_preview = error["stderr_preview"].as_str().unwrap().to_owned();
        let refusal = ProbeObservationError::ProbeNonZeroExit {
            exit_code: error["exit_code"].as_i64().map(|code| i32::try_from(code).unwrap()),
            signal: error["signal"].as_i64().map(|signal| i32::try_from(signal).unwrap()),
            stderr_tail: stderr_tail(stderr_preview.as_bytes()),
            stderr_preview,
        };
        let monitor = payload["monitor_id"].as_str().unwrap().to_owned();
        let state = states.entry(monitor).or_default();
        *state = record_probe_failure(
            state,
            payload["observed_at"].as_u64().unwrap(),
            refusal.code(),
            refusal.is_retryable(),
            refusal.failure_detail(),
        );
    }
    let quarantined: Vec<_> = states
        .iter()
        .filter_map(|(monitor, state)| state.probe_retry.as_ref().map(|retry| (monitor, retry)))
        .filter(|(_, retry)| retry.quarantined)
        .collect();
    assert_eq!(
        quarantined.iter().map(|(monitor, _)| monitor.as_str()).collect::<Vec<_>>(),
        ["coop-dev-baseline", "coop-small-baseline", "coop-smoke-stderr"],
    );
    for (monitor, retry) in quarantined {
        let retry = serde_json::to_value(retry).expect("serialize probe state");
        let failure = retry.get("last_failure").unwrap_or_else(|| panic!("{monitor}: no last_failure"));
        assert_eq!(failure["code"], "probe_non_zero_exit", "{monitor}");
        assert_eq!(failure["exit_code"], 1, "{monitor}");
        assert_eq!(failure["quarantined"], true, "{monitor}");
        let last = failure["stderr_tail"].as_array().and_then(|tail| tail.last()).and_then(|line| line.as_str())
            .unwrap_or_else(|| panic!("{monitor}: empty stderr tail"));
        assert!(last.starts_with("ModuleNotFoundError") || last.starts_with("PermissionError"), "{monitor}: {last}");
    }
}
