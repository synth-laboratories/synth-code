//! Durable source-bound Rex opens. A committed attempt can only be looked up.

use super::{Observation, Refusal, ScopedGrant, SourceView, ViewerLaunch, grant_viewer};
use crate::domain_refusal::DomainRefusalCode as Code;
use crate::journal::{append_explicit, identifier};
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use crate::set_aside::{self, Row, RowKind};
use anyhow::{Context, Result, ensure};
use engine_core::effect_delivery::{
    Attempt, DispatchOutcome, LookupOutcome, LookupReceipt, dispatch_result, lookup_result,
    operation_id,
};
use engine_core::lifecycle::EffectPhase;
use engine_core::lifecycle::{
    Effect, EffectChange, EntityId, OperationId, Timestamp, UpstreamRefusal,
};
use engine_core::view_state::{SourceId, ViewId};
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use std::path::Path;
use std::time::{SystemTime, UNIX_EPOCH};

pub const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS rex_effects(
    run TEXT NOT NULL REFERENCES runs(run), id TEXT NOT NULL,
    origin_seq INTEGER NOT NULL, dispatch_seq INTEGER NOT NULL, cursor INTEGER NOT NULL,
    operation TEXT NOT NULL UNIQUE, target TEXT NOT NULL, phase TEXT NOT NULL,
    block_id TEXT, refusal TEXT,
    PRIMARY KEY(run,id),
    FOREIGN KEY(run,origin_seq) REFERENCES events(run,seq),
    FOREIGN KEY(run,dispatch_seq) REFERENCES events(run,seq)
);";

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct VersionedTarget {
    schema_version: u8,
    target: SourceView,
}

struct Delivery {
    effect_id: String,
    target: SourceView,
    state: Effect,
    cursor: u64,
    attempt: Attempt,
    block_id: Option<String>,
    refusal: Option<Refusal>,
}

#[derive(Serialize)]
pub(crate) struct DeliveryReceipt {
    effect_id: String,
    op_id: OperationId,
    phase: &'static str,
    seq: u64,
    block_id: Option<String>,
    fault: Option<Refusal>,
}

impl Delivery {
    fn into_receipt(self) -> DeliveryReceipt {
        DeliveryReceipt {
            effect_id: self.effect_id,
            op_id: self.attempt.operation,
            phase: self.state.phase(),
            seq: self.cursor,
            block_id: self.block_id,
            fault: self.refusal,
        }
    }
}

#[derive(Serialize)]
pub(crate) struct CloseReceipt<'a> {
    effect_id: &'a str,
    op_id: OperationId,
    #[serde(flatten)]
    observation: Observation,
}

#[derive(Serialize)]
#[serde(untagged)]
enum DeliveryFact<'a> {
    Proposed {
        kind: &'static str,
        source_id: &'a str,
        view_id: &'a str,
        op_id: &'a OperationId,
    },
    Approved {
        op_id: &'a OperationId,
    },
    Claimed {
        op_id: &'a OperationId,
        lease_until: Timestamp,
    },
    Dispatching {
        op_id: &'a OperationId,
    },
    Settled {
        #[serde(skip)]
        kind: SettlementFact,
        op_id: &'a OperationId,
        dispatch_seq: u64,
        block_id: Option<&'a str>,
        fault: Option<Refusal>,
        result: &'static str,
    },
}

enum SettlementFact {
    Reconciled,
    Succeeded,
    Refused,
    InDoubt,
}

impl DeliveryFact<'_> {
    fn journal_kind(&self) -> &'static str {
        match self {
            Self::Proposed { .. } => "effect.proposed",
            Self::Approved { .. } => "effect.approved",
            Self::Claimed { .. } => "effect.claimed",
            Self::Dispatching { .. } => "effect.dispatching",
            Self::Settled { kind, .. } => match kind {
                SettlementFact::Reconciled => "effect.reconciled",
                SettlementFact::Succeeded => "effect.succeeded",
                SettlementFact::Refused => "effect.refused",
                SettlementFact::InDoubt => "effect.in_doubt",
            },
        }
    }
}

pub(crate) fn open(
    database: &mut Connection,
    state_directory: &Path,
    run: &str,
    effect_id: &str,
    target: SourceView,
    activate: impl FnOnce(&mut Connection, ScopedGrant<'_>) -> Result<()>,
    notify: &impl Fn(),
) -> Result<Step> {
    ensure!(
        identifier(effect_id),
        Code::RexEffectIdInvalid.required(Some(run), "valid_effect_id")
    );
    target.validate().map_err(|_| {
        Code::RexTargetInvalid.required(Some(run), "explicit_session_block_and_label")
    })?;
    if let Some(prior) = read(database, run, effect_id)? {
        ensure!(
            prior.target == target,
            Code::RexEffectIdentityConflict.required(Some(run), "immutable_effect_target")
        );
        return Ok(reconcile(run, prior));
    }
    let source = SourceId::try_from(target.source_id.clone()).map_err(anyhow::Error::msg)?;
    let view = ViewId::try_from(target.view_id.clone()).map_err(anyhow::Error::msg)?;
    crate::surface::require_rex_view(database, run, &source, &view)?;
    let tx = database.transaction()?;
    let occupied: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM effects WHERE run=? AND id=?)",
        params![run, effect_id],
        |row| row.get(0),
    )?;
    ensure!(
        !occupied,
        Code::RexEffectIdentityConflict.required(Some(run), "immutable_effect_target")
    );

    let origin: u64 = tx.query_row(
        "SELECT COALESCE(MAX(seq),0)+1 FROM events WHERE run=?",
        [run],
        |row| row.get(0),
    )?;
    let request = VersionedTarget {
        schema_version: 1,
        target,
    };
    let canonical = serde_json::to_string(&request)?;
    let identity = serde_json::to_vec(&(effect_id, &request))?;
    let operation = operation_id(&EntityId(run.to_owned()), origin, 0, &identity);
    let proposal = append(
        &tx,
        run,
        effect_id,
        1,
        DeliveryFact::Proposed {
            kind: "rex_open",
            source_id: &request.target.source_id,
            view_id: &request.target.view_id,
            op_id: &operation,
        },
        ActorRef::Owner,
    )?;
    ensure!(proposal == origin, "rex_proposal_sequence_changed");
    let approved = Effect::Proposed.advance(&EffectChange::Approve)?;
    let approval = append(
        &tx,
        run,
        effect_id,
        proposal,
        DeliveryFact::Approved { op_id: &operation },
        ActorRef::Owner,
    )?;
    let at = u64::try_from(SystemTime::now().duration_since(UNIX_EPOCH)?.as_millis())?;
    let at = Timestamp(at);
    let lease = Timestamp(at.0.checked_add(30_000).context("rex_lease_overflow")?);
    let claimed = approved.advance(&EffectChange::Claim {
        at,
        lease_until: lease,
    })?;
    let claim = append(
        &tx,
        run,
        effect_id,
        approval,
        DeliveryFact::Claimed {
            op_id: &operation,
            lease_until: lease,
        },
        ActorRef::Engine,
    )?;
    let dispatching = claimed.advance(&EffectChange::Dispatch {
        at,
        lease_until: lease,
        operation: operation.clone(),
    })?;
    let dispatch_seq = append(
        &tx,
        run,
        effect_id,
        claim,
        DeliveryFact::Dispatching { op_id: &operation },
        ActorRef::Engine,
    )?;
    tx.execute(
        "INSERT INTO rex_effects(run,id,origin_seq,dispatch_seq,cursor,operation,target,phase)
         VALUES(?,?,?,?,?,?,?,?)",
        params![
            run,
            effect_id,
            origin,
            dispatch_seq,
            dispatch_seq,
            operation.0,
            canonical,
            dispatching.phase()
        ],
    )?;
    tx.commit()?;
    notify();

    let attempt = Attempt {
        operation,
        dispatch_seq,
    };
    let prior = Delivery {
        target: request.target,
        effect_id: effect_id.to_owned(),
        state: dispatching,
        cursor: dispatch_seq,
        attempt,
        block_id: None,
        refusal: None,
    };
    // The grant's key file and viewer row are written on the writer, after the dispatch
    // commit and before any Rex invocation. A refusal here settles without calling Rex.
    let viewer = grant_viewer(
        |grant| activate(database, grant),
        state_directory,
        run,
        &prior.target,
        &prior.attempt,
    );
    match viewer {
        Ok(viewer) => Ok(Step::Observe(Box::new(Pending {
            run: run.to_owned(),
            prior,
            probe: Probe::Open(viewer),
        }))),
        Err(error) => {
            eprintln!("rex_viewer_grant_refused run={run} effect={effect_id} error={error:#}");
            let refused = Observation::Refused {
                fault: Refusal::RexViewerGrantFailed,
            };
            settle(database, run, prior, refused, false, notify).map(Step::Settled)
        }
    }
}

/// The writer's answer to a Rex command: either already settled, or one Rex probe that a
/// blocking effect worker must observe before the writer can settle it.
pub(crate) enum Step {
    Settled(DeliveryReceipt),
    Observe(Box<Pending>),
}

enum Probe {
    Open(ViewerLaunch),
    Lookup,
}

/// A committed Dispatching or InDoubt attempt awaiting one Rex observation.
pub(crate) struct Pending {
    run: String,
    prior: Delivery,
    probe: Probe,
}

/// The settlement of an observation against the effect's current committed state.
pub(crate) enum Settled {
    Committed(DeliveryReceipt),
    /// The effect left the observed attempt before the observation arrived. Nothing is
    /// committed; the caller receives the current receipt.
    Superseded(DeliveryReceipt),
}

impl Pending {
    pub(crate) fn run(&self) -> &str {
        &self.run
    }

    /// Worker side: runs only the Rex child. Never touches the journal.
    pub(crate) fn observe(&self) -> Result<Observation> {
        match &self.probe {
            Probe::Open(viewer) => super::open(&self.prior.target, viewer, &self.prior.attempt),
            Probe::Lookup => super::lookup(
                &self.prior.target,
                &self.prior.attempt,
                self.prior.block_id.as_deref(),
            ),
        }
    }

    /// Writer side: validates the observation against the current committed attempt.
    pub(crate) fn settle(
        self,
        database: &mut Connection,
        observed: Observation,
        notify: &impl Fn(),
    ) -> Result<Settled> {
        let current = read(database, &self.run, &self.prior.effect_id)?
            .ok_or_else(|| Code::UnknownRexEffect.required(Some(&self.run), "rex_effect_exists"))?;
        if current.cursor != self.prior.cursor
            || current.attempt != self.prior.attempt
            || current.state != self.prior.state
        {
            eprintln!(
                "rex_observation_superseded run={} effect={} observed_cursor={} current_cursor={}",
                self.run, self.prior.effect_id, self.prior.cursor, current.cursor
            );
            return Ok(Settled::Superseded(current.into_receipt()));
        }
        let from_lookup = matches!(self.probe, Probe::Lookup);
        settle(database, &self.run, current, observed, from_lookup, notify).map(Settled::Committed)
    }

    /// Writer side, when no worker could start. An open never reached Rex and is refused;
    /// a lookup commits nothing and reports the cause.
    pub(crate) fn refuse_unperformed(
        self,
        database: &mut Connection,
        cause: anyhow::Error,
        notify: &impl Fn(),
    ) -> Result<Settled> {
        match self.probe {
            Probe::Open(_) => {
                eprintln!(
                    "rex_open_unperformed run={} effect={} error={cause:#}",
                    self.run, self.prior.effect_id
                );
                let refused = Observation::Refused {
                    fault: Refusal::EffectWorkerUnavailable,
                };
                self.settle(database, refused, notify)
            }
            Probe::Lookup => Err(cause),
        }
    }
}

impl Settled {
    pub(crate) fn into_receipt(self) -> DeliveryReceipt {
        match self {
            Self::Committed(receipt) | Self::Superseded(receipt) => receipt,
        }
    }
}

pub(crate) fn lookup(database: &Connection, run: &str, effect_id: &str) -> Result<Step> {
    let prior = read(database, run, effect_id)?
        .ok_or_else(|| Code::UnknownRexEffect.required(Some(run), "rex_effect_exists"))?;
    Ok(reconcile(run, prior))
}

pub(crate) fn close<'a>(
    database: &Connection,
    run: &str,
    effect_id: &'a str,
) -> Result<CloseReceipt<'a>> {
    let prior = read(database, run, effect_id)?
        .ok_or_else(|| Code::UnknownRexEffect.required(Some(run), "rex_effect_exists"))?;
    Ok(CloseReceipt {
        effect_id,
        op_id: prior.attempt.operation,
        observation: super::close(),
    })
}

/// Lookup after restart follows only armed attempts. Discovery never starts Rex.
pub(crate) fn recover(database: &mut Connection) -> Result<()> {
    const PAGE: u32 = 32;
    let mut after = (String::new(), String::new());
    loop {
        let page = database
            .prepare(
                "SELECT run,id FROM rex_effects WHERE phase IN (?4,?5)
             AND (run,id)>(?1,?2) ORDER BY run,id LIMIT ?3",
            )?
            .query_map(
                params![
                    after.0,
                    after.1,
                    PAGE,
                    EffectPhase::Dispatching.as_str(),
                    EffectPhase::InDoubt.as_str()
                ],
                |row| Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?)),
            )?
            .collect::<Result<Vec<_>, _>>()?;
        if page.is_empty() {
            return Ok(());
        }
        for (run, id) in page {
            set_aside::guard_startup(database, Row::new(RowKind::RexEffect, &run, &id), |db| {
                let step = crate::effect_worker::Step::rex(lookup(db, &run, &id)?);
                crate::effect_worker::settle_inline(db, step, &|| {}).map(|_| ())
            })?;
            after = (run, id);
        }
    }
}

fn reconcile(run: &str, prior: Delivery) -> Step {
    match prior.state {
        Effect::Dispatching { .. } | Effect::InDoubt { .. } => Step::Observe(Box::new(Pending {
            run: run.to_owned(),
            prior,
            probe: Probe::Lookup,
        })),
        _ => Step::Settled(prior.into_receipt()),
    }
}

fn settle(
    database: &mut Connection,
    run: &str,
    mut previous: Delivery,
    observed: Observation,
    from_lookup: bool,
    notify: &impl Fn(),
) -> Result<DeliveryReceipt> {
    let attempt = &previous.attempt;
    let change = if from_lookup {
        let outcome = match observed {
            Observation::Succeeded { .. } => LookupOutcome::Succeeded,
            Observation::InDoubt => LookupOutcome::Pending,
            Observation::Refused { .. } => LookupOutcome::Refused(UpstreamRefusal::Rejected),
        };
        lookup_result(
            &previous.state,
            attempt,
            &LookupReceipt {
                attempt: attempt.clone(),
                outcome,
            },
        )?
    } else {
        let outcome = match observed {
            Observation::Succeeded { .. } => DispatchOutcome::Succeeded,
            Observation::InDoubt => DispatchOutcome::InDoubt,
            Observation::Refused { .. } => DispatchOutcome::Refused(UpstreamRefusal::Rejected),
        };
        Some(dispatch_result(&previous.state, attempt, attempt, outcome)?)
    };
    let Some(change) = change else {
        return Ok(previous.into_receipt());
    };
    let next = previous.state.advance(&change)?;
    let kind = match &change {
        EffectChange::LookupSucceeded { .. } | EffectChange::LookupRefused { .. } => {
            SettlementFact::Reconciled
        }
        EffectChange::Succeed { .. } => SettlementFact::Succeeded,
        EffectChange::Refuse { .. } => SettlementFact::Refused,
        EffectChange::MarkInDoubt { .. } => SettlementFact::InDoubt,
        _ => anyhow::bail!("invalid_rex_settlement_change"),
    };
    let (block_id, refusal) = match observed {
        Observation::Succeeded { block_id } => (Some(block_id), None),
        Observation::InDoubt => (None, None),
        Observation::Refused { fault } => (None, Some(fault)),
    };
    let refusal_json = refusal
        .map(|fault| serde_json::to_string(&fault))
        .transpose()?;
    let tx = database.transaction()?;
    let cursor = append(
        &tx,
        run,
        &previous.effect_id,
        previous.cursor,
        DeliveryFact::Settled {
            kind,
            op_id: &attempt.operation,
            dispatch_seq: attempt.dispatch_seq,
            block_id: block_id.as_deref(),
            fault: refusal,
            result: next.phase(),
        },
        ActorRef::Engine,
    )?;
    ensure!(
        tx.execute(
            "UPDATE rex_effects SET cursor=?,phase=?,block_id=?,refusal=?
         WHERE run=? AND id=? AND cursor=? AND dispatch_seq=?",
            params![
                cursor,
                next.phase(),
                block_id,
                refusal_json,
                run,
                previous.effect_id,
                previous.cursor,
                attempt.dispatch_seq
            ],
        )? == 1,
        "rex_effect_cursor_changed"
    );
    tx.commit()?;
    notify();
    previous.state = next;
    previous.cursor = cursor;
    previous.block_id = block_id;
    previous.refusal = refusal;
    Ok(previous.into_receipt())
}

fn read(database: &Connection, run: &str, id: &str) -> Result<Option<Delivery>> {
    let row = database
        .query_row(
            "SELECT target,operation,origin_seq,dispatch_seq,cursor,phase,block_id,refusal
         FROM rex_effects WHERE run=? AND id=?",
            params![run, id],
            |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    row.get::<_, String>(1)?,
                    row.get::<_, u64>(2)?,
                    row.get::<_, u64>(3)?,
                    row.get::<_, u64>(4)?,
                    row.get::<_, String>(5)?,
                    row.get::<_, Option<String>>(6)?,
                    row.get::<_, Option<String>>(7)?,
                ))
            },
        )
        .optional()?;
    let Some((target, operation, origin, dispatch_seq, cursor, phase, block_id, refusal)) = row
    else {
        return Ok(None);
    };
    let target: VersionedTarget = serde_json::from_str(&target)?;
    ensure!(target.schema_version == 1, "invalid_rex_target_version");
    let identity = serde_json::to_vec(&(id, &target))?;
    let expected = operation_id(&EntityId(run.to_owned()), origin, 0, &identity);
    ensure!(operation == expected.0, "rex_effect_identity_mismatch");
    let operation = OperationId(operation);
    let state = match phase.as_str() {
        "dispatching" => Effect::Dispatching {
            operation: operation.clone(),
        },
        "in_doubt" => Effect::InDoubt {
            operation: operation.clone(),
        },
        "succeeded" => Effect::Succeeded {
            operation: operation.clone(),
        },
        "refused" => Effect::Refused {
            operation: operation.clone(),
            fault: UpstreamRefusal::Rejected,
        },
        _ => anyhow::bail!("invalid_rex_effect_phase"),
    };
    Ok(Some(Delivery {
        effect_id: id.to_owned(),
        target: target.target,
        state,
        cursor,
        attempt: Attempt {
            operation,
            dispatch_seq,
        },
        block_id,
        refusal: refusal.as_deref().map(serde_json::from_str).transpose()?,
    }))
}

fn append(
    tx: &Transaction,
    run: &str,
    id: &str,
    cause: u64,
    fact: DeliveryFact<'_>,
    actor: ActorRef<'_>,
) -> Result<u64> {
    #[derive(Serialize)]
    struct JournalPayload<'a> {
        effect: &'a str,
        #[serde(flatten)]
        fact: DeliveryFact<'a>,
    }

    let kind = fact.journal_kind();
    let cause_ref = if matches!(fact, DeliveryFact::Proposed { .. }) {
        CauseRef::System("owner_rex_view")
    } else {
        CauseRef::Effect(id)
    };
    let payload = serde_json::to_value(JournalPayload { effect: id, fact })?;
    Ok(u64::try_from(append_explicit(
        tx,
        run,
        kind,
        i64::try_from(cause)?,
        payload,
        FactMetadata {
            actor,
            cause: cause_ref,
            subject: SubjectId::Effect(id),
            turn: None,
            kind_version: 1,
        },
    )?)?)
}
