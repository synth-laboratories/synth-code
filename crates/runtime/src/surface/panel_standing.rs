//! Whether an agent's panel is still being written: one rule, sent to every surface that draws it.

use super::source::Standing;
use crate::turn_actor::JobPhase;
use anyhow::Result;
use rusqlite::{Connection, OptionalExtension, params};
use serde::Serialize;

/// The four words of a source, decided here from the turn that wrote the rows. Live: that turn still runs, so it
/// may write them again. Finished: it completed, and the rows are its result. Stale: it stopped before it
/// completed. Unavailable: the journal names no turn for the rows.
impl Standing {
    fn of(phase: Option<JobPhase>) -> Self {
        match phase {
            Some(JobPhase::Running | JobPhase::AwaitingApproval | JobPhase::Stopping) => Self::Live,
            Some(JobPhase::Complete) => Self::Finished,
            Some(JobPhase::Cancelled | JobPhase::Refused | JobPhase::Unknown) => Self::Stale,
            None => Self::Unavailable,
        }
    }
}

#[derive(Serialize)]
struct Panel {
    id: String,
    standing: Standing,
    /// When the rows were written. Null when the journal has no time for them.
    recorded_at: Option<String>,
}

#[derive(Serialize)]
pub(crate) struct PanelStandings {
    run: String,
    panels: Vec<Panel>,
}

/// Every panel `run` shows now, in id order.
pub(crate) fn read(db: &Connection, run: &str) -> Result<PanelStandings> {
    let shown = db
        .prepare_cached(
            "WITH latest AS (SELECT payload FROM events WHERE run=? AND kind='agent.ui.changed'
                             ORDER BY seq DESC LIMIT 1)
             SELECT panel.key FROM latest,json_each(latest.payload,'$.state.presentation.swift_panels') AS panel
             ORDER BY panel.key",
        )?
        .query_map([run], |row| row.get::<_, String>(0))?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let mut writer = db.prepare_cached(
        "SELECT j.phase,t.at FROM events e
         LEFT JOIN fact_metadata f ON f.run=e.run AND f.seq=e.seq
         LEFT JOIN jobs j ON j.run=e.run AND j.id=f.turn
         LEFT JOIN event_time t ON t.run=e.run AND t.seq=e.seq
         WHERE e.run=?1 AND e.kind='agent.ui.changed' AND json_extract(e.payload,'$.action')='swift_panel'
           AND json_extract(e.payload,'$.id')=?2
         ORDER BY e.seq DESC LIMIT 1",
    )?;
    let mut panels = Vec::with_capacity(shown.len());
    for id in shown {
        let written: Option<(Option<String>, Option<String>)> =
            writer.query_row(params![run, id], |row| Ok((row.get(0)?, row.get(1)?))).optional()?;
        let (phase, recorded_at) = written.unwrap_or_default();
        let phase = phase.as_deref().map(JobPhase::from_storage).transpose()?;
        panels.push(Panel { id, standing: Standing::of(phase), recorded_at });
    }
    Ok(PanelStandings { run: run.to_owned(), panels })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::journal::append_test_fact;
    use crate::surface::agent_ui::{Policy, Terminals};
    use crate::tool_registry::{StepContext, ToolCall, ToolDispatch, ToolRegistry};
    use crate::turn_steps::StepKey;

    const RUN: &str = "panels";

    #[derive(Serialize)]
    struct Empty {}

    fn standing(db: &Connection) -> Result<Vec<(String, Standing)>> {
        Ok(read(db, RUN)?.panels.into_iter().map(|panel| (panel.id, panel.standing)).collect())
    }

    #[test]
    fn the_turn_that_wrote_a_panel_decides_its_standing() -> Result<()> {
        let dir = std::env::temp_dir().join(format!("panel-standing-{}", std::process::id()));
        std::fs::create_dir_all(&dir)?;
        let mut db = crate::journal::open(&dir)?;
        let tx = db.transaction()?;
        tx.execute("INSERT INTO runs VALUES(?)", [RUN])?;
        tx.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
        let cause = append_test_fact(&tx, RUN, "run.started", 0, Empty {})?;
        assert!(standing(&tx)?.is_empty());

        let terminals = Terminals::default();
        let registry = ToolRegistry::with_terminals(terminals.clone());
        let _owner = terminals.attach(RUN, Policy::On)?;
        let mut revision = 0;
        let mut write = |turn: &str, id: &str| -> Result<()> {
            registry.step_definitions(&tx, &StepKey { run: RUN, turn, step: 0 }, "core")?;
            let arguments = format!(
                r#"{{"request":{{"action":"swift_panel","expected_revision":{revision},"id":"{id}","panel":{{"title":"Builds","subtitle":"","style":"table","unit":"","rows":[{{"label":"a","value":1}}]}}}}}}"#
            );
            let step = StepContext { run: RUN, identity: turn, step: 0, turn, actor: "core", cause };
            let call = ToolCall { call_id: "c1", name: "ui", arguments: &arguments };
            assert!(matches!(registry.dispatch(&tx, &step, &call)?, ToolDispatch::Completed { .. }));
            revision = tx.query_row("SELECT max(seq) FROM events WHERE kind='agent.ui.changed'", [], |row| row.get(0))?;
            Ok(())
        };
        // `lost` was written by a turn the journal has no job for.
        write("t0", "lost")?;
        tx.execute("INSERT INTO jobs VALUES(?,'t1',1,'r','p','running')", [RUN])?;
        write("t1", "runs")?;
        write("t1", "old")?;
        let phase = |turn: &str, phase: JobPhase| {
            tx.execute("UPDATE jobs SET phase=? WHERE id=?", params![phase.as_str(), turn])
        };
        let all = |runs: Standing, old: Standing| {
            vec![("lost".to_owned(), Standing::Unavailable), ("old".to_owned(), old), ("runs".to_owned(), runs)]
        };
        for (held, expected) in [
            (JobPhase::Running, Standing::Live),
            (JobPhase::AwaitingApproval, Standing::Live),
            (JobPhase::Stopping, Standing::Live),
            (JobPhase::Cancelled, Standing::Stale),
            (JobPhase::Refused, Standing::Stale),
            (JobPhase::Unknown, Standing::Stale),
            (JobPhase::Complete, Standing::Finished),
        ] {
            phase("t1", held)?;
            assert_eq!(standing(&tx)?, all(expected, expected), "{}", held.as_str());
        }
        // A later turn that writes one panel changes that panel only.
        tx.execute("INSERT INTO jobs VALUES(?,'t2',2,'r','p','running')", [RUN])?;
        assert_eq!(standing(&tx)?, all(Standing::Finished, Standing::Finished));
        write("t2", "runs")?;
        assert_eq!(standing(&tx)?, all(Standing::Live, Standing::Finished));
        assert!(read(&tx, RUN)?.panels.iter().all(|panel| panel.recorded_at.is_some()));
        drop(tx);
        drop(db);
        std::fs::remove_dir_all(&dir)?;
        Ok(())
    }
}
