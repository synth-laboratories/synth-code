//! Owner and agent steering is pinned to the existing provider turn.
use super::SteeringPhase;
use crate::input_queue::TurnEnd;
use crate::journal::append_explicit;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use anyhow::{Result, ensure};
use engine_core::EntityId;
use engine_core::lifecycle::{Input, InputChange, NonDelivery, UpstreamRefusal};
use rusqlite::{OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use serde_json::json;

use crate::turn_actor::Steering as SteeringControl;

pub(crate) struct Steering<'a> {
    pub(crate) run: &'a str,
    pub(crate) turn: &'a str,
    pub(crate) operation: &'a str,
}

/// Who wrote a steering control or an input. An agent of the run queues its messages instead. An agent outside
/// it, connected to the session's MCP server, writes for the owner but does not speak as them.
#[derive(Clone, Copy, Debug, Default, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Author {
    #[default]
    Owner,
    OutsideAgent,
}

impl Author {
    /// What a journaled input names as its `sender`: nothing where the owner wrote it.
    pub(crate) fn other_than_owner(self) -> Option<Self> {
        (self != Self::Owner).then_some(self)
    }
}

impl Steering<'_> {
    pub(crate) fn queue(
        &self, tx: &Transaction<'_>, source: i64, target: &str, text: &str, author: Author,
    ) -> Result<i64> {
        self.queue_with_phase(tx, source, target, text, author, SteeringPhase::Pending)
    }

    pub(super) fn queue_for_step(
        &self, tx: &Transaction<'_>, source: i64, target: &str, text: &str, author: Author,
    ) -> Result<i64> {
        self.queue_with_phase(tx, source, target, text, author, SteeringPhase::StepPending)
    }

    fn queue_with_phase(
        &self,
        tx: &Transaction<'_>,
        source: i64,
        target: &str,
        text: &str,
        author: Author,
        phase: SteeringPhase,
    ) -> Result<i64> {
        let input = self.input_id();
        let queued = Input::Received.advance(&InputChange::Queue)?;
        let mut payload = json!({
            "id":input,"from":"owner","target":target,"parts":[{"type":"text","text":text}],
            "expected_turn_id":self.turn,"operation":self.operation,"delivery":"turn_only",
        });
        if let Some(sender) = author.other_than_owner() {
            payload["sender"] = json!(sender);
        }
        if phase == SteeringPhase::StepPending {
            payload["owner_steering"] = json!(crate::step_steering::CAPABILITY);
        }
        let received = self.append(
            tx,
            source,
            &input,
            "input.received",
            ActorRef::Owner,
            payload,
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
                phase.as_str()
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
    claim_with_phase(tx, run, turn, SteeringPhase::Pending, SteeringPhase::Claimed, None)
}

pub(crate) fn claim_for_step(
    tx: &Transaction<'_>, run: &str, turn: &str, reservation: i64,
) -> Result<Option<SteeringControl>> {
    claim_with_phase(
        tx, run, turn, SteeringPhase::StepPending, SteeringPhase::StepClaimed, Some(reservation),
    )
}

fn claim_with_phase(
    tx: &Transaction<'_>, run: &str, turn: &str,
    pending: SteeringPhase, claimed: SteeringPhase, reservation: Option<i64>,
) -> Result<Option<SteeringControl>> {
    let row = tx.query_row(
        "SELECT s.operation,s.message,s.seq FROM steering s
         JOIN events e ON e.run=s.run AND e.seq=s.seq
         WHERE s.run=?1 AND s.id=?2 AND s.phase=?3
           AND (?4 IS NULL OR (e.cause=?4 AND e.kind='input.received'
               AND json_extract(e.payload,'$.from')='owner'
               AND json_extract(e.payload,'$.expected_turn_id')=s.id
               AND json_extract(e.payload,'$.operation')=s.operation
               AND json_extract(e.payload,'$.target')=(SELECT t.role FROM turns t WHERE t.run=s.run AND t.id=s.id)
               AND json_extract(e.payload,'$.parts[0].text')=s.message
               AND EXISTS(SELECT 1 FROM fact_metadata m WHERE m.run=e.run AND m.seq=e.seq
                 AND json_extract(m.actor,'$.kind')='owner')))
         ORDER BY s.seq LIMIT 1",
        params![run, turn, pending.as_str(), reservation],
        |row| Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?, row.get::<_, i64>(2)?)),
    ).optional()?;
    let Some((operation, message, received)) = row else {
        return Ok(None);
    };
    tx.execute(
        "UPDATE steering SET phase=? WHERE run=? AND id=? AND operation=? AND phase=?",
        params![
            claimed.as_str(),
            run,
            turn,
            operation,
            pending.as_str()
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

/// Settle only a step-owned claim, using the admitted provider answer as its cause.
pub(crate) fn acknowledge_step(
    tx: &Transaction<'_>, run: &str, turn: &str, operation: &str, answered_seq: i64,
) -> Result<()> {
    let provider: String = tx.query_row(
        "SELECT provider FROM jobs WHERE run=? AND id=?",
        params![run, turn],
        |row| row.get(0),
    )?;
    let changed = tx.execute(
        "UPDATE steering SET phase=? WHERE run=? AND id=? AND operation=? AND phase=?",
        params![
            SteeringPhase::Delivered.as_str(), run, turn, operation,
            SteeringPhase::StepClaimed.as_str(),
        ],
    )?;
    ensure!(changed == 1, "owner_step_steering_claim_changed_before_ack");
    if crate::input_queue::acknowledge_steer(tx, run, turn, operation, true)? {
        return Ok(());
    }
    Steering { run, turn, operation }.disposition(
        tx, answered_seq, SteeringPhase::Delivered,
        InputChange::Steer { turn: EntityId(turn.into()) }, ActorRef::Provider(&provider),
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
        "SELECT operation,phase FROM steering WHERE run=? AND id=? AND phase IN (?,?,?,?) ORDER BY seq",
    )?.query_map(params![
        run, turn, SteeringPhase::Pending.as_str(), SteeringPhase::Claimed.as_str(),
        SteeringPhase::StepPending.as_str(), SteeringPhase::StepClaimed.as_str(),
    ], |row| {
        Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?))
    })?.collect::<Result<Vec<_>, _>>()?;
    for (operation, prior) in pending {
        let unclaimed = prior == SteeringPhase::Pending.as_str()
            || prior == SteeringPhase::StepPending.as_str();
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
        // `input_queue::turn_finished` says what became of a message of the queue.
        if operation.starts_with(crate::input_queue::STEER_OPERATION_PREFIX) {
            continue;
        }
        Steering {
            run,
            turn,
            operation: &operation,
        }
        .disposition(tx, terminal, phase, change, actor)?;
    }
    Ok(())
}
