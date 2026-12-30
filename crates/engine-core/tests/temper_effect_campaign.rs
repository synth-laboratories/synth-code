//! Seeded delivery faults against the production lifecycle and attempt fences.
//! The external ledger is deliberately non-idempotent and survives worker loss.
use engine_core::effect_delivery::{
    Attempt, DispatchOutcome, LookupOutcome, LookupReceipt, ReceiptError, claim_change,
    dispatch_result, lookup_result, operation_id,
};
use engine_core::lifecycle::{Effect, EffectChange, EntityId, Timestamp, UpstreamRefusal};

type Check<T> = Result<T, Box<dyn std::error::Error>>;

#[derive(Default, Debug)]
struct Counts {
    actions: usize,
    transitions: usize,
    lane_recoveries: usize,
    duplicate_receipts: usize,
    lost: usize,
    absent: usize,
    stale: usize,
    foreign: usize,
    applied: usize,
    denied: usize,
    refused: usize,
    pending: usize,
}

struct Lane {
    state: Effect,
    history: Vec<EffectChange>,
    attempt: Attempt,
    previous: Option<Attempt>,
    // Independent receiver state, never derived from the journal.
    applied: Vec<u64>,
    deny: bool,
    refuse: bool,
    rejected: bool,
}

impl Lane {
    fn new(actor: u32, flags: u64) -> Self {
        Self {
            state: Effect::Proposed,
            history: Vec::new(),
            attempt: Attempt {
                operation: operation_id(&EntityId("campaign".into()), 1, actor, b"increment"),
                dispatch_seq: 0,
            },
            previous: None,
            applied: Vec::new(),
            deny: flags % 8 == 0,
            refuse: flags % 8 == 1,
            rejected: false,
        }
    }

    fn commit(&mut self, change: EffectChange) -> Check<()> {
        self.state = self.state.advance(&change)?;
        self.history.push(change);
        Ok(())
    }

    fn recover(&mut self) -> Check<()> {
        self.state = self
            .history
            .iter()
            .try_fold(Effect::Proposed, |s, c| s.advance(c))?;
        if matches!(
            self.state,
            Effect::Dispatching { .. } | Effect::InDoubt { .. }
        ) {
            let query = LookupReceipt {
                attempt: self.attempt.clone(),
                outcome: LookupOutcome::Pending,
            };
            if let Some(change) = lookup_result(&self.state, &self.attempt, &query)? {
                self.commit(change)?;
            }
        }
        Ok(())
    }

    fn crash(&mut self, counts: &mut Counts) -> Check<()> {
        counts.lane_recoveries += 1;
        self.recover()?;
        let first = (self.state.clone(), self.history.len());
        self.recover()?;
        if first != (self.state.clone(), self.history.len()) {
            return Err("recovery did not reach a fixed point".into());
        }
        Ok(())
    }

    fn done(&self) -> bool {
        matches!(
            self.state,
            Effect::Succeeded { .. } | Effect::Refused { .. } | Effect::Denied
        )
    }

    fn check(&self) -> Check<()> {
        if self.applied.len() > 1 || ((self.deny || self.refuse) && !self.applied.is_empty()) {
            return Err("duplicate or unauthorized external increment".into());
        }
        if !matches!(self.state, Effect::Approved | Effect::Claimed { .. })
            && self
                .state
                .advance(&claim_change(&self.state, Timestamp(999), Timestamp(1000)))
                .is_ok()
        {
            return Err("unsafe claim admitted".into());
        }
        if self.done() {
            let correct = match &self.state {
                Effect::Denied => self.deny,
                Effect::Refused { .. } => self.refuse && self.rejected,
                Effect::Succeeded { operation } => {
                    operation == &self.attempt.operation
                        && self.applied == [self.attempt.dispatch_seq]
                }
                _ => false,
            };
            if !correct {
                return Err("terminal contradicted receiver".into());
            }
        }
        Ok(())
    }

    fn reject_late(&self, old: &Attempt) -> Check<()> {
        let late = LookupReceipt {
            attempt: old.clone(),
            outcome: LookupOutcome::Succeeded,
        };
        if !matches!(
            dispatch_result(&self.state, &self.attempt, old, DispatchOutcome::Succeeded),
            Err(ReceiptError::Stale { .. })
        ) || !matches!(
            lookup_result(&self.state, &self.attempt, &late),
            Err(ReceiptError::Stale { .. })
        ) {
            return Err("accepted stale or foreign attempt".into());
        }
        Ok(())
    }

    fn send(&mut self, fault: u64, n: &mut Counts) -> Check<()> {
        // A sibling receipt with the same sequence must also be fenced.
        let foreign = Attempt {
            operation: operation_id(&EntityId("other-run".into()), 1, 0, b"increment"),
            dispatch_seq: self.attempt.dispatch_seq,
        };
        self.reject_late(&foreign)?;
        n.foreign += 1;
        if let Some(old) = &self.previous {
            self.reject_late(old)?;
            n.stale += 1;
        }
        if fault == 0 {
            return self.crash(n);
        }
        let outcome = if self.refuse {
            self.rejected = true;
            DispatchOutcome::Refused(UpstreamRefusal::Rejected)
        } else {
            self.applied.push(self.attempt.dispatch_seq);
            n.applied += 1;
            DispatchOutcome::Succeeded
        };
        if fault < 4 {
            n.lost += 1;
            return self.crash(n);
        }
        self.commit(dispatch_result(
            &self.state,
            &self.attempt,
            &self.attempt,
            outcome,
        )?)
    }

    fn tick(&mut self, time: u64, fault: u64, n: &mut Counts) -> Check<()> {
        if self.done() {
            return self.check();
        }
        n.actions += 1;
        match self.state {
            Effect::Proposed => {
                if self.deny {
                    n.denied += 1;
                    self.commit(EffectChange::Deny)?;
                } else {
                    n.refused += usize::from(self.refuse);
                    self.commit(EffectChange::Approve)?;
                }
            }
            Effect::Approved => self.commit(claim_change(
                &self.state,
                Timestamp(time),
                Timestamp(time + 4),
            ))?,
            Effect::Claimed { lease_until } if time >= lease_until.0 => {
                self.commit(claim_change(
                    &self.state,
                    Timestamp(time),
                    Timestamp(time + 4),
                ))?;
            }
            Effect::Claimed { lease_until } => {
                self.attempt.dispatch_seq = time;
                self.commit(EffectChange::Dispatch {
                    at: Timestamp(time),
                    lease_until,
                    operation: self.attempt.operation.clone(),
                })?;
            }
            Effect::Dispatching { .. } => self.send(fault, n)?,
            Effect::InDoubt { .. } => {
                let outcome = if fault < 3 {
                    n.pending += 1;
                    LookupOutcome::Pending
                } else if !self.applied.is_empty() {
                    LookupOutcome::Succeeded
                } else if self.rejected {
                    LookupOutcome::Refused(UpstreamRefusal::Rejected)
                } else {
                    // The receiver fences this attempt before reporting absence.
                    self.previous = Some(self.attempt.clone());
                    n.absent += 1;
                    LookupOutcome::DefinitelyAbsent
                };
                let receipt = LookupReceipt {
                    attempt: self.attempt.clone(),
                    outcome,
                };
                if let Some(change) = lookup_result(&self.state, &self.attempt, &receipt)? {
                    self.commit(change)?;
                }
            }
            _ => return Err("unexpected delivery phase".into()),
        }
        self.check()
    }
}

fn run(seed: u64, n: &mut Counts) -> Check<()> {
    let mut bits = seed;
    let mut next = || {
        bits = bits
            .wrapping_mul(6364136223846793005)
            .wrapping_add(1442695040888963407);
        bits >> 32
    };
    let mut lanes = [
        Lane::new(0, next()),
        Lane::new(1, next()),
        Lane::new(2, next()),
    ];
    for time in 1..=48 {
        let actor = (next() % 3) as usize;
        lanes[actor].tick(time, next() % 8, n)?;
        if next() % 7 == 0 {
            for lane in &mut lanes {
                lane.crash(n)?;
                lane.check()?;
            }
        }
        if lanes.iter().all(Lane::done) {
            break;
        }
    }
    // No new faults. Every actor runs once per round within the four-tick lease.
    for time in 49..=72 {
        lanes[(time % 3) as usize].tick(time, 7, n)?;
    }
    for lane in &mut lanes {
        lane.crash(n)?;
        lane.check()?;
        if !lane.done() {
            return Err("fair drain failed".into());
        }
        let receipt = LookupReceipt {
            attempt: lane.attempt.clone(),
            outcome: LookupOutcome::Succeeded,
        };
        if !matches!(
            dispatch_result(
                &lane.state,
                &lane.attempt,
                &lane.attempt,
                DispatchOutcome::Succeeded
            ),
            Err(ReceiptError::InvalidPhase { .. })
        ) || !matches!(
            lookup_result(&lane.state, &lane.attempt, &receipt),
            Err(ReceiptError::InvalidPhase { .. })
        ) {
            return Err("terminal attempt accepted a duplicate receipt".into());
        }
        n.duplicate_receipts += 2;
        n.transitions += lane.history.len();
    }
    Ok(())
}

#[test]
fn effect_campaign() -> Check<()> {
    if let Some(value) = std::env::var_os("TEMPER_EFFECT_SEED") {
        let seed = value
            .to_str()
            .ok_or("effect replay seed must be UTF-8")?
            .parse::<u64>()?;
        let mut counts = Counts::default();
        run(seed, &mut counts).map_err(|error| format!("seed={seed} {error}"))?;
        println!("effect replay seed={seed} {counts:?}");
        return Ok(());
    }
    let seeds = match std::env::var("TEMPER_SCALE") {
        Ok(value) if value == "1" => 100_000,
        Ok(value) if value == "million" => 1_000_000,
        Err(std::env::VarError::NotPresent) => 512,
        _ => return Err("expected TEMPER_SCALE=1 or million".into()),
    };
    let mut n = Counts::default();
    for seed in 0..seeds {
        run(seed, &mut n).map_err(|error| format!("seed={seed} {error}"))?;
    }
    println!("effect_campaign seeds={seeds} {n:?}");
    println!(
        concat!(
            "TEMPER_COVERAGE effects {{\"seeds\":{},\"actions\":{},\"transitions\":{},",
            "\"lane_recoveries\":{},\"lost_replies\":{},\"definitive_absences\":{},",
            "\"stale_receipt_pairs\":{},\"foreign_receipt_pairs\":{},\"duplicate_receipts\":{},",
            "\"applied\":{},\"denied\":{},\"refused\":{},\"pending_lookups\":{}}}"
        ),
        seeds,
        n.actions,
        n.transitions,
        n.lane_recoveries,
        n.lost,
        n.absent,
        n.stale,
        n.foreign,
        n.duplicate_receipts,
        n.applied,
        n.denied,
        n.refused,
        n.pending
    );
    assert!(
        n.lost > 0
            && n.stale > 0
            && n.pending > 0
            && n.applied > 0
            && n.denied > 0
            && n.refused > 0
    );
    Ok(())
}

/// Negative controls: the independent oracle must fail even when every journal
/// transition was legal and the receiver or the scheduler alone misbehaves.
#[test]
fn receiver_detects_corruption() -> Check<()> {
    let mut lane = Lane::new(0, 2);
    for time in 1..=4 {
        lane.tick(time, 7, &mut Counts::default())?;
    }
    assert!(lane.done());
    lane.applied.push(lane.attempt.dispatch_seq);
    assert!(lane.check().is_err(), "duplicate was invisible");
    lane.applied.clear();
    assert!(lane.check().is_err(), "lost application was invisible");
    let mut denied = Lane::new(0, 0);
    denied.tick(1, 7, &mut Counts::default())?;
    denied.applied.push(1);
    assert!(denied.check().is_err(), "unauthorized write was invisible");
    Ok(())
}
