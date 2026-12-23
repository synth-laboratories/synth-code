//! The system prompt's MCP server lines (MCP_PLAN.md §4.5, §8 "Search"), lane:mcpinteg.
//!
//! Before a turn's first step request is built, the host's empty-query `search` returns, for
//! each server this workspace enables and trusts, its curated `always_show` tools and its
//! instructions. The runtime renders one line per server and journals it once per turn
//! (`mcp.servers.line` plus an `mcp_server_lines` row). Every step request of the turn, and
//! every replay of it, reads the journaled copy, so the request bytes never depend on a
//! second host call.

use std::{
    collections::BTreeMap,
    path::{Path, PathBuf},
};

use anyhow::Result;
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::Deserialize;
use serde_json::{json, value::to_raw_value};

use super::host::{Caller, HostOp, HostRefusal};
use super::{HostSource, SEARCH_RESULTS_MAX, host_op};
use crate::project_file::{self, ProjectFileRefusal};
use crate::project_file_notice;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use crate::step_loop::StepJournal;
use crate::tool_registry::FunctionTool;

pub(crate) const SERVERS_LINE: &str = "mcp.servers.line";

/// Migration step `mcp_integ_v1` (lane:mcpinteg, SYN-6466).
pub(crate) const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS mcp_server_lines(
    run TEXT NOT NULL,
    turn TEXT NOT NULL,
    outcome TEXT NOT NULL CHECK(outcome IN ('listed','no_servers','refused')),
    line TEXT,
    seq INTEGER,
    PRIMARY KEY(run,turn)
);";

/// Bytes one server's line may take (`limits.toml`).
const LINE_BYTES_MAX: usize = engine_core::limits::MCP_BRIDGE_SERVER_LINE_BYTES_MAX;
const CONFIG_FILE: &str = "synth-code.toml";
/// `context_config_bytes` in limits.toml: the client reads the same file under the same bound.
const CONFIG_BYTES_MAX: usize = engine_core::limits::CONTEXT_CONFIG_BYTES;
const CUT_MARK: &str = " … (cut; mcp_search returns the rest)";

/// How the turn's server line was decided. Closed; journaled with the turn.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) enum LineOutcome {
    /// The host listed at least one server: the prompt carries these lines.
    Listed(String),
    /// The workspace enables no MCP server, or the host listed none: no line.
    NoServers,
    /// The host refused or failed; the prompt carries no line and the code is journaled.
    Refused(HostRefusal),
}

impl LineOutcome {
    const fn as_str(&self) -> &'static str {
        match self {
            Self::Listed(_) => "listed",
            Self::NoServers => "no_servers",
            Self::Refused(_) => "refused",
        }
    }
}

/// What the host phase needs to decide a turn's line; `None` when it is already journaled.
pub(crate) struct LineRequest {
    caller: Caller,
    turn: String,
    cause: i64,
}

/// Inside a journal phase: the request for this turn's line, or `None` when one is journaled.
pub(crate) fn pending(tx: &Transaction, run: &str, turn: &str, actor: &str, cause: i64) -> Result<Option<LineRequest>> {
    if journaled_outcome(tx, run, turn)?.is_some() {
        return Ok(None);
    }
    // No bound workspace: no MCP server can be enabled, so there is no line to decide.
    let Some(workspace) = tx
        .query_row("SELECT target FROM binding WHERE id=1", [], |row| row.get::<_, String>(0))
        .optional()?
        .map(PathBuf::from)
    else {
        return Ok(None);
    };
    // A workspace that enables no server journals `no_servers` here: no host spawn, no fact,
    // and a later config edit cannot change this turn's replays.
    let enabled = match workspace_enables_servers(&workspace) {
        Ok(enabled) => enabled,
        Err(refusal) => {
            let reader = project_file_notice::Reader { run, turn: Some(turn), cause };
            project_file_notice::record(tx, reader, CONFIG_FILE, refusal)?;
            false
        }
    };
    if !enabled {
        tx.execute(
            "INSERT OR IGNORE INTO mcp_server_lines(run,turn,outcome,line,seq) VALUES(?1,?2,'no_servers',NULL,NULL)",
            params![run, turn],
        )?;
        return Ok(None);
    }
    let role = crate::messaging::role_class(tx, run, actor)?;
    let caller = Caller { run: run.to_owned(), workspace, role };
    Ok(Some(LineRequest { caller, turn: turn.to_owned(), cause }))
}

/// Between journal phases: ask the host and journal the outcome. A line journaled meanwhile wins.
pub(crate) async fn resolve<J: StepJournal>(journal: &J, source: &HostSource, request: LineRequest) -> Result<()> {
    let outcome = {
        match source.resolve() {
            Ok(host) => {
                let body = to_raw_value(&json!({"query": "", "servers": [], "limit": SEARCH_RESULTS_MAX}))?;
                match host_op(host, HostOp::Search, request.caller.clone(), body).await? {
                    Ok(reply) => match serde_json::from_str::<SearchReply>(reply.get()) {
                        Ok(reply) => render(&reply).map_or(LineOutcome::NoServers, LineOutcome::Listed),
                        Err(error) => LineOutcome::Refused(HostRefusal::host_failed("search", format!("search_reply_invalid: {error}"))),
                    },
                    Err(refusal) => LineOutcome::Refused(refusal),
                }
            }
            Err(refusal) => LineOutcome::Refused(refusal),
        }
    };
    journal.transact(move |db| record(db, &request.caller.run, &request.turn, request.cause, &outcome)).await
}

/// The journaled line of this turn, for the step request (and its replays).
pub(crate) fn journaled(tx: &Transaction, run: &str, turn: &str) -> Result<Option<String>> {
    Ok(tx
        .query_row("SELECT line FROM mcp_server_lines WHERE run=?1 AND turn=?2", params![run, turn], |row| {
            row.get::<_, Option<String>>(0)
        })
        .optional()?
        .flatten())
}

/// The tools a step offers (lane:fixgate, SYN-6466). The bridge tools reach only the servers the
/// turn's journaled line lists, so with no line (no server, no workspace, or a refused search)
/// they are withheld: every call would be refused. The line is journaled, so replays offer the
/// same set.
pub(crate) fn offered(tools: Vec<FunctionTool>, line: Option<&str>) -> Vec<FunctionTool> {
    if line.is_some() {
        return tools;
    }
    tools.into_iter().filter(|tool| !super::is_bridge_tool(tool.name)).collect()
}

fn journaled_outcome(db: &Connection, run: &str, turn: &str) -> Result<Option<String>> {
    Ok(db
        .query_row("SELECT outcome FROM mcp_server_lines WHERE run=?1 AND turn=?2", params![run, turn], |row| row.get(0))
        .optional()?)
}

/// Whether `<workspace>/synth-code.toml` names any `[mcp.servers.*]` table. Unparsable config is
/// left to the host, which refuses it typed.
fn workspace_enables_servers(workspace: &Path) -> Result<bool, ProjectFileRefusal> {
    let Some(text) = project_file::read_text(workspace, Path::new(CONFIG_FILE), CONFIG_BYTES_MAX)? else {
        return Ok(false);
    };
    Ok(match text.parse::<toml::Table>() {
        Ok(table) => table
            .get("mcp")
            .and_then(|mcp| mcp.get("servers"))
            .and_then(toml::Value::as_table)
            .is_some_and(|servers| !servers.is_empty()),
        Err(_) => true,
    })
}

#[derive(Deserialize)]
struct SearchReply {
    hits: Vec<Hit>,
    #[serde(default)]
    instructions: BTreeMap<String, String>,
}

#[derive(Deserialize)]
struct Hit {
    server: String,
    tool: String,
}

/// One line per server, sorted by id: its `always_show` tools, then its instructions.
fn render(reply: &SearchReply) -> Option<String> {
    let mut servers: BTreeMap<&str, Vec<&str>> = BTreeMap::new();
    for hit in &reply.hits {
        servers.entry(hit.server.as_str()).or_default().push(hit.tool.as_str());
    }
    for server in reply.instructions.keys() {
        servers.entry(server.as_str()).or_default();
    }
    if servers.is_empty() {
        return None;
    }
    let lines: Vec<String> = servers
        .iter()
        .map(|(server, tools)| {
            let tools = if tools.is_empty() { String::new() } else { format!(" Common tools: {}.", tools.join(", ")) };
            let instructions = reply.instructions.get(*server).map(|text| one_line(text)).unwrap_or_default();
            let head = format!("MCP server {server}: reach it with mcp_search, mcp_describe, mcp_call and mcp_run.{tools}");
            let line = if instructions.is_empty() { head } else { format!("{head} Server instructions: {instructions}") };
            bounded(line)
        })
        .collect();
    Some(lines.join("\n"))
}

fn one_line(text: &str) -> String {
    text.split_whitespace().collect::<Vec<_>>().join(" ")
}

/// Cut a line past `LINE_BYTES_MAX` at a char boundary, and say so in the line.
fn bounded(line: String) -> String {
    if line.len() <= LINE_BYTES_MAX {
        return line;
    }
    let mut end = LINE_BYTES_MAX - CUT_MARK.len();
    while !line.is_char_boundary(end) {
        end -= 1;
    }
    format!("{}{CUT_MARK}", &line[..end])
}

fn record(db: &mut Connection, run: &str, turn: &str, cause: i64, outcome: &LineOutcome) -> Result<()> {
    let tx = db.transaction()?;
    if journaled_outcome(&tx, run, turn)?.is_some() {
        tx.commit()?;
        return Ok(());
    }
    let (line, code) = match outcome {
        LineOutcome::Listed(line) => (Some(line.as_str()), None),
        LineOutcome::NoServers => (None, None),
        LineOutcome::Refused(refusal) => (None, Some(refusal.code)),
    };
    // A workspace with no MCP server journals the row only, so ordinary turns gain no fact.
    let seq = if matches!(outcome, LineOutcome::NoServers) {
        None
    } else {
        Some(crate::journal::append_explicit(
            &tx,
            run,
            SERVERS_LINE,
            cause,
            json!({"outcome": outcome.as_str(), "code": code, "bytes": line.map_or(0, str::len),
                   "line_digest": line.map(|line| super::hex(line.as_bytes()))}),
            FactMetadata {
                actor: ActorRef::Engine,
                cause: CauseRef::Turn(turn),
                subject: SubjectId::Turn(turn),
                turn: Some(turn),
                kind_version: 1,
            },
        )?)
    };
    tx.execute(
        "INSERT INTO mcp_server_lines(run,turn,outcome,line,seq) VALUES(?1,?2,?3,?4,?5)",
        params![run, turn, outcome.as_str(), line, seq],
    )?;
    tx.commit()?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn lines_list_always_show_tools_and_instructions_and_cut_visibly() {
        let reply: SearchReply = serde_json::from_str(
            r#"{"ok":true,"hits":[{"server":"linear","tool":"list_issues"},{"server":"linear","tool":"save_issue"}],
                "instructions":{"linear":"save_* tools\nare upserts","notion":"pages"}}"#,
        )
        .unwrap_or_else(|error| panic!("{error}"));
        let line = render(&reply).unwrap_or_default();
        assert_eq!(
            line,
            "MCP server linear: reach it with mcp_search, mcp_describe, mcp_call and mcp_run. Common tools: list_issues, save_issue. Server instructions: save_* tools are upserts\n\
             MCP server notion: reach it with mcp_search, mcp_describe, mcp_call and mcp_run. Server instructions: pages"
        );
        let empty: SearchReply = serde_json::from_str(r#"{"hits":[],"instructions":{}}"#).unwrap_or_else(|error| panic!("{error}"));
        assert_eq!(render(&empty), None);
        let long = bounded("é".repeat(LINE_BYTES_MAX));
        assert!(long.len() <= LINE_BYTES_MAX && long.ends_with(CUT_MARK), "{}", long.len());
    }
}
