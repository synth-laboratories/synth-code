//! 09B: the owner's own Remove of an automation's monitor reaches Manager as "owner removed
//! <name> at <time>", never as a failure, and a cadence wake whose only news is that control
//! settles without a model call.

use crate::journal::append_explicit;
use crate::monitors::model::{
    Badge, Condition, Every, Expires, Monitor, MonitorSpec, OnFire, Retention, Source,
};
use crate::monitors::store;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use crate::side_digest::gate::{Gate, REVIEWED, gate};
use crate::wakes::{WAKE_FIRED, WOKEN_INPUT_PREFIX, rearm::CADENCE_KEY};
use anyhow::{Context, Result, ensure};
use rusqlite::{Transaction, params};
use serde_json::json;

const RUN: &str = "owner-controls-run";
const MONITOR: &str = "open-reviews-scheduled-check";

struct Directory(std::path::PathBuf);

impl Drop for Directory {
    fn drop(&mut self) {
        drop(std::fs::remove_dir_all(&self.0));
    }
}

fn cadence(tx: &Transaction, cause: i64, at_ms: u64) -> Result<String> {
    let seq = append_explicit(
        tx, RUN, WAKE_FIRED, cause,
        json!({"key": CADENCE_KEY, "role": "manager", "trigger": {"deadline": {"at_ms": at_ms}}, "observed_at": at_ms}),
        FactMetadata {
            actor: ActorRef::Engine, cause: CauseRef::System("wake"), subject: SubjectId::Wake(CADENCE_KEY),
            turn: None, kind_version: 1,
        },
    )?;
    Ok(format!("{WOKEN_INPUT_PREFIX}{seq}"))
}

#[test]
fn owner_remove_reaches_manager_as_owner_words_and_does_not_wake_a_review() -> Result<()> {
    let directory = Directory(std::env::temp_dir().join(format!(
        "routing-owner-controls-{}-{}",
        std::process::id(),
        std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos(),
    )));
    std::fs::create_dir_all(&directory.0)?;
    let mut db = crate::journal::open(&directory.0)?;

    let first = {
        let tx = db.transaction()?;
        tx.execute("INSERT INTO runs VALUES(?)", [RUN])?;
        tx.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
        let catalog = crate::profile_agents::ToolCatalog::new(crate::tool_registry::catalog_names());
        let agents = crate::profile_agents::defaults().map_err(anyhow::Error::msg)?;
        crate::profile_agents::store::seed(&tx, RUN, &agents, &catalog, &crate::profile_agents::store::ChangeActor::User)?;
        ensure!(store::create(&tx, RUN, &Monitor {
            id: MONITOR.into(),
            owner_role: "core".into(),
            spec: MonitorSpec {
                source: Source::Panel { id: "reviews".into() },
                condition: Condition::Changed {},
                every: Every::OnCommit,
                debounce_ms: 0,
                cooldown_ms: 0,
                on_fire: OnFire { badge: Badge::None },
                expires: Expires::RunEnd,
                retention: Retention::RunScoped,
            },
        })?.is_ok(), "fixture monitor was refused");
        let turn = cadence(&tx, 0, 1_000)?;
        tx.commit()?;
        turn
    };
    assert!(matches!(gate(&mut db, RUN, &first, "manager")?, Gate::Review { .. }));
    let checkpoint: i64 = db.query_row(
        "SELECT json_extract(payload,'$.through_seq') FROM events WHERE run=?1 AND kind=?2 ORDER BY seq DESC LIMIT 1",
        params![RUN, REVIEWED],
        |row| row.get(0),
    )?;

    // The owner presses Remove in the Automations drawer.
    let second = {
        let tx = db.transaction()?;
        let identity = store::control_identity(&tx, RUN, MONITOR)?.context("fixture monitor has no control identity")?;
        ensure!(
            store::remove_controlled(&tx, RUN, &identity, 1_797_703_094_468)?.is_ok(),
            "the owner's remove was refused"
        );
        let turn = cadence(&tx, checkpoint, 2_000)?;
        tx.commit()?;
        turn
    };

    let digest = crate::side_digest::build::build(&db, RUN, "manager", checkpoint, &second, None)?;
    assert!(digest.content.failures.is_empty(), "an owner control is not a failure");
    let words: Vec<&str> = digest.content.owner_controls.iter().map(|row| row.text.as_str()).collect();
    assert_eq!(words, ["owner removed open reviews scheduled check at 17:58:14 UTC"]);
    let section = digest.context_section()?;
    assert!(section.contains("owner removed open reviews scheduled check"), "{section}");

    assert!(
        matches!(gate(&mut db, RUN, &second, "manager")?, Gate::Skip { .. }),
        "the owner's own Remove woke a Manager review"
    );
    let removed: String = db.query_row(
        "SELECT payload FROM events WHERE run=?1 AND kind='monitor.removed'", [RUN], |row| row.get(0),
    )?;
    assert!(removed.contains(r#""actor":"owner""#), "{removed}");
    Ok(())
}
