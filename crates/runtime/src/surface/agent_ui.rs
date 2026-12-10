//! Agent presentation changes are journal data scoped to an attached owner terminal.

use anyhow::{Result, anyhow};
use rusqlite::{Connection, OptionalExtension, Transaction, TransactionBehavior, params};
use serde::{Deserialize, Serialize};
use engine_core::view_state::{
    ActivityGroup, Change as ViewChange, Grant, GroupId, Manage, RunId, SourceId, ToolId, TurnId,
    ViewDecision, ViewId,
};
use crate::domain_refusal::DomainRefusalCode;
use std::{
    collections::BTreeMap,
    sync::{Arc, Mutex, Weak},
};

use crate::{
    journal::append_explicit,
    run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId},
    tool_registry::{StepContext, ToolCall, ToolDispatch, ToolRefusalCode, complete, refused},
    turn_steps::StepKey,
};

pub(super) const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS agent_ui_turns (
    run TEXT NOT NULL, turn TEXT NOT NULL, PRIMARY KEY(run, turn)
);
CREATE TABLE IF NOT EXISTS agent_ui_full_turns (
    run TEXT NOT NULL, turn TEXT NOT NULL, PRIMARY KEY(run, turn)
);
CREATE INDEX IF NOT EXISTS agent_ui_changes ON events(run,seq) WHERE kind='agent.ui.changed';";

#[derive(Clone, Copy, Debug, Deserialize, PartialEq, Eq, PartialOrd, Ord)]
#[serde(rename_all = "snake_case")]
pub enum Policy {
    On,
    Ask,
    Off,
}

type Attached = BTreeMap<String, Vec<Weak<Policy>>>;

#[derive(Clone, Default)]
pub(crate) struct Terminals(Arc<Mutex<Attached>>);

impl Terminals {
    pub(crate) fn attach(&self, run: &str, policy: Policy) -> Result<Arc<Policy>> {
        let mut attached = self
            .0
            .lock()
            .map_err(|_| anyhow!("terminal_registry_poisoned"))?;
        attached.retain(|_, readers| {
            readers.retain(|p| p.strong_count() > 0);
            !readers.is_empty()
        });
        let token = Arc::new(policy);
        attached
            .entry(run.to_owned())
            .or_default()
            .push(Arc::downgrade(&token));
        Ok(token)
    }

    fn policy(&self, run: &str) -> Result<Option<Policy>> {
        let attached = self
            .0
            .lock()
            .map_err(|_| anyhow!("terminal_registry_poisoned"))?;
        Ok(attached
            .get(run)
            .into_iter()
            .flatten()
            .filter_map(Weak::upgrade)
            .map(|p| *p)
            .max())
    }

    /// Pin the advertised schema before step zero. Legacy journal retries keep their original bytes.
    pub(crate) fn tools_for(&self, tx: &Transaction, key: &StepKey<'_>) -> Result<Option<bool>> {
        if key.step == 0
            && self.policy(key.run)?.is_some()
            && tx.execute(
                "INSERT OR IGNORE INTO agent_ui_turns SELECT ?1,?2 WHERE NOT EXISTS
                (SELECT 1 FROM turn_steps WHERE run=?1 AND turn=?2)",
                params![key.run, key.turn],
            )? == 1
        {
            tx.execute("INSERT INTO agent_ui_full_turns VALUES (?,?)", params![key.run, key.turn])?;
        }
        if !enabled(tx, key.run, key.turn)? {
            return Ok(None);
        }
        Ok(Some(tx.query_row(
            "SELECT EXISTS(SELECT 1 FROM agent_ui_full_turns WHERE run=? AND turn=?)",
            params![key.run, key.turn], |row| row.get(0),
        )?))
    }
}

fn enabled(tx: &Transaction, run: &str, turn: &str) -> Result<bool> {
    Ok(tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM agent_ui_turns WHERE run=? AND turn=?)",
        params![run, turn],
        |r| r.get(0),
    )?)
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Arguments {
    request: Action,
}

#[derive(Clone, Deserialize, Serialize)]
#[serde(tag = "action", rename_all = "snake_case", deny_unknown_fields)]
enum Action {
    Observe,
    Notice {
        expected_revision: i64,
        text: String,
    },
    Checklist {
        expected_revision: i64,
        items: Vec<Item>,
    },
    Pill { expected_revision: i64, id: String, text: Option<String> },
    Panel { expected_revision: i64, id: String, view: Option<PanelView> },
    Layout { expected_revision: i64, tiling: Option<Tiling> },
    Expand { expected_revision: i64, target: ToolTarget, expanded: bool },
    Follow { expected_revision: i64, target: Option<FollowTarget> },
    Focus { expected_revision: i64, target: Option<FocusTarget> },
    Group { expected_revision: i64, id: GroupId, turn: TurnId, tools: Vec<ToolId> },
}

#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Item {
    text: String,
    state: TaskPhase,
}

#[derive(Clone, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
enum TaskPhase {
    Pending,
    Active,
    Done,
    Failed,
}

fn label(s: &str) -> bool {
    !s.trim().is_empty()
        && s.len() <= 160
        && s.chars().all(|c| {
            !c.is_control() && !matches!(c, '\u{202a}'..='\u{202e}' | '\u{2066}'..='\u{2069}')
        })
}


#[derive(Clone, Deserialize, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
struct PanelView {
    source: SourceId,
    view: ViewId,
}

#[derive(Clone, Copy, Default, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
enum Tiling {
    #[default]
    Balanced,
    Compact,
}

#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct ToolTarget {
    turn: String,
    tool: String,
}

#[derive(Clone, Deserialize, Serialize)]
#[serde(untagged)]
enum FocusTarget {
    Tool(ToolTarget),
    Row(RowTarget),
}

#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct RowTarget {
    sequence: i64,
}

impl FocusTarget {
    fn exists(&self, db: &Connection, run: &str) -> Result<bool> {
        match self {
            Self::Tool(target) => tool_exists(db, run, target),
            Self::Row(target) => Ok(db.query_row(
                "SELECT EXISTS(SELECT 1 FROM events WHERE run=? AND seq=?
                 AND kind IN ('input.received','message.completed','reasoning.summary','tool.started'))",
                params![run, target.sequence], |row| row.get(0),
            )?),
        }
    }
}

#[derive(Clone, Deserialize, Serialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
enum FollowTarget {
    Tool { target: ToolTarget },
    Job { id: String },
}

#[derive(Clone, Default, Deserialize, Serialize)]
struct Presentation {
    panels: BTreeMap<String, PanelView>,
    pills: BTreeMap<String, String>,
    tiling: Tiling,
    expand: Option<ToolTarget>,
    follow: Option<FollowTarget>,
    focus: Option<FocusTarget>,
    checklist: Option<(String, Vec<Item>)>,
    #[serde(default)]
    groups: Vec<ActivityGroup>,
}

#[derive(Clone, Deserialize, Serialize)]
struct Pending {
    turn: String,
    action: Action,
}

#[derive(Default, Deserialize, Serialize)]
pub(crate) struct State {
    revision: i64,
    presentation: Presentation,
    pending: Option<Pending>,
    #[serde(default)]
    panel_revisions: BTreeMap<String, i64>,
    undo_from: i64,
    #[serde(skip_serializing)]
    closed: BTreeMap<String, String>,
}

#[derive(Deserialize, Serialize)]
struct Stored {
    presentation: Presentation,
    pending: Option<Pending>,
    #[serde(default)]
    panel_revisions: BTreeMap<String, i64>,
    undo_from: i64,
    closed: BTreeMap<String, String>,
}

#[derive(Serialize)]
struct Change<'a> {
    #[serde(flatten)]
    action: &'a Action,
    state: &'a Stored,
}

impl State {
    fn stored(self) -> Stored {
        Stored {
            presentation: self.presentation, pending: self.pending, undo_from: self.undo_from,
            panel_revisions: self.panel_revisions, closed: self.closed,
        }
    }
}

pub(crate) fn snapshot(db: &Connection, run: &str, cursor: i64) -> Result<State> {
    let row = db.query_row(
        "SELECT seq,json_extract(payload,'$.state') FROM events
         WHERE run=? AND kind='agent.ui.changed' AND seq<=? ORDER BY seq DESC LIMIT 1",
        params![run, cursor], |row| Ok((row.get::<_, i64>(0)?, row.get::<_, Option<String>>(1)?)),
    ).optional()?;
    let Some((revision, body)) = row else { return Ok(State::default()) };
    let Some(body) = body else { return Ok(State { revision, ..State::default() }) };
    let stored: Stored = serde_json::from_str(&body)?;
    Ok(State {
        revision, presentation: stored.presentation, pending: stored.pending,
        panel_revisions: stored.panel_revisions, undo_from: stored.undo_from, closed: stored.closed,
    })
}

fn identity(value: &str) -> bool {
    !value.is_empty() && value.len() <= 128
        && value.bytes().all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.' | b':'))
}

impl Action {
    fn expected(&self) -> Option<i64> {
        Some(*match self {
            Self::Observe => return None,
            Self::Notice { expected_revision, .. } | Self::Checklist { expected_revision, .. }
            | Self::Pill { expected_revision, .. } | Self::Panel { expected_revision, .. }
            | Self::Layout { expected_revision, .. } | Self::Expand { expected_revision, .. }
            | Self::Follow { expected_revision, .. } | Self::Focus { expected_revision, .. }
            | Self::Group { expected_revision, .. } => expected_revision,
        })
    }

    fn confirmation(&self) -> bool {
        matches!(self, Self::Panel { view: Some(_), .. } | Self::Layout { .. })
    }
}

fn tool_exists(db: &Connection, run: &str, target: &ToolTarget) -> Result<bool> {
    if !identity(&target.turn) || !identity(&target.tool) {
        return Ok(false);
    }
    Ok(db.query_row(
        "SELECT EXISTS(SELECT 1 FROM fact_metadata f JOIN events e USING(run,seq)
         WHERE f.run=?1 AND f.turn=?2 AND e.kind='tool.started'
         AND json_extract(e.payload,'$.tool_id')=?3)",
        params![run, target.turn, target.tool], |row| row.get(0),
    )?)
}

fn source_exists(db: &Connection, run: &str, view: &PanelView) -> Result<bool> {
    Ok(db.query_row(
        "SELECT EXISTS(SELECT 1 FROM surface_sources, json_each(registration, '$.views')
         WHERE run=?1 AND source=?2 AND value=?3)",
        params![run, view.source.as_str(), view.view.as_str()], |row| row.get(0),
    )?)
}

pub(super) fn add_group(
    db: &Connection, run: &str, groups: &mut Vec<ActivityGroup>, change: ViewChange,
) -> Result<Option<ToolRefusalCode>> {
    use ToolRefusalCode as Code;
    if groups.len() >= 4 {
        return Ok(Some(Code::UiGroupInvalid));
    }
    let run_id = RunId::try_from(run.to_owned()).map_err(anyhow::Error::msg)?;
    let mut state = super::view::load(db, run)?;
    let owner_count = state.layout.activity_groups.len();
    state.layout.activity_groups.extend(groups.iter().cloned());
    let operation = Manage::Preview { expected_revision: state.revision, changes: vec![change] };
    let candidate = match state.prepare(&operation, Grant::Arrange, &run_id, false, None) {
        Ok(ViewDecision::Preview(candidate)) => candidate,
        Err(_) => return Ok(Some(Code::UiGroupInvalid)),
        Ok(_) => anyhow::bail!("agent_ui_group_preview_required"),
    };
    if let Err(error) = super::activity::check_new_groups(db, run, &state.layout, &candidate.layout) {
        return if error.is::<crate::fault::Refusal>() {
            Ok(Some(Code::UiGroupInvalid))
        } else {
            Err(error)
        };
    }
    *groups = candidate.layout.activity_groups.into_iter().skip(owner_count).collect();
    Ok(None)
}

fn transition(
    db: &Connection, run: &str, turn: &str, state: &mut State, action: &Action, owner: bool,
) -> Result<Option<ToolRefusalCode>> {
    use ToolRefusalCode as Code;
    let ui = &mut state.presentation;
    match action {
        Action::Observe => return Ok(Some(Code::ToolArgumentsInvalid)),
        Action::Notice { text, .. } if label(text) => {}
        Action::Checklist { items, .. } if items.len() <= 12 && items.iter().all(|item| label(&item.text)) => {
            ui.checklist = Some((turn.to_owned(), items.clone()));
        }
        Action::Pill { id, text, .. } if identity(id) => {
            if let Some(text) = text {
                if !label(text) { return Ok(Some(Code::ToolArgumentsInvalid)); }
                if ui.pills.len() >= 8 && !ui.pills.contains_key(id) {
                    return Ok(Some(Code::UiPillLimit));
                }
                ui.pills.insert(id.clone(), text.clone());
            } else {
                ui.pills.remove(id);
            }
        }
        Action::Panel { id, view, .. } if identity(id) => {
            if let Some(view) = view {
                let binding = format!("{}:{}", view.source.as_str(), view.view.as_str());
                if !owner && [id, &binding].into_iter().any(|key| {
                    state.closed.get(key).is_some_and(|closed| closed == turn)
                }) {
                    return Ok(Some(Code::UiPanelClosed));
                }
                if ui.panels.len() >= 4 && !ui.panels.contains_key(id) {
                    return Ok(Some(Code::UiPanelLimit));
                }
                if !source_exists(db, run, view)? { return Ok(Some(Code::UiTargetUnknown)); }
                ui.panels.insert(id.clone(), view.clone());
                state.panel_revisions.insert(id.clone(), 0);
            } else {
                ui.panels.remove(id);
                state.panel_revisions.remove(id);
            }
        }
        Action::Layout { tiling: Some(tiling), .. } => ui.tiling = *tiling,
        Action::Layout { tiling: None, .. } => {
            if state.undo_from == 0 { return Ok(Some(Code::UiUndoEmpty)); }
            let previous = snapshot(db, run, state.undo_from - 1)?;
            // An unchanged mount keeps its approval. A restored mount gets a fresh revision.
            let current_panels = std::mem::take(&mut state.presentation.panels);
            // A layout undo restores the presentation, while preserving owner closes.
            state.presentation = previous.presentation;
            state.presentation.panels.retain(|id, view| {
                let binding = format!("{}:{}", view.source.as_str(), view.view.as_str());
                !state.closed.contains_key(id) && !state.closed.contains_key(&binding)
            });
            state.panel_revisions.retain(|id, _| state.presentation.panels.contains_key(id));
            for (id, view) in &state.presentation.panels {
                if current_panels.get(id) != Some(view)
                    || state.panel_revisions.get(id) != previous.panel_revisions.get(id)
                {
                    state.panel_revisions.insert(id.clone(), 0);
                }
            }
            state.undo_from = previous.undo_from;
            return Ok(None);
        }
        Action::Group { id, turn, tools, .. } => {
            if let Some(refusal) = add_group(db, run, &mut ui.groups, ViewChange::GroupTools {
                group_id: id.clone(), turn: turn.clone(), tool_ids: tools.clone(),
            })? {
                return Ok(Some(refusal));
            }
        }
        Action::Expand { target, expanded, .. } => {
            if !tool_exists(db, run, target)? { return Ok(Some(Code::UiTargetUnknown)); }
            ui.expand = expanded.then(|| target.clone());
        }
        Action::Focus { target, .. } => {
            if let Some(target) = target && !target.exists(db, run)? {
                return Ok(Some(Code::UiTargetUnknown));
            }
            ui.focus = target.clone();
        }
        Action::Follow { target, .. } => {
            let exists = match target {
                Some(FollowTarget::Tool { target }) => tool_exists(db, run, target)?,
                Some(FollowTarget::Job { id }) => identity(id) && db.query_row(
                    "SELECT EXISTS(SELECT 1 FROM surface_sources WHERE run=? AND source=?)",
                    params![run, id], |row| row.get(0),
                )?,
                None => true,
            };
            if !exists { return Ok(Some(Code::UiTargetUnknown)); }
            ui.follow = target.clone();
            if target.is_some() {
                ui.focus = None;
            }
        }
        _ => return Ok(Some(Code::ToolArgumentsInvalid)),
    }
    // Notices are immutable transcript entries and carry no layout state.
    if !matches!(action, Action::Notice { .. }) {
        state.undo_from = state.revision + 1;
    }
    Ok(None)
}

#[derive(Serialize)]
struct Receipt {
    revision: i64,
    pending: bool,
}

#[derive(Serialize)]
struct LegacyReceipt {
    revision: i64,
}

#[derive(Serialize)]
struct Observation {
    #[serde(flatten)]
    state: State,
    sources: Vec<ObservedSource>,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    glyph_status: Vec<super::view::ObservedGlyphStatus>,
}

#[derive(Serialize)]
struct ObservedSource {
    id: String,
    views: Vec<ViewId>,
}

pub(crate) fn dispatch(
    terminals: &Terminals,
    tx: &Transaction,
    step: &StepContext<'_>,
    call: &ToolCall<'_>,
) -> Result<ToolDispatch> {
    use ToolRefusalCode as Code;
    let policy = match terminals.policy(step.run)? {
        None => return Ok(refused(Code::UiUnavailable)),
        Some(Policy::Off) => return Ok(refused(Code::UiControlDisabled)),
        Some(policy) => policy,
    };
    if !enabled(tx, step.run, step.turn)? {
        return Ok(refused(Code::UnknownTool));
    }
    let full: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM agent_ui_full_turns WHERE run=? AND turn=?)",
        params![step.run, step.turn], |row| row.get(0),
    )?;
    let Ok(Arguments { request: action }) = serde_json::from_str::<Arguments>(call.arguments)
    else {
        return Ok(refused(Code::ToolArgumentsInvalid));
    };
    let mut state = snapshot(tx, step.run, i64::MAX)?;
    if !full && !matches!(action, Action::Observe | Action::Notice { .. } | Action::Checklist { .. }) {
        return Ok(refused(Code::ToolArgumentsInvalid));
    }
    let Some(expected) = action.expected() else {
        if !full {
            return complete(&LegacyReceipt { revision: state.revision });
        }
        let mut statement = tx.prepare(
            "SELECT source, json_extract(registration,'$.views') FROM surface_sources
             WHERE run=? ORDER BY source LIMIT 32"
        )?;
        let mut rows = statement.query([step.run])?;
        let mut sources = Vec::new();
        while let Some(row) = rows.next()? {
            let views: Option<String> = row.get(1)?;
            sources.push(ObservedSource {
                id: row.get(0)?,
                views: views.as_deref().map(serde_json::from_str).transpose()?.unwrap_or_default(),
            });
        }
        let glyph_status = if step.actor == "core" {
            super::view::observed_glyph_status(tx, step.run)?
        } else {
            Vec::new()
        };
        return complete(&Observation { state, sources, glyph_status });
    };
    if !full && matches!(&action, Action::Checklist { items, .. } if items.is_empty()) {
        return Ok(refused(Code::ToolArgumentsInvalid));
    }
    if expected != state.revision {
        return Ok(refused(Code::UiRevisionConflict));
    }
    if state.pending.is_some() {
        return Ok(refused(Code::UiConfirmationPending));
    }
    if let Action::Panel { id, view: Some(view), .. } = &action
        && identity(id) && source_exists(tx, step.run, view)?
    {
        let present = state.presentation.panels.iter().any(|(existing_id, panel)| {
            existing_id != id && panel.source == view.source && panel.view == view.view
        }) || super::view::load(tx, step.run)?.layout.mounts.iter().any(|mount| {
            mount.source_id == view.source && mount.view_id == view.view
        });
        if present {
            return complete(&serde_json::json!({
                "revision": state.revision, "pending": false, "already_mounted": true,
            }));
        }
    }
    let count: i64 = tx.query_row(
        "SELECT count(*) FROM fact_metadata f JOIN events e ON e.run=f.run AND e.seq=f.seq
        WHERE f.run=? AND f.turn=? AND e.kind='agent.ui.changed'
        AND json_extract(f.actor,'$.kind')='agent'",
        params![step.run, step.turn],
        |r| r.get(0),
    )?;
    if count >= 10 {
        return Ok(refused(Code::UiTurnLimit));
    }
    let requires_confirmation = policy == Policy::Ask && action.confirmation();
    let old_revision = state.revision;
    if let Some(refusal) = transition(tx, step.run, step.turn, &mut state, &action, false)? {
        return Ok(refused(refusal));
    }
    if requires_confirmation {
        state = snapshot(tx, step.run, old_revision)?;
        state.pending = Some(Pending { turn: step.turn.to_owned(), action: action.clone() });
    }
    let revision = append_change(
        tx, step.run, state,
        if requires_confirmation { &Action::Observe } else { &action },
        step.cause,
        FactMetadata {
            actor: ActorRef::Agent(step.actor),
            cause: CauseRef::Tool(call.call_id),
            subject: SubjectId::Turn(step.turn),
            turn: Some(step.turn),
            kind_version: 1,
        },
    )?;
    if full {
        complete(&Receipt { revision, pending: requires_confirmation })
    } else {
        complete(&LegacyReceipt { revision })
    }
}

fn append_change(
    tx: &Transaction, run: &str, state: State, action: &Action, cause: i64,
    metadata: FactMetadata<'_>,
) -> Result<i64> {
    let new_undo = state.undo_from == state.revision + 1;
    let mut stored = state.stored();
    if new_undo || stored.panel_revisions.values().any(|revision| *revision == 0) {
        let next: i64 = tx.query_row(
            "SELECT max(seq)+1 FROM events WHERE run=?", [run], |row| row.get(0),
        )?;
        if new_undo {
            stored.undo_from = next;
        }
        for revision in stored.panel_revisions.values_mut().filter(|revision| **revision == 0) {
            *revision = next;
        }
    }
    append_explicit(tx, run, "agent.ui.changed", cause, Change { action, state: &stored }, metadata)
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(tag = "action", rename_all = "snake_case", deny_unknown_fields)]
pub enum OwnerAction {
    Accept { expected_revision: i64 },
    Reject { expected_revision: i64 },
    Close { expected_revision: i64, id: String },
    Undo { expected_revision: i64 },
    ExpandGroup { expected_revision: i64, id: GroupId, expanded: bool },
}

pub(crate) fn owner(
    db: &mut Connection, run: &str, action: OwnerAction,
) -> Result<crate::journal_reply::CommandReply> {
    let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let mut state = snapshot(&tx, run, i64::MAX)?;
    let expected = match &action {
        OwnerAction::Accept { expected_revision } | OwnerAction::Reject { expected_revision }
        | OwnerAction::Close { expected_revision, .. } | OwnerAction::Undo { expected_revision }
        | OwnerAction::ExpandGroup { expected_revision, .. } => *expected_revision,
    };
    anyhow::ensure!(state.revision == expected,
        DomainRefusalCode::UiRevisionConflict.signed(Some(run), "ui_revision_eq", state.revision, expected));
    let pending = state.pending.take();
    let turn = match &pending {
        Some(pending) => Some(pending.turn.clone()),
        None => tx.query_row(
            "SELECT turn FROM fact_metadata f JOIN events e USING(run,seq)
             WHERE f.run=? AND e.kind IN ('turn.reserved','turn.started') ORDER BY f.seq DESC LIMIT 1",
            [run], |row| row.get::<_, Option<String>>(0),
        ).optional()?.flatten(),
    };
    let turn_id = turn.as_deref().unwrap_or("");
    let change = match action {
        OwnerAction::Accept { .. } => pending.ok_or_else(|| {
            DomainRefusalCode::UiConfirmationMissing.required(Some(run), "ui_confirmation_exists")
        })?.action,
        OwnerAction::Reject { .. } => {
            anyhow::ensure!(pending.is_some(), DomainRefusalCode::UiConfirmationMissing.required(Some(run), "ui_confirmation_exists"));
            Action::Observe
        }
        OwnerAction::ExpandGroup { id, expanded, .. } => {
            let group = state.presentation.groups.iter_mut().find(|group| group.group_id() == &id)
                .ok_or_else(|| DomainRefusalCode::UnknownActivityGroup.required(Some(run), "agent_group_exists"))?;
            let ActivityGroup::Routine { expanded: previous, .. } = group else {
                anyhow::bail!("agent_group_must_be_routine")
            };
            *previous = expanded;
            state.undo_from = state.revision + 1;
            Action::Observe
        }
        OwnerAction::Undo { .. } => Action::Layout { expected_revision: expected, tiling: None },
        OwnerAction::Close { id, .. } => {
            let panel = state.presentation.panels.get(&id).ok_or_else(|| {
                DomainRefusalCode::InvalidViewState.required(Some(run), "agent_panel_exists")
            })?;
            let binding = format!("{}:{}", panel.source.as_str(), panel.view.as_str());
            // Closed IDs and bindings only need to be remembered for the current turn.
            state.closed.retain(|_, closed| closed == turn_id);
            state.closed.insert(id.clone(), turn_id.to_owned());
            state.closed.insert(binding, turn_id.to_owned());
            Action::Panel { expected_revision: expected, id, view: None }
        }
    };
    if !matches!(change, Action::Observe)
        && let Some(code) = transition(&tx, run, turn_id, &mut state, &change, true)?
    {
        let code = if code == ToolRefusalCode::UiUndoEmpty {
            DomainRefusalCode::ViewUndoEmpty
        } else {
            DomainRefusalCode::InvalidViewState
        };
        return Err(code.required(Some(run), "agent_ui_transition_allowed").into());
    }
    let cause: i64 = tx.query_row("SELECT max(seq) FROM events WHERE run=?", [run], |row| row.get(0))?;
    let revision = append_change(
        &tx, run, state, &change, cause,
        FactMetadata {
            actor: ActorRef::Owner,
            cause: CauseRef::System("agent_ui_owner"),
            subject: SubjectId::Run(run),
            turn: turn.as_deref(),
            kind_version: 1,
        },
    )?;
    tx.commit()?;
    crate::journal_reply::CommandReply::encoded(&Receipt { revision, pending: false })
}
