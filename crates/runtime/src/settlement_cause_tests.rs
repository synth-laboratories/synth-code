use super::{Left, SettlementCause};
use crate::fault::FaultCode;

const CAUSES: [SettlementCause; 10] = [
    SettlementCause::Completed,
    SettlementCause::Failed,
    SettlementCause::TimedOut,
    SettlementCause::Cancelled,
    SettlementCause::RunCancelled,
    SettlementCause::Replaced,
    SettlementCause::BudgetExceeded,
    SettlementCause::DaemonRestarted,
    SettlementCause::PluginRevoked,
    SettlementCause::Unknown,
];

#[test]
fn no_ending_is_reported_as_a_code() {
    for cause in CAUSES {
        for fault in [None, Some(FaultCode::CancelRequested), Some(FaultCode::Interrupted), Some(FaultCode::SignedOut)] {
            let left = Left::Unfinished { said: "", fault };
            let report = left.report("words", cause);
            assert!(report.starts_with("Subagent words did not finish: "), "{report}");
            assert!(report.ends_with('.') && !report.contains('_'), "{cause:?} {fault:?}: {report}");
            assert!(!left.closing(cause).contains('_'), "{cause:?} {fault:?}");
        }
    }
}

#[test]
fn what_an_unfinished_subagent_had_written_is_kept_and_named_as_such() {
    let left = Left::Unfinished { said: " day-01.md 74\n", fault: Some(FaultCode::CancelRequested) };
    assert!(left.report("words", SettlementCause::Cancelled).ends_with(" What it had written: day-01.md 74"));
    assert_eq!(left.closing(SettlementCause::Cancelled), "day-01.md 74");
    let failed = Left::Unfinished { said: "day-01.md 74", fault: Some(FaultCode::RateLimitExceeded) };
    assert_eq!(failed.closing(SettlementCause::Failed), "day-01.md 74\nProvider rate limit reached");
}

#[test]
fn a_finished_subagents_report_keeps_the_form_that_clients_match() {
    assert_eq!(Left::Answer("9").report("counter", SettlementCause::Completed), "Subagent counter completed: 9");
}
