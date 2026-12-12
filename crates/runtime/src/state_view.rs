//! Read-only run state projections without read-time lifecycle synthesis.

use anyhow::{Context, Result};
use rusqlite::{Connection, OptionalExtension, params};
use serde::Serialize;
use std::collections::BTreeMap;

use crate::models::{self, ModelOverride, ModelTarget};
use crate::profiles::Profile;
use crate::turn_actor::JobPhase;

#[derive(Serialize)]
pub(crate) struct StateView<'run, Views, Source, Pin> {
    run: &'run str,
    view_state: Views,
    agent_ui: crate::surface::agent_ui::State,
    sources: Vec<Source>,
    tool_pins: Vec<Pin>,
    phase: String,
    cursor: u64,
    profile: Option<Profile>,
    model_overrides: BTreeMap<String, ModelOverride>,
    model_targets: Vec<ModelTarget>,
    nodes: Vec<Node>,
    turns: Vec<Job>,
    paused_providers: Vec<String>,
    side_activity: Vec<SideActivity>,
    open_tool_clocks: BTreeMap<u64, String>,
    pending_advisor: crate::node_actor::PendingAdvisorSummary,
}

#[derive(Serialize)]
struct Node {
    id: String,
    parent: String,
    assignment: String,
    depth: u32,
    state: String,
    result: Option<String>,
    grants: [&'static str; 1],
}

#[derive(Serialize)]
struct Job {
    id: String,
    provider: String,
    phase: JobPhase,
}

#[derive(Serialize)]
pub(crate) struct SideActivity {
    role: String,
    turn: String,
    phase: JobPhase,
    inference_at: Option<String>,
    inference_summary: Option<String>,
    model: Option<String>,
    effort: Option<String>,
}

pub(crate) fn side_activity(db: &Connection, run: &str, cursor: u64) -> Result<Vec<SideActivity>> {
    const SIDE_ACTIVITY_ROWS_MAX: u32 = 64;
    let mut statement = db.prepare(
        "WITH jobs_at_cursor AS (
           SELECT t.role,j.id,j.phase,j.seq,
                  row_number() OVER (PARTITION BY t.role ORDER BY j.seq DESC) AS rank
           FROM jobs j JOIN turns t USING(run,id)
           WHERE j.run=?1 AND j.seq<=?2 AND t.role<>'core'
         ), answers AS (
           SELECT t.role,MAX(s.answered_seq) AS seq
           FROM turn_steps s JOIN turns t ON t.run=s.run AND t.id=s.turn
           WHERE s.run=?1 AND s.answered_seq<=?2 AND t.role<>'core'
           GROUP BY t.role
         )
         SELECT j.role,j.id,j.phase,clock.at,
                substr(json_extract(e.payload,'$.function_calls[0].name'),1,256),
                substr(json_extract(e.payload,'$.receipt.messages[#-1].text'),1,256),
                json_extract(reservation.payload,'$.model'),
                json_extract(reservation.payload,'$.effort')
         FROM jobs_at_cursor j
         LEFT JOIN events reservation ON reservation.run=?1 AND reservation.seq=j.seq
         LEFT JOIN answers a ON a.role=j.role
         LEFT JOIN events e ON e.run=?1 AND e.seq=a.seq
         LEFT JOIN event_time clock ON clock.run=e.run AND clock.seq=e.seq
         WHERE j.rank=1 ORDER BY j.seq DESC LIMIT ?3",
    )?;
    let activity = statement
        .query_map(params![run, cursor, SIDE_ACTIVITY_ROWS_MAX], |row| {
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, String>(1)?,
                row.get::<_, String>(2)?,
                row.get::<_, Option<String>>(3)?,
                row.get::<_, Option<String>>(4)?,
                row.get::<_, Option<String>>(5)?,
                row.get::<_, Option<String>>(6)?,
                row.get::<_, Option<String>>(7)?,
            ))
        })?
        .map(|row| {
            let (role, turn, phase, inference_at, call, reply, model, effort) = row?;
            let reply = match reply {
                Some(text) if crate::side_outcome::is_quiet_side_reply(db, run, &role, &text)? => {
                    Some(crate::side_outcome::QUIET_CHECK_SUMMARY.to_owned())
                }
                other => other,
            };
            Ok(SideActivity {
                role,
                turn,
                phase: JobPhase::from_storage(&phase)?,
                inference_at,
                inference_summary: call.or(reply),
                model,
                effort,
            })
        })
        .collect::<Result<Vec<_>>>()?;
    Ok(activity)
}

#[derive(Serialize)]
pub(crate) struct ProviderPause {
    pub(crate) provider: String,
    seq: u64,
    reason: Option<String>,
}

pub(crate) fn provider_pauses(db: &Connection, run: &str) -> Result<Vec<ProviderPause>> {
    Ok(db
        .prepare(
            "SELECT p.provider,p.seq,json_extract(e.payload,'$.reason')
             FROM provider_pauses p LEFT JOIN events e ON e.run=p.run AND e.seq=p.seq
             WHERE p.run=? ORDER BY p.provider",
        )?
        .query_map([run], |row| {
            Ok(ProviderPause {
                provider: row.get(0)?,
                seq: row.get(1)?,
                reason: row.get(2)?,
            })
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?)
}

fn open_tool_clocks(db: &Connection, run: &str) -> Result<BTreeMap<u64, String>> {
    let mut statement = db.prepare(
        "SELECT l.opened,clock.at FROM history_lifetimes l
         JOIN event_time clock ON clock.run=l.run AND clock.seq=l.opened
         WHERE l.run=?1 AND l.category='tool' AND l.closed IS NULL
         ORDER BY l.opened LIMIT ?2",
    )?;
    let clocks = statement
        .query_map(params![run, engine_core::limits::HISTORY_ROWS_MAX], |row| {
            Ok((row.get(0)?, row.get(1)?))
        })?
        .collect::<rusqlite::Result<_>>()?;
    Ok(clocks)
}

pub(crate) fn snapshot<'run>(
    db: &Connection,
    run: &'run str,
    cursor: u64,
    historical: bool,
) -> Result<StateView<'run, impl Serialize, impl Serialize, impl Serialize>> {
    let (has_events, phase): (bool, Option<String>) = db.query_row(
        "SELECT EXISTS(SELECT 1 FROM events WHERE run=?1),
                (SELECT phase FROM run_state WHERE run=?1)",
        [run],
        |row| Ok((row.get(0)?, row.get(1)?)),
    )?;
    anyhow::ensure!(has_events, "unknown_run");
    let phase = phase.context("missing_run_state")?;
    let profile_raw: Option<String> = db
        .query_row(
            "SELECT config FROM profiles WHERE run=? ORDER BY seq DESC LIMIT 1",
            [run],
            |row| row.get(0),
        )
        .optional()?;
    let profile: Option<Profile> = profile_raw
        .as_deref()
        .map(crate::role_migration::profile)
        .transpose()?;
    let model_snapshot = models::snapshot(db, run, profile.as_ref())?;
    let nodes = db
        .prepare(
            "SELECT id,parent,input,depth,state,result FROM nodes WHERE run=? ORDER BY opened",
        )?
        .query_map([run], |row| {
            Ok(Node {
                id: row.get(0)?,
                parent: row.get(1)?,
                assignment: row.get(2)?,
                depth: row.get(3)?,
                state: row.get(4)?,
                result: row.get(5)?,
                grants: ["return_message"],
            })
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let jobs = db
        .prepare("SELECT id,provider,phase FROM jobs WHERE run=? ORDER BY seq")?
        .query_map([run], |row| {
            Ok((row.get(0)?, row.get(1)?, row.get::<_, String>(2)?))
        })?
        .map(|row| {
            let (id, provider, phase) = row?;
            Ok(Job {
                id,
                provider,
                phase: JobPhase::from_storage(&phase)?,
            })
        })
        .collect::<Result<Vec<_>>>()?;
    let paused_providers = provider_pauses(db, run)?
        .into_iter()
        .map(|pause| pause.provider)
        .collect();
    Ok(StateView {
        run,
        view_state: crate::surface::snapshot(db, run)?,
        agent_ui: crate::surface::agent_ui::snapshot(db, run, i64::try_from(cursor)?)?,
        sources: crate::surface::source_index(db, run)?,
        tool_pins: crate::surface::committed_tool_pins(db, run, historical.then_some(cursor))?,
        phase,
        cursor,
        profile,
        model_overrides: model_snapshot.overrides,
        model_targets: model_snapshot.targets,
        nodes,
        turns: jobs,
        paused_providers,
        open_tool_clocks: if historical {
            BTreeMap::new()
        } else {
            open_tool_clocks(db, run)?
        },
        side_activity: if historical {
            Vec::new()
        } else {
            side_activity(db, run, cursor)?
        },
        pending_advisor: if historical {
            crate::node_actor::PendingAdvisorSummary::default()
        } else {
            crate::node_actor::NodeActor { run, id: "core" }.pending_advisor_summary(db)?
        },
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn side_activity_restores_last_answer_across_turns_at_cursor() -> Result<()> {
        let db = Connection::open_in_memory()?;
        db.execute_batch(
            r#"CREATE TABLE jobs(run TEXT,id TEXT,phase TEXT,seq INTEGER);
             CREATE TABLE turns(run TEXT,id TEXT,role TEXT);
             CREATE TABLE turn_steps(run TEXT,turn TEXT,answered_seq INTEGER);
             CREATE TABLE events(run TEXT,seq INTEGER,payload TEXT);
             CREATE TABLE event_time(run TEXT,seq INTEGER,at TEXT);
             INSERT INTO jobs VALUES ('r','old','complete',1),('r','active','running',7),
                                    ('r','core','running',8),('different','foreign','complete',1);
             INSERT INTO turns VALUES ('r','old','manager'),('r','active','manager'),
                                     ('r','core','core'),('different','foreign','manager');
             INSERT INTO turn_steps VALUES ('r','old',4),('r','active',12),('different','foreign',6);
             INSERT INTO events VALUES
               ('r',4,'{"receipt":{"messages":[{"text":"Earlier findings"}]},"function_calls":[]}'),
               ('r',7,'{"model":"gpt-6.2-sol","effort":"high"}'),
               ('r',12,'{"receipt":{"messages":[]},"function_calls":[{"name":"hillclimb_status"}]}');
             INSERT INTO event_time VALUES ('r',4,'2026-01-01T12:00:00Z'),('r',12,'2026-01-01T12:01:00Z');"#,
        )?;
        let rows = side_activity(&db, "r", 9)?;
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].role, "manager");
        assert_eq!(rows[0].turn, "active");
        assert!(rows[0].phase == JobPhase::Running);
        assert_eq!(rows[0].model.as_deref(), Some("gpt-6.2-sol"));
        assert_eq!(rows[0].effort.as_deref(), Some("high"));
        assert_eq!(
            rows[0].inference_at.as_deref(),
            Some("2026-01-01T12:00:00Z")
        );
        assert_eq!(
            rows[0].inference_summary.as_deref(),
            Some("Earlier findings")
        );
        let rows = side_activity(&db, "r", 12)?;
        assert_eq!(
            rows[0].inference_summary.as_deref(),
            Some("hillclimb_status")
        );
        Ok(())
    }

    /// SYN-6706: a side agent's quiet `ok` reads as a quiet check, not as the reply text.
    #[test]
    fn side_activity_shows_quiet_check_for_quiet_reply() -> Result<()> {
        let db = Connection::open_in_memory()?;
        db.execute_batch(
            r#"CREATE TABLE jobs(run TEXT,id TEXT,phase TEXT,seq INTEGER);
             CREATE TABLE turns(run TEXT,id TEXT,role TEXT);
             CREATE TABLE turn_steps(run TEXT,turn TEXT,answered_seq INTEGER);
             CREATE TABLE events(run TEXT,seq INTEGER,payload TEXT);
             CREATE TABLE event_time(run TEXT,seq INTEGER,at TEXT);
             INSERT INTO jobs VALUES ('r','m1','complete',1);
             INSERT INTO turns VALUES ('r','m1','manager');
             INSERT INTO turn_steps VALUES ('r','m1',3);
             INSERT INTO events VALUES
               ('r',3,'{"receipt":{"messages":[{"text":" OK "}]},"function_calls":[]}');"#,
        )?;
        let rows = side_activity(&db, "r", 9)?;
        assert_eq!(rows[0].inference_summary.as_deref(), Some(crate::side_outcome::QUIET_CHECK_SUMMARY));
        Ok(())
    }
}
