//! Read-only run state projections without read-time lifecycle synthesis.

use anyhow::{Context, Result};
use rusqlite::{Connection, OptionalExtension, params};
use serde::Serialize;
use std::collections::BTreeMap;

use crate::models::{self, ModelOverride, ModelTarget};
use crate::profiles::Profile;
use crate::turn_actor::JobPhase;
use crate::wakes::WakeState;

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
    /// The one folder outside the project that the run has now.
    extra_folder: Option<crate::extra_folder::FolderView>,
    /// The box that the session runs in; null for a session on the Mac.
    agent_box: Option<crate::agent_box::session::BoxView>,
    nodes: Vec<Node>,
    turns: Vec<Job>,
    paused_providers: Vec<String>,
    side_activity: Vec<SideActivity>,
    automation: Option<Automation>,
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

/// Owner-visible facts only. Do not serialize the wake condition, machine
/// definition or action arguments. Those may contain private tool inputs.
#[derive(Default, Serialize)]
pub(crate) struct Automation {
    wakes: Vec<Wake>,
    machines: Vec<Machine>,
    policies: Vec<SidePolicy>,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    recent: Vec<RecentActivity>,
    truncated: bool,
}

/// Display a bounded subset of the active profile, never inline prompts or action bodies.
#[derive(Serialize)]
struct SidePolicy {
    role: String,
    version: i64,
    context: Vec<String>,
    recipients: Vec<String>,
    monitors: crate::profile_agents::MonitorAuthority,
    workspace_write: bool,
    cadence_seconds: Option<u64>,
    skip_when_unchanged: bool,
    /// `None`: the project's `synth-code.toml` cannot be read, which also stops new turns.
    review_limit: Option<crate::review_limit::ReviewLimit>,
    monitor_count: u32,
    monitor_fires: u64,
    can_revise: bool,
    can_revise_others: bool,
}

fn active_policies(db: &Connection, run: &str) -> Result<Vec<SidePolicy>> {
    use crate::profile_agents::{RoleClass, store};

    let Some(set) = store::active(db, run)? else { return Ok(Vec::new()) };
    // Expired monitors have been removed. Summarize only those still registered,
    // in one read, without extracting their sources, rules, or previous values.
    let counts = db
        .prepare(
            "SELECT owner_role, COUNT(*), COALESCE(SUM(json_extract(state,'$.fire_count')),0)
             FROM monitors_v1 WHERE run=? AND owner_role<>'core' GROUP BY owner_role",
        )?
        .query_map([run], |row| Ok((row.get::<_, String>(0)?, (row.get::<_, u32>(1)?, row.get::<_, u64>(2)?))))?
        .collect::<rusqlite::Result<BTreeMap<_, _>>>()?;
    let config = crate::temper_config::load(db).ok();
    let mut policies = Vec::new();
    for entry in set.agents.into_iter().filter(|a| a.enabled && a.role == RoleClass::Side).take(64) {
        let monitors = entry.monitor_authority();
        let (monitor_count, monitor_fires) = counts.get(&entry.name).copied().unwrap_or_default();
        let cadence_seconds = match entry.wake.cadence {
            crate::profile_agents::Cadence::None => None,
            crate::profile_agents::Cadence::Every { seconds } => Some(seconds),
        };
        let can_revise = entry.tools.iter().any(|tool| tool == "agent_revise");
        let queue = entry.tools.iter().any(|tool| tool == "queue_to");
        let allowed = |name: &String| crate::journal::identifier(name);
        let recipients = if queue {
            entry.grants.queue_to.into_iter().filter(allowed).take(16).collect()
        } else {
            Vec::new()
        };
        policies.push(SidePolicy {
            role: entry.name,
            version: set.version,
            context: entry.context.items.into_iter().filter(allowed).take(16).collect(),
            recipients,
            monitors,
            workspace_write: entry.grants.workspace_write,
            cadence_seconds,
            skip_when_unchanged: entry.wake.skip_when_unchanged,
            review_limit: config
                .as_ref()
                .map(|config| crate::review_limit::ReviewLimit::resolve(config, entry.wake.review_limit)),
            monitor_count,
            monitor_fires,
            can_revise,
            can_revise_others: can_revise && entry.grants.revise_others,
        });
    }
    Ok(policies)
}

#[derive(Serialize)]
struct Wake {
    role: String,
    key: String,
    state: String,
    due_ms: Option<i64>,
}

#[derive(Serialize)]
struct Machine {
    name: String,
    state: String,
    count: u32,
    limit: u32,
}

pub(crate) fn automation(db: &Connection, run: &str) -> Result<Automation> {
    const WAKES_MAX: usize = 128;
    // A profile has at most twelve machines. Read current state, including
    // initial states that have never emitted a transition.
    let machines = db
        .prepare(
            "SELECT name,state,count,json_extract(definition,'$.limit')
             FROM machines WHERE run=? ORDER BY name LIMIT 12",
        )?
        .query_map([run], |row| {
            Ok(Machine {
                name: row.get(0)?,
                state: row.get(1)?,
                count: row.get(2)?,
                limit: row.get(3)?,
            })
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let mut wakes = db
        .prepare(
            "SELECT role,key,state,due_ms FROM wakes
             WHERE run=? AND state IN (?,?) AND role<>'core'
             ORDER BY role,key LIMIT ?",
        )?
        .query_map(params![run, WakeState::Live.as_str(), WakeState::Armed.as_str(), WAKES_MAX + 1], |row| {
            Ok(Wake {
                role: row.get(0)?,
                key: row.get(1)?,
                state: row.get(2)?,
                due_ms: row.get(3)?,
            })
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let truncated = wakes.len() > WAKES_MAX;
    wakes.truncate(WAKES_MAX);
    Ok(Automation { wakes, machines, policies: active_policies(db, run)?, recent: Vec::new(), truncated })
}

#[derive(Serialize)]
pub(crate) struct SideActivity {
    role: String,
    turn: String,
    phase: JobPhase,
    /// When this turn was reserved, so a reconnected client shows its true elapsed time.
    started_at: Option<String>,
    inference_at: Option<String>,
    inference_summary: Option<String>,
    model: Option<String>,
    effort: Option<String>,
    service_tier: Option<String>,
    progress: crate::agent_progress::AgentProgress,
}

/// Recover quiet roles even when other agents have filled the transcript page.
/// Only fact metadata and enumerated lifecycle values cross this boundary.
#[derive(Serialize)]
struct RecentActivity {
    role: String,
    seq: u64,
    at: Option<String>,
    kind: String,
    value: Option<String>,
}

pub(crate) fn agent_snapshot(
    db: &Connection,
    run: &str,
    cursor: u64,
) -> Result<(Vec<SideActivity>, Automation)> {
    let mut state = automation(db, run)?;
    let mut roles: Vec<&str> = state.policies.iter().map(|p| p.role.as_str()).collect();
    roles.extend(["side", "advisor"]);
    roles.extend(state.wakes.iter().map(|w| w.role.as_str()));
    let mut activity = side_activity(db, run, cursor, &roles)?;
    let mut recent = Vec::new();
    for row in &mut activity {
        row.progress = crate::agent_progress::read(db, run, cursor, &row.role, &row.turn)?;
        if row.phase == JobPhase::Running {
            row.progress.stall = crate::worker_stall::shown_stall(db, run, &row.turn, cursor)?;
        }
        if roles.contains(&row.role.as_str()) {
            recent.extend(recent_activity(db, run, cursor, &row.role, &row.turn)?);
        }
    }
    // Handoffs belong to the engine and Core, not to the original side turn.
    recent.extend(advisor_history(db, run, cursor)?);
    state.recent = recent;
    Ok((activity, state))
}

pub(crate) const ADVISOR_HISTORY_INDEX: &str = "
CREATE INDEX IF NOT EXISTS advisor_history ON events(run,seq DESC)
    WHERE kind IN ('advisor.review.finished','advisor.handoff_included','advisor.handoff_resolved');";

/// The review, delivery and resolution can be separated by arbitrarily many wakes.
/// Only public status codes cross the owner-view boundary, never an action or reason.
fn advisor_history(db: &Connection, run: &str, cursor: u64) -> Result<Vec<RecentActivity>> {
    let mut statement = db.prepare_cached(
        "SELECT e.seq,clock.at,e.kind,
                CASE e.kind
                    WHEN 'advisor.review.finished' THEN json_extract(e.payload,'$.outcome')
                    WHEN 'advisor.handoff_included' THEN json_extract(e.payload,'$.recipient')
                    WHEN 'advisor.handoff_resolved' THEN json_extract(e.payload,'$.disposition')
                END
         FROM events e LEFT JOIN event_time clock ON clock.run=e.run AND clock.seq=e.seq
         WHERE e.run=?1 AND e.seq<=?2
           AND e.kind IN ('advisor.review.finished','advisor.handoff_included','advisor.handoff_resolved')
         ORDER BY e.seq DESC LIMIT 12",
    )?;
    let rows = statement.query_map(params![run, cursor], |row| {
        let value = row.get_ref(3)?.as_str().ok().filter(|s| matches!(*s,
            "recommend" | "abstain" | "no_change" | "core" | "accepted" |
            "already_in_progress" | "declined" | "needs_evidence"
        ));
        Ok(RecentActivity {
            role: "advisor".to_owned(),
            seq: row.get(0)?,
            at: row.get(1)?,
            kind: row.get(2)?,
            value: value.map(str::to_owned),
        })
    })?;
    Ok(rows.collect::<rusqlite::Result<Vec<_>>>()?)
}

fn recent_activity(
    db: &Connection,
    run: &str,
    cursor: u64,
    role: &str,
    turn: &str,
) -> Result<Vec<RecentActivity>> {
    // The (run, turn, seq) index avoids scanning unrelated wakes or hydrating messages.
    let mut statement = db.prepare_cached(
        "SELECT f.seq,clock.at,e.kind,
                CASE e.kind
                    WHEN 'turn.reserved' THEN json_extract(e.payload,'$.trigger.cause.kind')
                    WHEN 'turn.finished' THEN json_extract(e.payload,'$.outcome.kind')
                    WHEN 'message.completed' THEN json_extract(e.payload,'$.phase')
                    WHEN 'side.outcome' THEN json_extract(e.payload,'$.outcome')
                END
         FROM fact_metadata f
         JOIN events e ON e.run=f.run AND e.seq=f.seq
         LEFT JOIN event_time clock ON clock.run=f.run AND clock.seq=f.seq
         WHERE f.run=?1 AND f.turn=?2 AND f.seq<=?3
           AND e.kind IN ('turn.reserved','turn.finished','turn.cancel_requested',
                          'side_digest.skipped_unchanged','message.completed',
                          'side.outcome')
         ORDER BY f.seq DESC LIMIT 12",
    )?;
    let rows = statement.query_map(params![run, turn, cursor], |row| {
        let value = row.get_ref(3)?.as_str().ok().filter(|s| matches!(*s,
            "input" | "system" | "final" | "quiet" | "acted" | "abstain" | "queued" | "delivered" |
            "suggest" | "completed" | "cancelled" | "failed" | "refused" | "timed_out" |
            "budget_exceeded"
        ));
        Ok(RecentActivity {
            role: role.to_owned(),
            seq: row.get(0)?,
            at: row.get(1)?,
            kind: row.get(2)?,
            value: value.map(str::to_owned),
        })
    })?;
    Ok(rows.collect::<rusqlite::Result<Vec<_>>>()?)
}

fn side_activity(db: &Connection, run: &str, cursor: u64, sides: &[&str]) -> Result<Vec<SideActivity>> {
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
                json_extract(reservation.payload,'$.effort'),
                json_extract(reservation.payload,'$.service_tier'),started.at
         FROM jobs_at_cursor j
         LEFT JOIN events reservation ON reservation.run=?1 AND reservation.seq=j.seq
         LEFT JOIN event_time started ON started.run=?1 AND started.seq=j.seq
         LEFT JOIN answers a ON a.role=j.role
         LEFT JOIN events e ON e.run=?1 AND e.seq=a.seq
         LEFT JOIN event_time clock ON clock.run=e.run AND clock.seq=e.seq
         WHERE j.rank=1
         ORDER BY j.role IN (SELECT value FROM json_each(?4)) DESC,j.seq DESC LIMIT ?3",
    )?;
    let activity = statement
        .query_map(params![run, cursor, SIDE_ACTIVITY_ROWS_MAX, serde_json::to_string(sides)?], |row| {
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, String>(1)?,
                row.get::<_, String>(2)?,
                row.get::<_, Option<String>>(3)?,
                row.get::<_, Option<String>>(4)?,
                row.get::<_, Option<String>>(5)?,
                row.get::<_, Option<String>>(6)?,
                row.get::<_, Option<String>>(7)?,
                row.get::<_, Option<String>>(8)?,
                row.get::<_, Option<String>>(9)?,
            ))
        })?
        .map(|row| {
            let (role, turn, phase, inference_at, call, reply, model, effort, service_tier, started_at) = row?;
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
                started_at,
                inference_at,
                inference_summary: call.or(reply),
                model,
                effort,
                service_tier,
                progress: crate::agent_progress::AgentProgress::default(),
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
    let (side_activity, automation) = if historical {
        (Vec::new(), None)
    } else {
        let (activity, state) = agent_snapshot(db, run, cursor)?;
        (activity, Some(state))
    };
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
        extra_folder: if historical { None } else { crate::extra_folder::view(db, run)? },
        agent_box: crate::agent_box::session::view(db, run)?,
        nodes,
        turns: jobs,
        paused_providers,
        open_tool_clocks: if historical {
            BTreeMap::new()
        } else {
            open_tool_clocks(db, run)?
        },
        automation,
        side_activity,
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
    fn automation_shows_only_current_run_and_live_triggers() -> Result<()> {
        let db = Connection::open_in_memory()?;
        db.execute_batch(
            r#"CREATE TABLE runs(run TEXT PRIMARY KEY);
             INSERT INTO runs VALUES ('r');
             CREATE TABLE wakes(run TEXT,role TEXT,key TEXT,state TEXT,due_ms INTEGER);
             CREATE TABLE machines(run TEXT,name TEXT,state TEXT,count INTEGER,definition TEXT);
             INSERT INTO wakes VALUES ('r','manager','cadence','live',3000),
               ('r','manager','discard','cleared',0),('r','side','old','fired',0),
               ('a','manager','foreign','armed',0),('r','core','check','armed',1);
             INSERT INTO machines VALUES ('r','study','audit',2,'{"limit":4,"goal":"private"}'),
               ('a','foreign','stop',1,'{"limit":1}');"#,
        )?;
        db.execute_batch(crate::profile_agents::store::SCHEMA)?;
        db.execute_batch(
            r#"CREATE TABLE monitors_v1(run TEXT, owner_role TEXT, state TEXT);
               INSERT INTO monitors_v1 VALUES ('r','manager','{"fire_count":3,"last":"private"}'),
                 ('r','core','{"fire_count":15}'), ('a','manager','{"fire_count":1}');"#,
        )?;
        db.execute(
            "INSERT INTO agent_profile_versions VALUES('r',1,?,'user','fixture','configure')",
            [serde_json::to_string(&crate::profile_agents::defaults()?)?],
        )?;
        let view = automation(&db, "r")?;
        let manager = view
            .policies
            .iter()
            .find(|row| row.role == "manager")
            .ok_or_else(|| anyhow::anyhow!("default manager"))?;
        assert!(manager.recipients.iter().any(|target| target == "core"));
        assert!(!manager.workspace_write);
        assert_eq!((manager.monitor_count, manager.monitor_fires), (1, 3));
        assert!(manager.cadence_seconds.is_some());
        assert!(!manager.can_revise);
        assert!(!manager.can_revise_others);
        assert!(manager.context.iter().any(|name| name == "goal"));
        assert!(!serde_json::to_string(&view)?.contains("agent.playbook"));
        assert!(!view.truncated);
        assert_eq!(view.wakes.len(), 1);
        assert_eq!(view.wakes[0].due_ms, Some(3000));
        assert_eq!(view.machines.len(), 1);
        assert_eq!(view.machines[0].count, 2);
        assert_eq!(view.machines[0].limit, 4);
        assert!(!serde_json::to_string(&view)?.contains("private"));
        Ok(())
    }

    #[test]
    fn advisor_history_keeps_core_receipts_across_turns_without_disclosing_content() -> Result<()> {
        let db = Connection::open_in_memory()?;
        db.execute_batch(
            r#"CREATE TABLE events(run TEXT,seq INTEGER,kind TEXT,payload TEXT);
             CREATE TABLE event_time(run TEXT,seq INTEGER,at TEXT);
             INSERT INTO events VALUES
                ('r',1,'advisor.review.finished','{"outcome":"recommend","action":"private"}'),
                ('s',2,'advisor.handoff_resolved','{"disposition":"declined"}'),
                ('r',3,'advisor.handoff_included','{"recipient":"core"}'),
                ('r',4,'advisor.handoff_resolved','{"disposition":"accepted","reason":"private"}'),
                ('r',5,'advisor.review.finished','{"outcome":"private"}'),
                ('r',6,'advisor.review.finished','{"outcome":"no_change"}');
             INSERT INTO event_time VALUES ('r',4,'2026-12-18T03:00:00Z');"#,
        )?;
        db.execute_batch(ADVISOR_HISTORY_INDEX)?;
        let rows = advisor_history(&db, "r", 5)?;
        assert_eq!(rows.iter().map(|row| row.seq).collect::<Vec<_>>(), vec![5, 4, 3, 1]);
        assert_eq!(rows[1].at.as_deref(), Some("2026-12-18T03:00:00Z"));
        assert_eq!(rows[1].value.as_deref(), Some("accepted"));
        assert_eq!(rows[2].value.as_deref(), Some("core"));
        assert_eq!(rows[3].value.as_deref(), Some("recommend"));
        assert!(!serde_json::to_string(&rows)?.contains("private"));
        Ok(())
    }

    #[test]
    fn recent_activity_filters_run_turn_cursor_and_private_fields() -> Result<()> {
        let db = Connection::open_in_memory()?;
        db.execute_batch(
            r#"CREATE TABLE events(run TEXT,seq INTEGER,kind TEXT,payload TEXT);
             CREATE TABLE event_time(run TEXT,seq INTEGER,at TEXT);
             CREATE TABLE fact_metadata(run TEXT,seq INTEGER,turn TEXT);
             INSERT INTO fact_metadata VALUES ('r',1,'t'),('r',2,'t'),('r',3,'other'),
                ('s',4,'t'),('r',5,'t'),('r',6,'t'),('r',7,'t');
             INSERT INTO events VALUES
                ('r',1,'turn.reserved','{"trigger":{"cause":{"kind":"input"}}}'),
                ('r',2,'message.completed','{"phase":"final","text":"private"}'),
                ('r',3,'turn.finished','{"outcome":{"kind":"completed"}}'),
                ('s',4,'turn.finished','{"outcome":{"kind":"completed"}}'),
                ('r',5,'side.outcome','{"outcome":"private"}'),
                ('r',6,'tool.finished','{"text":"private"}'),
                ('r',7,'turn.finished','{"outcome":{"kind":"completed"}}');
             INSERT INTO event_time VALUES ('r',2,'2026-12-18T03:00:00Z');"#,
        )?;
        let rows = recent_activity(&db, "r", 6, "advisor", "t")?;
        assert_eq!(rows.iter().map(|row| row.seq).collect::<Vec<_>>(), vec![5, 2, 1]);
        assert_eq!(rows[1].at.as_deref(), Some("2026-12-18T03:00:00Z"));
        assert_eq!(rows[2].value.as_deref(), Some("input"));
        assert!(!serde_json::to_string(&rows)?.contains("private"));
        Ok(())
    }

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
             INSERT INTO event_time VALUES ('r',4,'2026-01-01T12:00:00Z'),
               ('r',7,'2026-01-01T12:00:30Z'),('r',12,'2026-01-01T12:01:00Z');"#,
        )?;
        let rows = side_activity(&db, "r", 9, &["manager"])?;
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].role, "manager");
        assert_eq!(rows[0].turn, "active");
        assert!(rows[0].phase == JobPhase::Running);
        assert_eq!(rows[0].model.as_deref(), Some("gpt-6.2-sol"));
        assert_eq!(rows[0].effort.as_deref(), Some("high"));
        assert_eq!(rows[0].started_at.as_deref(), Some("2026-01-01T12:00:30Z"));
        assert_eq!(
            rows[0].inference_at.as_deref(),
            Some("2026-01-01T12:00:00Z")
        );
        assert_eq!(
            rows[0].inference_summary.as_deref(),
            Some("Earlier findings")
        );
        let rows = side_activity(&db, "r", 12, &["manager"])?;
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
        let rows = side_activity(&db, "r", 9, &["manager"])?;
        assert_eq!(rows[0].inference_summary.as_deref(), Some(crate::side_outcome::QUIET_CHECK_SUMMARY));
        Ok(())
    }
}
