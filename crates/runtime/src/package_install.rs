//! The `install` form of `command_run` (SUB-1545): packages are checked with their registry before there is a card.
//!
//! Actor: Core or a subagent. Operation: an install with pip, uv or npm. Resource: the project's packages.
//! Authority: the person, for whatever `asks` of the card names; no standing approval and no mode answers it
//! ([`crate::effect_delivery`]). `python/synth_code/package_install.py` asks the registry off the journal and
//! writes the command; this module puts it on an ordinary `command_run` card or settles the call with a refusal.
use std::path::PathBuf;

use anyhow::{Context, Result};
use rusqlite::{Connection, Transaction, params};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

use crate::command_run::{Command, CommandCard, Network};
use crate::effect_delivery::ProposalOrigin;
use crate::effect_refusal::{EffectRefusal, bounded_cause};
use crate::files::Action;
use crate::install_command::Installs;
use crate::journal::ProposalInput;
use crate::mcp_bridge::host::HOST_TIMEOUT;
use crate::python_ask::Unanswered;
use crate::step_loop::StepJournal;
use crate::tool_registry::{StepContext, ToolCall, ToolDispatch, ToolRefusalCode, effect_id, refused_with};
use crate::turn_steps::{CallState, StepKey, record_awaiting_approval, record_call_settled};

const MODULE: &str = "synth_code.package_install";
const STAGE: &str = "package_install";

/// The installs that wait for their check, until the host phase settles the call or puts it on a card.
pub(crate) const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS install_requests(
    run TEXT NOT NULL,
    turn TEXT NOT NULL,
    step INTEGER NOT NULL,
    call_id TEXT NOT NULL,
    actor TEXT NOT NULL,
    request TEXT NOT NULL,
    cause INTEGER NOT NULL,
    PRIMARY KEY(run,turn,step,call_id)
);";

#[derive(Clone, Copy, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
enum Manager {
    Pip,
    Uv,
    Npm,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Install {
    manager: Manager,
    packages: Vec<String>,
    #[serde(default)]
    scripts: bool,
}

#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Request {
    workspace: PathBuf,
    cwd: String,
    manager: Manager,
    packages: Vec<String>,
    scripts: bool,
    timeout_seconds: u64,
}

#[derive(Deserialize)]
#[serde(tag = "result", rename_all = "snake_case")]
enum Reply {
    Card { argv: Vec<String>, writes: Vec<String>, install: serde_json::Value },
    Refused { code: String, stage: String, cause: String },
}

fn refuse(code: &str, cause: &str) -> ToolDispatch {
    refused_with(
        ToolRefusalCode::ToolArgumentsInvalid,
        EffectRefusal { code: code.to_owned(), stage: STAGE.to_owned(), cause: bounded_cause(cause) },
    )
}

/// Whether a stored card asks what only the person can answer about its packages.
pub(crate) fn asks_person(install: Option<&serde_json::Value>) -> bool {
    install.is_some_and(|install| install["asks"].as_array().is_none_or(|asks| !asks.is_empty()))
}

/// What a plain command with network is told, or marked with, when it installs packages.
pub(crate) fn plain(card: &mut CommandCard) -> Option<ToolDispatch> {
    if card.network == Network::Off {
        return None;
    }
    let found = match &card.command {
        Command::Argv { argv } => crate::install_command::in_argv(argv),
        Command::Shell { command } => crate::install_command::in_shell(command),
    }?;
    match found {
        Installs::Covered(manager) => Some(refuse(
            "install_use_checked_form",
            &format!(
                "This installs packages. Set argv and command to null and use install: {{\"manager\":\"{manager}\",\"packages\":[\"name\"]}}. \
                 Synth Code then checks the names first. An empty list installs the lock file."
            ),
        )),
        Installs::Unchecked(tool) => {
            card.unchecked_install = Some(tool.to_owned());
            None
        }
    }
}

/// Record the install that a call asks for. Nothing asks the registry in the journal's transaction.
pub(crate) fn dispatch(
    tx: &Transaction<'_>, step: &StepContext<'_>, call: &ToolCall<'_>, install: Install, cwd: String, timeout_seconds: u64,
) -> Result<ToolDispatch> {
    if step.actor == "core" && crate::wakes::core_manager::limits_reach(tx, step.run, step.turn)? {
        return Ok(refuse("install_out_of_reach", "This turn began without the person, so it installs nothing"));
    }
    let Some(workspace) = crate::monitors::store::bound_workspace(tx)? else {
        return Ok(refuse("install_no_project", "There is no project to install into"));
    };
    let request = Request { workspace, cwd, manager: install.manager, packages: install.packages, scripts: install.scripts, timeout_seconds };
    let request = serde_json::to_string(&request)?;
    tx.execute(
        "INSERT INTO install_requests VALUES(?,?,?,?,?,?,?) ON CONFLICT DO NOTHING",
        params![step.run, step.turn, step.step, call.call_id, step.actor, request, step.cause],
    )?;
    Ok(ToolDispatch::AwaitingHost { digest: format!("{:x}", Sha256::digest(request.as_bytes())) })
}

/// The calls of KEY that wait for [`run_step`], in call order.
pub(crate) fn waiting(db: &Connection, key: &StepKey<'_>) -> Result<Vec<String>> {
    Ok(db
        .prepare_cached(
            "SELECT r.call_id FROM install_requests r JOIN turn_step_calls c USING(run,turn,step,call_id)
             WHERE r.run=?1 AND r.turn=?2 AND r.step=?3 AND c.state=?4 ORDER BY c.ordinal",
        )?
        .query_map(params![key.run, key.turn, key.step, CallState::Pending.as_str()], |row| row.get(0))?
        .collect::<rusqlite::Result<_>>()?)
}

/// A recorded install with its call, who asked and the fact that caused it.
struct Waiting {
    call: String,
    actor: String,
    request: Request,
    cause: i64,
}

/// Check each waiting install, then settle or card it. A check changes nothing, so a restart asks again.
pub(crate) async fn run_step<J: StepJournal>(journal: &J, run: &str, turn: &str, step: u32) -> Result<()> {
    let (owned_run, owned_turn) = (run.to_owned(), turn.to_owned());
    let found = journal
        .transact(move |db| {
            let key = StepKey { run: &owned_run, turn: &owned_turn, step };
            waiting(db, &key)?
                .into_iter()
                .map(|call| {
                    let (actor, request, cause): (String, String, i64) = db.query_row(
                        "SELECT actor,request,cause FROM install_requests WHERE run=? AND turn=? AND step=? AND call_id=?",
                        params![key.run, key.turn, key.step, call],
                        |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
                    )?;
                    let request = serde_json::from_str(&request).context("install_request")?;
                    Ok(Waiting { call, actor, request, cause })
                })
                .collect::<Result<Vec<_>>>()
        })
        .await?;
    for waiting in found {
        let request = waiting.request.clone();
        let reply = tokio::task::spawn_blocking(move || crate::python_ask::ask::<Reply>(MODULE, &request, HOST_TIMEOUT)).await.context("install_check_task")?;
        let (run, turn) = (run.to_owned(), turn.to_owned());
        journal
            .transact(move |db| {
                let tx = db.transaction()?;
                let key = StepKey { run: &run, turn: &turn, step };
                match answered(&tx, &key, &waiting, reply)? {
                    ToolDispatch::AwaitingApproval { effect_id, .. } => record_awaiting_approval(&tx, &key, &waiting.call, &effect_id)?,
                    settled => {
                        let output = settled.settled_output().context("install_unsettled")?;
                        record_call_settled(&tx, &key, &waiting.call, &output)?;
                    }
                }
                tx.commit()?;
                Ok(())
            })
            .await?;
    }
    Ok(())
}

fn answered(tx: &Transaction<'_>, key: &StepKey<'_>, waiting: &Waiting, reply: Result<Reply, Unanswered>) -> Result<ToolDispatch> {
    let (argv, writes, install) = match reply {
        Ok(Reply::Card { argv, writes, install }) => (argv, writes, install),
        Ok(Reply::Refused { code, stage, cause }) => {
            return Ok(refused_with(ToolRefusalCode::ToolArgumentsInvalid, EffectRefusal { code, stage, cause: bounded_cause(&cause) }));
        }
        Err(unanswered) => {
            return Ok(refuse("install_check_failed", &format!("The check did not end, so nothing was installed: {}", unanswered.cause)));
        }
    };
    let request = &waiting.request;
    let card = CommandCard::of_install(argv, request.cwd.clone(), request.timeout_seconds, writes, install);
    if let Err(refusal) = crate::command_run::contained_writes(Some(&request.workspace), &card.writes) {
        return Ok(refused_with(ToolRefusalCode::ToolArgumentsInvalid, refusal));
    }
    if let Some(refusal) = crate::command_run::off_limits(Some(&request.workspace), &card) {
        return Ok(refused_with(ToolRefusalCode::Domain(crate::domain_refusal::DomainRefusalCode::OffLimits), refusal));
    }
    let id = effect_id(&key.identity(tx)?, key.step, &waiting.call);
    let receipt = crate::effect_delivery::propose(
        tx,
        key.run,
        ProposalInput {
            cause: waiting.cause,
            origin: ProposalOrigin::Turn { id: key.turn, actor: &waiting.actor },
            action: Action::CommandRun,
            before: None,
            effect: format!("command-run-{}", &id[..32]),
            name: format!("command-run-{}.json", &id[..32]),
            content: card.body()?,
        },
    )?;
    Ok(ToolDispatch::AwaitingApproval { effect_id: receipt.effect, digest: receipt.digest })
}

#[cfg(test)]
#[path = "package_install_tests.rs"]
mod tests;
