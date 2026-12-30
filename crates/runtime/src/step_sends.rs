//! How often one model step was sent, over restarts: the bound for asking again after a lost answer.
//!
//! The count is committed before each send, so a runtime that dies in between has counted a send that
//! may have been charged. A send that is known to have reached no model is taken back.

use anyhow::{Context, Result};
use engine_core::limits::PROVIDER_GATEWAY_ADMISSION_ATTEMPTS;
use rusqlite::{Transaction, params};

use crate::journal_actor::Journal;
use crate::roles::DispatchProvider;
use crate::step_loop::StepJournal;

/// An idempotency key names one step of one turn in one journal (`StepKey::identity`).
pub(crate) const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS step_sends(
    run TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    sends INTEGER NOT NULL CHECK(sends >= 0),
    fresh_keys INTEGER NOT NULL CHECK(fresh_keys >= 0),
    PRIMARY KEY(run,idempotency_key)
);";

const SENDS_MAX: u32 = PROVIDER_GATEWAY_ADMISSION_ATTEMPTS as u32;

/// How often PROVIDER may be sent one step whose earlier answer is unknown.
const fn bound(provider: DispatchProvider) -> u32 {
    if provider.finds_steps_by_key() { SENDS_MAX } else { 1 }
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
struct Sent {
    sends: u32,
    /// How often the step went on under a new key, because the service had lost the answer to the last one.
    fresh_keys: u32,
}

impl Sent {
    /// The next send, or None when BOUND is used up.
    fn next(self, fresh_key: bool, bound: u32) -> Option<Self> {
        (self.sends < bound)
            .then(|| Self { sends: self.sends + 1, fresh_keys: self.fresh_keys + u32::from(fresh_key) })
    }
}

/// The sends of one step. Without a journal (a transport that is not a turn's) they count in this process.
pub(crate) struct StepSends {
    journal: Option<(Journal, String)>,
    key: String,
    bound: u32,
    sent: Sent,
}

impl StepSends {
    pub(crate) fn of(journal: Option<(Journal, String)>, idempotency_key: &str, provider: DispatchProvider) -> Self {
        Self { journal, key: idempotency_key.to_owned(), bound: bound(provider), sent: Sent::default() }
    }

    pub(crate) const fn sends(&self) -> u32 {
        self.sent.sends
    }

    pub(crate) const fn fresh_keys(&self) -> u32 {
        self.sent.fresh_keys
    }

    pub(crate) const fn used_up(&self) -> bool {
        self.sent.sends >= self.bound
    }

    /// Count a send before it is made. False: the bound is used up, and nothing may be sent.
    pub(crate) async fn begin(&mut self, fresh_key: bool) -> Result<bool> {
        let next = match &self.journal {
            None => self.sent.next(fresh_key, self.bound),
            Some((journal, run)) => {
                let (run, key, bound) = (run.clone(), self.key.clone(), self.bound);
                journal
                    .transact(move |db| {
                        let tx = db.transaction()?;
                        let next = read(&tx, &run, &key)?.next(fresh_key, bound);
                        if let Some(next) = next {
                            write(&tx, &run, &key, next)?;
                        }
                        tx.commit()?;
                        Ok(next)
                    })
                    .await
                    .context("step_send_count")?
            }
        };
        if let Some(next) = next {
            self.sent = next;
        }
        Ok(next.is_some())
    }

    /// The last send reached no model.
    pub(crate) async fn take_back(&mut self) -> Result<()> {
        self.sent.sends = self.sent.sends.saturating_sub(1);
        let Some((journal, run)) = &self.journal else {
            return Ok(());
        };
        let (run, key, sent) = (run.clone(), self.key.clone(), self.sent);
        journal
            .transact(move |db| {
                let tx = db.transaction()?;
                write(&tx, &run, &key, sent)?;
                Ok(tx.commit()?)
            })
            .await
            .context("step_send_take_back")
    }
}

fn read(tx: &Transaction<'_>, run: &str, key: &str) -> Result<Sent> {
    use rusqlite::OptionalExtension;
    Ok(tx
        .query_row(
            "SELECT sends,fresh_keys FROM step_sends WHERE run=?1 AND idempotency_key=?2",
            params![run, key],
            |row| Ok(Sent { sends: row.get(0)?, fresh_keys: row.get(1)? }),
        )
        .optional()?
        .unwrap_or_default())
}

fn write(tx: &Transaction<'_>, run: &str, key: &str, sent: Sent) -> Result<()> {
    tx.execute(
        "INSERT INTO step_sends(run,idempotency_key,sends,fresh_keys) VALUES(?1,?2,?3,?4)
         ON CONFLICT(run,idempotency_key) DO UPDATE SET sends=excluded.sends,fresh_keys=excluded.fresh_keys",
        params![run, key, sent.sends, sent.fresh_keys],
    )?;
    Ok(())
}

/// The sends of TURN beyond the first of each step: calls whose answer was lost and has no count.
/// None when each step was sent once.
pub(crate) fn repeated(tx: &Transaction<'_>, run: &str, turn: &str) -> Result<Option<u32>> {
    let repeated: u32 = tx.query_row(
        "SELECT coalesce(sum(max(c.sends-1,0)),0) FROM turn_steps s
         JOIN step_sends c ON c.run=s.run AND c.idempotency_key=s.idempotency_key
         WHERE s.run=?1 AND s.turn=?2",
        params![run, turn],
        |row| row.get(0),
    )?;
    Ok((repeated > 0).then_some(repeated))
}
