//! Every way a step's command can end. Each is one state with its reason, on the pass that reads
//! it; only a failure is tried again, one attempt at a time and no more often than declared.
use super::*;

type Attempt = (String, u32, String, Option<String>);

/// How soon the runtime looks again while a command runs.
const LOOK_AGAIN_MS: i64 = 1_000;

impl Fixture {
    fn attempts(&self) -> Result<Vec<Attempt>> {
        Ok(self
            .db
            .prepare("SELECT step,attempt,phase,reason FROM automation_jobs_v1 ORDER BY rowid")?
            .query_map([], |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?)))?
            .collect::<rusqlite::Result<_>>()?)
    }

    fn stream_state(&self, effect: &str) -> Result<String> {
        let stream = crate::command_run::stream_id_for_job(&self.operation(effect)?);
        Ok(self.db.query_row("SELECT state FROM glyph_sources WHERE stream=?", [stream], |row| row.get(0))?)
    }
}

#[test]
fn each_ending_is_one_state_with_its_reason_and_only_a_failure_is_tried_again() -> Result<()> {
    for (end, phase, reason) in [
        (End::Exit(0), "completed", None),
        (End::Exit(1), "failed", Some("command_exit_1")),
        (End::Exit(127), "failed", Some("command_exit_127")),
        (End::Signal(9), "failed", Some("command_signal_9")),
        (End::Timeout, "failed", Some("command_timeout")),
        (End::OutputTooLarge, "failed", Some("command_output_too_large")),
        (End::NotStarted, "failed", Some("command_not_started")),
        (End::RowNotWritten, "failed", Some("command_exit_1")),
        (End::Cancelled, "cancelled", Some("command_cancelled")),
        (End::Lost, "unknown", Some("command_worker_lost")),
        (End::Damaged, "unknown", Some("command_exit_unreadable")),
    ] {
        let mut journal = fixture("ending")?;
        journal.deploy("nightly", &dag(), NINE)?;
        let first = only(&journal.pass(NINE)?)?;
        journal.command(&first, None)?;
        assert!(journal.pass(NINE + 1)?.launches.is_empty(), "{end:?}: started beside a running command");
        assert_eq!(journal.attempts()?, [("fetch".to_owned(), 1, "running".to_owned(), None)], "{end:?}");

        journal.command(&first, Some(end))?;
        let next = journal.pass(NINE + 2)?.launches;
        let attempts = journal.attempts()?;
        let settled = ("fetch".to_owned(), 1, phase.to_owned(), reason.map(str::to_owned));
        assert_eq!(attempts.first(), Some(&settled), "{end:?}");
        assert_eq!(journal.stream_state(&first)?, "ended", "{end:?}");
        let follows = match phase {
            "completed" => Some(("train".to_owned(), 1, "running".to_owned(), None)),
            "failed" => Some(("fetch".to_owned(), 2, "running".to_owned(), None)),
            _ => None,
        };
        assert_eq!(attempts.get(1), follows.as_ref(), "{end:?}");
        assert_eq!(next.len(), usize::from(follows.is_some()), "{end:?}");
        let state = if follows.is_some() { "running" } else { "failed" };
        assert_eq!(journal.row("nightly", NINE + 2)?["state"], state, "{end:?}");
    }
    Ok(())
}

#[test]
fn a_command_that_ended_carries_the_time_of_its_end_and_no_other_does() -> Result<()> {
    const MINUTE: i64 = 60_000;
    for (end, ended) in [(End::Exit(0), true), (End::Exit(1), true), (End::Cancelled, true), (End::Lost, false)] {
        let mut journal = fixture("ending-time")?;
        journal.deploy("nightly", &dag(), NINE)?;
        let first = only(&journal.pass(NINE)?)?;
        journal.command(&first, None)?;
        journal.pass(NINE + 1)?;
        let started = |row: &Wire| -> Result<Wire> {
            let rows = row["history"].as_array().context("history")?;
            // The row that started the command: the one that ends the automation has the same cause, and leads to no step.
            Ok(rows.iter().find(|row| row["to"] == "fetch" && row["cause"]["attempt"] == 1).context("fetch")?.clone())
        };
        let running = started(&journal.row("nightly", NINE + 1)?)?;
        assert_eq!((running["at_ms"].as_i64(), &running["ended_ms"]), (Some(NINE), &Wire::Null), "{end:?}: still runs");

        journal.command(&first, Some(end))?;
        journal.pass(NINE + MINUTE)?;
        let expected = ended.then_some(NINE + MINUTE);
        let shown = journal.row("nightly", NINE + 2 * MINUTE)?;
        let row = started(&shown)?;
        assert_eq!((row["at_ms"].as_i64(), row["ended_ms"].as_i64()), (Some(NINE), expected), "{end:?}");
        let last = &shown["last_run"];
        // A second step may already run; the time belongs to the run that the row names.
        let same = last["seq"] == row["seq"];
        assert_eq!(last["ended_ms"].as_i64(), expected.filter(|_| same), "{end:?}");
        // The approval started nothing.
        let rows = shown["history"].as_array().context("history")?;
        assert!(rows.iter().filter(|row| row["cause"]["type"] != "step").all(|row| row["ended_ms"].is_null()), "{end:?}");

        // The same after a restart, and nothing guessed where the journal has no such fact.
        journal.restart()?;
        assert_eq!(started(&journal.row("nightly", NINE + HOUR)?)?["ended_ms"].as_i64(), expected, "{end:?}");
        journal.db.execute("UPDATE events SET payload=json_remove(payload,'$.observed_at') WHERE kind=?", [super::super::jobs::SETTLED])?;
        assert!(started(&journal.row("nightly", NINE + HOUR)?)?["ended_ms"].is_null(), "{end:?}: an older journal");
    }
    Ok(())
}

#[test]
fn a_failing_step_is_tried_as_often_as_declared_and_then_nothing_is_watched() -> Result<()> {
    let mut journal = fixture("ending-limit")?;
    let mut steps = dag();
    steps["steps"][0]["attempts_max"] = json!(3);
    journal.deploy("nightly", &steps, NINE)?;
    for attempt in 1..=3 {
        let effect = only(&journal.pass(NINE + attempt * 10)?)?;
        // The same attempt, however often it is looked at.
        assert_eq!(only(&journal.pass(NINE + attempt * 10 + 1)?)?, effect);
        journal.command(&effect, None)?;
        let running = journal.pass(NINE + attempt * 10 + 2)?;
        assert!(running.launches.is_empty());
        assert_eq!(running.next_due_ms, Some(NINE + attempt * 10 + 2 + LOOK_AGAIN_MS));
        assert_eq!(i64::try_from(journal.attempts()?.len())?, attempt);
        journal.command(&effect, Some(End::Exit(1)))?;
    }
    let last = journal.pass(NINE + 100)?;
    assert!(last.launches.is_empty());
    // Only the side agents' own wakes are left, far later than a look at a command.
    assert!(last.next_due_ms.is_none_or(|due| due > NINE + 100 + LOOK_AGAIN_MS), "{:?}", last.next_due_ms);
    let row = journal.row("nightly", NINE + 100)?;
    assert_eq!((row["state"].as_str(), row["steps"][0]["attempt"].as_u64()), (Some("failed"), Some(3)));
    assert_eq!(row["steps"][0]["reason"], "command_exit_1");
    journal.restart()?;
    assert!(journal.pass(NINE + DAY)?.launches.is_empty());
    assert_eq!(journal.attempts()?.len(), 3);
    Ok(())
}

#[test]
fn a_refused_launch_carries_the_launchers_own_code() -> Result<()> {
    let refusal = r#"research_effect_refused: {"code":"command_not_found","stage":"launch","cause":"nope"}"#;
    for (failure, reason) in [(refusal, "command_not_found"), ("not an adapter's reply", "command_refused")] {
        let mut journal = fixture("ending-refused")?;
        journal.deploy("nightly", &dag(), NINE)?;
        let first = only(&journal.pass(NINE)?)?;
        journal.db.execute("UPDATE effects SET phase='refused' WHERE id=?", [&first])?;
        journal.db.execute("UPDATE effect_delivery SET failure=?1 WHERE id=?2", [failure, &first])?;
        journal.pass(NINE + 1)?;
        assert_eq!(
            journal.attempts()?.first(),
            Some(&("fetch".to_owned(), 1, "failed".to_owned(), Some(reason.to_owned()))),
        );
    }
    Ok(())
}

#[test]
fn a_background_command_that_ends_badly_is_an_event_too() -> Result<()> {
    for (end, matching) in [(End::Exit(0), "completed"), (End::Exit(3), "failed"), (End::Cancelled, "cancelled")] {
        let mut journal = fixture("ending-event")?;
        journal.deploy("nightly", &dag(), NINE)?;
        let effect = only(&journal.pass(NINE)?)?;
        // Not an automation's command any more: one Core started and left running.
        journal.db.execute("DELETE FROM automation_jobs_v1", [])?;
        for outcome in ["completed", "failed", "cancelled", "any"] {
            let on = json!({"type": "event", "on": {"type": "job_settled", "outcome": outcome}, "then": {"type": "none"}});
            journal.deploy(outcome, &on, NINE)?;
        }
        journal.command(&effect, Some(end))?;
        journal.pass(NINE + 1)?;
        journal.pass(NINE + 2)?;
        for outcome in ["completed", "failed", "cancelled", "any"] {
            let acted: i64 = journal.db.query_row(
                "SELECT count(*) FROM automation_history_v1 WHERE automation=?1 AND event='\"transitioned\"'",
                [outcome],
                |row| row.get(0),
            )?;
            assert_eq!(acted, i64::from(outcome == matching || outcome == "any"), "{end:?} for {outcome}");
        }
    }
    Ok(())
}
