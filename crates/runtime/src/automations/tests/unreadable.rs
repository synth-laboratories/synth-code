//! One stored automation this build cannot read or work on: it stands alone, named, and the
//! others and every turn go on.
use super::*;

impl Fixture {
    fn damage(&self, sql: &str) -> Result<()> {
        assert_eq!(self.db.execute(sql, [])?, 1, "{sql}");
        Ok(())
    }

    fn told(&self) -> Result<i64> {
        Ok(self.db.query_row("SELECT count(*) FROM events WHERE kind='row.set_aside'", [], |row| row.get(0))?)
    }

    fn allowed(&self, id: &str, at: i64) -> Result<Vec<String>> {
        let row = self.row(id, at)?;
        let controls = row["controls"].as_array().context("controls")?;
        Ok(controls.iter().filter(|control| control["allowed"] == true).map(|control| control["action"].as_str().unwrap_or_default().to_owned()).collect())
    }
}

#[test]
fn an_unreadable_automation_is_named_and_the_others_run() -> Result<()> {
    for (label, damage) in [
        ("kind", "UPDATE automations_v1 SET definition='{\"type\":\"teleport\"}' WHERE id='broken'"),
        ("json", "UPDATE automations_v1 SET definition='{' WHERE id='broken'"),
        ("progress", "UPDATE automations_v1 SET progress='[]' WHERE id='broken'"),
        ("blob", "UPDATE automations_v1 SET definition=x'ff' WHERE id='broken'"),
    ] {
        let mut journal = fixture(&format!("unreadable-{label}"))?;
        journal.deploy("broken", &nine("run_once"), BEFORE_NINE)?;
        journal.deploy("good", &nine("run_once"), BEFORE_NINE)?;
        journal.damage(damage)?;
        for minute in 0..3 {
            journal.pass(NINE + minute * 60_000)?;
        }
        assert_eq!((journal.wakes("manager")?, journal.told()?), (1, 1), "{label}");
        assert_eq!(journal.row("good", NINE)?["state"], "waiting", "{label}");
        let row = journal.row("broken", NINE)?;
        assert_eq!((row["label"].as_str(), row["kind"].as_str()), (Some("broken"), Some("unreadable")), "{label}");
        assert_eq!((row["state"].as_str(), row["state_reason"]["code"].as_str()), (Some("failed"), Some("unreadable")));
        assert_eq!(row["definition"], json!({"type": "unreadable"}));
        assert_eq!(journal.allowed("broken", NINE)?, ["remove"]);
    }
    Ok(())
}

#[test]
fn the_owner_removes_it_and_can_use_its_name_again() -> Result<()> {
    let mut journal = fixture("unreadable-remove")?;
    journal.deploy("broken", &nine("run_once"), BEFORE_NINE)?;
    journal.pass(NINE)?;
    assert_eq!(journal.wakes("manager")?, 1);
    journal.damage("UPDATE automations_v1 SET definition='{' WHERE id='broken'")?;
    journal.pass(NINE + 1)?;
    let refused = journal.control("broken", 1, "pause", "op-pause", NINE + 2);
    assert!(refused.is_err_and(|error| format!("{error:#}").contains("automation_unreadable")));
    let card = journal.approved("revise", "broken", 2, &nine("skip"), NINE + 3)?;
    assert_eq!(code(&card.err().context("a revision was taken")?), "automation_unreadable");

    let reply = journal.control("broken", 1, "remove", "op-remove", NINE + 4)?;
    assert_eq!(reply["state"], "removed", "{reply}");
    assert!(journal.row("broken", NINE + 5).is_err());
    assert_eq!(journal.wakes("manager")?, 0, "what it had queued speaks for nothing now");
    // The same command again answers the same.
    assert_eq!(journal.control("broken", 1, "remove", "op-remove", NINE + 6)?["state"], "removed");
    journal.approved("deploy", "broken", 2, &nine("skip"), NINE + 7)?.map_err(|refusal| anyhow::anyhow!("{refusal}"))?;
    assert_eq!(journal.row("broken", NINE + 8)?["state"], "waiting");
    Ok(())
}

#[test]
fn a_failing_command_or_automation_leaves_the_others_running() -> Result<()> {
    let mut journal = fixture("failing-command")?;
    journal.deploy("broken", &dag(), NINE)?;
    let effect = only(&journal.pass(NINE)?)?;
    journal.damage(&format!("UPDATE effects SET phase='teleported' WHERE id='{effect}'"))?;
    journal.deploy("good", &dag(), NINE)?;
    for at in 1..=3 {
        let launched = journal.pass(NINE + at)?.launches;
        assert!(launched.iter().all(|launch| launch.effect != effect));
        assert_eq!(launched.len(), 1, "the other automation's command");
    }
    assert_eq!(journal.told()?, 1);
    let row = journal.row("broken", NINE + 4)?;
    assert_eq!((row["state"].as_str(), row["state_reason"]["code"].as_str()), (Some("stale"), Some("set_aside")));

    // Its stored progress no longer fits its kind: readable, and nothing can work on it.
    let mut journal = fixture("failing-automation")?;
    journal.deploy("broken", &nine("run_once"), BEFORE_NINE)?;
    journal.deploy("good", &nine("run_once"), BEFORE_NINE)?;
    journal.damage("UPDATE automations_v1 SET next_run_ms=NULL WHERE id='broken'")?;
    journal.pass(NINE)?;
    journal.pass(NINE + 1)?;
    assert_eq!((journal.wakes("manager")?, journal.told()?), (1, 1));
    let row = journal.row("broken", NINE + 2)?;
    assert_eq!((row["state"].as_str(), row["state_reason"]["code"].as_str()), (Some("failed"), Some("set_aside")));
    assert!(journal.allowed("broken", NINE + 2)?.contains(&"pause".to_owned()));
    Ok(())
}

#[test]
fn an_unreadable_event_is_passed_and_the_next_one_acts() -> Result<()> {
    let mut journal = fixture("unreadable-event")?;
    let on = json!({"type": "event", "on": {"type": "job_settled", "outcome": "failed"}, "then": wake("manager")});
    journal.deploy("watch", &on, NINE)?;
    journal.fact("automation.job.settled", json!({"nonsense": true}))?;
    journal.fact("job.failed", json!({}))?;
    journal.pass(NINE + 1)?;
    journal.pass(NINE + 2)?;
    assert_eq!((journal.wakes("manager")?, journal.told()?), (1, 0));
    let history = &journal.row("watch", NINE + 3)?["history"];
    let skipped = history.as_array().context("history")?.iter().filter(|entry| entry["reason"] == "event_unreadable").count();
    assert_eq!(skipped, 1, "{history}");
    Ok(())
}

#[test]
fn a_resume_without_its_time_zone_is_refused_and_changes_nothing() -> Result<()> {
    let mut journal = fixture("resume-no-zone")?;
    journal.deploy("nightly", &nine("run_once"), BEFORE_NINE)?;
    journal.control("nightly", 1, "pause", "op-pause", BEFORE_NINE)?;
    journal.damage("UPDATE automations_v1 SET definition=json_set(definition,'$.time_zone','Mars/Olympus') WHERE id='nightly'")?;
    let refused = journal.control("nightly", 1, "resume", "op-resume", BEFORE_NINE);
    assert!(refused.is_err_and(|error| format!("{error:#}").contains("automation_schedule_unavailable")));
    assert_eq!(journal.row("nightly", BEFORE_NINE)?["state"], "paused");
    Ok(())
}
