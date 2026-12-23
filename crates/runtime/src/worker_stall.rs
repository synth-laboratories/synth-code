//! A worker that stopped making progress (SUB-241): the running turn of a subagent, a side agent
//! or a swarm member that has written no fact and produced no output for `WORKER_STALL_SECONDS`.
//!
//! This process times output with its monotonic clock and the journal times facts with the wall
//! clock. The shorter silence counts, so a computer that slept does not stall its workers. A call
//! that is still open is not silence: the tool's own limit and custody end it.
//!
//! `agent.stalled` is journaled once per silence and `agent.resumed` once when it ends. The end of
//! the turn needs no `agent.resumed`: `turn.finished` closes it.

use std::{borrow::Cow, collections::BTreeSet, sync::Arc, time::Duration};

use anyhow::{Context, Result};
use engine_core::limits::{WORKER_STALL_CHECK_SECONDS, WORKER_STALL_SECONDS};
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use serde_json::value::RawValue;

use crate::{
    Journal,
    fault::FaultCode,
    journal::append_explicit,
    run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId},
    set_aside::{self, Row, RowKind},
    step_loop::StepJournal,
    turn_actor::JobPhase,
    turn_live::{LiveRetries, Quiet},
    turn_steps::{CallState, StepState},
    wakes::ticker::Observe,
};

pub(crate) const STALLED: &str = "agent.stalled";
pub(crate) const RESUMED: &str = "agent.resumed";
const CORE: &str = "core";
const LIMIT: Duration = Duration::from_secs(WORKER_STALL_SECONDS);

/// The last thing the worker did.
#[derive(Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
enum LastSign {
    Fact { fact: String, seq: i64 },
    /// Text or tool output, which is streamed and not journaled.
    Output,
}

/// Why the worker is silent, as far as the runtime knows.
#[derive(Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
enum Reason {
    /// The provider refused the step and the adapter is still trying.
    ProviderRetry {
        code: FaultCode,
        label: Cow<'static, str>,
        #[serde(skip_serializing_if = "Option::is_none")]
        status: Option<u16>,
    },
    /// The step was sent and the model has not answered.
    ModelSilent { step: i64 },
    Unknown,
}

#[derive(Serialize)]
struct Stalled<'a> {
    role: &'a str,
    last_sign: LastSign,
    silent_ms: u64,
    reason: Reason,
}

#[derive(Serialize)]
struct Resumed<'a> {
    role: &'a str,
    stalled_seq: i64,
}

/// What a client that did not see the `agent.stalled` event needs to draw it.
#[derive(Debug, PartialEq, Eq, Serialize)]
pub(crate) struct OpenStall {
    stalled_seq: i64,
    /// When the stall was recorded. The silence began `silent_ms` before it.
    at: Option<String>,
    silent_ms: u64,
    last_sign: LastSign,
    reason: Reason,
}

/// The recorded part of `Stalled` that a view shows.
#[derive(Deserialize)]
struct Recorded {
    silent_ms: u64,
    last_sign: LastSign,
    reason: Box<RawValue>,
}

/// One worker the runtime last reported as stalled, or that has been quiet long enough to look at.
struct Suspect {
    run: String,
    turn: String,
    /// `None`: the turn left this process's live output, because it ended or waits for the owner.
    quiet: Option<Quiet>,
}

type TurnKey = (String, String);

/// Look at the running workers for as long as the runtime lives.
pub(crate) async fn watch(journal: Journal, live: LiveRetries, observer: Arc<dyn Observe>) {
    let mut told = BTreeSet::new();
    loop {
        tokio::time::sleep(Duration::from_secs(WORKER_STALL_CHECK_SECONDS)).await;
        if let Err(error) = pass(&journal, &live, observer.observed_ms(), &mut told).await {
            // Nothing was written, so the next pass decides the same workers again.
            eprintln!("worker_stall_check_failed {error:#}");
        }
    }
}

async fn pass(
    journal: &impl StepJournal,
    live: &LiveRetries,
    observed_ms: i64,
    told: &mut BTreeSet<TurnKey>,
) -> Result<()> {
    let suspects = suspects(live.quiet()?, told);
    if suspects.is_empty() {
        return Ok(());
    }
    *told = journal
        .transact(move |db| {
            let tx = db.transaction()?;
            let open = check_each(&tx, &suspects, observed_ms)?;
            tx.commit()?;
            Ok(open)
        })
        .await?;
    Ok(())
}

/// The suspects that are stalled now. One that cannot be judged is set aside alone.
fn check_each(tx: &Transaction<'_>, suspects: &[Suspect], observed_ms: i64) -> Result<BTreeSet<TurnKey>> {
    let mut open = BTreeSet::new();
    for suspect in suspects {
        let row = Row::new(RowKind::StalledWorker, &suspect.run, &suspect.turn);
        if set_aside::guard(tx, row, observed_ms, || check(tx, suspect, observed_ms))? == Some(true) {
            open.insert((suspect.run.clone(), suspect.turn.clone()));
        }
    }
    Ok(open)
}

fn suspects(quiet: Vec<Quiet>, told: &BTreeSet<TurnKey>) -> Vec<Suspect> {
    let mut left = told.clone();
    let mut suspects: Vec<Suspect> = quiet
        .into_iter()
        .filter(|row| left.remove(&(row.run.clone(), row.turn.clone())) || row.silent >= LIMIT)
        .map(|row| Suspect { run: row.run.clone(), turn: row.turn.clone(), quiet: Some(row) })
        .collect();
    suspects.extend(left.into_iter().map(|(run, turn)| Suspect { run, turn, quiet: None }));
    suspects
}

/// Record what changed for one worker. Returns whether it is stalled now.
fn check(tx: &Transaction<'_>, suspect: &Suspect, observed_ms: i64) -> Result<bool> {
    let (run, turn) = (suspect.run.as_str(), suspect.turn.as_str());
    let job: Option<(String, String, i64)> = tx
        .query_row(
            "SELECT t.role,j.phase,j.seq FROM jobs j JOIN turns t USING(run,id) WHERE j.run=?1 AND j.id=?2",
            params![run, turn],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
        )
        .optional()?;
    let Some((role, phase, reservation)) = job else { return Ok(false) };
    if role == CORE {
        return Ok(false);
    }
    let silence = match (JobPhase::from_storage(&phase)?, &suspect.quiet) {
        (JobPhase::Running, Some(quiet)) if !call_open(tx, run, turn)? => {
            Some(silence(tx, run, turn, quiet, observed_ms)?).filter(|(_, silent)| *silent >= LIMIT)
        }
        // A parked turn waits for the owner, who already has its card.
        (JobPhase::Running | JobPhase::AwaitingApproval, _) => None,
        (JobPhase::Stopping | JobPhase::Complete | JobPhase::Cancelled | JobPhase::Refused | JobPhase::Unknown, _) => {
            return Ok(false);
        }
    };
    let metadata = || FactMetadata {
        actor: ActorRef::Engine,
        cause: CauseRef::Turn(turn),
        subject: SubjectId::Turn(turn),
        turn: Some(turn),
        kind_version: 1,
    };
    match (open_stall(tx, run, turn)?, silence) {
        (None, Some((last_sign, silent))) => {
            let retry = suspect.quiet.as_ref().and_then(|quiet| quiet.retry.as_ref());
            let reason = match retry {
                Some(retry) => Reason::ProviderRetry { code: retry.code, label: Cow::Borrowed(retry.code.label()), status: retry.status },
                None => match unanswered_step(tx, run, turn)? {
                    Some(step) => Reason::ModelSilent { step },
                    None => Reason::Unknown,
                },
            };
            let silent_ms = u64::try_from(silent.as_millis())?;
            append_explicit(
                tx, run, STALLED, reservation,
                Stalled { role: &role, last_sign, silent_ms, reason },
                metadata(),
            )?;
            Ok(true)
        }
        (Some(stalled_seq), None) => {
            append_explicit(tx, run, RESUMED, reservation, Resumed { role: &role, stalled_seq }, metadata())?;
            Ok(false)
        }
        (Some(_), Some(_)) => Ok(true),
        (None, None) => Ok(false),
    }
}

/// The worker's last sign of life and the time since.
fn silence(tx: &Connection, run: &str, turn: &str, quiet: &Quiet, observed_ms: i64) -> Result<(LastSign, Duration)> {
    // What the owner did to the turn (a steer, a stop) is no sign of the worker.
    let (seq, fact, at_ms): (i64, String, i64) = tx.query_row(
        "SELECT f.seq,e.kind,CAST((julianday(t.at)-2440587.5)*86400000 AS INTEGER)
         FROM fact_metadata f JOIN events e USING(run,seq) JOIN event_time t USING(run,seq)
         WHERE f.run=?1 AND f.turn=?2 AND e.kind NOT IN (?3,?4) AND json_extract(f.actor,'$.kind')<>'owner'
         ORDER BY f.seq DESC LIMIT 1",
        params![run, turn, STALLED, RESUMED],
        |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
    )?;
    let since_fact = Duration::from_millis(u64::try_from(observed_ms.saturating_sub(at_ms)).unwrap_or(0));
    Ok(if quiet.output && quiet.silent < since_fact {
        (LastSign::Output, quiet.silent)
    } else {
        (LastSign::Fact { fact, seq }, since_fact.min(quiet.silent))
    })
}

fn call_open(tx: &Connection, run: &str, turn: &str) -> Result<bool> {
    Ok(tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM turn_step_calls WHERE run=?1 AND turn=?2 AND state<>?3)
             OR EXISTS(SELECT 1 FROM history_lifetimes l JOIN fact_metadata f ON f.run=l.run AND f.seq=l.opened
                       WHERE l.run=?1 AND l.category='tool' AND l.closed IS NULL AND f.turn=?2)",
        params![run, turn, CallState::Settled.as_str()],
        |row| row.get(0),
    )?)
}

fn unanswered_step(tx: &Connection, run: &str, turn: &str) -> Result<Option<i64>> {
    Ok(tx
        .query_row(
            "SELECT step FROM turn_steps WHERE run=?1 AND turn=?2 AND state=?3 ORDER BY step DESC LIMIT 1",
            params![run, turn, StepState::Requested.as_str()],
            |row| row.get(0),
        )
        .optional()?)
}

/// The turn's `agent.stalled` that no `agent.resumed` followed.
fn open_stall(tx: &Connection, run: &str, turn: &str) -> Result<Option<i64>> {
    let last: Option<(String, i64)> = tx
        .query_row(
            "SELECT e.kind,e.seq FROM events e JOIN fact_metadata f USING(run,seq)
             WHERE f.run=?1 AND f.turn=?2 AND e.kind IN (?3,?4) ORDER BY e.seq DESC LIMIT 1",
            params![run, turn, STALLED, RESUMED],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?;
    Ok(last.and_then(|(kind, seq)| (kind == STALLED).then_some(seq)))
}

/// The stall of a running turn at `cursor`, for the state view.
///
/// Unlike `open_stall` it needs no `agent.resumed`: any later sign of the worker ends the stall. That
/// event follows up to one check later, and never when the runtime restarted in between.
pub(crate) fn shown_stall(db: &Connection, run: &str, turn: &str, cursor: u64) -> Result<Option<OpenStall>> {
    let newest: Option<(i64, Option<String>, Option<String>)> = db
        .prepare_cached(SHOWN_STALL)?
        .query_row(params![run, turn, cursor, STALLED], |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)))
        .optional()?;
    let Some((stalled_seq, at, Some(payload))) = newest else { return Ok(None) };
    let Recorded { silent_ms, last_sign, reason } =
        serde_json::from_str(&payload).with_context(|| format!("invalid_agent_stalled seq={stalled_seq}"))?;
    // A later version may know more reasons. That the worker is silent holds without one.
    let reason = serde_json::from_str(reason.get()).unwrap_or(Reason::Unknown);
    Ok(Some(OpenStall { stalled_seq, at, silent_ms, last_sign, reason }))
}

/// The turn's newest fact that the owner did not write, with its payload if it is `agent.stalled`.
/// The (run, turn, seq) index gives it first, so neither the journal nor the turn is scanned.
const SHOWN_STALL: &str = "
    SELECT f.seq,clock.at,CASE e.kind WHEN ?4 THEN e.payload END
    FROM fact_metadata f JOIN events e ON e.run=f.run AND e.seq=f.seq
    LEFT JOIN event_time clock ON clock.run=f.run AND clock.seq=f.seq
    WHERE f.run=?1 AND f.turn=?2 AND f.seq<=?3 AND json_extract(f.actor,'$.kind')<>'owner'
    ORDER BY f.seq DESC LIMIT 1";

#[cfg(test)]
#[path = "worker_stall_tests.rs"]
mod tests;
