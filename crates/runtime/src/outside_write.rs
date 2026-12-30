//! `outside_write`: Core puts one write to GitHub before the person, and code makes it (SUB-1527).
//!
//! Actor: Core, in its own turn. Operation: push one branch, open an issue or a pull request, or
//! comment. Resource: one repository. Authority: the person's own answer to the card of exactly this
//! write. No mode, grant or client answers it, and no agent has the key that makes it.
//!
//! `python/synth_code/outside_write_run.py` checks the content against the project's rules, draws the
//! card and later makes the write. The effect's body holds the repository, the branch, the commit or
//! the text, so its digest covers them, and Python refuses when the project or GitHub is not what the
//! card said. Delivery sends once. A write that was cut off is only looked for, never sent again.

use anyhow::{Context, Result};
use rusqlite::{Transaction, params};
use serde::{Deserialize, Serialize};
use serde_json::value::{RawValue, to_raw_value};
use sha2::{Digest, Sha256};
use std::path::PathBuf;
use std::time::Duration;

use crate::effect_delivery::{ProposalOrigin, file_authority::ApplyFailure};
use crate::effect_refusal::{EffectRefusal, bounded_cause};
use crate::files::Action;
use crate::journal::ProposalInput;
use crate::python_ask::Unanswered;
use crate::security_change::{declined_since_written, refused_delivery};
use crate::step_loop::StepJournal;
use crate::tool_registry::{FunctionTool, StepContext, ToolCall, ToolDispatch, ToolRefusalCode, effect_id, refused, refused_with};
use crate::turn_steps::{CallState, StepKey, record_awaiting_approval, record_call_settled};

pub(crate) const TOOL: &str = "outside_write";
const CORE: &str = "core";
const MODULE: &str = "synth_code.outside_write_run";
const WRITE_WITHIN: Duration = Duration::from_secs(engine_core::limits::OUTSIDE_WRITE_SECONDS);
const LOOK_WITHIN: Duration = Duration::from_secs(engine_core::limits::OUTSIDE_WRITE_LOOK_SECONDS);

const DESCRIPTION: &str = "Write to GitHub with the user's key, when the user asks for it. Each call waits on a card that only the user answers, and Synth Code then makes exactly that write once. kind push sends the project's local branch to the branch of the same name in repo (branch). It never forces, so bring in newer commits first. kind issue opens an issue (title, body), kind comment writes under an issue or pull request (number, body), and kind pull opens a pull request from branch into base in the same repo (branch, base, title, body). Commit and push the branch first. repo is owner/name. Set fields that the kind does not take to null. The user sees reason as your words.";
const SCHEMA_JSON: &str = r#"{"type":"object","properties":{"kind":{"type":"string","enum":["push","issue","comment","pull"]},"repo":{"type":"string"},"branch":{"type":["string","null"]},"base":{"type":["string","null"]},"number":{"type":["integer","null"]},"title":{"type":["string","null"]},"body":{"type":["string","null"]},"reason":{"type":"string"}},"required":["kind","repo","branch","base","number","title","body","reason"],"additionalProperties":false}"#;

/// The write each waiting call asks for, until the host phase settles the call.
pub(crate) const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS outside_requests(
    run TEXT NOT NULL,
    turn TEXT NOT NULL,
    step INTEGER NOT NULL,
    call_id TEXT NOT NULL,
    request TEXT NOT NULL,
    cause INTEGER NOT NULL,
    PRIMARY KEY(run,turn,step,call_id)
);";

#[derive(Clone, Copy, Debug, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
enum Kind {
    Push,
    Issue,
    Comment,
    Pull,
}

/// Python says which fields a kind takes.
#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Write {
    kind: Kind,
    repo: String,
    branch: Option<String>,
    base: Option<String>,
    number: Option<u64>,
    title: Option<String>,
    body: Option<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Args {
    kind: Kind,
    repo: String,
    branch: Option<String>,
    base: Option<String>,
    number: Option<u64>,
    title: Option<String>,
    body: Option<String>,
    reason: String,
}

#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Request {
    workspace: PathBuf,
    write: Write,
    reason: String,
}

#[derive(Debug, Deserialize)]
#[serde(tag = "result", rename_all = "snake_case")]
enum Reply {
    Card {
        /// The write with all that pins it. Only Python reads it.
        exact: serde_json::Value,
        title: String,
        text: String,
    },
    Applied { text: String },
    /// Nothing was written.
    Refused { code: String, cause: String },
    /// It began, and how it ended is not known.
    Unknown { cause: String },
}

/// What the person's answer is bound to. The effect's digest covers every field.
#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Body {
    workspace: PathBuf,
    exact: serde_json::Value,
    title: String,
    text: String,
    /// The agent's own words. The card shows them apart and says whose they are.
    reason: String,
}

#[derive(Serialize)]
#[serde(tag = "op", rename_all = "snake_case")]
enum Ask<'a> {
    Prepare { workspace: &'a PathBuf, write: &'a Write },
    Apply { workspace: &'a PathBuf, exact: &'a serde_json::Value },
    Look { workspace: &'a PathBuf, exact: &'a serde_json::Value },
}

#[derive(Serialize)]
struct Told<'a> {
    text: &'a str,
}

fn refusal(code: &str, cause: &str) -> EffectRefusal {
    EffectRefusal { code: code.to_owned(), stage: TOOL.to_owned(), cause: bounded_cause(cause) }
}

fn refuse(code: &str, cause: &str) -> ToolDispatch {
    refused_with(ToolRefusalCode::OutsideWriteRefused, refusal(code, cause))
}

pub(crate) fn definition() -> Result<FunctionTool> {
    Ok(FunctionTool {
        kind: "function",
        name: TOOL,
        description: DESCRIPTION,
        parameters: serde_json::from_str(SCHEMA_JSON).context("outside_write_schema")?,
        strict: true,
    })
}

/// Record what Core asks for. Nothing is worked out in the journal's transaction.
pub(crate) fn dispatch(tx: &Transaction<'_>, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<ToolDispatch> {
    if step.actor != CORE {
        return Ok(refused(ToolRefusalCode::UnknownTool));
    }
    let Ok(Args { kind, repo, branch, base, number, title, body, reason }) = serde_json::from_str(call.arguments) else {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    };
    let workspace: String = tx.query_row("SELECT target FROM binding WHERE id=1", [], |row| row.get(0))?;
    let write = Write { kind, repo, branch, base, number, title, body };
    let request = serde_json::to_string(&Request { workspace: workspace.into(), write, reason })?;
    tx.execute(
        "INSERT INTO outside_requests VALUES(?,?,?,?,?,?) ON CONFLICT DO NOTHING",
        params![step.run, step.turn, step.step, call.call_id, request, step.cause],
    )?;
    Ok(ToolDispatch::AwaitingHost { digest: format!("{:x}", Sha256::digest(request.as_bytes())) })
}

/// The calls of KEY that wait for [`run_step`], in call order.
pub(crate) fn waiting(tx: &Transaction<'_>, key: &StepKey<'_>) -> Result<Vec<String>> {
    Ok(tx
        .prepare_cached(
            "SELECT r.call_id FROM outside_requests r JOIN turn_step_calls c USING(run,turn,step,call_id)
             WHERE r.run=?1 AND r.turn=?2 AND r.step=?3 AND c.state=?4 ORDER BY c.ordinal",
        )?
        .query_map(params![key.run, key.turn, key.step, CallState::Pending.as_str()], |row| row.get(0))?
        .collect::<rusqlite::Result<_>>()?)
}

/// Work out the card of every waiting write of the step, off the journal. This writes nothing outside,
/// so a call that a restart cut off is asked again.
pub(crate) async fn run_step<J: StepJournal>(journal: &J, run: &str, turn: &str, step: u32) -> Result<()> {
    let (owned_run, owned_turn) = (run.to_owned(), turn.to_owned());
    let requests = journal
        .transact(move |db| {
            let tx = db.transaction()?;
            let key = StepKey { run: &owned_run, turn: &owned_turn, step };
            let mut found = Vec::new();
            for call in waiting(&tx, &key)? {
                let (request, cause): (String, i64) = tx.query_row(
                    "SELECT request,cause FROM outside_requests WHERE run=? AND turn=? AND step=? AND call_id=?",
                    params![key.run, key.turn, key.step, call],
                    |row| Ok((row.get(0)?, row.get(1)?)),
                )?;
                found.push((call, serde_json::from_str::<Request>(&request).context("outside_request")?, cause));
            }
            Ok(found)
        })
        .await?;
    for (call, request, cause) in requests {
        let asked = request.clone();
        let reply = tokio::task::spawn_blocking(move || {
            ask(&Ask::Prepare { workspace: &asked.workspace, write: &asked.write }, WRITE_WITHIN)
        })
        .await
        .context("outside_write_task")?;
        let (run, turn) = (run.to_owned(), turn.to_owned());
        journal
            .transact(move |db| {
                let tx = db.transaction()?;
                let key = StepKey { run: &run, turn: &turn, step };
                match answered(&tx, &key, &call, cause, request, reply)? {
                    ToolDispatch::AwaitingApproval { effect_id, .. } => {
                        record_awaiting_approval(&tx, &key, &call, &effect_id)?;
                    }
                    settled => {
                        let output = settled.settled_output().context("outside_write_unsettled")?;
                        record_call_settled(&tx, &key, &call, &output)?;
                    }
                }
                tx.commit()?;
                Ok(())
            })
            .await?;
    }
    Ok(())
}

fn answered(
    tx: &Transaction<'_>, key: &StepKey<'_>, call: &str, cause: i64, request: Request, reply: Result<Reply, Unanswered>,
) -> Result<ToolDispatch> {
    let (exact, title, text) = match reply {
        Ok(Reply::Card { exact, title, text }) => (exact, title, text),
        Ok(Reply::Refused { code, cause }) => return Ok(refuse(&code, &cause)),
        Ok(Reply::Applied { .. } | Reply::Unknown { .. }) => return Ok(refuse("outside_write_failed", "No card was made")),
        Err(unanswered) => return Ok(refuse("outside_write_failed", &unanswered.cause)),
    };
    if declined_since_written(tx, key.run, &Action::OutsideWrite)? {
        return Ok(refuse("outside_write_declined", "The user said no. Go on without it until the user asks"));
    }
    let id = effect_id(&key.identity(tx)?, key.step, call);
    let effect = format!("outside-write-{}", &id[..32]);
    let body = Body { workspace: request.workspace, exact, title, text, reason: request.reason };
    let receipt = crate::effect_delivery::propose(
        tx,
        key.run,
        ProposalInput {
            cause,
            origin: ProposalOrigin::Turn { id: key.turn, actor: CORE },
            action: Action::OutsideWrite,
            before: None,
            name: format!("{effect}.json"),
            effect,
            content: serde_json::to_string_pretty(&body)?,
        },
    );
    match receipt {
        Ok(receipt) => Ok(ToolDispatch::AwaitingApproval { effect_id: receipt.effect, digest: receipt.digest }),
        Err(error) => match crate::tool_registry::effect_domain_code(&error) {
            Some(code) => Ok(refused(code)),
            None => Err(error),
        },
    }
}

fn ask(asked: &Ask<'_>, within: Duration) -> Result<Reply, Unanswered> {
    crate::python_ask::ask(MODULE, asked, within)
}

/// Make the write that the person allowed.
pub(crate) fn deliver(body: &str) -> Result<Box<RawValue>, ApplyFailure> {
    let body = read(body)?;
    settled(ask(&Ask::Apply { workspace: &body.workspace, exact: &body.exact }, WRITE_WITHIN))
}

/// How a write that was cut off ended. It is not sent again: one that never left settles refused, and Core can ask anew.
pub(crate) fn look(body: &str) -> Result<Box<RawValue>, ApplyFailure> {
    let body = read(body)?;
    settled(ask(&Ask::Look { workspace: &body.workspace, exact: &body.exact }, LOOK_WITHIN))
}

fn read(body: &str) -> Result<Body, ApplyFailure> {
    serde_json::from_str(body).context("outside_write_body").map_err(ApplyFailure::Refused)
}

/// Only an answer that says so settles the write. Everything else stays in doubt.
fn settled(reply: Result<Reply, Unanswered>) -> Result<Box<RawValue>, ApplyFailure> {
    let cause = match reply {
        Ok(Reply::Applied { text }) => {
            return to_raw_value(&Told { text: &text }).map_err(|error| ApplyFailure::InDoubt(error.into()));
        }
        Ok(Reply::Refused { code, cause }) => return Err(refused_delivery(refusal(&code, &cause))),
        Ok(Reply::Unknown { cause }) => cause,
        Ok(Reply::Card { .. }) => "another answer than asked for".to_owned(),
        Err(unanswered) => unanswered.cause,
    };
    Err(ApplyFailure::InDoubt(anyhow::anyhow!("outside_write_unanswered: {cause}")))
}

#[cfg(test)]
#[path = "outside_write_tests.rs"]
mod tests;
