//! `set_settings_apply`: the owner forces a role's compaction boundary (SYN-5244, SUB-631).
//!
//! A held effort change belongs to `effort_policy`. The `pending_settings` table is a legacy
//! drain: runs recorded before the retired provider was removed may hold a change there, and
//! nothing writes new rows.
use crate::domain_refusal::DomainRefusalCode;
use crate::journal::append_explicit;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use crate::turn_actor::JobPhase;
use anyhow::{Result, ensure};
use rusqlite::{OptionalExtension, Transaction, params};
use serde::Serialize;

pub(crate) const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS pending_settings(
    run TEXT,role TEXT,provider TEXT,model TEXT,effort TEXT,seq INTEGER,
    PRIMARY KEY(run,role)
);";

pub(crate) const SETTINGS_QUEUED: &str = "settings.queued";
pub(crate) const SETTINGS_APPLIED: &str = "settings.applied";

/// A held change uses its exact selection. Otherwise a click is bound to the
/// context the owner inspected, never to a later turn, effort or checkpoint.
#[derive(Debug, PartialEq, Eq, serde::Deserialize, Serialize)]
#[serde(untagged, deny_unknown_fields)]
pub enum CompactTarget {
    Effort { turn: String, queued_seq: i64 },
    Context { turn: String, context_seq: i64 },
}

pub(crate) const CHECKPOINT_FORCED: &str = "step.checkpoint_forced";

/// The newest held selection on this route, if it still differs from the live effort.
pub(crate) fn queued_seq(db: &rusqlite::Connection, run: &str) -> Result<Option<i64>> {
    let latest: Option<(i64, String)> = db.query_row(
        "SELECT seq,kind FROM events WHERE run=? AND kind IN (?,?)
         AND json_extract(payload,'$.role')='core' ORDER BY seq DESC LIMIT 1",
        params![run, SETTINGS_QUEUED, SETTINGS_APPLIED],
        |row| Ok((row.get(0)?, row.get(1)?)),
    ).optional()?;
    let Some((seq, kind)) = latest else { return Ok(None) };
    if kind != SETTINGS_QUEUED {
        return Ok(None);
    }
    let (_, profile) = crate::profiles::load_active(db, run)?;
    let provider = profile.assignment(db, run, "core")?.0;
    let outcome = crate::models::selection_outcome(db, run, "core", provider)?;
    Ok((outcome == crate::effort_policy::SettingsOutcome::Queued).then_some(seq))
}

pub(crate) fn forced(db: &rusqlite::Connection, run: &str, turn: &str) -> Result<Option<i64>> {
    let request: Option<(i64, String, i64)> = db.query_row(
        "SELECT e.seq,e.payload,j.seq FROM events e
         JOIN fact_metadata m USING(run,seq) JOIN jobs j ON j.run=m.run AND j.id=m.turn
         WHERE e.run=? AND m.turn=? AND e.kind=?
         AND NOT EXISTS(SELECT 1 FROM turn_step_context c JOIN turn_steps s USING(run,turn,step)
                        WHERE c.run=e.run AND c.turn=m.turn AND c.checkpoint_request=1 AND s.requested_seq>e.seq)
         ORDER BY e.seq DESC LIMIT 1",
        params![run, turn, CHECKPOINT_FORCED],
        |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
    ).optional()?;
    let Some((seq, payload, reservation)) = request else { return Ok(None) };
    let clicked: CompactTarget = serde_json::from_str(&payload)?;
    let current = CompactTarget::current(db, run, turn, reservation)?;
    Ok((clicked == current).then_some(seq))
}

impl CompactTarget {
    pub(crate) fn current(db: &rusqlite::Connection, run: &str, turn: &str, reservation: i64) -> Result<Self> {
        if let Some(queued_seq) = queued_seq(db, run)? {
            return Ok(Self::Effort { turn: turn.to_owned(), queued_seq });
        }
        // Text deltas and tool progress must not invalidate the open inspector.
        // A new recap, selection or checkpoint attempt must invalidate it.
        let changed: Option<i64> = db.query_row(
            "SELECT e.seq FROM events e JOIN fact_metadata m USING(run,seq)
             WHERE e.run=? AND e.seq>? AND (e.kind='context.checkpoint'
               OR (e.kind IN ('settings.queued','settings.applied') AND json_extract(e.payload,'$.role')='core')
               OR (e.kind='step.checkpoint_requested' AND m.turn=?))
             ORDER BY e.seq DESC LIMIT 1",
            params![run, reservation, turn], |row| row.get(0),
        ).optional()?;
        Ok(Self::Context { turn: turn.to_owned(), context_seq: changed.unwrap_or(reservation) })
    }

    fn turn(&self) -> &str {
        match self {
            Self::Effort { turn, .. } | Self::Context { turn, .. } => turn,
        }
    }

    fn revision(&self) -> i64 {
        match self {
            Self::Effort { queued_seq, .. } => *queued_seq,
            Self::Context { context_seq, .. } => *context_seq,
        }
    }

    pub(crate) fn check(&self, db: &rusqlite::Connection, run: &str, active: bool) -> Result<()> {
        let latest: Option<(String, String, i64)> = db.query_row(
            "SELECT j.id,j.phase,j.seq FROM jobs j JOIN turns t USING(run,id)
             WHERE j.run=? AND t.role='core' ORDER BY j.seq DESC LIMIT 1",
            [run], |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
        ).optional()?;
        let count: u32 = db.query_row(
            &format!("SELECT COUNT(*) FROM jobs j JOIN turns t USING(run,id)
                     WHERE j.run=? AND t.role='core' AND j.phase IN ({})", crate::turn_lifecycle::ACTIVE_JOB_PHASES_SQL),
            [run], |row| row.get(0),
        )?;
        let matches = match latest {
            Some((id, phase, reservation)) => {
                let ready = if active {
                    matches!(phase.as_str(), "running" | "awaiting_approval")
                } else {
                    matches!(phase.as_str(), "complete" | "refused" | "cancelled")
                };
                ready && id == self.turn() && *self == Self::current(db, run, &id, reservation)?
            }
            None => false,
        };
        ensure!(
            matches && count == u32::from(active),
            DomainRefusalCode::InvalidCheckpoint.required(Some(run), "current_core_turn_and_context")
        );
        Ok(())
    }

    /// Only a selection the owner saw may change effort at this checkpoint.
    pub(crate) fn apply_idle(&self, tx: &Transaction<'_>, run: &str) -> Result<()> {
        if matches!(self, Self::Effort { .. }) {
            ensure!(
                crate::models::apply_held_effort(tx, run, "core")?.is_some(),
                DomainRefusalCode::InvalidCheckpoint.required(Some(run), "queued_effort_applied")
            );
        }
        Ok(())
    }

    /// The current send is immutable. Request a checkpoint on the next safe step and coalesce repeats.
    pub(crate) fn request(&self, db: &mut rusqlite::Connection, run: &str) -> Result<i64> {
        let tx = db.transaction()?;
        self.check(&tx, run, true)?;
        if let Some(seq) = forced(&tx, run, self.turn())? {
            return Ok(seq);
        }
        let running: Option<i64> = tx.query_row(
            "SELECT s.requested_seq FROM turn_steps s JOIN turn_step_context c USING(run,turn,step)
             WHERE s.run=? AND s.turn=? AND c.checkpoint_request=1
             AND s.step=(SELECT MAX(step) FROM turn_steps WHERE run=s.run AND turn=s.turn)",
            params![run, self.turn()], |row| row.get(0),
        ).optional()?;
        if let Some(seq) = running {
            return Ok(seq);
        }
        let seq = append_explicit(
            &tx, run, CHECKPOINT_FORCED, self.revision(), self,
            FactMetadata {
                actor: ActorRef::Owner,
                cause: CauseRef::Turn(self.turn()),
                subject: SubjectId::Turn(self.turn()),
                turn: Some(self.turn()),
                kind_version: 1,
            },
        )?;
        tx.commit()?;
        Ok(seq)
    }
}

/// Where a queued change takes effect.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Boundary {
    /// An owner-forced boundary through `set_settings_apply`.
    ApplyNow,
}

#[derive(Debug, Serialize)]
pub(crate) struct SettingsApplied<'a> {
    pub(crate) role: &'a str,
    pub(crate) provider: &'a str,
    pub(crate) model: Option<&'a str>,
    pub(crate) effort: Option<&'a str>,
    pub(crate) boundary: Boundary,
    pub(crate) queued_seq: i64,
    pub(crate) applied_at_seq: i64,
}

/// A change waiting for the role's boundary.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub(crate) struct Pending {
    pub(crate) provider: String,
    pub(crate) model: Option<String>,
    pub(crate) effort: Option<String>,
    pub(crate) seq: i64,
}

pub(crate) fn pending(tx: &rusqlite::Connection, run: &str, role: &str) -> Result<Option<Pending>> {
    Ok(tx
        .query_row(
            "SELECT provider,model,effort,seq FROM pending_settings WHERE run=? AND role=?",
            params![run, role],
            |row| {
                Ok(Pending {
                    provider: row.get(0)?,
                    model: row.get(1)?,
                    effort: row.get(2)?,
                    seq: row.get(3)?,
                })
            },
        )
        .optional()?)
}

/// Drop a queued change the owner superseded with a direct selection.
pub(crate) fn clear(tx: &Transaction<'_>, run: &str, role: &str) -> Result<()> {
    tx.execute(
        "DELETE FROM pending_settings WHERE run=? AND role=?",
        params![run, role],
    )?;
    Ok(())
}

/// Apply `change`, already read from the role's queue, and return the
/// `settings.applied` seq.
fn apply_change(
    tx: &Transaction<'_>,
    run: &str,
    role: &str,
    change: &Pending,
    through: i64,
    boundary: Boundary,
) -> Result<i64> {
    crate::models::write_selection(
        tx,
        run,
        role,
        &change.provider,
        change.model.as_deref(),
        change.effort.as_deref(),
    )?;
    let seq = append_explicit(
        tx,
        run,
        SETTINGS_APPLIED,
        through,
        SettingsApplied {
            role,
            provider: &change.provider,
            model: change.model.as_deref(),
            effort: change.effort.as_deref(),
            boundary,
            queued_seq: change.seq,
            applied_at_seq: through,
        },
        FactMetadata {
            actor: ActorRef::Engine,
            cause: CauseRef::System("settings_boundary"),
            subject: SubjectId::Node(role),
            turn: None,
            kind_version: 1,
        },
    )?;
    clear(tx, run, role)?;
    Ok(seq)
}

/// Result of `set_settings_apply` for one role.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum ApplyOutcome {
    /// The role had no queued change.
    NothingQueued,
    /// The queued change applied as `settings.applied` fact `seq`.
    Applied { seq: i64 },
}

/// `set_settings_apply` reply. The wire shape is `{role, seq?, thread_released}`:
/// `seq` is present only when a change applied.
#[derive(Debug, PartialEq, Eq)]
pub(crate) struct ApplyReceipt<'a> {
    pub(crate) role: &'a str,
    pub(crate) outcome: ApplyOutcome,
}

impl Serialize for ApplyReceipt<'_> {
    fn serialize<S: serde::Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        use serde::ser::SerializeStruct;
        match self.outcome {
            ApplyOutcome::NothingQueued => {
                let mut out = serializer.serialize_struct("ApplyReceipt", 2)?;
                out.serialize_field("role", self.role)?;
                out.serialize_field("thread_released", &false)?;
                out.end()
            }
            ApplyOutcome::Applied { seq } => {
                let mut out = serializer.serialize_struct("ApplyReceipt", 3)?;
                out.serialize_field("role", self.role)?;
                out.serialize_field("seq", &seq)?;
                out.serialize_field("thread_released", &false)?;
                out.end()
            }
        }
    }
}

/// `set_settings_apply`: force the role's compaction boundary now and apply
/// its queued change. An idle role is required; a running turn holds the thread.
pub(crate) fn apply_now<'a>(
    db: &mut rusqlite::Connection,
    run: &str,
    role: &'a str,
) -> Result<ApplyReceipt<'a>> {
    ensure!(
        crate::journal::identifier(role),
        DomainRefusalCode::InvalidModelRole.required(Some(run), "model_role_supported")
    );
    let tx = db.transaction()?;
    let active: u64 = tx.query_row(
        "SELECT count(*) FROM jobs j JOIN turns t USING(run,id)
         WHERE j.run=? AND t.role=? AND j.phase IN (?,?)",
        params![
            run,
            role,
            JobPhase::Running.as_str(),
            JobPhase::Stopping.as_str()
        ],
        |row| row.get(0),
    )?;
    ensure!(
        active == 0,
        DomainRefusalCode::SettingsApplyRoleBusy.limit(
            Some(run),
            "settings_apply_active_role_turns_eq",
            0,
            active
        )
    );
    let applied = match pending(&tx, run, role)? {
        Some(change) => Some(apply_change(&tx, run, role, &change, change.seq, Boundary::ApplyNow)?),
        None => crate::models::apply_held_effort(&tx, run, role)?,
    };
    let Some(seq) = applied else {
        return Ok(ApplyReceipt {
            role,
            outcome: ApplyOutcome::NothingQueued,
        });
    };
    tx.commit()?;
    Ok(ApplyReceipt {
        role,
        outcome: ApplyOutcome::Applied { seq },
    })
}

#[cfg(test)]
mod tests {
    use super::{ApplyOutcome, ApplyReceipt};
    use anyhow::Result;

    fn wire(outcome: ApplyOutcome) -> Result<String> {
        Ok(serde_json::to_string(&ApplyReceipt {
            role: "core",
            outcome,
        })?)
    }

    #[test]
    fn apply_receipt_keeps_the_wire_shape() -> Result<()> {
        assert_eq!(
            wire(ApplyOutcome::NothingQueued)?,
            r#"{"role":"core","thread_released":false}"#
        );
        assert_eq!(
            wire(ApplyOutcome::Applied { seq: 7 })?,
            r#"{"role":"core","seq":7,"thread_released":false}"#
        );
        Ok(())
    }
}
