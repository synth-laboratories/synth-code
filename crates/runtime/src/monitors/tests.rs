//! Monitor evaluator, store and tick tests. Each guard's test names the guard it proves.
#![allow(clippy::unwrap_used, clippy::expect_used)]
use super::evaluate::{MonitorState, MonitorVerdict, advance, evaluate, holds};
use super::model::*;
use super::store::{self, Approval, MonitorRefusal};
use super::tick::{Observe, tick};
use engine_core::limits::{MONITOR_OBSERVATION_FIELDS_MAX, MONITORS_LIVE_PER_AGENT_MAX};
use rusqlite::Connection;
use std::collections::BTreeMap;

#[expect(
    clippy::disallowed_types,
    reason = "tests read tool replies and fixtures at the JSON wire boundary"
)]
type WireJson = serde_json::Value;

/// Deterministic generator for the property tests (no external crate).
struct Lcg(u64);
impl Lcg {
    fn next(&mut self) -> u64 {
        self.0 = self.0.wrapping_mul(6364136223846793005).wrapping_add(1442695040888963407);
        self.0 >> 33
    }
    fn below(&mut self, n: u64) -> u64 {
        self.next() % n
    }
    fn value(&mut self) -> f64 {
        self.below(200) as f64 - 100.0
    }
}

fn spec(source: Source, condition: Condition) -> MonitorSpec {
    MonitorSpec {
        source,
        condition,
        every: Every::OnCommit,
        debounce_ms: 0,
        cooldown_ms: 0,
        on_fire: OnFire { badge: Badge::None },
        expires: Expires::RunEnd,
        retention: Retention::RunScoped,
    }
}

fn monitor(condition: Condition) -> Monitor {
    Monitor { id: "m".into(), owner_role: "visualizer".into(), spec: spec(Source::Panel { id: "p".into() }, condition) }
}

fn obs(digest: &str, value: f64) -> Observation {
    Observation {
        digest: digest.into(),
        changed_at_ms: 0,
        fields: BTreeMap::from([("score".to_owned(), value)]),
        counts: BTreeMap::new(),
        shape: "a,b".into(),
        status: SourceStatus::Running,
    }
}

/// Feed `observations` at times `0, step, 2*step, ...`; returns which ones fired.
fn run(monitor: &Monitor, observations: &[Observation], step: u64) -> Vec<bool> {
    let mut state = MonitorState::default();
    let mut fired = Vec::new();
    for (i, o) in observations.iter().enumerate() {
        let at = i as u64 * step;
        let verdict = evaluate(monitor, &state, o, at);
        fired.push(matches!(verdict, MonitorVerdict::Fire { .. }));
        state = advance(monitor, &state, o, at, &verdict);
    }
    fired
}

fn field(name: &str) -> String {
    name.to_owned()
}

// ---------------------------------------------------------------- condition properties

#[test]
fn threshold_fires_exactly_when_comparison_holds() {
    let mut rng = Lcg(1);
    for op in [Comparison::Gt, Comparison::Ge, Comparison::Lt, Comparison::Le] {
        let bound = rng.value();
        let m = monitor(Condition::Threshold { field: field("score"), op, value: bound });
        let values: Vec<f64> = (0..200).map(|_| rng.value()).collect();
        let seq: Vec<_> = values.iter().enumerate().map(|(i, v)| obs(&format!("d{i}"), *v)).collect();
        let fired = run(&m, &seq, 1);
        for (v, f) in values.iter().zip(fired) {
            assert_eq!(f, op.holds(*v, bound), "op={op:?} v={v} bound={bound}");
        }
    }
}

#[test]
fn changed_fires_iff_digest_differs_from_previous() {
    let mut rng = Lcg(2);
    let m = monitor(Condition::Changed {});
    let digests: Vec<String> = (0..300).map(|_| rng.below(3).to_string()).collect();
    let fired = run(&m, &digests.iter().map(|d| obs(d, 0.0)).collect::<Vec<_>>(), 1);
    assert!(!fired[0], "first observation is a baseline, never a change");
    for i in 1..digests.len() {
        assert_eq!(fired[i], digests[i] != digests[i - 1], "i={i}");
    }
}

/// Guard (SYN-6427): `regressed` holds only on new evidence (`last.digest != observation.digest`
/// in `holds`). An on-commit monitor is re-observed on every commit, including its own fire's;
/// without the guard one regression refired on each pass (129 fires for one grade on the stack).
#[test]
fn regressed_fires_once_per_new_observation() {
    let m = monitor(Condition::Regressed { field: field("score"), better: Better::Higher, by: 0.05 });
    let seq = [obs("g1", 0.60), obs("g2", 0.40), obs("g2", 0.40), obs("g2", 0.40), obs("g3", 0.39)];
    assert_eq!(run(&m, &seq, 1), vec![false, true, false, false, true]);
}

#[test]
fn new_best_and_regressed_track_running_best() {
    for better in [Better::Higher, Better::Lower] {
        let mut rng = Lcg(3);
        let values: Vec<f64> = (0..300).map(|_| rng.value()).collect();
        // Each grade is new evidence: its own digest.
        let seq: Vec<_> = values.iter().enumerate().map(|(i, v)| obs(&format!("d{i}"), *v)).collect();
        let nb = run(&monitor(Condition::NewBest { field: field("score"), better }), &seq, 1);
        let rg = run(&monitor(Condition::Regressed { field: field("score"), better, by: 50.0 }), &seq, 1);
        let mut best = values[0];
        assert!(!nb[0] && !rg[0]);
        for i in 1..values.len() {
            assert_eq!(nb[i], better.improves(values[i], best), "new_best i={i}");
            assert_eq!(rg[i], better.shortfall(values[i], best) >= 50.0, "regressed i={i}");
            if better.improves(values[i], best) {
                best = values[i];
            }
        }
    }
}

#[test]
fn rate_fires_when_per_second_rate_leaves_range() {
    let mut rng = Lcg(4);
    let m = monitor(Condition::Rate { field: field("score"), low: -10.0, high: 10.0 });
    let values: Vec<f64> = (0..300).map(|_| rng.value()).collect();
    // 2 s between observations.
    let fired = run(&m, &values.iter().map(|v| obs("d", *v)).collect::<Vec<_>>(), 2000);
    assert!(!fired[0]);
    for i in 1..values.len() {
        let rate = (values[i] - values[i - 1]) / 2.0;
        assert_eq!(fired[i], !(-10.0..=10.0).contains(&rate), "i={i} rate={rate}");
    }
}

#[test]
fn count_stale_shape_status_conditions() {
    let mut rng = Lcg(5);
    let state = MonitorState::default();
    for _ in 0..200 {
        let n = rng.below(10);
        let mut o = obs("d", 0.0);
        o.counts.insert("error".into(), n);
        assert_eq!(holds(&Condition::Count { kind: "error".into(), at_least: 5 }, &state, &o, 0), n >= 5);
        o.changed_at_ms = rng.below(1000);
        let at = 1000 + rng.below(1000);
        assert_eq!(holds(&Condition::Stale { after_ms: 1200 }, &state, &o, at), at - o.changed_at_ms >= 1200);
    }
    let shape = monitor(Condition::ShapeChanged {});
    let mut b = obs("d", 0.0);
    b.shape = "a,b,c".into();
    assert_eq!(run(&shape, &[obs("d", 0.0), obs("d", 0.0), b], 1), vec![false, false, true]);
    for (status, finished, failed) in [
        (SourceStatus::Unknown, false, false),
        (SourceStatus::Running, false, false),
        (SourceStatus::Finished, true, false),
        (SourceStatus::Failed, false, true),
    ] {
        let mut o = obs("d", 0.0);
        o.status = status;
        assert_eq!(holds(&Condition::Finished {}, &state, &o, 0), finished);
        assert_eq!(holds(&Condition::Failed {}, &state, &o, 0), failed);
    }
}

// ---------------------------------------------------------------- debounce, cooldown, expiry

/// Guard: `observed_at - since < debounce_ms => Hold` in `evaluate`.
#[test]
fn debounce_requires_condition_to_hold_continuously() {
    let mut m = monitor(Condition::Threshold { field: field("score"), op: Comparison::Gt, value: 0.0 });
    m.spec.debounce_ms = 3;
    // Holds at t=0..2 then drops at 3, holds again 4..: fires first at t=7.
    let values = [1.0, 1.0, 1.0, -1.0, 1.0, 1.0, 1.0, 1.0];
    let fired = run(&m, &values.iter().map(|v| obs("d", *v)).collect::<Vec<_>>(), 1);
    assert_eq!(fired, vec![false, false, false, false, false, false, false, true]);
}

/// Guard: cooldown check in `evaluate`. Property: over random always-true sequences no
/// two fires are closer than the cooldown, and the fire count is the storm-free maximum.
#[test]
fn cooldown_prevents_wake_storms() {
    let mut rng = Lcg(6);
    for _ in 0..20 {
        let mut m = monitor(Condition::Changed {});
        m.spec.cooldown_ms = 1 + rng.below(20);
        let digests: Vec<String> = (0..200).map(|i| i.to_string()).collect();
        let fired = run(&m, &digests.iter().map(|d| obs(d, 0.0)).collect::<Vec<_>>(), 1);
        let times: Vec<u64> = fired.iter().enumerate().filter(|(_, f)| **f).map(|(i, _)| i as u64).collect();
        assert!(times.windows(2).all(|w| w[1] - w[0] >= m.spec.cooldown_ms), "cooldown={}", m.spec.cooldown_ms);
        assert!(times.windows(2).all(|w| w[1] - w[0] == m.spec.cooldown_ms), "pending edge fires as soon as cooldown ends");
    }
}

#[test]
fn edge_change_during_cooldown_is_delivered_after_it() {
    let mut m = monitor(Condition::Changed {});
    m.spec.cooldown_ms = 5;
    let seq = ["a", "b", "c", "c", "c", "c", "c", "c", "c"];
    let fired = run(&m, &seq.iter().map(|d| obs(d, 0.0)).collect::<Vec<_>>(), 1);
    assert_eq!(fired, vec![false, true, false, false, false, false, true, false, false]);
}

#[test]
fn on_commit_threshold_fires_once_per_digest_and_never_storms_on_settled_state() {
    // Regression: Advisor's `heldout-floor` (`threshold`, `every: on_commit`, `cooldown_ms: 0`,
    // `expires: run_end`) fired 131 times on an unchanged settled Craftax digest.
    let mut m = monitor(Condition::Threshold { field: field("heldout"), op: Comparison::Lt, value: 0.1 });
    m.spec.every = Every::OnCommit;
    m.spec.cooldown_ms = 0;
    m.spec.expires = Expires::RunEnd;
    let mut o1 = obs("t=0.05:h=0.052", 0.0);
    o1.fields.insert("heldout".into(), 0.052);
    let mut o2 = obs("t=0.06:h=0.041", 0.0);
    o2.fields.insert("heldout".into(), 0.041);
    // Repeated polls on the same settled digest fire exactly once; a genuinely new digest fires once more.
    let fired = run(&m, &[o1.clone(), o1.clone(), o1.clone(), o1, o2.clone(), o2], 1);
    assert_eq!(fired, vec![true, false, false, false, true, false]);
}

#[test]
fn expiry_at_time_and_after_fire() {
    let mut m = monitor(Condition::Finished {});
    m.spec.expires = Expires::At { at_ms: 10 };
    assert_eq!(evaluate(&m, &MonitorState::default(), &obs("d", 0.0), 10), MonitorVerdict::Expire);
    m.spec.expires = Expires::AfterFire;
    let fired_once = MonitorState { fire_count: 1, ..MonitorState::default() };
    assert_eq!(evaluate(&m, &fired_once, &obs("d", 0.0), 1), MonitorVerdict::Expire);
}

#[test]
fn validation_refuses_interval_on_push_sources() {
    let mut s = spec(Source::Panel { id: "p".into() }, Condition::Changed {});
    s.every = Every::Interval { ms: 1000 };
    assert_eq!(s.validate(), Err(SpecInvalid::IntervalNotAllowed));
    s.condition = Condition::Stale { after_ms: 5 };
    assert_eq!(s.validate(), Ok(()));
    s.condition = Condition::Rate { field: "x".into(), low: 2.0, high: 1.0 };
    s.every = Every::OnCommit;
    assert_eq!(s.validate(), Err(SpecInvalid::RateRangeInverted));
}

#[test]
fn observation_bound_is_enforced() {
    let mut o = obs("d", 0.0);
    for i in 0..MONITOR_OBSERVATION_FIELDS_MAX {
        o.counts.insert(format!("k{i}"), 1);
    }
    assert_eq!(o.check(), Err(ObservationRefused::TooManyEntries { max: MONITOR_OBSERVATION_FIELDS_MAX }));
}

#[test]
fn unknown_fields_are_refused_by_the_schema() {
    let raw = r#"{"source":{"type":"panel","id":"p"},"condition":{"type":"changed","code":"rm -rf"},
        "every":{"type":"on_commit"},"debounce_ms":0,"cooldown_ms":0,"on_fire":{"badge":{"type":"none"}},
        "expires":{"type":"run_end"},"retention":"run_scoped"}"#;
    assert!(serde_json::from_str::<MonitorSpec>(raw).is_err(), "unit-like condition with extra field");
    let threshold = raw.replace(r#"{"type":"changed","code":"rm -rf"}"#, r#"{"type":"threshold","field":"x","op":"gt","value":1,"expr":"x"}"#);
    assert!(serde_json::from_str::<MonitorSpec>(&threshold).is_err(), "field condition with extra field");
    let ok = raw.replace(r#","code":"rm -rf""#, "");
    assert!(serde_json::from_str::<MonitorSpec>(&ok).is_ok());
}

// ---------------------------------------------------------------- store

fn db() -> Connection {
    let db = Connection::open_in_memory().unwrap();
    db.execute_batch(super::SCHEMA).unwrap();
    db
}

fn owned(id: &str, owner: &str, source: Source) -> Monitor {
    Monitor { id: id.into(), owner_role: owner.into(), spec: spec(source, Condition::Changed {}) }
}

/// Guard: `live >= MONITORS_LIVE_PER_AGENT_MAX` in `store::create`.
#[test]
fn per_agent_cap_refuses_the_33rd_monitor_only_for_that_agent() {
    let mut db = db();
    let tx = db.transaction().unwrap();
    for i in 0..MONITORS_LIVE_PER_AGENT_MAX {
        store::create(&tx, "r", &owned(&format!("m{i}"), "advisor", Source::Job { id: "j".into() })).unwrap().unwrap();
    }
    let over = store::create(&tx, "r", &owned("over", "advisor", Source::Job { id: "j".into() })).unwrap();
    assert_eq!(over, Err(MonitorRefusal::LimitReached { max: MONITORS_LIVE_PER_AGENT_MAX }));
    store::create(&tx, "r", &owned("other", "manager", Source::Job { id: "j".into() })).unwrap().unwrap();
}

/// Guard: `needs_approval` -> `Approval::Pending` in `store::create`, and the
/// approval filter in `tick`.
#[test]
fn probe_needs_approval_before_it_is_observed() {
    let mut db = db();
    let tx = db.transaction().unwrap();
    let probe = owned("p", "advisor", Source::Probe { command: "git status".into() });
    assert_eq!(store::create(&tx, "r", &probe).unwrap(), Err(MonitorRefusal::ProbeNeedsApproval { id: "p".into() }));
    assert_eq!(store::load(&tx, "r", "p").unwrap().unwrap().approval, Approval::Pending);
    let mut seen = Recorder::default();
    tick(&tx, "r", 1, &mut seen).unwrap();
    assert!(seen.0.is_empty(), "a pending probe must never run");
    store::approve(&tx, "r", "p").unwrap().unwrap();
    tick(&tx, "r", 2, &mut seen).unwrap();
    assert_eq!(seen.0.len(), 1);
}

#[test]
fn only_the_owner_updates_or_deletes() {
    let mut db = db();
    let tx = db.transaction().unwrap();
    store::create(&tx, "r", &owned("m", "advisor", Source::Job { id: "j".into() })).unwrap().unwrap();
    assert_eq!(store::delete(&tx, "r", "manager", false, "m").unwrap(), Err(MonitorRefusal::NotOwner));
    let s = spec(Source::Job { id: "k".into() }, Condition::Failed {});
    store::update(&tx, "r", "advisor", false, "m", &s).unwrap().unwrap();
    assert_eq!(store::list(&tx, "r").unwrap()[0].monitor.spec, s);
    store::delete(&tx, "r", "advisor", false, "m").unwrap().unwrap();
    assert!(store::list(&tx, "r").unwrap().is_empty());
}

#[derive(Default)]
struct Recorder(Vec<Source>, u64);
impl Observe for Recorder {
    fn observe(&mut self, source: &Source) -> anyhow::Result<Result<Observation, ObservationRefused>> {
        self.0.push(source.clone());
        self.1 += 1;
        Ok(Ok(obs(&self.1.to_string(), 0.0)))
    }
}

/// Durability: state and monitors survive closing and reopening the journal file;
/// run end clears run-scoped monitors but keeps pinned ones.
#[test]
fn monitors_survive_restart_and_clear_at_run_end_unless_pinned() {
    let path = std::env::temp_dir().join(format!("monitors-durable-{}.sqlite", std::process::id()));
    let _ = std::fs::remove_file(&path);
    {
        let mut db = Connection::open(&path).unwrap();
        db.execute_batch(super::SCHEMA).unwrap();
        let tx = db.transaction().unwrap();
        store::create(&tx, "r", &owned("scoped", "advisor", Source::Job { id: "j".into() })).unwrap().unwrap();
        let mut pinned = owned("pinned", "advisor", Source::Job { id: "j".into() });
        pinned.spec.retention = Retention::Pinned;
        store::create(&tx, "r", &pinned).unwrap().unwrap();
        // Two ticks: the second observation has a new digest, so `changed` fires.
        let mut r = Recorder::default();
        tick(&tx, "r", 1, &mut r).unwrap();
        assert_eq!(tick(&tx, "r", 2, &mut r).unwrap().fired.len(), 2);
        tx.commit().unwrap();
    }
    let mut db = Connection::open(&path).unwrap();
    db.execute_batch(super::SCHEMA).unwrap();
    let tx = db.transaction().unwrap();
    let listed = store::list(&tx, "r").unwrap();
    assert_eq!(listed.len(), 2);
    assert!(listed.iter().all(|m| m.state.fire_count == 1 && m.state.last.is_some()));
    assert_eq!(store::clear_run_end(&tx, "r").unwrap(), 1);
    assert_eq!(store::list(&tx, "r").unwrap().iter().map(|m| m.monitor.id.as_str()).collect::<Vec<_>>(), ["pinned"]);
    drop(tx);
    drop(db);
    let _ = std::fs::remove_file(&path);
}

// ---------------------------------------------------------------- tick (integration point)

#[test]
fn tick_fires_then_expires_after_fire_and_respects_interval() {
    let mut db = db();
    let tx = db.transaction().unwrap();
    let mut once = owned("once", "visualizer", Source::Job { id: "j".into() });
    once.spec.expires = Expires::AfterFire;
    store::create(&tx, "r", &once).unwrap().unwrap();
    let mut polled = owned("poll", "visualizer", Source::File { glob: "*.csv".into() });
    polled.spec.every = Every::Interval { ms: 100 };
    store::create(&tx, "r", &polled).unwrap().unwrap();
    let mut r = Recorder::default();
    assert!(tick(&tx, "r", 0, &mut r).unwrap().fired.is_empty());
    let fired = tick(&tx, "r", 50, &mut r).unwrap().fired;
    assert_eq!(fired.iter().map(|f| f.monitor.id.as_str()).collect::<Vec<_>>(), ["once"], "poll not due before 100 ms");
    assert_eq!(fired[0].observed_at_ms, 50);
    tick(&tx, "r", 60, &mut r).unwrap();
    assert!(store::load(&tx, "r", "once").unwrap().is_none(), "after_fire monitor removed");
    let fired = tick(&tx, "r", 100, &mut r).unwrap().fired;
    assert_eq!(fired.iter().map(|f| f.monitor.id.as_str()).collect::<Vec<_>>(), ["poll"]);
}

#[test]
fn tool_handlers_return_typed_refusals() {
    let mut db = db();
    let tx = db.transaction().unwrap();
    let args = r#"{"id":"p","spec":{"source":{"type":"probe","command":"ls"},"condition":{"type":"changed"},
        "every":{"type":"interval","ms":1000},"debounce_ms":0,"cooldown_ms":0,"on_fire":{"badge":{"type":"none"}},
        "expires":{"type":"run_end"},"retention":"run_scoped"}}"#;
    use super::tools::{ListArgs, monitor_create, monitor_list};
    let created = monitor_create(&tx, "r", "advisor", serde_json::from_str(args).unwrap()).unwrap();
    let out = serde_json::to_string(&created).unwrap();
    assert!(out.contains("probe_needs_approval"), "{out}");
    assert!(serde_json::from_str::<ListArgs>(r#"{"x":1}"#).is_err());
    let listed = monitor_list(&tx, "r", serde_json::from_str("{}").unwrap()).unwrap();
    assert!(serde_json::to_string(&listed).unwrap().contains("\"pending\""));
}

#[test]
fn manage_monitors_grant_changes_others_monitors() {
    let mut db = db();
    let tx = db.transaction().unwrap();
    store::create(&tx, "r", &owned("m", "advisor", Source::Job { id: "j".into() })).unwrap().unwrap();
    let s = spec(Source::Job { id: "k".into() }, Condition::Failed {});
    // Guard: without the grant another agent is refused, with it the change lands.
    assert_eq!(store::update(&tx, "r", "manager", false, "m", &s).unwrap(), Err(MonitorRefusal::NotOwner));
    store::update(&tx, "r", "manager", true, "m", &s).unwrap().unwrap();
    assert_eq!(store::list(&tx, "r").unwrap()[0].monitor.owner_role, "advisor");
    store::delete(&tx, "r", "manager", true, "m").unwrap().unwrap();
    assert!(store::list(&tx, "r").unwrap().is_empty());
}

/// Every variant the tool schema admits parses as `CreateArgs`, so schema and types can't drift.
#[test]
fn tool_schema_variants_parse_as_create_args() {
    use super::tools::{CREATE_SCHEMA, CreateArgs};
    let schema: WireJson = serde_json::from_str(CREATE_SCHEMA).unwrap();
    let spec = &schema["properties"]["spec"]["properties"];
    let examples = |key: &str| -> Vec<WireJson> {
        spec[key]["anyOf"]
            .as_array()
            .unwrap()
            .iter()
            .flat_map(|branch| {
                let props = branch["properties"].as_object().unwrap();
                let tags: Vec<WireJson> = match &props["type"] {
                    WireJson::Object(t) if t.contains_key("const") => vec![t["const"].clone()],
                    WireJson::Object(t) => t["enum"].as_array().unwrap().clone(),
                    other => panic!("{other}"),
                };
                tags.into_iter().map(move |tag| {
                    let mut example = serde_json::Map::new();
                    for (name, prop) in props {
                        let value = match (name.as_str(), prop.get("type").and_then(|t| t.as_str())) {
                            ("type", _) => tag.clone(),
                            (_, Some("string")) => serde_json::json!("x"),
                            (_, Some("integer")) => serde_json::json!(1),
                            (_, Some("number")) => serde_json::json!(1.0),
                            _ => prop["enum"][0].clone(),
                        };
                        example.insert(name.clone(), value);
                    }
                    WireJson::Object(example)
                })
            })
            .collect()
    };
    let base = serde_json::json!({
        "source":{"type":"job","id":"j"},"condition":{"type":"failed"},"every":{"type":"on_commit"},
        "debounce_ms":0,"cooldown_ms":0,"on_fire":{"badge":{"type":"none"}},
        "expires":{"type":"run_end"},"retention":"pinned"
    });
    let mut checked = 0;
    for key in ["source", "condition", "every", "expires"] {
        for example in examples(key) {
            let mut candidate = base.clone();
            candidate[key] = example.clone();
            let args = serde_json::json!({"id":"m","spec":candidate});
            serde_json::from_value::<CreateArgs>(args).unwrap_or_else(|e| panic!("{key} {example}: {e}"));
            checked += 1;
        }
    }
    for badge in [serde_json::json!({"type":"none"}), serde_json::json!({"type":"panel","id":"p"})] {
        let mut candidate = base.clone();
        candidate["on_fire"]["badge"] = badge;
        serde_json::from_value::<CreateArgs>(serde_json::json!({"id":"m","spec":candidate})).unwrap();
    }
    for retention in spec["retention"]["enum"].as_array().unwrap() {
        let mut candidate = base.clone();
        candidate["retention"] = retention.clone();
        serde_json::from_value::<CreateArgs>(serde_json::json!({"id":"m","spec":candidate})).unwrap();
    }
    // 7 sources + 10 conditions + 2 cadences + 3 expiries.
    assert_eq!(checked, 22);
}

/// A source whose observation folds rows: `pending` rows (values 1, 2, ...) arrive before
/// the current observation, which carries the next value. It honours `max` as the bridge does.
struct Folding {
    pending: usize,
    seq: u64,
}
impl Observe for Folding {
    fn observe(&mut self, _: &Source) -> anyhow::Result<Result<Observation, ObservationRefused>> {
        self.seq += 1 + self.pending as u64;
        Ok(Ok(obs(&self.seq.to_string(), self.seq as f64)))
    }
    fn backlog(&mut self, _: &Source, field: &str, after: &str, max: usize) -> anyhow::Result<super::tick::Backlog> {
        assert_eq!(field, "score");
        let after: u64 = after.parse()?;
        let rows: Vec<_> = (after + 1..self.seq)
            .map(|seq| super::tick::BacklogRow { digest: seq.to_string(), value: seq as f64 })
            .collect();
        let skipped = rows.len().saturating_sub(max) as u64;
        Ok(super::tick::Backlog { rows: rows.into_iter().take(max).collect(), skipped })
    }
}

/// Guard: `rust_monitor_backlog_rows_max` in `tick::replayed`. A backlog of rising values
/// replays each row in order (one `new_best` fire per row, then the current observation);
/// past the bound the oldest rows replay and the rest are a typed truncation.
#[test]
fn a_backlog_replays_each_row_in_order_up_to_the_bound() {
    use engine_core::limits::MONITOR_BACKLOG_ROWS_MAX;
    let mut db = db();
    let tx = db.transaction().unwrap();
    let best = Monitor {
        id: "best".into(),
        owner_role: "advisor".into(),
        spec: spec(Source::Job { id: "j".into() }, Condition::NewBest { field: "score".into(), better: Better::Higher }),
    };
    store::create(&tx, "r", &best).unwrap().unwrap();
    let mut source = Folding { pending: 0, seq: 0 };
    assert!(tick(&tx, "r", 1, &mut source).unwrap().fired.is_empty(), "the baseline fired");
    // Two rows folded away: both replay, in order, then the current observation.
    source.pending = 2;
    let outcome = tick(&tx, "r", 2, &mut source).unwrap();
    let digests: Vec<&str> = outcome.fired.iter().map(|f| f.snapshot.digest.as_str()).collect();
    assert_eq!(digests, ["2", "3", "4"]);
    assert!(outcome.truncated.is_empty());
    // Past the bound: the oldest MAX rows replay, the rest are skipped with a typed fact.
    source.pending = MONITOR_BACKLOG_ROWS_MAX + 3;
    let outcome = tick(&tx, "r", 3, &mut source).unwrap();
    assert_eq!(outcome.fired.len(), MONITOR_BACKLOG_ROWS_MAX + 1, "replayed other than the bound");
    assert_eq!(
        outcome.truncated,
        [super::tick::BacklogTruncated {
            monitor_id: "best".into(),
            field: "score".into(),
            replayed: MONITOR_BACKLOG_ROWS_MAX as u64,
            skipped: 3,
        }]
    );
}
