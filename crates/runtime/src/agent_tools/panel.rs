//! `panel_update` (SIDE_AGENTS_SPEC §3.3, SYN-6428): side-agent panels as journaled view specs.
//!
//! A panel binds `panel_id` to a registered surface source and one of its declared views; the
//! spec is data validated like the agent-UI panel view (`surface/agent_ui.rs`: typed
//! `SourceId`/`ViewId`, the view must be one the source registers), never widget code.
//!
//! - `mount` creates the panel and its monitors through `monitors::store`, owned by the caller:
//!   `stale` (after the spec's `stale_after_ms`, badging the panel) and `shape_changed`.
//!   Mounting an already-mounted id is a revise.
//! - `revise` replaces the spec and updates the monitors in place.
//! - `retire` deletes the panel and its monitors; an unknown id is a typed refusal.
//!
//! Every write is checked before anything is written, so a refusal leaves no partial state.
//! Facts: `panel.updated` per change, `panel.stale` when the stale monitor badges the panel
//! "data stalled", `panel.fresh` when the source moves again ([`after_monitor_tick`]).
use anyhow::Result;
use engine_core::limits::{MONITORS_LIVE_PER_AGENT_MAX, SIDE_PANELS_LIVE_MAX};
use engine_core::view_state::{Change, Density, Mount, MountId, Slot, SourceId, ViewId};
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use serde_json::json;

use super::{LaneTool, once};
use crate::journal::append_explicit;
use crate::monitors::model::{Badge, Condition, Every, Expires, Monitor, MonitorSpec, OnFire, Retention, Source};
use crate::monitors::store::{self, MonitorRefusal};
use crate::monitors::tick::FiredMonitor;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use crate::tool_registry::{StepContext, ToolCall, ToolDispatch, ToolRefusalCode, complete, refused};

/// Migration step `visualizer_v1` (lane:visualizer): the projection of live panels.
pub(crate) const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS side_panels_v1(
    run TEXT NOT NULL, panel_id TEXT NOT NULL, owner_role TEXT NOT NULL,
    source TEXT NOT NULL, view_spec TEXT NOT NULL, stalled_at_seq INTEGER,
    PRIMARY KEY(run,panel_id));";

/// Monitors one panel owns.
const MONITORS_PER_PANEL: usize = 2;

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
enum Op {
    Mount,
    Revise,
    Retire,
}

/// The view spec: which declared view of the source to draw, and when its data counts as stalled.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub(crate) struct ViewSpec {
    view: ViewId,
    stale_after_ms: u64,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Args {
    op: Op,
    panel_id: MountId,
    /// Required for mount and revise; ignored by retire.
    #[serde(default)]
    source: Option<SourceId>,
    #[serde(default)]
    view_spec: Option<ViewSpec>,
}

/// A typed refusal the model can act on; never an engine fault.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
#[serde(tag = "code", rename_all = "snake_case")]
pub(crate) enum PanelRefusal {
    /// `mount`/`revise` without both `source` and `view_spec`.
    SpecMissing,
    /// `stale_after_ms` is zero.
    StaleWindowZero,
    /// The source is not registered, or does not declare `view`.
    ViewUnknown,
    /// `revise` or `retire` of a panel that is not mounted.
    PanelUnknown,
    /// Only the panel's owner, or an agent granted `manage_monitors`, may change it.
    NotOwner,
    /// The caller's monitors would exceed the per-agent cap.
    MonitorLimit { max: usize },
    /// The run already shows `max` panels; retire one first.
    PanelLimit { max: usize },
    Monitor { refusal: MonitorRefusal },
}

#[derive(Debug, PartialEq, Serialize)]
#[serde(tag = "status", rename_all = "snake_case")]
pub(crate) enum PanelOutput {
    Mounted { panel_id: String, monitors: Vec<String>, fact: i64 },
    Revised { panel_id: String, monitors: Vec<String>, fact: i64 },
    Retired { panel_id: String, monitors: Vec<String>, fact: i64 },
    Refused { refusal: PanelRefusal },
}

struct Mounted {
    owner_role: String,
}

fn mounted(tx: &Transaction, run: &str, panel_id: &str) -> Result<Option<Mounted>> {
    Ok(tx
        .query_row(
            "SELECT owner_role FROM side_panels_v1 WHERE run=?1 AND panel_id=?2",
            params![run, panel_id],
            |row| row.get(0),
        )
        .optional()?
        .map(|owner_role| Mounted { owner_role }))
}

/// The panel's monitor ids, derived from the panel id so retire finds them.
pub(crate) fn monitor_ids(panel_id: &str) -> [String; MONITORS_PER_PANEL] {
    [format!("panel.{panel_id}.stale"), format!("panel.{panel_id}.shape")]
}

/// lane:roles (SYN-6428, V-S4): the owner's wake when the panel's Glyph source ends, so a
/// settled panel is retired on its end, not badged "data stalled" a stale window later. A
/// source that never emits `source.ended` never fires it; retire and run end clear it.
pub(crate) fn ended_wake_key(panel_id: &str) -> String {
    format!("panel.{panel_id}.ended")
}

fn arm_ended(tx: &Transaction, run: &str, owner: &str, panel_id: &str, source: &SourceId) -> Result<()> {
    let condition = crate::wakes::Condition::Signal {
        source: crate::wakes::SignalSource::Glyph {
            stream: source.as_str().to_owned(),
            kind: Some(crate::glyph_bridge::Kind::SourceEnded),
        },
    };
    // An owner already subscribed to this exact end (a profile signal such as
    // `glyph:<source>/source.ended`) is woken by that wake; a second one would wake it twice.
    let covered: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM wakes WHERE run=?1 AND role=?2 AND key<>?3 AND condition=?4 AND state IN (?5,?6))",
        params![
            run,
            owner,
            ended_wake_key(panel_id),
            condition.encode()?,
            crate::wakes::WakeState::Live.as_str(),
            crate::wakes::WakeState::Armed.as_str()
        ],
        |row| row.get(0),
    )?;
    if covered {
        return Ok(());
    }
    crate::wakes::register(tx, run, owner, &ended_wake_key(panel_id), &condition)
}

fn monitor_specs(panel_id: &str, source: &SourceId, spec: &ViewSpec) -> [MonitorSpec; MONITORS_PER_PANEL] {
    let watch = |condition, badge, cooldown_ms| MonitorSpec {
        source: Source::Panel { id: source.as_str().to_owned() },
        condition,
        every: Every::OnCommit,
        debounce_ms: 0,
        cooldown_ms,
        on_fire: OnFire { badge },
        expires: Expires::RunEnd,
        retention: Retention::RunScoped,
    };
    [
        // A stalled source re-wakes at most once per window, not every pass.
        watch(Condition::Stale { after_ms: spec.stale_after_ms }, Badge::Panel { id: panel_id.to_owned() }, spec.stale_after_ms),
        watch(Condition::ShapeChanged {}, Badge::None, 0),
    ]
}

fn view_declared(db: &Connection, run: &str, source: &SourceId, view: &ViewId) -> Result<bool> {
    Ok(db.query_row(
        "SELECT EXISTS(SELECT 1 FROM surface_sources, json_each(registration, '$.views')
         WHERE run=?1 AND source=?2 AND value=?3)",
        params![run, source.as_str(), view.as_str()],
        |row| row.get(0),
    )?)
}

/// The caller's `manage_monitors` grant from its applied agent entry.
fn manages_others(tx: &Transaction, step: &StepContext<'_>) -> Result<bool> {
    Ok(crate::profile_agents::store::active(tx, step.run)?
        .and_then(|set| set.agents.into_iter().find(|entry| entry.name == step.actor))
        .is_some_and(|entry| entry.grants.manage_monitors))
}

fn live_monitors(tx: &Transaction, run: &str, owner: &str) -> Result<usize> {
    let count: i64 =
        tx.query_row("SELECT COUNT(*) FROM monitors_v1 WHERE run=?1 AND owner_role=?2", params![run, owner], |row| row.get(0))?;
    Ok(usize::try_from(count)?)
}

fn live_panels(tx: &Transaction, run: &str) -> Result<usize> {
    let count: i64 = tx.query_row("SELECT COUNT(*) FROM side_panels_v1 WHERE run=?1", [run], |row| row.get(0))?;
    Ok(usize::try_from(count)?)
}

fn metadata<'a>(step: &'a StepContext<'a>) -> FactMetadata<'a> {
    FactMetadata {
        actor: ActorRef::Agent(step.actor),
        cause: CauseRef::Turn(step.turn),
        subject: SubjectId::Node(step.actor),
        turn: Some(step.turn),
        kind_version: 1,
    }
}

/// Apply one checked change; `Err(PanelRefusal)` writes nothing.
fn apply(tx: &Transaction, step: &StepContext<'_>, key: &str, args: Args) -> Result<PanelOutput> {
    let refuse = |refusal| Ok(PanelOutput::Refused { refusal });
    let panel_id = args.panel_id.as_str();
    let existing = mounted(tx, step.run, panel_id)?;
    if let Some(panel) = &existing
        && panel.owner_role != step.actor
        && !manages_others(tx, step)?
    {
        return refuse(PanelRefusal::NotOwner);
    }
    let ids = monitor_ids(panel_id);
    if args.op == Op::Retire {
        let Some(panel) = existing else { return refuse(PanelRefusal::PanelUnknown) };
        for id in &ids {
            // A monitor the owner already deleted is not an error at retire.
            if let Err(refusal) = store::delete(tx, step.run, &panel.owner_role, false, id)?
                && refusal != MonitorRefusal::NotFound
            {
                return refuse(PanelRefusal::Monitor { refusal });
            }
        }
        tx.execute("DELETE FROM side_panels_v1 WHERE run=?1 AND panel_id=?2", params![step.run, panel_id])?;
        tx.execute("DELETE FROM wakes WHERE run=?1 AND role=?2 AND key=?3", params![step.run, panel.owner_role, ended_wake_key(panel_id)])?; // lane:roles
        crate::surface::view::project_side_panel(tx, step.run, Change::Unmount { id: args.panel_id.clone() })?;
        let fact = append_explicit(
            tx,
            step.run,
            "panel.updated",
            step.cause,
            json!({"op":"retired","panel_id":panel_id,"monitors":ids,"call":key}),
            metadata(step),
        )?;
        return Ok(PanelOutput::Retired { panel_id: panel_id.to_owned(), monitors: ids.to_vec(), fact });
    }
    let (Some(source), Some(spec)) = (args.source, args.view_spec) else { return refuse(PanelRefusal::SpecMissing) };
    if spec.stale_after_ms == 0 {
        return refuse(PanelRefusal::StaleWindowZero);
    }
    if !view_declared(tx, step.run, &source, &spec.view)? {
        return refuse(PanelRefusal::ViewUnknown);
    }
    let specs = monitor_specs(panel_id, &source, &spec);
    let view_spec = serde_json::to_string(&spec)?;
    // The role that owns the panel; a revise by a managing role keeps the original owner.
    let mounted_by = existing.as_ref().map_or_else(|| step.actor.to_owned(), |panel| panel.owner_role.clone());
    let (op, monitors) = match existing {
        // Mounting an already-mounted id is a revise; `revise` of an unknown id is refused.
        Some(panel) => {
            for (id, spec) in ids.iter().zip(&specs) {
                let monitor = Monitor { id: id.clone(), owner_role: panel.owner_role.clone(), spec: spec.clone() };
                let result = match store::load(tx, step.run, id)? {
                    Some(_) => store::update(tx, step.run, &panel.owner_role, false, id, spec)?,
                    None => store::create(tx, step.run, &monitor)?,
                };
                if let Err(refusal) = result {
                    return refuse(PanelRefusal::Monitor { refusal });
                }
            }
            tx.execute(
                "UPDATE side_panels_v1 SET source=?3,view_spec=?4,stalled_at_seq=NULL WHERE run=?1 AND panel_id=?2",
                params![step.run, panel_id, source.as_str(), view_spec],
            )?;
            ("revised", ids)
        }
        None if args.op == Op::Revise => return refuse(PanelRefusal::PanelUnknown),
        None => {
            if live_panels(tx, step.run)? >= SIDE_PANELS_LIVE_MAX {
                return refuse(PanelRefusal::PanelLimit { max: SIDE_PANELS_LIVE_MAX });
            }
            if live_monitors(tx, step.run, step.actor)? + MONITORS_PER_PANEL > MONITORS_LIVE_PER_AGENT_MAX {
                return refuse(PanelRefusal::MonitorLimit { max: MONITORS_LIVE_PER_AGENT_MAX });
            }
            for id in &ids {
                if store::load(tx, step.run, id)?.is_some() {
                    return refuse(PanelRefusal::Monitor { refusal: MonitorRefusal::AlreadyExists });
                }
            }
            for (id, spec) in ids.iter().zip(specs) {
                let monitor = Monitor { id: id.clone(), owner_role: step.actor.to_owned(), spec };
                // Checked above: valid, not present, under the cap, never a probe.
                if let Err(refusal) = store::create(tx, step.run, &monitor)? {
                    anyhow::bail!("panel_monitor_create_unexpected refusal={refusal:?}");
                }
            }
            tx.execute(
                "INSERT INTO side_panels_v1(run,panel_id,owner_role,source,view_spec,stalled_at_seq) VALUES(?1,?2,?3,?4,?5,NULL)",
                params![step.run, panel_id, step.actor, source.as_str(), view_spec],
            )?;
            ("mounted", ids)
        }
    };
    let owner = mounted(tx, step.run, panel_id)?.map_or_else(|| step.actor.to_owned(), |panel| panel.owner_role);
    arm_ended(tx, step.run, &owner, panel_id, &source)?; // lane:roles
    let mount = Mount {
        id: args.panel_id.clone(),
        view_id: spec.view.clone(),
        source_id: source.clone(),
        slot: Slot::RightTop,
        density: Density::Standard,
        full_rows: None,
        emits: None,
        consumes: None,
        mounted_by: Some(mounted_by),
    };
    crate::surface::view::project_side_panel(tx, step.run, Change::Mount { mount })?;
    let fact = append_explicit(
        tx,
        step.run,
        "panel.updated",
        step.cause,
        json!({"op":op,"panel_id":panel_id,"source":source.as_str(),"view_spec":spec,"monitors":monitors,"call":key}),
        metadata(step),
    )?;
    let panel_id = panel_id.to_owned();
    let monitors = monitors.to_vec();
    Ok(match op {
        "mounted" => PanelOutput::Mounted { panel_id, monitors, fact },
        _ => PanelOutput::Revised { panel_id, monitors, fact },
    })
}

fn handler(tx: &Transaction, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<ToolDispatch> {
    let Ok(args) = serde_json::from_str::<Args>(call.arguments) else {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    };
    once(tx, step, call, |key| complete(&apply(tx, step, key, args)?))
}

/// What a panel's source shows right now: one reader for the ticker's `panel:<id>` monitor
/// observation and the badge, so the two never disagree.
pub(crate) struct SourceReading {
    /// Data progress: the source's journal head (registration plus journaled data facts,
    /// `stream::source_head`) plus the bytes the Glyph bridge has followed for a stream of the
    /// same id. Both only grow, so any data moves it; a registration alone never has to.
    pub(crate) progress: i64,
    /// Structural signature: a digest of the registered fact and stream schemas plus the
    /// Glyph bridge's folded metric names.
    pub(crate) shape: String,
}

/// `None` when `source` is neither a registered surface source nor a followed Glyph stream.
pub(crate) fn read_source(db: &Connection, run: &str, source: &str) -> Result<Option<SourceReading>> {
    use sha2::{Digest, Sha256};
    let registration: Option<String> = db
        .query_row("SELECT registration FROM surface_sources WHERE run=?1 AND source=?2", params![run, source], |row| row.get(0))
        .optional()?;
    let glyph: Option<i64> = db
        .query_row(
            "SELECT (SELECT COALESCE(sum(offset),0) FROM glyph_cursors c WHERE c.run=g.run AND c.stream=g.stream)
             FROM glyph_sources g WHERE g.run=?1 AND g.stream=?2",
            params![run, source],
            |row| row.get(0),
        )
        .optional()?;
    if registration.is_none() && glyph.is_none() {
        return Ok(None);
    }
    let head = i64::try_from(crate::stream::source_head(db, run, source)?)?;
    let schemas = match &registration {
        Some(body) => {
            let body: serde_json::Value = serde_json::from_str(body)?;
            json!([body.get("facts"), body.get("streams")])
        }
        None => serde_json::Value::Null,
    };
    let metrics: Vec<String> = {
        let mut statement = db.prepare("SELECT name FROM glyph_windows WHERE run=?1 AND stream=?2 ORDER BY name")?;
        statement.query_map(params![run, source], |row| row.get(0))?.collect::<rusqlite::Result<_>>()?
    };
    let digest = Sha256::digest(json!({"schemas": schemas, "metrics": metrics}).to_string().as_bytes());
    let shape = digest.iter().map(|byte| format!("{byte:02x}")).collect();
    Ok(Some(SourceReading { progress: head.saturating_add(glyph.unwrap_or(0)), shape }))
}

fn progress(tx: &Transaction, run: &str, source: &str) -> Result<i64> {
    Ok(read_source(tx, run, source)?.map_or(0, |reading| reading.progress))
}

fn engine_fact(tx: &Transaction, run: &str, kind: &str, payload: serde_json::Value, panel_id: &str) -> Result<i64> {
    let cause: i64 = tx.query_row("SELECT COALESCE(max(seq),0) FROM events WHERE run=?", [run], |row| row.get(0))?;
    append_explicit(
        tx,
        run,
        kind,
        cause,
        payload,
        FactMetadata {
            actor: ActorRef::Engine,
            cause: CauseRef::System("panel_monitor"),
            subject: SubjectId::Node(panel_id),
            turn: None,
            kind_version: 1,
        },
    )
}

/// After a ticker pass's monitor evaluation (`wakes::ticker::journal_pass`): badge each panel
/// whose `stale` monitor fired "data stalled" (once, until fresh data), and clear the badge of
/// each stalled panel whose source has moved since. Returns the fires that wake their owner:
/// one stall is one woken turn, so a stale monitor re-firing on an already-badged panel wakes
/// nobody, and the owner's own `panel.stale` signal skips the badge this fire already woke it
/// for. Other badge-carrying conditions have no badge meaning yet and pass through.
pub(crate) fn after_monitor_tick(tx: &Transaction, run: &str, fired: Vec<FiredMonitor>) -> Result<Vec<FiredMonitor>> {
    let mut waking = Vec::with_capacity(fired.len());
    for fired in fired {
        let (Badge::Panel { id: panel_id }, Condition::Stale { .. }) = (&fired.monitor.spec.on_fire.badge, &fired.monitor.spec.condition)
        else {
            waking.push(fired);
            continue;
        };
        let panel: Option<(String, Option<i64>)> = tx
            .query_row(
                "SELECT source, stalled_at_seq FROM side_panels_v1 WHERE run=?1 AND panel_id=?2",
                params![run, panel_id],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .optional()?;
        let source = match panel {
            None => {
                waking.push(fired);
                continue;
            }
            // Already badged for this stall: the owner was woken when it began.
            Some((_, Some(_))) => continue,
            Some((source, None)) => source,
        };
        if crate::campaign_read::source_terminal(tx, run, &source)? { continue; } // lane:hcread: a finished campaign is never "data stalled"

        let seq = progress(tx, run, &source)?;
        tx.execute("UPDATE side_panels_v1 SET stalled_at_seq=?3 WHERE run=?1 AND panel_id=?2", params![run, panel_id, seq])?;
        let badge = engine_fact(
            tx,
            run,
            "panel.stale",
            json!({"panel_id":panel_id,"source":source,"badge":"data_stalled","monitor":fired.monitor.id}),
            panel_id,
        )?;
        consume_owner_signal(tx, run, &fired.monitor.owner_role, badge)?;
        waking.push(fired);
    }
    let stalled: Vec<(String, String, i64)> = {
        let mut statement =
            tx.prepare("SELECT panel_id, source, stalled_at_seq FROM side_panels_v1 WHERE run=?1 AND stalled_at_seq IS NOT NULL")?;
        statement
            .query_map([run], |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)))?
            .collect::<rusqlite::Result<_>>()?
    };
    for (panel_id, source, stalled_at) in stalled {
        if progress(tx, run, &source)? != stalled_at {
            tx.execute("UPDATE side_panels_v1 SET stalled_at_seq=NULL WHERE run=?1 AND panel_id=?2", params![run, panel_id])?;
            engine_fact(tx, run, "panel.fresh", json!({"panel_id":panel_id,"source":source,"badge":"data_stalled"}), &panel_id)?;
        }
    }
    Ok(waking)
}

/// The owner's live `panel.stale` signal wake has already been answered by the monitor fire
/// that badged the panel: move its cursor to the badge fact so the signal does not wake the
/// same role a second time next pass. Only the owner's cursor moves; other roles listening
/// for `panel.stale` still wake. A fired (busy) wake re-arms after its turn, past this fact.
fn consume_owner_signal(tx: &Transaction, run: &str, owner: &str, badge: i64) -> Result<()> {
    let condition = crate::wakes::Condition::Signal { source: crate::wakes::SignalSource::PanelStale }.encode()?;
    tx.execute(
        "UPDATE wakes SET after_seq=?4 WHERE run=?1 AND role=?2 AND condition=?3 AND state=?5 AND after_seq<?4",
        params![run, owner, condition, badge, crate::wakes::WakeState::Live.as_str()],
    )?;
    Ok(())
}

pub(crate) const UPDATE: LaneTool = LaneTool {
    name: "panel_update",
    description: "Mount, revise or retire a side-agent panel. A panel shows one declared view of a registered source; give a view spec, never widget code. Mount creates the panel's stale and shape_changed monitors (you own them); retire deletes them. Mounting a mounted id revises it.",
    parameters: SCHEMA_JSON,
    handler,
};

const SCHEMA_JSON: &str = r#"{"type":"object","properties":{
"op":{"enum":["mount","revise","retire"]},
"panel_id":{"type":"string","minLength":1,"maxLength":96},
"source":{"type":"string","minLength":1,"maxLength":96},
"view_spec":{"type":"object","properties":{
 "view":{"type":"string","minLength":1,"maxLength":96},
 "stale_after_ms":{"type":"integer","minimum":1}
},"required":["view","stale_after_ms"],"additionalProperties":false}
},"required":["op","panel_id"],"additionalProperties":false}"#;

#[cfg(test)]
#[path = "panel_tests.rs"]
mod tests;
