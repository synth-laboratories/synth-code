//! Owner-only subscription bindings. Native monitor state and receipts commit together.

#[path = "monitor_control_panel.rs"]
mod panel;
use panel::{PanelBinding, PanelPin};

use crate::domain_refusal::DomainRefusalCode as Refusal;
use crate::journal::{Request, append_explicit, identifier, validate_run_policy};
use crate::journal_reply::CommandReply;
use crate::monitors::store::{self, MonitorControlIdentity, MonitorRefusal};
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use anyhow::{Result, ensure};
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use serde_json::json;
use std::time::{SystemTime, UNIX_EPOCH};

/// Install the control table. SQLite cannot bind parameters in DDL, so the CHECK renders the
/// typed phases.
pub(crate) fn initialize(tx: &Transaction) -> Result<()> {
    let (active, paused, removed) = (Phase::Active.as_str(), Phase::Paused.as_str(), Phase::Removed.as_str());
    Ok(tx.execute_batch(&format!("
    CREATE TABLE IF NOT EXISTS monitor_control_operations(
        run TEXT NOT NULL REFERENCES runs(run),
        operation TEXT NOT NULL,
        subscription_id TEXT NOT NULL,
        monitor_id TEXT NOT NULL,
        panel_monitor_id TEXT,
        phase TEXT NOT NULL CHECK(phase IN ('{active}','{paused}','{removed}')),
        seq INTEGER NOT NULL,
        receipt TEXT NOT NULL,
        PRIMARY KEY(run,operation)
    );
    CREATE INDEX IF NOT EXISTS monitor_control_subscription
        ON monitor_control_operations(run,subscription_id,seq DESC);
    CREATE INDEX IF NOT EXISTS monitor_control_monitor
        ON monitor_control_operations(run,monitor_id,seq DESC);"))?)
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
struct Binding {
    subscription_id: String,
    monitor_id: String,
    owner_role: String,
    spec_revision: u64,
    spec_sha256: String,
}

impl Binding {
    fn identity(&self) -> MonitorControlIdentity {
        MonitorControlIdentity {
            monitor_id: self.monitor_id.clone(),
            owner_role: self.owner_role.clone(),
            spec_revision: self.spec_revision,
            spec_sha256: self.spec_sha256.clone(),
        }
    }
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
enum Action {
    Bind,
    Pause,
    Resume,
    Remove,
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
enum Phase {
    Active,
    Paused,
    Removed,
}

impl Phase {
    const fn as_str(self) -> &'static str {
        match self {
            Self::Active => "active",
            Self::Paused => "paused",
            Self::Removed => "removed",
        }
    }
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Control {
    binding: Binding,
    operation: String,
    action: Action,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    panel: Option<PanelPin>,
}

#[derive(Clone, Copy, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
enum PanelRelease {
    Released,
    NotOwned,
    SkippedIdentityChanged,
}

#[derive(Deserialize, Serialize)]
struct Receipt {
    run: String,
    binding: Binding,
    operation: String,
    action: Action,
    phase: Phase,
    seq: i64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    panel_release: Option<PanelRelease>,
}

#[derive(Deserialize, Serialize)]
struct Operation {
    receipt: Receipt,
    panel: Option<PanelBinding>,
    owns_panel_pause: bool,
}

fn latest(db: &Connection, run: &str, subscription_id: &str) -> Result<Option<Operation>> {
    let stored = db.query_row(
        "SELECT receipt FROM monitor_control_operations
         WHERE run=?1 AND subscription_id=?2 ORDER BY seq DESC LIMIT 1",
        params![run, subscription_id],
        |row| row.get::<_, String>(0),
    ).optional()?;
    stored.map(|raw| serde_json::from_str(&raw)).transpose().map_err(Into::into)
}

fn same_identity(current: &MonitorControlIdentity, expected: &MonitorControlIdentity) -> bool {
    current.monitor_id == expected.monitor_id
        && current.owner_role == expected.owner_role
        && current.spec_revision == expected.spec_revision
        && current.spec_sha256 == expected.spec_sha256
}

fn identity_matches(db: &Connection, run: &str, expected: &MonitorControlIdentity) -> Result<bool> {
    Ok(store::control_identity(db, run, &expected.monitor_id)?
        .is_some_and(|current| same_identity(&current, expected)))
}

pub(crate) fn status(db: &Connection, run: &str, subscription_id: &str) -> Result<CommandReply> {
    ensure!(identifier(subscription_id), Refusal::InvalidMonitorControl.required(Some(run), "subscription_id"));
    let receipt = latest(db, run, subscription_id)?;
    let Some(operation) = receipt else {
        return CommandReply::encoded(&json!({"run": run, "missing": true}));
    };
    let receipt = operation.receipt;
    if receipt.phase == Phase::Removed {
        return CommandReply::encoded(&receipt);
    }
    if !identity_matches(db, run, &receipt.binding.identity())? {
        return CommandReply::encoded(&json!({
            "run": run, "missing": true, "reason": "monitor_control_identity_changed",
        }));
    }
    // A closed (or closed and reopened) panel no longer pins the check: the owner's control
    // stays live on the check itself (09B), and the reply says the panel part ended.
    let panel_closed = match operation.panel {
        Some(panel) => !panel.still_matches(db, run)?,
        None => false,
    };
    let mut reply = json!({
        "run": run, "binding": receipt.binding, "phase": receipt.phase, "seq": receipt.seq,
    });
    if panel_closed {
        reply["panel_closed"] = json!(true);
    }
    CommandReply::encoded(&reply)
}

fn valid_monitor_id(id: &str) -> bool {
    !id.trim().is_empty() && id.len() <= 256 && !id.chars().any(char::is_control)
}

pub(crate) fn identity(db: &Connection, run: &str, monitor_id: &str) -> Result<CommandReply> {
    ensure!(valid_monitor_id(monitor_id), Refusal::InvalidMonitorControl.required(Some(run), "monitor_id"));
    let identity = store::control_identity(db, run, monitor_id)?;
    match identity {
        Some(identity) => CommandReply::encoded(&json!({
            "run": run,
            "monitor_id": identity.monitor_id,
            "owner_role": identity.owner_role,
            "spec_revision": identity.spec_revision,
            "spec_sha256": identity.spec_sha256,
        })),
        None => CommandReply::encoded(&json!({"run": run, "missing": true})),
    }
}

fn mutation_refusal(run: &str, refusal: MonitorRefusal) -> crate::fault::Refusal {
    let code = match refusal {
        MonitorRefusal::ControlIdentityChanged => Refusal::MonitorControlIdentityChanged,
        MonitorRefusal::NotFound => Refusal::MonitorControlMissing,
        _ => Refusal::MonitorControlConflict,
    };
    code.required(Some(run), "monitor_control_mutation")
}

fn claim_monitor_ids(db: &Connection, run: &str, primary: &str, panel: Option<&PanelBinding>) -> Result<()> {
    let stale = panel.map(|item| item.stale_monitor.monitor_id.as_str());
    ensure!(
        stale != Some(primary),
        Refusal::MonitorControlConflict.required(Some(run), "panel_monitor_is_primary")
    );
    ensure!(
        !monitor_claimed(db, run, primary, stale)?,
        Refusal::MonitorControlConflict.required(Some(run), "monitor_already_bound")
    );
    Ok(())
}

/// Check live claims by exact run and monitor ID under the caller's transaction.
pub(crate) fn monitor_claimed(
    db: &Connection,
    run: &str,
    monitor: &str,
    other: Option<&str>,
) -> Result<bool> {
    Ok(db.query_row(
        "SELECT EXISTS(SELECT 1 FROM monitor_control_operations op
         WHERE op.run=?1 AND op.phase<>?4
           AND (op.monitor_id IN (?2,?3) OR op.panel_monitor_id IN (?2,?3))
           AND op.seq=(SELECT MAX(newest.seq) FROM monitor_control_operations newest
                       WHERE newest.run=op.run AND newest.subscription_id=op.subscription_id))",
        params![run, monitor, other, Phase::Removed.as_str()],
        |row| row.get(0),
    )?)
}

fn panel_transition(
    tx: &Transaction,
    run: &str,
    control: &Control,
    panel: Option<&PanelBinding>,
    owned: bool,
    now_ms: u64,
) -> Result<(bool, Option<PanelRelease>, Option<i64>)> {
    let action = control.action;
    let Some(panel) = panel else { return Ok((false, None, None)); };
    if action == Action::Bind {
        return Ok((false, None, None));
    }
    if !panel.still_matches(tx, run)? {
        // 09B: the panel was closed (its monitors retired, each with `monitor.removed`), and an
        // undo may have restored its view. The owner's control still applies to the check
        // itself; there is no panel monitor left to pause, resume or end.
        let release = (action == Action::Remove).then_some(PanelRelease::SkippedIdentityChanged);
        return Ok((false, release, None));
    }
    if action == Action::Pause {
        let receipt = store::set_paused(tx, run, &panel.stale_monitor, true, now_ms)?
            .map_err(|error| mutation_refusal(run, error))?;
        return Ok((owned || receipt.changed, None, receipt.seq));
    }
    if action == Action::Remove && (owned || !independently_paused(tx, run, &panel.stale_monitor.monitor_id)?) {
        // The owner removed this automation. Retire only its still-matching, unshared panel.
        let ended = panel.end_monitors(tx, run, now_ms)?.map_err(|error| mutation_refusal(run, error))?;
        let [_, shape] = crate::agent_tools::panel::monitor_ids(&panel.pin.id);
        if store::load(tx, run, &shape)?.is_some() {
            return Ok((false, Some(PanelRelease::NotOwned), ended));
        }
        let id = engine_core::view_state::MountId::try_from(panel.pin.id.clone()).map_err(anyhow::Error::msg)?;
        crate::surface::view::project_side_panel(tx, run, engine_core::view_state::Change::Unmount { id })?;
        let cause = ended.ok_or_else(|| anyhow::anyhow!("panel_retirement_missing_cause"))?;
        let retired = append_explicit(
            tx, run, "panel.updated", cause,
            json!({"op": "retired", "panel_id": panel.pin.id, "call": control.operation,
                   "monitors": crate::agent_tools::panel::monitor_ids(&panel.pin.id)}),
            FactMetadata {
                actor: ActorRef::Owner, cause: CauseRef::System("monitor_control"),
                subject: SubjectId::Run(run), turn: None, kind_version: 1,
            },
        )?;
        return Ok((false, Some(PanelRelease::Released), Some(retired)));
    }
    if !owned {
        let release = (action == Action::Remove).then_some(PanelRelease::NotOwned);
        return Ok((false, release, None));
    }
    let release = store::set_paused(tx, run, &panel.stale_monitor, false, now_ms)?;
    match release {
        Ok(receipt) => Ok((false, (action == Action::Remove).then_some(PanelRelease::Released), receipt.seq)),
        Err(MonitorRefusal::NotFound | MonitorRefusal::ControlIdentityChanged)
            if action == Action::Remove => Ok((false, Some(PanelRelease::SkippedIdentityChanged), None)),
        Err(error) => Err(mutation_refusal(run, error).into()),
    }
}

/// The owner's control, applied; a typed refusal is also journaled as `monitor.control.refused`
/// (09B qjd39: the owner saw "Pause refused" and the journal had nothing).
pub(crate) fn apply(db: &mut Connection, request: &Request, control: &Control) -> Result<CommandReply> {
    let error = match apply_control(db, request, control) {
        Ok(reply) => return Ok(reply),
        Err(error) => error,
    };
    let Some(refusal) = error.downcast_ref::<crate::fault::Refusal>() else { return Err(error) };
    let (code, check) = (serde_json::to_value(&refusal.code)?, refusal.failed_check);
    match record_refusal(db, request.run.as_str(), control, &code, check) {
        Ok(()) => Err(error),
        Err(unjournaled) => Err(error.context(format!("monitor_control_refusal_unjournaled: {unjournaled:#}"))),
    }
}

pub(crate) const REFUSED_KIND: &str = "monitor.control.refused";

fn record_refusal(db: &mut Connection, run: &str, control: &Control, code: &serde_json::Value, check: &str) -> Result<()> {
    let tx = db.transaction()?;
    let exists: bool = tx.query_row("SELECT EXISTS(SELECT 1 FROM runs WHERE run=?1)", [run], |row| row.get(0))?;
    if !exists {
        return Ok(()); // no run to hold the fact
    }
    let cause: i64 = tx.query_row("SELECT coalesce(max(seq),0) FROM events WHERE run=?1", [run], |row| row.get(0))?;
    append_explicit(
        &tx, run, REFUSED_KIND, cause,
        json!({"action": control.action, "monitor_id": control.binding.monitor_id,
               "subscription_id": control.binding.subscription_id, "operation": control.operation,
               "code": code, "check": check, "actor": "owner"}),
        FactMetadata {
            actor: ActorRef::Owner, cause: CauseRef::System("monitor_control"),
            subject: SubjectId::Run(run), turn: None, kind_version: 1,
        },
    )?;
    tx.commit()?;
    Ok(())
}

fn apply_control(
    db: &mut Connection,
    request: &Request,
    control: &Control,
) -> Result<CommandReply> {
    let run = request.run.as_str();
    let binding = &control.binding;
    ensure!(
        identifier(&binding.subscription_id)
            && valid_monitor_id(&binding.monitor_id)
            && !binding.owner_role.is_empty()
            && binding.owner_role.len() <= 96
            && valid_sha256(&binding.spec_sha256)
            && identifier(&control.operation),
        Refusal::InvalidMonitorControl.required(Some(run), "monitor_control_payload")
    );
    if let Some(panel) = &control.panel {
        ensure!(
            control.action == Action::Bind
                && valid_monitor_id(&panel.id)
                && valid_monitor_id(&panel.source)
                && valid_monitor_id(&panel.view)
                && valid_sha256(&panel.registration_sha256),
            Refusal::InvalidMonitorControl.required(Some(run), "monitor_control_panel_pin")
        );
    }
    let tx = db.transaction()?;
    let replay = tx.query_row(
        "SELECT receipt FROM monitor_control_operations WHERE run=?1 AND operation=?2",
        params![run, control.operation],
        |row| row.get::<_, String>(0),
    ).optional()?;
    if let Some(raw) = replay {
        let operation: Operation = serde_json::from_str(&raw)?;
        let receipt = operation.receipt;
        let saved_pin = operation.panel.as_ref().map(|panel| &panel.pin);
        ensure!(
            &receipt.binding == binding
                && receipt.action == control.action
                && (receipt.action != Action::Bind || saved_pin == control.panel.as_ref()),
            Refusal::MonitorControlConflict.required(Some(run), "monitor_control_operation_replay")
        );
        return CommandReply::encoded(&receipt);
    }

    validate_run_policy(&tx, request)?;
    let previous = latest(&tx, run, &binding.subscription_id)?;
    let (cause, panel, owned) = match (control.action, previous) {
        (Action::Bind, None) => {
            let panel = control.panel.as_ref().map(|pin| -> Result<PanelBinding> {
                PanelBinding::resolve(&tx, run, pin)?.ok_or_else(|| {
                    Refusal::MonitorControlIdentityChanged.required(Some(run), "monitor_control_panel")
                }.into())
            }).transpose()?;
            claim_monitor_ids(&tx, run, &binding.monitor_id, panel.as_ref())?;
            (1, panel, false) // run.started is the first fact of an existing run
        }
        (Action::Bind, Some(_)) => {
            return Err(Refusal::MonitorControlConflict.required(Some(run), "subscription_already_bound").into());
        }
        (_, Some(previous)) => {
            ensure!(
                &previous.receipt.binding == binding && previous.receipt.phase != Phase::Removed,
                Refusal::MonitorControlConflict.required(Some(run), "monitor_control_binding")
            );
            (previous.receipt.seq, previous.panel, previous.owns_panel_pause)
        }
        (_, None) => {
            return Err(Refusal::MonitorControlMissing.required(Some(run), "monitor_control_binding").into());
        }
    };

    let expected = binding.identity();
    let Some(current) = store::control_identity(&tx, run, &binding.monitor_id)? else {
        return Err(Refusal::MonitorControlMissing.required(Some(run), "monitor_control_identity").into());
    };
    ensure!(
        same_identity(&current, &expected),
        Refusal::MonitorControlIdentityChanged.required(Some(run), "monitor_control_identity")
    );

    let observed_at_ms = u64::try_from(SystemTime::now().duration_since(UNIX_EPOCH)?.as_millis())?;
    let (phase, mutation) = match control.action {
        Action::Bind => (Phase::Active, None),
        Action::Pause => (Phase::Paused, Some(store::set_paused(&tx, run, &expected, true, observed_at_ms)?)),
        Action::Resume => (Phase::Active, Some(store::set_paused(&tx, run, &expected, false, observed_at_ms)?)),
        Action::Remove => (Phase::Removed, Some(store::remove_controlled(&tx, run, &expected, observed_at_ms)?)),
    };
    let mutation_cause = mutation.transpose()
        .map_err(|error| mutation_refusal(run, error))?
        .and_then(|receipt| receipt.seq);
    let (owns_panel_pause, panel_release, panel_cause) =
        panel_transition(&tx, run, control, panel.as_ref(), owned, observed_at_ms)?;
    let seq = append_explicit(
        &tx, run, "monitor.control", panel_cause.or(mutation_cause).unwrap_or(cause),
        json!({"action": control.action, "phase": phase, "actor": "owner",
               "monitor_id": binding.monitor_id,
               "summary": format!(
                   "owner {} {}", past_tense(control.action),
                   crate::side_digest::owner_controls::display_name(&binding.monitor_id),
               )}),
        FactMetadata {
            actor: ActorRef::Owner,
            cause: CauseRef::System("monitor_control"),
            subject: SubjectId::Run(run),
            turn: None,
            kind_version: 1,
        },
    )?;
    let operation = Operation {
        receipt: Receipt {
            run: run.to_owned(),
            binding: binding.clone(),
            operation: control.operation.clone(),
            action: control.action,
            phase,
            seq,
            panel_release,
        },
        panel,
        owns_panel_pause,
    };
    let stale = operation.panel.as_ref().map(|panel| panel.stale_monitor.monitor_id.as_str());
    tx.execute(
        "INSERT INTO monitor_control_operations
         (run,operation,subscription_id,monitor_id,panel_monitor_id,phase,seq,receipt)
         VALUES(?1,?2,?3,?4,?5,?6,?7,?8)",
        params![
            run, control.operation, binding.subscription_id, binding.monitor_id, stale,
            phase.as_str(), seq, serde_json::to_string(&operation)?,
        ],
    )?;
    tx.commit()?;
    CommandReply::encoded(&operation.receipt)
}

fn independently_paused(tx: &Transaction, run: &str, monitor: &str) -> Result<bool> {
    Ok(tx.query_row(
        "SELECT coalesce((SELECT paused FROM monitor_control_v1 WHERE run=?1 AND id=?2),0)",
        params![run, monitor],
        |row| row.get(0),
    )?)
}

fn past_tense(action: Action) -> &'static str {
    match action {
        Action::Bind => "bound",
        Action::Pause => "paused",
        Action::Resume => "resumed",
        Action::Remove => "removed",
    }
}

fn valid_sha256(value: &str) -> bool {
    value.len() == 64 && value.bytes().all(|byte| byte.is_ascii_hexdigit())
}
