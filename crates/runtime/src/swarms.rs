//! Core lane tools for Temper and Jesterky swarms (`swarm_launch`, `swarm_status`, `swarm_cancel`).
//!
//! `swarm_launch` validates parameters, asks `swarm_adapter.py` for the card (who pays, the model, the caps, the
//! highest price) and proposes exactly that card to the owner (`Action::SwarmLaunch`): the effect's digest binds it.
//! On approval, delivery hands the card back unchanged. The adapter starts it only while every value still holds.
//! The launch row stands in `swarm_launches_v2`. The ticker polls active launches (`notify_terminal`), journals
//! `swarm.completed`, and fires a `wake.fired` input (`swarm:<swarm_id>`) so Core wakes with the
//! winning artifact or failure without shell polling.

use std::{
    fs::{File, OpenOptions},
    io::{ErrorKind, Read},
    os::unix::fs::OpenOptionsExt,
    path::{Path, PathBuf},
    time::Duration,
};

use anyhow::{Context, Result, ensure};
use rusqlite::{OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use serde_json::{
    Value, json,
    value::{RawValue, to_raw_value},
};

use crate::{
    agent_tools::LaneTool,
    effect_delivery::{ProposalOrigin, file_authority::ApplyFailure},
    effect_refusal::{EffectRefusal, bounded_cause},
    files::Action,
    journal::ProposalInput,
    run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId},
    tool_registry::{
        StepContext, ToolCall, ToolDispatch, ToolRefusalCode, complete, effect_id, refused,
        refused_with,
    },
};

mod adapter;
mod watch;

use adapter::Ask;
use watch::{Close, Look, look};

pub(crate) const LAUNCH_TOOL: &str = "swarm_launch";
pub(crate) const STATUS_TOOL: &str = "swarm_status";
pub(crate) const CANCEL_TOOL: &str = "swarm_cancel";
pub(crate) const COMPLETED_FACT: &str = "swarm.completed";
const SNAPSHOT_SCHEMA: &str = "synth.jesterky-swarm.v2";
const GOAL_CHARS_MAX: usize = engine_core::limits::CORE_SWARM_GOAL_CHARS_MAX;
const MODEL_CHARS_MAX: usize = engine_core::limits::CORE_SWARM_MODEL_CHARS_MAX;
const TASK_ITEMS_MAX: usize = engine_core::limits::CORE_SWARM_TASK_ITEMS_MAX;
const TASK_CHARS_MAX: usize = engine_core::limits::CORE_SWARM_TASK_CHARS_MAX;
const WORKERS_MIN: u32 = engine_core::limits::CORE_SWARM_WORKERS_MIN;
const WORKERS_MAX: u32 = engine_core::limits::CORE_SWARM_WORKERS_MAX;
const CALLS_MIN: u32 = engine_core::limits::CORE_SWARM_CALLS_MIN;
const CALLS_MAX: u32 = engine_core::limits::CORE_SWARM_CALLS_MAX;
const WALL_CLOCK_MIN: u64 = engine_core::limits::CORE_SWARM_WALL_CLOCK_MIN_SECONDS;
const WALL_CLOCK_MAX: u64 = engine_core::limits::CORE_SWARM_WALL_CLOCK_MAX_SECONDS;
const COST_USD_MIN: u32 = engine_core::limits::CORE_SWARM_COST_MIN_USD;
const COST_USD_MAX: u32 = engine_core::limits::CORE_SWARM_COST_MAX_USD;
const RESULT_PREVIEW_MAX: usize = engine_core::limits::CORE_SWARM_RESULT_PREVIEW_MAX;
const OUTPUT_TAIL_MAX: usize = engine_core::limits::CORE_SWARM_OUTPUT_TAIL_MAX;
const SNAPSHOT_BYTES_MAX: u64 = engine_core::limits::CORE_SWARM_SNAPSHOT_BYTES_MAX;
const LAUNCH_TIMEOUT: Duration = Duration::from_secs(engine_core::limits::CORE_SWARM_LAUNCH_TIMEOUT_SECONDS);
const SWARM_POLL_MS: i64 = engine_core::limits::CORE_SWARM_POLL_MS;
const DEFAULT_LIST_LIMIT: usize = engine_core::limits::CORE_SWARM_DEFAULT_LIST_LIMIT;
const MAX_LIST_LIMIT: usize = engine_core::limits::CORE_SWARM_MAX_LIST_LIMIT;

/// Migration steps `swarm_launches_v1` and `swarm_launches_v2`: Core-launched swarms until their completion wake fires.
/// The rows of version 1 name swarms that no person agreed to by payer and price. They stay readable, and no end of
/// theirs is looked for or wakes Core: `swarms_left.py` lists, stops and closes them.
pub(crate) const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS swarm_launches_v1(
    run TEXT NOT NULL REFERENCES runs,
    effect_id TEXT NOT NULL,
    swarm_id TEXT NOT NULL,
    snapshot_path TEXT NOT NULL,
    notice_seq INTEGER,
    PRIMARY KEY(run,effect_id));
CREATE INDEX IF NOT EXISTS swarm_launches_active
    ON swarm_launches_v1(run) WHERE notice_seq IS NULL;
CREATE TABLE IF NOT EXISTS swarm_launches_v2(
    run TEXT NOT NULL REFERENCES runs,
    effect_id TEXT NOT NULL,
    swarm_id TEXT NOT NULL,
    snapshot_path TEXT NOT NULL,
    notice_seq INTEGER,
    PRIMARY KEY(run,effect_id));
CREATE INDEX IF NOT EXISTS swarm_launches_v2_active
    ON swarm_launches_v2(run) WHERE notice_seq IS NULL;";

/// Migration step `swarm_launches_v2_ends`: when the longest time of a launch is over. Nothing was launched before it.
pub(crate) fn migrate_ends(tx: &Transaction<'_>) -> Result<()> {
    let present: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM pragma_table_info('swarm_launches_v2') WHERE name='ends_by_ms')",
        [],
        |row| row.get(0),
    )?;
    if !present {
        tx.execute_batch("ALTER TABLE swarm_launches_v2 ADD COLUMN ends_by_ms INTEGER NOT NULL DEFAULT 0")?;
    }
    Ok(())
}

/// The one switch, read from the file that Python reads. While it is off, no agent sees or calls these tools, the
/// shipped policy grants them to nobody, and nothing is started; the adapter refuses as well.
const SWARMS_OFFERED: bool = switch(include_str!("../../../python/src/synth_code/swarms_offered.py").as_bytes());

/// The value on the last line of FILE. A file that says neither stops the build.
const fn switch(file: &[u8]) -> bool {
    match (ends_with(file, b"\nSWARMS_OFFERED: Final = True\n"), ends_with(file, b"\nSWARMS_OFFERED: Final = False\n")) {
        (true, false) => true,
        (false, true) => false,
        _ => panic!("swarms_offered.py ends with neither `SWARMS_OFFERED: Final = True` nor `= False`"),
    }
}

const fn ends_with(text: &[u8], end: &[u8]) -> bool {
    if text.len() < end.len() {
        return false;
    }
    let mut at = 0;
    while at < end.len() {
        if text[text.len() - end.len() + at] != end[at] {
            return false;
        }
        at += 1;
    }
    true
}

/// GRANTED to the role class CLASS, with the swarm tools as they belong to it: Core has them by the SHIPPED policy
/// exactly while they are offered, and no other class ever has them, whatever a file says.
pub(crate) fn grant(class: &str, shipped: bool, offered: bool, mut granted: Vec<String>) -> Vec<String> {
    if class != "core" {
        granted.retain(|tool| !is_swarm_tool(tool));
    } else if shipped && offered {
        granted.extend([LAUNCH_TOOL, STATUS_TOOL, CANCEL_TOOL].map(str::to_owned));
    }
    granted
}

/// Whether `name` is a swarm tool, offered or not.
pub(crate) fn is_swarm_tool(name: &str) -> bool {
    matches!(name, LAUNCH_TOOL | STATUS_TOOL | CANCEL_TOOL)
}

pub(crate) const fn offered() -> bool {
    SWARMS_OFFERED
}

pub(crate) const LAUNCH: LaneTool = LaneTool {
    name: LAUNCH_TOOL,
    description: "Propose launching a Temper proof swarm or Jesterky parallel swarm on an owner approval card (paid spend). Use for independent proof strategies or after a >=3-attempt plateau. After approval, end your turn; the runtime wakes you on completion with the winning result or failure. Do not poll in a shell.",
    parameters: LAUNCH_SCHEMA,
    handler: launch_handler,
};

pub(crate) const STATUS: LaneTool = LaneTool {
    name: STATUS_TOOL,
    description: "Read bounded status for one swarm by swarm_id, or list recent swarms when swarm_id is null.",
    parameters: STATUS_SCHEMA,
    handler: status_handler,
};

pub(crate) const CANCEL: LaneTool = LaneTool {
    name: CANCEL_TOOL,
    description: "Ask one swarm this session launched to stop. Its own process ends the workers.",
    parameters: CANCEL_SCHEMA,
    handler: cancel_handler,
};

const LAUNCH_SCHEMA: &str = r#"{
    "type": "object",
    "properties": {
        "mode": {"type": "string", "enum": ["temper", "jesterky"], "description": "temper for reactive quorum/pipeline swarms; jesterky for parallel map fan-out."},
        "harness": {"type": "string", "enum": ["opencode", "codex", "claude"], "description": "Native harness that runs each worker."},
        "model": {"type": ["string", "null"], "description": "Optional model identifier (for example deepseek/deepseek-reasoner), or null for harness default."},
        "goal": {"type": "string", "description": "Clear goal for the swarm workers (at most 2000 bytes)."},
        "tasks": {"type": ["array", "null"], "items": {"type": "string"}, "description": "Optional subtask list (jesterky) or strategy hints (temper), at most 16 items, or null."},
        "max_workers": {"type": "integer", "minimum": 1, "maximum": 8, "description": "Maximum concurrent workers (1..=8)."},
        "max_calls": {"type": "integer", "minimum": 1, "maximum": 64, "description": "Maximum total worker calls (1..=64)."},
        "wall_clock_seconds": {"type": "integer", "minimum": 30, "maximum": 1800, "description": "Hard wall-clock cap in seconds (30..=1800)."},
        "max_cost_usd": {"type": "integer", "minimum": 1, "maximum": 50, "description": "Highest price in US dollars (1..=50). The card says whether the harness reports a price at all."}
    },
    "required": ["mode", "harness", "model", "goal", "tasks", "max_workers", "max_calls", "wall_clock_seconds", "max_cost_usd"],
    "additionalProperties": false
}"#;

const STATUS_SCHEMA: &str = r#"{"type":"object","properties":{"swarm_id":{"type":["string","null"],"description":"Swarm ID to inspect, or null to list recent swarms."},"limit":{"type":["integer","null"],"minimum":1,"maximum":50,"description":"Maximum recent swarms to return when swarm_id is null (default 10)."}},"required":["swarm_id","limit"],"additionalProperties":false}"#;
const CANCEL_SCHEMA: &str = r#"{"type":"object","properties":{"swarm_id":{"type":"string","description":"ID of the swarm to cancel."}},"required":["swarm_id"],"additionalProperties":false}"#;

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum SwarmMode { Temper, Jesterky }

impl SwarmMode {
    const fn as_str(self) -> &'static str {
        match self { Self::Temper => "temper", Self::Jesterky => "jesterky" }
    }
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum SwarmHarness { Opencode, Mirror, Codex, Claude }

impl SwarmHarness {
    const fn as_str(self) -> &'static str {
        match self {
            Self::Opencode => "opencode",
            Self::Mirror => "mirror",
            Self::Codex => "codex",
            Self::Claude => "claude",
        }
    }
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct LaunchArgs {
    mode: SwarmMode,
    harness: SwarmHarness,
    model: Option<String>,
    goal: String,
    tasks: Option<Vec<String>>,
    max_workers: u32,
    max_calls: u32,
    wall_clock_seconds: u64,
    max_cost_usd: u32,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct StatusArgs { swarm_id: Option<String>, limit: Option<usize> }

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct CancelArgs { swarm_id: String }

/// The body of an `Action::SwarmLaunch`: the card of `swarm_card.py`, whole and with its own digest.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub(crate) struct SwarmProposal {
    tool: String,
    approval: String,
    card: Value,
}

/// Receipt returned to the parked tool call when the approved swarm launches.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub(crate) struct LaunchReceipt {
    pub(crate) swarm_id: String,
    pub(crate) state: String,
    pub(crate) snapshot_path: String,
    /// When its longest time is over, on the wall clock.
    pub(crate) ends_by_ms: i64,
}

fn refusal(stage: &str, code: &str, cause: impl AsRef<str>) -> EffectRefusal {
    EffectRefusal { code: code.to_owned(), stage: stage.to_owned(), cause: bounded_cause(cause.as_ref()) }
}

fn invalid_launch(cause: impl AsRef<str>) -> EffectRefusal {
    refusal(LAUNCH_TOOL, "swarm_arguments_invalid", cause)
}

/// Validate `swarm_launch` JSON arguments and say them in the words of `swarm_adapter.py`, for a swarm in WORKSPACE.
fn validated_launch(raw: &str, workspace: &Path) -> Result<Value, EffectRefusal> {
    let args: LaunchArgs =
        serde_json::from_str(raw).map_err(|error| invalid_launch(format!("schema: {error}")))?;
    let goal = args.goal.trim();
    if goal.is_empty() || goal.len() > GOAL_CHARS_MAX || goal.contains('\0') {
        return Err(invalid_launch(format!("goal must be non-empty UTF-8 up to {GOAL_CHARS_MAX} bytes")));
    }
    let model = match args.model {
        Some(raw_model) => {
            let trimmed = raw_model.trim();
            if trimmed.is_empty() || trimmed.len() > MODEL_CHARS_MAX
                || trimmed.chars().any(|c| c.is_control() || c.is_whitespace())
            {
                return Err(invalid_launch("model must be a single token without whitespace or control characters"));
            }
            Some(trimmed.to_owned())
        }
        None => None,
    };
    let tasks = match args.tasks {
        Some(items) => {
            if items.len() > TASK_ITEMS_MAX {
                return Err(invalid_launch(format!("tasks may have at most {TASK_ITEMS_MAX} items")));
            }
            let mut cleaned = Vec::with_capacity(items.len());
            for item in items {
                let text = item.trim();
                if text.is_empty() || text.len() > TASK_CHARS_MAX || text.contains('\0') {
                    return Err(invalid_launch(format!("each task must be non-empty and at most {TASK_CHARS_MAX} bytes")));
                }
                cleaned.push(text.to_owned());
            }
            cleaned
        }
        None => Vec::new(),
    };
    if !(WORKERS_MIN..=WORKERS_MAX).contains(&args.max_workers) {
        return Err(invalid_launch(format!("max_workers must be in {WORKERS_MIN}..={WORKERS_MAX}")));
    }
    if !(CALLS_MIN..=CALLS_MAX).contains(&args.max_calls) {
        return Err(invalid_launch(format!("max_calls must be in {CALLS_MIN}..={CALLS_MAX}")));
    }
    if args.max_workers > args.max_calls {
        return Err(invalid_launch("max_workers must not exceed max_calls"));
    }
    if !(WALL_CLOCK_MIN..=WALL_CLOCK_MAX).contains(&args.wall_clock_seconds) {
        return Err(invalid_launch(format!("wall_clock_seconds must be in {WALL_CLOCK_MIN}..={WALL_CLOCK_MAX}")));
    }
    if !(COST_USD_MIN..=COST_USD_MAX).contains(&args.max_cost_usd) {
        return Err(invalid_launch(format!("max_cost_usd must be in {COST_USD_MIN}..={COST_USD_MAX}")));
    }
    let parts = match args.mode { SwarmMode::Temper => "strategies", SwarmMode::Jesterky => "tasks" };
    Ok(json!({
        "goal": goal, "kind": args.mode.as_str(), "harness": args.harness.as_str(), "model": model, (parts): tasks,
        "workspace": workspace.to_string_lossy(), "max_workers": args.max_workers, "max_calls": args.max_calls,
        "max_wall_seconds": args.wall_clock_seconds, "max_cost_usd": args.max_cost_usd,
    }))
}

fn launch_handler(tx: &Transaction, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<ToolDispatch> {
    if !SWARMS_OFFERED {
        return Ok(refused(ToolRefusalCode::ToolNotGranted));
    }
    propose_launch(tx, step, call, &adapter::ask)
}

fn propose_launch(tx: &Transaction, step: &StepContext<'_>, call: &ToolCall<'_>, ask: Ask<'_>) -> Result<ToolDispatch> {
    // The project this journal and all its runs belong to, not the folder the runtime happens to work in.
    let workspace = crate::monitors::store::bound_workspace(tx)?.context("swarm_project_unknown")?;
    let request = match validated_launch(call.arguments, &workspace) {
        Ok(request) => request,
        Err(refusal) => return Ok(refused_with(ToolRefusalCode::ToolArgumentsInvalid, refusal)),
    };
    let digest_id = effect_id(step.identity, step.step, call.call_id);
    let effect = format!("swarm-launch-{}", &digest_id[..32]);
    if let Some(digest) = tx
        .query_row("SELECT digest FROM effects WHERE run=?1 AND id=?2", [step.run, effect.as_str()], |row| row.get(0))
        .optional()?
    {
        return Ok(ToolDispatch::AwaitingApproval { effect_id: effect, digest });
    }
    let answer = ask(&json!({"do": "card", "request": request})).and_then(|answer| adapter::part(answer, "card"));
    let card = match answer {
        Ok(card) => card,
        // Making a card starts nothing, so no answer is a refusal too.
        Err(ApplyFailure::Refused(error) | ApplyFailure::InDoubt(error)) => {
            let why = crate::effect_refusal::of_error(&error)
                .unwrap_or_else(|| refusal(LAUNCH_TOOL, "swarm_card_unavailable", error.to_string()));
            return Ok(refused_with(ToolRefusalCode::ToolUnavailable, why));
        }
    };
    let proposal = SwarmProposal { tool: LAUNCH_TOOL.to_owned(), approval: "paid_spend".to_owned(), card };
    let receipt = crate::effect_delivery::propose(
        tx,
        step.run,
        ProposalInput {
            cause: step.cause,
            origin: ProposalOrigin::Turn { id: step.turn, actor: step.actor },
            action: Action::SwarmLaunch,
            before: None,
            name: format!("{effect}.json"),
            effect,
            content: serde_json::to_string_pretty(&proposal)?,
        },
    )?;
    Ok(ToolDispatch::AwaitingApproval { effect_id: receipt.effect, digest: receipt.digest })
}

/// The folder of all swarms: `swarms` in Synth Code's own folder, which no agent may read (`credential_files.rs`).
pub(crate) fn store_dir() -> Result<PathBuf> {
    if let Ok(home) = std::env::var("SYNTH_CODE_HOME") {
        let trimmed = home.trim();
        if !trimmed.is_empty() { return Ok(PathBuf::from(trimmed).join("swarms")); }
    }
    let home = std::env::var_os("HOME").context("swarm_home_unset")?;
    Ok(PathBuf::from(home).join(".synth-code").join("swarms"))
}

fn valid_swarm_id(id: &str) -> bool {
    let bytes = id.as_bytes();
    (1..=96).contains(&bytes.len())
        && bytes[0].is_ascii_alphanumeric()
        && bytes.iter().all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b'-'))
}

fn truncate_str(raw: &str, max_bytes: usize) -> String {
    if raw.len() <= max_bytes { return raw.to_owned(); }
    let mut end = max_bytes.saturating_sub(3);
    while end > 0 && !raw.is_char_boundary(end) { end -= 1; }
    format!("{}...", &raw[..end])
}

fn read_snapshot(path: &Path) -> Result<Option<Value>> {
    let file = match File::open(path) {
        Ok(file) => file,
        Err(error) if error.kind() == ErrorKind::NotFound => return Ok(None),
        Err(error) => return Err(error.into()),
    };
    let mut bytes = Vec::new();
    file.take(SNAPSHOT_BYTES_MAX + 1).read_to_end(&mut bytes)?;
    if bytes.len() as u64 > SNAPSHOT_BYTES_MAX { return Ok(None); }
    let Ok(doc) = serde_json::from_slice::<Value>(&bytes) else { return Ok(None); };
    Ok((doc.get("schema").and_then(Value::as_str) == Some(SNAPSHOT_SCHEMA)).then_some(doc))
}

fn bounded_summary(doc: &Value, include_nodes: bool) -> Value {
    let mut nodes_out = Vec::new();
    if include_nodes && let Some(nodes) = doc.get("nodes").and_then(Value::as_object) {
        for (id, node) in nodes {
            let tail: Vec<String> = node.get("output").and_then(Value::as_array).map(|arr| {
                arr.iter().rev().take(OUTPUT_TAIL_MAX).collect::<Vec<_>>().into_iter().rev()
                    .filter_map(Value::as_str).map(|line| truncate_str(line, 240)).collect()
            }).unwrap_or_default();
            nodes_out.push(json!({
                "id": id,
                "key": node.get("key").and_then(Value::as_str).unwrap_or(id),
                "status": node.get("status").and_then(Value::as_str).unwrap_or("pending"),
                "strategy": node.get("strategy").and_then(Value::as_str).unwrap_or(""),
                "activity": truncate_str(node.get("activity").and_then(Value::as_str).unwrap_or(""), 160),
                "result": truncate_str(node.get("result").and_then(Value::as_str).unwrap_or(""), 400),
                "elapsed_ms": node.get("elapsed_ms").and_then(Value::as_u64).unwrap_or(0),
                "output_tail": tail,
            }));
        }
    }
    let artifact_keys: Vec<&str> = doc.get("artifacts").and_then(Value::as_object)
        .map(|map| map.keys().map(String::as_str).collect()).unwrap_or_default();
    let cfg = doc.get("config");
    let mut out = json!({
        "swarm_id": doc.get("swarm_id").and_then(Value::as_str).unwrap_or(""),
        "name": doc.get("name").and_then(Value::as_str).unwrap_or(""),
        "mode": doc.get("kind").and_then(Value::as_str).unwrap_or(""),
        "template": doc.get("template").and_then(Value::as_str).unwrap_or(""),
        "harness": cfg.and_then(|c| c.get("harness")).and_then(Value::as_str).unwrap_or(""),
        "model": cfg.and_then(|c| c.get("model")).and_then(Value::as_str),
        "state": doc.get("state").and_then(Value::as_str).unwrap_or("unknown"),
        "current_state": doc.get("current_state").and_then(Value::as_str).unwrap_or(""),
        "goal": truncate_str(doc.get("goal").and_then(Value::as_str).unwrap_or(""), 400),
        "activity": truncate_str(doc.get("activity").and_then(Value::as_str).unwrap_or(""), 160),
        "quorum_winner": doc.get("quorum_winner").and_then(Value::as_str),
        "result": truncate_str(doc.get("result").and_then(Value::as_str).unwrap_or(""), RESULT_PREVIEW_MAX),
        "budget": doc.get("budget").cloned().unwrap_or(Value::Null),
        "elapsed_ms": doc.get("elapsed_ms").and_then(Value::as_u64).unwrap_or(0),
        "started_at": doc.get("started_at").and_then(Value::as_str),
        "finished_at": doc.get("finished_at").and_then(Value::as_str),
        "manifest_path": doc.get("manifest_path").and_then(Value::as_str),
        "artifacts": artifact_keys,
    });
    if include_nodes { out["nodes"] = Value::Array(nodes_out); }
    out
}

/// MINE: the swarms this run launched, newest first.
fn status_in_dir(dir: &Path, mine: &[String], swarm_id: Option<&str>, limit: Option<usize>) -> Result<ToolDispatch> {
    if let Some(raw_id) = swarm_id {
        let id = raw_id.trim();
        if !valid_swarm_id(id) || !mine.iter().any(|known| known == id) {
            return Ok(refused_with(ToolRefusalCode::ToolArgumentsInvalid, refusal(STATUS_TOOL, "swarm_not_found", format!("this session launched no swarm {raw_id}"))));
        }
        let Some(doc) = read_snapshot(&dir.join(format!("{id}.json")))? else {
            return Ok(refused_with(ToolRefusalCode::ToolArgumentsInvalid, refusal(STATUS_TOOL, "swarm_not_found", format!("swarm not found: {id}"))));
        };
        return complete(&bounded_summary(&doc, true));
    }
    let cap = limit.unwrap_or(DEFAULT_LIST_LIMIT).clamp(1, MAX_LIST_LIMIT);
    let mut swarms = Vec::new();
    for id in mine.iter().take(cap) {
        if let Some(doc) = read_snapshot(&dir.join(format!("{id}.json")))? {
            swarms.push(bounded_summary(&doc, false));
        }
    }
    complete(&json!({ "swarms": swarms, "count": swarms.len() }))
}

fn status_handler(tx: &Transaction, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<ToolDispatch> {
    if !SWARMS_OFFERED {
        return Ok(refused(ToolRefusalCode::ToolNotGranted));
    }
    let Ok(args) = serde_json::from_str::<StatusArgs>(call.arguments) else {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    };
    status_in_dir(&store_dir()?, &launched(tx, step.run)?, args.swarm_id.as_deref(), args.limit)
}

/// Ask the swarm's own process to stop, the way `swarm_store.cancel_swarm` does: a file in its folder. That process
/// ends its workers and writes the end down; nothing here signals a number that was read from a file.
pub(crate) fn cancel_in_dir(dir: &Path, raw_id: &str) -> Result<ToolDispatch> {
    let id = raw_id.trim();
    let not_found = || refused_with(ToolRefusalCode::ToolArgumentsInvalid, refusal(CANCEL_TOOL, "swarm_not_found", format!("swarm not found: {raw_id}")));
    if !valid_swarm_id(id) {
        return Ok(not_found());
    }
    let Some(doc) = read_snapshot(&dir.join(format!("{id}.json")))? else { return Ok(not_found()) };
    let state = doc.get("state").and_then(Value::as_str).unwrap_or("unknown");
    let ended = is_terminal_state(state);
    if !ended {
        let folder = dir.join(id);
        ensure!(folder.symlink_metadata().is_ok_and(|found| found.is_dir()), "swarm_folder_missing: {id}");
        match OpenOptions::new().write(true).create_new(true).mode(0o600).open(folder.join("cancel")) {
            Err(error) if error.kind() != ErrorKind::AlreadyExists => return Err(error).context("swarm_cancel_write"),
            _ => {}
        }
    }
    complete(&json!({"swarm_id": id, "state": state, "cancel_requested": !ended}))
}

/// The swarms this run launched. Another run's or project's swarm is not found.
fn launched(tx: &Transaction<'_>, run: &str) -> Result<Vec<String>> {
    let mut rows = tx.prepare(
        "SELECT swarm_id FROM (SELECT 2 AS version, rowid AS at, run, swarm_id FROM swarm_launches_v2
         UNION ALL SELECT 1, rowid, run, swarm_id FROM swarm_launches_v1) WHERE run=?1 ORDER BY version DESC, at DESC",
    )?;
    Ok(rows.query_map([run], |row| row.get(0))?.collect::<rusqlite::Result<_>>()?)
}

fn cancel_handler(tx: &Transaction, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<ToolDispatch> {
    if !SWARMS_OFFERED {
        return Ok(refused(ToolRefusalCode::ToolNotGranted));
    }
    let Ok(args) = serde_json::from_str::<CancelArgs>(call.arguments) else {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    };
    if !launched(tx, step.run)?.iter().any(|id| id == args.swarm_id.trim()) {
        return Ok(refused_with(ToolRefusalCode::ToolArgumentsInvalid, refusal(CANCEL_TOOL, "swarm_not_found", format!("this session launched no swarm {}", args.swarm_id))));
    }
    cancel_in_dir(&store_dir()?, &args.swarm_id)
}

/// Worker-side delivery for an owner-approved `Action::SwarmLaunch` effect.
pub(crate) fn deliver_launch(run: &str, body: &str) -> Result<Box<RawValue>, ApplyFailure> {
    if !SWARMS_OFFERED {
        return Err(ApplyFailure::Refused(anyhow::anyhow!("swarms_not_offered")));
    }
    start_approved(run, body, &adapter::ask)
}

/// Hand the card back as the owner saw it. The adapter compares every value with what would run now.
fn start_approved(run: &str, body: &str, ask: Ask<'_>) -> Result<Box<RawValue>, ApplyFailure> {
    let proposal: SwarmProposal = serde_json::from_str(body).context("swarm_card_corrupt").map_err(ApplyFailure::Refused)?;
    let started = adapter::part(ask(&json!({"do": "start", "card": proposal.card, "run": run}))?, "started")?;
    let receipt: LaunchReceipt =
        serde_json::from_value(started).context("swarm_launch_output_invalid").map_err(ApplyFailure::InDoubt)?;
    if !valid_swarm_id(&receipt.swarm_id) {
        return Err(ApplyFailure::InDoubt(anyhow::anyhow!("swarm_launch_missing_id")));
    }
    to_raw_value(&receipt).map_err(|error| ApplyFailure::InDoubt(error.into()))
}

/// Record a newly launched swarm inside `Settlement::commit` so the ticker watches it to completion.
pub(crate) fn record_launched(tx: &Transaction<'_>, run: &str, effect_id: &str, output: &RawValue) -> Result<()> {
    let receipt: LaunchReceipt = serde_json::from_str(output.get()).context("swarm_launch_receipt_invalid")?;
    ensure!(valid_swarm_id(&receipt.swarm_id), "swarm_launch_receipt_invalid");
    tx.execute(
        "INSERT OR REPLACE INTO swarm_launches_v2(run,effect_id,swarm_id,snapshot_path,notice_seq,ends_by_ms) VALUES(?1,?2,?3,?4,NULL,?5)",
        params![run, effect_id, receipt.swarm_id, receipt.snapshot_path, receipt.ends_by_ms],
    )?;
    Ok(())
}

/// Told when neither the swarm nor its closing gave an end. What it leaves is not known, and that is said.
const NO_WORD: &str = "It gave no word of its end in its longest time. Some of its processes may still run.";

fn is_terminal_state(state: &str) -> bool {
    matches!(state, "completed" | "succeeded" | "proved" | "done" | "failed" | "errored" | "timed_out" | "budget_exceeded" | "cancelled" | "canceled")
}

/// Ticker hook (`wakes::ticker::journal_pass`): watch Core-launched swarms and emit one
/// `swarm.completed` fact + Core wake when a swarm reaches a terminal state.
pub(crate) fn notify_terminal(tx: &Transaction<'_>, observed_ms: i64) -> Result<Option<i64>> {
    // An older journal may name swarms. While they are off, their end starts no paid turn and nobody looks for it.
    if !SWARMS_OFFERED {
        return Ok(None);
    }
    notify_ended(tx, observed_ms, &watch::close)
}

fn notify_ended(tx: &Transaction<'_>, observed_ms: i64, close: Close<'_>) -> Result<Option<i64>> {
    let active: Vec<(String, String, String, String, i64)> = {
        let mut stmt = tx.prepare(
            "SELECT s.run, s.effect_id, s.swarm_id, s.snapshot_path, s.ends_by_ms
             FROM swarm_launches_v2 s
             WHERE s.notice_seq IS NULL
               AND NOT EXISTS(SELECT 1 FROM run_state rs WHERE rs.run=s.run AND rs.phase != ?1)
             ORDER BY s.run, s.effect_id",
        )?;
        stmt.query_map([engine_core::lifecycle::Run::Active.phase()], |row| {
            Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?, row.get(4)?))
        })?
        .collect::<rusqlite::Result<_>>()?
    };
    let mut still_running = false;
    for (run, effect_id, swarm_id, snapshot_path, ends_by_ms) in active {
        let path = Path::new(&snapshot_path);
        // A record that cannot be read has no end either; the longest time still holds for it.
        let mut doc = read_snapshot(path).unwrap_or_else(|error| {
            eprintln!("swarm_record_unreadable swarm={swarm_id} error={error:#}");
            None
        }).unwrap_or(Value::Null);
        let mut state = doc.get("state").and_then(Value::as_str).unwrap_or("running").to_ascii_lowercase();
        if !is_terminal_state(&state) {
            let seen = look(&path.with_extension(""), ends_by_ms, observed_ms);
            if seen != Look::Silent {
                if seen != Look::Works { close(&swarm_id, seen == Look::Overdue); }
                still_running = true;
                continue;
            }
            state = "failed".to_owned();
            doc = json!({"schema": SNAPSHOT_SCHEMA, "result": NO_WORD});
        }
        let summary = bounded_summary(&doc, false);
        let payload = json!({
            "swarm_id": swarm_id, "launch_effect": effect_id, "state": state,
            "current_state": summary["current_state"], "quorum_winner": summary["quorum_winner"],
            "result": summary["result"], "artifacts": summary["artifacts"],
            "elapsed_ms": summary["elapsed_ms"], "manifest_path": summary["manifest_path"],
        });
        let latest: i64 = tx.query_row("SELECT COALESCE(max(seq), 0) FROM events WHERE run=?1", [&run], |r| r.get(0))?;
        let seq = crate::journal::append_explicit(
            tx, &run, COMPLETED_FACT, latest, payload.clone(),
            FactMetadata {
                actor: ActorRef::Engine,
                cause: CauseRef::Effect(&effect_id),
                subject: SubjectId::Effect(&effect_id),
                turn: None,
                kind_version: 1,
            },
        )?;
        tx.execute("UPDATE swarm_launches_v2 SET notice_seq=?1 WHERE run=?2 AND effect_id=?3", params![seq, run, effect_id])?;
        crate::wakes::fire_swarm(tx, &run, &swarm_id, seq, observed_ms, payload)?;
    }
    Ok(still_running.then(|| observed_ms.saturating_add(SWARM_POLL_MS)))
}

#[cfg(test)]
mod tests {
    use super::*;
    use anyhow::ensure;

    fn valid_launch_args() -> Value {
        json!({
            "mode": "temper", "harness": "opencode", "model": "deepseek/deepseek-reasoner",
            "goal": "Prove Lemma 3.2 in Solution.lean",
            "tasks": ["direct_structural", "mathlib_reduction"],
            "max_workers": 3, "max_calls": 12, "wall_clock_seconds": 900, "max_cost_usd": 2
        })
    }

    #[test]
    fn the_switch_is_the_last_line_of_the_python_file() {
        assert!(switch(b"x\nSWARMS_OFFERED: Final = True\n"));
        assert!(!switch(b"SWARMS_OFFERED: Final = True\nSWARMS_OFFERED: Final = False\n"));
        for unclear in ["", "\nSWARMS_OFFERED = True\n", "\nSWARMS_OFFERED: Final = True", "\nSWARMS_OFFERED: Final = 1\n"] {
            assert!(std::panic::catch_unwind(|| switch(unclear.as_bytes())).is_err(), "{unclear:?}");
        }
    }

    #[test]
    fn the_shipped_policy_gives_core_alone_the_swarm_tools_and_only_while_they_are_offered() {
        let all = [LAUNCH_TOOL, STATUS_TOOL, CANCEL_TOOL].map(str::to_owned).to_vec();
        let queue = vec!["queue_to".to_owned()];
        assert_eq!(grant("core", true, false, queue.clone()), queue);
        assert_eq!(grant("core", true, true, queue.clone()), [queue.clone(), all.clone()].concat());
        assert_eq!(grant("core", false, true, queue.clone()), queue, "a person's own file says it all");
        for class in ["subagent", "sideagent", "advisor", "manager"] {
            for (shipped, offered) in [(true, true), (false, true), (true, false)] {
                assert_eq!(grant(class, shipped, offered, [queue.clone(), all.clone()].concat()), queue, "{class}");
            }
        }
    }

    /// The card as `swarm_card.py` answers it, with what a test looks at.
    fn card_of(request: &Value) -> Value {
        json!({"payer": {"label": "A key", "account": "0123"}, "goal": request["goal"], "digest": "d".repeat(64),
               "caps": {"wall_seconds": 900.0, "cost_usd": 2.0}})
    }

    #[test]
    fn launch_validation_says_every_limit_and_rejects_bad_args() -> Result<()> {
        let args = valid_launch_args();
        let asked = validated_launch(&args.to_string(), Path::new("/project")).map_err(|r| anyhow::anyhow!("{}: {}", r.code, r.cause))?;
        ensure!(asked == json!({
            "goal": "Prove Lemma 3.2 in Solution.lean", "kind": "temper", "harness": "opencode",
            "model": "deepseek/deepseek-reasoner", "strategies": ["direct_structural", "mathlib_reduction"],
            "workspace": "/project", "max_workers": 3, "max_calls": 12, "max_wall_seconds": 900, "max_cost_usd": 2
        }), "{asked}");
        for (field, bad) in [
            ("goal", json!("   ")), ("model", json!("bad model")), ("max_workers", json!(0)),
            ("max_workers", json!(9)), ("max_calls", json!(2)), ("wall_clock_seconds", json!(10)),
            ("wall_clock_seconds", json!(1801)), ("max_cost_usd", json!(0)), ("max_cost_usd", json!(51)),
            ("harness", json!("unknown")),
        ] {
            let mut mutated = valid_launch_args();
            mutated[field] = bad.clone();
            ensure!(validated_launch(&mutated.to_string(), Path::new("/project")).is_err(), "accepted invalid {field}={bad}");
        }
        Ok(())
    }

    #[test]
    fn while_swarms_are_off_core_has_no_tool_and_no_card_starts_one() -> Result<()> {
        let nonce = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos();
        let dir = std::env::temp_dir().join(format!("sc-swarm-grant-{}-{nonce}", std::process::id()));
        std::fs::create_dir_all(&dir)?;
        let mut db = crate::journal::open(&dir)?;
        let run = "swarm-run";
        let tx = db.transaction()?;
        tx.execute("INSERT INTO runs VALUES(?)", [run])?;
        let cause = crate::journal::append_explicit(&tx, run, "run.started", 0, json!({}), FactMetadata {
            actor: ActorRef::Owner, cause: CauseRef::System("test"), subject: SubjectId::Run(run), turn: None, kind_version: 1,
        })?;
        let granted = crate::agent_tools::granted(&tx, run, "core")?;
        for name in [LAUNCH_TOOL, STATUS_TOOL, CANCEL_TOOL] {
            ensure!(is_swarm_tool(name) && !granted.iter().any(|g| g == name), "{name} is offered while swarms are off");
        }
        tx.execute("INSERT INTO binding VALUES(1,'/project/one')", [])?;
        let step = StepContext { run, identity: "j/swarm/t", step: 0, turn: "t1", actor: "core", cause };
        let args = valid_launch_args().to_string();
        let call = ToolCall { call_id: "c1", name: LAUNCH_TOOL, arguments: &args };
        ensure!(launch_handler(&tx, &step, &call)? == refused(ToolRefusalCode::ToolNotGranted));
        for (name, arguments, handler) in [
            (STATUS_TOOL, r#"{"swarm_id":null,"limit":null}"#, STATUS.handler),
            (CANCEL_TOOL, r#"{"swarm_id":"temper-abc1234567"}"#, CANCEL.handler),
        ] {
            let call = ToolCall { call_id: "c2", name, arguments };
            ensure!(handler(&tx, &step, &call)? == refused(ToolRefusalCode::ToolNotGranted), "{name} answers while swarms are off");
        }
        // Behind the switch: a refusal of the adapter keeps its sentence and leaves no card.
        let signed_out = |_: &Value| Ok(json!({"refused": {
            "code": "sign_in_required", "stage": "swarm_card", "cause": "No account is signed in, so nothing was started."}}));
        ensure!(propose_launch(&tx, &step, &call, &signed_out)? == refused_with(ToolRefusalCode::ToolUnavailable,
            refusal("swarm_card", "sign_in_required", "No account is signed in, so nothing was started.")));
        let cards: i64 = tx.query_row("SELECT count(*) FROM effects WHERE run=?1", [run], |r| r.get(0))?;
        ensure!(cards == 0);
        // One card for each call, whole in the body that the owner's yes is bound to.
        let answers = |asked: &Value| Ok(json!({"card": card_of(&asked["request"])}));
        let ToolDispatch::AwaitingApproval { effect_id, digest } = propose_launch(&tx, &step, &call, &answers)? else {
            anyhow::bail!("swarm_launch must require approval");
        };
        let again = propose_launch(&tx, &step, &call, &|_| Err(ApplyFailure::Refused(anyhow::anyhow!("asked twice"))))?;
        ensure!(again == ToolDispatch::AwaitingApproval { effect_id: effect_id.clone(), digest });
        let body: String = tx.query_row("SELECT body FROM effects WHERE run=?1 AND id=?2", params![run, effect_id], |r| r.get(0))?;
        let stored: SwarmProposal = serde_json::from_str(&body)?;
        ensure!(stored.approval == "paid_spend" && stored.card == card_of(&json!({"goal": "Prove Lemma 3.2 in Solution.lean"})));
        let sent = deliver_launch(run, &body);
        ensure!(matches!(&sent, Err(ApplyFailure::Refused(error)) if error.to_string() == "swarms_not_offered"));
        // The start gets that card back unchanged, and a changed payer is a refusal, never a doubt.
        let sent = start_approved(run, &body, &|asked| {
            assert_eq!(asked, &json!({"do": "start", "card": stored.card, "run": run}));
            Ok(json!({"started": {"swarm_id": "temper-abc1234567", "state": "running", "snapshot_path": "/s.json", "ends_by_ms": 5}}))
        });
        ensure!(sent.is_ok_and(|receipt| receipt.get().contains("temper-abc1234567")));
        let changed = |_: &Value| Ok(json!({"refused": {"code": "payer_changed", "stage": "swarm_start", "cause": "Ask again."}}));
        let sent = start_approved(run, &body, &changed);
        ensure!(matches!(&sent, Err(ApplyFailure::Refused(error))
            if crate::effect_refusal::of_error(error).is_some_and(|why| why.code == "payer_changed" && why.cause == "Ask again.")));
        ensure!(matches!(start_approved(run, &body, &|_| Ok(json!({}))), Err(ApplyFailure::InDoubt(_))));
        drop(tx);
        drop(db);
        let _ = std::fs::remove_dir_all(&dir);
        Ok(())
    }

    #[test]
    fn status_cancel_and_completion_wake_work_end_to_end() -> Result<()> {
        let nonce = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos();
        let dir = std::env::temp_dir().join(format!("sc-swarm-lifecycle-{}-{nonce}", std::process::id()));
        let store = dir.join("swarms");
        std::fs::create_dir_all(&store)?;
        let snap_path = store.join("temper-abc1234567.json");
        let snapshot = json!({
            "schema": SNAPSHOT_SCHEMA, "swarm_id": "temper-abc1234567", "name": "Temper · proof_quorum",
            "kind": "temper", "template": "proof_quorum", "goal": "Prove Lemma 1",
            "state": "running", "current_state": "explore", "quorum_winner": null,
            "cancel_requested": false, "worker_pid": null, "activity": "explore · 3 worker(s)",
            "result": "", "artifacts": {},
            "nodes": {"direct": {"id": "direct", "key": "direct", "status": "running", "strategy": "direct", "activity": "Running", "result": "", "elapsed_ms": 500, "output": ["line 1"]}},
            "budget": {"max_workers": 3, "max_calls": 12, "calls_used": 1, "max_wall_seconds": 900.0},
            "config": {"harness": "opencode", "model": "deepseek/deepseek-reasoner"},
            "started_at": "2026-12-24T20:00:00Z", "started_ms": 1_700_000_000_000_u64, "elapsed_ms": 500
        });
        std::fs::create_dir_all(store.join("temper-abc1234567"))?;
        std::fs::write(&snap_path, snapshot.to_string())?;

        let mine = ["temper-abc1234567".to_owned()];
        let foreign = status_in_dir(&store, &[], Some("temper-abc1234567"), None)?;
        ensure!(!matches!(foreign, ToolDispatch::Completed { .. }), "another session's swarm is not found");
        let ToolDispatch::Completed { output_json } = status_in_dir(&store, &mine, Some("temper-abc1234567"), None)? else {
            anyhow::bail!("expected status completed");
        };
        ensure!(output_json.contains("temper-abc1234567") && output_json.contains("explore"));
        let ToolDispatch::Completed { output_json: listed } = status_in_dir(&store, &mine, None, Some(5))? else {
            anyhow::bail!("expected list completed");
        };
        ensure!(listed.contains("\"count\":1"));

        let mut db = crate::journal::open(&dir)?;
        let run = "swarm-wake";
        let tx = db.transaction()?;
        tx.execute("INSERT INTO runs VALUES(?)", [run])?;
        crate::journal::append_explicit(&tx, run, "run.started", 0, json!({}), FactMetadata {
            actor: ActorRef::Owner, cause: CauseRef::System("test"), subject: SubjectId::Run(run), turn: None, kind_version: 1,
        })?;
        let launch_receipt = to_raw_value(&LaunchReceipt {
            swarm_id: "temper-abc1234567".to_owned(), state: "running".to_owned(),
            snapshot_path: snap_path.to_string_lossy().into_owned(), ends_by_ms: 910_000,
        })?;
        // Its process holds the lock, so nobody closes it.
        let alive = File::create(store.join("temper-abc1234567/run.lock"))?;
        alive.try_lock()?;
        let leave = |_: &str, _: bool| panic!("a working swarm was closed");
        // A swarm of before, whose end nobody was told: it stays found, and it neither polls nor wakes.
        let before = store.join("temper-0000000001.json");
        std::fs::write(&before, json!({"schema": SNAPSHOT_SCHEMA, "state": "completed"}).to_string())?;
        tx.execute(
            "INSERT INTO swarm_launches_v1 VALUES(?1,'swarm-launch-e0','temper-0000000001',?2,NULL)",
            params![run, before.to_string_lossy()],
        )?;
        ensure!(notify_ended(&tx, 10_000, &leave)?.is_none() && launched(&tx, run)? == ["temper-0000000001"]);
        record_launched(&tx, run, "swarm-launch-e1", &launch_receipt)?;
        ensure!(notify_terminal(&tx, 10_000)?.is_none(), "a running swarm is polled while swarms are off");
        ensure!(notify_ended(&tx, 10_000, &leave)? == Some(10_000 + SWARM_POLL_MS));
        let ToolDispatch::Completed { output_json: cancelled } = cancel_in_dir(&store, "temper-abc1234567")? else {
            anyhow::bail!("expected cancel completed");
        };
        ensure!(cancelled.contains("\"cancel_requested\":true") && store.join("temper-abc1234567/cancel").is_file());
        ensure!(launched(&tx, run)? == ["temper-abc1234567", "temper-0000000001"] && launched(&tx, "another-run")?.is_empty());
        // The process of the swarm writes its end down.
        let mut ended = snapshot;
        ended["state"] = json!("cancelled");
        std::fs::write(&snap_path, ended.to_string())?;
        let told: i64 = tx.query_row("SELECT count(*) FROM events WHERE run=?1", [run], |r| r.get(0))?;
        ensure!(notify_terminal(&tx, 13_000)?.is_none());
        let told_after: i64 = tx.query_row("SELECT count(*) FROM events WHERE run=?1", [run], |r| r.get(0))?;
        ensure!(told == told_after, "an ended swarm wakes Core while swarms are off");
        ensure!(notify_ended(&tx, 13_000, &leave)?.is_none());
        let facts: i64 = tx.query_row("SELECT count(*) FROM events WHERE run=?1 AND kind=?2", params![run, COMPLETED_FACT], |r| r.get(0))?;
        let wakes: i64 = tx.query_row("SELECT count(*) FROM events WHERE run=?1 AND kind='wake.fired' AND json_extract(payload,'$.key')='swarm:temper-abc1234567'", [run], |r| r.get(0))?;
        ensure!(facts == 1 && wakes == 1, "facts={facts} wakes={wakes}");
        ensure!(notify_ended(&tx, 16_000, &leave)?.is_none());
        let wakes_after: i64 = tx.query_row("SELECT count(*) FROM events WHERE run=?1 AND kind='wake.fired'", [run], |r| r.get(0))?;
        ensure!(wakes_after == 1);
        drop(tx);
        drop(db);
        let _ = std::fs::remove_dir_all(&dir);
        Ok(())
    }

    /// A journal of its own for PROJECT with one run, as each project has.
    fn journal_of(label: &str, project: &str) -> Result<(PathBuf, rusqlite::Connection)> {
        let nonce = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos();
        let dir = std::env::temp_dir().join(format!("sc-swarm-{label}-{}-{nonce}", std::process::id()));
        std::fs::create_dir_all(&dir)?;
        let mut db = crate::journal::open(&dir)?;
        let tx = db.transaction()?;
        tx.execute("INSERT INTO runs VALUES('r')", [])?;
        tx.execute("INSERT INTO binding VALUES(1,?1)", [project])?;
        crate::journal::append_explicit(&tx, "r", "run.started", 0, json!({}), FactMetadata {
            actor: ActorRef::Owner, cause: CauseRef::System("test"), subject: SubjectId::Run("r"), turn: None, kind_version: 1,
        })?;
        tx.commit()?;
        Ok((dir, db))
    }

    #[test]
    fn a_swarm_works_in_the_project_of_its_run_and_not_where_the_runtime_stands() -> Result<()> {
        let args = valid_launch_args().to_string();
        let call = ToolCall { call_id: "c1", name: LAUNCH_TOOL, arguments: &args };
        for project in ["/projects/one", "/projects/two"] {
            let (dir, mut db) = journal_of("project", project)?;
            let tx = db.transaction()?;
            let step = StepContext { run: "r", identity: "j/swarm/p", step: 0, turn: "t1", actor: "core", cause: 1 };
            let answers = |asked: &Value| {
                assert_eq!(asked["request"]["workspace"], project);
                let mut card = card_of(&asked["request"]);
                card["workspace"] = asked["request"]["workspace"].clone();
                Ok(json!({"card": card}))
            };
            let ToolDispatch::AwaitingApproval { effect_id, .. } = propose_launch(&tx, &step, &call, &answers)? else {
                anyhow::bail!("swarm_launch must require approval");
            };
            let body: String = tx.query_row("SELECT body FROM effects WHERE id=?1", [effect_id], |r| r.get(0))?;
            let started = start_approved("r", &body, &|asked| {
                assert_eq!(asked["card"]["workspace"], project);
                Ok(json!({"started": {"swarm_id": "temper-abc1234567", "state": "running", "snapshot_path": "/s.json", "ends_by_ms": 5}}))
            });
            ensure!(started.is_ok());
            drop(tx);
            std::fs::remove_dir_all(&dir)?;
        }
        Ok(())
    }

    #[test]
    fn core_hears_of_a_swarm_that_crashed_hangs_or_says_nothing() -> Result<()> {
        use std::cell::RefCell;
        let (dir, mut db) = journal_of("lost", "/projects/one")?;
        let tx = db.transaction()?;
        let ends = 900_000;
        let closed = RefCell::new(Vec::new());
        let path = |name: &str| dir.join(format!("{name}.json"));
        let mut held = Vec::new();
        for name in ["temper-crashed", "temper-hanging", "temper-missing"] {
            std::fs::create_dir_all(dir.join(name))?;
            let lock = File::create(dir.join(name).join("run.lock"))?;
            if name != "temper-crashed" { lock.try_lock()?; held.push(lock); }
            if name != "temper-missing" {
                std::fs::write(path(name), json!({"schema": SNAPSHOT_SCHEMA, "state": "running"}).to_string())?;
            }
            let receipt = to_raw_value(&LaunchReceipt {
                swarm_id: name.to_owned(), state: "running".to_owned(),
                snapshot_path: path(name).to_string_lossy().into_owned(), ends_by_ms: ends,
            })?;
            record_launched(&tx, "r", name, &receipt)?;
        }
        // The stand-in for `swarm_adapter.py`: it closes the crashed one and never gets the others closed.
        let close = |name: &str, overdue: bool| {
            closed.borrow_mut().push((name.to_owned(), overdue));
            if name == "temper-crashed" {
                let end = json!({"schema": SNAPSHOT_SCHEMA, "state": "failed", "result": "Its process ended before it was done"});
                assert!(std::fs::write(path(name), end.to_string()).is_ok());
            }
        };
        let told = || -> Result<Vec<(String, String, String)>> {
            let mut rows = tx.prepare("SELECT json_extract(payload,'$.swarm_id'), json_extract(payload,'$.state'), json_extract(payload,'$.result') FROM events WHERE kind=?1 ORDER BY seq")?;
            Ok(rows.query_map([COMPLETED_FACT], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))?.collect::<rusqlite::Result<_>>()?)
        };
        let crashed = ("temper-crashed".to_owned(), "failed".to_owned(), "Its process ended before it was done".to_owned());
        // Long before the longest time: the next pass finds the lock free, the one after tells Core.
        ensure!(notify_ended(&tx, 10_000, &close)? == Some(10_000 + SWARM_POLL_MS) && told()?.is_empty());
        ensure!(closed.take() == [("temper-crashed".to_owned(), false)]);
        ensure!(notify_ended(&tx, 13_000, &close)?.is_some() && told()? == [crashed]);
        // A little over its time a swarm may still end by itself; then it is ended.
        ensure!(notify_ended(&tx, ends + 1_000, &close)?.is_some() && closed.take().is_empty());
        ensure!(notify_ended(&tx, ends + 60_000, &close)?.is_some());
        ensure!(closed.take() == [("temper-hanging".to_owned(), true), ("temper-missing".to_owned(), true)]);
        // Nothing helped: Core is told all the same, and nothing is polled any more.
        ensure!(notify_ended(&tx, ends + 120_000, &close)?.is_none() && closed.take().is_empty());
        let last = told()?;
        ensure!(last.len() == 3 && last[1..].iter().all(|(_, state, why)| state == "failed" && why == NO_WORD), "{last:?}");
        let wakes: i64 = tx.query_row("SELECT count(*) FROM events WHERE kind='wake.fired'", [], |r| r.get(0))?;
        ensure!(wakes == 3);
        drop(tx);
        std::fs::remove_dir_all(&dir)?;
        Ok(())
    }

    #[test]
    fn notify_ended_skips_paused_and_ended_runs_and_lifecycle_cancel_writes_marker() -> Result<()> {
        let (dir, mut db) = journal_of("w25g005", "/projects/one")?;
        let swarm_id = "temper-w25g005";
        std::fs::create_dir_all(dir.join(swarm_id))?;
        let snap = dir.join(format!("{swarm_id}.json"));
        std::fs::write(&snap, json!({"schema": SNAPSHOT_SCHEMA, "state": "completed", "result": "ok"}).to_string())?;
        let receipt = to_raw_value(&LaunchReceipt {
            swarm_id: swarm_id.to_owned(),
            state: "running".to_owned(),
            snapshot_path: snap.to_string_lossy().into_owned(),
            ends_by_ms: 900_000,
        })?;
        {
            let tx = db.transaction()?;
            tx.execute("INSERT OR REPLACE INTO run_state(run, phase) VALUES('r', 'paused')", [])?;
            record_launched(&tx, "r", "eff-1", &receipt)?;
            let close = |_: &str, _: bool| {};
            ensure!(notify_ended(&tx, 10_000, &close)?.is_none());
            let wakes: i64 = tx.query_row("SELECT count(*) FROM events WHERE kind='wake.fired'", [], |r| r.get(0))?;
            ensure!(wakes == 0, "paused run must not fire swarm completion wake");
            tx.commit()?;
        }

        // Now mark the swarm still running and cancel the run via lifecycle::end(cancel=true):
        // lifecycle::end must refuse cancel=false (outstanding active swarm) and write cancel marker on cancel=true.
        std::fs::write(&snap, json!({"schema": SNAPSHOT_SCHEMA, "state": "running"}).to_string())?;
        db.execute("UPDATE run_state SET phase='active' WHERE run='r'", [])?;
        ensure!(crate::lifecycle::end(&mut db, "r", "end-no-cancel", false).is_err());
        crate::lifecycle::end(&mut db, "r", "end-cancel", true)?;
        ensure!(dir.join(swarm_id).join("cancel").exists(), "lifecycle::end(cancel=true) must write swarm cancel marker");

        drop(db);
        std::fs::remove_dir_all(&dir)?;
        Ok(())
    }
}
