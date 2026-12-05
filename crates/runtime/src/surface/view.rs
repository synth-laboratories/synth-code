use crate::provider_approval::ApprovalPhase;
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
use serde::Serialize;
use std::collections::BTreeMap;

pub(in crate::surface) const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS view_state(
    workspace INTEGER PRIMARY KEY CHECK(workspace=1),
    revision INTEGER NOT NULL CHECK(revision>0),
    layout TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS view_undo(
    workspace INTEGER NOT NULL REFERENCES view_state(workspace),
    revision INTEGER NOT NULL CHECK(revision>=0),
    layout TEXT NOT NULL,
    tier INTEGER NOT NULL CHECK(tier BETWEEN 1 AND 4),
    PRIMARY KEY(workspace,revision)
);";
const WORKSPACE: i64 = 1; // journal.sqlite is bound to one canonical workspace at startup.
const UNDO_LIMIT: i64 = 16;

pub(in crate::surface) fn load(db: &Connection) -> Result<ViewState> {
    let stored: Option<(i64, String)> = db
        .query_row(
            "SELECT revision,layout FROM view_state WHERE workspace=?",
            [WORKSPACE],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?;
    match stored {
        Some((revision, body)) => Ok(ViewState {
            revision,
            layout: serde_json::from_str(&body)?,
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
    let layout = load(db)?.layout;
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
    let state = load(db)?;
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

fn project(state: ViewState, approval: bool) -> ProjectedView {
    let effective_focus = match (&state.layout.focus, approval) {
        (_, true) => EffectiveFocus::Approval,
        (Focus::Composer, false) => EffectiveFocus::Composer,
        (Focus::Mount { mount }, false) => EffectiveFocus::Mount {
            mount: mount.clone(),
        },
    };
    ProjectedView {
        revision: state.revision,
        layout: state.layout,
        composer_visible: true,
        approvals_visible: true,
        effective_focus,
    }
}

pub(crate) fn snapshot(db: &Connection, run: &str) -> Result<ProjectedView> {
    Ok(project(load(db)?, pending_approval(db, Some(run))?))
}

pub(crate) fn observe(
    db: &Connection,
    run: &str,
    operation: &Manage,
    grant: Grant,
) -> Result<ViewReply> {
    ensure!(operation.is_read(), "unexpected_view_read");
    let run_id = RunId::try_from(run.to_owned()).map_err(anyhow::Error::msg)?;
    let current = load(db)?;
    let approval = pending_approval(db, Some(run))?;
    let decision = current
        .prepare(operation, grant, &run_id, pending_approval(db, None)?, None)
        .map_err(|error| refusal(run, error))?;
    match decision {
        ViewDecision::Observe(snapshot) => Ok(ViewReply::State(project(snapshot, approval))),
        ViewDecision::Preview(candidate) => {
            check_layout_links(db, run, &current.layout, &candidate.layout)?;
            Ok(ViewReply::Preview {
                expected_revision: current.revision,
                preview: project(candidate, approval),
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
    let current = load(tx)?;
    let approval = pending_approval(tx, Some(run))?;
    let workspace_approval = pending_approval(tx, None)?;
    let previous: Option<(i64, String, i64)> = if operation.is_undo() {
        tx.query_row(
            "SELECT revision,layout,tier FROM view_undo WHERE workspace=? ORDER BY revision DESC LIMIT 1",
            [WORKSPACE],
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
        .prepare(operation, grant, &run_id, workspace_approval, undo.as_ref())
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
            "INSERT INTO view_state(workspace,revision,layout) VALUES(?,?,?)",
            params![WORKSPACE, candidate.revision, body],
        )?;
        assert_eq!(inserted, 1);
    } else {
        let updated = tx.execute(
            "UPDATE view_state SET revision=?,layout=? WHERE workspace=? AND revision=?",
            params![candidate.revision, body, WORKSPACE, current.revision],
        )?;
        assert_eq!(updated, 1, "immediate transaction holds the workspace CAS");
    }
    if let Some((revision, _, _)) = previous {
        tx.execute(
            "DELETE FROM view_undo WHERE workspace=? AND revision=?",
            params![WORKSPACE, revision],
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
            "INSERT INTO view_undo(workspace,revision,layout,tier) VALUES(?,?,?,?)",
            params![
                WORKSPACE,
                current.revision,
                serde_json::to_string(&current.layout)?,
                tier
            ],
        )?;
        tx.execute(
            "DELETE FROM view_undo WHERE workspace=?1 AND revision IN
             (SELECT revision FROM view_undo WHERE workspace=?1 ORDER BY revision DESC LIMIT -1 OFFSET ?2)",
            params![WORKSPACE, UNDO_LIMIT],
        )?;
    }
    Ok(ViewReply::State(project(candidate, approval)))
}

pub(crate) fn committed_revision(db: &Connection) -> Result<Option<i64>> {
    db.prepare_cached("SELECT revision FROM view_state WHERE workspace=?")?
        .query_row([WORKSPACE], |row| row.get(0))
        .optional()
        .context("read committed view revision")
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
        assert_eq!(committed_revision(&tx)?, None);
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
        assert_eq!(committed_revision(&db)?, None);
        Ok(())
    }
}
