//! A node's durable mailbox is handled by the single journal writer.
//! Queue and wake survive the worker exiting. An interrupt names the active
//! turn and is consumed through its existing control mailbox.

use anyhow::{Result, ensure};
use engine_core::lifecycle::Job as JobLifecycle;
use rusqlite::{Connection, OptionalExtension, Transaction, params};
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
    #[serde(skip_serializing_if = "Option::is_none")]
    from: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    forward_message_seq: Option<i64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    handoff: Option<DeliveredHandoff>,
    #[serde(flatten)]
    standing: crate::review_standing::Standing,
    message: String,
}

#[derive(Serialize)]
struct DeliveredHandoff {
    forwarded_message_seq: i64,
    advisor_message_seq: i64,
    review_seq: i64,
    #[serde(skip_serializing_if = "Option::is_none")]
    evidence: Option<serde_json::Value>,
}

#[derive(Serialize)]
pub(crate) struct PriorAdvice {
    pub(crate) event: i64,
    pub(crate) message: String,
}

/// Maximum characters included in `PendingAdvisorSummary::latest_preview`.
#[cfg_attr(not(test), allow(dead_code))]
const PENDING_ADVISOR_PREVIEW_CHARS_MAX: usize = engine_core::limits::TOOL_PREVIEW_PATH_CHARS_MAX;

/// Concise unread Advisor inbox summary for status views before the recipient's next turn.
#[cfg_attr(not(test), allow(dead_code))]
#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize)]
pub(crate) struct PendingAdvisorSummary {
    pub(crate) pending_advisor_count: u64,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) latest_event: Option<i64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) latest_from: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) latest_preview: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) status_label: Option<String>,
}

#[cfg_attr(not(test), allow(dead_code))]
fn concise_preview(raw: &str, max_chars: usize) -> String {
    let normalized = raw.split_whitespace().collect::<Vec<_>>().join(" ");
    if normalized.chars().count() <= max_chars {
        return normalized;
    }
    let keep = max_chars.saturating_sub(3);
    let mut clipped: String = normalized.chars().take(keep).collect();
    clipped.push_str("...");
    clipped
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
            "SELECT i.seq,i.message,json_extract(e.payload,'$.from'),e.seq,
                json_extract(e.payload,'$.review_seq'),json_extract(e.payload,'$.forward_message_seq'),
                json_extract(e.payload,'$.evidence'),
                COALESCE(json_extract(e.payload,'$.review_seq'),
                    (SELECT r.seq FROM events r
                     WHERE r.run=i.run AND r.kind='advisor.review.finished'
                       AND json_extract(r.payload,'$.message_seq')=i.seq
                       AND json_extract(r.payload,'$.recipient')=i.recipient
                     LIMIT 1))
             FROM inbox i
             LEFT JOIN events e ON e.run=i.run AND e.seq=i.seq AND e.kind='agent.message'
                 AND json_extract(e.payload,'$.to')=i.recipient
             WHERE i.run=? AND i.recipient=? AND i.consumed IS NULL ORDER BY i.seq LIMIT ?",
        )?;
        let rows = stmt
            .query_map(params![self.run, self.id, per_turn], |row| {
                let event = row.get(0)?;
                let review: Option<i64> = row.get(4)?;
                let original: Option<i64> = row.get(5)?;
                let evidence = row
                    .get::<_, Option<String>>(6)?
                    .and_then(|raw| serde_json::from_str::<serde_json::Value>(&raw).ok())
                    .filter(|value| value.as_array().is_some_and(|items| !items.is_empty()));
                let linked_review: Option<i64> = row.get(7)?;
                Ok((
                    linked_review,
                    QueuedMessage {
                        event,
                        standing: crate::review_standing::Standing::default(),
                        message: row.get(1)?,
                        from: row.get(2)?,
                        forward_message_seq: row.get(3)?,
                        handoff: review.zip(original).map(|(review_seq, advisor_message_seq)| {
                            DeliveredHandoff {
                                forwarded_message_seq: event,
                                advisor_message_seq,
                                review_seq,
                                evidence,
                            }
                        }),
                    },
                ))
            })?
            .collect::<Result<Vec<_>, _>>()?;
        let mut current = Vec::with_capacity(rows.len());
        for (linked_review, mut message) in rows {
            if let Some(review_seq) = linked_review
                && !crate::review_handoff::is_paired_review_current(tx, self.run, review_seq)?
            {
                continue;
            }
            message.standing = crate::review_standing::of(tx, self.run, message.event)?;
            current.push(message);
        }
        Ok(current)
    }

    /// Count unread queued Advisor notes waiting in this node's inbox alongside the latest concise
    /// preview so status projections can surface queued advice before the next turn drains it.
    #[cfg_attr(not(test), allow(dead_code))]
    pub(crate) fn pending_advisor_summary(&self, db: &Connection) -> Result<PendingAdvisorSummary> {
        let row: Option<(u64, i64, String, String)> = db
            .query_row(
                "SELECT count(*) OVER (), i.seq, json_extract(e.payload, '$.from'), i.message
                 FROM inbox i
                 JOIN events e ON e.run = i.run AND e.seq = i.seq
                   AND e.kind = 'agent.message'
                   AND json_extract(e.payload, '$.to') = i.recipient
                 WHERE i.run = ?1 AND i.recipient = ?2 AND i.consumed IS NULL
                   AND json_extract(e.payload, '$.from') = 'advisor'
                 ORDER BY i.seq DESC
                 LIMIT 1",
                params![self.run, self.id],
                |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?)),
            )
            .optional()?;
        Ok(match row {
            Some((count, event, from, message)) if count > 0 => PendingAdvisorSummary {
                pending_advisor_count: count,
                latest_event: Some(event),
                latest_from: Some(from),
                latest_preview: Some(concise_preview(&message, PENDING_ADVISOR_PREVIEW_CHARS_MAX)),
                status_label: Some(format!("Advisor note queued ({count})")),
            },
            _ => PendingAdvisorSummary::default(),
        })
    }

    /// The newest Advisor recommendation included in an answered Core provider step.
    /// An inbox reservation or an unanswered step alone does not prove delivery.
    pub(crate) fn last_answered_advice(&self, tx: &Transaction) -> Result<Option<PriorAdvice>> {
        Ok(tx.query_row(
            "SELECT i.seq,i.message FROM inbox i
             JOIN events message ON message.run=i.run AND message.seq=i.seq
             JOIN events delivery ON delivery.run=i.run AND delivery.seq=i.consumed
             WHERE i.run=? AND i.recipient=? AND message.kind='agent.message'
               AND json_extract(message.payload,'$.from')='advisor'
               AND CASE delivery.kind
                   WHEN 'turn.reserved' THEN EXISTS(
                     SELECT 1 FROM turn_steps s WHERE s.run=i.run
                       AND s.turn=json_extract(delivery.payload,'$.id')
                       AND s.step=0 AND s.answered_seq IS NOT NULL)
                   WHEN 'step.requested' THEN EXISTS(
                     SELECT 1 FROM turn_steps s WHERE s.run=i.run
                       AND s.requested_seq=delivery.seq AND s.answered_seq IS NOT NULL)
                   ELSE 0 END
             ORDER BY i.seq DESC LIMIT 1",
            params![self.run, self.id],
            |row| Ok(PriorAdvice { event: row.get(0)?, message: row.get(1)? }),
        ).optional()?)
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
            if self.id == "core" {
                crate::handoff_disposition::record_included(tx, self.run, self.id, message.event, reservation)?;
            }
        }
        Ok(())
    }

    /// The provider paused before `turn` could answer: what the turn took from this mailbox is unread
    /// again, except a recommendation that the turn has already resolved.
    pub(crate) fn give_back(&self, tx: &Transaction, turn: &str) -> Result<()> {
        tx.execute(
            "UPDATE inbox SET consumed=NULL
             WHERE run=?1 AND recipient=?2
               AND consumed IN (SELECT seq FROM jobs WHERE run=?1 AND id=?3
                                UNION ALL SELECT requested_seq FROM turn_steps WHERE run=?1 AND turn=?3)
               AND NOT EXISTS(SELECT 1 FROM events d WHERE d.run=inbox.run AND d.kind=?4
                                AND json_extract(d.payload,'$.message_seq')=inbox.seq)",
            params![self.run, self.id, turn, crate::handoff_disposition::RESOLVED],
        )?;
        Ok(())
    }

    /// Whether a turn took mail from this mailbox after `notice` and then did not complete, so that
    /// nobody has answered it.
    pub(crate) fn lost_since(&self, tx: &Transaction, notice: i64) -> Result<bool> {
        Ok(tx.query_row(
            "SELECT EXISTS(SELECT 1 FROM inbox i JOIN jobs j ON j.run=i.run
               WHERE i.run=?1 AND i.recipient=?2 AND i.consumed>?3 AND j.phase<>?4
                 AND (j.seq=i.consumed OR EXISTS(SELECT 1 FROM turn_steps s
                        WHERE s.run=j.run AND s.turn=j.id AND s.requested_seq=i.consumed)))",
            params![self.run, self.id, notice, crate::turn_actor::JobPhase::Complete.as_str()],
            |row| row.get(0),
        )?)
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
        let max = match crate::review_limit::of(tx, self.run, self.id)? {
            Some(limit) => limit.value,
            None => crate::temper_config::load(tx)?.limits().waiting_wakes_per_node,
        };
        let count = crate::review_limit::waiting(tx, self.run, self.id)?;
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

#[cfg(test)]
mod tests {
    use super::*;

    fn mailbox_db() -> Result<Connection> {
        let db = Connection::open_in_memory()?;
        db.execute_batch(
            "CREATE TABLE inbox(run TEXT NOT NULL, seq INTEGER NOT NULL, recipient TEXT NOT NULL, message TEXT NOT NULL, consumed INTEGER);
             CREATE TABLE events(run TEXT NOT NULL, seq INTEGER NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL);",
        )?;
        Ok(db)
    }

    fn insert_message(db: &Connection, run: &str, seq: i64, from: &str, to: &str, body: &str, consumed: Option<i64>) -> Result<()> {
        db.execute(
            "INSERT INTO events VALUES(?1, ?2, 'agent.message', ?3)",
            params![run, seq, json!({"from": from, "to": to, "text": body}).to_string()],
        )?;
        db.execute(
            "INSERT INTO inbox VALUES(?1, ?2, ?3, ?4, ?5)",
            params![run, seq, to, body, consumed],
        )?;
        Ok(())
    }

    #[test]
    fn pending_advisor_summary_tracks_only_unconsumed_advisor_notes_with_bounded_preview() -> Result<()> {
        let db = mailbox_db()?;
        let core = NodeActor { run: "r1", id: "core" };
        assert_eq!(core.pending_advisor_summary(&db)?, PendingAdvisorSummary::default());

        // Non-advisor unread message, consumed advisor message, and other-run message are excluded.
        insert_message(&db, "r1", 1, "visualizer", "core", "panel ready", None)?;
        insert_message(&db, "r1", 2, "advisor", "core", "already delivered", Some(5))?;
        insert_message(&db, "r2", 3, "advisor", "core", "foreign run note", None)?;
        assert_eq!(core.pending_advisor_summary(&db)?, PendingAdvisorSummary::default());

        insert_message(&db, "r1", 10, "advisor", "core", "Hold promotion pending iron check", None)?;
        let one = core.pending_advisor_summary(&db)?;
        assert_eq!(one.pending_advisor_count, 1);
        assert_eq!(one.latest_event, Some(10));
        assert_eq!(one.latest_from.as_deref(), Some("advisor"));
        assert_eq!(one.latest_preview.as_deref(), Some("Hold promotion pending iron check"));
        assert_eq!(one.status_label.as_deref(), Some("Advisor note queued (1)"));

        let long_note = format!("Hold\n  candidate:\t{}", "x".repeat(PENDING_ADVISOR_PREVIEW_CHARS_MAX + 20));
        insert_message(&db, "r1", 14, "advisor", "core", &long_note, None)?;
        let two = core.pending_advisor_summary(&db)?;
        assert_eq!(two.pending_advisor_count, 2);
        assert_eq!(two.latest_event, Some(14));
        assert_eq!(two.status_label.as_deref(), Some("Advisor note queued (2)"));
        let preview = two.latest_preview.as_deref().unwrap_or_default();
        assert_eq!(preview.chars().count(), PENDING_ADVISOR_PREVIEW_CHARS_MAX);
        assert!(preview.starts_with("Hold candidate: xxx") && preview.ends_with("..."), "{preview}");
        Ok(())
    }
}
