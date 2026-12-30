//! The MCP runtime bridge (MCP_PLAN.md §4.3, P2): three strict bridge tools and the
//! host-read path.
//!
//! Dispatch never performs I/O. Inside the step's journal transaction it records the call's
//! host request with its digest (`mcp_host_calls`) and answers `AwaitingHost`; the call stays
//! `pending` in `turn_step_calls`, and `turn_steps::next_action` reports it as `AwaitHost`.
//! The step loop then runs the host subprocess between journal phases ([`run_host_step`]),
//! journals the result, and settles the call through `record_call_settled`. A replay finds
//! the call settled and never re-invokes the host.
//!
//! The read/write class comes from the catalog pinned once per turn per server
//! (`mcp.catalog.pinned`); a replay reads the journaled pin. A write-class `mcp_call` never
//! reaches the host from the step loop: it becomes an `Action::McpCall` effect behind an
//! approval card, and only delivery after approval runs the host `call` op.

pub(crate) mod events;
pub(crate) mod follow;
pub(crate) mod host;
pub(crate) mod lost;
pub(crate) mod paid_index;
pub(crate) mod results;
pub(crate) mod servers_line; // lane:mcpinteg

use std::path::PathBuf;

use anyhow::{Context, Result};
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use serde_json::{
    json,
    value::{RawValue, to_raw_value},
};
use sha2::{Digest, Sha256};

use self::host::{Caller, HostOp, HostRefusal, McpHost, McpRefusalCode};
use crate::{
    approval_summary::{self, ApprovalSummary, Payer},
    effect_delivery::{ProposalOrigin, file_authority::ApplyFailure},
    files::Action,
    journal::ProposalInput,
    run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId},
    step_loop::StepJournal,
    tool_registry::{StepContext, ToolCall, ToolDispatch, ToolOutput, ToolRefusalCode, effect_id, refused},
    turn_steps::{StepKey, record_awaiting_approval, record_call_settled},
};

pub(crate) const SEARCH: &str = "mcp_search";
pub(crate) const DESCRIBE: &str = "mcp_describe";
pub(crate) const CALL: &str = "mcp_call";
/// P5 read-only code mode (lane:mcprun): a script whose bound functions are the server's read tools.
pub(crate) const RUN: &str = "mcp_run";
/// Every bridge tool name, in registry order.
pub(crate) const TOOL_NAMES: [&str; 4] = [SEARCH, DESCRIBE, CALL, RUN];

pub(crate) const SEARCH_SCHEMA: &str = r#"{"type":"object","properties":{"query":{"type":"string"},"server":{"type":["string","null"]}},"required":["query","server"],"additionalProperties":false}"#;
pub(crate) const DESCRIBE_SCHEMA: &str = r#"{"type":"object","properties":{"server":{"type":"string"},"tool":{"type":"string"}},"required":["server","tool"],"additionalProperties":false}"#;
pub(crate) const RUN_SCHEMA: &str = r#"{"type":"object","properties":{"server":{"type":"string"},"script":{"type":"string"}},"required":["server","script"],"additionalProperties":false}"#;
pub(crate) const CALL_SCHEMA: &str = r#"{"type":"object","properties":{"server":{"type":"string"},"tool":{"type":"string"},"arguments_json":{"type":"string"}},"required":["server","tool","arguments_json"],"additionalProperties":false}"#;

/// Hits one `mcp_search` asks the host for (`limits.toml`).
const SEARCH_RESULTS_MAX: usize = engine_core::limits::MCP_BRIDGE_SEARCH_RESULTS_MAX;
/// Tools one pinned catalog may classify (`limits.toml`).
const CATALOG_TOOLS_MAX: usize = engine_core::limits::MCP_BRIDGE_CATALOG_TOOLS_MAX;
/// Bytes of one server id, tool name or query the bridge forwards (`limits.toml`).
const NAME_BYTES_MAX: usize = engine_core::limits::MCP_BRIDGE_NAME_BYTES_MAX;
/// Bytes of one `mcp_run` script (`mcp_run_script_bytes_max`; the host checks it again).
const SCRIPT_BYTES_MAX: usize = 16 * 1024;
/// Characters of the argument preview an approval card's summary shows (`limits.toml`).
const SUMMARY_CHARS_MAX: usize = engine_core::limits::MCP_BRIDGE_CARD_PREVIEW_CHARS_MAX;

pub(crate) const CATALOG_PINNED: &str = "mcp.catalog.pinned";
pub(crate) const CALL_SETTLED: &str = "mcp.call.settled";

/// Migration step `mcp_bridge_v1` (lane:mcpbridge, SYN-6466).
pub(crate) const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS mcp_host_calls(
    run TEXT NOT NULL,
    turn TEXT NOT NULL,
    step INTEGER NOT NULL,
    call_id TEXT NOT NULL,
    op TEXT NOT NULL CHECK(op IN ('search','describe','call','run','plugin_discover','plugin_read')),
    request TEXT NOT NULL,
    request_digest TEXT NOT NULL,
    workspace TEXT NOT NULL,
    role TEXT NOT NULL,
    actor TEXT NOT NULL,
    cause INTEGER NOT NULL,
    PRIMARY KEY(run,turn,step,call_id)
);
CREATE TABLE IF NOT EXISTS mcp_catalog_pins(
    run TEXT NOT NULL,
    turn TEXT NOT NULL,
    server TEXT NOT NULL,
    identity TEXT NOT NULL,
    digest TEXT NOT NULL,
    tools TEXT NOT NULL,
    seq INTEGER NOT NULL,
    PRIMARY KEY(run,turn,server)
);";

/// Admit code mode and confined plugin operations on existing host queues. SQLite cannot
/// alter a CHECK, so older queues are rebuilt once and retain their rows.
pub(crate) fn migrate_run_op(tx: &Transaction) -> Result<()> {
    let sql: Option<String> = tx
        .query_row("SELECT sql FROM sqlite_master WHERE type='table' AND name='mcp_host_calls'", [], |row| row.get(0))
        .optional()?;
    if sql.is_none_or(|sql| sql.contains("'plugin_read'")) {
        return Ok(());
    }
    tx.execute("ALTER TABLE mcp_host_calls RENAME TO mcp_host_calls_previous", [])?;
    tx.execute_batch(SCHEMA)?;
    tx.execute_batch(
        "INSERT INTO mcp_host_calls SELECT * FROM mcp_host_calls_previous;
         DROP TABLE mcp_host_calls_previous;",
    )?;
    Ok(())
}

/// Our read/write class for one catalog tool (the host's vetted policy, §4.4 and §7.1).
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum ToolClass {
    Read,
    Write,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct SearchArgs {
    query: String,
    server: Option<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct DescribeArgs {
    server: String,
    tool: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct CallArgs {
    server: String,
    tool: String,
    arguments_json: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RunArgs {
    server: String,
    script: String,
}

/// The journaled intent of one bridge call: what the host phase runs.
#[derive(Debug, Serialize, Deserialize)]
#[serde(tag = "op", rename_all = "snake_case")]
enum Intent {
    Search { query: String, server: Option<String> },
    Describe { server: String, tool: String },
    /// `arguments` is the model's JSON object text (a raw value cannot sit in a tagged enum).
    Call { server: String, tool: String, arguments: String },
    /// lane:mcprun: the model's script; only its stdout and call count come back.
    Run { server: String, script: String },
    PluginDiscover { arguments: crate::core_plugin::Discover },
    PluginRead { arguments: crate::core_plugin::Read },
}

impl Intent {
    const fn op(&self) -> HostOp {
        match self {
            Self::Search { .. } => HostOp::Search,
            Self::Describe { .. } => HostOp::Describe,
            Self::Call { .. } => HostOp::Call,
            Self::Run { .. } => HostOp::Run,
            Self::PluginDiscover { .. } => HostOp::PluginDiscover,
            Self::PluginRead { .. } => HostOp::PluginRead,
        }
    }

    fn server(&self) -> Option<&str> {
        match self {
            Self::Search { server, .. } => server.as_deref(),
            Self::PluginDiscover { .. } => None,
            Self::PluginRead { arguments } => Some(&arguments.package),
            Self::Describe { server, .. } | Self::Call { server, .. } | Self::Run { server, .. } => Some(server),
        }
    }

    fn tool(&self) -> Option<&str> {
        match self {
            Self::Search { .. } | Self::Run { .. } | Self::PluginDiscover { .. } => None,
            Self::PluginRead { arguments } => Some(&arguments.tool),
            Self::Describe { tool, .. } | Self::Call { tool, .. } => Some(tool),
        }
    }
}

fn bounded_name(name: &str) -> bool {
    !name.is_empty() && name.len() <= NAME_BYTES_MAX && !name.chars().any(char::is_control)
}

fn intent(name: &str, arguments: &str) -> Option<Intent> {
    let intent = match name {
        SEARCH => {
            let args: SearchArgs = serde_json::from_str(arguments).ok()?;
            Intent::Search { query: args.query, server: args.server }
        }
        DESCRIBE => {
            let args: DescribeArgs = serde_json::from_str(arguments).ok()?;
            Intent::Describe { server: args.server, tool: args.tool }
        }
        CALL => {
            let args: CallArgs = serde_json::from_str(arguments).ok()?;
            let parsed: Box<RawValue> = serde_json::from_str(&args.arguments_json).ok()?;
            // The model's arguments are one JSON object; the host validates it against the pin.
            if !parsed.get().trim_start().starts_with('{') {
                return None;
            }
            Intent::Call { server: args.server, tool: args.tool, arguments: parsed.get().to_owned() }
        }
        RUN => {
            let args: RunArgs = serde_json::from_str(arguments).ok()?;
            if args.script.trim().is_empty() || args.script.len() > SCRIPT_BYTES_MAX {
                return None;
            }
            Intent::Run { server: args.server, script: args.script }
        }
        _ => return None,
    };
    let names_ok = intent.server().is_none_or(bounded_name) && intent.tool().is_none_or(bounded_name);
    let query_ok = !matches!(&intent, Intent::Search { query, .. } if query.len() > NAME_BYTES_MAX);
    (names_ok && query_ok).then_some(intent)
}

pub(crate) fn is_bridge_tool(name: &str) -> bool {
    TOOL_NAMES.contains(&name)
}

fn hex(bytes: &[u8]) -> String {
    format!("{:x}", Sha256::digest(bytes))
}

/// Dispatch one bridge call inside the step's transaction: grant check, strict arguments,
/// then record the host request with its digest. No I/O happens here.
pub(crate) fn dispatch(tx: &Transaction, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<ToolDispatch> {
    // An edition without `mcp` never advertises the bridge tools, so a call names no tool.
    if crate::edition::require(Some(step.run), crate::edition::EditionFeature::Mcp).is_err() {
        return Ok(refused(ToolRefusalCode::UnknownTool));
    }
    let role = crate::messaging::role_class(tx, step.run, step.actor)?;
    if role == "sideagent" {
        // SYN-6598: side-agent MCP requires both `[temper.tools.sideagent]` and an explicit
        // agent-profile `tools` entry (anonymous `side` without a profile entry gets none).
        let side_allowed = crate::agent_tools::side_tools(tx, step.run, step.actor)?;
        if !side_allowed.iter().any(|tool| tool == call.name) {
            return Ok(refused(ToolRefusalCode::ToolNotGranted));
        }
    } else if let Some(code) = crate::agent_tools::check_grant(tx, step, call.name)? {
        return Ok(refused(code));
    }
    let Some(intent) = intent(call.name, call.arguments) else {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    };
    enqueue(tx, step, call, &role, &intent)
}

pub(crate) fn dispatch_plugin(tx: &Transaction, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<ToolDispatch> {
    let key = StepKey { run: step.run, turn: step.turn, step: step.step };
    if !cfg!(feature = "public-edition") || step.actor != "core" || !crate::research_actions::is_core(tx, &key)? {
        return Ok(refused(ToolRefusalCode::UnknownTool));
    }
    let intent = match call.name {
        crate::core_plugin::DISCOVER => serde_json::from_str::<crate::core_plugin::Discover>(call.arguments)
            .ok().filter(|args| args.query.len() <= NAME_BYTES_MAX && !args.query.chars().any(char::is_control))
            .map(|arguments| Intent::PluginDiscover { arguments }),
        crate::core_plugin::READ => serde_json::from_str::<crate::core_plugin::Read>(call.arguments)
            .ok().filter(crate::core_plugin::Read::valid)
            .map(|arguments| Intent::PluginRead { arguments }),
        _ => None,
    };
    let Some(intent) = intent else {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    };
    enqueue(tx, step, call, "core", &intent)
}

fn enqueue(tx: &Transaction, step: &StepContext<'_>, call: &ToolCall<'_>, role: &str, intent: &Intent) -> Result<ToolDispatch> {
    let workspace: String = tx.query_row("SELECT target FROM binding WHERE id=1", [], |row| row.get(0))?;
    let request = serde_json::to_string(&intent)?;
    let digest = hex(request.as_bytes());
    tx.execute(
        "INSERT INTO mcp_host_calls(run,turn,step,call_id,op,request,request_digest,workspace,role,actor,cause)
         VALUES(?1,?2,?3,?4,?5,?6,?7,?8,?9,?10,?11)
         ON CONFLICT(run,turn,step,call_id) DO NOTHING",
        params![step.run, step.turn, step.step, call.call_id, intent.op().as_str(), request, digest, workspace, role, step.actor, step.cause],
    )?;
    Ok(ToolDispatch::AwaitingHost { digest })
}

/// The pending calls of `key` that wait for the host, in call order.
pub(crate) fn awaiting_host(tx: &Transaction, key: &StepKey<'_>) -> Result<Vec<String>> {
    let mut statement = tx.prepare(
        "SELECT h.call_id FROM mcp_host_calls h JOIN turn_step_calls c USING(run,turn,step,call_id)
         WHERE h.run=?1 AND h.turn=?2 AND h.step=?3 AND c.state=?4 ORDER BY c.ordinal",
    )?;
    let rows = statement.query_map(
        params![key.run, key.turn, key.step, crate::turn_steps::CallState::Pending.as_str()],
        |row| row.get(0),
    )?;
    Ok(rows.collect::<rusqlite::Result<Vec<String>>>()?)
}

/// One recorded host request, owned so it crosses into the blocking host phase.
struct HostRequest {
    call_id: String,
    intent: Intent,
    caller: Caller,
    actor: String,
}

/// A catalog pinned for this turn: identity, digest, and our class per tool.
#[derive(Clone, Debug, Serialize, Deserialize)]
pub(crate) struct Pin {
    pub(crate) server: String,
    pub(crate) identity: String,
    pub(crate) digest: String,
    pub(crate) tools: Vec<PinnedTool>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub(crate) struct PinnedTool {
    pub(crate) name: String,
    pub(crate) class: ToolClass,
}

impl Pin {
    fn class(&self, tool: &str) -> Option<ToolClass> {
        self.tools.iter().find(|pinned| pinned.name == tool).map(|pinned| pinned.class)
    }
}

/// The host `catalog` reply fields the pin keeps; schemas and descriptions stay on the host.
#[derive(Deserialize)]
struct CatalogReply {
    server: String,
    identity: String,
    digest: String,
    tools: Vec<PinnedTool>,
}

/// Where the bridge starts its host.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) enum HostSource {
    /// The shipped host on the provider interpreter.
    Provider,
    /// An explicit host program (tests).
    #[cfg_attr(not(test), allow(dead_code))]
    Explicit(McpHost),
}

impl HostSource {
    fn resolve(&self) -> Result<McpHost, HostRefusal> {
        match self {
            Self::Provider => McpHost::provider(),
            Self::Explicit(host) => Ok(host.clone()),
        }
    }
}

/// How one host-phase call ends.
enum Resolution {
    /// The model sees this `function_call_output`; `bytes` of host output were journaled.
    Settled {
        output: String,
        server: Option<String>,
        tool: Option<String>,
        op: HostOp,
        events: Vec<events::RecordRequest>,
    },
    /// A write-class call: propose the approval-gated effect instead.
    ProposeWrite { pin: Pin, tool: String, arguments: Box<RawValue>, payer: Option<Payer> },
    ProposePlugin { binding: crate::core_plugin::Binding, arguments: Box<RawValue> },
}

fn refusal_output(refusal: &HostRefusal) -> String {
    ToolOutput::Refused { code: ToolRefusalCode::Mcp(refusal.code), refusal: None }.encode()
}

/// lane:mcprun: a `run` refusal also carries its stage and bounded cause, so the model sees the
/// script's exception class and trimmed traceback (`mcp_run_script_error`), not just the code.
fn run_refusal_output(refusal: &HostRefusal) -> String {
    let code = serde_json::to_value(refusal.code).ok().and_then(|value| value.as_str().map(str::to_owned)).unwrap_or_default();
    let detail = crate::effect_refusal::EffectRefusal {
        code,
        stage: refusal.stage.clone(),
        cause: crate::effect_refusal::bounded_cause(&refusal.cause),
    };
    ToolOutput::Refused { code: ToolRefusalCode::Mcp(refusal.code), refusal: Some(detail) }.encode()
}

/// The host phase of one step: for every call awaiting the host, pin the catalog if the
/// turn has none for its server, run the op outside any transaction, and settle.
pub(crate) async fn run_host_step<J: StepJournal>(
    journal: &J,
    source: &HostSource,
    run: &str,
    turn: &str,
    step: u32,
) -> Result<()> {
    let (owned_run, owned_turn) = (run.to_owned(), turn.to_owned());
    let requests = journal.transact(move |db| load_requests(db, &owned_run, &owned_turn, step)).await?;
    for request in requests {
        let resolution = if matches!(request.intent, Intent::PluginDiscover { .. } | Intent::PluginRead { .. }) {
            resolve_plugin(&request).await?
        } else {
            match source.resolve() {
                Ok(host) => resolve(journal, host, turn, &request).await?,
                Err(refusal) => Resolution::Settled {
                    output: refusal_output(&refusal),
                    server: request.intent.server().map(str::to_owned),
                    tool: request.intent.tool().map(str::to_owned),
                    op: request.intent.op(),
                    events: Vec::new(),
                },
            }
        };
        let (run, turn) = (run.to_owned(), turn.to_owned());
        journal
            .transact(move |db| {
                let tx = db.transaction()?;
                let key = StepKey { run: &run, turn: &turn, step };
                match resolution {
                    Resolution::Settled { output, server, tool, op, events } => {
                        settle(&tx, &key, &request.call_id, &output, server.as_deref(), tool.as_deref(), op, &events)?;
                    }
                    Resolution::ProposeWrite { pin, tool, arguments, payer } => {
                        propose_write(&tx, &key, &request, &pin, &tool, arguments, payer)?;
                    }
                    Resolution::ProposePlugin { binding, arguments } => {
                        propose_plugin(&tx, &key, &request, binding, arguments)?;
                    }
                }
                tx.commit()?;
                Ok(())
            })
            .await?;
    }
    let (run, turn) = (run.to_owned(), turn.to_owned());
    journal
        .transact(move |db| {
            let tx = db.transaction()?;
            let key = StepKey { run: &run, turn: &turn, step };
            if crate::turn_steps::unsettled_calls(&tx, key.run, key.turn, key.step)? == 0 {
                crate::turn_steps::close_step(&tx, &key)?;
            }
            tx.commit()?;
            Ok(())
        })
        .await
}


async fn resolve_plugin(request: &HostRequest) -> Result<Resolution> {
    let settle = |output: String| Resolution::Settled {
        output,
        server: request.intent.server().map(str::to_owned),
        tool: request.intent.tool().map(str::to_owned),
        op: request.intent.op(),
        events: Vec::new(),
    };
    let refuse = |code| settle(ToolOutput::Refused { code, refusal: None }.encode());
    let query = match &request.intent {
        Intent::PluginDiscover { arguments } => &arguments.query,
        Intent::PluginRead { arguments } => &arguments.package,
        _ => unreachable!("non-plugin operation entered plugin host"),
    };
    if request.caller.role != "core" || request.actor != "core" {
        return Ok(refuse(ToolRefusalCode::ToolNotGranted));
    }
    let (caller, query) = (request.caller.clone(), query.clone());
    let result = tokio::task::spawn_blocking(move || crate::core_plugin::discover(&caller.workspace, &caller.run, &query)).await;
    let Ok(Ok(tools)) = result else {
        return Ok(refuse(ToolRefusalCode::PluginUnavailable));
    };
    if let Intent::PluginRead { arguments } = &request.intent {
        return Ok(match prepare_plugin_read(arguments, tools) {
            Ok(resolution) => resolution,
            Err(code) => refuse(code),
        });
    }
    let tools: Vec<_> = tools.iter().map(crate::core_plugin::Tool::discovery_output).collect();
    let output = to_raw_value(&json!({"tools": tools}))?;
    Ok(settle(ToolOutput::Complete { output: Some(output) }.encode()))
}

fn prepare_plugin_read(
    request: &crate::core_plugin::Read,
    tools: Vec<crate::core_plugin::Tool>,
) -> std::result::Result<Resolution, ToolRefusalCode> {
    let Some(tool) = tools.into_iter().find(|tool| request.matches(&tool.binding)) else {
        return Err(ToolRefusalCode::PluginBindingChanged);
    };
    let arguments = request.arguments().map_err(|_| ToolRefusalCode::ToolArgumentsInvalid)?;
    if !tool.binding.allows_arguments(&arguments) {
        return Err(ToolRefusalCode::PluginArgumentsOutOfScope);
    }
    Ok(Resolution::ProposePlugin { binding: tool.binding, arguments })
}

fn propose_plugin(
    tx: &Transaction,
    key: &StepKey<'_>,
    request: &HostRequest,
    binding: crate::core_plugin::Binding,
    arguments: Box<RawValue>,
) -> Result<()> {
    let identity = key.identity(tx)?;
    let cause: i64 = tx.query_row(
        "SELECT cause FROM mcp_host_calls WHERE run=?1 AND turn=?2 AND step=?3 AND call_id=?4",
        params![key.run, key.turn, key.step, request.call_id],
        |row| row.get(0),
    )?;
    let summary = ApprovalSummary::PluginRead {
        package: binding.package.clone(),
        tool: binding.tool.clone(),
        read_scope: binding.read_scope.clone(),
        arguments: preview(arguments.get()),
    };
    let body = crate::core_plugin::Body {
        workspace: request.caller.workspace.to_str().context("plugin_workspace_invalid")?.to_owned(),
        binding,
        arguments,
        summary: approval_summary::to_value(&summary)?,
    };
    let digest = effect_id(&identity, key.step, &request.call_id);
    let effect = format!("plugin-read-{}", &digest[..32]);
    let proposal = crate::effect_delivery::propose(tx, key.run, ProposalInput {
        cause,
        origin: ProposalOrigin::Turn { id: key.turn, actor: &request.actor },
        action: Action::PluginRead,
        before: None,
        name: format!("{effect}.json"),
        effect,
        content: serde_json::to_string(&body)?,
    });
    match proposal {
        Ok(receipt) => record_awaiting_approval(tx, key, &request.call_id, &receipt.effect),
        Err(error) => match crate::tool_registry::effect_domain_code(&error) {
            Some(code) => {
                let output = ToolOutput::Refused { code, refusal: None }.encode();
                settle(tx, key, &request.call_id, &output, Some(&body.binding.package), Some(&body.binding.tool), HostOp::PluginRead, &[])
            }
            None => Err(error),
        },
    }
}

fn load_requests(db: &mut Connection, run: &str, turn: &str, step: u32) -> Result<Vec<HostRequest>> {
    let tx = db.transaction()?;
    let key = StepKey { run, turn, step };
    let requests = awaiting_host(&tx, &key)?.into_iter().map(|call_id| request_of(&tx, &key, call_id)).collect::<Result<_>>()?;
    tx.commit()?;
    Ok(requests)
}

/// The recorded request of one call.
fn request_of(tx: &Transaction, key: &StepKey<'_>, call_id: String) -> Result<HostRequest> {
    let (request, workspace, role, actor): (String, String, String, String) = tx.query_row(
        "SELECT request,workspace,role,actor FROM mcp_host_calls WHERE run=?1 AND turn=?2 AND step=?3 AND call_id=?4",
        params![key.run, key.turn, key.step, call_id],
        |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?)),
    )?;
    Ok(HostRequest {
        call_id,
        intent: serde_json::from_str(&request).context("mcp_host_request_invalid")?,
        caller: Caller { run: key.run.to_owned(), workspace: PathBuf::from(workspace), role, turn: Some(key.identity(tx)?) },
        actor,
    })
}

/// Run the host op off the async executor.
async fn host_op(host: McpHost, op: HostOp, caller: Caller, request: Box<RawValue>) -> Result<Result<Box<RawValue>, HostRefusal>> {
    tokio::task::spawn_blocking(move || host.run(op, &caller, &request, host::HOST_TIMEOUT))
        .await
        .context("mcp_host_task_failed")
}

async fn resolve<J: StepJournal>(journal: &J, host: McpHost, turn: &str, request: &HostRequest) -> Result<Resolution> {
    let settled = |reply: Result<Box<RawValue>, HostRefusal>| -> Result<Resolution> {
        let (output, events) = match reply {
            Ok(reply) => {
                let events = events::extract_host_events(reply.get());
                (ToolOutput::Complete { output: Some(reply) }.encode(), events)
            }
            Err(refusal) if matches!(request.intent, Intent::Run { .. }) => (run_refusal_output(&refusal), Vec::new()),
            Err(refusal) => (refusal_output(&refusal), Vec::new()),
        };
        Ok(Resolution::Settled {
            output,
            server: request.intent.server().map(str::to_owned),
            tool: request.intent.tool().map(str::to_owned),
            op: request.intent.op(),
            events,
        })
    };
    let caller = request.caller.clone();
    match &request.intent {
        Intent::PluginDiscover { .. } | Intent::PluginRead { .. } => anyhow::bail!("plugin_requires_confined_host"),
        Intent::Search { query, server } => {
            let servers: Vec<&str> = server.iter().map(String::as_str).collect();
            let body = to_raw_value(&json!({"query": query, "servers": servers, "limit": SEARCH_RESULTS_MAX}))?;
            settled(host_op(host, HostOp::Search, caller, body).await?)
        }
        Intent::Describe { server, tool } => {
            let pin = match pinned(journal, &host, &caller, turn, server).await? {
                Ok(pin) => pin,
                Err(refusal) => return settled(Err(refusal)),
            };
            let body = to_raw_value(&json!({"server": server, "tool": tool, "digest": pin.digest}))?;
            settled(host_op(host, HostOp::Describe, caller, body).await?)
        }
        Intent::Call { server, tool, arguments } => {
            let arguments = RawValue::from_string(arguments.clone())?;
            let pin = match pinned(journal, &host, &caller, turn, server).await? {
                Ok(pin) => pin,
                Err(refusal) => return settled(Err(refusal)),
            };
            match pin.class(tool) {
                // Only a tool the pin classifies as a read reaches the host without a card.
                Some(ToolClass::Read) => {
                    let body = to_raw_value(&json!({"server": server, "tool": tool, "arguments": arguments, "digest": pin.digest, "class": ToolClass::Read}))?;
                    match host_op(host, HostOp::Call, caller, body).await? {
                        Err(refusal) if refusal.code == McpRefusalCode::McpTextNeedsApproval && request.caller.role != "sideagent" => {
                            // A read escalated for its text size is still free.
                            Ok(Resolution::ProposeWrite { pin, tool: tool.clone(), arguments, payer: None })
                        }
                        reply => settled(reply),
                    }
                }
                // SYN-6598 (MCP Phase 4): side agents may use read-only MCP tools only; never propose a write card.
                Some(ToolClass::Write) if caller.role == "sideagent" => settled(Err(HostRefusal {
                    code: McpRefusalCode::McpToolNotGranted,
                    stage: "grant".into(),
                    cause: format!("side agents have read-only MCP access; write tool {tool} on {server} is refused"),
                    retryable: false,
                })),
                Some(ToolClass::Write) => {
                    // A person should not decide a paid call that its own server would refuse. Only a
                    // refusal ends here: `ok` still leads to the card, and the call is checked again.
                    let mut payer = None;
                    if server == paid_index::INDEX_SERVER {
                        let body = to_raw_value(&json!({"server": server, "tool": tool, "arguments": arguments, "digest": pin.digest}))?;
                        let checked = host_op(host, HostOp::Check, caller, body).await?;
                        payer = match checked.and_then(|reply| paid_index::payer(tool, &reply)) {
                            Ok(payer) => payer,
                            Err(refusal) => return settled(Err(refusal)),
                        };
                    }
                    Ok(Resolution::ProposeWrite { pin, tool: tool.clone(), arguments, payer })
                }
                None => settled(Err(HostRefusal {
                    code: McpRefusalCode::McpToolUnknown,
                    stage: "pin".into(),
                    cause: format!("tool {tool} is not in the pinned catalog of {server}"),
                    retryable: false,
                })),
            }
        }
        // lane:mcprun: the host binds only the pin's read tools and enforces class, grant and
        // trust per call inside the run; a write the script attempts refuses mcp_run_write_refused.
        Intent::Run { server, script } => {
            let pin = match pinned(journal, &host, &caller, turn, server).await? {
                Ok(pin) => pin,
                Err(refusal) => return settled(Err(refusal)),
            };
            let body = to_raw_value(&json!({"server": server, "digest": pin.digest, "script": script}))?;
            settled(host_op(host, HostOp::Run, caller, body).await?)
        }
    }
}

/// The turn's pin for `server`: the journaled one, or a fresh `catalog` op journaled now.
async fn pinned<J: StepJournal>(
    journal: &J,
    host: &McpHost,
    caller: &Caller,
    turn: &str,
    server: &str,
) -> Result<Result<Pin, HostRefusal>> {
    let (r, t, s) = (caller.run.clone(), turn.to_owned(), server.to_owned());
    if let Some(pin) = journal.transact(move |db| read_pin(db, &r, &t, &s)).await? {
        return Ok(Ok(pin));
    }
    let body = to_raw_value(&json!({"server": server, "refresh": false}))?;
    let reply = match host_op(host.clone(), HostOp::Catalog, caller.clone(), body).await? {
        Ok(reply) => reply,
        Err(refusal) => return Ok(Err(refusal)),
    };
    let piggybacked = events::extract_host_events(reply.get());
    let catalog = match serde_json::from_str::<CatalogReply>(reply.get()) {
        Ok(catalog) if catalog.server == server && catalog.tools.len() <= CATALOG_TOOLS_MAX => catalog,
        Ok(_) => return Ok(Err(HostRefusal::host_failed("catalog", "catalog_reply_mismatch"))),
        Err(error) => return Ok(Err(HostRefusal::host_failed("catalog", format!("catalog_reply_invalid: {error}")))),
    };
    let pin = Pin { server: catalog.server, identity: catalog.identity, digest: catalog.digest, tools: catalog.tools };
    let (r, t) = (caller.run.clone(), turn.to_owned());
    let stored = journal.transact(move |db| record_pin(db, &r, &t, pin, &piggybacked)).await?;
    Ok(Ok(stored))
}

fn read_pin(db: &Connection, run: &str, turn: &str, server: &str) -> Result<Option<Pin>> {
    let row: Option<(String, String, String)> = db
        .query_row(
            "SELECT identity,digest,tools FROM mcp_catalog_pins WHERE run=?1 AND turn=?2 AND server=?3",
            params![run, turn, server],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
        )
        .optional()?;
    row.map(|(identity, digest, tools)| {
        Ok(Pin { server: server.to_owned(), identity, digest, tools: serde_json::from_str(&tools)? })
    })
    .transpose()
}

/// Journal the turn's pin once (`mcp.catalog.pinned`); a pin already journaled wins.
fn record_pin(db: &mut Connection, run: &str, turn: &str, pin: Pin, piggybacked: &[events::RecordRequest]) -> Result<Pin> {
    let tx = db.transaction()?;
    if let Some(existing) = read_pin(&tx, run, turn, &pin.server)? {
        tx.commit()?;
        return Ok(existing);
    }
    let cause: i64 = tx.query_row(
        "SELECT COALESCE(MAX(cause),0) FROM mcp_host_calls WHERE run=?1 AND turn=?2",
        params![run, turn],
        |row| row.get(0),
    )?;
    let seq = crate::journal::append_explicit(
        &tx,
        run,
        CATALOG_PINNED,
        cause,
        // Names and classes only, never schemas (schemas come from `describe`).
        json!({"server": pin.server, "identity": pin.identity, "digest": pin.digest, "tools": pin.tools}),
        FactMetadata {
            actor: ActorRef::Engine,
            cause: CauseRef::Turn(turn),
            subject: SubjectId::Turn(turn),
            turn: Some(turn),
            kind_version: 1,
        },
    )?;
    tx.execute(
        "INSERT INTO mcp_catalog_pins(run,turn,server,identity,digest,tools,seq) VALUES(?1,?2,?3,?4,?5,?6,?7)",
        params![run, turn, pin.server, pin.identity, pin.digest, serde_json::to_string(&pin.tools)?, seq],
    )?;
    events::record_piggybacked(&tx, run, cause, Some(turn), None, piggybacked)?;
    tx.commit()?;
    Ok(pin)
}

/// Settle one host-phase call: `mcp.call.settled` carries the output digest and size only.
#[allow(clippy::too_many_arguments)]
fn settle(
    tx: &Transaction,
    key: &StepKey<'_>,
    call_id: &str,
    output: &str,
    server: Option<&str>,
    tool: Option<&str>,
    op: HostOp,
    piggybacked: &[events::RecordRequest],
) -> Result<()> {
    let cause: i64 = tx.query_row(
        "SELECT cause FROM mcp_host_calls WHERE run=?1 AND turn=?2 AND step=?3 AND call_id=?4",
        params![key.run, key.turn, key.step, call_id],
        |row| row.get(0),
    )?;
    crate::journal::append_explicit(
        tx,
        key.run,
        CALL_SETTLED,
        cause,
        json!({"step": key.step, "call_id": call_id, "op": op.as_str(), "server": server, "tool": tool,
               "output_digest": hex(output.as_bytes()), "bytes": output.len()}),
        FactMetadata {
            actor: ActorRef::Engine,
            cause: CauseRef::Tool(call_id),
            subject: SubjectId::Tool(call_id),
            turn: Some(key.turn),
            kind_version: 1,
        },
    )?;
    events::record_piggybacked(tx, key.run, cause, Some(key.turn), Some(call_id), piggybacked)?;
    record_call_settled(tx, key, call_id, output)
}

/// The digest-bound body of an approval-gated MCP write.
#[derive(Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct WriteBody {
    pub(crate) server: String,
    pub(crate) identity: String,
    pub(crate) tool: String,
    /// A follow-up may be a read. Only the original journaled catalog can say so.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) pinned_class: Option<ToolClass>,
    pub(crate) arguments: Box<RawValue>,
    pub(crate) summary: serde_json::Value,
    pub(crate) catalog_digest: String,
    /// The role class whose grants the host enforces at delivery.
    pub(crate) role: String,
    pub(crate) workspace: PathBuf,
    /// `Caller::turn` of the turn that proposed it.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) turn: Option<String>,
}

fn propose_write(
    tx: &Transaction,
    key: &StepKey<'_>,
    request: &HostRequest,
    pin: &Pin,
    tool: &str,
    arguments: Box<RawValue>,
    payer: Option<Payer>,
) -> Result<()> {
    let identity = key.identity(tx)?;
    let cause: i64 = tx.query_row(
        "SELECT cause FROM mcp_host_calls WHERE run=?1 AND turn=?2 AND step=?3 AND call_id=?4",
        params![key.run, key.turn, key.step, request.call_id],
        |row| row.get(0),
    )?;
    let id = effect_id(&identity, key.step, &request.call_id);
    let effect = format!("mcp-call-{}", &id[..32]);
    let summary = ApprovalSummary::McpCall {
        server: pin.server.clone(),
        tool: tool.to_owned(),
        arguments: preview(arguments.get()),
        payer,
    };
    let body = WriteBody {
        pinned_class: None,
        server: pin.server.clone(),
        identity: pin.identity.clone(),
        tool: tool.to_owned(),
        arguments,
        summary: approval_summary::to_value(&summary)?,
        catalog_digest: pin.digest.clone(),
        role: request.caller.role.clone(),
        workspace: request.caller.workspace.clone(),
        turn: request.caller.turn.clone(),
    };
    let proposed = crate::effect_delivery::propose(
        tx,
        key.run,
        ProposalInput {
            cause,
            origin: ProposalOrigin::Turn { id: key.turn, actor: &request.actor },
            action: Action::McpCall,
            before: None,
            effect,
            name: format!("mcp-call-{}.json", &id[..32]),
            content: serde_json::to_string_pretty(&body)?,
        },
    );
    match proposed {
        Ok(receipt) => record_awaiting_approval(tx, key, &request.call_id, &receipt.effect),
        Err(error) => match crate::tool_registry::effect_domain_code(&error) {
            Some(code) => {
                let output = ToolOutput::Refused { code, refusal: None }.encode();
                settle(tx, key, &request.call_id, &output, Some(&pin.server), Some(tool), HostOp::Call, &[])
            }
            None => Err(error),
        },
    }
}

/// A one-line, bounded preview of the exact arguments; the card body shows them whole.
fn preview(arguments: &str) -> String {
    let mut line: String = arguments.chars().filter(|c| !c.is_control()).take(SUMMARY_CHARS_MAX).collect();
    if arguments.chars().count() > SUMMARY_CHARS_MAX {
        line.push('…');
    }
    line
}

/// Delivery of an approved `Action::McpCall`: the host `call` op with the pinned digest.
/// A pre-send refusal settles refused; anything else leaves the write in doubt, and an
/// in-doubt write is never retried automatically (delivery reconciles it as a lookup).
/// `run` is the effect's own run, so a body cannot name another.
pub(crate) fn deliver(source: &HostSource, run: &str, body: &str, receipt: Option<&std::path::Path>) -> Result<Box<RawValue>, ApplyFailure> {
    let body: WriteBody = serde_json::from_str(body)
        .context("mcp_write_body_invalid")
        .map_err(ApplyFailure::Refused)?;
    let host = source.resolve().map_err(|refusal| ApplyFailure::Refused(refusal.into()))?;
    // `payer` is who the card named, or null: the Index server refuses when another one would pay now.
    // Older bodies requested write checks. A new read must still be a read in the host's pinned catalog.
    let class = body.pinned_class.unwrap_or(ToolClass::Write);
    let request = to_raw_value(&json!({"server": body.server, "tool": body.tool, "arguments": body.arguments,
                                       "digest": body.catalog_digest, "class": class, "payer": body.summary["payer"]}))
        .context("mcp_write_request")
        .map_err(ApplyFailure::Refused)?;
    let timeout = host::write_timeout(&body.server);
    let caller = Caller { run: run.to_owned(), workspace: body.workspace, role: body.role, turn: body.turn };
    match host.run_with_receipt(HostOp::Call, &caller, &request, timeout, receipt) {
        Ok(reply) => Ok(reply),
        Err(refusal) if refusal.code.pre_send() => Err(ApplyFailure::Refused(refusal.into())),
        Err(refusal) => Err(ApplyFailure::InDoubt(refusal.into())),
    }
}

/// Only a complete host reply for this operation and dispatch can end uncertainty.
/// The host publishes a private file before replying. A lookup never starts a host.
pub(crate) fn lookup(path: &std::path::Path) -> Option<Result<Box<RawValue>, HostRefusal>> {
    use std::io::Read;
    use std::os::unix::fs::{MetadataExt, OpenOptionsExt};

    let file = std::fs::OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(path).ok()?;
    let meta = file.metadata().ok()?;
    if !meta.is_file() || meta.mode() & 0o077 != 0 || meta.uid() != std::fs::metadata(path.parent()?).ok()?.uid() {
        return None;
    }
    let mut bytes = Vec::new();
    file.take((host::HOST_STDOUT_BYTES_MAX + 66) as u64).read_to_end(&mut bytes).ok()?;
    let (checksum, payload) = bytes.split_at_checked(65)?;
    if payload.len() > host::HOST_STDOUT_BYTES_MAX {
        return None;
    }
    let digest = Sha256::new().chain_update(path.file_name()?.as_encoded_bytes()).chain_update(payload);
    if checksum != format!("{:x}\n", digest.finalize()).as_bytes() {
        return None;
    }
    match host::parse_reply(payload) {
        Ok(reply) => Some(Ok(reply)),
        Err(refusal) if refusal.code.pre_send() => Some(Err(refusal)),
        Err(_) => None,
    }
}

/// The transcript target of a bridge call (`kind: "mcp"` rows): `server · tool`, or the search.
pub(crate) fn transcript_target(name: &str, arguments: &str) -> String {
    match intent(name, arguments) {
        Some(Intent::Search { query, server }) => match server {
            Some(server) => format!("{server} · search {query}"),
            None => format!("search {query}"),
        },
        Some(Intent::Describe { server, tool }) => format!("{server} · describe {tool}"),
        Some(Intent::Call { server, tool, .. }) => format!("{server} · {tool}"),
        Some(Intent::Run { server, .. }) => format!("{server} · run"),
        _ => name.to_owned(),
    }
}

#[cfg(test)]
#[path = "mcp_bridge/tests.rs"]
mod tests;
#[cfg(test)]
mod lost_tests;
#[cfg(test)]
mod results_tests;
