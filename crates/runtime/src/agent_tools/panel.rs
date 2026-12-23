//! `panel_update` (SIDE_AGENTS_SPEC §3.3, SYN-6428): side-agent panels as journaled view specs.
//!
//! A panel binds `panel_id` to a registered surface source and one of its declared views; the
//! spec is data validated like the agent-UI panel view (`surface/agent_ui.rs`: typed
//! `SourceId`/`ViewId`, the view must be one the source registers), never widget code.
//!
//! - `mount` creates the panel and its monitors through `monitors::store`, owned by the caller:
//!   `stale` (after the spec's `stale_after_ms`, badging the panel) and `shape_changed`.
//!   Mounting an existing side-agent panel ID revises it. Owner mounts are read-only to this tool.
//! - `revise` replaces the spec and updates the monitors in place.
//! - `show` transitions a warm-hidden or minimized panel back to `visible` (defaulting
//!   `focus = false` and optionally updating `placement`) without recreating monitors.
//! - `hide` transitions a live panel to `hidden_warm` without deleting its monitors or state.
//! - `retire` deletes the panel and its monitors; an unknown id is a typed refusal.
//!
//! Every write is checked before anything is written, so a refusal leaves no partial state.
//! Side-agent tool calls cannot self-promote `trust_state` to `semantically_verified` or
//! `human_approved`.
//! Facts: `panel.updated` per change, `panel.stale` when the stale monitor badges the panel
//! "data stalled" or when [`invalidate_panels_for_target`] marks a bound target digest stale,
//! `panel.fresh` when the source moves again ([`after_monitor_tick`]).
#[path = "panel_retired.rs"]
pub(crate) mod retired;

use anyhow::Result;
use engine_core::limits::{MONITORS_LIVE_PER_AGENT_MAX, SIDE_PANELS_LIVE_MAX};
use engine_core::view_state::{Change, Density, Mount, MountId, Slot, SourceId, ViewId};
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};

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
    Show,
    Hide,
}

/// Surface kind backed by a mounted panel.
#[derive(Clone, Copy, Debug, Default, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum PanelKind {
    #[default]
    Glyph,
    LocalApp,
    RuneApp,
    Terminal,
}

/// Runtime visibility state of a mounted panel.
#[derive(Clone, Copy, Debug, Default, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum PanelVisibility {
    #[default]
    Visible,
    HiddenWarm,
    Minimized,
}

/// Optional host placement hint for a mounted panel.
#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum PanelPlacement {
    Popup,
    BesidePill,
    Floating,
    Split,
    RexLayer,
}

/// Trust level claimed for a panel's output.
#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum TrustState {
    CompiledOnly,
    SemanticallyVerified,
    ProvisionalUnderstanding,
    TimedCredit,
    HumanApproved,
}

impl TrustState {
    /// Side-agent `panel_update` tool calls may only set non-privileged trust states;
    /// `semantically_verified` and `human_approved` require privileged promotion outside
    /// agent tool dispatch.
    const fn allowed_for_agent_tool(self) -> bool {
        matches!(self, Self::CompiledOnly | Self::ProvisionalUnderstanding | Self::TimedCredit)
    }
}

/// The view spec: which declared view of the source to draw, and when its data counts as stalled.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub(crate) struct ViewSpec {
    view: ViewId,
    stale_after_ms: u64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    slot: Option<Slot>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    comparison: Option<engine_core::view_state::EpisodeComparison>,
    #[serde(default)]
    kind: PanelKind,
    #[serde(default)]
    visibility: PanelVisibility,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    placement: Option<PanelPlacement>,
    #[serde(default)]
    focus: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    trust_state: Option<TrustState>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    target_path: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    target_sha256: Option<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Args {
    op: Op,
    panel_id: MountId,
    /// Required for mount and revise; ignored by retire, show, and hide.
    #[serde(default)]
    source: Option<SourceId>,
    #[serde(default)]
    view_spec: Option<ViewSpec>,
    #[serde(default)]
    handoff: Option<HandoffAnchor>,
    /// Optional placement hint applied on `show` (or fallback when omitted from `view_spec`).
    #[serde(default)]
    placement: Option<PanelPlacement>,
    /// Optional focus hint applied on `show` (defaults to `false` — non-focus-stealing).
    #[serde(default)]
    focus: Option<bool>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct HandoffAnchor {
    forwarded_message_seq: i64,
    producer_seq: i64,
    record: String,
}

#[derive(Serialize)]
struct HandoffProjection<'a> {
    schema_version: u8,
    review_id: String,
    message_seq: i64,
    forwarded_message_seq: i64,
    producer_seq: i64,
    record: &'a str,
    #[serde(skip_serializing_if = "Option::is_none")]
    evidence_record: Option<String>,
}

#[derive(Deserialize)]
struct HandoffCitation {
    source: String,
    seq: i64,
    record: String,
}

fn comparison_citation(
    payload: &Value, fact_kind: &str, spec: &engine_core::view_state::EpisodeComparison,
    record: &str, citations: &[HandoffCitation],
) -> Option<String> {
    let (kind, path) = spec.rows.split_first()?;
    if kind != fact_kind {
        return None;
    }
    let rows = path.iter().try_fold(payload, |node, field| node.get(field))?.as_array()?;
    let mut matches = rows.iter().filter(|row| row.get(&spec.episode).and_then(Value::as_str) == Some(record));
    let row = matches.next()?;
    if matches.next().is_some() {
        return None;
    }
    if citations.iter().any(|citation| citation.record == record) {
        return Some(record.to_owned());
    }
    spec.references.iter().filter_map(|key| row.get(key)?.as_str()).find(|reference| {
        citations.iter().any(|citation| citation.record == *reference)
            && rows.iter().filter(|row| spec.references.iter().any(|key| {
                row.get(key).and_then(Value::as_str) == Some(*reference)
            })).count() == 1
    }).map(str::to_owned)
}

fn handoff_projection<'a>(
    tx: &Transaction, step: &StepContext<'_>, source: &SourceId, spec: &ViewSpec, anchor: &'a HandoffAnchor,
) -> Result<Option<HandoffProjection<'a>>> {
    if step.actor != "visualizer" || anchor.record.is_empty() || anchor.record.len() > 128
        || anchor.record.chars().any(char::is_control)
        || anchor.forwarded_message_seq <= 0 || anchor.producer_seq <= 0
    {
        return Ok(None);
    }
    let Some(comparison) = &spec.comparison else { return Ok(None) };
    let linked = tx.query_row(
        "SELECT json_extract(r.payload,'$.review_id'), original.seq, h.kind, json_extract(e.payload,'$.payload'),
                json_extract(r.payload,'$.evidence')
         FROM inbox i
         JOIN events f ON f.run=i.run AND f.seq=i.seq AND f.kind='agent.message'
         JOIN events original ON original.run=f.run AND original.kind='agent.message'
            AND original.seq=json_extract(f.payload,'$.forward_message_seq')
         JOIN events r ON r.run=f.run AND r.kind='advisor.review.finished'
            AND r.seq=json_extract(f.payload,'$.review_seq')
            AND original.seq=json_extract(r.payload,'$.message_seq')
         JOIN surface_fact_heads h ON h.run=f.run AND h.source=?5 AND h.seq=?6
         JOIN events e ON e.run=h.run AND e.seq=h.seq AND e.kind='source.fact'
         WHERE i.run=?1 AND i.recipient=?2 AND i.seq=?3 AND i.consumed>i.seq AND i.consumed<?4
            AND json_extract(f.payload,'$.from')='core' AND json_extract(f.payload,'$.to')=i.recipient
            AND json_extract(original.payload,'$.from')='advisor' AND json_extract(original.payload,'$.to')='core'
            AND json_extract(r.payload,'$.schema_version')=1 AND json_extract(r.payload,'$.outcome')='recommend'
            AND e.seq<original.seq AND json_extract(e.payload,'$.source')=h.source
            AND json_extract(e.payload,'$.kind')=h.kind",
        params![step.run, step.actor, anchor.forwarded_message_seq, step.cause, source.as_str(),
                anchor.producer_seq],
        |row| Ok((row.get::<_, String>(0)?, row.get::<_, i64>(1)?, row.get::<_, String>(2)?,
                  row.get::<_, String>(3)?, row.get::<_, String>(4)?)),
    ).optional()?;
    let Some((review_id, message_seq, fact_kind, payload, citations)) = linked else { return Ok(None) };
    let payload: Value = serde_json::from_str(&payload)?;
    let mut citations: Vec<HandoffCitation> = serde_json::from_str(&citations)?;
    citations.retain(|citation| citation.source == source.as_str() && citation.seq == anchor.producer_seq);
    let Some(cited) = comparison_citation(&payload, &fact_kind, comparison, &anchor.record, &citations) else {
        return Ok(None);
    };
    Ok(Some(HandoffProjection {
        schema_version: 1, review_id, message_seq, forwarded_message_seq: anchor.forwarded_message_seq,
        producer_seq: anchor.producer_seq, record: &anchor.record,
        evidence_record: (cited != anchor.record).then_some(cited),
    }))
}


/// Compact summary of one active side-agent panel from `side_panels_v1`.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub(crate) struct MountedPanel {
    pub(crate) panel_id: String,
    pub(crate) source_id: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) view: Option<String>,
}

/// Active mounted side-agent panels for `run` (optionally scoped to one `source`),
/// sorted deterministically by `panel_id` and bounded by [`SIDE_PANELS_LIVE_MAX`].
pub(crate) fn list_mounted(tx: &Transaction, run: &str, source: Option<&str>) -> Result<Vec<MountedPanel>> {
    let limit = i64::try_from(SIDE_PANELS_LIVE_MAX)?;
    let mut statement = tx.prepare(
        "SELECT panel_id, source, json_extract(view_spec, '$.view')
         FROM side_panels_v1
         WHERE run=?1 AND (?2 IS NULL OR source=?2)
         ORDER BY panel_id ASC
         LIMIT ?3",
    )?;
    let rows = statement
        .query_map(params![run, source, limit], |row| {
            Ok(MountedPanel { panel_id: row.get(0)?, source_id: row.get(1)?, view: row.get(2)? })
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    Ok(rows)
}

fn panel_unknown(tx: &Transaction, run: &str) -> Result<PanelRefusal> {
    let mounted_panel_ids = list_mounted(tx, run, None)?.into_iter().map(|panel| panel.panel_id).collect();
    Ok(PanelRefusal::PanelUnknown { mounted_panel_ids })
}

/// A typed refusal the model can act on; never an engine fault.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
#[serde(tag = "code", rename_all = "snake_case")]
pub(crate) enum PanelRefusal {
    /// `mount`/`revise` without both `source` and `view_spec`.
    SpecMissing,
    ComparisonInvalid,
    HandoffProjectionUnverified,
    SideSlotRequired,
    /// `stale_after_ms` is zero.
    StaleWindowZero,
    /// The source is not registered, or does not declare `view`.
    ViewUnknown,
    /// `revise`, `retire`, `show`, or `hide` of a panel that is not mounted.
    PanelUnknown {
        #[serde(skip_serializing_if = "Vec::is_empty")]
        mounted_panel_ids: Vec<String>,
    },
    /// Side-agent tool calls cannot self-promote `trust_state` to `semantically_verified`
    /// or `human_approved`.
    TrustPromotionForbidden { requested: TrustState },
    /// The owner already mounted this source and view. Reuse the existing panel reference.
    AlreadyMounted { panel_id: MountId, source: SourceId, view: ViewId },
    /// This ID belongs to an owner-controlled mount and cannot be changed by the agent.
    OwnerPanelIdInUse { panel_id: MountId, source: SourceId, view: ViewId },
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
    Shown {
        panel_id: String,
        visibility: PanelVisibility,
        #[serde(skip_serializing_if = "Option::is_none")]
        placement: Option<PanelPlacement>,
        focus: bool,
        monitors: Vec<String>,
        fact: i64,
    },
    Hidden {
        panel_id: String,
        visibility: PanelVisibility,
        monitors: Vec<String>,
        fact: i64,
    },
    Refused { refusal: PanelRefusal },
}

struct Mounted {
    owner_role: String,
    source: String,
    view_spec: String,
    stalled_at_seq: Option<i64>,
}

fn mounted(tx: &Transaction, run: &str, panel_id: &str) -> Result<Option<Mounted>> {
    tx.query_row(
        "SELECT owner_role, source, view_spec, stalled_at_seq FROM side_panels_v1 WHERE run=?1 AND panel_id=?2",
        params![run, panel_id],
        |row| Ok(Mounted {
            owner_role: row.get(0)?,
            source: row.get(1)?,
            view_spec: row.get(2)?,
            stalled_at_seq: row.get(3)?,
        }),
    )
    .optional()
    .map_err(Into::into)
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

/// Retire side-agent state whose registered source/view is no longer mounted.
pub(crate) fn retire_detached(
    tx: &Transaction<'_>,
    run: &str,
    mounts: &[engine_core::view_state::Mount],
) -> Result<()> {
    let panels = tx
        .prepare(
            "SELECT panel_id,owner_role,source,json_extract(view_spec, '$.view')
             FROM side_panels_v1 WHERE run=? ORDER BY panel_id",
        )?
        .query_map([run], |row| {
            Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?,
                row.get::<_, String>(2)?, row.get::<_, String>(3)?))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    for (id, owner, source, view) in panels {
        let mounted = mounts.iter().any(|mount| {
            mount.id.as_str() == id && mount.source_id.as_str() == source && mount.view_id.as_str() == view
        });
        if !mounted {
            remove_registration(tx, run, &id, &owner)?;
        }
    }
    Ok(())
}

/// Take down a panel the owner removed: its view, its monitors and their queued wakes.
/// A panel already gone needs nothing.
pub(crate) fn retire_for_owner(tx: &Transaction<'_>, run: &str, panel_id: &str) -> Result<()> {
    let panel = mounted(tx, run, panel_id)?;
    if let Some(panel) = &panel {
        remove_registration(tx, run, panel_id, &panel.owner_role)?;
    }
    let shown = crate::surface::view::load(tx, run)?.layout.mounts.into_iter().find(|mount| mount.id.as_str() == panel_id);
    if let Some(mount) = shown {
        crate::surface::view::project_side_panel(tx, run, Change::Unmount { id: mount.id })?;
    }
    if panel.is_some() {
        append_explicit(
            tx, run, "panel.updated",
            tx.query_row("SELECT max(seq) FROM events WHERE run=?1", [run], |row| row.get(0))?,
            json!({"op":"retired","panel_id":panel_id,"monitors":monitor_ids(panel_id)}),
            FactMetadata {
                actor: ActorRef::Owner, cause: CauseRef::System("automation"),
                subject: SubjectId::Run(run), turn: None, kind_version: 1,
            },
        )?;
    }
    Ok(())
}

fn remove_registration(tx: &Transaction<'_>, run: &str, id: &str, owner: &str) -> Result<()> {
    let [stale, shape] = monitor_ids(id);
    retired::archive(tx, run, id, &[stale.clone(), shape.clone()])?;
    let ended = ended_wake_key(id);
    for monitor in [&stale, &shape] {
        // A monitor may already have been removed or claimed by a different role.
        let removed = store::retire_for_panel(tx, run, owner, monitor, id)?;
        match removed {
            Ok(()) | Err(MonitorRefusal::NotFound | MonitorRefusal::NotOwner) => {}
            Err(refusal) => anyhow::bail!("panel_monitor_retire_failed panel={id} monitor={monitor}: {refusal:?}"),
        }
    }
    tx.execute("DELETE FROM side_panels_v1 WHERE run=? AND panel_id=?", params![run, id])?;
    tx.execute("DELETE FROM wakes WHERE run=? AND role=? AND key=?", params![run, owner, ended])?;

    // A panel may have fired just before retirement while its provider was paused.
    let pending = tx
        .prepare(
            "SELECT q.id FROM input_queue q JOIN events e ON e.run=q.run AND e.seq=q.message_seq
             WHERE q.run=?1 AND q.target=?2 AND q.status=?3 AND e.kind='wake.fired'
               AND json_extract(e.payload, '$.key') IN (?4,?5,?6) ORDER BY q.message_seq",
        )?
        .query_map(
            params![run, owner, engine_core::lifecycle::Input::Queued.phase(),
                format!("monitor:{stale}"), format!("monitor:{shape}"), ended],
            |row| row.get::<_, String>(0),
        )?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    for input in pending {
        crate::input_queue::settle_engine(tx, run, &input)?;
    }
    Ok(())
}

fn monitor_specs(panel_id: &str, source: &SourceId, spec: &ViewSpec) -> [Option<MonitorSpec>; MONITORS_PER_PANEL] {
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
        // The completed evaluation board is a snapshot. It has no heartbeat to miss.
        (source.as_str() != crate::surface::native::WORKSPACE_SCORE_SOURCE).then(|| {
            watch(Condition::Stale { after_ms: spec.stale_after_ms }, Badge::Panel { id: panel_id.to_owned() }, spec.stale_after_ms)
        }),
        Some(watch(Condition::ShapeChanged {}, Badge::None, 0)),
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

fn active_monitors(tx: &Transaction, run: &str, ids: &[String; MONITORS_PER_PANEL]) -> Result<Vec<String>> {
    let mut monitors = Vec::with_capacity(ids.len());
    for id in ids {
        if store::load(tx, run, id)?.is_some() {
            monitors.push(id.clone());
        }
    }
    Ok(monitors)
}

fn owner_mount_refusal(args: &Args, mounts: &[Mount]) -> Option<PanelRefusal> {
    let binding = if matches!(args.op, Op::Mount | Op::Revise) {
        args.source.as_ref().zip(args.view_spec.as_ref().map(|spec| &spec.view))
    } else {
        None
    };
    let mut owner_mounts = mounts.iter().filter(|mount| mount.mounted_by.is_none());
    let same_id = owner_mounts.clone().find(|mount| mount.id == args.panel_id);
    let binding_matches = |mount: &Mount| binding == Some((&mount.source_id, &mount.view_id));
    let owner = same_id.or_else(|| owner_mounts.find(|mount| binding_matches(mount)))?;
    let (panel_id, source, view) = (owner.id.clone(), owner.source_id.clone(), owner.view_id.clone());
    Some(if binding_matches(owner) {
        PanelRefusal::AlreadyMounted { panel_id, source, view }
    } else {
        PanelRefusal::OwnerPanelIdInUse { panel_id, source, view }
    })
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
    if let Some(requested) = args.view_spec.as_ref().and_then(|spec| spec.trust_state)
        && !requested.allowed_for_agent_tool()
    {
        return refuse(PanelRefusal::TrustPromotionForbidden { requested });
    }
    let layout = crate::surface::view::load(tx, step.run)?.layout;
    if let Some(refusal) = owner_mount_refusal(&args, &layout.mounts) {
        return refuse(refusal);
    }
    let ids = monitor_ids(panel_id);
    if args.op == Op::Retire {
        if args.handoff.is_some() { return refuse(PanelRefusal::HandoffProjectionUnverified); }
        let Some(panel) = existing else { return refuse(panel_unknown(tx, step.run)?) };
        remove_registration(tx, step.run, panel_id, &panel.owner_role)?;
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
    if args.op == Op::Hide {
        if args.handoff.is_some() { return refuse(PanelRefusal::HandoffProjectionUnverified); }
        let Some(panel) = existing else { return refuse(panel_unknown(tx, step.run)?) };
        let mut spec: ViewSpec = serde_json::from_str(&panel.view_spec)?;
        spec.visibility = PanelVisibility::HiddenWarm;
        spec.focus = false;
        let view_spec = serde_json::to_string(&spec)?;
        tx.execute(
            "UPDATE side_panels_v1 SET view_spec=?3 WHERE run=?1 AND panel_id=?2",
            params![step.run, panel_id, view_spec],
        )?;
        let monitors = active_monitors(tx, step.run, &ids)?;
        let stalled = panel.stalled_at_seq.is_some();
        let payload = json!({
            "op": "hidden",
            "panel_id": panel_id,
            "source": panel.source,
            "view_spec": spec,
            "visibility": spec.visibility,
            "focus": spec.focus,
            "monitors": monitors,
            "stalled": stalled,
            "call": key,
        });
        let fact = append_explicit(tx, step.run, "panel.updated", step.cause, payload, metadata(step))?;
        return Ok(PanelOutput::Hidden {
            panel_id: panel_id.to_owned(),
            visibility: spec.visibility,
            monitors,
            fact,
        });
    }
    if args.op == Op::Show {
        if args.handoff.is_some() { return refuse(PanelRefusal::HandoffProjectionUnverified); }
        let Some(panel) = existing else { return refuse(panel_unknown(tx, step.run)?) };
        let mut spec: ViewSpec = serde_json::from_str(&panel.view_spec)?;
        spec.visibility = PanelVisibility::Visible;
        spec.focus = args.focus.unwrap_or(false);
        if let Some(placement) = args.placement {
            spec.placement = Some(placement);
        }
        let view_spec = serde_json::to_string(&spec)?;
        tx.execute(
            "UPDATE side_panels_v1 SET view_spec=?3 WHERE run=?1 AND panel_id=?2",
            params![step.run, panel_id, view_spec],
        )?;
        let monitors = active_monitors(tx, step.run, &ids)?;
        let stalled = panel.stalled_at_seq.is_some();
        let mut payload = json!({
            "op": "shown",
            "panel_id": panel_id,
            "source": panel.source,
            "view_spec": spec,
            "visibility": spec.visibility,
            "focus": spec.focus,
            "monitors": monitors,
            "stalled": stalled,
            "call": key,
        });
        if let Some(placement) = spec.placement {
            payload["placement"] = serde_json::to_value(placement)?;
        }
        let fact = append_explicit(tx, step.run, "panel.updated", step.cause, payload, metadata(step))?;
        return Ok(PanelOutput::Shown {
            panel_id: panel_id.to_owned(),
            visibility: spec.visibility,
            placement: spec.placement,
            focus: spec.focus,
            monitors,
            fact,
        });
    }
    let (Some(source), Some(mut spec)) = (args.source, args.view_spec) else { return refuse(PanelRefusal::SpecMissing) };
    if spec.placement.is_none() {
        spec.placement = args.placement;
    }
    if !spec.focus && let Some(focus) = args.focus {
        spec.focus = focus;
    }
    if spec.stale_after_ms == 0 {
        return refuse(PanelRefusal::StaleWindowZero);
    }
    if !view_declared(tx, step.run, &source, &spec.view)? {
        return refuse(PanelRefusal::ViewUnknown);
    }
    if spec.comparison.as_ref().is_some_and(|spec| !spec.valid()) {
        return refuse(PanelRefusal::ComparisonInvalid);
    }
    let handoff = match &args.handoff {
        Some(anchor) => {
            let Some(projection) = handoff_projection(tx, step, &source, &spec, anchor)? else {
                return refuse(PanelRefusal::HandoffProjectionUnverified);
            };
            Some(projection)
        }
        None => None,
    };
    let slot = match spec.slot {
        Some(slot @ (Slot::RightTop | Slot::RightBottom)) => slot,
        Some(_) => return refuse(PanelRefusal::SideSlotRequired),
        None if existing.is_some() => layout.mounts.iter()
            .find(|mount| mount.id == args.panel_id).map_or(Slot::RightTop, |mount| mount.slot),
        None => Slot::RightTop,
    };
    let specs = monitor_specs(panel_id, &source, &spec);
    let monitors: Vec<String> = ids.iter().zip(&specs)
        .filter_map(|(id, spec)| spec.as_ref().map(|_| id.clone()))
        .collect();
    let view_spec = serde_json::to_string(&spec)?;
    // The role that owns the panel; a revise by a managing role keeps the original owner.
    let mounted_by = existing.as_ref().map_or_else(|| step.actor.to_owned(), |panel| panel.owner_role.clone());
    let op = match existing {
        // Mounting an already-mounted id is a revise; `revise` of an unknown id is refused.
        Some(panel) => {
            // Check both monitors before writing either; a refused revision leaves the panel intact.
            for (id, proposed) in ids.iter().zip(&specs) {
                if let Some(current) = store::load(tx, step.run, id)?
                    && !proposed.as_ref().is_some_and(|spec| current.monitor.spec.semantically_eq(spec))
                    && store::spec_write_claimed(tx, step.run, id)?
                {
                    return refuse(PanelRefusal::Monitor { refusal: MonitorRefusal::ControlBound });
                }
            }
            for (id, spec) in ids.iter().zip(&specs) {
                let Some(spec) = spec else {
                    if let Err(refusal) = store::delete(tx, step.run, &panel.owner_role, false, id)?
                        && refusal != MonitorRefusal::NotFound
                    {
                        return refuse(PanelRefusal::Monitor { refusal });
                    }
                    continue;
                };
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
                "UPDATE side_panels_v1 SET source=?3,view_spec=?4,
                    stalled_at_seq=CASE
                        WHEN source=?3
                         AND COALESCE(json_extract(view_spec,'$.target_sha256'),'') = COALESCE(json_extract(?4,'$.target_sha256'),'')
                        THEN stalled_at_seq
                    END
                 WHERE run=?1 AND panel_id=?2",
                params![step.run, panel_id, source.as_str(), view_spec],
            )?;
            "revised"
        }
        None if args.op == Op::Revise => return refuse(panel_unknown(tx, step.run)?),
        None => {
            if live_panels(tx, step.run)? >= SIDE_PANELS_LIVE_MAX {
                return refuse(PanelRefusal::PanelLimit { max: SIDE_PANELS_LIVE_MAX });
            }
            if live_monitors(tx, step.run, step.actor)? + monitors.len() > MONITORS_LIVE_PER_AGENT_MAX {
                return refuse(PanelRefusal::MonitorLimit { max: MONITORS_LIVE_PER_AGENT_MAX });
            }
            for id in &monitors {
                if store::load(tx, step.run, id)?.is_some() {
                    return refuse(PanelRefusal::Monitor { refusal: MonitorRefusal::AlreadyExists });
                }
            }
            for (id, spec) in ids.iter().zip(specs) {
                let Some(spec) = spec else { continue };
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
            "mounted"
        }
    };
    let owner = mounted(tx, step.run, panel_id)?.map_or_else(|| step.actor.to_owned(), |panel| panel.owner_role);
    arm_ended(tx, step.run, &owner, panel_id, &source)?; // lane:roles
    let mount = Mount {
        id: args.panel_id.clone(),
        view_id: spec.view.clone(),
        source_id: source.clone(),
        slot,
        density: Density::Standard,
        full_rows: None,
        review_criterion: None,
        review_checks: None,
        emits: None,
        consumes: None,
        mounted_by: Some(mounted_by),
        comparison: spec.comparison.clone(),
    };
    crate::surface::view::project_side_panel(tx, step.run, Change::Mount { mount })?;
    let stalled: bool = tx.query_row(
        "SELECT stalled_at_seq IS NOT NULL FROM side_panels_v1 WHERE run=?1 AND panel_id=?2",
        params![step.run, panel_id],
        |row| row.get(0),
    )?;
    let mut payload = json!({"op":op,"panel_id":panel_id,"source":source.as_str(),"view_spec":spec,"monitors":monitors,"stalled":stalled,"call":key});
    if let Some(projection) = handoff {
        // This proves the row is selectable in the committed source projection. The
        // independent terminal observer still verifies the record actually opened.
        payload["handoff_projection"] = serde_json::to_value(projection)?;
    }
    let fact = append_explicit(tx, step.run, "panel.updated", step.cause, payload, metadata(step))?;
    let panel_id = panel_id.to_owned();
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
            Some((source, _)) if source == crate::surface::native::WORKSPACE_SCORE_SOURCE => {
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
        if source == crate::surface::native::WORKSPACE_SCORE_SOURCE || progress(tx, run, &source)? != stalled_at {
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

/// Invalidate any mounted panel in `run` bound to `target_path` whose recorded `target_sha256`
/// differs from `new_sha256`. Affected panels are marked stalled in `side_panels_v1` and emit a
/// `panel.stale` fact; panels with a matching digest or bound to other paths are left untouched.
/// Returns the sorted IDs of invalidated panels.
#[allow(dead_code)]
pub(crate) fn invalidate_panels_for_target(
    tx: &Transaction<'_>,
    run: &str,
    target_path: &str,
    new_sha256: &str,
) -> Result<Vec<String>> {
    let rows: Vec<(String, String, Option<String>)> = {
        let mut statement = tx.prepare(
            "SELECT panel_id, source, json_extract(view_spec, '$.target_sha256')
             FROM side_panels_v1
             WHERE run=?1 AND json_extract(view_spec, '$.target_path')=?2
             ORDER BY panel_id ASC",
        )?;
        statement
            .query_map(params![run, target_path], |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)))?
            .collect::<rusqlite::Result<_>>()?
    };
    let mut invalidated = Vec::new();
    for (panel_id, source, bound_sha256) in rows {
        let Some(bound_sha256) = bound_sha256 else { continue };
        if bound_sha256 == new_sha256 {
            continue;
        }
        let seq = progress(tx, run, &source)?;
        tx.execute(
            "UPDATE side_panels_v1 SET stalled_at_seq=?3 WHERE run=?1 AND panel_id=?2",
            params![run, panel_id, seq],
        )?;
        engine_fact(
            tx,
            run,
            "panel.stale",
            json!({
                "panel_id": panel_id,
                "source": source,
                "badge": "target_invalidated",
                "reason": "target_sha256_changed",
                "target_path": target_path,
                "previous_sha256": bound_sha256,
                "new_sha256": new_sha256,
            }),
            &panel_id,
        )?;
        invalidated.push(panel_id);
    }
    Ok(invalidated)
}

pub(crate) const UPDATE: LaneTool = LaneTool {
    name: "panel_update",
    description: "Mount, revise, show, hide or retire a side-agent panel. A panel shows one declared view of a registered source; choose a view ID from its registration and a positive stale_after_ms for your monitor (for example 30000). For an episode comparison, mount the producer that measures the requested priority. Its rows, identity, numeric fields and receipt references all come from that producer. Give the comparison a title that describes those fields across runs. Place the priority comparison in right.top. A supporting source can go in a separate right.bottom panel. Mount creates the panel's stale and shape_changed monitors (you own them); hide marks it hidden_warm while keeping monitors alive; show makes it visible again without stealing focus by default; retire deletes it and its monitors. Mounting an existing side-agent panel ID revises it. If the owner already mounted this source and view, already_mounted returns their panel reference. Reuse it without attempting another mount.",
    parameters: SCHEMA_JSON,
    handler,
};

const SCHEMA_JSON: &str = r#"{"type":"object","properties":{
"op":{"enum":["mount","revise","retire","show","hide"]},
"panel_id":{"type":"string","minLength":1,"maxLength":96},
"source":{"type":"string","minLength":1,"maxLength":96},
"placement":{"description":"Optional placement hint for show or mount.","enum":["popup","beside_pill","floating","split","rex_layer"]},
"focus":{"type":"boolean","description":"Optional focus hint for show (defaults to false so panels do not steal focus)."},
"handoff":{"type":"object","properties":{
 "forwarded_message_seq":{"type":"integer","minimum":1,"description":"Copy handoff.forwarded_message_seq from the delivered Core message."},
 "producer_seq":{"type":"integer","minimum":1,"description":"The producer fact sequence cited in the delivered evidence."},
 "record":{"type":"string","minLength":1,"maxLength":128,"description":"The selected row's exact value under view_spec.comparison.episode."}
},"required":["forwarded_message_seq","producer_seq","record"],"additionalProperties":false},
"view_spec":{"type":"object","properties":{
 "view":{"type":"string","minLength":1,"maxLength":96},
 "stale_after_ms":{"type":"integer","minimum":1},
 "slot":{"description":"Primary comparison or supporting side panel. Omit to retain the current placement on revision.","enum":["right.top","right.bottom"]},
 "kind":{"description":"Surface kind backed by the panel (defaults to glyph).","enum":["glyph","local_app","rune_app","terminal"]},
 "visibility":{"description":"Visibility state of the panel (defaults to visible).","enum":["visible","hidden_warm","minimized"]},
 "placement":{"description":"Optional host placement hint.","enum":["popup","beside_pill","floating","split","rex_layer"]},
 "focus":{"type":"boolean","description":"Whether the panel requests focus (defaults to false)."},
 "trust_state":{"description":"Optional trust state; agent tools may set compiled_only, provisional_understanding, or timed_credit (semantically_verified and human_approved are refused).","enum":["compiled_only","semantically_verified","provisional_understanding","timed_credit","human_approved"]},
 "target_path":{"type":"string","minLength":1,"maxLength":512,"description":"Optional target file path bound to this panel."},
 "target_sha256":{"type":"string","minLength":1,"maxLength":128,"description":"Optional exact SHA-256 digest of target_path bound to this panel."},
 "comparison":{"type":"object","properties":{
   "title":{"type":"string","minLength":1,"maxLength":96},
   "rows":{"description":"Exact path to the episode array from glyph_summarize.episode_tables[].rows","type":"array","minItems":1,"maxItems":4,"items":{"type":"string","maxLength":64}},
   "subject":{"description":"Optional producer field naming the subject shown first in each row. Subject names can repeat. Use the declared subject field when the producer supplies one.","type":"string","minLength":1,"maxLength":64},
   "episode":{"description":"Unique producer field identifying each observation for inspection and reconnect. For repeated observations of one subject, use the unique record ID here and the human-facing name in subject.","type":"string","minLength":1,"maxLength":64},
   "fields":{"description":"Numeric column names within one episode row","type":"array","minItems":1,"maxItems":3,"uniqueItems":true,"items":{"type":"string","maxLength":64}},
   "references":{"description":"Fields holding evidence for the selected entity, such as an artifact path, trace ID or capture receipt. Opening the row reveals these references.","type":"array","maxItems":3,"items":{"type":"string","maxLength":64}},
   "order_by":{"description":"Rank episodes by one displayed measurement when the question asks for a maximum or minimum. Unmeasured episodes follow measured ones.","type":"object","properties":{"field":{"type":"string","maxLength":64},"direction":{"enum":["ascending","descending"]}},"required":["field","direction"],"additionalProperties":false},
   "paired":{"description":"Compare baseline and candidate values on the same source row. A loss is candidate minus baseline strictly below negative max_drop.","type":"object","properties":{
    "baseline":{"description":"Original measurement field named in fields.","type":"string","minLength":1,"maxLength":64},
    "candidate":{"description":"Distinct follow-up measurement field named in fields.","type":"string","minLength":1,"maxLength":64},
    "max_drop":{"description":"Maximum acceptable drop in the original unit, grounded in the research question or evidence.","type":"number","minimum":0},
    "unit":{"description":"Optional original unit label. Omit when the source does not name a unit.","type":"string","minLength":1,"maxLength":32}
   },"required":["baseline","candidate","max_drop"],"additionalProperties":false}
 },"required":["title","rows","episode","fields"],"additionalProperties":false}
},"required":["view","stale_after_ms"],"additionalProperties":false}
},"required":["op","panel_id"],"additionalProperties":false}"#;

#[cfg(test)]
#[path = "panel_tests.rs"]
mod tests;
