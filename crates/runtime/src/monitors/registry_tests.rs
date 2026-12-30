//! Real-journal tests (SYN-6424/6422/6425): probe approvals through the effect path, the
//! `manage_monitors` grant through the real tool registry, and the `monitor.fired` and
//! `agent.profile.applied` facts.
use super::store::{self, Approval};
use crate::profile_agents::{ToolCatalog, store as profiles};
use crate::tool_registry::{StepContext, ToolCall, ToolDispatch, ToolRegistry, ToolSurface};
use anyhow::{Context, Result, bail};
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
    // No `binding` row in this test journal: approved probe fails closed (`probe_workspace_unbound`)
    // without spawning or firing a wake.
    crate::wakes::ticker::journal_pass(&tx, 1_000)?;
    assert_eq!(count(&tx, super::facts::MONITOR_FIRED)?, 0);
    assert_eq!(count(&tx, super::facts::MONITOR_PROBE_REFUSED)?, 1);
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
        tx.execute("INSERT INTO turn_steps(run,turn,step,request_digest,idempotency_key,state,requested_seq,answered_seq) VALUES(?1,?2,0,'d','k','closed',?3,?3)", params![RUN, TURN, cause])?;
        tx.execute("INSERT INTO turn_step_calls(run,turn,step,ordinal,call_id,name,arguments,state) VALUES(?1,?2,0,0,'open',?3,'{\"groups\":[\"monitors\"]}','settled')", params![RUN, TURN, crate::tool_groups::TOOL])?;
        let hillclimb_spec = r#"{"source":{"type":"hillclimb","run":"craftax-abc"},"condition":{"type":"finished"},
            "every":{"type":"on_commit"},"debounce_ms":0,"cooldown_ms":0,"on_fire":{"badge":{"type":"none"}},
            "expires":{"type":"after_fire"},"retention":"run_scoped"}"#;
        let updated_spec = hillclimb_spec.replace(r#"{"type":"finished"}"#, r#"{"type":"failed"}"#);

        for (label, registry) in [
            ("for_edition", ToolRegistry::for_edition()),
            ("workspace_only", ToolRegistry::new(ToolSurface::Workspace)),
        ] {
            let first = registry.step_definitions(&tx, &key, "core")?;
            assert!(first.iter().any(|tool| tool.name == crate::tool_groups::TOOL), "{label}: nothing opens the monitors");
            let offered: Vec<&str> = registry.step_definitions(&tx, &crate::turn_steps::StepKey { step: 1, ..key }, "core")?.into_iter().map(|tool| tool.name).collect();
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

#[test]
fn advisor_proposes_approves_fires_and_judges_arbitrary_probe_source() -> Result<()> {
    let mut journal = journal("advisor-probe-e2e")?;
    let ws = journal.dir.join("workspace");
    std::fs::create_dir_all(ws.join("scripts"))?;
    let script_path = ws.join("scripts/watch_queue.sh");
    std::fs::write(
        &script_path,
        "cat queue.json\n",
    )?;
    let queue_path = ws.join("queue.json");
    std::fs::write(
        &queue_path,
        r#"{"status":"running","fields":{"queue_depth":null,"ready":0.0},"evidence_ref":"probe://queue/rev@1:aaaa"}"#,
    )?;
    {
        let tx = journal.db.transaction()?;
        tx.execute("INSERT OR REPLACE INTO binding(id,target) VALUES(1,?)", [ws.to_string_lossy().as_ref()])?;
        tx.commit()?;
    }

    let changed_spec = r#"{"source":{"type":"probe","command":"sh scripts/watch_queue.sh"},"condition":{"type":"changed"},
        "every":{"type":"interval","ms":5000},"debounce_ms":0,"cooldown_ms":0,"on_fire":{"badge":{"type":"none"}},
        "expires":{"type":"run_end"},"retention":"run_scoped"}"#;
    let floor_spec = r#"{"source":{"type":"probe","command":"sh scripts/watch_queue.sh"},
        "condition":{"type":"threshold","field":"queue_depth","op":"lt","value":0.1},
        "every":{"type":"interval","ms":5000},"debounce_ms":0,"cooldown_ms":0,"on_fire":{"badge":{"type":"none"}},
        "expires":{"type":"run_end"},"retention":"run_scoped"}"#;

    let (eff_changed, dig_changed, eff_floor, dig_floor) = {
        let tx = journal.db.transaction()?;
        let ToolDispatch::AwaitingApproval { effect_id: e1, digest: d1 } =
            dispatch(&tx, "advisor", journal.cause, "p-c1", "monitor_create", &args("queue-changed", changed_spec))?
        else {
            bail!("changed probe did not await approval");
        };
        let ToolDispatch::AwaitingApproval { effect_id: e2, digest: d2 } =
            dispatch(&tx, "advisor", journal.cause, "p-c2", "monitor_create", &args("queue-floor", floor_spec))?
        else {
            bail!("floor probe did not await approval");
        };
        let body: String = tx.query_row("SELECT body FROM effects WHERE run=? AND id=?", [RUN, e1.as_str()], |r| r.get(0))?;
        let parsed: serde_json::Value = serde_json::from_str(&body)?;
        assert_eq!(parsed["script_path"], "scripts/watch_queue.sh");
        assert!(parsed["script_sha256"].as_str().is_some_and(|s| s.len() == 64));
        assert!(parsed["script_siblings"].as_str().is_some_and(|s| s.contains("read live")));
        // Before approval: ticker runs nothing and fires nothing.
        crate::wakes::ticker::journal_pass(&tx, 1_000)?;
        assert_eq!(count(&tx, super::facts::MONITOR_FIRED)?, 0);
        tx.commit()?;
        (e1, d1, e2, d2)
    };

    approve_and_deliver(&mut journal, &eff_changed, &dig_changed)?;
    approve_and_deliver(&mut journal, &eff_floor, &dig_floor)?;

    {
        let tx = journal.db.transaction()?;
        assert!(store::load_probe_pin(&tx, RUN, "queue-changed")?.is_some());
        // Pass 1 (baseline): `changed` establishes baseline; `queue_depth: null` must NOT trigger `< 0.1`.
        crate::wakes::ticker::journal_pass(&tx, 10_000)?;
        assert_eq!(count(&tx, super::facts::MONITOR_FIRED)?, 0);
        // Pass 2 (unchanged digest after interval): silence invariant.
        crate::wakes::ticker::journal_pass(&tx, 15_000)?;
        assert_eq!(count(&tx, super::facts::MONITOR_FIRED)?, 0);
        tx.commit()?;
    }

    // Mutate the arbitrary watched source (not the probe script): both monitors fire once.
    std::fs::write(
        &queue_path,
        r#"{"status":"running","fields":{"queue_depth":0.05,"pending":null},"evidence_ref":"probe://queue/rev@2:bbbb"}"#,
    )?;
    {
        let tx = journal.db.transaction()?;
        let pass = crate::wakes::ticker::journal_pass(&tx, 20_000)?;
        assert_eq!(pass.fired.len(), 2, "{:?}", pass.fired);
        assert_eq!(count(&tx, super::facts::MONITOR_FIRED)?, 2);
        let payload: String = tx.query_row(
            "SELECT payload FROM events WHERE run=? AND kind='monitor.fired' ORDER BY seq DESC LIMIT 1",
            [RUN],
            |r| r.get(0),
        )?;
        let fired_json: serde_json::Value = serde_json::from_str(&payload)?;
        assert_eq!(fired_json["evidence_ref"], "probe://queue/rev@2:bbbb");
        assert_eq!(fired_json["unavailable_fields"]["pending"], "null");
        // Verify queued wake for advisor carries judge context just like built-in Hillclimb monitors.
        let text: String = tx.query_row(
            "SELECT json_extract(entry,'$.submission.parts[0].text') FROM input_queue WHERE run=? AND target='advisor' ORDER BY rowid DESC LIMIT 1",
            [RUN],
            |r| r.get(0),
        )?;
        let parsed_text: serde_json::Value = serde_json::from_str(&text)?;
        assert!(parsed_text.get("wake").is_some(), "missing wake in {parsed_text}");
        assert!(parsed_text.get("judge").is_some(), "advisor probe wake missing judge context: {parsed_text}");

        // Pass 4 (same digest after interval): ZERO duplicate wakes on both `changed` and `threshold`.
        let quiet = crate::wakes::ticker::journal_pass(&tx, 25_000)?;
        assert!(quiet.fired.is_empty(), "unchanged probe digest re-fired: {:?}", quiet.fired);
        assert_eq!(count(&tx, super::facts::MONITOR_FIRED)?, 2);
        tx.commit()?;
    }

    // Tamper the probe script after approval: refused fail-closed, never fires.
    std::fs::write(&script_path, "printf '%s' '{\"fields\":{\"queue_depth\":0.01}}'\n")?;
    {
        let tx = journal.db.transaction()?;
        let after_tamper = crate::wakes::ticker::journal_pass(&tx, 30_000)?;
        // Never fires the monitor; the non-retryable refusal quarantines and wakes the owner once.
        assert!(
            after_tamper.fired.iter().all(|wake| wake.key.starts_with("probe_quarantined:")),
            "tampered probe fired a monitor wake: {:?}",
            after_tamper.fired
        );
        assert_eq!(count(&tx, super::facts::MONITOR_PROBE_REFUSED)?, 2);
        let err_payload: String = tx.query_row(
            "SELECT payload FROM events WHERE run=? AND kind='monitor.probe.refused' LIMIT 1",
            [RUN],
            |r| r.get(0),
        )?;
        assert!(err_payload.contains("probe_digest_mismatch"), "{err_payload}");
        tx.commit()?;
    }
    Ok(())
}

#[test]
fn script_tampered_between_proposal_and_approval_is_refused_at_delivery() -> Result<()> {
    let mut journal = journal("pre-approve-tamper")?;
    let ws = journal.dir.join("workspace");
    std::fs::create_dir_all(&ws)?;
    let script = ws.join("probe.py");
    std::fs::write(&script, "print('{\"status\":\"running\"}')\n")?;
    let spec = r#"{"source":{"type":"probe","command":"python3 probe.py"},"condition":{"type":"changed"},
        "every":{"type":"interval","ms":5000},"debounce_ms":0,"cooldown_ms":0,"on_fire":{"badge":{"type":"none"}},
        "expires":{"type":"run_end"},"retention":"run_scoped"}"#;
    let (effect, digest) = {
        let tx = journal.db.transaction()?;
        tx.execute("INSERT OR REPLACE INTO binding(id,target) VALUES(1,?)", [ws.to_string_lossy().as_ref()])?;
        let ToolDispatch::AwaitingApproval { effect_id, digest } =
            dispatch(&tx, "advisor", journal.cause, "t1", "monitor_create", &args("p-tamper", spec))?
        else {
            bail!("expected awaiting approval");
        };
        tx.commit()?;
        (effect_id, digest)
    };
    // Modify script before delivery.
    std::fs::write(&script, "print('{\"status\":\"failed\"}')\n")?;
    approve_and_deliver(&mut journal, &effect, &digest)?;
    let tx = journal.db.transaction()?;
    assert_eq!(effect_phase(&tx, &effect)?, "refused");
    assert!(store::load(&tx, RUN, "p-tamper")?.is_none());
    assert!(store::load_probe_pin(&tx, RUN, "p-tamper")?.is_none());
    Ok(())
}

#[test]
fn probe_expiry_after_fire_run_scoped_and_pinned_match_hillclimb_parity() -> Result<()> {
    let mut journal = journal("probe-expiry")?;
    let ws = journal.dir.join("workspace");
    std::fs::create_dir_all(&ws)?;
    std::fs::write(ws.join("done.json"), r#"{"status":"finished"}"#)?;
    {
        let tx = journal.db.transaction()?;
        tx.execute("INSERT OR REPLACE INTO binding(id,target) VALUES(1,?)", [ws.to_string_lossy().as_ref()])?;
        let mk = |id: &str, expires: &str, retention: &str| -> Result<super::model::Monitor> {
            let raw = format!(
                r#"{{"source":{{"type":"probe","command":"cat done.json"}},"condition":{{"type":"finished"}},
                "every":{{"type":"interval","ms":1000}},"debounce_ms":0,"cooldown_ms":0,
                "on_fire":{{"badge":{{"type":"none"}}}},"expires":{expires},"retention":"{retention}"}}"#
            );
            Ok(super::model::Monitor { id: id.into(), owner_role: "advisor".into(), spec: serde_json::from_str(&raw)? })
        };
        for m in [
            mk("once", r#"{"type":"after_fire"}"#, "run_scoped")?,
            mk("scoped", r#"{"type":"run_end"}"#, "run_scoped")?,
            mk("pinned", r#"{"type":"run_end"}"#, "pinned")?,
        ] {
            let _ = store::create(&tx, RUN, &m)?;
            store::approve(&tx, RUN, &m.id)?.map_err(|r| anyhow::anyhow!("{r:?}"))?;
        }
        let p1 = crate::wakes::ticker::journal_pass(&tx, 1_000)?;
        assert_eq!(p1.fired.len(), 3);
        // Next tick expires `once` and deletes its pin without re-firing any monitor.
        let p2 = crate::wakes::ticker::journal_pass(&tx, 2_000)?;
        assert!(p2.fired.is_empty());
        assert!(store::load(&tx, RUN, "once")?.is_none());
        assert!(store::load_probe_pin(&tx, RUN, "once")?.is_none());
        // Updating `pinned` with a different probe command revokes approval & deletes old pin.
        let updated_spec: super::model::MonitorSpec = serde_json::from_str(
            r#"{"source":{"type":"probe","command":"cat other.json"},"condition":{"type":"finished"},
            "every":{"type":"interval","ms":1000},"debounce_ms":0,"cooldown_ms":0,
            "on_fire":{"badge":{"type":"none"}},"expires":{"type":"run_end"},"retention":"pinned"}"#,
        )?;
        assert!(matches!(
            store::update(&tx, RUN, "advisor", false, "pinned", &updated_spec)?,
            Err(store::MonitorRefusal::ProbeNeedsApproval { .. })
        ));
        assert!(store::load_probe_pin(&tx, RUN, "pinned")?.is_none());
        store::approve(&tx, RUN, "pinned")?.map_err(|r| anyhow::anyhow!("{r:?}"))?;
        // Run end drops `scoped` + pin while retaining `pinned` + pin.
        assert_eq!(store::clear_run_end(&tx, RUN)?, 1);
        assert!(store::load(&tx, RUN, "scoped")?.is_none());
        assert!(store::load_probe_pin(&tx, RUN, "scoped")?.is_none());
        assert!(store::load(&tx, RUN, "pinned")?.is_some());
        assert!(store::load_probe_pin(&tx, RUN, "pinned")?.is_some());
        tx.commit()?;
    }
    Ok(())
}

#[test]
fn identical_monitor_update_is_noop_across_restart_while_threshold_edit_retains_both_causes() -> Result<()> {
    let mut journal = journal("identical-update")?;
    let source = "craftax-update-test";
    let watch_spec = r#"{"source":{"type":"hillclimb","run":"craftax-update-test"},
        "condition":{"type":"threshold","field":"held_out_score","op":"lt","value":0.5},
        "every":{"type":"on_commit"},"debounce_ms":0,"cooldown_ms":0,
        "on_fire":{"badge":{"type":"none"}},"expires":{"type":"run_end"},"retention":"run_scoped"}"#;
    let source_seq = {
        let tx = journal.db.transaction()?;
        let created = output(dispatch(&tx, "advisor", journal.cause, "u1", "monitor_create", &args("floor", watch_spec))?)?;
        assert_eq!(created["output"]["status"], "applied", "{created}");
        let seq = crate::journal::append_test_fact(
            &tx,
            RUN,
            "source.fact",
            journal.cause,
            serde_json::json!({
                "source": source,
                "plugin": "hillclimb",
                "kind": "state",
                "payload": {"status": "idle", "hillclimb": {"lifecycle": "running", "selected_dev": 0.60, "held_out": {"score": 0.40, "mean_delta": 0.02, "pairs": 24}}}
            }),
        )?;
        tx.execute(
            "INSERT INTO surface_sources(run,source,registration,seq) VALUES(?,?,?,?)",
            params![RUN, source, serde_json::json!({"source": source, "plugin": "hillclimb"}).to_string(), journal.cause],
        )?;
        tx.execute(
            "INSERT INTO surface_fact_heads(run,source,kind,seq) VALUES(?,?,'state',?)",
            params![RUN, source, seq],
        )?;
        let pass = crate::wakes::ticker::journal_pass(&tx, 1_000)?;
        assert_eq!(pass.fired.len(), 1);
        let before = store::load(&tx, RUN, "floor")?
            .context("monitor missing before identical update")?;
        assert_eq!(before.state.fire_count, 1);

        // Cross-owner replay is refused before equality check.
        let denied = output(dispatch(&tx, "visualizer", seq, "u2", "monitor_update", &args("floor", watch_spec))?)?;
        assert_eq!(denied["output"]["refusal"]["code"], "not_owner", "{denied}");

        // Owner replay of the identical spec returns `applied` and triggers zero new facts or wakes.
        let same = output(dispatch(&tx, "advisor", seq, "u3", "monitor_update", &args("floor", watch_spec))?)?;
        assert_eq!(same["output"], serde_json::json!({"status": "applied", "id": "floor"}));
        assert_eq!(store::load(&tx, RUN, "floor")?.as_ref(), Some(&before));
        assert!(crate::wakes::ticker::journal_pass(&tx, 2_000)?.fired.is_empty());
        assert_eq!(count(&tx, super::facts::MONITOR_FIRED)?, 1);
        tx.commit()?;
        seq
    };

    // Reopen the SQLite journal (simulated restart) and replay the identical update again.
    let mut reopened = crate::journal::open(&journal.dir)?;
    let tx = reopened.transaction()?;
    let before_reopen = store::load(&tx, RUN, "floor")?.context("monitor missing after restart")?;
    let edit_step_cause = crate::journal::append_test_fact(&tx, RUN, "test.step", source_seq, serde_json::json!({}))?;
    let same_after = output(dispatch(&tx, "advisor", edit_step_cause, "u4", "monitor_update", &args("floor", watch_spec))?)?;
    assert_eq!(same_after["output"], serde_json::json!({"status": "applied", "id": "floor"}));
    assert_eq!(
        store::load(&tx, RUN, "floor")?.as_ref(),
        Some(&before_reopen)
    );
    assert!(crate::wakes::ticker::journal_pass(&tx, 3_000)?.fired.is_empty());
    assert_eq!(count(&tx, super::facts::MONITOR_FIRED)?, 1);
    assert_eq!(count(&tx, crate::wakes::WAKE_FIRED)?, 1);

    // Genuine threshold change crosses the boundary and preserves BOTH the edit cause and producer source seq.
    let wider_spec = watch_spec.replace("0.5", "0.7");
    let edited = output(dispatch(&tx, "advisor", edit_step_cause, "u5", "monitor_update", &args("floor", &wider_spec))?)?;
    assert_eq!(edited["output"]["status"], "applied", "{edited}");
    let after_edit_pass = crate::wakes::ticker::journal_pass(&tx, 4_000)?;
    assert_eq!(after_edit_pass.fired.len(), 1);
    assert_eq!(count(&tx, super::facts::MONITOR_FIRED)?, 2);
    let (cause, raw_payload): (i64, String) = tx.query_row(
        "SELECT cause, payload FROM events WHERE run=? AND kind='monitor.fired' ORDER BY seq DESC LIMIT 1",
        [RUN],
        |row| Ok((row.get(0)?, row.get(1)?)),
    )?;
    let payload: serde_json::Value = serde_json::from_str(&raw_payload)?;
    assert_eq!(cause, source_seq, "monitor.fired cause must remain the producer's supporting fact");
    assert_eq!(payload["edit_cause_seq"], serde_json::json!(edit_step_cause));
    assert_eq!(payload["source_evidence"]["source_id"], source);
    assert_eq!(payload["source_evidence"]["fact_seq"], serde_json::json!(source_seq));
    assert_eq!(payload["evidence_ref"], format!("source:{source}/state@{source_seq}"));

    // Deleting the monitor prevents any later revision or delivery.
    let listed = output(dispatch(&tx, "advisor", edit_step_cause, "u6", "monitor_list", "{}")?)?;
    let occurrences = listed["output"]["occurrences"]
        .as_array()
        .context("monitor list missing its occurrences array")?;
    assert!(!occurrences.is_empty());
    let deleted = output(dispatch(&tx, "advisor", edit_step_cause, "u7", "monitor_delete", r#"{"id":"floor"}"#)?)?;
    assert_eq!(deleted["output"]["status"], "applied", "{deleted}");
    let later_seq = crate::journal::append_test_fact(
        &tx,
        RUN,
        "source.fact",
        edit_step_cause,
        serde_json::json!({
            "source": source,
            "plugin": "hillclimb",
            "kind": "state",
            "payload": {"status": "idle", "hillclimb": {"lifecycle": "running", "selected_dev": 0.60, "held_out": {"score": 0.05, "mean_delta": 0.01, "pairs": 24, "ci_low": -0.02, "ci_high": 0.04}}}
        }),
    )?;
    tx.execute(
        "UPDATE surface_fact_heads SET seq=?3 WHERE run=?1 AND source=?2 AND kind='state'",
        params![RUN, source, later_seq],
    )?;
    assert!(crate::wakes::ticker::journal_pass(&tx, 5_000)?.fired.is_empty());
    assert_eq!(count(&tx, super::facts::MONITOR_FIRED)?, 2);
    assert_eq!(count(&tx, super::facts::MONITOR_EVIDENCE_REVISED)?, 0);
    Ok(())
}

#[test]
fn first_failed_probe_wakes_core_once_across_journal_reopen() -> Result<()> {
    let mut journal = journal("first-probe-failure")?;
    let workspace = journal.dir.join("workspace");
    std::fs::create_dir_all(workspace.join("scripts"))?;
    std::fs::write(workspace.join("scripts/fail.sh"), "echo boom >&2\nexit 1\n")?;
    let spec = r#"{"source":{"type":"probe","command":"sh scripts/fail.sh"},"condition":{"type":"changed"},
        "every":{"type":"interval","ms":5000},"debounce_ms":0,"cooldown_ms":0,"on_fire":{"badge":{"type":"none"}},
        "expires":{"type":"run_end"},"retention":"run_scoped"}"#;
    let (effect, digest) = {
        let tx = journal.db.transaction()?;
        tx.execute("INSERT OR REPLACE INTO binding(id,target) VALUES(1,?)", [workspace.to_string_lossy().as_ref()])?;
        let ToolDispatch::AwaitingApproval { effect_id, digest } =
            dispatch(&tx, "core", journal.cause, "first-fail-create", "monitor_create", &args("first-fail", spec))?
        else {
            bail!("probe did not request approval");
        };
        tx.commit()?;
        (effect_id, digest)
    };
    approve_and_deliver(&mut journal, &effect, &digest)?;

    let tx = journal.db.transaction()?;
    let pass = crate::wakes::ticker::journal_pass(&tx, 10_000)?;
    let wake = pass.fired.iter()
        .find(|wake| wake.key == "probe_failed:first-fail")
        .context("first-failure wake missing")?;
    assert_eq!(wake.role, "core");
    let crate::wakes::Trigger::Signal { seq: failure_seq, kind } = &wake.trigger else {
        bail!("probe failure wake was not a signal");
    };
    assert_eq!(kind, super::facts::MONITOR_PROBE_REFUSED);
    let fact_kind: String = tx.query_row(
        "SELECT kind FROM events WHERE run=? AND seq=?", params![RUN, failure_seq], |row| row.get(0),
    )?;
    assert_eq!(fact_kind, super::facts::MONITOR_PROBE_REFUSED);
    let input: String = tx.query_row(
        "SELECT json_extract(entry,'$.submission.parts[0].text') FROM input_queue
         WHERE run=? AND target='core' AND json_extract(entry,'$.submission.parts[0].text') LIKE '%probe_failed:first-fail%'",
        [RUN], |row| row.get(0),
    )?;
    let input: serde_json::Value = serde_json::from_str(&input)?;
    let message = input["wake"]["detail"]["message"].as_str().context("wake message")?;
    assert!(message.ends_with("(exit 1): boom"), "{message}");
    let listed = serde_json::to_value(super::tools::monitor_list(&tx, RUN, super::tools::ListArgs {})?)?;
    let failure = &listed["monitors"][0]["state"]["probe_retry"]["last_failure"];
    assert_eq!((failure["exit_code"].as_i64(), failure["stderr_tail"][0].as_str()), (Some(1), Some("boom")));
    assert_eq!(failure["quarantined"], false);
    tx.commit()?;

    journal.db = crate::journal::open(&journal.dir)?;
    let tx = journal.db.transaction()?;
    let early = crate::wakes::ticker::journal_pass(&tx, 10_001)?;
    assert!(early.fired.iter().all(|wake| wake.key != "probe_failed:first-fail"));
    assert_eq!(count(&tx, super::facts::MONITOR_PROBE_REFUSED)?, 1, "retry still in backoff");
    let retry = crate::wakes::ticker::journal_pass(&tx, 100_000)?;
    assert!(retry.fired.iter().all(|wake| wake.key != "probe_failed:first-fail"));
    assert_eq!(count(&tx, super::facts::MONITOR_PROBE_REFUSED)?, 2, "retry added one failure");
    assert_eq!(count(&tx, super::facts::MONITOR_PROBE_QUARANTINED)?, 0);
    tx.commit()?;
    Ok(())
}

#[test]
fn failing_probe_quarantines_and_wakes_owner_once_with_exit_and_redacted_stderr() -> Result<()> {
    // Guard (SYN-6709): `tick` reports the quarantine transition once, the ticker journals
    // `monitor.probe.quarantined` and fires one signal wake keyed to the monitor.
    let mut journal = journal("quarantine-wake")?;
    let ws = journal.dir.join("workspace");
    std::fs::create_dir_all(ws.join("scripts"))?;
    std::fs::write(
        ws.join("scripts/fail.sh"),
        "echo 'token=abc123secretvalue upstream refused' >&2\necho 'second line' >&2\nexit 4\n",
    )?;
    let spec = r#"{"source":{"type":"probe","command":"sh scripts/fail.sh"},"condition":{"type":"changed"},
        "every":{"type":"interval","ms":5000},"debounce_ms":0,"cooldown_ms":0,"on_fire":{"badge":{"type":"none"}},
        "expires":{"type":"run_end"},"retention":"run_scoped"}"#;
    let (effect, digest) = {
        let tx = journal.db.transaction()?;
        tx.execute("INSERT OR REPLACE INTO binding(id,target) VALUES(1,?)", [ws.to_string_lossy().as_ref()])?;
        let ToolDispatch::AwaitingApproval { effect_id, digest } =
            dispatch(&tx, "advisor", journal.cause, "p-q1", "monitor_create", &args("failing", spec))?
        else {
            bail!("failing probe did not await approval");
        };
        tx.commit()?;
        (effect_id, digest)
    };
    approve_and_deliver(&mut journal, &effect, &digest)?;

    let tx = journal.db.transaction()?;
    let mut quarantine_wakes = Vec::new();
    let mut at = 10_000_i64;
    for _ in 0..(super::evaluate::PROBE_RETRY_MAX_ATTEMPTS + 2) {
        let pass = crate::wakes::ticker::journal_pass(&tx, at)?;
        quarantine_wakes.extend(pass.fired.into_iter().filter(|wake| wake.key.starts_with("probe_quarantined:")));
        at += 100_000_000;
    }
    assert_eq!(quarantine_wakes.len(), 1, "exactly one quarantine wake: {quarantine_wakes:?}");
    let wake = &quarantine_wakes[0];
    assert_eq!((wake.role.as_str(), wake.key.as_str()), ("advisor", "probe_quarantined:failing"));
    assert_eq!(count(&tx, super::facts::MONITOR_PROBE_QUARANTINED)?, 1);
    let text: String = tx.query_row(
        "SELECT json_extract(entry,'$.submission.parts[0].text') FROM input_queue
         WHERE run=? AND target='advisor' AND json_extract(entry,'$.submission.parts[0].text') LIKE '%probe_quarantined:failing%'",
        [RUN],
        |r| r.get(0),
    )?;
    let parsed: serde_json::Value = serde_json::from_str(&text)?;
    let message = parsed["wake"]["detail"]["message"].as_str().unwrap_or_default();
    assert!(message.contains("(exit 4)"), "exit code missing: {message}");
    assert!(message.ends_with(": token=[redacted] upstream refused"), "stderr first line: {message}");
    assert!(!text.contains("abc123secretvalue"), "secret leaked: {text}");
    // `monitor_list` shows the stored failure to every role.
    let listed = serde_json::to_value(super::tools::monitor_list(&tx, RUN, super::tools::ListArgs {})?)?;
    let failure = listed["monitors"]
        .as_array()
        .and_then(|monitors| monitors.iter().find(|row| row["monitor"]["id"] == "failing"))
        .map(|row| row["state"]["probe_retry"]["last_failure"].clone())
        .unwrap_or_default();
    assert_eq!(
        (&failure["code"], &failure["exit_code"], &failure["quarantined"], &failure["stderr_tail"][0]),
        (
            &serde_json::json!("probe_non_zero_exit"),
            &serde_json::json!(4),
            &serde_json::json!(true),
            &serde_json::json!("token=[redacted] upstream refused")
        ),
        "monitor_list failure: {listed}"
    );
    Ok(())
}

#[path = "owner_control_tests.rs"]
mod owner_control_tests;
