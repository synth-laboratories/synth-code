//! A node's durable mailbox is handled by the single journal writer.
//! Queue and wake survive the worker exiting. An interrupt names the active
//! turn and is consumed through its existing control mailbox.

use anyhow::{Result, ensure};
use engine_core::lifecycle::Job as JobLifecycle;
use engine_core::lifecycle::Wake as WakeLifecycle;
use rusqlite::{Transaction, params};
use serde::Serialize;
use serde_json::json;

use crate::{
    advice::facts::wake_schedule,
    domain_refusal::DomainRefusalCode as Code,
    run_facts::{ActorRef, CauseRef},
};


pub(crate) struct NodeActor<'a> {
    pub(crate) run: &'a str,
    pub(crate) id: &'a str,
}

pub(crate) enum MailboxMessage<'a> {
    Queue { text: &'a str },
    Wake { from: &'a str, text: &'a str },
    Interrupt,
}

#[derive(Serialize)]
pub(crate) struct QueuedMessage {
    event: i64,
    message: String,
}

impl NodeActor<'_> {
    pub(crate) fn deliver(
        &self,
        tx: &Transaction,
        event: i64,
        message: MailboxMessage<'_>,
    ) -> Result<()> {
        match message {
            MailboxMessage::Queue { text } => self.queue(tx, event, text),
            MailboxMessage::Wake { from, text } => self.wake(tx, event, from, text),
            MailboxMessage::Interrupt => self.interrupt(),
        }
    }

    pub(crate) fn pending(&self, tx: &Transaction) -> Result<Vec<QueuedMessage>> {
        let per_turn = crate::temper_config::load(tx)?.limits().messages_per_turn;
        let mut stmt = tx.prepare(
            "SELECT seq,message FROM inbox WHERE run=? AND recipient=? AND consumed IS NULL ORDER BY seq LIMIT ?",
        )?;
        Ok(stmt
            .query_map(params![self.run, self.id, per_turn], |row| {
                Ok(QueuedMessage {
                    event: row.get(0)?,
                    message: row.get(1)?,
                })
            })?
            .collect::<Result<Vec<_>, _>>()?)
    }

    pub(crate) fn consume(
        &self,
        tx: &Transaction,
        reservation: i64,
        pending: &[QueuedMessage],
    ) -> Result<()> {
        for message in pending {
            let changed = tx.execute(
                "UPDATE inbox SET consumed=? WHERE run=? AND recipient=? AND seq=? AND consumed IS NULL",
                params![reservation, self.run, self.id, message.event],
            )?;
            ensure!(changed == 1, "node_mailbox_changed_during_reservation");
        }
        Ok(())
    }

    fn queue(&self, tx: &Transaction, event: i64, text: &str) -> Result<()> {
        let count: u64 = tx.query_row(
            "SELECT count(*) FROM inbox WHERE run=? AND recipient=? AND consumed IS NULL",
            params![self.run, self.id],
            |row| row.get(0),
        )?;
        let max = crate::temper_config::load(tx)?.limits().queued_messages_per_node;
        ensure!(
            count < max,
            Code::AgentMailboxFull.limit(
                Some(self.run),
                "queued_messages_lt",
                max,
                count
            )
        );
        tx.execute(
            "INSERT INTO inbox VALUES(?,?,?,?,NULL)",
            params![self.run, event, self.id, text],
        )?;
        Ok(())
    }

    fn wake(&self, tx: &Transaction, event: i64, from: &str, text: &str) -> Result<()> {
        let count: u64 = tx.query_row(
            "SELECT count(*) FROM module_jobs WHERE run=? AND role=? AND state IN (?,?,?)",
            params![
                self.run,
                self.id,
                JobLifecycle::Ready.phase(),
                JobLifecycle::Paused.phase(),
                WakeLifecycle::Blocked.phase()
            ],
            |row| row.get(0),
        )?;
        let max = crate::temper_config::load(tx)?.limits().waiting_wakes_per_node;
        ensure!(
            count < max,
            Code::AgentMailboxFull.limit(
                Some(self.run),
                "waiting_wakes_lt",
                max,
                count
            )
        );
        let (profile, _) = crate::profiles::load_active(tx, self.run)?;
        let turn = format!("machine-{event}");
        let seq = wake_schedule(
            tx,
            self.run,
            event,
            &turn,
            ActorRef::Agent(from),
            CauseRef::Node(from),
            json!({"origin":"message","id":turn,"role":self.id,"to":self.id,"mode":"wake",
                "goal":text,"source":event,"from":from,"profile":profile}),
        )?;
        tx.execute(
            "INSERT INTO module_jobs VALUES(?,?,?,?,?,?)",
            params![
                self.run,
                turn,
                self.id,
                seq,
                profile,
                JobLifecycle::Ready.phase()
            ],
        )?;
        Ok(())
    }

    /// No retained provider accepts mid-turn steering, so an agent interrupt is
    /// refused typed; the sender re-delivers through `queue` as next-turn input.
    fn interrupt(&self) -> Result<()> {
        Err(Code::TurnNotSteerable
            .required(Some(self.run), "provider_turn_steerable")
            .into())
    }
}
