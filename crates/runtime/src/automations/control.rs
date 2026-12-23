//! The owner's controls: `automation.control` and `automation.link`. Neither needs a card, since
//! the owner asks. A control carries its own operation key; sending the key again returns the
//! saved receipt, so a lost reply is settled by asking once more.
use anyhow::{Result, ensure};
use engine_core::limits::AUTOMATION_PANEL_LABEL_CHARS_MAX;
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use serde_json::value::RawValue;

use super::model::{Definition, PanelCheck};
use super::projection::State;
use super::store::{self, Automation, Cause, Change, Entry, Key, Phase, Progress};
use super::tick;
use crate::domain_refusal::DomainRefusalCode as Refusal;
use crate::journal::{Request, identifier, validate_run_policy};
use crate::journal_reply::CommandReply;
use crate::monitors::model::Monitor;
use crate::monitors::store::{self as monitors, MonitorControlIdentity, MonitorRefusal};
use crate::set_aside::RowKind;
use crate::wakes::Pass;

/// The owner of an automation's monitor: no agent's name, so no agent can edit it.
const MONITOR_OWNER: &str = "automation";

#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Action {
    Pause,
    Resume,
    RunNow,
    Cancel,
    Remove,
}

impl Action {
    pub(crate) const ALL: [Self; 5] = [Self::Pause, Self::Resume, Self::RunNow, Self::Cancel, Self::Remove];
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Control {
    automation_id: String,
    revision: u32,
    action: Action,
    operation: String,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Link {
    automation_id: String,
    label: String,
    source_id: String,
    view_id: String,
    panel_id: String,
    monitor: Option<MonitorControlIdentity>,
    operation: String,
}

#[derive(Clone, Copy, Debug, Serialize)]
#[serde(rename_all = "snake_case")]
enum Done {
    Link,
    #[serde(untagged)]
    Control(Action),
}

#[derive(Debug, Serialize)]
struct Receipt<'a> {
    run: &'a str,
    automation_id: &'a str,
    revision: u32,
    action: Done,
    operation: &'a str,
    state: State,
    seq: i64,
}

/// Whether the owner may take `action` on `item` now, and the refusal when not.
pub(crate) fn permitted(item: &Automation, action: Action) -> Result<(), Refusal> {
    let runs_once = matches!(item.definition, Definition::StateMachine { .. } | Definition::Dag { .. });
    match (action, item.phase) {
        (_, Phase::Removed) => Err(Refusal::AutomationNotFound),
        (Action::Remove, _) => Ok(()),
        (_, Phase::Done | Phase::Failed | Phase::Cancelled) => Err(Refusal::AutomationAlreadyFinished),
        (Action::Pause, Phase::Active) | (Action::Resume, Phase::Paused) => Ok(()),
        (Action::Pause, Phase::Paused) => Err(Refusal::AutomationAlreadyPaused),
        (Action::Resume, Phase::Active) => Err(Refusal::AutomationAlreadyActive),
        (Action::RunNow, _) if runs_once || matches!(item.definition, Definition::Panel { .. }) => {
            Err(Refusal::AutomationRunNowUnavailable)
        }
        (Action::RunNow, _) => Ok(()),
        (Action::Cancel, _) if runs_once => Ok(()),
        (Action::Cancel, _) => Err(Refusal::AutomationCancelUnavailable),
    }
}

/// Whether the owner may take `action` on an automation that cannot be read.
pub(crate) fn unreadable_permits(action: Action) -> Result<(), Refusal> {
    match action {
        Action::Remove => Ok(()),
        Action::Pause | Action::Resume | Action::RunNow | Action::Cancel => Err(Refusal::AutomationUnreadable),
    }
}

/// End an automation that cannot be read, with what its key finds: its commands that have not
/// started, its wakes that no turn has read, and its own monitor.
fn remove_unreadable(tx: &Transaction<'_>, key: &Key, cause: Cause, observed_ms: i64) -> Result<i64> {
    super::jobs::withdraw_revision(tx, &key.run, &key.id, key.revision)?;
    let wake = tick::wake_key(&key.id);
    for role in crate::input_queue::roles_with_queued_wake(tx, &key.run, &wake)? {
        crate::input_queue::supersede_queued_wakes(tx, &key.run, &role, &wake)?;
    }
    end_monitor(tx, &key.run, &tick::monitor_id(&key.id))?;
    store::remove_unreadable(tx, key)?;
    crate::set_aside::forget(tx, key.row(RowKind::Automation))?;
    store::record_for(tx, key, &Entry::new(Change::Removed, cause), observed_ms)?
        .ok_or_else(|| anyhow::anyhow!("automation_control_repeated"))
}

/// Make a permitted change of phase, with everything that hangs on it. Returns its fact.
pub(crate) fn change(tx: &Transaction<'_>, item: &mut Automation, action: Action, cause: Cause, observed_ms: i64) -> Result<i64> {
    let entry = Entry::new(
        match action {
            Action::Pause => Change::Paused,
            Action::Resume => Change::Resumed,
            Action::Cancel => Change::Cancelled,
            Action::Remove => Change::Removed,
            Action::RunNow => Change::Transitioned,
        },
        cause,
    );
    match action {
        Action::Pause => {
            item.phase = Phase::Paused;
            item.next_run_ms = None;
            item.reason = None;
        }
        Action::Resume => {
            item.phase = Phase::Active;
            // Due times and events that passed while it was paused are not made up.
            item.next_run_ms = tick::first_due(&item.definition, observed_ms)
                .map_err(|cause| Refusal::AutomationScheduleUnavailable.required(Some(&item.run), cause))?;
            item.cursor = store::head(tx, &item.run)?;
        }
        Action::Cancel | Action::Remove => {
            item.phase = if action == Action::Cancel { Phase::Cancelled } else { Phase::Removed };
            item.next_run_ms = None;
            super::jobs::withdraw(tx, item)?;
        }
        Action::RunNow => {}
    }
    if action != Action::RunNow {
        if action != Action::Resume {
            withdraw_wakes(tx, item)?;
        }
        match action {
            Action::Remove => match &item.definition {
                Definition::Panel { panel_id, .. } => retire_panel(tx, item, panel_id, observed_ms)?,
                _ => remove_monitor(tx, item)?,
            },
            _ => pause_monitors(tx, item, action != Action::Resume, observed_ms)?,
        }
        store::save(tx, item)?;
    }
    let seq = store::record(tx, item, &entry, observed_ms)?.ok_or_else(|| anyhow::anyhow!("automation_control_repeated"))?;
    if action == Action::RunNow
        && let [then] = item.definition.actions().as_slice()
    {
        tick::act(tx, item, then, seq, &entry.cause, None, observed_ms, &mut Pass::default())?;
    }
    Ok(seq)
}

/// Whether `wake` is the wake of an automation that the owner has paused, cancelled or removed since.
pub(crate) fn withdrawn(tx: &Transaction<'_>, run: &str, wake: &str) -> Result<bool> {
    let Some(id) = wake.strip_prefix(tick::MONITOR_PREFIX) else { return Ok(false) };
    Ok(match store::find(tx, run, id)? {
        Some(Ok(item)) => matches!(item.phase, Phase::Paused | Phase::Cancelled | Phase::Removed),
        Some(Err(unreadable)) => unreadable.key.removed,
        None => true,
    })
}

/// Drop wakes this automation queued that no turn has started yet.
pub(crate) fn withdraw_wakes(tx: &Transaction<'_>, item: &Automation) -> Result<()> {
    for action in item.definition.actions() {
        if let super::model::Action::Wake { role, .. } = action {
            crate::input_queue::supersede_queued_wakes(tx, &item.run, role, &tick::wake_key(&item.id))?;
        }
    }
    Ok(())
}

pub(crate) fn create_monitor(tx: &Transaction<'_>, item: &Automation) -> Result<Result<(), MonitorRefusal>> {
    let Some(spec) = item.definition.monitor() else { return Ok(Ok(())) };
    monitors::create(tx, &item.run, &Monitor { id: tick::monitor_id(&item.id), owner_role: MONITOR_OWNER.to_owned(), spec })
}

/// End the monitor an automation watches with. One already gone is not an error here.
pub(crate) fn remove_monitor(tx: &Transaction<'_>, item: &Automation) -> Result<()> {
    for id in monitor_ids(item) {
        end_monitor(tx, &item.run, &id)?;
    }
    Ok(())
}

fn end_monitor(tx: &Transaction<'_>, run: &str, id: &str) -> Result<()> {
    match monitors::delete(tx, run, MONITOR_OWNER, true, id)? {
        Ok(()) | Err(MonitorRefusal::NotFound) => Ok(()),
        Err(refusal) => anyhow::bail!("automation_monitor_not_removed: {refusal:?}"),
    }
}

/// End a panel the owner removed, and the check bound to it, so neither outlives its row.
fn retire_panel(tx: &Transaction<'_>, item: &Automation, panel_id: &str, observed_ms: i64) -> Result<()> {
    for id in monitor_ids(item) {
        // The agent that made this check is told the owner ended it (`monitor.removed`).
        let Some(identity) = monitors::control_identity(tx, &item.run, &id)? else { continue };
        if let Err(refusal) = monitors::remove_controlled(tx, &item.run, &identity, u64::try_from(observed_ms)?)? {
            anyhow::bail!("automation_monitor_not_removed: {refusal:?}");
        }
    }
    crate::agent_tools::panel::retire_for_owner(tx, &item.run, panel_id)
}

fn monitor_ids(item: &Automation) -> Vec<String> {
    match &item.definition {
        Definition::Check { .. } => vec![tick::monitor_id(&item.id)],
        Definition::Panel { check: Some(check), .. } => vec![check.monitor_id.clone()],
        _ => Vec::new(),
    }
}

fn pause_monitors(tx: &Transaction<'_>, item: &Automation, paused: bool, observed_ms: i64) -> Result<()> {
    let mut ids = monitor_ids(item);
    if let Definition::Panel { panel_id, .. } = &item.definition {
        ids.extend(crate::agent_tools::panel::monitor_ids(panel_id));
    }
    let at = u64::try_from(observed_ms)?;
    for id in ids {
        let Some(identity) = monitors::control_identity(tx, &item.run, &id)? else { continue };
        if let Err(refusal) = monitors::set_paused(tx, &item.run, &identity, paused, at)? {
            anyhow::bail!("automation_monitor_not_paused: {refusal:?}");
        }
    }
    Ok(())
}

/// Commit one owner control, or replay the receipt its operation key already has.
pub(crate) fn apply(db: &mut Connection, request: &Request, control: &Control, observed_ms: i64) -> Result<CommandReply> {
    let run = request.run.as_str();
    ensure!(
        identifier(&control.automation_id) && identifier(&control.operation),
        Refusal::AutomationControlInvalid.required(Some(run), "automation_control_payload")
    );
    let tx = db.transaction()?;
    if let Some(saved) = replay(&tx, run, &control.operation, control)? {
        return Ok(CommandReply::Encoded(saved));
    }
    validate_run_policy(&tx, request)?;
    let key = store::key(&tx, run, &control.automation_id)?
        .filter(|key| !key.removed)
        .ok_or_else(|| Refusal::AutomationNotFound.required(Some(run), "automation_exists"))?;
    ensure!(
        key.revision == control.revision,
        Refusal::AutomationRevisionChanged.required(Some(run), "automation_revision_eq")
    );
    let Some(Ok(mut item)) = store::read(&tx, &key)? else {
        unreadable_permits(control.action).map_err(|code| code.required(Some(run), "automation_readable"))?;
        let cause = Cause::Owner { operation: control.operation.clone() };
        let seq = remove_unreadable(&tx, &key, cause, observed_ms)?;
        let reply = keep(&tx, &key, State::Removed, control, &control.operation, Done::Control(control.action), seq)?;
        tx.commit()?;
        return Ok(CommandReply::Encoded(reply));
    };
    permitted(&item, control.action).map_err(|code| code.required(Some(run), "automation_allows_control"))?;
    let operation = control.operation.clone();
    let cause = if control.action == Action::RunNow { Cause::RunNow { operation } } else { Cause::Owner { operation } };
    let seq = change(&tx, &mut item, control.action, cause, observed_ms)?;
    let state = super::projection::state(&tx, &item, observed_ms)?.0;
    let reply = keep(&tx, &item.key(), state, control, &control.operation, Done::Control(control.action), seq)?;
    tx.commit()?;
    Ok(CommandReply::Encoded(reply))
}

/// Put a live view the owner keeps, and the check bound to it, on the automation list.
pub(crate) fn link(db: &mut Connection, request: &Request, link: &Link, observed_ms: i64) -> Result<CommandReply> {
    let run = request.run.as_str();
    let named = |value: &str| !value.trim().is_empty() && value.len() <= 256 && !value.chars().any(char::is_control);
    ensure!(
        identifier(&link.automation_id) && identifier(&link.operation)
            && named(&link.source_id) && named(&link.view_id) && named(&link.panel_id)
            && named(&link.label) && link.label.chars().count() <= AUTOMATION_PANEL_LABEL_CHARS_MAX,
        Refusal::AutomationControlInvalid.required(Some(run), "automation_link_payload")
    );
    let tx = db.transaction()?;
    if let Some(saved) = replay(&tx, run, &link.operation, link)? {
        return Ok(CommandReply::Encoded(saved));
    }
    validate_run_policy(&tx, request)?;
    let stored = store::key(&tx, run, &link.automation_id)?;
    ensure!(
        stored.as_ref().is_none_or(|key| key.removed),
        Refusal::AutomationIdInUse.required(Some(run), "automation_id_unused")
    );
    // Removing a row ends its panel, so two rows on one panel would end each other's.
    for key in store::present(&tx, run)? {
        let linked = matches!(
            store::read(&tx, &key)?,
            Some(Ok(Automation { definition: Definition::Panel { panel_id, .. }, .. })) if panel_id == link.panel_id
        );
        ensure!(!linked, Refusal::AutomationPanelAlreadyLinked.required(Some(run), "automation_panel_unlinked"));
    }
    if let Some(pin) = &link.monitor {
        ensure!(
            monitors::control_identity(&tx, run, &pin.monitor_id)?.as_ref() == Some(pin),
            Refusal::MonitorControlIdentityChanged.required(Some(run), "automation_link_monitor")
        );
    }
    let item = Automation {
        run: run.to_owned(),
        id: link.automation_id.clone(),
        revision: stored.map_or(1, |key| key.revision + 1),
        label: link.label.clone(),
        owner_role: "owner".to_owned(),
        definition: Definition::Panel {
            source: link.source_id.clone(),
            view: link.view_id.clone(),
            panel_id: link.panel_id.clone(),
            check: link.monitor.as_ref().map(|pin| PanelCheck { monitor_id: pin.monitor_id.clone() }),
        },
        phase: Phase::Active,
        reason: None,
        progress: Progress::None,
        cursor: store::head(&tx, run)?,
        next_run_ms: None,
        last_checked_ms: None,
    };
    store::save(&tx, &item)?;
    let entry = Entry::new(Change::Deployed, Cause::Owner { operation: link.operation.clone() });
    let seq = store::record(&tx, &item, &entry, observed_ms)?.ok_or_else(|| anyhow::anyhow!("automation_link_repeated"))?;
    let state = super::projection::state(&tx, &item, observed_ms)?.0;
    let reply = keep(&tx, &item.key(), state, link, &link.operation, Done::Link, seq)?;
    tx.commit()?;
    Ok(CommandReply::Encoded(reply))
}

fn replay(tx: &Transaction<'_>, run: &str, operation: &str, request: &impl Serialize) -> Result<Option<Box<RawValue>>> {
    let saved: Option<(String, String)> = tx
        .query_row(
            "SELECT request,receipt FROM automation_operations_v1 WHERE run=?1 AND operation=?2",
            params![run, operation],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?;
    let Some((asked, receipt)) = saved else { return Ok(None) };
    ensure!(
        asked == serde_json::to_string(request)?,
        Refusal::AutomationOperationConflict.required(Some(run), "automation_operation_replay")
    );
    Ok(Some(RawValue::from_string(receipt)?))
}

fn keep(
    tx: &Transaction<'_>, item: &Key, state: State, request: &impl Serialize, operation: &str, action: Done, seq: i64,
) -> Result<Box<RawValue>> {
    let receipt = serde_json::value::to_raw_value(&Receipt {
        run: &item.run,
        automation_id: &item.id,
        revision: item.revision,
        action,
        operation,
        state,
        seq,
    })?;
    tx.execute(
        "INSERT INTO automation_operations_v1(run,operation,request,receipt) VALUES(?1,?2,?3,?4)",
        params![item.run, operation, serde_json::to_string(request)?, receipt.get()],
    )?;
    Ok(receipt)
}
