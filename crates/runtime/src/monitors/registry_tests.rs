//! Real-journal tests (SYN-6424/6422/6425): probe approvals through the effect path, the
//! `manage_monitors` grant through the real tool registry, and the `monitor.fired` and
//! `agent.profile.applied` facts.
use super::store::{self, Approval};
use crate::profile_agents::{ToolCatalog, store as profiles};
use crate::tool_registry::{StepContext, ToolCall, ToolDispatch, ToolRegistry, ToolSurface};
use anyhow::{Result, bail};
use rusqlite::{Connection, Transaction, params};
use std::path::PathBuf;

const RUN: &str = "monitor-probe-run";
const IDENTITY: &str = "monitor-probe-run/turn-1";
const TURN: &str = "turn-1";

const PROBE_SPEC: &str = r#"{"source":{"type":"probe","command":"git status --short"},"condition":{"type":"changed"},
"every":{"type":"interval","ms":60000},"debounce_ms":0,"cooldown_ms":0,"on_fire":{"badge":{"type":"none"}},
"expires":{"type":"run_end"},"retention":"run_scoped"}"#;
const JOB_SPEC: &str = r#"{"source":{"type":"job","id":"j1"},"condition":{"type":"finished"},
"every":{"type":"on_commit"},"debounce_ms":0,"cooldown_ms":0,"on_fire":{"badge":{"type":"none"}},
"expires":{"type":"run_end"},"retention":"run_scoped"}"#;

struct Journal {
    dir: PathBuf,
    db: Connection,
    cause: i64,
}

impl Drop for Journal {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

/// A real journal with the shipped agent set applied and the monitor tools granted.
fn journal(label: &str) -> Result<Journal> {
    let dir = std::env::temp_dir().join(format!(
        "monitor-probe-{label}-{}-{}",
        std::process::id(),
        std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos()
    ));
    std::fs::create_dir_all(&dir)?;
    let policy = crate::agent_tools::policy_with_side_grant(
        r#""monitor_create", "monitor_update", "monitor_delete", "monitor_list""#,
    )?;
    std::fs::write(dir.join("synth-code.toml"), policy)?;
    let mut db = crate::journal::open(&dir)?;
    let tx = db.transaction()?;
    tx.execute("INSERT INTO runs VALUES(?)", [RUN])?;
    tx.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
    let cause = crate::journal::append_test_fact(&tx, RUN, "run.started", 0, serde_json::json!({}))?;
    tx.execute("INSERT INTO turns VALUES(?,?,'side',?,NULL)", params![RUN, TURN, cause])?;
    let catalog = ToolCatalog::new(crate::tool_registry::catalog_names());
    profiles::seed(&tx, RUN, &crate::profile_agents::defaults()?, &catalog, &profiles::ChangeActor::User)?;
    tx.commit()?;
    Ok(Journal { dir, db, cause })
}

fn step(actor: &str, cause: i64) -> StepContext<'_> {
    StepContext { run: RUN, identity: IDENTITY, step: 0, turn: TURN, actor, cause }
}

fn dispatch(tx: &Transaction, actor: &str, cause: i64, call_id: &str, name: &str, arguments: &str) -> Result<ToolDispatch> {
    ToolRegistry::new(ToolSurface::WorkspaceAndAgent).dispatch(tx, &step(actor, cause), &ToolCall { call_id, name, arguments })
}

fn args(id: &str, spec: &str) -> String {
    format!(r#"{{"id":"{id}","spec":{spec}}}"#)
}

fn output(dispatch: ToolDispatch) -> Result<serde_json::Value> {
    let Some(text) = dispatch.settled_output() else { bail!("monitor tool awaited approval") };
    Ok(serde_json::from_str(&text)?)
}

fn effect_phase(tx: &Transaction, effect: &str) -> Result<String> {
    Ok(tx.query_row("SELECT phase FROM effects WHERE run=? AND id=?", [RUN, effect], |r| r.get(0))?)
}

fn count(tx: &Transaction, kind: &str) -> Result<i64> {
    Ok(tx.query_row("SELECT count(*) FROM events WHERE run=? AND kind=?", params![RUN, kind], |r| r.get(0))?)
}

/// `manager` proposes a probe monitor; returns (effect, digest).
fn propose_probe(journal: &mut Journal, id: &str) -> Result<(String, String)> {
    let tx = journal.db.transaction()?;
    let ToolDispatch::AwaitingApproval { effect_id, digest } =
        dispatch(&tx, "manager", journal.cause, "c1", "monitor_create", &args(id, PROBE_SPEC))?
    else {
        bail!("a probe monitor was created without an approval proposal");
    };
    // Guard: nothing is stored before the user approves.
    assert!(store::load(&tx, RUN, id)?.is_none(), "a probe monitor was stored before approval");
    tx.commit()?;
    Ok((effect_id, digest))
}

fn approve_and_deliver(journal: &mut Journal, effect: &str, digest: &str) -> Result<()> {
    let tx = journal.db.transaction()?;
    crate::effect_delivery::approve(&tx, RUN, effect, digest)?;
    tx.commit()?;
    let crate::effect_delivery::Step::Perform(pending) = crate::effect_delivery::execute(&mut journal.db, RUN, effect, &|| {})? else {
        bail!("approved probe effect did not dispatch");
    };
    let db = &mut journal.db;
    let _finished = pending.perform(&mut |checkpoint| checkpoint.commit(db, &|| {}))?;
    Ok(())
}

#[test]
fn probe_monitor_is_an_approval_and_approval_stores_it() -> Result<()> {
    // Guard: the probe gate in `tools::create_handler` and the MonitorProbe arm in
    // `Settlement::commit`; without either the monitor never lands approved.
    let mut journal = journal("approve")?;
    let (effect, digest) = propose_probe(&mut journal, "p1")?;
    {
        let tx = journal.db.transaction()?;
        let body: String = tx.query_row("SELECT body FROM effects WHERE run=? AND id=?", [RUN, effect.as_str()], |r| r.get(0))?;
        // tests/test_approvals_monitor_probe.py decodes this exact body.
        assert_eq!(body, include_str!("monitor_probe_proposal.json").trim_end());
        assert_eq!(effect_phase(&tx, &effect)?, "proposed");
    }
    approve_and_deliver(&mut journal, &effect, &digest)?;
    let tx = journal.db.transaction()?;
    assert_eq!(effect_phase(&tx, &effect)?, "succeeded");
    let Some(stored) = store::load(&tx, RUN, "p1")? else {
        bail!("approved probe stored");
    };
    assert_eq!((stored.approval, stored.monitor.owner_role.as_str()), (Approval::Approved, "manager"));
    // Named absence: an approved probe is not observable yet, so the ticker never fires it.
    crate::wakes::ticker::journal_pass(&tx, 1_000)?;
    assert_eq!(count(&tx, super::facts::MONITOR_FIRED)?, 0);
    Ok(())
}

#[test]
fn denied_probe_stores_nothing() -> Result<()> {
    // Guard: denial settles the parked call as denied and no delivery path runs.
    let mut journal = journal("deny")?;
    let (effect, digest) = propose_probe(&mut journal, "p1")?;
    let tx = journal.db.transaction()?;
    crate::effect_delivery::deny(&tx, RUN, &effect, &digest)?;
    tx.commit()?;
    assert!(crate::effect_delivery::execute(&mut journal.db, RUN, &effect, &|| {}).is_err());
    let tx = journal.db.transaction()?;
    assert_eq!(effect_phase(&tx, &effect)?, "denied");
    assert!(store::load(&tx, RUN, "p1")?.is_none());
    Ok(())
}

#[test]
fn approved_probe_that_can_no_longer_land_settles_refused() -> Result<()> {
    // Guard: `probe::deliver` returns the store refusal as a typed failure, never a stored row.
    let mut journal = journal("refused")?;
    let (effect, digest) = propose_probe(&mut journal, "p1")?;
    {
        let tx = journal.db.transaction()?;
        let taken = super::model::Monitor { id: "p1".into(), owner_role: "advisor".into(), spec: serde_json::from_str(JOB_SPEC)? };
        if let Err(refusal) = store::create(&tx, RUN, &taken)? {
            bail!("job monitor stored: {refusal:?}");
        }
        tx.commit()?;
    }
    approve_and_deliver(&mut journal, &effect, &digest)?;
    let tx = journal.db.transaction()?;
    assert_eq!(effect_phase(&tx, &effect)?, "refused");
    let failure: String = tx.query_row(
        "SELECT failure FROM effect_delivery WHERE run=? AND id=?",
        [RUN, effect.as_str()],
        |r| r.get(0),
    )?;
    assert!(failure.contains("already_exists"), "{failure}");
    let Some(kept) = store::load(&tx, RUN, "p1")? else {
        bail!("first monitor kept");
    };
    assert_eq!(kept.monitor.owner_role, "advisor");
    Ok(())
}

#[test]
fn monitor_update_on_anothers_monitor_needs_manage_monitors_through_the_registry() -> Result<()> {
    // Guard: `tools::manage` reads the caller's `manage_monitors` grant from the applied set.
    let mut journal = journal("manage")?;
    let tx = journal.db.transaction()?;
    let cause = journal.cause;
    let created = output(dispatch(&tx, "advisor", cause, "c1", "monitor_create", &args("m", JOB_SPEC))?)?;
    assert_eq!(created["output"]["status"], "applied", "{created}");
    let stale = JOB_SPEC.replace(r#"{"type":"finished"}"#, r#"{"type":"failed"}"#);
    let refused = output(dispatch(&tx, "visualizer", cause, "c2", "monitor_update", &args("m", &stale))?)?;
    assert_eq!(refused["output"]["refusal"]["code"], "not_owner", "{refused}");
    let allowed = output(dispatch(&tx, "manager", cause, "c3", "monitor_update", &args("m", &stale))?)?;
    assert_eq!(allowed["output"]["status"], "applied", "{allowed}");
    let Some(stored) = store::load(&tx, RUN, "m")? else {
        bail!("monitor kept");
    };
    assert_eq!(stored.monitor.owner_role, "advisor", "manager edits never take ownership");
    assert_eq!(serde_json::to_value(&stored.monitor.spec.condition)?["type"], "failed");
    Ok(())
}

#[test]
fn a_fired_monitor_journals_monitor_fired_before_its_wake() -> Result<()> {
    // Guard: the `record_fired` line in `wakes::ticker::journal_pass`.
    let mut journal = journal("fired")?;
    let tx = journal.db.transaction()?;
    let spec = r#"{"source":{"type":"journal","kind":"probe.test"},"condition":{"type":"count","kind":"events","at_least":1},
"every":{"type":"on_commit"},"debounce_ms":0,"cooldown_ms":0,"on_fire":{"badge":{"type":"none"}},
"expires":{"type":"after_fire"},"retention":"run_scoped"}"#;
    let monitor = super::model::Monitor { id: "seen".into(), owner_role: "manager".into(), spec: serde_json::from_str(spec)? };
    if let Err(refusal) = store::create(&tx, RUN, &monitor)? {
        bail!("stored: {refusal:?}");
    }
    crate::journal::append_test_fact(&tx, RUN, "probe.test", journal.cause, serde_json::json!({}))?;
    crate::wakes::ticker::journal_pass(&tx, 5_000)?;
    let (seq, payload): (i64, String) = tx.query_row(
        "SELECT seq,payload FROM events WHERE run=? AND kind='monitor.fired'",
        [RUN],
        |r| Ok((r.get(0)?, r.get(1)?)),
    )?;
    let payload: serde_json::Value = serde_json::from_str(&payload)?;
    assert_eq!(payload["monitor_id"], "seen");
    assert_eq!(payload["owner"], "manager");
    assert_eq!(payload["condition"]["type"], "count");
    assert_eq!(payload["evidence"]["counts"]["events"], 1);
    let wake_cause: i64 = tx.query_row("SELECT cause FROM events WHERE run=? AND kind='wake.fired'", [RUN], |r| r.get(0))?;
    assert_eq!(wake_cause, seq, "the owner's wake is caused by monitor.fired");
    Ok(())
}

#[test]
fn applied_profile_version_is_journaled_once_and_never_for_the_seed() -> Result<()> {
    // Guard: the seed check and the exactly-once check in `profile_agents::applied::record`.
    let mut journal = journal("applied")?;
    let tx = journal.db.transaction()?;
    let applied = crate::profile_agents::applied::AGENT_PROFILE_APPLIED;
    profiles::begin_turn(&tx, RUN, "t1")?;
    assert_eq!(crate::profile_agents::applied::record(&tx, RUN, "t1")?, None, "the seed is not an applied change");
    let request: crate::profile_agents::handlers::AgentReviseRequest =
        serde_json::from_str(r#"{"agent":"advisor","revision":{"field":"enabled","value":false},"reason":"quiet"}"#)?;
    let catalog = ToolCatalog::new(crate::tool_registry::catalog_names());
    let actor = profiles::ChangeActor::Agent { name: "manager".into() };
    crate::profile_agents::handlers::agent_revise(&tx, RUN, &actor, &request, &catalog)?;
    assert_eq!(profiles::begin_turn(&tx, RUN, "t2")?, 2);
    assert!(crate::profile_agents::applied::record(&tx, RUN, "t2")?.is_some());
    // A replay of t2, and a later turn under the same version, record nothing new.
    assert_eq!(crate::profile_agents::applied::record(&tx, RUN, "t2")?, None);
    profiles::begin_turn(&tx, RUN, "t3")?;
    assert_eq!(crate::profile_agents::applied::record(&tx, RUN, "t3")?, None);
    assert_eq!(count(&tx, applied)?, 1);
    let payload: String = tx.query_row("SELECT payload FROM events WHERE run=? AND kind=?", [RUN, applied], |r| r.get(0))?;
    let payload: serde_json::Value = serde_json::from_str(&payload)?;
    assert_eq!(payload["version"], 2);
    assert_eq!(payload["by"], serde_json::json!({"kind":"agent","name":"manager"}));
    Ok(())
}

/// Core is granted `monitor_create|update|delete|list` in both beta and public-edition,
/// even on `ToolSurface::Workspace` and with `subagents` off.
#[test]
fn core_receives_and_dispatches_monitor_tools_on_every_surface_even_with_subagents_off() -> Result<()> {
    let dir = std::env::temp_dir().join(format!(
        "monitor-core-shipped-{}-{}",
        std::process::id(),
        std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos()
    ));
    std::fs::create_dir_all(&dir)?;
    let result = (|| -> Result<()> {
        let mut db = crate::journal::open(&dir)?;
        let tx = db.transaction()?;
        tx.execute("INSERT INTO runs VALUES(?)", [RUN])?;
        tx.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
        let cause = crate::journal::append_test_fact(&tx, RUN, "run.started", 0, serde_json::json!({}))?;
        tx.execute("INSERT INTO turns VALUES(?,?,'core',?,NULL)", params![RUN, TURN, cause])?;
        // Profile leaves `subagents` off (the public default).
        let profile = r#"{"protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual"}"#;
        tx.execute("INSERT INTO profiles(run,seq,rev,config) VALUES(?,1,'p1',?)", params![RUN, profile])?;
        let key = crate::turn_steps::StepKey { run: RUN, turn: TURN, step: 0 };
        let hillclimb_spec = r#"{"source":{"type":"hillclimb","run":"craftax-abc"},"condition":{"type":"finished"},
            "every":{"type":"on_commit"},"debounce_ms":0,"cooldown_ms":0,"on_fire":{"badge":{"type":"none"}},
            "expires":{"type":"after_fire"},"retention":"run_scoped"}"#;
        let updated_spec = hillclimb_spec.replace(r#"{"type":"finished"}"#, r#"{"type":"failed"}"#);

        for (label, registry) in [
            ("for_edition", ToolRegistry::for_edition()),
            ("workspace_only", ToolRegistry::new(ToolSurface::Workspace)),
        ] {
            let offered: Vec<&str> = registry
                .step_definitions(&tx, &key, "core")?
                .into_iter()
                .map(|tool| tool.name)
                .collect();
            for tool in ["monitor_create", "monitor_update", "monitor_delete", "monitor_list"] {
                assert!(offered.contains(&tool), "{label}: core missing {tool} in {offered:?}");
            }
            let id = format!("core-hc-{label}");
            let created = output(registry.dispatch(
                &tx,
                &step("core", cause),
                &ToolCall { call_id: "c1", name: "monitor_create", arguments: &args(&id, hillclimb_spec) },
            )?)?;
            assert_eq!(created["output"]["status"], "applied", "{label}: {created}");
            let Some(stored) = store::load(&tx, RUN, &id)? else { bail!("{label}: monitor missing") };
            assert_eq!((stored.monitor.owner_role.as_str(), stored.approval), ("core", Approval::Approved));

            let listed = output(registry.dispatch(
                &tx,
                &step("core", cause),
                &ToolCall { call_id: "c2", name: "monitor_list", arguments: "{}" },
            )?)?;
            assert!(
                listed["output"]["monitors"].as_array().is_some_and(|rows| rows.iter().any(|r| r["monitor"]["id"] == id)),
                "{label}: {listed}"
            );

            let updated = output(registry.dispatch(
                &tx,
                &step("core", cause),
                &ToolCall { call_id: "c3", name: "monitor_update", arguments: &args(&id, &updated_spec) },
            )?)?;
            assert_eq!(updated["output"]["status"], "applied", "{label}: {updated}");

            let deleted = output(registry.dispatch(
                &tx,
                &step("core", cause),
                &ToolCall { call_id: "c4", name: "monitor_delete", arguments: &format!(r#"{{"id":"{id}"}}"#) },
            )?)?;
            assert_eq!(deleted["output"]["status"], "applied", "{label}: {deleted}");
            assert!(store::load(&tx, RUN, &id)?.is_none(), "{label}: monitor not deleted");
        }
        Ok(())
    })();
    let _ = std::fs::remove_dir_all(&dir);
    result
}
