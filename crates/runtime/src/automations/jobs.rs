//! The commands an automation runs. Each is an ordinary `command_run` effect: the owner approved
//! its exact text on the automation's card, so it is proposed and approved here in one
//! transaction, and the effect authority launches it once and reconciles it after a crash.
use anyhow::{Context, Result};
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use serde_json::json;
use sha2::{Digest, Sha256};

use super::model::Job;
use super::store::{self, Automation};
use crate::effect_delivery::ProposalOrigin;
use crate::journal::{ProposalInput, append_explicit};
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use crate::set_aside::{self, Row, RowKind};

/// An automation's own command ended.
pub(crate) const SETTLED: &str = "automation.job.settled";
/// The step name of a command that is not a DAG step.
pub(crate) const ACTION_STEP: &str = "";
/// How long a launcher that claimed a command may take to leave its receipt before the outcome
/// is called unknown. A launcher outlives the runtime that started it by less than this.
const RECEIPT_GRACE_MS: i64 = 60_000;
/// How often one command is handed to a launcher that never claims it.
const LAUNCHES_MAX: i64 = 3;

#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum JobPhase {
    Running,
    Completed,
    Failed,
    Cancelled,
    /// It may have run, and nothing left can say how it ended. It is never run again.
    Unknown,
}

impl JobPhase {
    pub(crate) const fn as_str(self) -> &'static str {
        match self {
            Self::Running => "running",
            Self::Completed => "completed",
            Self::Failed => "failed",
            Self::Cancelled => "cancelled",
            Self::Unknown => "unknown",
        }
    }

    pub(crate) fn parse(raw: &str) -> Result<Self> {
        [Self::Running, Self::Completed, Self::Failed, Self::Cancelled, Self::Unknown]
            .into_iter()
            .find(|phase| phase.as_str() == raw)
            .with_context(|| format!("automation_job_phase_invalid: {raw}"))
    }
}

#[derive(Clone, Debug)]
pub(crate) struct Run {
    pub(crate) step: String,
    pub(crate) attempt: u32,
    pub(crate) effect: String,
    pub(crate) phase: JobPhase,
    pub(crate) reason: Option<String>,
}

/// An effect the driver must hand to the effect authority after this commit.
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub(crate) struct Launch {
    pub(crate) run: String,
    pub(crate) effect: String,
}

/// Start `job`, as attempt `attempt` of `step`, because of the change at `cause_key`.
pub(crate) fn start(
    tx: &Transaction<'_>, item: &Automation, step: &str, attempt: u32, job: &Job, cause_key: &str, cause: i64,
) -> Result<()> {
    let card = job.card().map_err(|refusal| anyhow::anyhow!("automation_command_invalid: {}", refusal.cause))?;
    let mut identity = Sha256::new();
    for part in [item.run.as_str(), item.id.as_str(), &item.revision.to_string(), step, &attempt.to_string(), cause_key] {
        identity.update(part.as_bytes());
        identity.update([0]);
    }
    let effect = format!("command-run-{}", &format!("{:x}", identity.finalize())[..32]);
    let receipt = crate::effect_delivery::propose(
        tx,
        &item.run,
        ProposalInput {
            cause,
            origin: ProposalOrigin::Automation,
            action: crate::files::Action::CommandRun,
            before: None,
            name: format!("{effect}.json"),
            effect,
            content: card.body()?,
        },
    )?;
    crate::effect_delivery::approve_automation_command(tx, &item.run, &receipt.effect)?;
    tx.execute(
        "INSERT INTO automation_jobs_v1(run,automation,revision,step,attempt,effect,phase,cause_key)
         VALUES(?1,?2,?3,?4,?5,?6,?7,?8)",
        params![item.run, item.id, item.revision, step, attempt, receipt.effect, JobPhase::Running.as_str(), cause_key],
    )?;
    Ok(())
}

/// The next attempt number for commands outside a DAG: one per change that started one.
pub(crate) fn next_attempt(db: &Connection, item: &Automation, step: &str) -> Result<u32> {
    Ok(db.query_row(
        "SELECT coalesce(max(attempt),0)+1 FROM automation_jobs_v1 WHERE run=?1 AND automation=?2 AND revision=?3 AND step=?4",
        params![item.run, item.id, item.revision, step],
        |row| row.get(0),
    )?)
}

/// This revision's commands, in the order they started.
pub(crate) fn of(db: &Connection, item: &Automation) -> Result<Vec<Run>> {
    of_revision(db, &item.run, &item.id, item.revision)
}

/// When the journal saw the end of the command that the change at `seq` started. None while it runs,
/// when nobody saw how it ended, for a change that started none, and where the journal has no such fact.
pub(crate) fn ended_ms(db: &Connection, item: &Automation, seq: i64) -> Result<Option<i64>> {
    // The fact always follows its change, so only what came after is read, and only up to the fact.
    Ok(db
        .query_row(
            "SELECT json_extract(e.payload,'$.observed_at')
             FROM automation_history_v1 h
             CROSS JOIN automation_jobs_v1 j ON j.run=h.run AND j.automation=h.automation AND j.revision=h.revision AND j.cause_key=h.cause_key
             CROSS JOIN events e ON e.run=h.run AND e.seq>h.seq AND e.kind=?4
             WHERE h.run=?1 AND h.automation=?2 AND h.seq=?3 AND j.phase NOT IN (?5,?6)
               AND json_extract(e.payload,'$.effect')=j.effect AND json_type(e.payload,'$.observed_at')='integer'
             LIMIT 1",
            params![item.run, item.id, seq, SETTLED, JobPhase::Running.as_str(), JobPhase::Unknown.as_str()],
            |row| row.get(0),
        )
        .optional()?)
}

fn of_revision(db: &Connection, run: &str, automation: &str, revision: u32) -> Result<Vec<Run>> {
    db.prepare(
        "SELECT step,attempt,effect,phase,reason FROM automation_jobs_v1
         WHERE run=?1 AND automation=?2 AND revision=?3 ORDER BY rowid",
    )?
    .query_map(params![run, automation, revision], |row| {
        Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get::<_, String>(3)?, row.get(4)?))
    })?
    .collect::<rusqlite::Result<Vec<_>>>()?
    .into_iter()
    .map(|(step, attempt, effect, phase, reason)| {
        Ok(Run { step, attempt, effect, phase: JobPhase::parse(&phase)?, reason })
    })
    .collect()
}

/// Whether an automation started `effect`, so its ticker follows it to an end.
pub(crate) fn follows(db: &Connection, run: &str, effect: &str) -> Result<bool> {
    Ok(db.query_row(
        "SELECT EXISTS(SELECT 1 FROM automation_jobs_v1 WHERE run=?1 AND effect=?2)",
        params![run, effect],
        |row| row.get(0),
    )?)
}

struct Open {
    run: String,
    automation: String,
    revision: u32,
    step: String,
    attempt: u32,
    effect: String,
    cause_key: String,
    held: bool,
    in_doubt_ms: Option<i64>,
}

/// Call off the commands of `item` the effect authority has not started. One already running is
/// left to end; its outcome is still recorded.
pub(crate) fn withdraw(tx: &Transaction<'_>, item: &Automation) -> Result<()> {
    withdraw_revision(tx, &item.run, &item.id, item.revision)
}

pub(crate) fn withdraw_revision(tx: &Transaction<'_>, run: &str, automation: &str, revision: u32) -> Result<()> {
    use engine_core::lifecycle::EffectPhase;
    for job in of_revision(tx, run, automation, revision)?.into_iter().filter(|job| job.phase == JobPhase::Running) {
        let phase: String =
            tx.query_row("SELECT phase FROM effects WHERE run=?1 AND id=?2", params![run, job.effect], |row| row.get(0))?;
        if phase == EffectPhase::Approved.as_str() || phase == EffectPhase::Claimed.as_str() {
            call_off(tx, run, &job.effect)?;
        }
    }
    Ok(())
}

/// Settle every command that ended, then name the ones still waiting to be launched.
/// `true` when any command is still open, so the driver looks again soon.
pub(crate) fn follow(tx: &Transaction<'_>, observed_ms: i64) -> Result<(Vec<Launch>, bool)> {
    let open = tx
        .prepare(
            "SELECT j.run,j.automation,j.revision,j.step,j.attempt,j.effect,j.cause_key,a.phase=?3,j.in_doubt_ms
             FROM automation_jobs_v1 j JOIN automations_v1 a ON a.run=j.run AND a.id=j.automation
             WHERE j.phase=?1 AND j.run IN (SELECT run FROM run_state WHERE phase=?2) ORDER BY j.rowid",
        )?
        .query_map(params![
            JobPhase::Running.as_str(), engine_core::lifecycle::Run::Active.phase(), store::Phase::Paused.as_str(),
        ], |row| {
            Ok(Open {
                run: row.get(0)?, automation: row.get(1)?, revision: row.get(2)?, step: row.get(3)?,
                attempt: row.get(4)?, effect: row.get(5)?, cause_key: row.get(6)?, held: row.get(7)?, in_doubt_ms: row.get(8)?,
            })
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let mut launches = Vec::new();
    let mut waiting = false;
    for job in open {
        let row = Row { kind: RowKind::AutomationCommand, run: &job.run, id: &job.effect, label: &job.automation };
        match set_aside::guard(tx, row, observed_ms, || follow_one(tx, &job, observed_ms))? {
            Some(Followed::Launch) => {
                waiting = true;
                launches.push(Launch { run: job.run, effect: job.effect });
            }
            Some(Followed::Working) => waiting = true,
            Some(Followed::Settled | Followed::Held) | None => {}
        }
    }
    Ok((launches, waiting))
}

/// What one open command needs after this pass.
enum Followed {
    /// The driver hands it to the effect authority, or looks its receipt up there.
    Launch,
    Working,
    Settled,
    /// Paused before it started: it starts when the owner resumes.
    Held,
}

fn follow_one(tx: &Transaction<'_>, job: &Open, observed_ms: i64) -> Result<Followed> {
    match standing(tx, &job.run, &job.effect)? {
        Standing::Ended { phase, reason } => settle(tx, job, phase, reason.as_deref(), observed_ms)?,
        Standing::Unlaunched | Standing::Launching if job.held => return Ok(Followed::Held),
        Standing::Unlaunched if launches_tried(tx, job)? >= LAUNCHES_MAX => {
            call_off(tx, &job.run, &job.effect)?;
            settle(tx, job, JobPhase::Failed, Some("command_not_started"), observed_ms)?;
        }
        Standing::Unlaunched | Standing::Launching => {
            in_doubt_since(tx, job, None)?;
            return Ok(Followed::Launch);
        }
        Standing::InDoubt => {
            let since = job.in_doubt_ms.unwrap_or(observed_ms);
            if observed_ms.saturating_sub(since) <= RECEIPT_GRACE_MS {
                in_doubt_since(tx, job, Some(since))?;
                // Launching a command in doubt only looks its receipt up.
                return Ok(Followed::Launch);
            }
            settle(tx, job, JobPhase::Unknown, Some("command_receipt_missing"), observed_ms)?;
        }
        Standing::Running => return Ok(Followed::Working),
    }
    Ok(Followed::Settled)
}

/// Record when the command was first seen in doubt; `None` once its launcher proved absent.
fn in_doubt_since(tx: &Transaction<'_>, job: &Open, since: Option<i64>) -> Result<()> {
    if job.in_doubt_ms != since {
        tx.execute(
            "UPDATE automation_jobs_v1 SET in_doubt_ms=?3 WHERE run=?1 AND effect=?2",
            params![job.run, job.effect, since],
        )?;
    }
    Ok(())
}

fn launches_tried(tx: &Transaction<'_>, job: &Open) -> Result<i64> {
    Ok(tx.query_row(
        "SELECT count(*) FROM events WHERE run=?1 AND kind=?2 AND json_extract(payload,'$.effect')=?3",
        params![job.run, crate::effect_delivery::DISPATCHING, job.effect],
        |row| row.get(0),
    )?)
}

/// Deny a command no launcher has claimed, so nothing can start it later.
fn call_off(tx: &Transaction<'_>, run: &str, effect: &str) -> Result<()> {
    let digest: String =
        tx.query_row("SELECT digest FROM effects WHERE run=?1 AND id=?2", params![run, effect], |row| row.get(0))?;
    let (_, parked) = crate::effect_delivery::deny(tx, run, effect, &digest)?;
    anyhow::ensure!(parked.is_none(), "automation_command_held_a_turn: {effect}");
    Ok(())
}

enum Standing {
    /// Approved or claimed for a launch: it can still be called off.
    Unlaunched,
    /// A launcher has it now, so it cannot be called off, however many launches came before.
    Launching,
    /// It was handed to a launcher, and no receipt says whether it started.
    InDoubt,
    Running,
    Ended { phase: JobPhase, reason: Option<String> },
}

fn standing(tx: &Transaction<'_>, run: &str, effect: &str) -> Result<Standing> {
    use engine_core::lifecycle::EffectPhase;
    let (phase, operation): (String, String) = tx.query_row(
        "SELECT e.phase,d.operation FROM effects e JOIN effect_delivery d USING(run,id) WHERE e.run=?1 AND e.id=?2",
        params![run, effect],
        |row| Ok((row.get(0)?, row.get(1)?)),
    )?;
    if phase == EffectPhase::Denied.as_str() {
        return Ok(Standing::Ended { phase: JobPhase::Cancelled, reason: Some("command_not_started".to_owned()) });
    }
    if phase == EffectPhase::Refused.as_str() {
        return Ok(Standing::Ended { phase: JobPhase::Failed, reason: Some(refused(tx, run, effect)?) });
    }
    if phase == EffectPhase::InDoubt.as_str() {
        return Ok(Standing::InDoubt);
    }
    if phase == EffectPhase::Approved.as_str() || phase == EffectPhase::Claimed.as_str() {
        return Ok(Standing::Unlaunched);
    }
    if phase == EffectPhase::Dispatching.as_str()
        || phase == EffectPhase::Proposed.as_str()
        || phase == EffectPhase::Superseded.as_str()
    {
        return Ok(Standing::Launching);
    }
    anyhow::ensure!(phase == EffectPhase::Succeeded.as_str(), "automation_command_phase_unknown: {phase}");
    // The launch succeeded: the command's stream says when it ended, its exit record says how.
    let stream = crate::command_run::stream_id_for_job(&operation);
    let state: String = tx
        .query_row("SELECT state FROM glyph_sources WHERE run=?1 AND stream=?2", params![run, stream], |row| row.get(0))
        .optional()?
        .with_context(|| format!("automation_command_stream_missing: {stream}"))?;
    if state != crate::glyph_bridge::State::Ended.as_str() {
        return Ok(Standing::Running);
    }
    let (phase, reason) = ending(tx, run, &stream)?;
    Ok(Standing::Ended { phase, reason })
}

/// How the ended command behind `stream` ended, and why unless it completed.
pub(super) fn ending(db: &Connection, run: &str, stream: &str) -> Result<(JobPhase, Option<String>)> {
    use crate::command_result::JobState;
    let ended = match crate::command_result::command_job(db, run, stream)? {
        Ok(job) => job.ended(),
        Err(cause) => return Ok((JobPhase::Unknown, Some(format!("command_record_unreadable: {cause}")))),
    };
    let Some(ended) = ended else {
        return Ok((JobPhase::Unknown, Some("command_exit_record_missing".to_owned())));
    };
    let phase = match ended.state {
        JobState::Done => JobPhase::Completed,
        JobState::Failed | JobState::Timeout => JobPhase::Failed,
        JobState::Cancelled => JobPhase::Cancelled,
        JobState::Running | JobState::InDoubt => JobPhase::Unknown,
    };
    Ok((phase, ended.reason))
}

/// The code the launcher refused with, before anything started.
fn refused(tx: &Transaction<'_>, run: &str, effect: &str) -> Result<String> {
    let failure: Option<String> =
        tx.query_row("SELECT failure FROM effect_delivery WHERE run=?1 AND id=?2", params![run, effect], |row| row.get(0))?;
    Ok(failure
        .as_deref()
        .and_then(crate::effect_refusal::ResearchRefused::from_failure)
        .and_then(|refused| refused.refusal)
        .map_or_else(|| "command_refused".to_owned(), |refusal| refusal.code))
}

fn settle(tx: &Transaction<'_>, job: &Open, phase: JobPhase, reason: Option<&str>, observed_ms: i64) -> Result<()> {
    tx.execute(
        "UPDATE automation_jobs_v1 SET phase=?3,reason=?4 WHERE run=?1 AND effect=?2",
        params![job.run, job.effect, phase.as_str(), reason],
    )?;
    tx.execute(
        "UPDATE automation_history_v1 SET outcome=?5,reason=?6 WHERE run=?1 AND automation=?2 AND revision=?3 AND cause_key=?4",
        params![
            job.run, job.automation, job.revision, job.cause_key,
            match phase {
                JobPhase::Completed => store::Outcome::Completed,
                JobPhase::Unknown => store::Outcome::Unknown,
                JobPhase::Running | JobPhase::Failed | JobPhase::Cancelled => store::Outcome::Failed,
            }.as_str(), reason,
        ],
    )?;
    append_explicit(
        tx, &job.run, SETTLED, store::head(tx, &job.run)?,
        json!({
            "automation": job.automation, "revision": job.revision, "step": job.step, "attempt": job.attempt,
            "effect": job.effect, "outcome": phase, "reason": reason, "observed_at": observed_ms,
        }),
        FactMetadata {
            actor: ActorRef::Engine,
            cause: CauseRef::System("automation"),
            subject: SubjectId::Effect(&job.effect),
            turn: None,
            kind_version: 1,
        },
    )?;
    if phase == JobPhase::Unknown {
        needs_a_person(tx, job, observed_ms)?;
    }
    Ok(())
}

/// End the automation whose command may have run. Only a person can tell what the command did, so
/// nothing of this revision runs again; they remove the automation or deploy it anew.
fn needs_a_person(tx: &Transaction<'_>, job: &Open, observed_ms: i64) -> Result<()> {
    let Some(key) = store::key(tx, &job.run, &job.automation)? else { return Ok(()) };
    // An automation that cannot be read runs nothing, and its row already says so.
    let Some(Ok(mut item)) = store::read(tx, &key)? else { return Ok(()) };
    let ended = matches!(item.phase, store::Phase::Failed | store::Phase::Cancelled | store::Phase::Removed);
    if ended || item.revision != job.revision {
        return Ok(());
    }
    item.reason = Some(store::ReasonCode::CommandOutcomeUnknown.because(&job.step));
    let cause = store::Cause::Step { step: job.step.clone(), attempt: job.attempt, settled: true };
    super::tick::finish(tx, &mut item, store::Phase::Failed, cause, observed_ms)
}
