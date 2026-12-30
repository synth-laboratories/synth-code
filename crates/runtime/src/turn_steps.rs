//! The journaled Temper step state machine: one row per `(run, turn, step)`.
//!
//! Contract: `docs/engine-v2/TEMPER_TOOL_LOOP.md` sections 1 and 5. Every boundary between
//! "model asked" and "effect performed" is a committed row plus a journal fact, so a restart
//! rebuilds the next action and the next request from SQLite alone. These are pure transaction
//! functions; the step loop in `turn_actor.rs` (lane L1b) is the caller.
#![cfg_attr(not(test), allow(dead_code))]

use crate::adapter_frames::{CommandAction, Tool, ToolOutcome};
use crate::command_result::JobState;
use crate::journal::append_explicit;
use crate::turn_facts::{AdapterFact, TurnFacts};
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use anyhow::{Context, Result, ensure};
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use serde_json::value::RawValue;
use sha2::{Digest, Sha256};
use std::fmt;

/// `turn_steps.state`: a step is requested, then answered, then closed.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum StepState {
    Requested,
    Answered,
    Closed,
}

impl StepState {
    pub(crate) const fn as_str(self) -> &'static str {
        match self {
            Self::Requested => "requested",
            Self::Answered => "answered",
            Self::Closed => "closed",
        }
    }
}

/// `turn_step_calls.state`: a call is pending, may wait for approval, then settles.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum CallState {
    Pending,
    AwaitingApproval,
    Settled,
}

impl CallState {
    pub(crate) const fn as_str(self) -> &'static str {
        match self {
            Self::Pending => "pending",
            Self::AwaitingApproval => "awaiting_approval",
            Self::Settled => "settled",
        }
    }
}

/// Install the step tables. SQLite cannot bind parameters in DDL, so the CHECK constraints
/// render the typed states.
pub(crate) fn initialize(tx: &Transaction<'_>) -> Result<()> {
    let (requested, answered, closed) =
        (StepState::Requested.as_str(), StepState::Answered.as_str(), StepState::Closed.as_str());
    let (pending, awaiting, settled) = (
        CallState::Pending.as_str(),
        CallState::AwaitingApproval.as_str(),
        CallState::Settled.as_str(),
    );
    tx.execute_batch(&format!("
CREATE TABLE IF NOT EXISTS turn_steps(
    run TEXT NOT NULL,
    turn TEXT NOT NULL,
    step INTEGER NOT NULL CHECK(step >= 0),
    request_digest TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('{requested}','{answered}','{closed}')),
    requested_seq INTEGER NOT NULL,
    answered_seq INTEGER,
    receipt TEXT,
    messages TEXT,
    PRIMARY KEY(run,turn,step)
);
CREATE TABLE IF NOT EXISTS turn_step_calls(
    run TEXT NOT NULL,
    turn TEXT NOT NULL,
    step INTEGER NOT NULL,
    ordinal INTEGER NOT NULL,
    call_id TEXT NOT NULL,
    name TEXT NOT NULL,
    arguments TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('{pending}','{awaiting}','{settled}')),
    effect_id TEXT,
    output TEXT,
    PRIMARY KEY(run,turn,step,call_id),
    UNIQUE(run,turn,step,ordinal),
    FOREIGN KEY(run,turn,step) REFERENCES turn_steps(run,turn,step)
);
CREATE INDEX IF NOT EXISTS turn_step_calls_open ON turn_step_calls(state,run,effect_id)
    WHERE state <> '{settled}';
CREATE TABLE IF NOT EXISTS step_namespace(
    id INTEGER PRIMARY KEY CHECK(id = 1),
    journal TEXT NOT NULL CHECK(length(journal) = 32)
);
INSERT OR IGNORE INTO step_namespace(id,journal) VALUES(1,lower(hex(randomblob(16))));"))?;
    Ok(())
}

pub(crate) const STEP_REQUESTED: &str = "step.requested";
pub(crate) const STEP_ANSWERED: &str = "step.answered";
pub(crate) const STEP_CLOSED: &str = "step.closed";
pub(crate) const TOOL_APPROVAL_PENDING: &str = "tool.approval_pending";
/// The `turn_step_calls.state` of a call whose effect waits for approval.
pub(crate) const CALL_AWAITING_APPROVAL: &str = CallState::AwaitingApproval.as_str();
/// The `turn_step_calls.state` of a call whose output the journal holds.
pub(crate) const CALL_SETTLED: &str = CallState::Settled.as_str();
pub(crate) const TOOL_SETTLED: &str = "tool.settled";

/// Typed step-loop faults; each is a stable wire code plus the step it names.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum StepFaultCode {
    /// A replayed request's digest differs from the journaled one; it is never sent.
    RequestDrift,
    /// A step was requested before the previous step closed, or out of sequence.
    OutOfOrder,
    /// A transition named a step or call the journal does not hold in the required state.
    StateInvalid,
}

impl StepFaultCode {
    pub(crate) fn label(self) -> &'static str {
        match self {
            Self::RequestDrift => "step_request_drift",
            Self::OutOfOrder => "step_out_of_order",
            Self::StateInvalid => "step_state_invalid",
        }
    }
}

#[derive(Debug, PartialEq, Eq)]
pub(crate) struct StepFault {
    pub(crate) code: StepFaultCode,
    pub(crate) run: String,
    pub(crate) turn: String,
    pub(crate) step: u32,
    pub(crate) cause: String,
}

impl fmt::Display for StepFault {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(
            f,
            "{} service=temper stage=turn_steps run={} turn={} step={} cause={}",
            self.code.label(),
            self.run,
            self.turn,
            self.step,
            self.cause
        )
    }
}

impl std::error::Error for StepFault {}

/// The address of one step.
#[derive(Clone, Copy, Debug)]
pub(crate) struct StepKey<'a> {
    pub(crate) run: &'a str,
    pub(crate) turn: &'a str,
    pub(crate) step: u32,
}

impl StepKey<'_> {
    /// `<journal>/<run>/<turn>`: the step request identity (contract section 2), the
    /// Shoal identity and effect-id namespace. The one source: the request
    /// builder and the journaled `idempotency_key` both derive from it.
    ///
    /// `<journal>` is this journal's `step_namespace` id, minted once when the schema
    /// is applied and persisted with the journal, so run names and engine turn ids
    /// (`main`, `node-<seq>`) that repeat across state directories never share a Shoal
    /// key, while a reopened or recovered journal re-derives the same one. A turn whose
    /// step 0 was journaled before the namespace existed keeps the legacy `<run>/<turn>`,
    /// so its replayed request and effect ids stay byte-identical.
    pub(crate) fn identity(&self, db: &Connection) -> Result<String> {
        let legacy = format!("{}/{}", self.run, self.turn);
        let step0: Option<String> = db
            .query_row(
                "SELECT idempotency_key FROM turn_steps WHERE run=? AND turn=? AND step=0",
                params![self.run, self.turn],
                |row| row.get(0),
            )
            .optional()?;
        if step0.is_some_and(|key| key == idempotency_key(&legacy, 0)) {
            return Ok(legacy);
        }
        Ok(format!("{}/{legacy}", journal_namespace(db)?))
    }

    fn fault(&self, code: StepFaultCode, cause: impl Into<String>) -> anyhow::Error {
        anyhow::Error::new(StepFault {
            code,
            run: self.run.to_owned(),
            turn: self.turn.to_owned(),
            step: self.step,
            cause: cause.into(),
        })
    }

    fn metadata<'a>(&'a self, subject: SubjectId<'a>) -> FactMetadata<'a> {
        FactMetadata {
            actor: ActorRef::Engine,
            cause: CauseRef::Turn(self.turn),
            subject,
            turn: Some(self.turn),
            kind_version: 1,
        }
    }
}

/// This journal's `step_namespace` id: the `<journal>` prefix of every Shoal request
/// identity, stepped (`StepKey::identity`) and single-shot (`roles::request_identity`).
pub(crate) fn journal_namespace(db: &Connection) -> Result<String> {
    Ok(db.query_row("SELECT journal FROM step_namespace WHERE id=1", [], |row| row.get(0))?)
}

/// `sha256(identity + "\x1f" + step)`; equals `shoal.py`'s step idempotency key.
pub(crate) fn idempotency_key(identity: &str, step: u32) -> String {
    hex(format!("{identity}\x1f{step}").as_bytes())
}

/// `sha256` of the canonical (sorted-key) request JSON.
pub(crate) fn request_digest(request: &RawValue) -> Result<String> {
    Ok(hex(crate::provider_receipt::canonical(&request)?.get().as_bytes()))
}

fn hex(bytes: &[u8]) -> String {
    format!("{:x}", Sha256::digest(bytes))
}

/// One `function_call` from a step receipt, as journaled.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub(crate) struct StepCall {
    pub(crate) call_id: String,
    pub(crate) name: String,
    pub(crate) arguments: String,
}

/// The journaled request of one step.
#[derive(Debug, PartialEq, Eq)]
pub(crate) struct Requested {
    pub(crate) idempotency_key: String,
    pub(crate) request_digest: String,
    /// The `step.requested` fact sequence.
    pub(crate) seq: i64,
    /// True when the step was already journaled: the caller re-sends under the same key.
    pub(crate) replayed: bool,
}

/// The journaled answer of one step.
#[derive(Debug, PartialEq, Eq)]
pub(crate) struct Answered {
    /// The `step.answered` sequence: the `StepContext::cause` for every dispatch of this step,
    /// identical on replay so `propose` recognizes a replayed effect.
    pub(crate) cause: i64,
    pub(crate) replayed: bool,
}

/// Project real workspace calls through the same durable tool history used by the terminal.
/// `provider` is the turn's own: the facts name who asked for the calls.
pub(crate) fn record_workspace_tools_started(
    tx: &Transaction, key: &StepKey<'_>, provider: &str, role: &str, reservation: i64, calls: &[StepCall],
) -> Result<()> {
    let facts = TurnFacts { tx, run: key.run, turn: key.turn, reservation, provider, role };
    for call in calls {
        let (kind, target) = match call.name.as_str() {
            crate::core_plugin::DISCOVER | crate::core_plugin::READ => {
                // Plugin calls run through the bridge host phase, but read as tools like any other.
                ("mcp", crate::core_plugin::transcript_target(&call.name, &call.arguments))
            }
            name if crate::mcp_bridge::is_bridge_tool(name) => { // lane:mcpbridge
                ("mcp", crate::mcp_bridge::transcript_target(name, &call.arguments))
            }
            name => crate::tool_rows::display(name, &call.arguments),
        };
        // Older providers may use a call identity the transcript cannot display.
        // Leave the step receipt and dispatch unchanged in that case.
        if !crate::adapter_frames::identity(&call.call_id) {
            continue;
        }
        let mut tool = workspace_tool(&call.call_id, kind, &target);
        tool.actions = named_file(&call.arguments).into_iter().collect();
        facts.adapter_update(AdapterFact::ToolStarted(tool))?;
    }
    Ok(())
}

#[derive(Deserialize)]
struct CallFileArg {
    #[serde(alias = "file", alias = "file_path", alias = "target_file")]
    path: String,
}

/// The file a call's own arguments name. The start fact carries it because a client that
/// attaches later replays tool facts, never `step.answered` (q6149c23 05B: `Read file` lost its name).
fn named_file(arguments: &str) -> Option<CommandAction> {
    let CallFileArg { path } = serde_json::from_str(arguments).ok()?;
    Some(CommandAction {
        action_type: None, command: None, name: None, path: Some(sanitize_preview_path(&path)?), query: None,
    })
}

fn workspace_tool(call_id: &str, kind: &str, target: &str) -> Tool {
    Tool {
        tool_id: call_id.to_owned(), tool_kind: kind.to_owned(), target: target.to_owned(),
        actions: Vec::new(), parent_tool_id: None, outcome: None, exit_code: None,
        duration_ms: None, preview: Vec::new(), omitted_lines: 0, touched: Vec::new(), inferred: false,
        replaced_by: None, folder: None, path: None,
    }
}

#[derive(Deserialize)]
struct WorkspaceToolStart {
    kind: String,
    target: String,
    role: String,
    #[serde(default)]
    actions: Vec<CommandAction>,
}

#[derive(Deserialize)]
struct RefusalSummary {
    #[serde(default)]
    code: Option<String>,
    #[serde(default)]
    detail: Option<String>,
    #[serde(default)]
    cause: Option<String>,
}

#[derive(Deserialize)]
#[serde(tag = "status", rename_all = "snake_case")]
enum WorkspaceToolResult {
    Complete,
    Denied,
    Deferred,
    /// The turn goes on, and the card stays (`auto_approve::later`).
    WaitsForPerson,
    /// `{"status":"superseded","replaced_by":…}`: a newer proposal replaced it.
    Superseded {
        #[serde(default)]
        replaced_by: Option<String>,
    },
    Refused {
        #[serde(default)]
        code: Option<String>,
        #[serde(default)]
        refusal: Option<RefusalSummary>,
    },
    #[serde(other)]
    Unknown,
}

#[derive(Deserialize)]
#[serde(tag = "status", rename_all = "snake_case")]
enum PanelResult {
    Mounted,
    Revised,
    Retired,
    Shown,
    Hidden,
    Refused { refusal: RefusalSummary },
}

#[derive(Deserialize)]
struct PanelReceipt {
    output: PanelResult,
}

#[derive(Deserialize)]
struct CallPathArg {
    #[serde(default)]
    path: Option<String>,
}

fn sanitize_preview_path(raw: &str) -> Option<String> {
    let cleaned: String = raw
        .chars()
        .filter(|c| !c.is_control())
        .collect();
    let trimmed = cleaned.trim();
    if trimmed.is_empty() {
        return None;
    }
    let max_chars = engine_core::limits::TOOL_PREVIEW_PATH_CHARS_MAX;
    if trimmed.chars().count() > max_chars {
        return None;
    }
    Some(trimmed.to_owned())
}

fn call_arguments(tx: &Transaction, key: &StepKey<'_>, call_id: &str) -> Option<String> {
    tx.query_row(
        "SELECT arguments FROM turn_step_calls WHERE run=?1 AND turn=?2 AND step=?3 AND call_id=?4",
        params![key.run, key.turn, key.step, call_id],
        |row| row.get(0),
    )
    .optional()
    .ok()
    .flatten()
}

fn call_path_preview(tx: &Transaction, key: &StepKey<'_>, call_id: &str) -> Option<String> {
    let arguments = call_arguments(tx, key, call_id)?;
    let parsed: CallPathArg = serde_json::from_str(&arguments).ok()?;
    sanitize_preview_path(parsed.path.as_deref()?)
}

/// Why the automation authority refused, in a few words: the rejected spec field, else the
/// refusal's own code. Never echoes the spec, a digest, or the list of accepted fields.
fn automation_refusal_reason(refusal: &RefusalSummary) -> Option<String> {
    let code = refusal.code.as_deref().filter(|code| crate::journal::identifier(code))?;
    if code != "automation_arguments_invalid" {
        return Some(code.strip_prefix("automation_").unwrap_or(code).replace('_', " "));
    }
    let cause = refusal.cause.as_deref().unwrap_or_default();
    let field = ["unknown field", "missing field"].into_iter().find_map(|fault| {
        let (name, _) = cause.strip_prefix(fault)?.strip_prefix(" `")?.split_once('`')?;
        crate::journal::identifier(name).then(|| format!("{fault} {name}"))
    });
    Some(field.unwrap_or_else(|| "request not valid".to_owned()))
}

fn classify_workspace_refusal(
    code: Option<&str>,
    refusal: Option<&RefusalSummary>,
) -> (ToolOutcome, String) {
    match code {
        Some("target_not_found") => (ToolOutcome::Failed, "File not found".to_owned()),
        Some("bounded_regular_file_required") => {
            (ToolOutcome::Failed, "Not a bounded regular file".to_owned())
        }
        Some("target_not_utf8") => (ToolOutcome::Failed, "File is not UTF-8 text".to_owned()),
        Some("json_array_required") => (ToolOutcome::Failed, "Expected a JSON array".to_owned()),
        Some("json_index_out_of_range") => (ToolOutcome::Failed, "JSON item index is out of range".to_owned()),
        Some("json_item_too_large") => (ToolOutcome::Failed, "JSON item exceeded the read limit".to_owned()),
        Some("file_grew") => (ToolOutcome::Failed, "File exceeded size limit".to_owned()),
        Some("target_already_exists") => (ToolOutcome::Failed, "File already exists".to_owned()),
        Some("recorded_revision_unavailable") => {
            (ToolOutcome::Failed, "File revision is unavailable in this run".to_owned())
        }
        Some("file_changed_outside_run") => {
            (ToolOutcome::Failed, "File changed outside this run".to_owned())
        }
        Some("edit_too_large") => {
            (ToolOutcome::Failed, "File edit exceeds size limit".to_owned())
        }
        Some("tool_arguments_invalid") => {
            (ToolOutcome::Failed, "Invalid tool arguments".to_owned())
        }
        Some("invalid_target" | "invalid_target_or_effect") => {
            (ToolOutcome::Declined, "Path outside workspace or invalid".to_owned())
        }
        Some("hidden_target_refused") => (ToolOutcome::Declined, "Hidden file or folder".to_owned()),
        Some("off_limits") => (ToolOutcome::Declined, "Off limits".to_owned()),
        Some("network_closed") => (ToolOutcome::Declined, "No network here".to_owned()),
        Some("target_access_denied") => (ToolOutcome::Declined, "File access denied".to_owned()),
        Some("target_symlink_denied") => {
            (ToolOutcome::Declined, "Symlink target denied".to_owned())
        }
        Some("tool_not_granted") => (ToolOutcome::Declined, "Tool not granted".to_owned()),
        Some("unknown_tool") => (ToolOutcome::Failed, "Unknown tool".to_owned()),
        Some("tool_unavailable") => (ToolOutcome::Failed, "Tool unavailable".to_owned()),
        Some("monitor_control_missing") => (ToolOutcome::Failed, "Automation removed".to_owned()),
        Some("temper_automation_refused") => {
            let preview = match refusal.and_then(automation_refusal_reason) {
                Some(reason) => format!("Automation refused · {reason}"),
                None => "Refused (temper_automation_refused)".to_owned(),
            };
            (ToolOutcome::Failed, preview)
        }
        Some("research_effect_refused") => {
            let reason = refusal
                .and_then(|summary| summary.detail.as_deref().or(summary.code.as_deref()))
                .map(str::trim)
                .filter(|value| !value.is_empty());
            match reason {
                Some(reason) => (ToolOutcome::Failed, format!("Research action refused ({reason})")),
                None => (ToolOutcome::Failed, "Research action refused".to_owned()),
            }
        }
        Some(other) => (ToolOutcome::Failed, format!("Refused ({other})")),
        None => (ToolOutcome::Declined, "Engine refused workspace call".to_owned()),
    }
}

#[derive(Deserialize)]
struct PriorToolFinish {
    #[serde(default)]
    inferred: bool,
    outcome: Option<String>,
}

/// True only when an aborted/crashed turn already closed this workspace tool with an inferred
/// `tool.finished` (`incomplete` or `cancelled`, `SYN-6539`). Any non-inferred finish, active job,
/// or missing `turn.finished` returns `false` so `TurnFacts::adapter_update` fails closed.
fn already_inferred_finished_on_aborted_turn(
    tx: &Transaction,
    key: &StepKey<'_>,
    reservation: i64,
    call_id: &str,
) -> Result<bool> {
    let latest: Option<(String, String)> = tx
        .query_row(
            "SELECT kind, payload FROM events
             WHERE run=?1 AND cause=?2 AND kind IN ('tool.started','tool.finished')
             AND json_extract(payload,'$.tool_id')=?3
             ORDER BY seq DESC LIMIT 1",
            params![key.run, reservation, call_id],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?;
    let Some((kind, payload)) = latest else {
        return Ok(false);
    };
    if kind != "tool.finished" {
        return Ok(false);
    }
    let prior: PriorToolFinish = serde_json::from_str(&payload)?;
    if !prior.inferred || !matches!(prior.outcome.as_deref(), Some("incomplete" | "cancelled")) {
        return Ok(false);
    }
    let phase: Option<String> = tx
        .query_row(
            "SELECT phase FROM jobs WHERE run=?1 AND id=?2",
            params![key.run, key.turn],
            |row| row.get(0),
        )
        .optional()?;
    let aborted_job = matches!(
        phase.as_deref().map(crate::turn_actor::JobPhase::from_storage).transpose()?,
        Some(
            crate::turn_actor::JobPhase::Unknown
                | crate::turn_actor::JobPhase::Cancelled
                | crate::turn_actor::JobPhase::Refused
        )
    );
    if !aborted_job {
        return Ok(false);
    }
    let turn_finished: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM events WHERE run=?1 AND cause=?2 AND kind='turn.finished')",
        params![key.run, reservation],
        |row| row.get(0),
    )?;
    Ok(turn_finished)
}

/// The parts of a finished command's output that say how the command itself ended.
#[derive(Deserialize)]
struct CommandReceipt {
    output: CommandOutput,
}

#[derive(Deserialize)]
struct CommandOutput {
    result: CommandEnding,
}

#[derive(Deserialize)]
struct CommandEnding {
    state: JobState,
    exit_status: Option<i32>,
    duration_ms: Option<u64>,
}

/// A call that ran its command is `completed` even when the command failed, so the row carries
/// the command's own exit status and time, and the client draws a status other than 0 as a
/// failure. An ending that a status does not tell is named. A command that still runs has none.
fn command_ending(tool: &mut Tool, output_json: &str) {
    let Ok(CommandReceipt { output: CommandOutput { result } }) = serde_json::from_str(output_json) else {
        return;
    };
    tool.exit_code = result.exit_status;
    tool.duration_ms = result.duration_ms;
    let (outcome, preview) = match (result.state, result.exit_status) {
        (JobState::Timeout, _) => (ToolOutcome::Failed, "Command timed out"),
        (JobState::Cancelled, _) => (ToolOutcome::Cancelled, "Command stopped"),
        (JobState::Failed, None) => (ToolOutcome::Failed, "Command failed"),
        (JobState::InDoubt, _) => (ToolOutcome::Failed, "Command outcome unknown"),
        (JobState::Running | JobState::Done | JobState::Failed, _) => return,
    };
    tool.outcome = Some(outcome);
    tool.preview = vec![preview.to_owned()];
}

fn finish_workspace_tool(
    tx: &Transaction, key: &StepKey<'_>, call_id: &str, output_json: &str,
) -> Result<()> {
    let start = tx.query_row(
        "SELECT e.cause, e.payload, json_extract(f.actor,'$.id') FROM fact_metadata f JOIN events e USING(run,seq)
         WHERE f.run=?1 AND f.turn=?2 AND e.kind='tool.started'
         AND json_extract(e.payload,'$.tool_id')=?3
         AND json_extract(f.actor,'$.kind')='provider'",
        params![key.run, key.turn, call_id],
        |row| Ok((row.get::<_, i64>(0)?, row.get::<_, String>(1)?, row.get::<_, String>(2)?)),
    ).optional()?;
    // Journals written before tool history was added have no anchor for pending effects.
    // The finish takes its identity from the start, never from the turn: 0.0.6 started every
    // stepped call as `inkling-2-mini`, and one may still be waiting when the owner updates.
    let Some((reservation, start, provider)) = start else { return Ok(()) };
    if already_inferred_finished_on_aborted_turn(tx, key, reservation, call_id)? {
        return Ok(());
    }
    let start: WorkspaceToolStart = serde_json::from_str(&start)?;
    let mut tool = workspace_tool(call_id, &start.kind, &start.target);
    tool.actions = start.actions;
    // Every tool's output is the dispatch envelope; one this reader cannot place is unknown.
    let (outcome, preview) = match serde_json::from_str(output_json).unwrap_or(WorkspaceToolResult::Unknown) {
        WorkspaceToolResult::Complete if start.target == "panel_update" => {
            // Dispatch succeeded even when the panel authority refused the requested change.
            match serde_json::from_str::<PanelReceipt>(output_json).ok().map(|receipt| receipt.output) {
                Some(PanelResult::Refused { refusal }) => {
                    let reason = match refusal.code.as_deref() {
                        Some("already_mounted") => "View already mounted",
                        _ => "View change refused",
                    };
                    (ToolOutcome::Failed, reason.to_owned())
                }
                Some(PanelResult::Mounted | PanelResult::Revised | PanelResult::Retired
                    | PanelResult::Shown | PanelResult::Hidden) => {
                    (ToolOutcome::Completed, "View change completed".to_owned())
                }
                None => (ToolOutcome::Failed, "View change outcome unknown".to_owned()),
            }
        }
        WorkspaceToolResult::Complete => (ToolOutcome::Completed, "Workspace call completed".to_owned()),
        WorkspaceToolResult::Denied => (ToolOutcome::Declined, "Owner declined workspace change".to_owned()),
        WorkspaceToolResult::Deferred => (ToolOutcome::Completed, "Owner answered Later".to_owned()),
        WorkspaceToolResult::WaitsForPerson => (ToolOutcome::Completed, "Not run · Waits for you".to_owned()),
        WorkspaceToolResult::Superseded { replaced_by } => {
            tool.replaced_by = replaced_by;
            tool.path = call_path_preview(tx, key, call_id);
            (ToolOutcome::Superseded, "Replaced by a newer proposal for the same file".to_owned())
        }
        WorkspaceToolResult::Refused { code, refusal } => {
            let (outcome, reason) = classify_workspace_refusal(code.as_deref(), refusal.as_ref());
            if start.role == crate::side_digest::CORE_ROLE && matches!(code.as_deref(), Some("invalid_target" | "tool_arguments_invalid")) {
                tool.folder = call_arguments(tx, key, call_id).and_then(|raw| crate::extra_folder::needed(&raw));
            }
            let preview = match call_path_preview(tx, key, call_id) {
                Some(path) => format!("{reason} · {path}"),
                None => reason,
            };
            (outcome, preview)
        }
        WorkspaceToolResult::Unknown => (ToolOutcome::Failed, "Workspace change outcome unknown".to_owned()),
    };
    tool.outcome = Some(outcome);
    tool.preview.push(preview);
    if start.target == crate::command_run::TOOL {
        command_ending(&mut tool, output_json);
    }
    TurnFacts {
        tx, run: key.run, turn: key.turn, reservation, provider: &provider, role: &start.role,
    }.adapter_update(AdapterFact::ToolFinished(tool))
}

/// What the loop (or restart resume) does next for a turn.
#[derive(Debug, PartialEq, Eq)]
pub(crate) enum NextAction {
    /// Build and record the request for `step`.
    BuildNextStep { step: u32 },
    /// `step` is requested but unanswered: (re-)send under its journaled idempotency key.
    SendStep { step: u32, request_needs_resend: bool },
    /// Dispatch these still-pending calls of `step`, in call order.
    DispatchCalls { step: u32, cause: i64, calls: Vec<StepCall> },
    /// These dispatched MCP bridge calls wait for the host phase (`mcp_bridge::run_host_step`).
    AwaitHost { step: u32, call_ids: Vec<String> },
    /// Every unsettled call waits for an owner decision; nothing is redispatched.
    AwaitApproval { step: u32, effect_ids: Vec<String> },
    /// The last step returned no function calls.
    Finished,
    /// A step without an answer has no authority for another continuation.
    UnansweredExhausted {
        unanswered: crate::completed_empty_step::Unanswered,
        reason: crate::completed_empty_step::Continuation,
    },
}

#[derive(Serialize)]
struct RequestedFact<'a> {
    step: u32,
    idempotency_key: &'a str,
    request_digest: &'a str,
    /// The queued messages this request carries, so that a client can say that they arrived.
    #[serde(skip_serializing_if = "Vec::is_empty")]
    inbox_events: Vec<i64>,
}

#[derive(Serialize)]
struct AnsweredFact<'a> {
    step: u32,
    receipt: &'a RawValue,
    function_calls: &'a [StepCall],
}

#[derive(Serialize)]
struct CallFact<'a> {
    step: u32,
    call_id: &'a str,
    #[serde(skip_serializing_if = "Option::is_none")]
    effect_id: Option<&'a str>,
    #[serde(skip_serializing_if = "Option::is_none")]
    output_digest: Option<String>,
}

#[derive(Serialize)]
struct ClosedFact {
    step: u32,
}

/// Journal the request of `key.step`. Idempotent on the same digest; a different digest is
/// `step_request_drift` and must never be sent.
pub(crate) fn record_requested(
    tx: &Transaction,
    key: &StepKey<'_>,
    cause: i64,
    request: &RawValue,
) -> Result<Requested> {
    let digest = request_digest(request)?;
    let existing = tx
        .query_row(
            "SELECT request_digest,idempotency_key,requested_seq FROM turn_steps
             WHERE run=? AND turn=? AND step=?",
            params![key.run, key.turn, key.step],
            |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?, r.get::<_, i64>(2)?)),
        )
        .optional()?;
    if let Some((journaled, idempotency_key, seq)) = existing {
        if journaled != digest {
            return Err(key.fault(
                StepFaultCode::RequestDrift,
                format!("journaled={journaled} replayed={digest}"),
            ));
        }
        return Ok(Requested { idempotency_key, request_digest: digest, seq, replayed: true });
    }
    let last = last_step(tx, key.run, key.turn)?;
    let in_order = match last {
        None => key.step == 0,
        Some((step, ref state)) => key.step == step + 1 && step_settled(tx, key.run, key.turn, step, state)?,
    };
    if !in_order {
        return Err(key.fault(StepFaultCode::OutOfOrder, format!("last={last:?}")));
    }
    let idempotency_key = idempotency_key(&key.identity(tx)?, key.step);
    let seq = append_explicit(
        tx,
        key.run,
        STEP_REQUESTED,
        cause,
        RequestedFact {
            step: key.step,
            idempotency_key: &idempotency_key,
            request_digest: &digest,
            inbox_events: crate::step_inbox::delivered(tx, key)?,
        },
        key.metadata(SubjectId::Turn(key.turn)),
    )?;
    tx.execute(
        "INSERT INTO turn_steps(run,turn,step,request_digest,idempotency_key,state,requested_seq)
         VALUES(?1,?2,?3,?4,?5,?6,?7)",
        params![key.run, key.turn, key.step, digest, idempotency_key, StepState::Requested.as_str(), seq],
    )?;
    Ok(Requested { idempotency_key, request_digest: digest, seq, replayed: false })
}

/// Journal the step receipt and its function calls. A replay returns the original cause.
pub(crate) fn record_answered(
    tx: &Transaction,
    key: &StepKey<'_>,
    receipt: &RawValue,
    messages: &[String],
    calls: &[StepCall],
) -> Result<Answered> {
    let (state, requested_seq, answered_seq) = step_row(tx, key)?;
    if let Some(cause) = answered_seq {
        return Ok(Answered { cause, replayed: true });
    }
    ensure_state(key, &state, StepState::Requested)?;
    let cause = append_explicit(
        tx,
        key.run,
        STEP_ANSWERED,
        requested_seq,
        AnsweredFact { step: key.step, receipt, function_calls: calls },
        key.metadata(SubjectId::Turn(key.turn)),
    )?;
    crate::context_selected::record(
        tx, key.run, key.turn, key.step, receipt, cause, key.metadata(SubjectId::Turn(key.turn)),
    )?;
    tx.execute(
        "UPDATE turn_steps SET state=?1,answered_seq=?2,receipt=?3,messages=?4
         WHERE run=?5 AND turn=?6 AND step=?7",
        params![
            StepState::Answered.as_str(),
            cause,
            receipt.get(),
            serde_json::to_string(messages)?,
            key.run,
            key.turn,
            key.step
        ],
    )?;
    for (ordinal, call) in calls.iter().enumerate() {
        tx.execute(
            "INSERT INTO turn_step_calls(run,turn,step,ordinal,call_id,name,arguments,state)
             VALUES(?1,?2,?3,?4,?5,?6,?7,?8)",
            params![
                key.run,
                key.turn,
                key.step,
                ordinal,
                call.call_id,
                call.name,
                call.arguments,
                CallState::Pending.as_str()
            ],
        )?;
    }
    Ok(Answered { cause, replayed: false })
}

/// The `step.answered` sequence of a step, if answered: the dispatch cause on replay.
pub(crate) fn answered_cause(tx: &Transaction, key: &StepKey<'_>) -> Result<Option<i64>> {
    Ok(tx
        .query_row(
            "SELECT answered_seq FROM turn_steps WHERE run=? AND turn=? AND step=?",
            params![key.run, key.turn, key.step],
            |r| r.get::<_, Option<i64>>(0),
        )
        .optional()?
        .flatten())
}

/// A pending call proposed an effect that waits for approval. Idempotent on the same effect.
pub(crate) fn record_awaiting_approval(
    tx: &Transaction,
    key: &StepKey<'_>,
    call_id: &str,
    effect_id: &str,
) -> Result<()> {
    let (state, effect, _) = call_row(tx, key, call_id)?;
    if state == CALL_AWAITING_APPROVAL && effect.as_deref() == Some(effect_id) {
        return Ok(());
    }
    ensure_call_state(key, call_id, &state, CallState::Pending)?;
    let cause = answered_seq(tx, key)?;
    append_explicit(
        tx,
        key.run,
        TOOL_APPROVAL_PENDING,
        cause,
        CallFact { step: key.step, call_id, effect_id: Some(effect_id), output_digest: None },
        key.metadata(SubjectId::Tool(call_id)),
    )?;
    tx.execute(
        "UPDATE turn_step_calls SET state=?,effect_id=?
         WHERE run=? AND turn=? AND step=? AND call_id=?",
        params![CALL_AWAITING_APPROVAL, effect_id, key.run, key.turn, key.step, call_id],
    )?;
    Ok(())
}

/// Settle a call with its `function_call_output`. Idempotent on the same output.
pub(crate) fn record_call_settled(
    tx: &Transaction,
    key: &StepKey<'_>,
    call_id: &str,
    output_json: &str,
) -> Result<()> {
    let (state, effect, output) = call_row(tx, key, call_id)?;
    if state == CallState::Settled.as_str() {
        ensure!(
            output.as_deref() == Some(output_json),
            key.fault(StepFaultCode::StateInvalid, format!("call={call_id} settled_output_differs"))
        );
        return Ok(());
    }
    let cause = answered_seq(tx, key)?;
    append_explicit(
        tx,
        key.run,
        TOOL_SETTLED,
        cause,
        CallFact {
            step: key.step,
            call_id,
            effect_id: effect.as_deref(),
            output_digest: Some(hex(output_json.as_bytes())),
        },
        key.metadata(SubjectId::Tool(call_id)),
    )?;
    tx.execute(
        "UPDATE turn_step_calls SET state=?1,output=?2
         WHERE run=?3 AND turn=?4 AND step=?5 AND call_id=?6",
        params![CallState::Settled.as_str(), output_json, key.run, key.turn, key.step, call_id],
    )?;
    finish_workspace_tool(tx, key, call_id, output_json)?;
    Ok(())
}

/// Close an answered step whose calls are all settled. Idempotent.
pub(crate) fn close_step(tx: &Transaction, key: &StepKey<'_>) -> Result<()> {
    let (state, _, answered) = step_row(tx, key)?;
    if state == StepState::Closed.as_str() {
        return Ok(());
    }
    ensure_state(key, &state, StepState::Answered)?;
    let open = unsettled_calls(tx, key.run, key.turn, key.step)?;
    ensure!(open == 0, key.fault(StepFaultCode::StateInvalid, format!("unsettled_calls={open}")));
    append_explicit(
        tx,
        key.run,
        STEP_CLOSED,
        answered.unwrap_or_default(),
        ClosedFact { step: key.step },
        key.metadata(SubjectId::Turn(key.turn)),
    )?;
    tx.execute(
        "UPDATE turn_steps SET state=?1 WHERE run=?2 AND turn=?3 AND step=?4",
        params![StepState::Closed.as_str(), key.run, key.turn, key.step],
    )?;
    Ok(())
}

/// The loop's next move, derived from journal rows alone (also the restart resume point).
pub(crate) fn next_action(tx: &Transaction, run: &str, turn: &str) -> Result<NextAction> {
    let Some((step, state)) = last_step(tx, run, turn)? else {
        return Ok(NextAction::BuildNextStep { step: 0 });
    };
    if state == StepState::Requested.as_str() {
        return Ok(NextAction::SendStep { step, request_needs_resend: true });
    }
    let key = StepKey { run, turn, step };
    if let Some(unanswered) = crate::completed_empty_step::unanswered(tx, &key, step)? {
        use crate::completed_empty_step::Continuation;
        return Ok(match crate::completed_empty_step::continuation(tx, &key)? {
            Continuation::Allowed => NextAction::BuildNextStep {
                step: step.checked_add(1).context("completed_empty_next_step_overflow")?,
            },
            reason => NextAction::UnansweredExhausted { unanswered, reason },
        });
    }
    let calls = calls(tx, &key)?;
    let mut host = crate::mcp_bridge::awaiting_host(tx, &key)?; // lane:mcpbridge
    host.extend(crate::security_change::waiting(tx, &key)?);
    host.extend(crate::package_install::waiting(tx, &key)?);
    host.extend(crate::outside_write::waiting(tx, &key)?);
    host.extend(crate::agent_box::tools::waiting(tx, &key)?);
    let pending: Vec<StepCall> = calls
        .iter()
        .filter(|row| row.state == CallState::Pending.as_str() && !host.contains(&row.call.call_id))
        .map(|row| row.call.clone())
        .collect();
    if !pending.is_empty() {
        return Ok(NextAction::DispatchCalls { step, cause: answered_seq(tx, &key)?, calls: pending });
    }
    if !host.is_empty() {
        return Ok(NextAction::AwaitHost { step, call_ids: host });
    }
    let effect_ids: Vec<String> = calls
        .iter()
        .filter(|row| row.state == CallState::AwaitingApproval.as_str())
        .filter_map(|row| row.effect_id.clone())
        .collect();
    if !effect_ids.is_empty() {
        return Ok(NextAction::AwaitApproval { step, effect_ids });
    }
    if calls.is_empty() {
        // A checkpoint step answers with text only (tools off); the turn continues from it.
        if crate::step_context::requested_checkpoint(tx, run, turn, step)? {
            return Ok(NextAction::BuildNextStep { step: step + 1 });
        }
        return Ok(NextAction::Finished);
    }
    // No step limit (owner, 2026-12-11): a turn steps until the model stops calling tools;
    // the model's context window is the only bound on its length.
    Ok(NextAction::BuildNextStep { step: step + 1 })
}

/// One Responses input item, in the exact wire shape.
#[derive(Debug, Serialize)]
#[serde(untagged)]
pub(crate) enum InputItem {
    /// The turn's user input, verbatim.
    User(Box<RawValue>),
    Message {
        #[serde(rename = "type")]
        kind: &'static str,
        role: &'static str,
        content: String,
    },
    FunctionCall {
        #[serde(rename = "type")]
        kind: &'static str,
        call_id: String,
        name: String,
        arguments: String,
    },
    FunctionCallOutput {
        #[serde(rename = "type")]
        kind: &'static str,
        call_id: String,
        output: crate::call_output::CallOutput,
    },
}

/// The next request's `input`: user input, then per answered step its assistant messages,
/// its `function_call` items and their settled `function_call_output` items, in call order.
///
/// `plan` (`step_context`) fits a long turn in the window: steps before `plan.base` are replaced
/// by the checkpoint that covers them (owner steering messages stay verbatim), large outputs of
/// steps before `plan.hidden_through` are stubs, and a checkpoint request ends with the
/// instruction to write one. `ContextPlan::WHOLE` renders every step whole.
pub(crate) fn rebuild_input(
    tx: &Transaction,
    key: &StepKey<'_>,
    user_input: Box<RawValue>,
    plan: &crate::step_context::ContextPlan,
) -> Result<Vec<InputItem>> {
    let StepKey { run, turn, .. } = *key;
    let mut items = vec![InputItem::User(user_input)];
    let mut statement = tx.prepare(
        "SELECT step,messages FROM turn_steps WHERE run=?1 AND turn=?2 AND state<>?3 AND step>=?4
         ORDER BY step",
    )?;
    let steps = statement
        .query_map(params![run, turn, StepState::Requested.as_str(), plan.base], |r| Ok((r.get::<_, u32>(0)?, r.get::<_, Option<String>>(1)?)))?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    // lane:steerstep: step-boundary deliveries, read from the journal (never the live inbox).
    let mut deliveries = crate::step_inbox::journaled(tx, run, turn)?;
    deliveries.extend(crate::step_steering::journaled(tx, key)?);
    deliveries.sort_by_key(|(step, _)| *step);
    let mut mail = deliveries.into_iter().peekable();
    if let Some(checkpoint) = plan.checkpoint {
        while let Some((_, content)) = mail.next_if(|(at, _)| *at <= checkpoint) {
            items.push(InputItem::Message { kind: "message", role: "user", content });
        }
        let text = crate::step_context::checkpoint_text(tx, run, turn, checkpoint)?.unwrap_or_default();
        items.push(InputItem::Message {
            kind: "message",
            role: "user",
            content: crate::step_context::checkpoint_message(&text),
        });
    }
    for (step, messages) in steps {
        while let Some((_, content)) = mail.next_if(|(at, _)| *at <= step) {
            items.push(InputItem::Message { kind: "message", role: "user", content });
        }
        let messages: Vec<String> = serde_json::from_str(messages.as_deref().unwrap_or("[]"))?;
        items.extend(messages.into_iter().map(|content| InputItem::Message {
            kind: "message",
            role: "assistant",
            content,
        }));
        let calls = calls(tx, &StepKey { run, turn, step })?;
        for row in &calls {
            items.push(InputItem::FunctionCall {
                kind: "function_call",
                call_id: row.call.call_id.clone(),
                name: row.call.name.clone(),
                arguments: row.call.arguments.clone(),
            });
        }
        for row in calls {
            if let Some(output) = row.output {
                let output = if plan.hides(step, output.len()) {
                    crate::call_output::CallOutput::Text(crate::step_context::stub(step, output.len()))
                } else {
                    crate::side_angel::call_output(tx, run, &row.call.name, output)?
                };
                items.push(InputItem::FunctionCallOutput {
                    kind: "function_call_output",
                    call_id: row.call.call_id,
                    output,
                });
            }
        }
    }
    items.extend(mail.map(|(_, content)| InputItem::Message { kind: "message", role: "user", content }));
    if plan.checkpoint_request {
        items.push(InputItem::Message {
            kind: "message",
            role: "user",
            content: crate::step_context::CHECKPOINT_INSTRUCTION.to_owned(),
        });
    }
    Ok(items)
}

struct CallRow {
    call: StepCall,
    state: String,
    effect_id: Option<String>,
    output: Option<String>,
}

fn calls(tx: &Transaction, key: &StepKey<'_>) -> Result<Vec<CallRow>> {
    let mut statement = tx.prepare(
        "SELECT call_id,name,arguments,state,effect_id,output FROM turn_step_calls
         WHERE run=? AND turn=? AND step=? ORDER BY ordinal",
    )?;
    let rows = statement
        .query_map(params![key.run, key.turn, key.step], |r| {
            Ok(CallRow {
                call: StepCall { call_id: r.get(0)?, name: r.get(1)?, arguments: r.get(2)? },
                state: r.get(3)?,
                effect_id: r.get(4)?,
                output: r.get(5)?,
            })
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    Ok(rows)
}

pub(crate) fn last_step(tx: &Transaction, run: &str, turn: &str) -> Result<Option<(u32, String)>> {
    Ok(tx
        .query_row(
            "SELECT step,state FROM turn_steps WHERE run=? AND turn=? ORDER BY step DESC LIMIT 1",
            params![run, turn],
            |r| Ok((r.get::<_, u32>(0)?, r.get::<_, String>(1)?)),
        )
        .optional()?)
}

fn step_settled(tx: &Transaction, run: &str, turn: &str, step: u32, state: &str) -> Result<bool> {
    if state == StepState::Requested.as_str() {
        return Ok(false);
    }
    Ok(unsettled_calls(tx, run, turn, step)? == 0)
}

/// Calls of a step that have not settled yet.
pub(crate) fn unsettled_calls(tx: &Transaction, run: &str, turn: &str, step: u32) -> Result<i64> {
    Ok(tx.query_row(
        "SELECT COUNT(*) FROM turn_step_calls WHERE run=?1 AND turn=?2 AND step=?3 AND state<>?4",
        params![run, turn, step, CallState::Settled.as_str()],
        |r| r.get(0),
    )?)
}

fn step_row(tx: &Transaction, key: &StepKey<'_>) -> Result<(String, i64, Option<i64>)> {
    tx.query_row(
        "SELECT state,requested_seq,answered_seq FROM turn_steps WHERE run=? AND turn=? AND step=?",
        params![key.run, key.turn, key.step],
        |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
    )
    .optional()?
    .ok_or_else(|| key.fault(StepFaultCode::StateInvalid, "step_not_requested"))
}

fn answered_seq(tx: &Transaction, key: &StepKey<'_>) -> Result<i64> {
    answered_cause(tx, key)?
        .ok_or_else(|| key.fault(StepFaultCode::StateInvalid, "step_not_answered"))
}

fn call_row(
    tx: &Transaction,
    key: &StepKey<'_>,
    call_id: &str,
) -> Result<(String, Option<String>, Option<String>)> {
    tx.query_row(
        "SELECT state,effect_id,output FROM turn_step_calls
         WHERE run=? AND turn=? AND step=? AND call_id=?",
        params![key.run, key.turn, key.step, call_id],
        |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
    )
    .optional()?
    .ok_or_else(|| key.fault(StepFaultCode::StateInvalid, format!("unknown_call={call_id}")))
}

fn ensure_state(key: &StepKey<'_>, state: &str, required: StepState) -> Result<()> {
    let required = required.as_str();
    ensure!(
        state == required,
        key.fault(StepFaultCode::StateInvalid, format!("state={state} required={required}"))
    );
    Ok(())
}

fn ensure_call_state(key: &StepKey<'_>, call_id: &str, state: &str, required: CallState) -> Result<()> {
    let required = required.as_str();
    ensure!(
        state == required,
        key.fault(
            StepFaultCode::StateInvalid,
            format!("call={call_id} state={state} required={required}")
        )
    );
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::journal::append_test_fact;
    use rusqlite::Connection;
    use std::path::PathBuf;

    #[derive(Serialize)]
    struct Empty {}

    const RUN: &str = "step-run";
    const TURN: &str = "turn-1";

    struct Journal {
        dir: PathBuf,
        db: Connection,
        cause: i64,
    }

    impl Drop for Journal {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.dir);
        }
    }

    fn journal(label: &str) -> Result<Journal> {
        let dir = std::env::temp_dir().join(format!(
            "turn-steps-{label}-{}-{}",
            std::process::id(),
            std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos()
        ));
        std::fs::create_dir_all(&dir)?;
        let mut db = crate::journal::open(&dir)?;
        let tx = db.transaction()?;
        tx.execute("INSERT INTO runs VALUES(?)", [RUN])?;
        tx.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
        let cause = append_test_fact(&tx, RUN, "run.started", 0, Empty {})?;
        tx.commit()?;
        Ok(Journal { dir, db, cause })
    }

    fn key(step: u32) -> StepKey<'static> {
        StepKey { run: RUN, turn: TURN, step }
    }

    fn raw(text: &str) -> Result<Box<RawValue>> {
        Ok(RawValue::from_string(text.to_owned())?)
    }

    fn call(id: &str, name: &str) -> StepCall {
        StepCall { call_id: id.to_owned(), name: name.to_owned(), arguments: format!(r#"{{"path":"{id}.txt"}}"#) }
    }

    fn code(error: &anyhow::Error) -> Option<StepFaultCode> {
        error.downcast_ref::<StepFault>().map(|fault| fault.code)
    }

    fn refusal<T>(result: Result<T>) -> Option<StepFaultCode> {
        result.err().as_ref().and_then(code)
    }

    /// Request and answer `step` with `calls`.
    fn answer(tx: &Transaction, cause: i64, step: u32, calls: &[StepCall]) -> Result<Answered> {
        let request = raw(&format!(r#"{{"step":{step},"input":[]}}"#))?;
        record_requested(tx, &key(step), cause, &request)?;
        let receipt = raw(r#"{"turn":"resp_1"}"#)?;
        record_answered(tx, &key(step), &receipt, &[format!("thinking {step}")], calls)
    }

    /// An RC3 journal is already `user_version=2` but predates `turn_steps`/`turn_step_calls`;
    /// reopening must create them instead of skipping schema setup on the version match.
    #[test]
    fn reopen_creates_tables_missing_from_rc3_journal() -> Result<()> {
        let mut journal = journal("rc3-reopen")?;
        journal.db.execute_batch("DROP TABLE turn_step_calls; DROP TABLE turn_steps;")?;
        let version: u64 = journal.db.pragma_query_value(None, "user_version", |row| row.get(0))?;
        assert_eq!(version, crate::history_startup::JOURNAL_VERSION);
        journal.db = crate::journal::open(&journal.dir)?;
        let tables: i64 = journal.db.query_row(
            "SELECT COUNT(*) FROM sqlite_schema WHERE type='table' AND name IN ('turn_steps','turn_step_calls')",
            [],
            |row| row.get(0),
        )?;
        assert_eq!(tables, 2);
        let tx = journal.db.transaction()?;
        let answered = answer(&tx, journal.cause, 0, &[call("c1", "write_file")])?;
        tx.commit()?;
        let calls: i64 =
            journal.db.query_row("SELECT COUNT(*) FROM turn_step_calls", [], |row| row.get(0))?;
        assert_eq!(calls, 1, "{answered:?}");
        // A second reopen of a complete journal is a no-op.
        journal.db = crate::journal::open(&journal.dir)?;
        Ok(())
    }

    #[test]
    fn idempotency_key_matches_python() {
        // python3: hashlib.sha256("run-a/turn-1\x1f3".encode()).hexdigest()
        assert_eq!(
            idempotency_key("run-a/turn-1", 3),
            "6bf414aa2169a7116672fbd70a3f35145b38808cdd565b1eb0edc6a94356c131"
        );
    }

    fn namespace(db: &Connection) -> Result<String> {
        journal_namespace(db)
    }

    /// Single-shot turns had the same defect: `<run>/<role>/<turn>/<revision>` repeats
    /// across state directories, so its Shoal `Idempotency-Key` and `prompt_cache_key`
    /// collided. The request identity carries the journal namespace like a step's does.
    #[test]
    fn fresh_journals_with_the_same_turn_get_distinct_single_shot_identities() -> Result<()> {
        let first = journal("single-shot-a")?;
        let second = journal("single-shot-b")?;
        let address = "step-run/core/turn-1/1";
        let a = crate::roles::request_identity(&first.db, address)?;
        let b = crate::roles::request_identity(&second.db, address)?;
        assert_ne!(a, b);
        assert_eq!(a, format!("{}/{address}", namespace(&first.db)?));
        assert_eq!(b, format!("{}/{address}", namespace(&second.db)?));
        assert_eq!(crate::roles::request_identity(&first.db, address)?, a, "stable per journal");
        Ok(())
    }

    /// `run` and engine turn ids (`main`, `node-<seq>`) repeat across state directories;
    /// Shoal refused the second run's step `idempotency_conflict`. Each journal's identity
    /// carries its own namespace, so identical `(run, turn, step)` never share a key.
    #[test]
    fn fresh_journals_with_the_same_address_get_distinct_keys() -> Result<()> {
        let mut first = journal("namespace-a")?;
        let mut second = journal("namespace-b")?;
        let request = raw(r#"{"step":0,"input":[]}"#)?;
        let tx = first.db.transaction()?;
        let a = record_requested(&tx, &key(0), first.cause, &request)?;
        tx.commit()?;
        let tx = second.db.transaction()?;
        let b = record_requested(&tx, &key(0), second.cause, &request)?;
        tx.commit()?;
        assert_ne!(a.idempotency_key, b.idempotency_key);
        let identity = key(0).identity(&first.db)?;
        assert_eq!(identity, format!("{}/step-run/turn-1", namespace(&first.db)?));
        assert_eq!(a.idempotency_key, idempotency_key(&identity, 0));
        Ok(())
    }

    /// Reopen (crash recovery) re-derives the same identity: the namespace is minted once
    /// and persisted, and a replayed request dedupes under the journaled key.
    #[test]
    fn reopened_journal_keeps_its_identity_and_key() -> Result<()> {
        let mut journal = journal("namespace-reopen")?;
        let before = key(1).identity(&journal.db)?;
        let tx = journal.db.transaction()?;
        let first = record_requested(&tx, &key(0), journal.cause, &raw(r#"{"step":0}"#)?)?;
        tx.commit()?;
        drop(std::mem::replace(&mut journal.db, Connection::open_in_memory()?));
        journal.db = crate::journal::open(&journal.dir)?;
        assert_eq!(key(1).identity(&journal.db)?, before);
        let tx = journal.db.transaction()?;
        let again = record_requested(&tx, &key(0), journal.cause, &raw(r#"{"step":0}"#)?)?;
        assert!(again.replayed);
        assert_eq!(again.idempotency_key, first.idempotency_key);
        assert_eq!(first.idempotency_key, idempotency_key(&before, 0));
        Ok(())
    }

    /// A turn journaled before the namespace existed keeps `<run>/<turn>`, so its replayed
    /// request digest and effect ids stay byte-identical; new turns in the same journal
    /// use the namespaced identity.
    #[test]
    fn legacy_turn_keeps_its_unnamespaced_identity() -> Result<()> {
        let mut journal = journal("namespace-legacy")?;
        let legacy = idempotency_key("step-run/turn-1", 0);
        let tx = journal.db.transaction()?;
        tx.execute(
            "INSERT INTO turn_steps(run,turn,step,request_digest,idempotency_key,state,requested_seq)
             VALUES(?,?,0,'d',?,'requested',?)",
            params![RUN, TURN, legacy, journal.cause],
        )?;
        tx.commit()?;
        journal.db = crate::journal::open(&journal.dir)?;
        assert_eq!(key(0).identity(&journal.db)?, "step-run/turn-1");
        assert_eq!(key(3).identity(&journal.db)?, "step-run/turn-1");
        let other = StepKey { run: RUN, turn: "turn-2", step: 0 };
        assert_eq!(other.identity(&journal.db)?, format!("{}/step-run/turn-2", namespace(&journal.db)?));
        Ok(())
    }

    #[test]
    fn rerecord_is_idempotent_and_drift_is_refused() -> Result<()> {
        let mut journal = journal("drift")?;
        let tx = journal.db.transaction()?;
        let first = record_requested(&tx, &key(0), journal.cause, &raw(r#"{"b":1,"a":2}"#)?)?;
        assert!(!first.replayed);
        assert_eq!(first.idempotency_key, idempotency_key(&key(0).identity(&tx)?, 0));
        // Key order is canonicalized: the same request replays.
        let again = record_requested(&tx, &key(0), journal.cause, &raw(r#"{"a":2,"b":1}"#)?)?;
        assert!(again.replayed);
        assert_eq!((again.seq, &again.idempotency_key), (first.seq, &first.idempotency_key));
        let drift = record_requested(&tx, &key(0), journal.cause, &raw(r#"{"a":3}"#)?);
        assert_eq!(refusal(drift), Some(StepFaultCode::RequestDrift));
        let facts: i64 = tx.query_row(
            "SELECT COUNT(*) FROM events WHERE run=? AND kind=?",
            params![RUN, STEP_REQUESTED],
            |r| r.get(0),
        )?;
        assert_eq!(facts, 1);
        Ok(())
    }

    #[test]
    fn resume_matrix() -> Result<()> {
        let mut journal = journal("resume")?;
        let tx = journal.db.transaction()?;
        assert_eq!(next_action(&tx, RUN, TURN)?, NextAction::BuildNextStep { step: 0 });
        // Requested only: resend under the same key.
        let requested = record_requested(&tx, &key(0), journal.cause, &raw(r#"{"step":0}"#)?)?;
        assert_eq!(
            next_action(&tx, RUN, TURN)?,
            NextAction::SendStep { step: 0, request_needs_resend: true }
        );
        let resent = record_requested(&tx, &key(0), journal.cause, &raw(r#"{"step":0}"#)?)?;
        assert_eq!(resent.idempotency_key, requested.idempotency_key);
        // Answered: dispatch pending calls with the answered cause; a replayed answer keeps it.
        let calls = [call("c1", "create_file"), call("c2", "read_file")];
        let receipt = raw(r#"{"turn":"resp_1"}"#)?;
        let answered = record_answered(&tx, &key(0), &receipt, &[], &calls)?;
        let replay = record_answered(&tx, &key(0), &receipt, &[], &calls)?;
        assert_eq!(replay, Answered { cause: answered.cause, replayed: true });
        assert_eq!(answered_cause(&tx, &key(0))?, Some(answered.cause));
        assert_eq!(
            next_action(&tx, RUN, TURN)?,
            NextAction::DispatchCalls { step: 0, cause: answered.cause, calls: calls.to_vec() }
        );
        // Awaiting approval: nothing is redispatched.
        record_awaiting_approval(&tx, &key(0), "c1", "effect-1")?;
        record_awaiting_approval(&tx, &key(0), "c1", "effect-1")?;
        record_call_settled(&tx, &key(0), "c2", r#"{"status":"complete"}"#)?;
        assert_eq!(
            next_action(&tx, RUN, TURN)?,
            NextAction::AwaitApproval { step: 0, effect_ids: vec!["effect-1".to_owned()] }
        );
        let early = record_requested(&tx, &key(1), journal.cause, &raw("{}")?);
        assert_eq!(refusal(early), Some(StepFaultCode::OutOfOrder));
        assert_eq!(refusal(close_step(&tx, &key(0))), Some(StepFaultCode::StateInvalid));
        // All settled: the next step.
        record_call_settled(&tx, &key(0), "c1", r#"{"status":"denied"}"#)?;
        record_call_settled(&tx, &key(0), "c1", r#"{"status":"denied"}"#)?;
        assert_eq!(next_action(&tx, RUN, TURN)?, NextAction::BuildNextStep { step: 1 });
        close_step(&tx, &key(0))?;
        close_step(&tx, &key(0))?;
        assert_eq!(next_action(&tx, RUN, TURN)?, NextAction::BuildNextStep { step: 1 });
        // A step with no calls finishes the turn.
        answer(&tx, journal.cause, 1, &[])?;
        assert_eq!(next_action(&tx, RUN, TURN)?, NextAction::Finished);
        let settled: i64 = tx.query_row(
            "SELECT COUNT(*) FROM events WHERE run=? AND kind=?",
            params![RUN, TOOL_SETTLED],
            |r| r.get(0),
        )?;
        assert_eq!(settled, 2);
        Ok(())
    }

    #[test]
    fn rebuild_input_golden() -> Result<()> {
        let mut journal = journal("rebuild")?;
        let tx = journal.db.transaction()?;
        answer(&tx, journal.cause, 0, &[call("c1", "read_file"), call("c2", "count_bytes")])?;
        record_call_settled(&tx, &key(0), "c2", "out-2")?;
        record_call_settled(&tx, &key(0), "c1", "out-1")?;
        close_step(&tx, &key(0))?;
        answer(&tx, journal.cause, 1, &[call("c3", "create_file")])?;
        record_call_settled(&tx, &key(1), "c3", "out-3")?;
        let user = raw(r#"{"type":"message","role":"user","content":"hi"}"#)?;
        let items = rebuild_input(&tx, &key(2), user, &crate::step_context::ContextPlan::WHOLE)?;
        assert_eq!(
            serde_json::to_string(&items)?,
            concat!(
                r#"[{"type":"message","role":"user","content":"hi"},"#,
                r#"{"type":"message","role":"assistant","content":"thinking 0"},"#,
                r#"{"type":"function_call","call_id":"c1","name":"read_file","arguments":"{\"path\":\"c1.txt\"}"},"#,
                r#"{"type":"function_call","call_id":"c2","name":"count_bytes","arguments":"{\"path\":\"c2.txt\"}"},"#,
                r#"{"type":"function_call_output","call_id":"c1","output":"out-1"},"#,
                r#"{"type":"function_call_output","call_id":"c2","output":"out-2"},"#,
                r#"{"type":"message","role":"assistant","content":"thinking 1"},"#,
                r#"{"type":"function_call","call_id":"c3","name":"create_file","arguments":"{\"path\":\"c3.txt\"}"},"#,
                r#"{"type":"function_call_output","call_id":"c3","output":"out-3"}]"#,
            )
        );
        Ok(())
    }

    /// Owner, 2026-12-11: a turn has no step limit. Well past the old budget of 96, a turn
    /// whose last step still asked for tools steps again, and the next request is admitted.
    #[test]
    fn a_turn_has_no_step_limit() -> Result<()> {
        let mut journal = journal("no-step-limit")?;
        let tx = journal.db.transaction()?;
        let steps = 200;
        for step in 0..steps {
            let id = format!("c{step}");
            answer(&tx, journal.cause, step, &[call(&id, "read_file")])?;
            record_call_settled(&tx, &key(step), &id, "out")?;
            close_step(&tx, &key(step))?;
        }
        assert_eq!(next_action(&tx, RUN, TURN)?, NextAction::BuildNextStep { step: steps });
        assert_eq!(refusal(record_requested(&tx, &key(steps), journal.cause, &raw("{}")?)), None);
        Ok(())
    }

    /// A workspace `synth-code.toml` written before 2026-12-11 may still set the retired
    /// `turn_step_budget`; it loads, and the value limits nothing.
    #[test]
    fn a_retired_workspace_step_budget_is_ignored() -> Result<()> {
        let mut journal = journal("retired-step-budget")?;
        crate::temper_config::write_workspace_override(
            &journal.dir,
            "[temper.limits]\n",
            "[temper.limits]\nturn_step_budget = 2\n",
        )?;
        let tx = journal.db.transaction()?;
        for step in 0..3 {
            let id = format!("c{step}");
            answer(&tx, journal.cause, step, &[call(&id, "read_file")])?;
            record_call_settled(&tx, &key(step), &id, "out")?;
            close_step(&tx, &key(step))?;
        }
        assert_eq!(next_action(&tx, RUN, TURN)?, NextAction::BuildNextStep { step: 3 });
        Ok(())
    }

    #[path = "command_rows.rs"]
    mod command_rows;
    #[path = "plugin_rows.rs"]
    mod plugin_rows;

    #[test]
    fn automation_refusal_names_only_the_invalid_field() -> Result<()> {
        let summary = serde_json::from_str(
            r#"{"code":"automation_arguments_invalid","cause":"unknown field `id`, expected one of `automation_id`"}"#,
        )?;
        let (_, preview) = classify_workspace_refusal(Some("temper_automation_refused"), Some(&summary));
        assert_eq!(preview, "Automation refused · unknown field id");
        Ok(())
    }

    /// 09B: every refusal the automation authority types reaches the row; a digest or spec never does.
    #[test]
    fn automation_refusal_always_says_its_recorded_reason() -> Result<()> {
        for (refusal, expected) in [
            (r#"{"code":"automation_arguments_invalid","cause":"missing field `label` at line 1 column 9"}"#, "missing field label"),
            (r#"{"code":"automation_arguments_invalid","cause":"expected value at line 1 column 1"}"#, "request not valid"),
            (r#"{"code":"automation_states_invalid","cause":"state done is not reachable"}"#, "states invalid"),
            (r#"{"code":"owner_approval_required","cause":"owner approval_digest=abc123 required"}"#, "owner approval required"),
        ] {
            let summary = serde_json::from_str(refusal)?;
            let (outcome, preview) = classify_workspace_refusal(Some("temper_automation_refused"), Some(&summary));
            assert!(matches!(outcome, ToolOutcome::Failed));
            assert_eq!(preview, format!("Automation refused · {expected}"));
        }
        Ok(())
    }

    /// q6149c7 02B: a ChatGPT turn's tool facts all named `inkling-2-mini`.
    #[test]
    fn tool_facts_name_the_turn_provider_and_the_file() -> Result<()> {
        let mut journal = journal("tool-provider")?;
        let tx = journal.db.transaction()?;
        let calls = [call("c1", "read_file")];
        answer(&tx, journal.cause, 0, &calls)?;
        record_workspace_tools_started(&tx, &key(0), "chatgpt-subscription", "core", journal.cause, &calls)?;
        record_call_settled(&tx, &key(0), "c1", r#"{"status":"complete"}"#)?;
        let named: Vec<Option<String>> = tx
            .prepare(
                "SELECT json_extract(payload,'$.actions[0].path') FROM events
                 WHERE run=? AND kind IN ('tool.started','tool.finished') ORDER BY seq",
            )?
            .query_map([RUN], |row| row.get(0))?
            .collect::<rusqlite::Result<_>>()?;
        // The start alone tells an attaching client which file the call read (q6149c23 05B).
        assert_eq!(named, [Some("c1.txt".to_owned()), Some("c1.txt".to_owned())]);
        let actors: Vec<(String, String)> = tx
            .prepare(
                "SELECT e.kind,json_extract(f.actor,'$.id') FROM events e JOIN fact_metadata f USING(run,seq)
                 WHERE e.run=? AND e.kind IN ('tool.started','tool.finished') ORDER BY e.seq",
            )?
            .query_map([RUN], |row| Ok((row.get(0)?, row.get(1)?)))?
            .collect::<rusqlite::Result<_>>()?;
        assert_eq!(actors, [
            ("tool.started".to_owned(), "chatgpt-subscription".to_owned()),
            ("tool.finished".to_owned(), "chatgpt-subscription".to_owned()),
        ]);
        Ok(())
    }

    #[test]
    fn workspace_tool_refusals_report_specific_outcomes_and_paths() -> Result<()> {
        let mut journal = journal("tool-refusal-ux")?;
        let tx = journal.db.transaction()?;
        let calls = vec![
            StepCall {
                call_id: "c1".to_owned(),
                name: "read_file".to_owned(),
                arguments: r#"{"path":"request.staging.toml"}"#.to_owned(),
            },
            StepCall {
                call_id: "c2".to_owned(),
                name: "read_file".to_owned(),
                arguments: r#"{"path":"../escape.txt"}"#.to_owned(),
            },
            StepCall {
                call_id: "c3".to_owned(),
                name: "count_bytes".to_owned(),
                arguments: r#"{"path":"src"}"#.to_owned(),
            },
            StepCall {
                call_id: "c4".to_owned(),
                name: "panel_update".to_owned(),
                arguments: r#"{"op":"mount"}"#.to_owned(),
            },
            StepCall {
                call_id: "c5".to_owned(),
                name: "create_file".to_owned(),
                arguments: r#"{"path":".latexmkrc","content":"x"}"#.to_owned(),
            },
        ];
        answer(&tx, journal.cause, 0, &calls)?;
        record_workspace_tools_started(&tx, &key(0), "inkling-2-mini", "core", journal.cause, &calls)?;
        record_call_settled(&tx, &key(0), "c1", r#"{"status":"refused","code":"target_not_found"}"#)?;
        record_call_settled(&tx, &key(0), "c2", r#"{"status":"refused","code":"invalid_target"}"#)?;
        record_call_settled(
            &tx,
            &key(0),
            "c3",
            r#"{"status":"refused","code":"bounded_regular_file_required"}"#,
        )?;
        record_call_settled(
            &tx, &key(0), "c4",
            r#"{"status":"complete","output":{"status":"refused","refusal":{"code":"already_mounted"}}}"#,
        )?;
        record_call_settled(&tx, &key(0), "c5", r#"{"status":"refused","code":"hidden_target_refused"}"#)?;
        let rows: Vec<(String, String, String)> = {
            let mut stmt = tx.prepare(
                "SELECT json_extract(payload,'$.tool_id'),
                        json_extract(payload,'$.outcome'),
                        json_extract(payload,'$.preview[0]')
                 FROM events
                 WHERE run=? AND kind='tool.finished'
                 ORDER BY seq",
            )?;
            stmt.query_map([RUN], |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)))?
                .collect::<rusqlite::Result<Vec<_>>>()?
        };
        assert_eq!(
            rows,
            vec![
                ("c1".to_owned(), "failed".to_owned(), "File not found · request.staging.toml".to_owned()),
                (
                    "c2".to_owned(),
                    "declined".to_owned(),
                    "Path outside workspace or invalid · ../escape.txt".to_owned(),
                ),
                ("c3".to_owned(), "failed".to_owned(), "Not a bounded regular file · src".to_owned()),
                ("c4".to_owned(), "failed".to_owned(), "View already mounted".to_owned()),
                ("c5".to_owned(), "declined".to_owned(), "Hidden file or folder · .latexmkrc".to_owned()),
            ]
        );
        Ok(())
    }

    #[test]
    fn settle_is_idempotent_after_inferred_finish_on_aborted_turn_and_fails_closed_otherwise() -> Result<()> {
        let setup = |label: &str, phase: &str, inferred: bool, outcome: &str, with_turn_finished: bool| -> Result<Journal> {
            let mut j = journal(label)?;
            let tx = j.db.transaction()?;
            let calls = vec![call("c1", "glyph_mount")];
            tx.execute(
                "INSERT INTO jobs(run,id,seq,revision,provider,phase) VALUES(?1,?2,?3,'rev','chatgpt-subscription',?4)",
                params![RUN, TURN, j.cause, phase],
            )?;
            answer(&tx, j.cause, 0, &calls)?;
            record_workspace_tools_started(&tx, &key(0), "inkling-2-mini", "core", j.cause, &calls)?;
            // A ChatGPT turn's start as 0.0.6 wrote it: Inkling's name, no file.
            tx.execute(
                "UPDATE events SET payload=json_set(payload,'$.actions',json('[]')) WHERE run=?1 AND kind='tool.started'",
                [RUN],
            )?;
            record_awaiting_approval(&tx, &key(0), "c1", "eff-1")?;
            if inferred {
                let facts = TurnFacts {
                    tx: &tx,
                    run: RUN,
                    turn: TURN,
                    reservation: j.cause,
                    provider: "chatgpt-subscription",
                    role: "core",
                };
                facts.close_open_tools(outcome == "cancelled")?;
            } else {
                let mut tool = workspace_tool("c1", "command", "glyph_mount");
                tool.outcome = Some(ToolOutcome::Completed);
                TurnFacts {
                    tx: &tx,
                    run: RUN,
                    turn: TURN,
                    reservation: j.cause,
                    provider: "inkling-2-mini",
                    role: "core",
                }
                .adapter_update(AdapterFact::ToolFinished(tool))?;
            }
            if with_turn_finished {
                append_explicit(
                    &tx,
                    RUN,
                    "turn.finished",
                    j.cause,
                    serde_json::json!({"outcome":{"kind":"failed"},"provider":"chatgpt-subscription","role":"core","message_ids":[]}),
                    key(0).metadata(SubjectId::Turn(TURN)),
                )?;
            }
            tx.commit()?;
            Ok(j)
        };

        // Positive controls: inferred incomplete on unknown job, inferred cancelled on cancelled job.
        for (label, phase, outcome) in [
            ("unknown-incomplete", "unknown", "incomplete"),
            ("cancelled-cancelled", "cancelled", "cancelled"),
            ("refused-incomplete", "refused", "incomplete"),
        ] {
            let mut j = setup(label, phase, true, outcome, true)?;
            let tx = j.db.transaction()?;
            record_call_settled(&tx, &key(0), "c1", r#"{"status":"complete"}"#)?;
            record_call_settled(&tx, &key(0), "c1", r#"{"status":"complete"}"#)?;
            let finish_count: i64 = tx.query_row(
                "SELECT count(*) FROM events WHERE run=? AND kind='tool.finished'",
                [RUN],
                |row| row.get(0),
            )?;
            assert_eq!(finish_count, 1, "{label} must not duplicate tool.finished");
            tx.commit()?;
        }

        // Negative controls: genuinely corrupted states must still fail closed.
        for (label, phase, inferred, outcome, with_turn_finished) in [
            ("non-inferred-finish", "unknown", false, "completed", true),
            ("active-awaiting-job", "awaiting_approval", true, "incomplete", true),
            ("missing-turn-finished", "unknown", true, "incomplete", false),
        ] {
            let mut j = setup(label, phase, inferred, outcome, with_turn_finished)?;
            let tx = j.db.transaction()?;
            let Err(err) = record_call_settled(&tx, &key(0), "c1", r#"{"status":"complete"}"#) else {
                anyhow::bail!("{label}: expected fail-closed refusal");
            };
            assert!(
                err.to_string().contains("Tool refuses finish from finished"),
                "{label}: unexpected error: {err}"
            );
        }
        Ok(())
    }
}
