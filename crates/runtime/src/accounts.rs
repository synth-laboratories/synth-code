//! No account, no agent turn: also for the turns that the runtime starts by itself.
//!
//! A client asks for a sign-in before it sends anything (`core_accounts.require_account`). An automation, a
//! side agent's wake, a monitor, a machine's step and an input that outlived a restart start inside the
//! runtime, and they all pass one place: the claim of `wakes::ticker::pass_with`. That claim asks here first.
//!
//! The runtime reads no sign-in file. The waiting step adapter answers, by the rule that the clients use.
//! A turn waits for its own account: it keeps its place, as it does while a provider is paused, and the pause
//! is that same journaled fact with the reason [`SIGN_IN_REQUIRED`], once per run and provider. The turns of
//! the other accounts go on, and none moves to another account. Without any account nothing is claimed.
//! The next answer that finds the account ends the pause, and the turn starts. Asking again writes nothing.
//! A side grant lets the work of side agents go on meanwhile ([`side_grant`]).
//! A pause also ends when nothing waits for its account any more. No answer changes nothing: the next look asks again.
mod side_grant;

use std::{collections::BTreeSet, ffi::OsString, path::PathBuf};

use anyhow::{Context, Result};
use engine_core::lifecycle::{Input, Job as JobLifecycle};
use rusqlite::{Connection, Transaction, params};
use serde::Deserialize;
use serde_json::json;

use crate::{
    domain_refusal::DomainRefusalCode,
    edition::{EDITION, Edition},
    journal::append_explicit,
    models::Provider,
    run_facts::{ActorRef, CauseRef, FactMetadata, PROVIDER_PAUSED, PROVIDER_RESUMED, SubjectId},
    step_loop::StepJournal,
};

pub(crate) use side_grant::{StartedBy, holds};

/// The reason of a pause that only a sign-in ends; the clients refuse with the same code.
pub(crate) const SIGN_IN_REQUIRED: &str = "core_sign_in_required";
const SIGNED_IN: &str = "signed_in";
/// The message was withdrawn, or its agent runs on another account now.
const NOTHING_WAITS: &str = "nothing_waits";
/// Only side work waits, and a side grant pays for it now.
const SIDE_GRANT: &str = "side_grant";

/// What the adapter says about the accounts of this person.
#[derive(Clone, Debug, Deserialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub(crate) struct Standing {
    /// Whether any account can run an agent.
    pub(crate) signed_in: bool,
    /// The providers whose own account is signed out.
    pub(crate) signed_out: BTreeSet<String>,
    /// Whether a side grant that holds now pays for side agents, and for them only ([`side_grant`]).
    pub(crate) side_grant: bool,
}

/// Who knows the accounts. The runtime asks its adapter; tests bring an answer.
pub(crate) trait Accounts: Send + Sync {
    /// `None` when a stand-in service needs no account.
    fn standing(&self) -> impl Future<Output = Result<Option<Standing>>> + Send;
}

/// The step adapter that waits for the next request.
pub(crate) struct AdapterAccounts {
    /// The adapters' custody directory.
    pub(crate) directory: PathBuf,
}

impl Accounts for AdapterAccounts {
    async fn standing(&self) -> Result<Option<Standing>> {
        // A stand-in adapter of the tests answers model steps only.
        if EDITION == Edition::Beta && std::env::var_os("SYNTH_CODE_FIXTURE").is_some_and(|value| value == "1") {
            return Ok(None);
        }
        let program: OsString = std::env::var_os("SYNTH_CODE_PROVIDER_PYTHON").context("provider_interpreter_required")?;
        crate::ready_adapter::standing(&program, &self.directory).await.map(Some)
    }
}

/// Whether the claim may go on.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum Gate {
    Open,
    /// Something waits for a sign-in; `claim` says whether other work may start.
    Held { claim: bool },
}

/// Ask for the accounts when a turn waits, and hold or free it.
pub(crate) async fn gate(journal: &impl StepJournal, accounts: &impl Accounts) -> Result<Gate> {
    let (asks, held) = journal.transact(|db| {
        let tx = db.transaction()?;
        release_unneeded(&tx)?;
        let asking = asking(&tx)?;
        tx.commit()?;
        Ok((!asking.is_empty(), asking.iter().any(|one| one.paused)))
    }).await?;
    if !asks {
        return Ok(Gate::Open);
    }
    match accounts.standing().await {
        Ok(None) => Ok(Gate::Open),
        Ok(Some(standing)) => journal.transact(move |db| settle(db, &standing)).await,
        Err(error) => {
            // The adapter that cannot say it cannot run a step either, and a step without an account is refused
            // there. The turn starts and shows that failure; holding it here would hide it. A turn that waits for
            // a sign-in already goes on waiting, and the next look asks again.
            eprintln!("account_standing_unavailable: {error:#}");
            Ok(if held { Gate::Held { claim: true } } else { Gate::Open })
        }
    }
}

/// Refuses a turn that a client starts directly while no account is signed in.
pub(crate) async fn require(run: &str, turn: &str, accounts: &impl Accounts) -> Result<()> {
    match accounts.standing().await {
        Ok(Some(Standing { signed_in: false, .. })) => Err(DomainRefusalCode::CoreSignInRequired
            .required(Some(run), "account_signed_in")
            .with_turn(turn)
            .into()),
        Ok(_) => Ok(()),
        Err(error) => {
            eprintln!("account_standing_unavailable: {error:#}");
            Ok(())
        }
    }
}

/// A turn that would start now if a worker and its provider were free, or a pause that waits for a sign-in.
struct Asking {
    run: String,
    provider: String,
    /// The fact that asks: the input's message, the machine's wake, or the pause itself.
    cause: i64,
    paused: bool,
    /// Work that a side grant could pay for.
    side: bool,
    /// Of a pause: it lets that work go on.
    excepts_side: bool,
}

fn asking(db: &Connection) -> Result<Vec<Asking>> {
    let mut found = paused(db)?;
    for one in waiting(db)?.into_iter().filter(|one| !one.behind_a_turn) {
        if !found.iter().any(|known| known.run == one.run && known.provider == one.provider && (known.paused || known.side == one.side)) {
            found.push(Asking {
                run: one.run, provider: one.provider, cause: one.cause, paused: false, side: one.side, excepts_side: false,
            });
        }
    }
    Ok(found)
}

/// What waits for one agent.
struct Waiting {
    run: String,
    provider: String,
    /// The oldest fact that waits.
    cause: i64,
    /// A turn of the agent runs, so nothing of it could start now.
    behind_a_turn: bool,
    /// A side grant could pay for it.
    side: bool,
}

fn waiting(db: &Connection) -> Result<Vec<Waiting>> {
    let roles: Vec<(String, String, i64, bool)> = db
        .prepare(&format!(
            "WITH waiting(run,role,cause) AS (
               SELECT run,target,message_seq FROM input_queue WHERE status=?1 AND steer_turn IS NULL
               UNION ALL SELECT run,role,cause FROM module_jobs WHERE state=?2)
             SELECT w.run,w.role,w.cause,
               EXISTS(SELECT 1 FROM jobs j JOIN turns t USING(run,id)
                      WHERE j.run=w.run AND t.role=w.role AND j.phase IN ({}))
             FROM waiting w WHERE NOT EXISTS(SELECT 1 FROM endings e WHERE e.run=w.run)
             ORDER BY w.cause",
            crate::turn_lifecycle::ACTIVE_JOB_PHASES_SQL
        ))?
        .query_map(params![Input::Queued.phase(), JobLifecycle::Ready.phase()], |row| {
            Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?))
        })?
        .collect::<rusqlite::Result<_>>()?;
    // A role without a provider, or a run whose profile cannot be read, starts no turn: the claim settles it.
    Ok(roles.into_iter().filter_map(|(run, role, cause, behind_a_turn)| {
        let provider = provider_of(db, &run, &role).ok()?;
        let side = side_grant::covers(db, &run, &role, &provider, StartedBy::Fact(cause)).ok()?;
        Some(Waiting { run, provider, cause, behind_a_turn, side })
    }).collect())
}

/// End the waits for an account that nothing waits for any more. Every other pause stays the owner's to end.
fn release_unneeded(tx: &Transaction<'_>) -> Result<()> {
    let paused = paused(tx)?;
    if paused.is_empty() {
        return Ok(());
    }
    let waiting = waiting(tx)?;
    for one in paused {
        if !waiting.iter().any(|needs| needs.run == one.run && needs.provider == one.provider) {
            resume(tx, &one, NOTHING_WAITS)?;
        }
    }
    Ok(())
}

/// The provider that a turn of `role` would run on now.
fn provider_of(db: &Connection, run: &str, role: &str) -> Result<String> {
    let (_, profile) = crate::profiles::load_active(db, run)?;
    // As in `roles::reserve`: the direct Advisor input queue still uses its legacy "side" address.
    let advisor = role == "side"
        && crate::profile_agents::store::active(db, run)?
            .is_some_and(|set| set.agents.iter().any(|agent| agent.name == "advisor" && agent.enabled));
    let (provider, _) = profile.assignment(db, run, if advisor { "advisor" } else { role })?;
    Ok(provider.to_owned())
}

fn paused(db: &Connection) -> Result<Vec<Asking>> {
    Ok(db
        .prepare(
            "SELECT p.run,p.provider,p.seq,coalesce(json_extract(e.payload,?2),0)=1 FROM provider_pauses p JOIN events e ON e.run=p.run AND e.seq=p.seq
             WHERE json_extract(e.payload,'$.reason')=?1 AND NOT EXISTS(SELECT 1 FROM endings n WHERE n.run=p.run)",
        )?
        .query_map(params![SIGN_IN_REQUIRED, format!("$.{}", side_grant::EXCEPTS)], |row| {
            Ok(Asking {
                run: row.get(0)?, provider: row.get(1)?, cause: row.get(2)?, paused: true, side: false, excepts_side: row.get(3)?,
            })
        })?
        .collect::<rusqlite::Result<_>>()?)
}

/// Whether a turn of `role` for `by` waits for a sign-in. A wake that does is left as it is: a blocked one would
/// need the owner's resume after the sign-in. An unreadable profile is an error, which the reservation reports.
pub(crate) fn waits(db: &Connection, run: &str, role: &str, by: StartedBy) -> Result<bool> {
    let paused = paused(db)?;
    if !paused.iter().any(|one| one.run == run) {
        return Ok(false);
    }
    let provider = provider_of(db, run, role)?;
    Ok(paused.iter().any(|one| one.run == run && one.provider == provider) && holds(db, run, role, &provider, by)?)
}

/// Pause what waits without its own account, and end the pauses whose account is there again.
pub(crate) fn settle(db: &mut Connection, standing: &Standing) -> Result<Gate> {
    let tx = db.transaction()?;
    release_unneeded(&tx)?;
    let mut held = false;
    let waiting = waiting(&tx)?;
    for one in asking(&tx)? {
        let out = !standing.signed_in || standing.signed_out.contains(&one.provider);
        let granted = standing.side_grant && one.provider == Provider::Inkling.id();
        match (out, one.paused) {
            (true, false) if granted && one.side => {}
            (true, false) => {
                pause(&tx, &one, granted)?;
                held = true;
            }
            (true, true) if granted && !waiting.iter().any(|needs| needs.run == one.run && needs.provider == one.provider && !needs.side) => {
                resume(&tx, &one, SIDE_GRANT)?;
            }
            (true, true) => {
                if one.excepts_side != granted {
                    say(&tx, &one, granted)?;
                }
                held = true;
            }
            (false, true) => resume(&tx, &one, SIGNED_IN)?,
            (false, false) => {}
        }
    }
    tx.commit()?;
    Ok(if held { Gate::Held { claim: standing.signed_in || standing.side_grant } } else { Gate::Open })
}

fn pause(tx: &Transaction<'_>, one: &Asking, granted: bool) -> Result<()> {
    // A pause for another reason, such as a used allowance, holds the turn already and stays the owner's to end.
    let holds: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM provider_pauses WHERE run=? AND provider=?)",
        params![one.run, one.provider],
        |row| row.get(0),
    )?;
    if holds {
        return Ok(());
    }
    say(tx, one, granted)
}

/// Write the pause, and whether side work goes on meanwhile. A change of that is a new fact in its place.
fn say(tx: &Transaction<'_>, one: &Asking, granted: bool) -> Result<()> {
    let mut payload = json!({"provider": one.provider, "reason": SIGN_IN_REQUIRED});
    if granted {
        payload[side_grant::EXCEPTS] = json!(true);
    }
    let seq = fact(tx, one, PROVIDER_PAUSED, SIGN_IN_REQUIRED, payload)?;
    tx.execute("INSERT OR REPLACE INTO provider_pauses VALUES(?,?,?)", params![one.run, one.provider, seq])?;
    Ok(())
}

fn resume(tx: &Transaction<'_>, one: &Asking, reason: &'static str) -> Result<()> {
    fact(tx, one, PROVIDER_RESUMED, reason, json!({"provider": one.provider, "reason": reason}))?;
    tx.execute("DELETE FROM provider_pauses WHERE run=? AND provider=?", params![one.run, one.provider])?;
    Ok(())
}

fn fact(tx: &Transaction<'_>, one: &Asking, kind: &str, reason: &'static str, payload: serde_json::Value) -> Result<i64> {
    append_explicit(
        tx,
        &one.run,
        kind,
        one.cause,
        payload,
        FactMetadata {
            actor: ActorRef::Engine,
            cause: CauseRef::System(reason),
            subject: SubjectId::Provider(&one.provider),
            turn: None,
            kind_version: 1,
        },
    )
}

#[cfg(test)]
impl Standing {
    pub(crate) fn everywhere() -> Self {
        Self { signed_in: true, signed_out: BTreeSet::new(), side_grant: false }
    }

    pub(crate) fn without(signed_in: bool, signed_out: &[&str]) -> Self {
        Self { signed_in, signed_out: signed_out.iter().map(|name| (*name).to_owned()).collect(), side_grant: false }
    }

    pub(crate) fn with_side_grant(self) -> Self {
        Self { side_grant: true, ..self }
    }
}

#[cfg(test)]
impl Accounts for Standing {
    async fn standing(&self) -> Result<Option<Standing>> {
        Ok(Some(self.clone()))
    }
}
