//! Owner and agent steering is pinned to the existing provider turn.
use super::SteeringPhase;
use crate::input_queue::TurnEnd;
use crate::journal::append_explicit;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use anyhow::Result;
use engine_core::EntityId;
use engine_core::lifecycle::{Input, InputChange, NonDelivery, UpstreamRefusal};
use rusqlite::{OptionalExtension, Transaction, params};
use serde::Serialize;
use serde_json::json;

use crate::turn_actor::Steering as SteeringControl;

pub(crate) struct Steering<'a> {
    pub(crate) run: &'a str,
    pub(crate) turn: &'a str,
    pub(crate) operation: &'a str,
}

/// Who authored a steering control. Agent-authored mid-turn steering left
/// with the retired provider; agents re-deliver through `queue` instead.
pub(crate) enum Author {
    Owner,
}

impl Steering<'_> {
    pub(crate) fn queue(
        &self,
        tx: &Transaction<'_>,
        source: i64,
        target: &str,
        text: &str,
        author: Author,
    ) -> Result<i64> {
        let input = self.input_id();
        let (from, actor) = match author {
            Author::Owner => ("owner", ActorRef::Owner),
        };
        let queued = Input::Received.advance(&InputChange::Queue)?;
        let received = self.append(
            tx,
            source,
            &input,
            "input.received",
            actor,
            json!({
                "id":input,"from":from,"target":target,"parts":[{"type":"text","text":text}],
                "expected_turn_id":self.turn,"operation":self.operation,"delivery":"turn_only",
            }),
        )?;
        self.append(tx, received, &input, "input.queued", ActorRef::Engine,
            json!({"id":input,"status":queued.phase(),"target":target,"operation":self.operation,"delivery":"turn_only"}))?;
        tx.execute(
            "INSERT INTO steering VALUES(?,?,?,?,?,?)",
            params![
                self.run,
                self.turn,
                self.operation,
                text,
                received,
                SteeringPhase::Pending.as_str()
            ],
        )?;
        Ok(received)
    }

    fn input_id(&self) -> String {
        format!("steer:{}/{}", self.turn, self.operation)
    }

    fn append<T: Serialize>(
        &self,
        tx: &Transaction<'_>,
        cause: i64,
        input: &str,
        kind: &str,
        actor: ActorRef<'_>,
        data: T,
    ) -> Result<i64> {
        append_explicit(
            tx,
            self.run,
            kind,
            cause,
            serde_json::to_value(data)?,
            FactMetadata {
                actor,
                cause: CauseRef::Turn(self.turn),
                subject: SubjectId::Input(input),
                turn: Some(self.turn),
                kind_version: 1,
            },
        )
    }

    fn disposition(
        &self,
        tx: &Transaction<'_>,
        source: i64,
        phase: SteeringPhase,
        change: InputChange,
        actor: ActorRef<'_>,
    ) -> Result<()> {
        let transition = Input::Queued.advance(&change)?;
        let input = self.input_id();
        #[derive(Serialize)]
        struct Disposition<'a> {
            #[serde(flatten)]
            transition: Input,
            id: &'a str,
            operation: &'a str,
            outcome: &'static str,
            delivery: &'static str,
        }
        let kind = match transition {
            Input::Steered { .. } => "input.steered",
            Input::NotDelivered { .. } => "input.not_delivered",
            Input::Quarantined { .. } => "input.quarantined",
            Input::Withdrawn => "input.withdrawn",
            _ => anyhow::bail!("steering_terminal_transition_required"),
        };
        self.append(
            tx,
            source,
            &input,
            kind,
            actor,
            Disposition {
                transition,
                id: &input,
                operation: self.operation,
                outcome: phase.as_str(),
                delivery: "turn_only",
            },
        )?;
        Ok(())
    }
}

pub(crate) fn claim(
    tx: &Transaction<'_>,
    run: &str,
    turn: &str,
) -> Result<Option<SteeringControl>> {
    let row = tx.query_row(
        "SELECT operation,message,seq FROM steering WHERE run=? AND id=? AND phase=? ORDER BY seq LIMIT 1",
        params![run, turn, SteeringPhase::Pending.as_str()],
        |row| Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?, row.get::<_, i64>(2)?)),
    ).optional()?;
    let Some((operation, message, received)) = row else {
        return Ok(None);
    };
    tx.execute(
        "UPDATE steering SET phase=? WHERE run=? AND id=? AND operation=? AND phase=?",
        params![
            SteeringPhase::Claimed.as_str(),
            run,
            turn,
            operation,
            SteeringPhase::Pending.as_str()
        ],
    )?;
    let steering = Steering {
        run,
        turn,
        operation: &operation,
    };
    let input = steering.input_id();
    steering.append(
        tx,
        received,
        &input,
        "input.steer_claimed",
        ActorRef::Engine,
        json!({
            "id":input,"status":"queued","operation":operation,"delivery":"turn_only",
        }),
    )?;
    Ok(Some(SteeringControl { operation, message }))
}

pub(crate) fn acknowledge(
    tx: &Transaction<'_>,
    run: &str,
    turn: &str,
    operation: &str,
    accepted: bool,
) -> Result<()> {
    let phase = if accepted {
        SteeringPhase::Delivered
    } else {
        SteeringPhase::Rejected
    };
    let received = tx.query_row(
        "UPDATE steering SET phase=? WHERE run=? AND id=? AND operation=? AND phase=? RETURNING seq",
        params![phase.as_str(), run, turn, operation, SteeringPhase::Claimed.as_str()], |r| r.get::<_, i64>(0),
    ).optional()?;
    let Some(received) = received else {
        return Ok(());
    };
    // The acknowledging provider is the job's bound provider.
    let provider: Option<String> = tx
        .query_row(
            "SELECT provider FROM jobs WHERE run=? AND id=?",
            params![run, turn],
            |r| r.get(0),
        )
        .optional()?;
    let claim = tx.query_row(
        "SELECT seq FROM events WHERE run=? AND cause=? AND kind='input.steer_claimed'",
        params![run, received],
        |r| r.get(0),
    )?;
    let change = if accepted {
        InputChange::Steer {
            turn: EntityId(turn.into()),
        }
    } else {
        InputChange::Quarantine {
            fault: UpstreamRefusal::Rejected,
        }
    };
    Steering {
        run,
        turn,
        operation,
    }
    .disposition(
        tx,
        claim,
        phase,
        change,
        provider.as_deref().map_or(ActorRef::Engine, ActorRef::Provider),
    )
}

/// Settle every steer still bound to `turn`. An unclaimed steer is dropped as
/// `not_delivered` when the turn settles, and withdrawn (owner actor) when the
/// owner stopped the turn; a claimed one is always quarantined.
pub(crate) fn finish(
    tx: &Transaction<'_>,
    run: &str,
    turn: &str,
    terminal: i64,
    end: TurnEnd,
) -> Result<()> {
    let pending = tx.prepare(
        "SELECT operation,phase FROM steering WHERE run=? AND id=? AND phase IN (?,?) ORDER BY seq",
    )?.query_map(params![run, turn, SteeringPhase::Pending.as_str(), SteeringPhase::Claimed.as_str()], |row| {
        Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?))
    })?.collect::<Result<Vec<_>, _>>()?;
    for (operation, prior) in pending {
        let unclaimed = prior == SteeringPhase::Pending.as_str();
        let (phase, change, actor) = match end {
            TurnEnd::Settled if unclaimed => (
                SteeringPhase::NotDelivered,
                InputChange::NotDeliver {
                    reason: NonDelivery::TurnEnded,
                },
                ActorRef::Engine,
            ),
            TurnEnd::Cancelled if unclaimed => {
                (SteeringPhase::Withdrawn, InputChange::Withdraw, ActorRef::Owner)
            }
            TurnEnd::Settled | TurnEnd::Cancelled => (
                SteeringPhase::Unknown,
                InputChange::Quarantine {
                    fault: UpstreamRefusal::DeliveryUnknown,
                },
                ActorRef::Engine,
            ),
        };
        tx.execute(
            "UPDATE steering SET phase=? WHERE run=? AND id=? AND operation=?",
            params![phase.as_str(), run, turn, operation],
        )?;
        Steering {
            run,
            turn,
            operation: &operation,
        }
        .disposition(tx, terminal, phase, change, actor)?;
    }
    Ok(())
}
