//! A check an agent made itself stands in the owner's list, and gives the owner's controls nothing.
use anyhow::{Context, Result};
use serde_json::json;

use super::{NINE, RUN, Fixture, Wire, fixture, nine};
use crate::monitors::store;

fn listed(journal: &Fixture) -> Result<Vec<Wire>> {
    let reply = serde_json::to_value(crate::automations::projection::list(&journal.db, RUN, NINE)?)?;
    Ok(reply["automations"].as_array().context("no list")?.clone())
}

fn watch(journal: &mut Fixture, id: &str) -> Result<()> {
    let spec = json!({
        "source": {"type": "job", "id": "job-1"}, "condition": {"type": "finished"}, "every": {"type": "on_commit"},
        "debounce_ms": 0, "cooldown_ms": 0, "on_fire": {"badge": {"type": "none"}}, "expires": {"type": "after_fire"},
        "retention": "run_scoped", "id": id, "owner_role": "core",
    });
    let tx = journal.db.transaction()?;
    let monitor = serde_json::from_value(spec)?;
    store::create(&tx, RUN, &monitor)?.map_err(|refusal| anyhow::anyhow!("{refusal:?}"))?;
    crate::monitors::facts::record_created(&tx, RUN, &monitor)?;
    Ok(tx.commit()?)
}

#[test]
fn a_check_of_an_agent_is_listed_with_its_place_and_no_control() -> Result<()> {
    let mut journal = fixture("watches")?;
    journal.deploy("morning", &nine("run_once"), NINE)?;
    watch(&mut journal, "job-ends")?;
    let rows = listed(&journal)?;
    let [morning, check] = rows.as_slice() else { anyhow::bail!("{rows:?}") };
    assert!(morning["created_seq"].as_i64() < check["created_seq"].as_i64(), "{morning} {check}");
    assert_eq!((&check["id"], &check["label"], &check["owner_role"]), (&json!("monitor:job-ends"), &json!("job-ends"), &json!("core")));
    assert_eq!((&check["kind"], &check["state"]), (&json!("check"), &json!("running")));
    assert_eq!(check["definition"]["then"], json!({"type": "wake", "role": "core", "note": ""}));
    let controls = check["controls"].as_array().context("controls")?;
    assert!(controls.iter().all(|row| row["allowed"] == false && row["refusal"] == "automation_control_invalid"), "{controls:?}");
    // The agents' own tool still lists the automations alone.
    assert_eq!(crate::automations::projection::rows(&journal.db, RUN, NINE)?.len(), 1);
    Ok(())
}

#[test]
fn a_check_that_cannot_be_read_is_named_and_the_others_stay() -> Result<()> {
    let mut journal = fixture("watches-unreadable")?;
    watch(&mut journal, "damaged")?;
    watch(&mut journal, "whole")?;
    journal.db.execute("UPDATE monitors_v1 SET spec='{}' WHERE id='damaged'", [])?;
    let rows = listed(&journal)?;
    let states: Vec<_> = rows.iter().map(|row| (row["label"].as_str(), row["kind"].as_str())).collect();
    assert_eq!(states, [(Some("damaged"), Some("unreadable")), (Some("whole"), Some("check"))]);
    Ok(())
}

#[test]
fn a_check_that_fired_and_ended_stays_done_and_a_removed_one_goes() -> Result<()> {
    let mut journal = fixture("watches-ended")?;
    watch(&mut journal, "once")?;
    watch(&mut journal, "removed")?;
    journal.fact("monitor.fired", json!({"monitor_id": "once", "owner": "core", "observed_at": NINE - 5}))?;
    journal.db.execute_batch("DELETE FROM monitors_v1; DELETE FROM monitor_control_v1")?;
    journal.restart()?;
    let rows = listed(&journal)?;
    let [once] = rows.as_slice() else { anyhow::bail!("{rows:?}") };
    assert_eq!((&once["label"], &once["state"], &once["last_run"]["at_ms"]), (&json!("once"), &json!("done"), &json!(NINE - 5)));
    // Made again under its name, it is a new check, and the old one is not listed beside it.
    watch(&mut journal, "once")?;
    assert_eq!(listed(&journal)?.iter().map(|row| row["state"].clone()).collect::<Vec<_>>(), [json!("running")]);
    Ok(())
}

/// `monitor_create` as an agent calls it, with PURPOSE for the person.
fn create(journal: &mut Fixture, id: &str, purpose: Option<&str>) -> Result<serde_json::Value> {
    let spec = json!({
        "source": {"type": "job", "id": "job-1"}, "condition": {"type": "finished"}, "every": {"type": "on_commit"},
        "debounce_ms": 0, "cooldown_ms": 0, "on_fire": {"badge": {"type": "none"}}, "expires": {"type": "after_fire"},
        "retention": "run_scoped",
    });
    let mut args = json!({"id": id, "spec": spec});
    if let Some(purpose) = purpose {
        args["purpose"] = json!(purpose);
    }
    let args = serde_json::from_value(args)?;
    let tx = journal.db.transaction()?;
    let output = serde_json::to_value(crate::monitors::tools::monitor_create(&tx, RUN, "core", args)?)?;
    tx.commit()?;
    Ok(output)
}

#[test]
fn the_purpose_is_listed_as_it_was_given_and_one_that_is_no_short_line_is_refused() -> Result<()> {
    let mut journal = fixture("watches-purpose")?;
    // A call without the field is as good as before.
    assert_eq!(create(&mut journal, "plain", None)?["status"], "applied");
    assert_eq!(create(&mut journal, "said", Some("Watch the 10M run until it finishes"))?["status"], "applied");
    let longest = "x".repeat(engine_core::limits::MONITOR_PURPOSE_CHARS_MAX);
    for refused in [format!("{longest}x"), " ".to_owned(), "two\nlines".to_owned(), "\u{1b}[31mred".to_owned()] {
        assert_eq!(create(&mut journal, "refused", Some(&refused))?["refusal"]["cause"]["code"], "purpose_invalid", "{refused:?}");
    }
    assert_eq!(create(&mut journal, "longest", Some(&longest))?["status"], "applied");
    let rows = listed(&journal)?;
    let said: Vec<_> = rows.iter().map(|row| (row["label"].as_str(), row.get("purpose").and_then(|text| text.as_str()))).collect();
    assert_eq!(said, [(Some("longest"), Some(longest.as_str())), (Some("plain"), None), (Some("said"), Some("Watch the 10M run until it finishes"))]);
    Ok(())
}

/// The fields of a spec in 0.0.7 and 0.0.8.dev3, which refuse a monitor with any other one.
const RELEASED_SPEC: [&str; 8] = ["condition", "cooldown_ms", "debounce_ms", "every", "expires", "on_fire", "retention", "source"];

#[test]
fn a_released_version_reads_a_monitor_that_has_a_purpose() -> Result<()> {
    let mut journal = fixture("watches-released")?;
    assert_eq!(create(&mut journal, "said", Some("Watch the 10M run until it finishes"))?["status"], "applied");
    let tx = journal.db.transaction()?;
    let stored = store::load(&tx, RUN, "said")?.context("the monitor")?;
    crate::monitors::facts::record_created(&tx, RUN, &stored.monitor)?;
    tx.commit()?;
    let spec: Wire = serde_json::from_str(&journal.db.query_row("SELECT spec FROM monitors_v1", [], |row| row.get::<_, String>(0))?)?;
    let made: Wire = serde_json::from_str(&journal.db.query_row(
        "SELECT payload FROM events WHERE kind='monitor.created'", [], |row| row.get::<_, String>(0))?)?;
    let names = |value: &Wire| value.as_object().map(|map| map.keys().cloned().collect::<std::collections::BTreeSet<_>>());
    let released = |more: &[&str]| Some(RELEASED_SPEC.iter().chain(more).map(|name| (*name).to_owned()).collect());
    assert_eq!(names(&spec), released(&[]));
    assert_eq!(names(&made["monitor"]), released(&["id", "owner_role"]));
    // It ends by firing: the card keeps the words from the record beside the monitor.
    journal.fact("monitor.fired", json!({"monitor_id": "said", "owner": "core", "observed_at": NINE - 5}))?;
    let tx = journal.db.transaction()?;
    store::remove(&tx, RUN, "said")?;
    tx.commit()?;
    let rows = listed(&journal)?;
    assert_eq!((&rows[0]["state"], &rows[0]["purpose"]), (&json!("done"), &json!("Watch the 10M run until it finishes")));
    Ok(())
}

#[test]
fn a_purpose_goes_with_the_spec_it_was_said_of() -> Result<()> {
    let mut journal = fixture("watches-purpose-spec")?;
    create(&mut journal, "said", Some("Watch the 10M run until it finishes"))?;
    // As a released version changes it: the spec alone.
    journal.db.execute("UPDATE monitors_v1 SET spec=json_set(spec,'$.cooldown_ms',5)", [])?;
    assert_eq!(listed(&journal)?[0].get("purpose"), None);
    let tx = journal.db.transaction()?;
    store::remove(&tx, RUN, "said")?;
    tx.commit()?;
    let left: i64 = journal.db.query_row("SELECT count(*) FROM monitor_purposes_v1", [], |row| row.get(0))?;
    assert_eq!(left, 0);
    Ok(())
}
