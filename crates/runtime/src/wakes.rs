//! General wake journal (SIDE_AGENTS_SPEC.md §2): durable `Deadline` and `Signal`
//! wakes any role can register, fired by the ticker with driver-observed time.
//!
//! Time is an observation: nothing here reads the clock. The ticker passes
//! `observed_ms`, records it as `observed_at`, and tests inject it.
//!
//! Each `(run, role, key)` holds at most one live wake; registering again replaces
//! it. A fired wake is marked `fired` in the same transaction that journals its
//! `wake.fired` fact and queues it as an input to its role, so a restart never
//! fires it twice and the ticker's claim picks it up under the input-queue rules.

pub(crate) mod condition;
pub(crate) mod monitor_payload;
pub(crate) mod policy;
pub(crate) mod rearm;
pub(crate) mod schedule;
pub(crate) mod stale_card; // lane:followups
pub(crate) mod ticker;

use anyhow::Result;
use engine_core::input_queue::{Part, Submission};
use engine_core::lifecycle::EntityId;
use rusqlite::{OptionalExtension, Transaction, params};
use serde_json::json;

use crate::journal::append_explicit;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
pub(crate) use condition::{Condition, SignalSource};

/// Migration step `wakes_v1`: appended to the journal schema, idempotent.
pub(crate) const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS wakes(
    run TEXT NOT NULL REFERENCES runs,
    role TEXT NOT NULL,
    key TEXT NOT NULL,
    condition TEXT NOT NULL,
    state TEXT NOT NULL,
    after_seq INTEGER NOT NULL,
    due_ms INTEGER,
    PRIMARY KEY(run,role,key));
CREATE INDEX IF NOT EXISTS wakes_live ON wakes(state,due_ms);";

/// The journaled kind of a fired wake: an input to its role.
pub(crate) const WAKE_FIRED: &str = "wake.fired";

/// Input-id prefix of a fired wake's queued input; the suffix is the `wake.fired`
/// seq, so each firing is one input. Distinct from the advisor's reserved `wake-`.
pub(crate) const WOKEN_INPUT_PREFIX: &str = "woken-";

/// Durable wake lifecycle. `Armed` is a signal wake whose event matched and that
/// now waits out a delay (`approval.pending` over N minutes).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum WakeState {
    Live,
    Armed,
    Fired,
    Cleared,
}

impl WakeState {
    pub(crate) const fn as_str(self) -> &'static str {
        match self {
            Self::Live => "live",
            Self::Armed => "armed",
            Self::Fired => "fired",
            Self::Cleared => "cleared",
        }
    }
}

pub(crate) use monitor_payload::MonitorPayload;

/// What made a wake fire. Wire (`trigger` in `wake.fired`): `{"deadline":{"at_ms"}}`,
/// `{"signal":{"kind","seq"}}` or `{"monitor":{monitor, snapshot, observed_at}}`.
#[derive(Clone, Debug, PartialEq, serde::Serialize, serde::Deserialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Trigger {
    Deadline { at_ms: i64 },
    Signal { kind: String, seq: i64 },
    /// A fired monitor (spec §2.1).
    Monitor(Box<MonitorPayload>),
}

/// The turn a fired wake's queued input becomes. Typed, so no caller parses ids.
#[allow(dead_code, reason = "Woken is built through input(); Advice by advice::ready_identity")]
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum TurnIdentity {
    /// A general wake: input `woken-<fired seq>`, caused by the `wake.fired` fact.
    Woken,
    /// An advice-keyed wake: input `wake-{grade}`, caused by the advice wake event,
    /// so `roles` routes it through `advice::wake_delivery` and `advice::reserve`.
    #[cfg_attr(
        not(test),
        expect(dead_code, reason = "Advisor wakes only on grades until the advice switch lands (78686eb5)")
    )]
    Advice { grade: i64, wake: i64 },
}

impl TurnIdentity {
    /// `(input id, cause seq)` for the input queued by the wake fired at `fired_seq`.
    pub(crate) fn input(self, fired_seq: i64) -> (String, i64) {
        match self {
            Self::Woken => (format!("{WOKEN_INPUT_PREFIX}{fired_seq}"), fired_seq),
            Self::Advice { grade, wake } => (format!("wake-{grade}"), wake),
        }
    }
}

/// One wake fired by a ticker pass.
#[derive(Clone, Debug, PartialEq)]
pub(crate) struct FiredWake {
    pub(crate) run: String,
    pub(crate) role: String,
    pub(crate) key: String,
    pub(crate) trigger: Trigger,
    pub(crate) seq: i64,
}

/// The result of one ticker pass.
#[derive(Debug, Default, PartialEq)]
pub(crate) struct Pass {
    pub(crate) fired: Vec<FiredWake>,
    /// Earliest pending deadline; `None` means no time-based wake is pending.
    pub(crate) next_due_ms: Option<i64>,
}

/// Register (or replace) the wake at `(run, role, key)`. Signal wakes only match
/// events committed after registration.
pub(crate) fn register(
    tx: &Transaction<'_>,
    run: &str,
    role: &str,
    key: &str,
    condition: &Condition,
) -> Result<()> {
    let after_seq = latest_seq(tx, run)?;
    register_after(tx, run, role, key, condition, after_seq)
}

/// [`register`] with an explicit start: signal wakes match events committed after
/// `after_seq`. A caller registering on behalf of an already-committed trigger
/// passes `trigger - 1`, so that trigger itself matches.
pub(crate) fn register_after(
    tx: &Transaction<'_>,
    run: &str,
    role: &str,
    key: &str,
    condition: &Condition,
    after_seq: i64,
) -> Result<()> {
    let due_ms = match condition {
        Condition::Deadline { at_ms } => Some(*at_ms),
        Condition::Signal { .. } => None,
    };
    tx.execute(
        "INSERT INTO wakes(run,role,key,condition,state,after_seq,due_ms) VALUES(?,?,?,?,?,?,?)
         ON CONFLICT(run,role,key) DO UPDATE SET condition=excluded.condition,
           state=excluded.state,after_seq=excluded.after_seq,due_ms=excluded.due_ms",
        params![
            run,
            role,
            key,
            condition.encode()?,
            WakeState::Live.as_str(),
            after_seq,
            due_ms
        ],
    )?;
    Ok(())
}

/// A role leaving the run's agent set clears its pending wakes, so it is never woken again.
pub(crate) fn clear_role(tx: &Transaction<'_>, run: &str, role: &str) -> Result<usize> {
    Ok(tx.execute(
        "UPDATE wakes SET state=? WHERE run=? AND role=? AND state IN (?,?)",
        params![
            WakeState::Cleared.as_str(),
            run,
            role,
            WakeState::Live.as_str(),
            WakeState::Armed.as_str()
        ],
    )?)
}

/// An ended run clears its wakes, so a sleeping role costs nothing afterwards.
pub(crate) fn clear_run(tx: &Transaction<'_>, run: &str) -> Result<usize> {
    Ok(tx.execute(
        "UPDATE wakes SET state=? WHERE run=? AND state IN (?,?)",
        params![
            WakeState::Cleared.as_str(),
            run,
            WakeState::Live.as_str(),
            WakeState::Armed.as_str()
        ],
    )?)
}

/// One ticker pass at driver-observed time `observed_ms`: fire due deadlines,
/// match signal wakes against events committed since the last pass, journal each
/// fired wake as `wake.fired {key, trigger, observed_at}`. Fired wakes whose woken
/// turn has settled are first re-armed by their agent's policy ([`rearm`]).
pub(crate) fn tick(tx: &Transaction<'_>, observed_ms: i64) -> Result<Pass> {
    let mut fired = Vec::new();
    policy::start_runs(tx, observed_ms)?;
    rearm::settled(tx, observed_ms)?;
    for row in pending(tx)? {
        if let Some(trigger) = evaluate(tx, &row, observed_ms)? {
            fired.push(fire(tx, row, trigger, observed_ms)?);
        }
    }
    let next_due_ms = tx.query_row(
        "SELECT min(due_ms) FROM wakes WHERE state IN (?,?) AND due_ms IS NOT NULL",
        params![WakeState::Live.as_str(), WakeState::Armed.as_str()],
        |row| row.get(0),
    )?;
    Ok(Pass { fired, next_due_ms })
}

struct Row {
    run: String,
    role: String,
    key: String,
    condition: Condition,
    state: WakeState,
    after_seq: i64,
    due_ms: Option<i64>,
}

fn pending(tx: &Transaction<'_>) -> Result<Vec<Row>> {
    let mut statement = tx.prepare(
        "SELECT run,role,key,condition,state,after_seq,due_ms FROM wakes
         WHERE state IN (?,?) ORDER BY run,role,key",
    )?;
    let raw = statement
        .query_map(
            params![WakeState::Live.as_str(), WakeState::Armed.as_str()],
            |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, String>(1)?,
                    r.get::<_, String>(2)?,
                    r.get::<_, String>(3)?,
                    r.get::<_, String>(4)?,
                    r.get::<_, i64>(5)?,
                    r.get::<_, Option<i64>>(6)?,
                ))
            },
        )?
        .collect::<Result<Vec<_>, _>>()?;
    raw.into_iter()
        .map(|(run, role, key, condition, state, after_seq, due_ms)| {
            Ok(Row {
                run,
                role,
                key,
                condition: Condition::decode(&condition)?,
                state: if state == WakeState::Armed.as_str() {
                    WakeState::Armed
                } else {
                    WakeState::Live
                },
                after_seq,
                due_ms,
            })
        })
        .collect()
}

fn evaluate(tx: &Transaction<'_>, row: &Row, observed_ms: i64) -> Result<Option<Trigger>> {
    if let Some(due) = row.due_ms
        && observed_ms >= due
    {
        let trigger = match &row.condition {
            Condition::Deadline { at_ms } => Trigger::Deadline { at_ms: *at_ms },
            Condition::Signal { source } => Trigger::Signal {
                kind: stale_card::kind_at(tx, &row.run, row.after_seq)?
                    .unwrap_or_else(|| source.event_kind().to_owned()),
                seq: row.after_seq,
            },
        };
        if row.state == WakeState::Armed
            && stale_card::card_state(tx, &row.run, row.after_seq)? == stale_card::CardState::Answered
        {
            return skip_answered(tx, row, &trigger, observed_ms);
        }
        return Ok(Some(trigger));
    }
    let Condition::Signal { source } = &row.condition else {
        return Ok(None);
    };
    if row.state == WakeState::Armed {
        return Ok(None);
    }
    let latest = latest_seq(tx, &row.run)?;
    let matched = first_match(tx, &row.run, row.after_seq, source)?;
    match (matched, source.delay_ms()) {
        (Some((seq, kind)), None) => Ok(Some(Trigger::Signal { kind, seq })),
        (Some((seq, _)), Some(delay)) => {
            arm(tx, row, seq, observed_ms.saturating_add(delay))?;
            Ok(None)
        }
        (None, _) => {
            advance(tx, row, latest)?;
            Ok(None)
        }
    }
}

/// The first event after `after_seq` of any of `source`'s kinds that matches it:
/// `(seq, kind)`, so a fired trigger names the kind that actually matched. Native
/// domain facts (grades) are journaled as `source.fact`; their own kind is matched.
fn first_match(
    tx: &Transaction<'_>,
    run: &str,
    after_seq: i64,
    source: &SignalSource,
) -> Result<Option<(i64, String)>> {
    let kinds = serde_json::to_string(source.event_kinds())?;
    let mut statement = tx.prepare(
        "SELECT seq,kind,payload,role FROM (
           SELECT e.seq,
             CASE WHEN e.kind='source.fact' AND json_extract(e.payload,'$.source') GLOB 'native-*'
                  THEN json_extract(e.payload,'$.kind') ELSE e.kind END AS kind,
             e.payload,t.role FROM events e
           LEFT JOIN fact_metadata m ON m.run=e.run AND m.seq=e.seq
           LEFT JOIN turns t ON t.run=e.run AND t.id=m.turn
           WHERE e.run=?1 AND e.seq>?2)
         WHERE kind IN (SELECT value FROM json_each(?3))
         ORDER BY seq",
    )?;
    let rows = statement
        .query_map(params![run, after_seq, kinds], |r| {
            Ok((
                r.get::<_, i64>(0)?,
                r.get::<_, String>(1)?,
                r.get::<_, String>(2)?,
                r.get::<_, Option<String>>(3)?,
            ))
        })?
        .collect::<Result<Vec<_>, _>>()?;
    for (seq, kind, payload, turn_role) in rows {
        if source.matches(&payload, turn_role.as_deref())?
            && (source.delay_ms().is_none()
                || stale_card::card_state(tx, run, seq)? == stale_card::CardState::Pending)
        {
            return Ok(Some((seq, kind)));
        }
    }
    Ok(None)
}

/// An armed delayed wake whose card was answered before the threshold: journal the skip,
/// go back to watching from that card (a later card still arms), and evaluate again now.
fn skip_answered(tx: &Transaction<'_>, row: &Row, trigger: &Trigger, observed_ms: i64) -> Result<Option<Trigger>> {
    stale_card::journal_skip(
        tx,
        &row.run,
        &row.role,
        &row.key,
        trigger,
        stale_card::SkipReason::CardAnswered,
        observed_ms,
    )?;
    tx.execute(
        "UPDATE wakes SET state=?,due_ms=NULL WHERE run=? AND role=? AND key=?",
        params![WakeState::Live.as_str(), row.run, row.role, row.key],
    )?;
    let watching = Row {
        run: row.run.clone(),
        role: row.role.clone(),
        key: row.key.clone(),
        condition: row.condition.clone(),
        state: WakeState::Live,
        after_seq: row.after_seq,
        due_ms: None,
    };
    evaluate(tx, &watching, observed_ms)
}

fn arm(tx: &Transaction<'_>, row: &Row, seq: i64, due_ms: i64) -> Result<()> {
    tx.execute(
        "UPDATE wakes SET state=?,after_seq=?,due_ms=? WHERE run=? AND role=? AND key=?",
        params![
            WakeState::Armed.as_str(),
            seq,
            due_ms,
            row.run,
            row.role,
            row.key
        ],
    )?;
    Ok(())
}

fn advance(tx: &Transaction<'_>, row: &Row, latest: i64) -> Result<()> {
    if latest > row.after_seq {
        tx.execute(
            "UPDATE wakes SET after_seq=? WHERE run=? AND role=? AND key=?",
            params![latest, row.run, row.role, row.key],
        )?;
    }
    Ok(())
}

fn fire(tx: &Transaction<'_>, row: Row, trigger: Trigger, observed_ms: i64) -> Result<FiredWake> {
    let changed = tx.execute(
        "UPDATE wakes SET state=? WHERE run=? AND role=? AND key=? AND state=?",
        params![
            WakeState::Fired.as_str(),
            row.run,
            row.role,
            row.key,
            row.state.as_str()
        ],
    )?;
    anyhow::ensure!(
        changed == 1,
        "wake_state_changed: run={} role={} key={}",
        row.run,
        row.role,
        row.key
    );
    emit(tx, row.run, row.role, row.key, trigger, observed_ms)
}

/// Wake `role` for a fired monitor through the same journal + input path as any wake;
/// the monitor's tick state commits in this transaction, so it fires once.
pub(crate) fn fire_monitor(
    tx: &Transaction<'_>,
    run: &str,
    role: &str,
    monitor_id: &str,
    payload: MonitorPayload,
    observed_ms: i64,
) -> Result<FiredWake> {
    emit(
        tx,
        run.to_owned(),
        role.to_owned(),
        format!("monitor:{monitor_id}"),
        Trigger::Monitor(Box::new(payload)),
        observed_ms,
    )
}

fn emit(
    tx: &Transaction<'_>,
    run: String,
    role: String,
    key: String,
    trigger: Trigger,
    observed_ms: i64,
) -> Result<FiredWake> {
    struct Row {
        run: String,
        role: String,
        key: String,
    }
    let row = Row { run, role, key };
    let cause = match &trigger {
        Trigger::Signal { seq, .. } if *seq > 0 => *seq,
        _ => latest_seq(tx, &row.run)?,
    };
    if crate::advice::is_comparison_key(&row.key) {
        // An advice wake becomes its reserved advice turn (or a typed drop); the
        // turn's claim journals its one `wake.fired`, as before.
        let seq = crate::advice::delivery::fire(tx, &row.run, &row.key, cause)?;
        return Ok(FiredWake {
            run: row.run,
            role: row.role,
            key: row.key,
            trigger,
            seq,
        });
    }
    let woken = json!({
        "key": row.key,
        "trigger": &trigger,
        "observed_at": observed_ms,
    });
    let seq = append_explicit(
        tx,
        &row.run,
        WAKE_FIRED,
        cause,
        json!({
            "key": row.key,
            "role": row.role,
            "trigger": &trigger,
            "observed_at": observed_ms,
        }),
        FactMetadata {
            actor: ActorRef::Engine,
            cause: CauseRef::System("wake"),
            subject: SubjectId::Wake(&row.key),
            turn: None,
            kind_version: 1,
        },
    )?;
    let (input_id, input_cause) = TurnIdentity::Woken.input(seq);
    crate::input_queue::enqueue_engine(
        tx,
        &row.run,
        Submission {
            id: EntityId(input_id),
            target: EntityId(row.role.clone()),
            parts: vec![Part::Text {
                text: crate::side_judge::woken_text(tx, &row.run, &row.role, woken)?, // lane:advisoragent
            }],
            expected_turn_id: None,
            cause_seq: Some(input_cause),
        },
        input_cause,
    )?;
    Ok(FiredWake {
        run: row.run,
        role: row.role,
        key: row.key,
        trigger,
        seq,
    })
}

fn latest_seq(tx: &Transaction<'_>, run: &str) -> Result<i64> {
    Ok(tx
        .query_row("SELECT max(seq) FROM events WHERE run=?", [run], |r| {
            r.get::<_, Option<i64>>(0)
        })
        .optional()?
        .flatten()
        .unwrap_or(0))
}


#[cfg(test)]
mod identity_tests {
    use super::TurnIdentity;

    #[test]
    fn advice_identity_keeps_reserved_turn_id_and_advice_wake_cause() {
        assert_eq!(TurnIdentity::Woken.input(41), ("woken-41".to_owned(), 41));
        assert_eq!(
            TurnIdentity::Advice { grade: 7, wake: 9 }.input(41),
            ("wake-7".to_owned(), 9),
            "an advice-keyed wake must not take the wake.fired seq or a woken- id"
        );
    }
}

#[cfg(test)]
mod register_after_tests {
    use super::{Condition, SignalSource, first_match, register, register_after};
    use anyhow::{Result, ensure};
    use rusqlite::Connection;

    const GRADE: Condition = Condition::Signal {
        source: SignalSource::GradeRecorded,
    };

    /// A minimal journal: run start at seq 1, the triggering paired grade at seq 2.
    fn journal_with_grade() -> Result<(Connection, i64)> {
        let db = Connection::open_in_memory()?;
        db.execute_batch(
            "CREATE TABLE runs(id TEXT PRIMARY KEY);
             CREATE TABLE events(run TEXT,seq INTEGER,kind TEXT,payload TEXT);
             CREATE TABLE fact_metadata(run TEXT,seq INTEGER,turn TEXT);
             CREATE TABLE turns(run TEXT,id TEXT,role TEXT);
             INSERT INTO runs VALUES('r');
             INSERT INTO events VALUES('r',1,'run.started','{}'),
                                      ('r',2,'experiment.paired_grade.recorded','{}');",
        )?;
        db.execute_batch(super::SCHEMA)?;
        Ok((db, 2))
    }

    fn stored_match(db: &mut Connection) -> Result<Option<i64>> {
        Ok(stored_kind_match(db)?.map(|(seq, _)| seq))
    }

    fn stored_kind_match(db: &mut Connection) -> Result<Option<(i64, String)>> {
        let tx = db.transaction()?;
        let after: i64 =
            tx.query_row("SELECT after_seq FROM wakes WHERE run='r' AND key='k'", [], |r| {
                r.get(0)
            })?;
        first_match(&tx, "r", after, &SignalSource::GradeRecorded)
    }

    /// Guard: `register_after(trigger - 1)` matches the already-committed trigger,
    /// while plain `register` (start = latest seq) does not. Making
    /// `register_after` ignore its `after_seq` fails the first assertion.
    #[test]
    fn register_after_matches_the_committed_trigger() -> Result<()> {
        let (mut db, trigger) = journal_with_grade()?;
        {
            let tx = db.transaction()?;
            register_after(&tx, "r", "side", "k", &GRADE, trigger - 1)?;
            tx.commit()?;
        }
        ensure!(stored_match(&mut db)? == Some(trigger), "trigger grade must match");

        let (mut db, _) = journal_with_grade()?;
        {
            let tx = db.transaction()?;
            register(&tx, "r", "side", "k", &GRADE)?;
            tx.commit()?;
        }
        ensure!(stored_match(&mut db)?.is_none(), "plain register starts after latest seq");
        Ok(())
    }

    /// Guard (owner decision H): `grade.recorded` matches a hillclimb grade too, and
    /// the match names the kind that matched. Restricting `event_kinds()` to the
    /// paired kind fails the first assertion.
    #[test]
    fn grade_recorded_matches_a_hillclimb_grade() -> Result<()> {
        let (mut db, _) = journal_with_grade()?;
        db.execute("INSERT INTO events VALUES('r',3,'hillclimb.grade.recorded','{}')", [])?;
        {
            let tx = db.transaction()?;
            register_after(&tx, "r", "side", "k", &GRADE, 2)?;
            tx.commit()?;
        }
        ensure!(
            stored_kind_match(&mut db)? == Some((3, "hillclimb.grade.recorded".to_owned())),
            "a hillclimb grade must match grade.recorded"
        );
        db.execute("INSERT INTO events VALUES('r',4,'job.finished','{}')", [])?;
        {
            let tx = db.transaction()?;
            register_after(&tx, "r", "side", "k", &GRADE, 3)?;
            tx.commit()?;
        }
        ensure!(stored_match(&mut db)?.is_none(), "the kind set is closed");
        Ok(())
    }
}
