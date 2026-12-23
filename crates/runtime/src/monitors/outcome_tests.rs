//! Exact outcome condition and serialization tests.
use super::{Condition, MonitorState, OutcomeKind, ProducerDisposition, SourceStatus, holds, obs};

#[test]
fn exact_outcome_condition_matches_only_its_disposition_and_preserves_serde_roundtrip() {
    let cases = [
        (Some(ProducerDisposition::Completed), SourceStatus::Finished, Some(OutcomeKind::Completed), true, false),
        (Some(ProducerDisposition::Cancelled), SourceStatus::Finished, Some(OutcomeKind::Cancelled), true, false),
        (Some(ProducerDisposition::Failed), SourceStatus::Failed, Some(OutcomeKind::Failed), false, true),
        (Some(ProducerDisposition::InDoubt), SourceStatus::Failed, Some(OutcomeKind::InDoubt), false, true),
        (Some(ProducerDisposition::Unknown("halted".into())), SourceStatus::Unknown, None, false, false),
        (None, SourceStatus::Finished, None, true, false),
    ];
    let state = MonitorState::default();
    for (disposition, status, exact, broad_finished, broad_failed) in cases {
        if let Some(ref d) = disposition {
            let encoded = serde_json::to_string(d).unwrap();
            let decoded: ProducerDisposition = serde_json::from_str(&encoded).unwrap();
            assert_eq!(&decoded, d);
        }
        let mut reading = obs("d", 0.5);
        reading.status = status;
        reading.producer_disposition = disposition;
        assert_eq!(holds(&Condition::Finished {}, &state, &reading, 0), broad_finished);
        assert_eq!(holds(&Condition::Failed {}, &state, &reading, 0), broad_failed);
        for target in [OutcomeKind::Completed, OutcomeKind::Cancelled, OutcomeKind::Failed, OutcomeKind::InDoubt] {
            assert_eq!(
                holds(&Condition::Outcome { disposition: target }, &state, &reading, 0),
                exact == Some(target),
                "target={target:?} exact={exact:?}"
            );
        }
    }
}
