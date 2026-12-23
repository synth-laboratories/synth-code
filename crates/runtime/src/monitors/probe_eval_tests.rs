//! Probe JSON parsing, `Unavailable` vs `0.0`, silence, and retry/backoff/quarantine tests (SYN-6465).
#![allow(clippy::unwrap_used, clippy::expect_used)]
use super::*;
use crate::monitors::evaluate::{
    MonitorState, MonitorVerdict, PROBE_RETRY_BASE_MS, PROBE_RETRY_MAX_ATTEMPTS, advance, evaluate,
};
use crate::monitors::model::{
    Badge, Better, Comparison, Condition, Every, Expires, Monitor, MonitorSpec, Observation,
    ObservationRefused, OnFire, ProbeObservationError, Retention, Source,
};
use crate::monitors::store::{self, ProbeApprovalPin};
use crate::monitors::tick::{Observe, ObservedReading, tick};
use rusqlite::Connection;
use std::collections::BTreeMap;

#[test]
fn advertised_probe_metric_parses_and_flat_output_is_rejected() {
    let schema: serde_json::Value =
        serde_json::from_str(crate::monitors::tools::CREATE_SCHEMA).unwrap();
    let probe = schema["properties"]["spec"]["properties"]["source"]["anyOf"]
        .as_array()
        .unwrap()
        .iter()
        .find(|source| source["properties"]["type"]["const"] == "probe")
        .unwrap();
    let description = probe["properties"]["command"]["description"].as_str().unwrap();
    let sample = r#"{"fields":{"queue_depth":5}}"#;
    assert!(description.contains(sample));
    let result = parse_probe_output(sample.as_bytes(), 10).unwrap();
    assert_eq!(result.observation.fields.get("queue_depth"), Some(&5.0));
    assert!(parse_probe_output(br#"{"queue_depth":5}"#, 10).is_err());
}

fn probe_spec(command: &str, condition: Condition, every: Every) -> MonitorSpec {
    MonitorSpec {
        source: Source::Probe {
            command: command.to_owned(),
        },
        condition,
        every,
        debounce_ms: 0,
        cooldown_ms: 0,
        on_fire: OnFire { badge: Badge::None },
        expires: Expires::RunEnd,
        retention: Retention::RunScoped,
    }
}

#[test]
fn malformed_json_outputs_are_refused_cleanly() {
    let cases: &[&[u8]] = &[
        b"",
        b"   \n  ",
        &[0xff, 0xfe],
        b"not json at all",
        b"{\"status\":\"running\"",
        b"[1, 2, 3]",
        b"{}",
        b"{\"status\":\"running\",\"extra\":1}",
        b"{\"status\":\"bogus\"}",
        b"{\"fields\":{\"x\":\"0.0\"}}",
        b"{\"fields\":{\"x\":true}}",
        b"{\"fields\":{\"x\":1e309}}",
        b"{\"fields\":{\"x\":{\"unavailable\":\"\"}}}",
        b"{\"fields\":{\"x\":{\"unavailable\":\"ok\",\"extra\":1}}}",
        b"{\"fields\":{\"x\":{\"wrong\":\"ok\"}}}",
        b"{\"counts\":{\"n\":-1}}",
        b"{\"counts\":{\"n\":1.5}}",
        b"{\"counts\":{\"n\":\"1\"}}",
        b"{\"evidence_ref\":\"\"}",
        b"{\"evidence_ref\":\"probe://bad\\nref\"}",
        b"{\"digest\":\"\"}",
    ];
    for raw in cases {
        let res = parse_probe_output(raw, 10);
        assert!(
            matches!(
                res,
                Err(ObservationRefused::ProbeFailed {
                    error: ProbeObservationError::ProbeMalformedOutput { .. }
                })
            ),
            "expected ProbeMalformedOutput for {:?}, got {res:?}",
            String::from_utf8_lossy(raw)
        );
    }
    let mut big_fields = BTreeMap::new();
    for i in 0..=MONITOR_OBSERVATION_FIELDS_MAX {
        big_fields.insert(format!("f{i}"), 1.0);
    }
    let raw = serde_json::to_vec(&serde_json::json!({"fields": big_fields})).unwrap();
    assert_eq!(
        parse_probe_output(&raw, 10),
        Err(ObservationRefused::TooManyEntries {
            max: MONITOR_OBSERVATION_FIELDS_MAX
        })
    );
}

#[test]
fn measured_zero_is_distinct_from_null_and_unavailable_reason() {
    let r_unavail = parse_probe_output(
        br#"{"fields":{"loss":null,"latency":{"unavailable":"not_collected"},"zero":0.0},"evidence_ref":"probe://q/1@4:abcd"}"#,
        100,
    )
    .unwrap();
    let r_zero = parse_probe_output(
        br#"{"fields":{"loss":0.0,"latency":{"unavailable":"not_collected"},"zero":-0.0},"evidence_ref":"probe://q/1@4:abcd"}"#,
        100,
    )
    .unwrap();
    let r_reordered = parse_probe_output(
        br#"{"evidence_ref":"probe://q/1@4:abcd","fields":{"zero":0.0,"latency":{"unavailable":"not_collected"},"loss":0.0}}"#,
        100,
    )
    .unwrap();

    assert_eq!(r_unavail.observation.fields.get("zero"), Some(&0.0));
    assert!(!r_unavail.observation.fields.contains_key("loss"));
    assert_eq!(
        r_unavail.unavailable_fields.get("loss").map(String::as_str),
        Some("null")
    );
    assert_eq!(
        r_unavail
            .unavailable_fields
            .get("latency")
            .map(String::as_str),
        Some("not_collected")
    );
    assert_eq!(
        r_unavail.evidence_ref.as_deref(),
        Some("probe://q/1@4:abcd")
    );
    assert_ne!(
        r_unavail.observation.digest, r_zero.observation.digest,
        "null vs 0.0 must differ"
    );
    assert_eq!(
        r_zero.observation.digest, r_reordered.observation.digest,
        "key order and -0.0 must canonicalize"
    );

    let m = Monitor {
        id: "loss-floor".into(),
        owner_role: "advisor".into(),
        spec: probe_spec(
            "cat metrics.json",
            Condition::Threshold {
                field: "loss".into(),
                op: Comparison::Lt,
                value: 0.1,
            },
            Every::Interval { ms: 1_000 },
        ),
    };
    assert_eq!(
        evaluate(&m, &MonitorState::default(), &r_unavail.observation, 100),
        MonitorVerdict::Hold
    );
    assert!(matches!(
        evaluate(&m, &MonitorState::default(), &r_zero.observation, 100),
        MonitorVerdict::Fire { .. }
    ));
}

#[test]
fn unchanged_probe_digest_yields_zero_duplicate_wakes_across_conditions() {
    let o1 = parse_probe_output(
        br#"{"status":"finished","fields":{"score":0.9},"counts":{"err":3}}"#,
        1,
    )
    .unwrap()
    .observation;
    let o2 = parse_probe_output(
        br#"{"status":"finished","fields":{"score":0.95},"counts":{"err":4}}"#,
        2,
    )
    .unwrap()
    .observation;
    let conditions = [
        Condition::Threshold {
            field: "score".into(),
            op: Comparison::Gt,
            value: 0.5,
        },
        Condition::Count {
            kind: "err".into(),
            at_least: 2,
        },
        Condition::Finished {},
    ];
    for every in [Every::Interval { ms: 1_000 }, Every::OnCommit] {
        for condition in &conditions {
            let m = Monitor {
                id: "p".into(),
                owner_role: "advisor".into(),
                spec: probe_spec("cat m.json", condition.clone(), every),
            };
            let mut state = MonitorState::default();
            let mut fired = Vec::new();
            for (i, obs) in [&o1, &o1, &o1, &o2, &o2].into_iter().enumerate() {
                let at = i as u64 * 1_000;
                let verdict = evaluate(&m, &state, obs, at);
                fired.push(matches!(verdict, MonitorVerdict::Fire { .. }));
                state = advance(&m, &state, obs, at, &verdict);
            }
            assert_eq!(
                fired,
                vec![true, false, false, true, false],
                "every={every:?} condition={condition:?}"
            );
        }
    }
    let reg = Monitor {
        id: "r".into(),
        owner_role: "advisor".into(),
        spec: probe_spec(
            "cat m.json",
            Condition::Regressed {
                field: "score".into(),
                better: Better::Higher,
                by: 0.1,
            },
            Every::Interval { ms: 1_000 },
        ),
    };
    let hi = parse_probe_output(br#"{"fields":{"score":0.9}}"#, 1)
        .unwrap()
        .observation;
    let lo = parse_probe_output(br#"{"fields":{"score":0.7}}"#, 2)
        .unwrap()
        .observation;
    let mut state = MonitorState::default();
    let mut fired = Vec::new();
    for (i, obs) in [&hi, &lo, &lo, &lo].into_iter().enumerate() {
        let verdict = evaluate(&reg, &state, obs, i as u64 * 1_000);
        fired.push(matches!(verdict, MonitorVerdict::Fire { .. }));
        state = advance(&reg, &state, obs, i as u64 * 1_000, &verdict);
    }
    assert_eq!(fired, vec![false, true, false, false]);
}

struct ScriptedObserver {
    replies: std::collections::VecDeque<Result<Observation, ObservationRefused>>,
    calls: usize,
}

impl Observe for ScriptedObserver {
    fn observe(&mut self, _: &Source) -> anyhow::Result<Result<Observation, ObservationRefused>> {
        self.calls += 1;
        Ok(self.replies.pop_front().unwrap())
    }
    fn observe_stored(
        &mut self,
        _: &store::StoredMonitor,
        _: Option<&ProbeApprovalPin>,
    ) -> anyhow::Result<Result<ObservedReading, ObservationRefused>> {
        Ok(self
            .observe(&Source::Probe {
                command: String::new(),
            })?
            .map(ObservedReading::from))
    }
}

#[test]
fn probe_retry_backoff_quarantine_and_reset_on_recovery_or_reapproval() {
    let mut db = Connection::open_in_memory().unwrap();
    db.execute_batch(&[crate::monitors::SCHEMA, crate::set_aside::SCHEMA].concat()).unwrap();
    let tx = db.transaction().unwrap();
    let m = Monitor {
        id: "p-retry".into(),
        owner_role: "advisor".into(),
        spec: probe_spec(
            "cat m.json",
            Condition::Changed {},
            Every::Interval { ms: 1_000 },
        ),
    };
    assert!(store::create(&tx, "r", &m).unwrap().is_err());
    store::approve(&tx, "r", "p-retry").unwrap().unwrap();

    let baseline = parse_probe_output(br#"{"fields":{"v":42}}"#, 0)
        .unwrap()
        .observation;
    let transient = Err(ObservationRefused::ProbeFailed {
        error: ProbeObservationError::ProbeNonZeroExit {
            exit_code: Some(1),
            signal: None,
            stderr_preview: "err".into(),
            stderr_tail: vec!["err".into()],
        },
    });
    let mut obs = ScriptedObserver {
        replies: [
            Ok(baseline.clone()),
            transient.clone(),
            transient.clone(),
            transient,
        ]
        .into(),
        calls: 0,
    };
    let observed = tick(&tx, "r", 0, &mut obs).unwrap();
    assert!(observed.first_probe_failures.is_empty());
    assert_eq!(obs.calls, 1);

    // Failure 1 at t=1_000 -> retry_after = 1_000 + PROBE_RETRY_BASE_MS (3_000).
    let out1 = tick(&tx, "r", 1_000, &mut obs).unwrap();
    assert!(out1.fired.is_empty());
    assert_eq!(out1.refused.len(), 1);
    assert_eq!(out1.first_probe_failures.len(), 1);
    assert!(out1.quarantined.is_empty());
    let s1 = store::load(&tx, "r", "p-retry").unwrap().unwrap().state;
    assert_eq!(
        s1.last.as_ref().unwrap().digest,
        baseline.digest,
        "failure must preserve last baseline"
    );
    let retry1 = s1.probe_retry.unwrap();
    assert_eq!(
        (retry1.consecutive_failures, retry1.quarantined),
        (1, false)
    );
    assert_eq!(retry1.retry_after_ms, Some(1_000 + PROBE_RETRY_BASE_MS));

    // Inside backoff window: must NOT invoke observer.
    tick(&tx, "r", 1_000 + PROBE_RETRY_BASE_MS - 1, &mut obs).unwrap();
    assert_eq!(obs.calls, 2);

    // Failure 2 at retry_after -> exponential backoff (2x base).
    let t2 = 1_000 + PROBE_RETRY_BASE_MS;
    let out2 = tick(&tx, "r", t2, &mut obs).unwrap();
    assert!(out2.quarantined.is_empty());
    assert!(out2.first_probe_failures.is_empty());
    assert_eq!(obs.calls, 3);
    let retry2 = store::load(&tx, "r", "p-retry")
        .unwrap()
        .unwrap()
        .state
        .probe_retry
        .unwrap();
    assert_eq!(retry2.retry_after_ms, Some(t2 + PROBE_RETRY_BASE_MS * 2));

    // Failure 3 reaches PROBE_RETRY_MAX_ATTEMPTS -> quarantined!
    let t3 = t2 + PROBE_RETRY_BASE_MS * 2;
    let out3 = tick(&tx, "r", t3, &mut obs).unwrap();
    assert_eq!(obs.calls, 4);
    assert_eq!(out3.quarantined.len(), 1, "exactly one quarantine wake");
    assert_eq!(out3.quarantined[0].wake_message(), format!("probe monitor p-retry quarantined after {PROBE_RETRY_MAX_ATTEMPTS} failures: probe_non_zero_exit (exit 1): err"));
    let retry3 = store::load(&tx, "r", "p-retry")
        .unwrap()
        .unwrap()
        .state
        .probe_retry
        .unwrap();
    assert_eq!(
        (
            retry3.consecutive_failures,
            retry3.quarantined,
            retry3.retry_after_ms
        ),
        (PROBE_RETRY_MAX_ATTEMPTS, true, None)
    );

    let failure = retry3.last_failure.clone().unwrap();
    assert_eq!(
        (failure.code.as_str(), failure.exit_code, failure.attempt, failure.quarantined, failure.stderr_tail.clone()),
        ("probe_non_zero_exit", Some(1), PROBE_RETRY_MAX_ATTEMPTS, true, vec!["err".to_owned()])
    );

    // Once quarantined, later ticks never run the probe nor wake again.
    assert!(tick(&tx, "r", t3 + 1_000_000, &mut obs).unwrap().quarantined.is_empty());
    assert_eq!(obs.calls, 4);

    // Re-approval clears quarantine; subsequent success clears retry state and fires on change.
    store::approve(&tx, "r", "p-retry").unwrap().unwrap();
    let updated = parse_probe_output(br#"{"fields":{"v":99}}"#, t3 + 2_000_000)
        .unwrap()
        .observation;
    obs.replies.push_back(Ok(updated));
    let recovered = tick(&tx, "r", t3 + 2_000_000, &mut obs).unwrap();
    assert_eq!(recovered.fired.len(), 1);
    assert!(recovered.first_probe_failures.is_empty());
    assert!(
        store::load(&tx, "r", "p-retry")
            .unwrap()
            .unwrap()
            .state
            .probe_retry
            .is_none()
    );

    // Non-retryable digest mismatch quarantines immediately on attempt 1.
    obs.replies.push_back(Err(ObservationRefused::ProbeFailed {
        error: ProbeObservationError::ProbeDigestMismatch {
            target: "script",
            expected: "a".into(),
            actual: "b".into(),
        },
    }));
    let mismatch = tick(&tx, "r", t3 + 2_010_000, &mut obs).unwrap();
    assert!(mismatch.first_probe_failures.is_empty());
    assert_eq!(mismatch.quarantined.len(), 1, "one notice for immediate quarantine");
    let sec = store::load(&tx, "r", "p-retry")
        .unwrap()
        .unwrap()
        .state
        .probe_retry
        .unwrap();
    assert_eq!((sec.consecutive_failures, sec.quarantined), (1, true));
}
