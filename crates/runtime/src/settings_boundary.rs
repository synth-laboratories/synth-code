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
