use crate::provider_approval::ApprovalPhase;
use crate::set_aside::{self, Row, RowKind};
use crate::{
    domain_refusal::DomainRefusalCode as Code,
    fault::{CheckValue, Refusal},
};
use anyhow::{Context, Result, ensure};
use engine_core::lifecycle::EffectPhase;
use engine_core::view_state::{
    CursorName, Focus, Grant, ItemId, Layout, Manage, Mount, MountId, Pin, Refusal as CoreRefusal,
    RunId, ViewDecision, ViewState,
};
use rusqlite::{Connection, OptionalExtension, Transaction, TransactionBehavior, params};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

pub(in crate::surface) const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS run_view_state(
    run TEXT PRIMARY KEY,
    revision INTEGER NOT NULL CHECK(revision>0),
    layout TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS run_view_undo(
    run TEXT NOT NULL REFERENCES run_view_state(run),
    revision INTEGER NOT NULL CHECK(revision>=0),
    layout TEXT NOT NULL,
    tier INTEGER NOT NULL CHECK(tier BETWEEN 1 AND 4),
    PRIMARY KEY(run,revision)
);";
const UNDO_LIMIT: i64 = 16;
const OBSERVED_GLYPH_METRICS: usize = 8;

pub(crate) fn load(db: &Connection, run: &str) -> Result<ViewState> {
    let stored: Option<(i64, String)> = db
        .query_row(
            "SELECT revision,layout FROM run_view_state WHERE run=?",
            [run],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?;
    match stored {
        // A layout written by a newer build (or damaged) is a typed refusal,
        // never a decode error surfaced as an internal fault.
        Some((revision, body)) => Ok(ViewState {
            revision,
            layout: serde_json::from_str(&body)
                .map_err(|_| Code::ViewLayoutUnreadable.required(Some(run), "stored_layout_decodes"))?,
        }),
        None => Ok(ViewState::default()),
    }
}

pub(crate) fn require_rex_view(
    db: &Connection,
    run: &str,
    source: &engine_core::view_state::SourceId,
    view: &engine_core::view_state::ViewId,
) -> Result<()> {
    let registered: bool = db.query_row(
        "SELECT EXISTS(SELECT 1 FROM surface_sources WHERE run=? AND source=?)",
        rusqlite::params![run, source.as_str()],
        |row| row.get(0),
    )?;
    ensure!(
        registered,
        Code::UnknownSource.required(Some(run), "source_registered")
    );
    let layout = load(db, run)?.layout;
    let mounted = layout
        .mounts
        .iter()
        .any(|entry| entry.source_id == *source && entry.view_id == *view);
    let pinned = layout
        .pins
        .iter()
        .any(|pin| pin.run.as_str() == run && pin.source_id == *source && pin.view_id == *view);
    ensure!(
        mounted || pinned || super::delegation::has_committed_pin(db, run, source, view)?,
        Code::RexViewUnbound.required(Some(run), "source_view_mounted_or_pinned")
    );
    Ok(())
}

#[derive(Debug, Serialize)]
pub(super) struct SourceView {
    revision: i64,
    mounts: Vec<Mount>,
    cursors: BTreeMap<CursorName, ItemId>,
    pins: Vec<Pin>,
}

#[derive(Debug, Serialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
enum EffectiveFocus {
    Composer,
    Mount { mount: MountId },
    Approval,
}

#[derive(Debug, Serialize)]
pub(crate) struct ProjectedView {
    revision: i64,
    layout: Layout,
    composer_visible: bool,
    approvals_visible: bool,
    effective_focus: EffectiveFocus,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    stalled_panels: Vec<String>,
}

#[derive(Debug, Serialize)]
#[serde(untagged)]
pub(crate) enum ViewReply {
    State(ProjectedView),
    Preview {
        expected_revision: i64,
        preview: ProjectedView,
    },
}

pub(super) fn source_view(
    db: &Connection,
    run: &str,
    source: &engine_core::view_state::SourceId,
    view: &engine_core::view_state::ViewId,
) -> Result<SourceView> {
    let state = load(db, run)?;
    let mounts: Vec<_> = state
        .layout
        .mounts
        .into_iter()
        .filter(|mount| mount.source_id == *source && mount.view_id == *view)
        .collect();
    let cursors: std::collections::BTreeMap<_, _> = mounts
        .iter()
        .flat_map(|mount| [mount.emits.as_ref(), mount.consumes.as_ref()])
        .flatten()
        .filter_map(|binding| state.layout.cursors.get_key_value(&binding.channel))
        .map(|(channel, item)| (channel.clone(), item.clone()))
        .collect();
    let pins: Vec<_> = state
        .layout
        .pins
        .into_iter()
        .filter(|pin| pin.run.as_str() == run && pin.source_id == *source && pin.view_id == *view)
        .collect();
    Ok(SourceView {
        revision: state.revision,
        mounts,
        cursors,
        pins,
    })
}

fn pending_approval(db: &Connection, run: Option<&str>) -> Result<bool> {
    Ok(db.query_row(
        "SELECT EXISTS(SELECT 1 FROM provider_approvals WHERE (?1 IS NULL OR run=?1) AND phase=?2)
         OR EXISTS(SELECT 1 FROM effects WHERE (?1 IS NULL OR run=?1) AND phase=?3)",
        params![
            run,
            ApprovalPhase::Pending.as_str(),
            EffectPhase::Proposed.as_str()
        ],
        |row| row.get(0),
    )?)
}

fn project(db: &Connection, run: &str, state: ViewState, approval: bool) -> Result<ProjectedView> {
    let effective_focus = match (&state.layout.focus, approval) {
        (_, true) => EffectiveFocus::Approval,
        (Focus::Composer, false) => EffectiveFocus::Composer,
        (Focus::Mount { mount }, false) => EffectiveFocus::Mount {
            mount: mount.clone(),
        },
    };
    let mut stalled_panels = Vec::new();
    if !state.layout.mounts.is_empty() {
        let mut query = db.prepare_cached(
            "SELECT panel_id,source FROM side_panels_v1 WHERE run=? AND stalled_at_seq IS NOT NULL ORDER BY panel_id",
        )?;
        let rows = query.query_map([run], |row| {
            Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?))
        })?;
        for row in rows {
            let (id, source) = row?;
            if state.layout.mounts.iter().any(|mount| {
                mount.id.as_str() == id && mount.source_id.as_str() == source
            }) {
                stalled_panels.push(id);
            }
        }
    }
    Ok(ProjectedView {
        revision: state.revision,
        layout: state.layout,
        composer_visible: true,
        approvals_visible: true,
        effective_focus,
        stalled_panels,
    })
}

pub(crate) fn snapshot(db: &Connection, run: &str) -> Result<ProjectedView> {
    project(db, run, load(db, run)?, pending_approval(db, Some(run))?)
}

#[derive(Debug, Serialize)]
pub(super) struct ObservedGlyphStatus {
    panel: Option<String>,
    source: String,
    fact_seq: i64,
    stalled: bool,
    state: GlyphStatusState,
}

#[derive(Debug, Deserialize, Serialize)]
struct GlyphStatusState {
    status: Option<String>,
    #[serde(skip_deserializing, skip_serializing_if = "Option::is_none")]
    last_reported_status: Option<String>,
    ended: Option<i64>,
    planned: Option<i64>,
    #[serde(default)]
    metrics: Vec<GlyphStatusMetric>,
}

#[derive(Debug, Deserialize, Serialize)]
struct GlyphStatusMetric {
    name: String,
    value: Option<f64>,
}

/// Retained scores shown by mounted Glyph views and their workspace summary. No source polling.
pub(super) fn observed_glyph_status(db: &Connection, run: &str) -> Result<Vec<ObservedGlyphStatus>> {
    let view = snapshot(db, run)?;
    let from_source = |source: &str, panel: Option<String>, stalled: bool| -> Result<Option<ObservedGlyphStatus>> {
        let row: Option<(i64, String)> = db.query_row(
            "SELECT h.seq,json_extract(e.payload,'$.payload') FROM surface_fact_heads h
             JOIN events e ON e.run=h.run AND e.seq=h.seq
             JOIN surface_sources s ON s.run=h.run AND s.source=h.source
             WHERE h.run=? AND h.source=? AND h.kind='state'
               AND json_extract(s.registration,'$.plugin')='glyph'",
            params![run, source],
            |row| Ok((row.get(0)?, row.get(1)?)),
        ).optional()?;
        let Some((fact_seq, body)) = row else { return Ok(None); };
        let mut state: GlyphStatusState = serde_json::from_str(&body)?;
        state.metrics.truncate(OBSERVED_GLYPH_METRICS);
        if stalled {
            state.last_reported_status = state.status.take();
        }
        Ok(Some(ObservedGlyphStatus { panel, source: source.to_owned(), fact_seq, stalled, state }))
    };
    let mut statuses = Vec::new();
    let mut glyph_mounts = view.layout.mounts.iter().filter(|mount| mount.view_id.as_str() == "glyph-status").peekable();
    let has_glyph_mount = glyph_mounts.peek().is_some();
    for mount in glyph_mounts {
        let panel = mount.id.as_str().to_owned();
        let stalled = view.stalled_panels.contains(&panel);
        statuses.extend(from_source(mount.source_id.as_str(), Some(panel), stalled)?);
    }
    let workspace = super::native::WORKSPACE_SCORE_SOURCE;
    if has_glyph_mount && !statuses.iter().any(|status| status.source == workspace) {
        statuses.extend(from_source(workspace, None, false)?);
    }
    Ok(statuses)
}

pub(crate) fn observe(
    db: &Connection,
    run: &str,
    operation: &Manage,
    grant: Grant,
) -> Result<ViewReply> {
    ensure!(operation.is_read(), "unexpected_view_read");
    let run_id = RunId::try_from(run.to_owned()).map_err(anyhow::Error::msg)?;
    let current = load(db, run)?;
    let approval = pending_approval(db, Some(run))?;
    let decision = current
        .prepare(operation, grant, &run_id, approval, None)
        .map_err(|error| refusal(run, error))?;
    match decision {
        ViewDecision::Observe(snapshot) => Ok(ViewReply::State(project(db, run, snapshot, approval)?)),
        ViewDecision::Preview(candidate) => {
            check_layout_links(db, run, &current.layout, &candidate.layout)?;
            Ok(ViewReply::Preview {
                expected_revision: current.revision,
                preview: project(db, run, candidate, approval)?,
            })
        }
        ViewDecision::Mutation(_) => anyhow::bail!("view_read_returned_mutation"),
    }
}

pub(crate) fn manage(db: &mut Connection, run: &str, operation: &Manage) -> Result<ViewReply> {
    ensure!(!operation.is_read(), "unexpected_view_write");
    let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let reply = ui_manage_in_tx(&tx, run, operation)?;
    tx.commit()?;
    Ok(reply)
}

/// Repair orphaned panel automation from journals written before owner unmount retired it.
pub(crate) fn recover_detached_panels(db: &mut Connection) -> Result<()> {
    let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let runs = tx
        .prepare("SELECT DISTINCT run FROM side_panels_v1 ORDER BY run")?
        .query_map([], |row| row.get::<_, String>(0))?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    for run in runs {
        let retire = || crate::agent_tools::panel::retire_detached(&tx, &run, &load(&tx, &run)?.layout.mounts);
        set_aside::guard(&tx, Row::new(RowKind::DetachedPanels, &run, &run), set_aside::now_ms(), retire)?;
    }
    Ok(tx.commit()?)
}

/// Project a side-agent panel (`panel_update`, SYN-6284) into the Glyph layout, in the caller's
/// transaction: the view shows it, so a pin binds it like any mount. `Mount` of a mounted id
/// replaces it (revise). An unmount is a no-op when the layout already lacks the id.
pub(crate) fn project_side_panel(tx: &Transaction, run: &str, mut change: engine_core::view_state::Change) -> Result<()> {
    let current = load(tx, run)?;
    // The owner attaches the research standard to a specific source and view.
    if let engine_core::view_state::Change::Mount { mount } = &mut change
        && let Some(previous) = current.layout.mounts.iter().find(|prior|
            prior.id == mount.id && prior.source_id == mount.source_id && prior.view_id == mount.view_id)
    {
        mount.review_criterion.clone_from(&previous.review_criterion);
        mount.review_checks.clone_from(&previous.review_checks);
    }
    if let engine_core::view_state::Change::Unmount { id } = &change
        && !current.layout.mounts.iter().any(|mount| &mount.id == id)
    {
        return Ok(());
    }
    let operation = Manage::Apply { expected_revision: current.revision, changes: vec![change] };
    ui_manage_in_tx(tx, run, &operation)?;
    Ok(())
}

/// Materialize an owner-configured review. An unavailable target leaves the producer event intact.
pub(crate) fn review_mount(
    tx: &Transaction, run: &str, mount: &engine_core::view_state::Mount,
) -> Result<Option<&'static str>> {
    let declared: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM surface_sources, json_each(registration, '$.views')
         WHERE run=?1 AND source=?2 AND value=?3)",
        params![run, mount.source_id.as_str(), mount.view_id.as_str()], |row| row.get(0),
    )?;
    if !declared {
        return Ok(Some("review_source_unavailable"));
    }
    let state = load(tx, run)?;
    if let Some(existing) = state.layout.mounts.iter().find(|item| item.id == mount.id) {
        return Ok((existing != mount).then_some("review_mount_conflict"));
    }
    tx.execute("SAVEPOINT workflow_mount", [])?;
    let result = project_side_panel(tx, run, engine_core::view_state::Change::Mount { mount: mount.clone() });
    if let Err(error) = result {
        tx.execute("ROLLBACK TO workflow_mount", [])?;
        tx.execute("RELEASE workflow_mount", [])?;
        if error.downcast_ref::<Refusal>().is_some() {
            return Ok(Some("review_layout_refused"));
        }
        return Err(error);
    }
    tx.execute("RELEASE workflow_mount", [])?;
    Ok(None)
}

/// Owner view management inside the caller's transaction.
pub(super) fn ui_manage_in_tx(
    tx: &Transaction,
    run: &str,
    operation: &Manage,
) -> Result<ViewReply> {
    let grant = Grant::Owner;
    if operation.is_read() {
        return observe(tx, run, operation, grant);
    }
    let run_id = RunId::try_from(run.to_owned()).map_err(anyhow::Error::msg)?;
    let current = load(tx, run)?;
    let approval = pending_approval(tx, Some(run))?;
    let previous: Option<(i64, String, i64)> = if operation.is_undo() {
        tx.query_row(
            "SELECT revision,layout,tier FROM run_view_undo WHERE run=? ORDER BY revision DESC LIMIT 1",
            [run],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
        ).optional()?
    } else {
        None
    };
    let undo: Option<Layout> = previous
        .as_ref()
        .map(|(_, body, _)| serde_json::from_str(body))
        .transpose()?;
    let decision = current
        .prepare(operation, grant, &run_id, approval, undo.as_ref())
        .map_err(|error| refusal(run, error))?;
    let ViewDecision::Mutation(mutation) = decision else {
        anyhow::bail!("view_write_requires_mutation");
    };
    check_layout_links(tx, run, &current.layout, &mutation.candidate().layout)?;
    if let Some((_, _, tier)) = previous {
        let required = match tier {
            1 => Grant::Arrange,
            2 => Grant::Author,
            3 => Grant::HotSwap,
            4 => Grant::Owner,
            _ => anyhow::bail!("invalid_view_undo_tier"),
        };
        ensure!(
            grant >= required,
            refusal(
                run,
                CoreRefusal::Grant {
                    required,
                    actual: grant
                }
            )
        );
    }
    let candidate = mutation.commit().map_err(|error| refusal(run, error))?;
    let body = serde_json::to_string(&candidate.layout)?;
    if current.revision == 0 {
        let inserted = tx.execute(
            "INSERT INTO run_view_state(run,revision,layout) VALUES(?,?,?)",
            params![run, candidate.revision, body],
        )?;
        ensure!(
            inserted == 1,
            Code::ViewRevisionConflict.required(Some(run), "view_state_insert_once")
        );
    } else {
        let updated = tx.execute(
            "UPDATE run_view_state SET revision=?,layout=? WHERE run=? AND revision=?",
            params![candidate.revision, body, run, current.revision],
        )?;
        ensure!(
            updated == 1,
            Code::ViewRevisionConflict.required(Some(run), "view_state_revision_cas")
        );
    }
    if let Some((revision, _, _)) = previous {
        tx.execute(
            "DELETE FROM run_view_undo WHERE run=? AND revision=?",
            params![run, revision],
        )?;
    } else {
        let tier = match operation.grant() {
            Grant::Arrange => 1,
            Grant::Author => 2,
            Grant::HotSwap => 3,
            Grant::Owner => 4,
            Grant::Observe => anyhow::bail!("unexpected_observe_view_write"),
        };
        tx.execute(
            "INSERT INTO run_view_undo(run,revision,layout,tier) VALUES(?,?,?,?)",
            params![
                run,
                current.revision,
                serde_json::to_string(&current.layout)?,
                tier
            ],
        )?;
        tx.execute(
            "DELETE FROM run_view_undo WHERE run=?1 AND revision IN
             (SELECT revision FROM run_view_undo WHERE run=?1 ORDER BY revision DESC LIMIT -1 OFFSET ?2)",
            params![run, UNDO_LIMIT],
        )?;
    }
    let detached = current.layout.mounts.iter().any(|old| {
        !candidate.layout.mounts.iter().any(|mount| {
            mount.id == old.id && mount.source_id == old.source_id && mount.view_id == old.view_id
        })
    });
    if detached {
        // A closed panel's monitors end with a fact each; its registration is kept for undo.
        crate::agent_tools::panel::retire_detached(tx, run, &candidate.layout.mounts)?;
    }
    let attached = candidate.layout.mounts.iter().any(|new| {
        !current.layout.mounts.iter().any(|mount| {
            mount.id == new.id && mount.source_id == new.source_id && mount.view_id == new.view_id
        })
    });
    if attached {
        // A closed panel shown again (undo) gets its registration and monitors back (09B).
        crate::agent_tools::panel::retired::restore_reattached(tx, run, &candidate.layout.mounts)?;
    }
    for source in super::paired::criterion_changed_sources(&current.layout, &candidate.layout) {
        super::source::reevaluate_paired_evidence(tx, run, &source)?;
    }
    Ok(ViewReply::State(project(tx, run, candidate, approval)?))
}

#[cfg(test)]
pub(crate) fn committed_revision(db: &Connection, run: &str) -> Result<Option<i64>> {
    db.prepare_cached("SELECT revision FROM run_view_state WHERE run=?")?
        .query_row([run], |row| row.get(0))
        .optional()
        .context("read committed view revision")
}

pub(crate) fn committed_revisions(db: &Connection) -> Result<BTreeMap<String, i64>> {
    let mut statement = db.prepare_cached("SELECT run,revision FROM run_view_state")?;
    let rows = statement
        .query_map([], |row| Ok((row.get::<_, String>(0)?, row.get::<_, i64>(1)?)))?
        .collect::<rusqlite::Result<BTreeMap<_, _>>>()
        .context("read committed view revisions")?;
    Ok(rows)
}

fn check_layout_links(db: &Connection, run: &str, before: &Layout, after: &Layout) -> Result<()> {
    super::activity::check_new_groups(db, run, before, after)?;
    for pin in &after.pins {
        if before.pins.contains(pin) {
            continue;
        }
        let has_target = db.query_row(
            "SELECT EXISTS(
                SELECT 1 FROM events e
                JOIN fact_metadata f ON f.run=e.run AND f.seq=e.seq
                JOIN surface_sources s ON s.run=e.run AND s.source=?4
                WHERE e.run=?1 AND f.turn=?2 AND e.kind='tool.started'
                AND json_extract(e.payload,'$.tool_id')=?3
            )",
            params![
                pin.run.as_str(),
                pin.turn.as_str(),
                pin.tool_id.as_str(),
                pin.source_id.as_str()
            ],
            |row| row.get::<_, bool>(0),
        )?;
        ensure!(
            has_target,
            Code::ViewPinAnchorRequired.required(Some(run), "pin_tool_and_source_in_run")
        );
    }
    Ok(())
}

fn refusal(run: &str, error: CoreRefusal) -> Refusal {
    let run = Some(run);
    match error {
        CoreRefusal::Grant { required, actual } => Code::ViewGrantRequired.check(
            run,
            "ui_grant_gte",
            CheckValue::Text(grant_name(required).into()),
            CheckValue::Text(grant_name(actual).into()),
        ),
        CoreRefusal::Revision { current, expected } => {
            Code::ViewRevisionConflict.signed(run, "view_revision_eq", current, expected)
        }
        CoreRefusal::RoutineToolCount { min, max, actual } => Code::InvalidViewState.range(
            run,
            "routine_group_tool_count",
            min as u64,
            max as u64,
            actual as u64,
        ),
        CoreRefusal::Limit { limit, actual } => {
            Code::InvalidViewState.limit(run, "view_count_lte", limit as u64, actual as u64)
        }
        CoreRefusal::Exhausted => {
            Code::ViewRevisionExhausted.required(run, "view_revision_capacity")
        }
        CoreRefusal::UndoEmpty => Code::ViewUndoEmpty.required(run, "view_undo_exists"),
        CoreRefusal::Lifecycle => Code::InvalidViewState.required(run, "view_transition_legal"),
        CoreRefusal::ComposerHidden => {
            Code::ViewComposerProtected.required(run, "composer_visible")
        }
        CoreRefusal::ApprovalHidden => {
            Code::ViewApprovalProtected.required(run, "approval_visible")
        }
        CoreRefusal::ApprovalFocus => {
            Code::ViewApprovalProtected.required(run, "approval_retains_focus")
        }
        CoreRefusal::MissingFocus => Code::InvalidViewState.required(run, "focused_mount_exists"),
        CoreRefusal::MissingMount => Code::InvalidViewState.required(run, "mount_exists"),
        CoreRefusal::InvalidComparison => Code::InvalidViewState.required(run, "episode_comparison_valid"),
        CoreRefusal::DuplicateMount => Code::InvalidViewState.required(run, "mount_ids_unique"),
        CoreRefusal::DuplicatePin => Code::InvalidViewState.required(run, "tool_pins_unique"),
        CoreRefusal::UnknownGroup => {
            Code::UnknownActivityGroup.required(run, "activity_group_exists_in_run")
        }
        CoreRefusal::GroupConflict => {
            Code::ActivityGroupConflict.required(run, "activity_group_anchor_and_id_unique")
        }
        CoreRefusal::GroupEditRequired => {
            Code::InvalidViewState.required(run, "activity_groups_require_scoped_change")
        }
        CoreRefusal::UnknownCursor => Code::InvalidViewState.required(run, "cursor_declared"),
    }
}

fn grant_name(grant: Grant) -> &'static str {
    match grant {
        Grant::Observe => "observe",
        Grant::Arrange => "arrange",
        Grant::Author => "author",
        Grant::HotSwap => "hot_swap",
        Grant::Owner => "owner",
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn group_requires_native_delegation_anchor() -> Result<()> {
        let mut db = Connection::open_in_memory()?;
        db.execute_batch(SCHEMA)?;
        db.execute_batch(
            "CREATE TABLE nodes(run TEXT, opened INTEGER);
             CREATE TABLE events(run TEXT, seq INTEGER, kind TEXT, payload TEXT);
             CREATE TABLE fact_metadata(run TEXT, seq INTEGER, turn TEXT);
             CREATE TABLE turns(run TEXT,id TEXT,role TEXT);
             CREATE TABLE jobs(run TEXT,id TEXT,phase TEXT);
             CREATE TABLE provider_approvals(run TEXT,phase TEXT);
             CREATE TABLE effects(run TEXT,phase TEXT);
             INSERT INTO nodes VALUES('other-run',5),('own-run',6);
             INSERT INTO turns VALUES('own-run','delegate','core'),('other-run','delegate','core');
             INSERT INTO jobs VALUES('own-run','delegate','running');",
        )?;
        for (run, seq) in [("other-run", 5), ("own-run", 6)] {
            db.execute(
                "INSERT INTO events VALUES(?,?,'node.opened',?)",
                params![
                    run,
                    seq,
                    json!({"opened_by_turn":"delegate","tool_id":"agent:delegate:1"}).to_string()
                ],
            )?;
        }
        db.execute(
            "INSERT INTO fact_metadata VALUES('other-run',5,'delegate')",
            [],
        )?;
        let operation = serde_json::from_value(json!({"action":"apply","args":{
            "expected_revision":0,"changes":[{
                "change":"group_activity","group_id":"job","turn":"delegate",
                "tool_id":"agent:delegate:1"
            }]
        }}))?;
        let tx = db.transaction()?;
        let missing = ui_manage_in_tx(&tx, "own-run", &operation)
            .err()
            .context("untyped delegation was accepted")?;
        assert_eq!(missing.to_string(), "activity_group_anchor_required");
        assert_eq!(committed_revision(&tx, "own-run")?, None);
        tx.execute(
            "INSERT INTO fact_metadata VALUES('own-run',6,'delegate')",
            [],
        )?;
        let view = ui_manage_in_tx(&tx, "own-run", &operation)?;
        assert_eq!(
            serde_json::to_value(view)?["layout"]["activity_groups"],
            json!([{"group_id":"job","run":"own-run",
            "turn":"delegate","tool_id":"agent:delegate:1","include_descendants":true,"expanded":false}])
        );
        tx.rollback()?;
        assert_eq!(committed_revision(&db, "own-run")?, None);
        Ok(())
    }

    fn view_fixture() -> Result<Connection> {
        let db = Connection::open_in_memory()?;
        db.execute_batch(SCHEMA)?;
        db.execute_batch(crate::agent_tools::panel::SCHEMA)?;
        db.execute_batch(
            "CREATE TABLE provider_approvals(run TEXT,phase TEXT);
             CREATE TABLE effects(run TEXT,phase TEXT);",
        )?;
        Ok(db)
    }

    #[test]
    fn stalled_panel_projection_checks_run_and_mounted_source() -> Result<()> {
        let db = view_fixture()?;
        db.execute_batch(
            "INSERT INTO side_panels_v1 VALUES
                ('own','score','visualizer','eval-source','{}',42),
                ('own','sibling','visualizer','old-source','{}',43),
                ('other','other-panel','visualizer','eval-source','{}',44);",
        )?;
        let mut state = ViewState::default();
        for id in ["score", "sibling", "other-panel"] {
            let mount: Mount = serde_json::from_value(json!({
                "id": id, "view_id": "glyph-status", "source_id": "eval-source",
                "slot": "right.top", "density": "standard"
            }))?;
            state.layout.mounts.push(mount);
        }
        let projected = project(&db, "own", state, false)?;
        assert_eq!(projected.stalled_panels, vec!["score"]);
        Ok(())
    }

    #[test]
    fn observed_glyph_status_reads_only_this_runs_mounted_scores() -> Result<()> {
        let db = view_fixture()?;
        db.execute_batch(
            "CREATE TABLE events(run TEXT,seq INTEGER,payload TEXT);
             CREATE TABLE surface_fact_heads(run TEXT,source TEXT,kind TEXT,seq INTEGER);
             CREATE TABLE surface_sources(run TEXT,source TEXT,registration TEXT);
             INSERT INTO side_panels_v1 VALUES ('own','mounted','visualizer','feed','{}',42);",
        )?;
        let mut state = ViewState::default();
        state.layout.mounts.push(serde_json::from_value(json!({
            "id":"mounted", "view_id":"glyph-status", "source_id":"feed",
            "slot":"right.top", "density":"standard"
        }))?);
        db.execute(
            "INSERT INTO run_view_state(run,revision,layout) VALUES(?,?,?)",
            params!["own", 1, serde_json::to_string(&state.layout)?],
        )?;
        for (run, source, mean) in [
            ("own", "feed", 1), ("other", "feed", 77), ("own", "hidden", 88),
            ("own", super::super::native::WORKSPACE_SCORE_SOURCE, 11),
        ] {
            db.execute("INSERT INTO surface_sources VALUES(?,?,'{\"plugin\":\"glyph\"}')", [run, source])?;
            db.execute("INSERT INTO surface_fact_heads VALUES(?,?,'state',?)", params![run, source, mean])?;
            let payload = if source == super::super::native::WORKSPACE_SCORE_SOURCE {
                json!({"payload":{"status":"ended", "ended":1,"planned":1,
                    "metrics":[{"name":"Mean reward","value":mean}]}})
            } else {
                json!({"payload":{"status":"working", "ended":1,"planned":2,
                    "metrics":[{"name":"score","value":mean}]}})
            };
            db.execute("INSERT INTO events VALUES(?,?,?)", params![run, mean, payload.to_string()])?;
        }
        let statuses = observed_glyph_status(&db, "own")?;
        assert_eq!(statuses.len(), 2);
        assert_eq!(serde_json::to_value(&statuses[0])?, json!({
            "panel":"mounted", "source":"feed", "fact_seq":1,"stalled":true,
            "state":{"status":null,"last_reported_status":"working","ended":1,"planned":2,
                "metrics":[{"name":"score","value":1.0}]}
        }));
        assert_eq!(serde_json::to_value(&statuses[1])?, json!({
            "panel":null,"source":"native-workspace-scores","fact_seq":11,"stalled":false,
            "state":{"status":"ended","ended":1,"planned":1,
                "metrics":[{"name":"Mean reward","value":11.0}]}
        }));
        Ok(())
    }

    fn show_composer(expected_revision: i64) -> Result<Manage> {
        Ok(serde_json::from_value(json!({"action":"apply","args":{
            "expected_revision":expected_revision,
            "changes":[{"change":"set_composer_visibility","visible":true}]
        }}))?)
    }

    fn failed_check(error: &anyhow::Error) -> Option<&'static str> {
        error.downcast_ref::<Refusal>().map(|refusal| refusal.failed_check)
    }

    #[test]
    fn lost_view_state_writes_are_typed_revision_conflicts() -> Result<()> {
        let mut db = view_fixture()?;
        // A writer that skips the row stands in for a concurrent CAS loser.
        db.execute_batch(
            "CREATE TRIGGER lose_insert BEFORE INSERT ON run_view_state BEGIN SELECT RAISE(IGNORE); END;",
        )?;
        let lost = manage(&mut db, "run", &show_composer(0)?).err().context("insert lost")?;
        assert_eq!(failed_check(&lost), Some("view_state_insert_once"));
        db.execute_batch("DROP TRIGGER lose_insert;")?;
        manage(&mut db, "run", &show_composer(0)?)?;
        db.execute_batch(
            "CREATE TRIGGER lose_update BEFORE UPDATE ON run_view_state BEGIN SELECT RAISE(IGNORE); END;",
        )?;
        let lost = manage(&mut db, "run", &show_composer(1)?).err().context("update lost")?;
        assert_eq!(failed_check(&lost), Some("view_state_revision_cas"));
        assert_eq!(committed_revision(&db, "run")?, Some(1));
        Ok(())
    }

    #[test]
    fn view_state_and_undo_are_isolated_per_run_and_ignore_legacy_workspace_rows() -> Result<()> {
        let mut db = view_fixture()?;
        // Existing workspaces may carry a legacy workspace-wide view_state table; new runs
        // must never inherit those stale mounts.
        db.execute_batch(
            "CREATE TABLE view_state(workspace INTEGER PRIMARY KEY CHECK(workspace=1), revision INTEGER NOT NULL, layout TEXT NOT NULL);
             INSERT INTO view_state(workspace,revision,layout) VALUES(1,9,'{\"tiling\":\"compact\"}');",
        )?;
        let mount_op = |expected: i64, id: &str, source: &str| -> Result<Manage> {
            Ok(serde_json::from_value(json!({"action":"apply","args":{
                "expected_revision":expected,
                "changes":[{"change":"mount","mount":{
                    "id":id,"view_id":"glyph-job","source_id":source,"slot":"right.top"
                }}]
            }}))?)
        };
        let undo_op = |expected: i64| -> Result<Manage> {
            Ok(serde_json::from_value(json!({"action":"undo","args":{"expected_revision":expected}}))?)
        };

        // Fresh run starts empty despite legacy workspace row.
        let fresh_a = load(&db, "run-a")?;
        assert_eq!(fresh_a.revision, 0);
        assert!(fresh_a.layout.mounts.is_empty());

        // Mount in run-a does not leak to run-b, and reattaching run-a preserves its mount.
        manage(&mut db, "run-a", &mount_op(0, "craftax-a", "craftax-111")?)?;
        let reattached_a = load(&db, "run-a")?;
        assert_eq!(reattached_a.revision, 1);
        assert_eq!(reattached_a.layout.mounts.len(), 1);
        assert_eq!(reattached_a.layout.mounts[0].source_id.as_str(), "craftax-111");

        let fresh_b = load(&db, "run-b")?;
        assert_eq!(fresh_b.revision, 0);
        assert!(fresh_b.layout.mounts.is_empty());

        // Independent writes and undo stacks per run.
        manage(&mut db, "run-b", &mount_op(0, "craftax-b", "craftax-222")?)?;
        assert_eq!(
            committed_revisions(&db)?,
            BTreeMap::from([("run-a".to_owned(), 1), ("run-b".to_owned(), 1)])
        );
        manage(&mut db, "run-a", &undo_op(1)?)?;
        assert!(load(&db, "run-a")?.layout.mounts.is_empty());
        assert_eq!(load(&db, "run-a")?.revision, 2);
        assert_eq!(load(&db, "run-b")?.revision, 1);
        assert_eq!(load(&db, "run-b")?.layout.mounts.len(), 1);
        assert_eq!(load(&db, "run-b")?.layout.mounts[0].source_id.as_str(), "craftax-222");
        Ok(())
    }

    #[test]
    fn another_runs_pending_approval_does_not_take_focus() -> Result<()> {
        let mut db = view_fixture()?;
        db.execute(
            "INSERT INTO effects VALUES('other',?1)",
            [EffectPhase::Proposed.as_str()],
        )?;
        let focus = |reply: ViewReply| -> Result<_> {
            let ViewReply::State(view) = reply else {
                anyhow::bail!("expected_view_state");
            };
            Ok(serde_json::to_value(view.effective_focus)?["kind"].clone())
        };
        assert_eq!(focus(manage(&mut db, "own", &show_composer(0)?)?)?, json!("composer"));
        let observe_op = serde_json::from_value(json!({"action":"observe","args":{}}))?;
        assert_eq!(
            focus(observe(&db, "own", &observe_op, Grant::Owner)?)?,
            json!("composer")
        );
        assert_eq!(serde_json::to_value(snapshot(&db, "own")?.effective_focus)?["kind"], json!("composer"));
        assert_eq!(serde_json::to_value(snapshot(&db, "other")?.effective_focus)?["kind"], json!("approval"));
        Ok(())
    }
}
