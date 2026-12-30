//! One bad row in each shared pass, in two sessions: both are told once, so the pass went on past
//! the first, and a third session's wake still fires and its turn still starts.
use super::*;
use crate::advice::jobs::Claim;
use crate::wakes::{Condition, register};
use anyhow::{Context, ensure};
use engine_core::limits::SET_ASIDE_RETRY_MS;

#[expect(clippy::disallowed_types, reason = "tests write wire payloads")]
type Wire = serde_json::Value;

const BAD: [&str; 2] = ["a-bad", "b-bad"];
const GOOD: &str = "c-good";

/// Claims reserve provider turns; run each such test in a child whose provider interpreter is
/// this binary, like `command_wake::tests`.
fn in_child(test: &str) -> Result<bool> {
    if std::env::var_os("SYNTH_CODE_PROVIDER_PYTHON").is_some() {
        return Ok(false);
    }
    let status = std::process::Command::new(std::env::current_exe()?)
        .current_dir(env!("CARGO_MANIFEST_DIR"))
        .args(["--exact", &format!("set_aside::tests::passes::{test}")])
        .env("SYNTH_CODE_PROVIDER_PYTHON", std::env::current_exe()?)
        .status()?;
    ensure!(status.success(), "{test} failed in its child");
    Ok(true)
}

fn sessions(label: &str) -> Result<Fixture> {
    let nanos = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos();
    let dir = std::env::temp_dir().join(format!("set-aside-pass-{label}-{}-{nanos}", std::process::id()));
    std::fs::create_dir_all(&dir)?;
    let mut db = crate::journal::open(&dir)?;
    for run in BAD.into_iter().chain([GOOD]) {
        for command in [json!({"op":"start"}), json!({"op":"configure","profile":{
            "protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual","advisor":false,"plugins":[]
        }})] {
            let request = serde_json::from_value(json!({
                "version": crate::protocol::WIRE_VERSION, "run": run, "command": command
            }))?;
            crate::journal::apply(&mut db, request)?;
        }
    }
    db.execute_batch("PRAGMA foreign_keys=OFF")?;
    Ok(Fixture { dir, db })
}

impl Fixture {
    /// Run `sql` once for each bad session, whose name is `?1`.
    fn damage(&self, sql: &str) -> Result<()> {
        for run in BAD {
            for statement in sql.split(';').filter(|part| !part.trim().is_empty()) {
                ensure!(self.db.execute(statement, [run])? > 0, "{statement}");
            }
        }
        Ok(())
    }

    fn wake(&mut self, run: &str, key: &str) -> Result<()> {
        let tx = self.db.transaction()?;
        register(&tx, run, "core", key, &Condition::Deadline { at_ms: 1 })?;
        Ok(tx.commit()?)
    }

    fn fact(&mut self, run: &str, kind: &str, payload: Wire) -> Result<()> {
        let tx = self.db.transaction()?;
        crate::journal::append_test_fact(&tx, run, kind, 1, payload)?;
        Ok(tx.commit()?)
    }

    fn tick(&mut self, at: i64) -> Result<crate::wakes::Pass> {
        let tx = self.db.transaction()?;
        let pass = crate::wakes::ticker::journal_pass(&tx, at)?;
        tx.commit()?;
        Ok(pass)
    }

    /// Which bad sessions were told about a row of `kind`, once for each time.
    fn told_of(&self, kind: RowKind) -> Result<Vec<String>> {
        Ok(self
            .db
            .prepare("SELECT run FROM events WHERE kind=?1 AND json_extract(payload,'$.row')=?2 ORDER BY run")?
            .query_map(params![SET_ASIDE, kind.as_str()], |row| row.get(0))?
            .collect::<rusqlite::Result<_>>()?)
    }

    fn queue(&mut self, run: &str) -> Result<()> {
        let tx = self.db.transaction()?;
        let seq = tx.query_row("SELECT max(seq) FROM events WHERE run=?1", [run], |row| row.get(0))?;
        crate::input_queue::enqueue_engine(&tx, run, engine_core::input_queue::Submission {
            id: engine_core::lifecycle::EntityId("note".to_owned()),
            target: engine_core::lifecycle::EntityId("core".to_owned()),
            parts: vec![engine_core::input_queue::Part::Text { text: "go".to_owned() }],
            expected_turn_id: None,
            cause_seq: Some(seq),
        }, seq)?;
        Ok(tx.commit()?)
    }
}

/// Judge every case, so one failure hides no other.
fn each_case<T>(cases: impl IntoIterator<Item = T>, judge: impl Fn(T) -> Result<()>) -> Result<()> {
    let failed: Vec<String> =
        cases.into_iter().filter_map(|case| judge(case).err()).map(|error| format!("{error:#}")).collect();
    ensure!(failed.is_empty(), "{}", failed.join("\n"));
    Ok(())
}

const OCCURRENCE: &str = "INSERT INTO monitor_occurrences_v1(run,occurrence_id,monitor_id,owner_role,spec_revision,source_id,
    monitor_json,initial_monitor_fact_seq,initial_wake_seq,initial_snapshot,active_wake_seq,active_input_id,
    evidence_revision,current_revision_seq,current_evidence_digest,current_comparison_key,current_snapshot,updated_at_ms)
    VALUES(?1,'o','m','core',1,'s','{',1,1,'{}',1,'i',1,1,'d','k','{}',1)";

#[test]
fn a_bad_row_in_any_ticker_pass_stops_no_other_session() -> Result<()> {
    // (what is wrong, before the sessions are armed, the statement)
    let cases = [
        (RowKind::AgentWakes, true, "UPDATE profiles SET config='{' WHERE run=?1"),
        (RowKind::RemovedAgents, false, "UPDATE agent_profile_versions SET agents='{' WHERE run=?1"),
        (RowKind::Wake, false, "UPDATE wakes SET condition='{}' WHERE run=?1 AND key='due'"),
        (RowKind::WakeRearm, false, "INSERT INTO wakes VALUES(?1,'core','again','{}','fired',0,NULL);
            INSERT INTO turns SELECT ?1,'woken-'||max(seq),'core',1,'done' FROM events WHERE run=?1"),
        (RowKind::Monitor, false, "INSERT INTO monitors_v1 VALUES(?1,'m','core','{}','{}','approved','run_scoped')"),
        (RowKind::MonitorOccurrence, false, OCCURRENCE),
        (RowKind::GlyphSource, false, "INSERT INTO glyph_sources(run,stream,endpoint,window_ms,stall_ms,seq,state)
            VALUES(?1,'s','e',1,1,1,'teleported')"),
        (RowKind::Campaign, false, "INSERT INTO effects VALUES(?1,'launch','n','{}','d','succeeded',1);
            INSERT INTO file_actions VALUES(?1,'launch','\"hillclimb_launch\"',NULL,NULL)"),
    ];
    each_case(cases, |(kind, before_arming, sql)| {
        let label = kind.as_str();
        let mut journal = sessions(label)?;
        if before_arming {
            journal.damage(sql)?;
        } else {
            journal.tick(1)?;
            for run in BAD {
                journal.wake(run, "due")?;
                journal.fact(run, crate::wakes::WAKE_FIRED, json!({"key": "again", "role": "core"}))?;
            }
            journal.damage(sql)?;
        }
        journal.wake(GOOD, "due")?;
        for at in 2..=4 {
            let pass = journal.tick(at).with_context(|| label)?;
            ensure!(pass.next_due_ms.is_some_and(|due| due <= at + SET_ASIDE_RETRY_MS), "{label}: not tried again");
        }
        let fired: String =
            journal.db.query_row("SELECT state FROM wakes WHERE run=?1 AND key='due'", [GOOD], |row| row.get(0))?;
        ensure!(fired == "fired", "{label}: the good session's wake is {fired}");
        ensure!(journal.told_of(kind)? == BAD, "{label}: told {:?}", journal.told_of(kind)?);
        Ok(())
    })
}

#[test]
fn a_queued_input_that_cannot_be_read_stops_no_other_sessions_turn() -> Result<()> {
    if in_child("a_queued_input_that_cannot_be_read_stops_no_other_sessions_turn")? {
        return Ok(());
    }
    let mut journal = sessions("claim")?;
    for run in BAD.into_iter().chain([GOOD]) {
        journal.queue(run)?;
    }
    journal.damage("UPDATE input_queue SET entry=json_set(entry,'$.nonsense',1) WHERE run=?1")?;
    let Some(Claim::Dispatch { run, .. }) = crate::input_queue::claim(&mut journal.db)? else {
        anyhow::bail!("the good session's turn did not start");
    };
    assert_eq!(run, GOOD);
    assert!(crate::input_queue::claim(&mut journal.db)?.is_none());
    assert_eq!(journal.told_of(RowKind::QueuedInput)?, BAD);
    // The person's words are still there, and a pass is asked for so they are tried again.
    let waiting: i64 = journal.db.query_row("SELECT count(*) FROM input_queue WHERE status='queued'", [], |row| row.get(0))?;
    assert_eq!(waiting, 2);
    assert!(journal.tick(2)?.next_due_ms.is_some());
    journal.db.execute("UPDATE input_queue SET entry=json_remove(entry,'$.nonsense')", [])?;
    let Some(Claim::Dispatch { run, .. }) = crate::input_queue::claim(&mut journal.db)? else {
        anyhow::bail!("the repaired input did not start");
    };
    assert_eq!(run, BAD[0]);
    Ok(())
}

#[test]
fn a_bad_row_at_startup_stops_no_other_session_from_recovering() -> Result<()> {
    type Recover = fn(&mut Connection) -> Result<()>;
    let cases: [(RowKind, &str, Recover); 6] = [
        (RowKind::DetachedPanels, "INSERT INTO side_panels_v1(run,panel_id,owner_role,source,view_spec) VALUES(?1,'p','core','s','{}')",
            crate::surface::view::recover_detached_panels),
        (RowKind::InterruptedTurn, "INSERT INTO jobs VALUES(?1,'t',1,'r','inkling-2-mini','running')",
            crate::turn_settlement::recover),
        (RowKind::Effect, "INSERT INTO effects VALUES(?1,'e','n','{','d','dispatching',1);
            INSERT INTO effect_delivery(run,id,operation,origin_seq) VALUES(?1,'e','op-'||?1,1)",
            crate::effect_delivery::recover),
        (RowKind::RefusedCall, "INSERT INTO effects VALUES(?1,'e','n','{','d','refused',1);
            INSERT INTO jobs VALUES(?1,'t',1,'r','inkling-2-mini','awaiting_approval');
            INSERT INTO turn_step_calls(run,turn,step,ordinal,call_id,name,arguments,state,effect_id)
                VALUES(?1,'t',0,0,'c','n','{}','awaiting_approval','e')",
            crate::effect_delivery::recover),
        (RowKind::RexEffect, "INSERT INTO rex_effects(run,id,origin_seq,dispatch_seq,cursor,operation,target,phase)
                VALUES(?1,'x',1,1,1,'rex-'||?1,'{','dispatching')",
            crate::rex_custody::delivery::recover),
        (RowKind::PausedReviews, "INSERT INTO advice VALUES(?1,1,999999,'r','a','ready')",
            crate::advice::recover),
    ];
    each_case(cases, |(kind, sql, recover)| {
        let label = kind.as_str();
        let mut journal = sessions(label)?;
        journal.damage(sql)?;
        // Twice: what cannot be recovered is not told again at the next start.
        for _ in 0..2 {
            recover(&mut journal.db).with_context(|| label)?;
        }
        ensure!(journal.told_of(kind)? == BAD, "{label}: told {:?}", journal.told_of(kind)?);
        Ok(())
    })
}

#[test]
fn a_grant_that_cannot_be_closed_leaves_no_other_open() -> Result<()> {
    use crate::approval_grants::{GRANT_CLEARED, GRANT_SET, close_stale};
    let mut journal = sessions("grants")?;
    for run in BAD.into_iter().chain([GOOD]) {
        journal.fact(run, GRANT_SET, json!({"instance": "an earlier process"}))?;
    }
    journal.db.execute_batch(&format!(
        "CREATE TRIGGER broken BEFORE INSERT ON events WHEN NEW.kind='{GRANT_CLEARED}' AND NEW.run<>'{GOOD}'
         BEGIN SELECT RAISE(ABORT,'broken'); END"
    ))?;
    for _ in 0..2 {
        close_stale(&mut journal.db)?;
    }
    let closed: String =
        journal.db.query_row("SELECT group_concat(run) FROM events WHERE kind=?1", [GRANT_CLEARED], |row| row.get(0))?;
    assert_eq!(closed, GOOD);
    assert_eq!(journal.told_of(RowKind::ApprovalGrants)?, BAD);
    Ok(())
}

#[test]
fn a_bad_fire_or_check_stops_no_other_sessions_monitor() -> Result<()> {
    let refuse_fires = format!(
        "CREATE TRIGGER broken BEFORE INSERT ON events WHEN NEW.kind='monitor.fired' AND NEW.run<>'{GOOD}'
         BEGIN SELECT RAISE(ABORT,'broken'); END"
    );
    let not_a_check = format!(
        r#"INSERT INTO automations_v1 SELECT run,'x',1,'X','core',
             '{{"type":"event","on":{{"type":"job_settled","outcome":"any"}},"then":{{"type":"wake","role":"core","note":"n"}}}}',
             'active',NULL,'{{"type":"none"}}',0,NULL,NULL FROM run_state WHERE run<>'{GOOD}'"#
    );
    let bad_stall = format!(
        "INSERT INTO side_panels_v1(run,panel_id,owner_role,source,view_spec,stalled_at_seq)
         SELECT run,'p','core','s','{{}}','never' FROM run_state WHERE run<>'{GOOD}'"
    );
    let cases = [
        (RowKind::MonitorFire, "failures", refuse_fires),
        (RowKind::AutomationCheck, "automation:x", not_a_check),
        (RowKind::SessionMonitors, "failures", bad_stall),
    ];
    each_case(cases, |(kind, monitor, damage)| {
        let label = kind.as_str();
        let mut journal = sessions(label)?;
        for run in BAD.into_iter().chain([GOOD]) {
            let monitor = serde_json::from_value(json!({"id": monitor, "owner_role": "core",
                "source": {"type": "journal", "kind": "job.failed"}, "every": {"type": "on_commit"},
                "condition": {"type": "count", "kind": "events", "at_least": 1}, "on_fire": {"badge": {"type": "none"}},
                "debounce_ms": 0, "cooldown_ms": 0, "expires": {"type": "run_end"}, "retention": "run_scoped",
            }))?;
            let tx = journal.db.transaction()?;
            crate::monitors::store::create(&tx, run, &monitor)?.map_err(|refusal| anyhow::anyhow!("{refusal:?}"))?;
            tx.commit()?;
        }
        journal.tick(1)?;
        for run in BAD.into_iter().chain([GOOD]) {
            journal.fact(run, "job.failed", json!({}))?;
        }
        journal.db.execute_batch(&damage)?;
        for at in 2..=4 {
            journal.tick(at).with_context(|| label)?;
        }
        ensure!(journal.told_of(kind)? == BAD, "{label}: told {:?}", journal.told_of(kind)?);
        let fired: i64 = journal.db.query_row(
            "SELECT count(*) FROM events WHERE run=?1 AND kind='monitor.fired'", [GOOD], |row| row.get(0))?;
        ensure!(fired == 1, "{label}: the good session's monitor fired {fired} times");
        Ok(())
    })
}
