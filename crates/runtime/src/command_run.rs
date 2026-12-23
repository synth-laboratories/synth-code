//! SYN-6712 (slice 1): Core's `command_run` proposes one shell command on an approval card.
//!
//! The card body is the effect's content, so the effect digest (`effect_delivery` intent
//! digest) binds every field the owner sees: the exact command, cwd, timeout, writable paths
//! and network setting. Approving with any other digest is refused
//! (`DomainRefusalCode::ApprovalDigestConflict`, `effect_delivery::approve`).
//!
//! Owner decisions (2026-12-10): writes only inside the workspace and only at the paths the card
//! names; binaries outside the workspace may run; network off unless the card says `on`.
//! Owner decision (2026-12-11): a read-only command (`writes` empty, `network` off) needs no
//! card in either edition. The step loop approves it as actor `read_only_command`
//! ([`execute_read_only_in_turn`]) and it runs under the same confinement, which refuses
//! credential reads and every write but its private temp dir. Any other command still waits
//! for the owner.
//!
//! Execution (slice 2): delivery of an approved `Action::CommandRun` uses the research retained
//! effect root (`<state>/research-effects/<operation>`) and the Python adapter
//! `synth_code.command_launch` (`research_actions::deliver`), which re-reads the approved card
//! from the runtime, confines it (`script_sandbox::command_run_argv`: seatbelt / Bubblewrap,
//! reads anything but the user's credential locations, writes only the card's `writes` plus a
//! private temp dir, network per the card) and starts `command_supervisor` detached; the
//! supervisor owns the process group, kills it at the timeout and writes `exit.json`. The settle
//! checks the `started` receipt and follows the job's Glyph directory ([`record_started`]); the
//! supervisor's terminal row is the completion wake (slice 3).
use std::{collections::BTreeSet, path::Path};

use anyhow::{Context, Result, ensure};
use engine_core::limits::{SCRIPT_LAUNCH_TIMEOUT_SECONDS_MAX, SCRIPT_LAUNCH_WINDOW_MS};
use rusqlite::Transaction;
use serde::{Deserialize, Serialize};
use serde_json::value::RawValue;

use crate::{
    effect_delivery::ProposalOrigin,
    effect_refusal::{EffectRefusal, bounded_cause},
    files::Action,
    journal::ProposalInput,
    tool_registry::{StepContext, ToolCall, ToolDispatch, ToolRefusalCode, effect_id, refused, refused_with},
};

pub(crate) const TOOL: &str = "command_run";
/// Code constant, not an env flag: Core is offered the tool on both editions (owner, 12-10).
pub(crate) const ADVERTISED: bool = true;
/// The file authority never writes a command effect; the command launcher delivers it.
pub(crate) const NOT_A_FILE_EFFECT: &str = "command_effect_requires_command_launcher";
const STAGE: &str = "propose";
const COMMAND_CHARS_MAX: usize = 4_096;
const ARGV_ITEMS_MAX: usize = 256;
const WRITES_MAX: usize = 32;
const PATH_CHARS_MAX: usize = 512;

pub(crate) const DESCRIPTION: &str = concat!(
    "Read known workspace files with read_file. Use offset and limit for a byte range, ",
    "or json_index for one top-level JSON array item with offset and limit null. ",
    "When inspection needs shell filtering or aggregation, group related queries in one bounded ",
    "command and print the findings needed for the decision. For read-only inspection, ",
    "use writes=[] and network=off. ",
    "Code Mode: argv=[\"synth-js\", source], command=null runs JavaScript with top-level await in the same sandbox (requires Node 18+). ",
    "Use text(value), await tools.read(path), await tools.write(path,string), await tools.run([program,...args]) for checked stdout. ",
    "Use cwd=. and include scratch in writes for store(key,jsonValue). load(key) reads saved run data. ",
    "Run one shell command as a confined background job. A read-only command (writes=[] and network=\"off\") starts at once with no approval card; any other command waits for the owner to approve its card. Pass exactly one of argv (program and arguments, no shell) or command (one /bin/sh -c string); the other is null. cwd is workspace-relative (\".\" for the root). timeout_seconds is at most 1800. The workspace is read-only outside the paths listed in writes. A program that makes working files of its own beside its result needs an output folder: argv=[\"latexmk\",\"-pdf\",\"-outdir=build\",\"main.tex\"] with writes=[\"build\"]. See the writes field for outputs that must start absent. network is \"off\" unless the command itself must reach the network. The card shows each field and the owner approves exactly what it shows. Short jobs include result with redacted stdout, stderr and exit status. Use it directly. Call command_result only for a pending job or missing pages. Do not create monitors for completed work. Only if the job is still running and you need a later wake, use monitor_create for missing finished and failed conditions on the receipt Glyph stream (on_commit, after_fire, run_scoped). After a wake, fetch only unread results or missing pages. Check the ending (completed, command_timeout or command_cancelled), exit status, stderr and expected output before reporting success. Example (a benchmark): {\"argv\":[\"zig\",\"build\",\"bench\",\"-Doptimize=ReleaseFast\"],\"command\":null,\"cwd\":\".\",\"timeout_seconds\":600,\"writes\":[\"zig-out\",\".zig-cache\"],\"network\":\"off\"}. Skip grade_record when the evaluator already records grades.",
);

pub(crate) const SCHEMA: &str = r#"{
    "type": "object",
    "properties": {
        "argv": {"type": ["array", "null"], "items": {"type": "string"}},
        "command": {"type": ["string", "null"]},
        "cwd": {"type": "string"},
        "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 1800},
        "writes": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Workspace-relative paths the command may write. Each is a literal file or folder name, not a pattern. For a program that chooses its own file names, list a folder and pass it to the program as its output folder. On Linux, missing entries are created as directories before the command starts. When an output must not exist at startup, list its dedicated parent directory in writes and pass a fresh child path to the program. For example, with cwd=\".\" and writes=[\"results\"], pass results/run-1 as the output path. Leave the child out of writes."
        },
        "advisor_message_seq": {"type": ["integer", "null"], "minimum": 1, "description": "Only when testing an accepted Advisor recommendation, cite its original message sequence on the evaluation command. Otherwise omit or pass null."},
        "network": {"type": "string", "enum": ["off", "on"]}
    },
    "required": ["argv", "command", "cwd", "timeout_seconds", "writes", "network"],
    "additionalProperties": false
}"#;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct CommandArgs {
    // Journal attribution only. Never pass this field through to the shell or approval grant.
    advisor_message_seq: Option<i64>,
    argv: Option<Vec<String>>,
    command: Option<String>,
    cwd: String,
    timeout_seconds: u64,
    writes: Vec<String>,
    network: Network,
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Network {
    Off,
    On,
}

/// What runs: an exec'd argv, or one `/bin/sh -c` string. Shown verbatim on the card.
#[derive(Clone, Debug, Serialize, PartialEq, Eq)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub(crate) enum Command {
    Argv { argv: Vec<String> },
    Shell { command: String },
}

/// The approval card: every field the owner sees, and nothing else, so the digest binds them.
#[derive(Clone, Debug, Serialize, PartialEq, Eq)]
pub(crate) struct CommandCard {
    pub(crate) tool: &'static str,
    pub(crate) approval: &'static str,
    pub(crate) command: Command,
    pub(crate) cwd: String,
    pub(crate) timeout_seconds: u64,
    pub(crate) writes: Vec<String>,
    pub(crate) network: Network,
}

impl CommandCard {
    pub(crate) fn body(&self) -> Result<String> {
        Ok(serde_json::to_string_pretty(self)?)
    }
}

fn invalid(cause: impl Into<String>) -> EffectRefusal {
    EffectRefusal { code: "command_arguments_invalid".to_owned(), stage: STAGE.to_owned(), cause: cause.into() }
}

/// A lexical workspace-relative path: no absolute, `..`, `.`, empty part, backslash or NUL.
fn relative_path(path: &str) -> bool {
    !path.is_empty()
        && path.len() <= PATH_CHARS_MAX
        && !path.starts_with('/')
        && !path.contains(['\\', '\0'])
        && path.split('/').all(|part| !matches!(part, "" | "." | ".."))
}

/// What a shell reads as a pattern. Nothing expands `writes`, so such a path would grant one file of that exact name.
const PATTERN_CHARS: [char; 3] = ['*', '?', '['];

/// Refuse a path written as a pattern, before a card shows it. A real name can hold such a character
/// (`app/[id]/page.tsx`), so each part that has one must exist already.
pub(crate) fn literal_writes(workspace: Option<&Path>, writes: &[String]) -> Result<(), EffectRefusal> {
    let Some(path) = writes.iter().find(|path| is_pattern(workspace, path)) else { return Ok(()) };
    Err(EffectRefusal {
        code: "command_write_path_pattern".to_owned(),
        stage: STAGE.to_owned(),
        cause: bounded_cause(&format!(
            "writes takes literal paths, not patterns. List each file, or list a folder and pass it to the program as its output folder. Not found in the workspace: {path}"
        )),
    })
}

fn is_pattern(workspace: Option<&Path>, path: &str) -> bool {
    let Some(last) = path.rfind(PATTERN_CHARS) else { return false };
    let named = path[last..].find('/').map_or(path, |end| &path[..last + end]);
    !workspace.is_some_and(|root| root.join(named).symlink_metadata().is_ok())
}

fn command(args: &CommandArgs) -> Result<Command, EffectRefusal> {
    match (&args.argv, &args.command) {
        (Some(argv), None) => {
            let program = argv.first().ok_or_else(|| invalid("argv_empty"))?;
            if program.is_empty() || argv.len() > ARGV_ITEMS_MAX {
                return Err(invalid("argv_shape"));
            }
            if program == "synth-js" && (argv.len() != 2 || argv[1].trim().is_empty()) {
                return Err(invalid("code_mode_source"));
            }
            let chars: usize = argv.iter().map(String::len).sum();
            if chars > COMMAND_CHARS_MAX || argv.iter().any(|arg| arg.contains('\0')) {
                return Err(invalid("argv_bytes"));
            }
            Ok(Command::Argv { argv: argv.clone() })
        }
        (None, Some(text)) => {
            if text.trim().is_empty() || text.len() > COMMAND_CHARS_MAX || text.contains('\0') {
                return Err(invalid("command_text"));
            }
            Ok(Command::Shell { command: text.clone() })
        }
        _ => Err(invalid("exactly_one_of_argv_or_command")),
    }
}

/// The card this call pins, or the typed refusal the call gets before any card.
pub(crate) fn validated(raw: &str) -> Result<CommandCard, EffectRefusal> {
    let args: CommandArgs = serde_json::from_str(raw).map_err(|error| invalid(format!("schema: {error}")))?;
    if args.advisor_message_seq.is_some_and(|seq| seq <= 0) {
        return Err(invalid("advisor_message_seq"));
    }
    let command = command(&args)?;
    let cwd = match args.cwd.as_str() {
        "" | "." => ".".to_owned(),
        path if relative_path(path) => path.to_owned(),
        _ => return Err(invalid("cwd_outside_workspace")),
    };
    if !(1..=SCRIPT_LAUNCH_TIMEOUT_SECONDS_MAX).contains(&args.timeout_seconds) {
        return Err(invalid("timeout_seconds"));
    }
    if args.writes.len() > WRITES_MAX {
        return Err(invalid("writes_count"));
    }
    let mut seen = BTreeSet::new();
    for path in &args.writes {
        if !relative_path(path) {
            return Err(invalid(format!("write_path_outside_workspace: {path}")));
        }
        if !seen.insert(path.as_str()) {
            return Err(invalid(format!("duplicate_write_path: {path}")));
        }
    }
    Ok(CommandCard {
        tool: TOOL,
        approval: "native_approval",
        command,
        cwd,
        timeout_seconds: args.timeout_seconds,
        writes: args.writes,
        network: args.network,
    })
}

/// The fields of a stored card that rules and views read; the rest are ignored here.
#[derive(Deserialize)]
pub(crate) struct StoredCard {
    pub(crate) command: Box<RawValue>,
    pub(crate) writes: Vec<String>,
    pub(crate) network: Network,
}

impl StoredCard {
    pub(crate) fn read(body: &str) -> Result<Self> {
        serde_json::from_str(body).context("command_run card body")
    }
}

/// Whether a stored card (the effect body `propose` wrote) writes nothing and keeps the
/// network off: the owner's read-only rule (2026-12-11).
pub(crate) fn is_read_only(card: &str) -> Result<bool> {
    let card = StoredCard::read(card)?;
    Ok(card.writes.is_empty() && card.network == Network::Off)
}

/// Start approved read-only commands before the turn parks. The effect approval has
/// already committed, so a reattached turn can execute the same delivery.
pub(crate) async fn execute_read_only_in_turn<J: crate::step_loop::StepJournal>(
    journal: &J,
    run: &str,
    effect_ids: &[String],
    cancelled: &(dyn Fn() -> bool + Sync),
) -> Result<bool> {
    let owned_run = run.to_owned();
    let pending = effect_ids.to_vec();
    let approved = journal
        .transact(move |db| {
            let mut approved = Vec::new();
            for effect in pending {
                if crate::effect_delivery::read_only_command_approved(db, &owned_run, &effect)? {
                    approved.push(effect);
                }
            }
            Ok(approved)
        })
        .await?;
    for effect in &approved {
        if cancelled() {
            break;
        }
        journal.execute_effect(run, effect).await?;
    }
    Ok(!approved.is_empty())
}

/// Propose the card. Core only; every model-caused failure is a typed refusal.
pub(crate) fn propose(tx: &Transaction, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<ToolDispatch> {
    if step.actor != "core" {
        return Ok(refused(ToolRefusalCode::UnknownTool));
    }
    let card = match validated(call.arguments) {
        Ok(card) => card,
        Err(refusal) => return Ok(refused_with(ToolRefusalCode::ToolArgumentsInvalid, refusal)),
    };
    let workspace = crate::monitors::store::bound_workspace(tx)?;
    if let Err(refusal) = literal_writes(workspace.as_deref(), &card.writes) {
        return Ok(refused_with(ToolRefusalCode::ToolArgumentsInvalid, refusal));
    }
    let id = effect_id(step.identity, step.step, call.call_id);
    let receipt = crate::effect_delivery::propose(
        tx,
        step.run,
        ProposalInput {
            cause: step.cause,
            origin: ProposalOrigin::Turn { id: step.turn, actor: step.actor },
            action: Action::CommandRun,
            before: None,
            effect: format!("command-run-{}", &id[..32]),
            name: format!("command-run-{}.json", &id[..32]),
            content: card.body()?,
        },
    )?;
    Ok(ToolDispatch::AwaitingApproval { effect_id: receipt.effect, digest: receipt.digest })
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Started {
    effect: String,
    status: String,
    job: String,
    timeout_seconds: u64,
    network: bool,
    stream: String,
    window_ms: u64,
    run_id: String,
}

/// The Glyph stream one command dispatch registers (`command_launch.stream_id`).
pub(crate) fn stream_id(operation: &engine_core::lifecycle::OperationId) -> String {
    stream_id_for_job(&operation.0)
}

/// Every command job's Glyph stream starts with this, then the operation's first hex characters.
pub(crate) const STREAM_PREFIX: &str = "command-";

/// Whether `stream` has the shape a launched command job registers.
pub(crate) fn is_job_stream(stream: &str) -> bool {
    stream.strip_prefix(STREAM_PREFIX).is_some_and(|id| {
        id.len() == engine_core::limits::COMMAND_STREAM_PREFIX_CHARS && id.bytes().all(|b| b.is_ascii_hexdigit())
    })
}

pub(crate) fn stream_id_for_job(job: &str) -> String {
    format!("{STREAM_PREFIX}{}", &job[..engine_core::limits::COMMAND_STREAM_PREFIX_CHARS])
}

/// At settle: the adapter's receipt names this effect and dispatch and says `started`.
pub(crate) fn check_started(effect: &str, operation: &engine_core::lifecycle::OperationId, output: &serde_json::value::RawValue) -> Result<Started> {
    let started: Started = serde_json::from_str(output.get()).context("command_run_receipt_invalid")?;
    ensure!(
        started.effect == effect
            && started.status == "started"
            && started.job == operation.0
            && (1..=SCRIPT_LAUNCH_TIMEOUT_SECONDS_MAX).contains(&started.timeout_seconds)
            && started.stream == stream_id(operation)
            && started.window_ms == SCRIPT_LAUNCH_WINDOW_MS
            && started.run_id.len() == 36,
        "command_run_receipt_invalid"
    );
    let _ = started.network; // shown on the card; the job's own record carries it
    Ok(started)
}

/// At settle: check the receipt and follow the job's Glyph directory as its stream, the way
/// `script_launch::record_launch` does, so the supervisor's terminal row (ending, exit status,
/// duration) wakes Core's `finished`/`failed` monitor once.
pub(crate) fn record_started(
    tx: &Transaction<'_>,
    run: &str,
    effect: &str,
    operation: &engine_core::lifecycle::OperationId,
    output: &serde_json::value::RawValue,
) -> Result<()> {
    let started = check_started(effect, operation, output)?;
    let glyph = crate::research_actions::mounted_glyph_path(&crate::research_actions::state_directory(tx)?, operation)?;
    crate::glyph_bridge::register_op::follow_launched(tx, run, &started.stream, &glyph, SCRIPT_LAUNCH_WINDOW_MS)
}

#[cfg(test)]
#[path = "command_run_tests.rs"]
mod tests;
