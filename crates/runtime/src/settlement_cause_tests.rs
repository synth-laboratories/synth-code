use super::{Left, SettlementCause};
use crate::fault::{EngineFault, FaultCode, FaultIds, Stage};

fn engine_fault(code: FaultCode) -> EngineFault {
    EngineFault::new("on-device", Stage::Adapter, code, "private cause", FaultIds::default())
}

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
            let typed = fault.map(engine_fault);
            let left = Left::Unfinished { said: "", fault: typed.as_ref() };
            let report = left.report("words", cause);
            assert!(report.starts_with("Subagent words did not finish: "), "{report}");
            assert!(report.ends_with('.') && !report.contains('_'), "{cause:?} {fault:?}: {report}");
            assert!(!left.closing(cause).contains('_'), "{cause:?} {fault:?}");
        }
    }
}

#[test]
fn what_an_unfinished_subagent_had_written_is_kept_and_named_as_such() {
    let cancel = engine_fault(FaultCode::CancelRequested);
    let left = Left::Unfinished { said: " day-01.md 74\n", fault: Some(&cancel) };
    assert!(left.report("words", SettlementCause::Cancelled).ends_with(" What it had written: day-01.md 74"));
    assert_eq!(left.closing(SettlementCause::Cancelled), "day-01.md 74");
    let limit = engine_fault(FaultCode::RateLimitExceeded);
    let failed = Left::Unfinished { said: "day-01.md 74", fault: Some(&limit) };
    assert_eq!(failed.closing(SettlementCause::Failed), "day-01.md 74\nProvider rate limit reached");
}

#[test]
fn only_a_runtime_queue_label_reaches_the_parent() {
    let mut busy = engine_fault(FaultCode::QueueDeadlineExceeded);
    busy.label = "Local model busy · waited 60 s".into();
    let left = Left::Unfinished { said: "", fault: Some(&busy) };
    assert_eq!(left.closing(SettlementCause::Failed), busy.label);
    assert!(left.report("test", SettlementCause::Failed).contains("Local model busy · waited 60 s"));
    let mut service = engine_fault(FaultCode::ProviderError);
    service.label = "Untrusted provider content".into();
    let refusal = Left::Unfinished { said: "", fault: Some(&service) };
    assert!(!refusal.report("test", SettlementCause::Failed).contains("Untrusted"));
}

#[test]
fn a_finished_subagents_report_keeps_the_form_that_clients_match() {
    assert_eq!(Left::Answer("9").report("counter", SettlementCause::Completed), "Subagent counter completed: 9");
}
