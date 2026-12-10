//! SYN-6427 end to end on a real journal: a run configured with the fixture agent set
//! (`advisor_profile.json`: the Advisor's launch and ask signals plus monitor templates, staged
//! here, not in the shipped defaults) wakes the Advisor through the production ticker, and its
//! woken Side turn runs `run_steps` against a scripted step transport.
//!
//! - a Hillclimb launch: the setup turn carries the instantiated templates and creates them;
//! - a planted train-only win: the judge context carries the held-out evidence, and the
//!   Advisor's "don't promote" steer reaches core;
//! - a held-out regression monitor fires and its judge context is built;
//! - a healthy run fires no regression, and the Advisor only summarizes.
// Public edition: the Hillclimb-driven cases are compiled out, so their helpers go unused. lane:pubedition
#![cfg_attr(feature = "public-edition", allow(dead_code, unused_imports))]

use crate::{
    advice::jobs::Claim,
    journal_actor::CommitHints,
    roles::DispatchProvider,
    step_loop::{StepJournal, StepRole, StepTransport},
    step_receipt::StepReceipt,
    step_surface::ChannelSink,
    step_transport::StepCancel,
    turn_actor::{Turn, TurnMsg},
    turn_live::LiveRetries,
    wakes,
};
use anyhow::{Context, Result};
use rusqlite::{Connection, params};
use serde_json::{Value, json, value::RawValue};
use std::sync::{Arc, Mutex};
use tokio::sync::watch;

use super::request;

const RUN: &str = "routing";
const ROLE: &str = "advisor";
const CAMPAIGN: &str = "hc-7";
/// The fixture agent set; it lives beside this test (never under `tests/fixtures/`).
const FIXTURE: &str = include_str!("advisor_profile.json");

/// Step N answers with `script[N]`'s function calls (none past the end) and records requests.
struct Scripted {
    script: Vec<String>,
    sent: Arc<Mutex<Vec<String>>>,
}

impl StepTransport for Scripted {
    async fn send(&mut self, request: &RawValue, idempotency_key: &str) -> Result<StepReceipt> {
        let key = super::step_route::adapter_key(request, idempotency_key)?;
        let step = {
            let mut sent = self.sent.lock().map_err(|_| anyhow::anyhow!("test_sent_poisoned"))?;
            sent.push(request.get().to_owned());
            sent.len() - 1
        };
        let calls = self.script.get(step).cloned().unwrap_or_default();
        let wire = format!(
            r#"{{"provider":"inkling-2-mini","organization":null,"request_idempotency_key":"{key}","shoal_receipt_id":"rcpt_{step}","accounting":{{"usage_record":{{"status":"unreported","reason":"not_reported_by_shoal"}},"funding_source":{{"status":"reported","value":"fs_1"}}}},"pricing":null,"model":"inkling-2-mini","checkpoint":null,"turn":"resp_{step}","step":{step},"messages":[{{"message_id":"m{step}","index":0,"phase":"final","text":"noted","stream_final":true}}],"usage":{{"input_tokens":20,"output_tokens":5,"total_tokens":25}},"fixture":false,"history_verified":false,"function_calls":[{calls}]}}"#
        );
        Ok(serde_json::from_str(&wire)?)
    }
}

/// One scripted function call in the receipt's wire shape.
fn call(id: &str, name: &str, arguments: &Value) -> Result<String> {
    Ok(json!({"arguments": arguments.to_string(), "call_id": id, "name": name}).to_string())
}

struct Directory(std::path::PathBuf);

impl Drop for Directory {
    fn drop(&mut self) {
        drop(std::fs::remove_dir_all(&self.0));
    }
}

/// Whether the Hillclimb campaign launches before the agent set is configured (so its launch
/// precedes the Advisor's signal wakes) or later, inside the test.
#[derive(Clone, Copy, PartialEq)]
enum Campaign {
    Launched,
    NotYet,
}

/// A started run configured with the fixture agent set; with [`Campaign::Launched`], the
/// train and held-out cohorts of [`CAMPAIGN`] exist already.
fn configured(name: &str, campaign: Campaign) -> Result<(Directory, Connection, Option<Cohorts>)> {
    let directory = Directory(std::env::temp_dir().join(format!(
        "advisor-{name}-{}-{}",
        std::process::id(),
        std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos()
    )));
    std::fs::create_dir_all(&directory.0)?;
    let mut db = crate::journal::open(&directory.0)?;
    request(&mut db, json!({"op":"start"}))?;
    // Every production grade names a recorded constraint. Recorded before the agent set, so its
    // `native-tanha` registration precedes the agent's signal wakes.
    request(&mut db, json!({"op":"record","id":"k1","kind":"tanha.constraint","cause":1,"summary":"held-out must not regress"}))?;
    let profile = json!({"protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual","plugins":["hillclimb"],"subagents":"on"});
    let cohorts = match campaign {
        Campaign::Launched => {
            request(&mut db, json!({"op":"configure","profile":profile}))?;
            Some(cohorts_in(&mut db)?)
        }
        Campaign::NotYet => None,
    };
    let agents: Value = serde_json::from_str(FIXTURE)?;
    request(&mut db, json!({"op":"configure","profile":{
        "protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual",
        "plugins": ["hillclimb"], "subagents": "on", "agents": agents
    }}))?;
    // Seed version 1 now, as the first ticker pass would, so fixtures can read the entry.
    crate::wakes::policy::seed(&db, RUN)?;
    Ok((directory, db, cohorts))
}

const POLICY: &str = "1111111111111111111111111111111111111111111111111111111111111111";
const BASELINE: &str = "2222222222222222222222222222222222222222222222222222222222222222";

/// One production Hillclimb op (`hillclimb::apply` through the journal's request path); its seq.
fn op(db: &mut Connection, command: Value) -> Result<i64> {
    let reply = request(db, command)?;
    reply["seq"].as_i64().with_context(|| format!("no receipt seq: {reply}"))
}

/// The production Hillclimb grade path for one cohort of campaign [`CAMPAIGN`]: a campaign
/// revision on the cohort, then a frozen candidate. Returns (campaign seq, candidate seq).
fn cohort(db: &mut Connection, revision: u32, cohort: &str) -> Result<(i64, i64)> {
    let campaign = op(db, json!({"op":"hillclimb.campaign.revise","operation":format!("campaign-{cohort}"),
        "id":CAMPAIGN,"expected_revision":revision,"cohort":cohort,"objective":"raise held-out score"}))?;
    let candidate = op(db, json!({"op":"hillclimb.candidate.freeze","operation":format!("candidate-{cohort}"),
        "campaign":campaign,"candidate":format!("cand-{cohort}"),"policy_sha256":POLICY,
        "artifact":{"scope":"workspace","id":"policy","revision":1,"digest":POLICY}}))?;
    Ok((campaign, candidate))
}

/// Train and held-out cohorts of [`CAMPAIGN`], set up once per run.
struct Cohorts {
    train: (i64, i64),
    heldout: (i64, i64),
    constraint: i64,
}

fn cohorts_in(db: &mut Connection) -> Result<Cohorts> {
    let constraint = db.query_row(
        "SELECT seq FROM native_domain_events WHERE run=? AND kind='tanha.constraint.recorded'",
        [RUN],
        |r| r.get(0),
    )?;
    Ok(Cohorts { train: cohort(db, 0, "train")?, heldout: cohort(db, 1, "heldout")?, constraint })
}

/// The cohorts launched inside a test, through the running journal.
async fn cohorts(journal: &crate::Journal) -> Result<Cohorts> {
    journal.transact(cohorts_in).await
}

static GRADES: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);

/// A production Hillclimb grade (`hillclimb.grade.record`): its numeric `campaign` is the
/// cohort's campaign revision seq, never the launch target.
async fn grade(journal: &crate::Journal, cohorts: &Cohorts, cohort: &str, value: f64) -> Result<i64> {
    let (campaign, candidate) = if cohort == "heldout" { cohorts.heldout } else { cohorts.train };
    let n = GRADES.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
    let command = json!({"op":"hillclimb.grade.record","operation":format!("grade-{n}"),
        "campaign":campaign,"candidate":candidate,"constraint":cohorts.constraint,"evaluator":"heldout-eval",
        "cohort":cohort,"seed":1,"metric":"score","unit":"points","baseline_sha256":BASELINE,
        "baseline":0.5,"candidate_value":value,"measurement":"scored"});
    journal.transact(move |db| op(db, command)).await
}

/// Create the fixture's Hillclimb templates for [`CAMPAIGN`] directly (the setup test proves
/// the setup turn does this through `monitor_create`).
async fn watch_campaign(journal: &crate::Journal) -> Result<()> {
    journal
        .transact(|db| {
            let tx = db.transaction()?;
            let entry = advisor_entry(&tx)?;
            let launch = crate::side_judge::Launch { kind: crate::profile_agents::LaunchKind::Hillclimb, target: CAMPAIGN.into() };
            for planned in crate::side_judge::setup_plan(&entry, &launch) {
                let spec = serde_json::from_value(planned.spec)?;
                let monitor = crate::monitors::model::Monitor { id: planned.id, owner_role: ROLE.into(), spec };
                crate::monitors::store::create(&tx, RUN, &monitor)?.map_err(|refusal| anyhow::anyhow!("{refusal:?}"))?;
            }
            tx.commit()?;
            Ok(())
        })
        .await
}

fn advisor_entry(tx: &rusqlite::Transaction) -> Result<crate::profile_agents::AgentEntry> {
    crate::profile_agents::store::active(tx, RUN)?
        .and_then(|set| set.agents.into_iter().find(|entry| entry.name == ROLE))
        .context("the fixture set has no advisor entry")
}

/// The text of the woken input `id`.
fn woken_text(reader: &Connection, id: &str) -> Result<Value> {
    let text: String = reader.query_row(
        "SELECT json_extract(entry,'$.submission.parts[0].text') FROM input_queue WHERE run=? AND id=?",
        params![RUN, id],
        |r| r.get(0),
    )?;
    Ok(serde_json::from_str(&text)?)
}

/// Run the claimed advisor dispatch through the real `run_steps`; returns (id, requests sent).
async fn run_claimed(journal: &crate::Journal, claim: Option<Claim>, script: Vec<String>) -> Result<(String, Vec<String>)> {
    let Some(Claim::Dispatch { run, id, work }) = claim else {
        anyhow::bail!("the ticker pass did not dispatch the woken advisor input");
    };
    assert_eq!(run, RUN);
    assert_eq!(work.role(), ROLE);
    assert!(work.provider() == DispatchProvider::Inkling);
    let stepped = journal.transact(move |db| crate::step_surface::run_step_role(db, RUN, ROLE)).await?;
    assert_eq!(stepped, StepRole::Side);
    let live = LiveRetries::default();
    let turn = Turn::for_test(journal, &live, RUN, &id, DispatchProvider::Inkling);
    let (_controls_tx, mut controls) = watch::channel(TurnMsg::ControlsCommitted);
    let sent = Arc::new(Mutex::new(Vec::new()));
    let shared = Arc::clone(&sent);
    let mut transport = move |_sink: ChannelSink| {
        Ok((Scripted { script: script.clone(), sent: Arc::clone(&shared) }, StepCancel::new()))
    };
    crate::step_surface::run_steps(&turn, &work, stepped, &mut controls, &mut transport).await?;
    let sent = sent.lock().map_err(|_| anyhow::anyhow!("test_sent_poisoned"))?.clone();
    Ok((id, sent))
}

fn monitors(reader: &Connection) -> Result<Vec<(String, String)>> {
    let mut statement = reader.prepare("SELECT id,approval FROM monitors_v1 WHERE run=? AND owner_role=? ORDER BY id")?;
    let rows = statement.query_map([RUN, ROLE], |r| Ok((r.get(0)?, r.get(1)?)))?.collect::<rusqlite::Result<_>>()?;
    Ok(rows)
}

/// `(to, text)` of every message the advisor sent.
fn steers(reader: &Connection) -> Result<Vec<(String, String)>> {
    let mut statement = reader.prepare(
        "SELECT json_extract(payload,'$.to'),json_extract(payload,'$.summary') FROM events
         WHERE run=? AND kind='agent.message' AND json_extract(payload,'$.from')=? ORDER BY seq",
    )?;
    let rows = statement.query_map([RUN, ROLE], |r| Ok((r.get(0)?, r.get(1)?)))?.collect::<rusqlite::Result<_>>()?;
    Ok(rows)
}

fn notices(reader: &Connection) -> Result<i64> {
    Ok(reader.query_row(
        "SELECT count(*) FROM events WHERE run=? AND kind='agent.notice' AND json_extract(payload,'$.from')=?",
        [RUN, ROLE],
        |r| r.get(0),
    )?)
}

/// The fired wake keys of one pass.
fn fired_keys(pass: &wakes::ticker::TickerPass) -> Vec<String> {
    pass.wakes.fired.iter().map(|w| format!("{}:{}", w.role, w.key)).collect()
}

/// A claim reserves a provider turn, which needs an absolute provider interpreter; like the
/// other routing tests, re-run in a child whose interpreter is this binary.
fn in_child(test: &str) -> Result<bool> {
    if std::env::var_os("SYNTH_CODE_PROVIDER_PYTHON").is_some() {
        return Ok(false);
    }
    let status = std::process::Command::new(std::env::current_exe()?)
        .args(["--exact", test, "--include-ignored"])
        .env("SYNTH_CODE_PROVIDER_PYTHON", std::env::current_exe()?)
        .status()?;
    anyhow::ensure!(status.success(), "{test} failed in its child");
    Ok(true)
}

fn runtime() -> Result<tokio::runtime::Runtime> {
    Ok(tokio::runtime::Builder::new_current_thread().enable_all().build()?)
}

// Hillclimb campaigns are beta-only; the public edition's typed refusal is
// `public_hillclimb_campaign_is_refused_typed_with_the_pack_on`. lane:pubedition
#[cfg(not(feature = "public-edition"))]
#[test]
fn a_hillclimb_launch_wakes_a_setup_turn_whose_monitors_fire_on_its_grades() -> Result<()> {
    if in_child("journal::routing_tests::advisor::a_hillclimb_launch_wakes_a_setup_turn_whose_monitors_fire_on_its_grades")? {
        return Ok(());
    }
    runtime()?.block_on(async {
        let (directory, db, _) = configured("setup", Campaign::NotYet)?;
        let (journal, _writer) = crate::Journal::start(db, &directory.0, CommitHints::default())?;
        let reader = Connection::open(directory.0.join("journal.sqlite"))?;
        wakes::ticker::pass(&journal, 1_000).await?;
        // The real launch: the first campaign revision registers the Hillclimb source.
        let hc = cohorts(&journal).await?;
        let fired = wakes::ticker::pass(&journal, 2_000).await?;
        assert_eq!(fired_keys(&fired).len(), 1, "one launch wakes the advisor once: {:?}", fired_keys(&fired));
        let Some(Claim::Dispatch { id, .. }) = &fired.claim else { anyhow::bail!("no claim") };
        let woken = woken_text(&reader, id)?;
        let planned = woken.pointer("/setup/monitor_create").and_then(Value::as_array).context("no setup plan")?.clone();
        assert_eq!(woken.pointer("/setup/launch/kind"), Some(&json!("hillclimb")));
        let target = woken.pointer("/setup/launch/target").and_then(Value::as_str).context("no target")?.to_owned();
        assert_eq!(target, "native-hillclimb", "the launch target is the registered source id");
        let ids: Vec<&str> = planned.iter().filter_map(|m| m["id"].as_str()).collect();
        assert_eq!(
            ids,
            ["native-hillclimb-new-best", "native-hillclimb-heldout-regressed", "native-hillclimb-finished", "native-hillclimb-failed", "native-hillclimb-heldout-floor"],
            "the Hillclimb templates were not instantiated for the target, or another template leaked in"
        );
        // The scripted Advisor issues exactly the planned `monitor_create` calls.
        let calls = planned
            .iter()
            .enumerate()
            .map(|(n, m)| call(&format!("c{n}"), "monitor_create", m))
            .collect::<Result<Vec<_>>>()?
            .join(",");
        let (_, sent) = run_claimed(&journal, fired.claim, vec![calls]).await?;
        assert!(sent[0].contains("native-hillclimb-heldout-regressed"), "the setup plan did not reach the model");
        let created = monitors(&reader)?;
        assert_eq!(created.len(), 5, "{created:?}");
        assert!(created.iter().all(|(_, approval)| approval == "approved"), "{created:?}");
        // Production grades (numeric `campaign`) reach the monitors on the source id.
        grade(&journal, &hc, "train", 0.70).await?;
        grade(&journal, &hc, "heldout", 0.60).await?;
        wakes::ticker::pass(&journal, 3_000).await?;
        grade(&journal, &hc, "heldout", 0.40).await?;
        let fired = wakes::ticker::pass(&journal, 4_000).await?;
        assert!(
            fired_keys(&fired).contains(&"advisor:monitor:native-hillclimb-heldout-regressed".to_owned()),
            "a production held-out regression did not fire the launched monitor: {:?}",
            fired_keys(&fired)
        );
        Ok(())
    })
}

#[test]
fn a_job_launch_template_with_a_probe_waits_for_approval() -> Result<()> {
    let (_directory, mut db, _) = configured("probe", Campaign::NotYet)?;
    let tx = db.transaction()?;
    let entry = advisor_entry(&tx)?;
    let launch = crate::side_judge::Launch { kind: crate::profile_agents::LaunchKind::Job, target: "job-3".into() };
    let plan = crate::side_judge::setup_plan(&entry, &launch);
    assert_eq!(plan.len(), 1);
    assert_eq!(plan[0].spec["source"]["command"], json!("status job-3"));
    let args = serde_json::from_value(json!({"id": plan[0].id, "spec": plan[0].spec}))?;
    let output = crate::monitors::tools::monitor_create(&tx, RUN, ROLE, args)?;
    assert!(
        matches!(output, crate::monitors::tools::MonitorToolOutput::Refused {
            refusal: crate::monitors::store::MonitorRefusal::ProbeNeedsApproval { .. }
        }),
        "a probe template must become a pending approval: {output:?}"
    );
    Ok(())
}

// Hillclimb campaigns are beta-only; the public edition's typed refusal is
// `public_hillclimb_campaign_is_refused_typed_with_the_pack_on`. lane:pubedition
#[cfg(not(feature = "public-edition"))]
#[test]
fn a_train_only_win_puts_heldout_evidence_in_the_judge_context_and_the_steer_reaches_core() -> Result<()> {
    if in_child("journal::routing_tests::advisor::a_train_only_win_puts_heldout_evidence_in_the_judge_context_and_the_steer_reaches_core")? {
        return Ok(());
    }
    runtime()?.block_on(async {
        let (directory, db, hc) = configured("trainwin", Campaign::Launched)?;
        let hc = hc.context("no cohorts")?;
        let (journal, _writer) = crate::Journal::start(db, &directory.0, CommitHints::default())?;
        let reader = Connection::open(directory.0.join("journal.sqlite"))?;
        watch_campaign(&journal).await?;
        grade(&journal, &hc, "train", 0.60).await?;
        grade(&journal, &hc, "heldout", 0.50).await?;
        wakes::ticker::pass(&journal, 1_000).await?;
        // Train jumps; held-out stays flat: a train-only win.
        grade(&journal, &hc, "train", 0.90).await?;
        grade(&journal, &hc, "heldout", 0.49).await?;
        let fired = wakes::ticker::pass(&journal, 2_000).await?;
        assert_eq!(fired_keys(&fired), ["advisor:monitor:hc-7-new-best"]);
        let Some(Claim::Dispatch { id, .. }) = &fired.claim else { anyhow::bail!("no claim") };
        let woken = woken_text(&reader, id)?;
        let evidence = woken.pointer("/judge/evidence").and_then(Value::as_array).context("no evidence")?;
        assert!(
            evidence.iter().any(|e| e["fact"]["cohort"] == json!("heldout") && e["fact"]["candidate_value"] == json!(0.49)),
            "the judge context lacks the held-out evidence: {woken}"
        );
        assert_eq!(woken.pointer("/judge/hypothesis/objective"), Some(&json!("raise held-out score")));
        assert!(woken.pointer("/wake/trigger/monitor/snapshot").is_some(), "no snapshot: {woken}");
        let steer = "candidate wins on train only; held-out did not improve; don't promote";
        let script = vec![call("c0", "queue_to", &json!({"role": "core", "message": steer}))?];
        let (_, sent) = run_claimed(&journal, fired.claim, script).await?;
        assert!(sent[0].contains("heldout"), "the held-out evidence did not reach the model");
        assert_eq!(steers(&reader)?, [("core".to_owned(), steer.to_owned())], "the steer did not reach core");
        // The steer is now a prior recommendation for the Advisor's next judge turn.
        let prior = journal
            .transact(|db| {
                let tx = db.transaction()?;
                let entry = advisor_entry(&tx)?;
                crate::side_judge::judge_context(&tx, RUN, &entry)
            })
            .await?;
        let prior = prior.prior_recommendations.context("no prior item")?;
        assert_eq!(prior.len(), 1);
        assert_eq!((prior[0].kind, prior[0].text.as_str()), (crate::side_judge::PriorKind::Steer, steer));
        Ok(())
    })
}

// Hillclimb campaigns are beta-only; the public edition's typed refusal is
// `public_hillclimb_campaign_is_refused_typed_with_the_pack_on`. lane:pubedition
#[cfg(not(feature = "public-edition"))]
#[test]
fn a_heldout_regression_fires_its_monitor_and_builds_the_judge_context() -> Result<()> {
    if in_child("journal::routing_tests::advisor::a_heldout_regression_fires_its_monitor_and_builds_the_judge_context")? {
        return Ok(());
    }
    runtime()?.block_on(async {
        let (directory, db, hc) = configured("regressed", Campaign::Launched)?;
        let hc = hc.context("no cohorts")?;
        let (journal, _writer) = crate::Journal::start(db, &directory.0, CommitHints::default())?;
        let reader = Connection::open(directory.0.join("journal.sqlite"))?;
        watch_campaign(&journal).await?;
        grade(&journal, &hc, "train", 0.70).await?;
        grade(&journal, &hc, "heldout", 0.60).await?;
        wakes::ticker::pass(&journal, 1_000).await?;
        grade(&journal, &hc, "heldout", 0.40).await?;
        let fired = wakes::ticker::pass(&journal, 2_000).await?;
        assert_eq!(fired_keys(&fired), ["advisor:monitor:hc-7-heldout-regressed"]);
        let Some(Claim::Dispatch { id, .. }) = &fired.claim else { anyhow::bail!("no claim") };
        let woken = woken_text(&reader, id)?;
        assert_eq!(woken.pointer("/wake/trigger/monitor/snapshot/fields/heldout"), Some(&json!(0.4)), "{woken}");
        assert_eq!(woken.pointer("/judge/hypothesis/status"), Some(&json!("stated")));
        let evidence = woken.pointer("/judge/evidence").and_then(Value::as_array).context("no evidence")?;
        assert_eq!(evidence.len(), 3);
        for row in evidence {
            assert_eq!(row.pointer("/fact/confidence_interval"), Some(&Value::Null), "{row}");
        }
        assert_eq!(woken.pointer("/judge/prior_recommendations"), Some(&json!([])));
        let (_, sent) = run_claimed(&journal, fired.claim, Vec::new()).await?;
        assert!(sent[0].contains("hc-7-heldout-regressed"));
        Ok(())
    })
}

// Hillclimb campaigns are beta-only; the public edition's typed refusal is
// `public_hillclimb_campaign_is_refused_typed_with_the_pack_on`. lane:pubedition
#[cfg(not(feature = "public-edition"))]
#[test]
fn a_healthy_run_fires_no_regression_and_the_advisor_only_summarizes() -> Result<()> {
    if in_child("journal::routing_tests::advisor::a_healthy_run_fires_no_regression_and_the_advisor_only_summarizes")? {
        return Ok(());
    }
    runtime()?.block_on(async {
        let (directory, db, hc) = configured("healthy", Campaign::Launched)?;
        let hc = hc.context("no cohorts")?;
        let (journal, _writer) = crate::Journal::start(db, &directory.0, CommitHints::default())?;
        let reader = Connection::open(directory.0.join("journal.sqlite"))?;
        watch_campaign(&journal).await?;
        grade(&journal, &hc, "train", 0.60).await?;
        grade(&journal, &hc, "heldout", 0.55).await?;
        wakes::ticker::pass(&journal, 1_000).await?;
        grade(&journal, &hc, "train", 0.70).await?;
        grade(&journal, &hc, "heldout", 0.65).await?;
        let fired = wakes::ticker::pass(&journal, 2_000).await?;
        assert_eq!(fired_keys(&fired), ["advisor:monitor:hc-7-new-best"], "a healthy run fired a regression");
        let summary = json!({"text": "train +0.10 and held-out +0.10 on one seed; wait for more seeds", "level": "info"});
        let (_, sent) = run_claimed(&journal, fired.claim, vec![call("c0", "notify_user", &summary)?]).await?;
        assert_eq!(sent.len(), 2);
        assert_eq!(notices(&reader)?, 1, "the advisor did not summarize");
        assert!(steers(&reader)?.is_empty(), "the advisor steered a healthy run");
        Ok(())
    })
}

/// Every queued input's text for the advisor, parsed.
fn advisor_inputs(reader: &Connection) -> Result<Vec<Value>> {
    let mut statement = reader.prepare(
        "SELECT json_extract(entry,'$.submission.parts[0].text') FROM input_queue WHERE run=? ORDER BY message_seq",
    )?;
    let texts = statement.query_map([RUN], |r| r.get::<_, String>(0))?.collect::<rusqlite::Result<Vec<_>>>()?;
    Ok(texts.into_iter().filter_map(|text| serde_json::from_str(&text).ok()).collect())
}

#[test]
fn an_owner_watch_request_keeps_setup_on_the_direct_turn() -> Result<()> {
    if in_child("journal::routing_tests::advisor::an_owner_watch_request_keeps_setup_on_the_direct_turn")? {
        return Ok(());
    }
    runtime()?.block_on(async {
        let (directory, db, _) = configured("watch", Campaign::NotYet)?;
        let (journal, _writer) = crate::Journal::start(db, &directory.0, CommitHints::default())?;
        wakes::ticker::pass(&journal, 1_000).await?;
        // Real owner input: `input.received` names the role in `target`, not `role`.
        let asked = "watch Job-3 / ../{target}";
        journal
            .transact(move |db| {
                request(db, json!({"op":"submit_input","id":"ask-1","target":ROLE,
                    "parts":[{"type":"text","text":asked}],"expected_turn_id":null}))
            })
            .await?;
        let pass = wakes::ticker::pass(&journal, 2_000).await?;
        assert!(fired_keys(&pass).is_empty(), "the direct ask also woke Advisor");
        let Some(Claim::Dispatch { id, work, .. }) = pass.claim else {
            anyhow::bail!("no direct Advisor turn was dispatched");
        };
        assert_eq!(id, "ask-1");
        let supplemental = work
            .context()
            .lines()
            .find_map(|line| line.strip_prefix("Side-agent context for the owner's request: "))
            .context("no supplemental setup on the direct turn")?;
        let supplemental: Value = serde_json::from_str(supplemental)?;
        let setup = &supplemental["setup"];
        assert_eq!(setup["launch"], json!({"kind": "watch", "target": "job-3-target"}));
        assert_eq!(setup["asked"]["text"], json!(asked), "the setup does not carry the owner's text");
        let planned = setup["monitor_create"].as_array().context("no plan")?;
        assert_eq!(planned.len(), 1);
        assert_eq!(planned[0]["id"], json!("watch-job-3-target"));
        assert_eq!(planned[0]["spec"]["source"], json!({"type": "job", "id": "job-3-target"}));
        Ok(())
    })
}

#[test]
fn ordinary_owner_question_to_advisor_omits_watch_setup() -> Result<()> {
    if in_child("journal::routing_tests::advisor::ordinary_owner_question_to_advisor_omits_watch_setup")? {
        return Ok(());
    }
    runtime()?.block_on(async {
        let (directory, db, _) = configured("ordinary-ask", Campaign::NotYet)?;
        let (journal, _writer) = crate::Journal::start(db, &directory.0, CommitHints::default())?;
        wakes::ticker::pass(&journal, 1_000).await?;
        journal
            .transact(|db| {
                request(db, json!({"op":"submit_input","id":"ask-q","target":ROLE,
                    "parts":[{"type":"text","text":"Why did world-22 regress on collect_iron?"}],
                    "expected_turn_id":null}))
            })
            .await?;
        let pass = wakes::ticker::pass(&journal, 2_000).await?;
        assert!(fired_keys(&pass).is_empty(), "ordinary direct ask also fired a wake");
        let Some(Claim::Dispatch { id, work, .. }) = pass.claim else {
            anyhow::bail!("no direct Advisor turn was dispatched");
        };
        assert_eq!(id, "ask-q");
        if let Some(line) = work
            .context()
            .lines()
            .find_map(|line| line.strip_prefix("Side-agent context for the owner's request: "))
        {
            let supplemental: Value = serde_json::from_str(line)?;
            assert!(supplemental.get("setup").is_none(), "ordinary question produced watch setup: {supplemental}");
        }
        Ok(())
    })
}

#[test]
fn direct_owner_asks_route_once_for_all_three_side_roles_across_restart() -> Result<()> {
    if in_child("journal::routing_tests::advisor::direct_owner_asks_route_once_for_all_three_side_roles_across_restart")? {
        return Ok(());
    }
    runtime()?.block_on(async {
        let directory = Directory(std::env::temp_dir().join(format!(
            "advisor-direct-all-side-roles-{}-{}",
            std::process::id(),
            std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos()
        )));
        std::fs::create_dir_all(&directory.0)?;
        std::fs::write(directory.0.join("synth-code.toml"), crate::agent_tools::policy_with_side_grant("")?)?;
        let db = crate::journal::open(&directory.0)?;
        let (journal, writer) = crate::Journal::start(db, &directory.0, CommitHints::default())?;
        journal
            .transact(|db| {
                request(db, json!({"op":"start"}))?;
                #[cfg(feature = "public-edition")]
                {
                    let tx = db.transaction()?;
                    crate::edition::test_pack_on(&tx, RUN)?;
                    tx.commit()?;
                }
                request(db, json!({"op":"configure","profile":{
                    "protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini",
                    "wake":"manual","subagents":"on",
                    "agents":crate::profile_agents::defaults()?
                }}))
            })
            .await?;
        wakes::ticker::pass(&journal, 1_000).await?;
        let roles = ["advisor", "manager", "visualizer"];
        let mut claimed = Vec::new();
        for (idx, role) in roles.iter().enumerate() {
            let input_id = format!("direct-{role}");
            let role_owned = (*role).to_owned();
            journal
                .transact(move |db| {
                    request(db, json!({"op":"submit_input","id":input_id,"target":role_owned,
                        "parts":[{"type":"text","text":"Share a concise status update."}],
                        "expected_turn_id":null}))
                })
                .await?;
            let pass = wakes::ticker::pass(&journal, 2_000 + i64::try_from(idx)? * 1_000).await?;
            assert!(pass.wakes.fired.is_empty(), "{role} also fired a duplicate wake: {:?}", pass.wakes.fired);
            let Some(Claim::Dispatch { id, .. }) = pass.claim else {
                anyhow::bail!("no direct turn dispatched for {role}");
            };
            claimed.push(id);
        }
        assert_eq!(claimed, vec!["direct-advisor", "direct-manager", "direct-visualizer"]);
        drop(journal);
        drop(writer);

        // Reopen journal (restart) and confirm zero duplicate wakes or re-admissions fire.
        let reopened_db = crate::journal::open(&directory.0)?;
        let (reopened, _writer2) = crate::Journal::start(reopened_db, &directory.0, CommitHints::default())?;
        let after_restart = wakes::ticker::pass(&reopened, 10_000).await?;
        assert!(after_restart.wakes.fired.is_empty(), "duplicate wake fired after restart: {:?}", after_restart.wakes.fired);
        assert!(after_restart.claim.is_none(), "unexpected duplicate claim after restart");
        let reader = Connection::open(directory.0.join("journal.sqlite"))?;
        let wake_count: i64 = reader.query_row("SELECT count(*) FROM events WHERE run=? AND kind='wake.fired'", [RUN], |r| r.get(0))?;
        assert_eq!(wake_count, 0);
        for role in roles {
            let inputs: i64 = reader.query_row(
                "SELECT count(*) FROM input_queue WHERE run=?1 AND target=?2",
                rusqlite::params![RUN, role],
                |r| r.get(0),
            )?;
            assert_eq!(inputs, 1, "expected exactly one input for {role}");
            let disposition: String = reader.query_row(
                "SELECT disposition FROM wake_deliveries WHERE run=?1 AND role=?2 AND input_id=?3",
                rusqlite::params![RUN, role, format!("direct-{role}")],
                |r| r.get(0),
            )?;
            assert_eq!(disposition, "superseded", "expected superseded wake delivery for {role}");
        }
        Ok(())
    })
}

// Hillclimb campaigns are beta-only; the public edition's typed refusal is
// `public_hillclimb_campaign_is_refused_typed_with_the_pack_on`. lane:pubedition
#[cfg(not(feature = "public-edition"))]
#[test]
fn more_than_a_read_bound_of_grades_before_a_fire_still_fires_on_the_latest() -> Result<()> {
    if in_child("journal::routing_tests::advisor::more_than_a_read_bound_of_grades_before_a_fire_still_fires_on_the_latest")? {
        return Ok(());
    }
    runtime()?.block_on(async {
        let (directory, db, hc) = configured("many", Campaign::Launched)?;
        let hc = hc.context("no cohorts")?;
        let (journal, _writer) = crate::Journal::start(db, &directory.0, CommitHints::default())?;
        let reader = Connection::open(directory.0.join("journal.sqlite"))?;
        watch_campaign(&journal).await?;
        grade(&journal, &hc, "train", 0.70).await?;
        grade(&journal, &hc, "heldout", 0.60).await?;
        wakes::ticker::pass(&journal, 1_000).await?;
        let bound = engine_core::limits::READ_JOURNAL_ROWS_MAX;
        for _ in 0..=bound {
            grade(&journal, &hc, "train", 0.70).await?;
        }
        grade(&journal, &hc, "heldout", 0.40).await?;
        let fired = wakes::ticker::pass(&journal, 2_000).await?;
        // Guard: the observer folds every grade (latest per cohort), not the first `bound` rows.
        assert_eq!(fired_keys(&fired), ["advisor:monitor:hc-7-heldout-regressed"]);
        let Some(Claim::Dispatch { id, .. }) = &fired.claim else { anyhow::bail!("no claim") };
        let woken = woken_text(&reader, id)?;
        assert_eq!(woken.pointer("/wake/trigger/monitor/snapshot/fields/heldout"), Some(&json!(0.4)), "{woken}");
        assert_eq!(woken.pointer("/wake/trigger/monitor/snapshot/counts/grades"), Some(&json!(bound + 4)), "{woken}");
        // Guard: the judge evidence is the newest grades within its byte bound, so it ends on
        // the regression and the woken input stays under the inline input bound.
        let evidence = woken.pointer("/judge/evidence").and_then(Value::as_array).context("no evidence")?;
        assert!(!evidence.is_empty() && evidence.len() < bound, "{}", evidence.len());
        assert!(serde_json::to_string(evidence)?.len() <= engine_core::limits::SIDE_JUDGE_EVIDENCE_BYTES_MAX);
        assert_eq!(evidence.last().map(|e| e["fact"]["candidate_value"].clone()), Some(json!(0.4)));
        Ok(())
    })
}

/// lane:pubedition (SYN-6299): the public edition offers the Advisor with the subagents pack on,
/// but its Hillclimb campaign wakes stay beta-only: the campaign op the five Hillclimb cases
/// above drive is refused typed (`edition_unavailable`, feature `hillclimb`).
#[cfg(feature = "public-edition")]
#[test]
fn public_hillclimb_campaign_is_refused_typed_with_the_pack_on() -> Result<()> {
    let directory = Directory(std::env::temp_dir().join(format!(
        "advisor-public-hillclimb-{}-{}",
        std::process::id(),
        std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos()
    )));
    std::fs::create_dir_all(&directory.0)?;
    let mut db = crate::journal::open(&directory.0)?;
    request(&mut db, json!({"op":"start"}))?;
    request(&mut db, json!({"op":"configure","profile":{
        "protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual",
        "plugins":["hillclimb"],"subagents":"on"
    }}))?;
    let refused = request(&mut db, json!({"op":"hillclimb.campaign.revise","operation":"campaign-train",
        "id":CAMPAIGN,"expected_revision":0,"cohort":"train","objective":"raise held-out score"}))
        .err()
        .context("public edition admitted a Hillclimb campaign")?;
    crate::edition::assert_refused(&refused, crate::edition::EditionFeature::Hillclimb);
    Ok(())
}
/// lane:bridge (SYN-6431): one evaluation's Glyph producer, the rows
/// `python/synth_code/workspace_evaluation_glyph.py` writes.
fn evaluation_producer(state: &std::path::Path, operation: &str, train: f64, heldout: f64) -> Result<()> {
    let producer = crate::research_evaluation::glyph_root(state, RUN).join("producers").join(operation);
    std::fs::create_dir_all(&producer)?;
    let row = |seq: u64, kind: &str, body: Value| {
        json!({"schema":"synth.trace-stream-event.v2","run_id":RUN,"producer_id":operation,"epoch":"1",
               "seq":seq,"kind":kind,"subject":format!("evaluation/{operation}"),"body":body}).to_string()
    };
    let measured = |name: &str, value: f64| json!({"name":name,"value":{"kind":"measured","value":value,"unit":"score"}});
    let rows = [
        row(1, "request", json!({"operation":"workspace.evaluate"})),
        row(2, "measurement", measured("heldout.mean_reward", heldout)),
        row(3, "measurement", measured("train.mean_reward", train)),
    ];
    std::fs::write(producer.join("1.ndjson"), rows.join("\n") + "\n")?;
    Ok(())
}

/// lane:bridge: settle one `workspace_evaluate` effect's facts the way delivery does.
async fn settle_evaluation(journal: &crate::Journal, state: &std::path::Path, n: u8, train: f64, heldout: f64) -> Result<()> {
    let operation = format!("{n:x}").repeat(64)[..64].to_owned();
    evaluation_producer(state, &operation, train, heldout)?;
    journal
        .transact(move |db| {
            let tx = db.transaction()?;
            let effect = format!("effect-{n}");
            let output = serde_json::value::to_raw_value(&json!({"effect": effect, "evaluation":
                {"policy_sha256": POLICY, "split": "train", "result": {"mean_reward": train}}}))?;
            let cause: i64 = tx.query_row("SELECT max(seq) FROM events WHERE run=?", [RUN], |r| r.get(0))?;
            crate::research_evaluation::record_evaluation(
                &tx, RUN, &effect, cause, &engine_core::lifecycle::OperationId(operation), &output,
            )?;
            tx.commit()?;
            Ok(())
        })
        .await
}

fn kinds_in_order(reader: &Connection) -> Result<Vec<String>> {
    let mut statement = reader.prepare(
        "SELECT CASE WHEN kind='source.fact' THEN 'source.fact:'||json_extract(payload,'$.kind')
                     WHEN kind='glyph.event' THEN 'glyph.event:'||json_extract(payload,'$.kind')
                     ELSE kind END FROM events WHERE run=? ORDER BY seq",
    )?;
    let rows = statement.query_map([RUN], |r| r.get(0))?.collect::<rusqlite::Result<_>>()?;
    Ok(rows)
}

#[test]
fn a_workspace_evaluation_registers_its_stream_wakes_the_shipped_advisor_and_a_heldout_regression_fires() -> Result<()> {
    let test = "journal::routing_tests::advisor::a_workspace_evaluation_registers_its_stream_wakes_the_shipped_advisor_and_a_heldout_regression_fires";
    if in_child(test)? {
        return Ok(());
    }
    runtime()?.block_on(async {
        let directory = Directory(std::env::temp_dir().join(format!("advisor-eval-{}", std::process::id())));
        drop(std::fs::remove_dir_all(&directory.0));
        std::fs::create_dir_all(&directory.0)?;
        let mut db = crate::journal::open(&directory.0)?;
        request(&mut db, json!({"op":"start"}))?;
        // The shipped agent set (no `agents` override): the Advisor's real templates.
        request(&mut db, json!({"op":"configure","profile":{
            "protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual","subagents":"on"}}))?;
        crate::wakes::policy::seed(&db, RUN)?;
        let (journal, _writer) = crate::Journal::start(db, &directory.0, CommitHints::default())?;
        let reader = Connection::open(directory.0.join("journal.sqlite"))?;
        wakes::ticker::pass(&journal, 1_000).await?;
        settle_evaluation(&journal, &directory.0, 1, 0.70, 0.60).await?;
        let window = i64::try_from(engine_core::limits::GLYPH_METRIC_WINDOW_SECONDS * 1_000)?;
        let fired = wakes::ticker::pass(&journal, 2_000).await?;
        let kinds = kinds_in_order(&reader)?;
        let registered = kinds.iter().position(|k| k == "source.registered").context("no source.registered")?;
        let glyph = kinds.iter().position(|k| k == "glyph.source.registered").context("no glyph registration")?;
        let fact = kinds.iter().position(|k| k == "source.fact:workspace.evaluation.recorded").context("no evaluation fact")?;
        assert!(glyph < fact && registered < fact, "{kinds:?}");
        assert!(kinds.iter().any(|k| k == "glyph.event:request"), "the evaluation's rows were not journaled: {kinds:?}");
        let Some(Claim::Dispatch { id, .. }) = &fired.claim else { anyhow::bail!("no advisor claim: {:?}", fired_keys(&fired)) };
        let woken = woken_text(&reader, id)?;
        assert_eq!(woken.pointer("/setup/launch/kind"), Some(&json!("workspace_evaluation")), "{woken}");
        // A Harbor eval launch is not an evaluation stream: the new templates never plan for it.
        let harbor = journal.transact(|db| {
            let tx = db.transaction()?;
            let entry = advisor_entry(&tx)?;
            let launch = crate::side_judge::Launch { kind: crate::profile_agents::LaunchKind::Eval, target: "harbor-job".into() };
            Ok(crate::side_judge::setup_plan(&entry, &launch).len())
        }).await?;
        assert_eq!(harbor, 0, "a harbor launch planned the workspace evaluation templates");
        assert_eq!(woken.pointer("/setup/launch/target"), Some(&json!(crate::research_evaluation::STREAM)));
        let planned = woken.pointer("/setup/monitor_create").and_then(Value::as_array).context("no setup plan")?.clone();
        let ids: Vec<&str> = planned.iter().filter_map(|m| m["id"].as_str()).collect();
        assert_eq!(ids, ["native-workspace-train-new-best", "native-workspace-heldout-regressed", "native-workspace-evaluation-failed"]);
        let calls = planned.iter().enumerate().map(|(n, m)| call(&format!("c{n}"), "monitor_create", m))
            .collect::<Result<Vec<_>>>()?.join(",");
        run_claimed(&journal, fired.claim, vec![calls]).await?;
        let created = monitors(&reader)?;
        assert_eq!(created.len(), 3, "{created:?}");
        // The first window closes: train and held-out become `glyph.event` metric facts.
        wakes::ticker::pass(&journal, 2_000 + window).await?;
        let metrics: i64 = reader.query_row(
            "SELECT count(*) FROM events WHERE run=? AND kind='glyph.event' AND json_extract(payload,'$.kind')='metric'",
            [RUN], |r| r.get(0))?;
        assert_eq!(metrics, 2, "train and held-out metric facts");
        // A planted held-out regression on the next evaluation fires the shipped monitor.
        settle_evaluation(&journal, &directory.0, 2, 0.90, 0.30).await?;
        wakes::ticker::pass(&journal, 3_000 + window).await?;
        let fired = wakes::ticker::pass(&journal, 3_000 + 2 * window).await?;
        assert!(
            fired_keys(&fired).contains(&"advisor:monitor:native-workspace-heldout-regressed".to_owned()),
            "the held-out regression did not fire: {:?}", fired_keys(&fired)
        );
        // lane:glyphdur (SYN-6431): the same window's train score (0.70 → 0.90) fires the shipped new_best.
        assert!(
            fired_keys(&fired).contains(&"advisor:monitor:native-workspace-train-new-best".to_owned()),
            "the train new_best did not fire: {:?}", fired_keys(&fired)
        );
        // lane:advfail (SYN-6427): a refused evaluation after successes fires the failure monitor.
        refuse_evaluation(&journal, 5).await?;
        let fired = wakes::ticker::pass(&journal, 4_000 + 2 * window).await?;
        assert_eq!(
            failure_fires(&fired), 1,
            "a failure after successes did not fire `native-workspace-evaluation-failed`: {:?}", fired_keys(&fired)
        );
        // Guard: a result naming another effect is refused.
        let refused = journal.transact(move |db| {
            let tx = db.transaction()?;
            let output = serde_json::value::to_raw_value(&json!({"effect": "effect-4", "evaluation": {"policy_sha256": POLICY}}))?;
            Ok(crate::research_evaluation::record_evaluation(&tx, RUN, "effect-other", 1, &engine_core::lifecycle::OperationId("3".repeat(64)), &output)
                .err().map(|error| error.to_string()))
        }).await?;
        assert_eq!(refused.as_deref(), Some("workspace_evaluation_effect_mismatch"));
        // An evaluation whose rows are missing still settles: a typed fault, no recorded fact.
        let recorded = |reader: &Connection| -> Result<i64> {
            Ok(reader.query_row("SELECT count(*) FROM events WHERE run=? AND kind='source.fact'
                 AND json_extract(payload,'$.kind')='workspace.evaluation.recorded'", [RUN], |r| r.get(0))?)
        };
        let before = recorded(&reader)?;
        journal.transact(move |db| {
            let tx = db.transaction()?;
            let output = serde_json::value::to_raw_value(&json!({"effect": "effect-4", "evaluation": {"policy_sha256": POLICY},
                "glyph_fault": "OSError: disk full"}))?;
            crate::research_evaluation::record_evaluation(&tx, RUN, "effect-4", 1, &engine_core::lifecycle::OperationId("4".repeat(64)), &output)?;
            tx.commit()?;
            Ok(())
        }).await?;
        assert_eq!(recorded(&reader)?, before, "a rowless evaluation must not record the evaluation fact");
        let (cause, detail): (String, String) = reader.query_row(
            "SELECT json_extract(payload,'$.cause'),json_extract(payload,'$.detail') FROM events WHERE run=? AND kind=?",
            params![RUN, crate::research_evaluation::GLYPH_MISSING], |r| Ok((r.get(0)?, r.get(1)?)))?;
        assert_eq!((cause.as_str(), detail.as_str()), ("producer_missing", "OSError: disk full"));
        let rejected: i64 = reader.query_row("SELECT rejected FROM glyph_sources WHERE run=?", [RUN], |r| r.get(0))?;
        assert_eq!(rejected, 0);
        Ok(())
    })
}

/// lane:advfail: settle one `workspace_evaluate` refused, as delivery's refused arm does.
async fn refuse_evaluation(journal: &crate::Journal, n: u8) -> Result<()> {
    refuse_evaluation_as(journal, n, true).await
}

/// `typed`: whether the adapter sent a typed refusal (else `refusal` is null).
async fn refuse_evaluation_as(journal: &crate::Journal, n: u8, typed: bool) -> Result<()> {
    journal
        .transact(move |db| {
            let tx = db.transaction()?;
            let cause: i64 = tx.query_row("SELECT max(seq) FROM events WHERE run=?", [RUN], |r| r.get(0))?;
            let refusal = crate::effect_refusal::EffectRefusal {
                code: "workspace_evaluator_refused".into(),
                stage: "evaluate".into(),
                cause: "evaluator_exit_1".into(),
            };
            crate::research_evaluation::record_failure(
                &tx, RUN, &format!("effect-{n}"), cause, &engine_core::lifecycle::OperationId(format!("{n:x}").repeat(64)[..64].to_owned()),
                crate::tool_registry::ToolRefusalCode::ResearchEffectRefused, typed.then_some(&refusal),
            )?;
            tx.commit()?;
            Ok(())
        })
        .await
}

fn failure_fires(pass: &wakes::ticker::TickerPass) -> usize {
    fired_keys(pass).iter().filter(|key| *key == "advisor:monitor:native-workspace-evaluation-failed").count()
}

/// lane:advfail (SYN-6427): the first evaluation of a run fails. Its failure registers the
/// stream (the launch), the setup wake carries the typed cause, and a second failure fires the
/// shipped failure monitor once.
#[test]
fn a_first_evaluation_that_fails_launches_the_advisor_with_its_cause_and_a_second_failure_fires() -> Result<()> {
    let test = "journal::routing_tests::advisor::a_first_evaluation_that_fails_launches_the_advisor_with_its_cause_and_a_second_failure_fires";
    if in_child(test)? {
        return Ok(());
    }
    runtime()?.block_on(async {
        let directory = Directory(std::env::temp_dir().join(format!("advisor-evalfail-{}", std::process::id())));
        drop(std::fs::remove_dir_all(&directory.0));
        std::fs::create_dir_all(&directory.0)?;
        let mut db = crate::journal::open(&directory.0)?;
        request(&mut db, json!({"op":"start"}))?;
        request(&mut db, json!({"op":"configure","profile":{
            "protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual","subagents":"on"}}))?;
        crate::wakes::policy::seed(&db, RUN)?;
        let (journal, _writer) = crate::Journal::start(db, &directory.0, CommitHints::default())?;
        let reader = Connection::open(directory.0.join("journal.sqlite"))?;
        wakes::ticker::pass(&journal, 1_000).await?;
        refuse_evaluation(&journal, 1).await?;
        let fired = wakes::ticker::pass(&journal, 2_000).await?;
        let Some(Claim::Dispatch { id, .. }) = &fired.claim else { anyhow::bail!("no advisor claim: {:?}", fired_keys(&fired)) };
        let woken = woken_text(&reader, id)?;
        assert_eq!(woken.pointer("/setup/launch/kind"), Some(&json!("workspace_evaluation")), "{woken}");
        assert_eq!(
            woken.pointer("/setup/failures/0/fact/refusal/code"), Some(&json!("workspace_evaluator_refused")),
            "the setup wake does not carry the first failure's typed cause: {woken}"
        );
        assert_eq!(woken.pointer("/setup/failures/0/fact/cause"), Some(&json!("refused")), "{woken}");
        let planned = woken.pointer("/setup/monitor_create").and_then(Value::as_array).context("no setup plan")?.clone();
        let calls = planned.iter().enumerate().map(|(n, m)| call(&format!("c{n}"), "monitor_create", m))
            .collect::<Result<Vec<_>>>()?.join(",");
        run_claimed(&journal, fired.claim, vec![calls]).await?;
        let first = wakes::ticker::pass(&journal, 3_000).await?;
        assert_eq!(failure_fires(&first), 0, "the launch failure fired again after setup: {:?}", fired_keys(&first));
        refuse_evaluation_as(&journal, 2, false).await?;
        let second = wakes::ticker::pass(&journal, 4_000).await?;
        assert_eq!(failure_fires(&second), 1, "a second failure did not fire: {:?}", fired_keys(&second));
        // The fired wake's judge evidence carries both failures' typed causes.
        let Some(Claim::Dispatch { id, .. }) = &second.claim else { anyhow::bail!("no claim for the failure wake") };
        let judged = woken_text(&reader, id)?;
        let failed: Vec<&Value> = judged.pointer("/judge/evidence").and_then(Value::as_array).context("no judge evidence")?
            .iter().filter(|item| item["kind"] == json!("workspace.evaluation.failed")).collect();
        assert_eq!(failed.len(), 2, "judge evidence does not carry the failure facts: {judged}");
        assert!(failed.iter().all(|item| item["fact"]["cause"] == json!("refused") && item["fact"]["code"] == json!("research_effect_refused")), "{judged}");
        let quiet = wakes::ticker::pass(&journal, 5_000).await?;
        assert_eq!(failure_fires(&quiet), 0, "an unchanged failure re-fired: {:?}", fired_keys(&quiet));
        Ok(())
    })
}
