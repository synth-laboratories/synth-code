//! A runtime killed around one command: before its launcher claimed it, after, and after the
//! receipt was written. The command runs at most once, and the automation always ends.
use super::*;
use crate::effect_delivery::{self, Step};
use crate::research_actions::state_directory;

const GRACE: i64 = 60_001;

impl Fixture {
    fn effect_phase(&self, effect: &str) -> Result<String> {
        Ok(self.db.query_row("SELECT phase FROM effects WHERE run=? AND id=?", [RUN, effect], |row| row.get(0))?)
    }

    /// The runtime hands `effect` to a launcher and is killed with it, then starts again.
    fn killed_while_dispatching(&mut self, effect: &str) -> Result<()> {
        let step = effect_delivery::execute(&mut self.db, RUN, effect, &|| {})?;
        assert!(matches!(step, Step::Perform(_)));
        drop(step);
        assert_eq!(self.effect_phase(effect)?, "dispatching");
        self.restart()?;
        effect_delivery::recover(&mut self.db)
    }

    /// What the launcher creates exclusively before it starts anything.
    fn claimed(&self, effect: &str) -> Result<PathBuf> {
        let root = state_directory(&self.db)?.join("research-effects").join(self.operation(effect)?);
        std::fs::create_dir_all(root.join("glyph"))?;
        Ok(root)
    }
}

#[test]
fn a_command_no_launcher_claimed_is_launched_again_and_only_so_often() -> Result<()> {
    let mut journal = fixture("restart-unclaimed")?;
    journal.deploy("nightly", &dag(), NINE)?;
    let first = only(&journal.pass(NINE)?)?;
    for at in 1..=3 {
        journal.killed_while_dispatching(&first)?;
        assert_eq!(journal.effect_phase(&first)?, "approved");
        let pass = journal.pass(NINE + at)?;
        if at < 3 {
            assert_eq!(only(&pass)?, first);
            assert_eq!(journal.row("nightly", NINE + at)?["steps"][0]["attempt"], 1);
        } else {
            // Nothing started it three times over, so the step fails and its next attempt begins.
            assert_eq!(journal.effect_phase(&first)?, "denied");
            assert!(journal.pass(NINE + 4)?.launches.iter().all(|launch| launch.effect != first));
            let row = journal.row("nightly", NINE + 4)?;
            assert_eq!((row["state"].as_str(), row["steps"][0]["attempt"].as_u64()), (Some("running"), Some(2)));
        }
    }
    let reason: String = journal.db.query_row("SELECT reason FROM automation_jobs_v1 WHERE effect=?", [&first], |row| row.get(0))?;
    assert_eq!(reason, "command_not_started");
    Ok(())
}

#[test]
fn the_last_launch_is_left_to_finish() -> Result<()> {
    let mut journal = fixture("restart-last-launch")?;
    journal.deploy("nightly", &dag(), NINE)?;
    let first = only(&journal.pass(NINE)?)?;
    for at in 1..=2 {
        journal.killed_while_dispatching(&first)?;
        journal.pass(NINE + at)?;
    }
    let step = effect_delivery::execute(&mut journal.db, RUN, &first, &|| {})?;
    assert!(matches!(step, Step::Perform(_)));
    // The third launch is under way: a pass neither calls it off nor fails the ticker.
    assert_eq!(only(&journal.pass(NINE + 3)?)?, first);
    assert_eq!(journal.effect_phase(&first)?, "dispatching");
    assert_eq!(journal.row("nightly", NINE + 3)?["steps"][0]["attempt"], 1);
    Ok(())
}

#[test]
fn a_command_that_may_have_run_is_never_run_again_and_ends_its_automation() -> Result<()> {
    let mut journal = fixture("restart-claimed")?;
    journal.deploy("nightly", &dag(), NINE)?;
    let first = only(&journal.pass(NINE)?)?;
    journal.claimed(&first)?;
    journal.killed_while_dispatching(&first)?;
    assert_eq!(journal.effect_phase(&first)?, "in_doubt");
    // Its launcher may still be writing the receipt: look, do not decide.
    assert_eq!(only(&journal.pass(NINE + 1)?)?, first);
    assert_eq!(journal.row("nightly", NINE + 1)?["state"], "running");
    journal.restart()?;

    let decided = NINE + 1 + GRACE;
    assert!(journal.pass(decided)?.launches.is_empty());
    let row = journal.row("nightly", decided)?;
    assert_eq!((row["state"].as_str(), row["state_reason"]["code"].as_str()), (Some("failed"), Some("command_outcome_unknown")));
    assert_eq!(row["state_reason"]["cause"], "fetch");
    // `fetch` had an attempt left; a command that may have run does not use it.
    assert_eq!((row["steps"][0]["state"].as_str(), row["steps"][0]["attempt"].as_u64()), (Some("unknown"), Some(1)));
    assert_eq!((row["steps"][1]["state"].as_str(), row["steps"][2]["state"].as_str()), (Some("blocked"), Some("blocked")));
    let removal = row["controls"].as_array().and_then(|rows| rows.iter().find(|control| control["action"] == "remove"));
    assert_eq!(removal.map(|control| &control["allowed"]), Some(&json!(true)));
    // Final: neither time nor a late receipt starts anything.
    assert!(journal.pass(decided + DAY)?.launches.is_empty());
    assert_eq!(transaction_count(&journal.db.transaction()?, "automation_jobs_v1")?, 1);
    assert_eq!(journal.wakes("manager")?, 0);
    Ok(())
}

#[test]
fn a_schedule_whose_command_may_have_run_does_not_fire_again() -> Result<()> {
    let mut journal = fixture("restart-schedule")?;
    let mut schedule = nine("run_once");
    schedule["then"] = json!({"type": "run_command", "job": job("report")});
    journal.deploy("daily", &schedule, BEFORE_NINE)?;
    let effect = only(&journal.pass(NINE)?)?;
    journal.claimed(&effect)?;
    journal.killed_while_dispatching(&effect)?;
    journal.pass(NINE + 1)?;
    journal.pass(NINE + 1 + GRACE)?;
    let row = journal.row("daily", NINE + 1 + GRACE)?;
    assert_eq!((row["state"].as_str(), row["last_run"]["outcome"].as_str()), (Some("failed"), Some("unknown")));
    assert_eq!(row["last_run"]["reason"], "command_receipt_missing");
    assert!(journal.pass(NINE + DAY)?.launches.is_empty());
    Ok(())
}

#[test]
fn a_receipt_written_before_the_kill_is_recorded_and_the_automation_goes_on() -> Result<()> {
    let mut journal = fixture("restart-receipt")?;
    journal.deploy("nightly", &dag(), NINE)?;
    let first = only(&journal.pass(NINE)?)?;
    let operation = journal.operation(&first)?;
    let root = journal.claimed(&first)?;
    let receipt = json!({
        "effect": first, "status": "started", "job": operation, "timeout_seconds": 60, "network": false,
        "stream": crate::command_run::stream_id_for_job(&operation),
        "window_ms": engine_core::limits::SCRIPT_LAUNCH_WINDOW_MS, "run_id": "00000000-0000-0000-0000-000000000000",
    });
    std::fs::write(root.join("result.json"), receipt.to_string())?;
    journal.killed_while_dispatching(&first)?;
    assert_eq!(journal.effect_phase(&first)?, "succeeded");
    assert!(journal.pass(NINE + 1)?.launches.is_empty());
    journal.command(&first, Some(End::Exit(0)))?;
    journal.pass(NINE + 2)?;
    let row = journal.row("nightly", NINE + 2)?;
    assert_eq!((row["steps"][0]["state"].as_str(), row["steps"][1]["state"].as_str()), (Some("done"), Some("running")));
    Ok(())
}

#[test]
fn a_command_whose_supervisor_was_lost_is_not_retried() -> Result<()> {
    let mut journal = fixture("restart-worker-lost")?;
    journal.deploy("nightly", &dag(), NINE)?;
    let first = only(&journal.pass(NINE)?)?;
    journal.command(&first, Some(End::Lost))?;
    assert!(journal.pass(NINE + 1)?.launches.is_empty());
    let row = journal.row("nightly", NINE + 1)?;
    assert_eq!((row["state"].as_str(), row["state_reason"]["code"].as_str()), (Some("failed"), Some("command_outcome_unknown")));
    assert_eq!((row["steps"][0]["state"].as_str(), row["steps"][0]["reason"].as_str()), (Some("unknown"), Some("command_worker_lost")));
    Ok(())
}

#[test]
fn a_command_no_automation_follows_stays_in_doubt() -> Result<()> {
    let mut journal = fixture("restart-ordinary")?;
    journal.deploy("nightly", &dag(), NINE)?;
    let effect = only(&journal.pass(NINE)?)?;
    // A turn's own command has no ticker: marking it approved again would leave it waiting for good.
    journal.db.execute("DELETE FROM automation_jobs_v1", [])?;
    journal.killed_while_dispatching(&effect)?;
    assert_eq!(journal.effect_phase(&effect)?, "in_doubt");
    Ok(())
}
