//! While the person's window is open, a card that waits for the person does not hold its turn (SUB-1539).
//!
//! The call is answered with [`WAITS`]: the action has not run, and the agent goes on with other work. The card stays as it
//! is, bound to the same digest. The person's answer runs it or closes it on the usual path, and `step_wake` tells Core.
//! The agent does not read why the reviewer let it wait: that would teach it how to get past the reviewer.
//!
//! The journal alone says which calls went on: a settled call with this answer, whose action is still open. So a crash at
//! any step repeats nothing and loses nothing. Outside the window a card holds its turn as before.
use anyhow::{Context, Result};
use engine_core::lifecycle::EffectPhase;
use engine_core::limits::AUTO_APPROVE_WAITING_CARDS_MAX;
use rusqlite::{Connection, Transaction, params};
use serde::{Deserialize, Serialize};

use super::setting::{Place, Setting};
use crate::command_run::StoredCard;
use crate::files::Action;
use crate::step_wake::{StepVerdict, WAITS_STATUS, WakeTurn, settle_step_effect};
use crate::turn_steps::CallState;

/// An action whose turn went on without it.
#[derive(Debug, Serialize)]
#[cfg_attr(test, derive(Deserialize))]
pub(super) struct Open {
    #[serde(skip)]
    effect: String,
    #[serde(skip)]
    digest: String,
    /// The tool and the exact arguments of the call.
    #[serde(skip)]
    asked: (String, String),
    #[serde(flatten)]
    what: What,
}

#[derive(Debug, Serialize)]
#[cfg_attr(test, derive(Deserialize))]
#[serde(tag = "kind", rename_all = "snake_case")]
enum What {
    File { path: String },
    Command { command: String },
    Other { tool: String },
}

fn what(tool: &str, action: &str, name: String, body: &str) -> Result<What> {
    Ok(match serde_json::from_str(action).context("invalid_stored_action")? {
        Action::Create | Action::Replace => What::File { path: name },
        Action::CommandRun => What::Command { command: plain(StoredCard::read(body)?.command.get())? },
        _ => What::Other { tool: tool.to_owned() },
    })
}

/// `command_run::Command`, as a card keeps it.
#[derive(Deserialize)]
struct Words {
    argv: Option<Vec<String>>,
    command: Option<String>,
}

/// The words of a command, the same with and without a shell around them.
fn plain(command: &str) -> Result<String> {
    let Words { argv, command } = serde_json::from_str(command).context("command_run card body")?;
    let text = match command {
        Some(command) => command,
        None => match argv.unwrap_or_default().as_slice() {
            [shell, flag, text] if ["sh", "bash", "zsh"].contains(&shell.rsplit('/').next().unwrap_or(shell)) && flag.ends_with('c') => text.clone(),
            words => words.join(" "),
        },
    };
    Ok(text.split_whitespace().collect::<Vec<_>>().join(" "))
}

/// The actions of RUN that wait for the person while their turns went on, oldest first.
pub(super) fn open(db: &Connection, run: &str) -> Result<Vec<Open>> {
    let rows = db
        .prepare_cached(
            "SELECT e.id,e.digest,c.name,c.arguments,f.action,e.name,e.body FROM turn_step_calls c
             JOIN effects e ON e.run=c.run AND e.id=c.effect_id JOIN file_actions f ON f.run=e.run AND f.id=e.id
             WHERE c.run=?1 AND c.state=?2 AND json_extract(c.output,'$.status')=?3 AND e.phase IN (?4,?5) ORDER BY e.rowid",
        )?
        .query_map(
            params![run, CallState::Settled.as_str(), WAITS_STATUS, EffectPhase::Proposed.as_str(), EffectPhase::Approved.as_str()],
            |row| Ok([row.get::<_, String>(0)?, row.get(1)?, row.get(2)?, row.get(3)?, row.get(4)?, row.get(5)?, row.get(6)?]),
        )?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    rows.into_iter()
        .map(|[effect, digest, tool, arguments, action, name, body]| {
            Ok(Open { what: what(&tool, &action, name, &body)?, effect, digest, asked: (tool, arguments) })
        })
        .collect()
}

/// What waits in RUN while the window is open, for a turn that is about to run a call. Empty otherwise.
pub(crate) struct Waiting(Vec<Open>);

impl Waiting {
    pub(crate) fn now(tx: &Transaction<'_>, run: &str) -> Result<Self> {
        let open = open(tx, run)?;
        // Most runs have none, and then nobody reads the person's settings.
        if open.is_empty() { Ok(Self(open)) } else { Self::at(tx, &Place::here()?, open) }
    }

    pub(super) fn at(db: &Connection, place: &Place, open: Vec<Open>) -> Result<Self> {
        let window = place.setting().and_then(|setting| setting.window);
        Ok(Self(if window.map(|window| window.open(db)).transpose()? == Some(true) { open } else { Vec::new() }))
    }

    pub(crate) const fn is_empty(&self) -> bool {
        self.0.is_empty()
    }

    /// The very call that already waits.
    pub(crate) fn has_call(&self, tool: &str, arguments: &str) -> bool {
        self.0.iter().any(|open| open.asked.0 == tool && open.asked.1 == arguments)
    }

    /// Whether the new card EFFECT asks for what already waits: the same digest, file or command, or a command that writes
    /// a file that waits.
    pub(crate) fn has(&self, db: &Connection, run: &str, effect: &str) -> Result<bool> {
        let (digest, action, name, body): (String, String, String, String) = db.query_row(
            "SELECT e.digest,f.action,e.name,e.body FROM effects e JOIN file_actions f USING(run,id) WHERE e.run=? AND e.id=?",
            [run, effect],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?)),
        )?;
        let asked = what("", &action, name, &body)?;
        let writes = if matches!(asked, What::Command { .. }) { StoredCard::read(&body)?.writes } else { Vec::new() };
        Ok(self.0.iter().any(|open| {
            open.digest == digest
                || match (&open.what, &asked) {
                    (What::File { path }, What::File { path: again }) => path == again,
                    (What::File { path }, What::Command { .. }) => writes.iter().any(|write| write.trim_start_matches("./") == path),
                    (What::Command { command }, What::Command { command: again }) => command == again,
                    _ => false,
                }
        }))
    }
}

/// Let the turns of cards that only the person will answer go on. A card that the reviewer has yet to look at holds its
/// turn until then. Past the limit a card holds its turn. Wake what this returns after the commit.
pub(super) fn go_on(db: &mut Connection, setting: &Setting) -> Result<Vec<WakeTurn>> {
    let tx = db.transaction()?;
    if setting.window.as_ref().map(|window| window.open(&tx)).transpose()? != Some(true) {
        return Ok(Vec::new());
    }
    // An action that the reviewer approved is run right after that, before this looks again. One that is still here was cut
    // off in between; only the person starts it.
    let held = tx
        .prepare_cached(
            "SELECT e.run,e.id,e.phase FROM turn_step_calls c JOIN effects e ON e.run=c.run AND e.id=c.effect_id
             JOIN effect_delivery d ON d.run=e.run AND d.id=e.id
             JOIN run_state rs ON rs.run=e.run
             WHERE c.state=?1 AND rs.phase=?5
               AND NOT EXISTS(SELECT 1 FROM endings en WHERE en.run=e.run)
               AND NOT EXISTS(SELECT 1 FROM jobs j WHERE j.run=e.run AND j.id=coalesce(d.turn,c.turn) AND j.phase NOT IN (?6,?7))
               AND (e.phase=?2 OR e.phase=?3 AND EXISTS(SELECT 1 FROM events v WHERE v.run=e.run
               AND v.kind='effect.approved' AND json_extract(v.payload,'$.effect')=e.id AND json_extract(v.payload,'$.actor')=?4))
             ORDER BY e.rowid",
        )?
        .query_map(
            params![
                CallState::AwaitingApproval.as_str(),
                EffectPhase::Proposed.as_str(),
                EffectPhase::Approved.as_str(),
                crate::effect_delivery::REVIEWER_ACTOR,
                engine_core::lifecycle::Run::Active.phase(),
                crate::turn_actor::JobPhase::Running.as_str(),
                crate::turn_actor::JobPhase::AwaitingApproval.as_str(),
            ],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
        )?
        .collect::<rusqlite::Result<Vec<(String, String, String)>>>()?;
    let mut wakes = Vec::new();
    for (run, effect, phase) in held {
        let review_comes = phase == EffectPhase::Proposed.as_str() && super::to_review(&tx, &run, &effect, setting)?.is_some();
        if review_comes || open(&tx, &run)?.len() >= AUTO_APPROVE_WAITING_CARDS_MAX {
            continue;
        }
        wakes.extend(settle_step_effect(&tx, &run, &effect, StepVerdict::WaitsForPerson)?);
    }
    tx.commit()?;
    Ok(wakes)
}

/// What waits in RUN beside EFFECT, for the reviewer.
pub(super) fn beside(db: &Connection, run: &str, effect: &str) -> Result<Vec<Open>> {
    Ok(open(db, run)?.into_iter().filter(|open| open.effect != effect).collect())
}
