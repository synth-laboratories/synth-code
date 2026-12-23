//! Advice turns ride the general wake path (SYN-6423). `advice::enqueue` registers
//! a `grade.recorded` wake keyed by the grade's comparison; the ticker fires it and
//! queues the reserved `wake-{grade}` input; `input_queue::claim` delivers it here
//! under today's advice rules: the coalescing window, a Ready row, the
//! `profile_superseded` block and the Block fact on any non-dispatch.
use super::{comparison_key, facts, jobs};
use crate::turn_actor::JobPhase;
use crate::wakes::{Condition, SignalSource, WakeState};
use anyhow::Result;
use engine_core::input_queue::{Part, Submission};
use engine_core::lifecycle::{EntityId, Job as JobLifecycle};
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde_json::json;

/// The legacy advice actor. Advice wakes are registered under it, and it is the
/// advice turn's role when no enabled agent of the applied agent set subscribes to
/// `grade.recorded` (see [`turn_role`]).
pub(crate) const ADVICE_ROLE: &str = "side";

/// The role an advice turn steps as. Roles are profile data (§0.1): the first enabled
/// agent of the applied agent set whose wake signals include `grade.recorded` (the
/// signal `wakes::policy` leaves to this path), else the legacy [`ADVICE_ROLE`].
/// Resolved once, when the input is queued, so a live revision cannot split it.
pub(crate) fn turn_role(db: &Connection, run: &str) -> Result<String> {
    let subscriber = crate::profile_agents::store::active(db, run)?.and_then(|set| {
        set.agents.into_iter().find(|agent| {
            agent.enabled
                && agent.wake.signals.iter().any(|signal| {
                    matches!(signal.parse(&agent.name), Ok(SignalSource::GradeRecorded))
                })
        })
    });
    Ok(subscriber.map_or_else(|| ADVICE_ROLE.to_owned(), |agent| agent.name))
}

/// Legacy paired grades share this coalescing window (ms) before their turn may start.
const WINDOW_SQL: &str = "'-0.150 seconds'";

/// Register the wake that delivers the advice row for `grade`. The wake starts
/// at `grade - 1`, so the committed grade itself matches on the next ticker pass.
/// A grade without a committed grade event has no comparison and no wake.
pub(crate) fn register(tx: &Transaction<'_>, run: &str, grade: i64, rev: &str) -> Result<()> {
    let Some(key) = comparison_key(tx, run, grade, rev)? else {
        return Ok(());
    };
    let condition = Condition::Signal {
        source: SignalSource::GradeRecorded,
    };
    crate::wakes::register_after(tx, run, ADVICE_ROLE, &key, &condition, grade - 1)
}

/// The role the advice turn `id` was queued for by [`fire`] (its input's target),
/// else the legacy [`ADVICE_ROLE`] for a row with no queued input.
pub(crate) fn queued_role(db: &Connection, run: &str, id: &str) -> Result<String> {
    let target: Option<String> = db
        .query_row(
            "SELECT target FROM input_queue WHERE run=?1 AND id=?2",
            params![run, id],
            |r| r.get(0),
        )
        .optional()?;
    Ok(target.unwrap_or_else(|| ADVICE_ROLE.to_owned()))
}

/// What a fired advice-keyed wake becomes, inside the ticker's transaction.
/// `Some(seq)` is the seq the fire is recorded under: the advice wake event when a
/// ready row owns `key` (its input is queued; `jobs::start` journals the one
/// `wake.fired` at claim, as before), or the typed `no_ready_row` disposition.
pub(crate) fn fire(tx: &Transaction<'_>, run: &str, key: &str, trigger: i64) -> Result<i64> {
    let Some(identity) = super::ready_identity(tx, run, key)? else {
        return facts::wake_disposition(
            tx,
            run,
            trigger,
            key,
            facts::EVENT_GATED_WAKE,
            facts::WakeDisposition::Supersede,
            json!({"reason":"no_ready_row","key":key,"trigger":trigger}),
        );
    };
    let (id, wake) = identity.input(trigger);
    if crate::input_queue::owns_id(tx, run, &id)? {
        return Ok(wake);
    }
    crate::input_queue::enqueue_engine(
        tx,
        run,
        Submission {
            id: EntityId(id),
            target: EntityId(turn_role(tx, run)?),
            parts: vec![Part::Text {
                text: json!({"wake":{"key":key,"trigger":trigger}}).to_string(),
            }],
            expected_turn_id: None,
            cause_seq: Some(wake),
        },
        wake,
    )?;
    Ok(wake)
}

/// How `input_queue::claim` treats a queued input.
#[derive(Debug, PartialEq, Eq)]
pub(crate) enum Gate {
    /// Not an advice turn: the ordinary input rules apply.
    Ordinary,
    /// An advice turn that may not start yet (row not Ready, or inside the window):
    /// leave the input queued.
    Hold,
    /// The advice row is gone (cancelled or finished): settle the input.
    Settle,
    /// Reserve now. `superseded` names a revision change, which blocks instead.
    Deliver { wake: i64, superseded: bool },
}

/// Whether the input or turn `id` of `run` is an advice turn (its id is an advice
/// row's id). Its queued input carries wake JSON, never owner text.
pub(crate) fn is_advice(db: &Connection, run: &str, id: &str) -> Result<bool> {
    Ok(db.query_row(
        "SELECT EXISTS(SELECT 1 FROM advice WHERE run=?1 AND id=?2)",
        params![run, id],
        |r| r.get(0),
    )?)
}

/// Classify the input `id` of `run`. An advice input is the one whose id is an
/// advice row's id. Its cause is the row's current wake, which `resume` of a
/// blocked row reschedules, so the input's own `message_seq` is not compared.
pub(crate) fn gate(tx: &Transaction<'_>, run: &str, id: &str) -> Result<Gate> {
    let row = tx
        .query_row(
            &format!(
                "SELECT a.state, a.wake, a.revision IS NOT (SELECT rev FROM profiles WHERE run=a.run ORDER BY seq DESC LIMIT 1), \
                 NOT EXISTS(SELECT 1 FROM hillclimb_wakes hw WHERE hw.run=a.run AND hw.grade=a.grade) \
                 AND EXISTS(SELECT 1 FROM event_time et WHERE et.run=a.run AND et.seq=a.wake \
                            AND et.at > strftime('%Y-%m-%dT%H:%M:%fZ','now',{WINDOW_SQL})) \
                 FROM advice a WHERE a.run=?1 AND a.id=?2"
            ),
            params![run, id],
            |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, i64>(1)?,
                    r.get::<_, bool>(2)?,
                    r.get::<_, bool>(3)?,
                ))
            },
        )
        .optional()?;
    let Some((state, wake, superseded, in_window)) = row else {
        return Ok(Gate::Ordinary);
    };
    Ok(if state == JobLifecycle::Ready.phase() {
        if in_window {
            Gate::Hold
        } else {
            Gate::Deliver { wake, superseded }
        }
    } else if pending(&state) {
        Gate::Hold
    } else {
        Gate::Settle
    })
}

/// Paused and blocked rows keep their input queued: `advice::resume` makes the
/// row Ready and the same input claimable again.
fn pending(state: &str) -> bool {
    state == JobLifecycle::Paused.phase() || state == engine_core::lifecycle::Wake::Blocked.phase()
}

/// Whether `id` is an advice turn caused by its advice wake, so its queued input
/// reserves without queued text (the advice prompt is built from the wake).
pub(crate) fn owns_turn(tx: &Transaction<'_>, run: &str, id: &str, cause: i64) -> Result<bool> {
    Ok(tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM advice WHERE run=?1 AND id=?2 AND wake=?3)",
        params![run, id, cause],
        |r| r.get(0),
    )?)
}

/// A non-dispatch reservation keeps today's outcome in a fresh transaction: the
/// row is blocked with its Block fact; the input stays queued for `resume`.
pub(crate) fn block(db: &mut Connection, run: &str, id: &str, wake: i64, reason: &str) -> Result<()> {
    let tx = db.transaction()?;
    let paused = jobs::pause(&tx, jobs::Queue::Advice, run, id, wake, reason, true)?;
    facts::wake_disposition(
        &tx,
        run,
        paused,
        id,
        facts::EVENT_GATED_WAKE,
        facts::WakeDisposition::Block,
        json!({"reason":reason}),
    )?;
    tx.commit()?;
    Ok(())
}

/// A cancelled advice row settles its queued input and clears its live wake in
/// the cancelling transaction, so neither delivers a superseded turn.
pub(crate) fn cancelled(tx: &Transaction<'_>, run: &str, id: &str) -> Result<()> {
    crate::input_queue::settle_engine(tx, run, id)?;
    let row: Option<(i64, String)> = tx
        .query_row(
            "SELECT grade,revision FROM advice WHERE run=?1 AND id=?2",
            params![run, id],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .optional()?;
    if let Some((grade, rev)) = row
        && let Some(key) = comparison_key(tx, run, grade, &rev)?
    {
        tx.execute(
            "UPDATE wakes SET state=?1 WHERE run=?2 AND role=?3 AND key=?4 AND state IN (?5,?6)",
            params![
                WakeState::Cleared.as_str(),
                run,
                ADVICE_ROLE,
                key,
                WakeState::Live.as_str(),
                WakeState::Armed.as_str()
            ],
        )?;
    }
    Ok(())
}

/// Whether the ready advice row `(grade, rev)` still has an unfired wake, which
/// delivers it after a restart (so `recover` leaves it Ready).
pub(crate) fn wake_live(tx: &Transaction<'_>, run: &str, grade: i64, rev: &str) -> Result<bool> {
    let Some(key) = comparison_key(tx, run, grade, rev)? else {
        return Ok(false);
    };
    Ok(tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM wakes WHERE run=?1 AND role=?2 AND key=?3 AND state IN (?4,?5))",
        params![run, ADVICE_ROLE, key, WakeState::Live.as_str(), WakeState::Armed.as_str()],
        |r| r.get(0),
    )?)
}

/// Arm a one-shot claim deadline only for a ready row still inside its window.
pub(crate) fn window_deadline(db: &Connection) -> Result<Option<jobs::Claim>> {
    let wait_ms: Option<u64> = db.query_row(
        &format!(
            "SELECT min(1 + max(0, CAST((julianday(et.at) - julianday('now', {WINDOW_SQL})) * 86400000 AS INTEGER))) \
             FROM advice a JOIN event_time et ON et.run=a.run AND et.seq=a.wake \
             WHERE a.state=?1 \
             AND et.at > strftime('%Y-%m-%dT%H:%M:%fZ','now',{WINDOW_SQL}) \
             AND NOT EXISTS(SELECT 1 FROM hillclimb_wakes hw WHERE hw.run=a.run AND hw.grade=a.grade) \
             AND NOT EXISTS(SELECT 1 FROM endings e WHERE e.run=a.run) \
             AND NOT EXISTS(SELECT 1 FROM jobs j JOIN advice running USING(run,id) \
                            WHERE j.run=a.run AND j.phase IN (?2,?3))"
        ),
        params![
            JobLifecycle::Ready.phase(),
            JobPhase::Running.as_str(),
            JobPhase::Stopping.as_str()
        ],
        |row| row.get(0),
    )?;
    Ok(wait_ms.map(|ready_after_ms| jobs::Claim::Deadline { ready_after_ms }))
}
