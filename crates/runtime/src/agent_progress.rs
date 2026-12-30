//! What a reconnected client cannot learn from a short history page: when and how an agent's latest
//! turn ended, the tokens it recorded, and whether its latest message to Core was delivered.
//!
//! Only times, counts, sequence numbers and the typed ending cross this boundary, never message text.
use anyhow::Result;
use rusqlite::{Connection, OptionalExtension, params};
use serde::Serialize;

use crate::{turn_facts::Outcome, worker_stall::OpenStall};

#[derive(Debug, Default, PartialEq, Eq, Serialize)]
pub(crate) struct AgentProgress {
    finished_at: Option<String>,
    /// The phase says only `cancelled`; this says why. `None`: the turn is open, or its journal was
    /// written by a version whose ending this one does not know.
    outcome: Option<Outcome>,
    /// `turn.finished` usage. `None` means the provider reported none; it is never zero.
    input_tokens: Option<u64>,
    output_tokens: Option<u64>,
    /// Calls sent again after a lost answer, which no token count includes.
    repeated_calls: Option<u32>,
    handoff: Option<Handoff>,
    /// The running turn fell silent and has given no sign since. Read by `state_view::agent_snapshot`.
    pub(crate) stall: Option<OpenStall>,
}

/// An agent's latest message to Core. `delivered` is Core's own request that carried it; what Core
/// then did with it is not known here.
#[derive(Debug, PartialEq, Eq, Serialize)]
struct Handoff {
    seq: u64,
    delivered: bool,
}

pub(crate) fn read(db: &Connection, run: &str, cursor: u64, role: &str, turn: &str) -> Result<AgentProgress> {
    let finished = db
        .prepare_cached(
            "SELECT clock.at,json_extract(e.payload,'$.usage.input_tokens'),
                    json_extract(e.payload,'$.usage.output_tokens'),
                    json_extract(e.payload,'$.outcome'),json_extract(e.payload,'$.repeated_calls')
             FROM fact_metadata f JOIN events e USING(run,seq)
             LEFT JOIN event_time clock USING(run,seq)
             WHERE f.run=?1 AND f.turn=?2 AND f.seq<=?3 AND e.kind='turn.finished'
             ORDER BY f.seq DESC LIMIT 1",
        )?
        .query_row(params![run, turn, cursor], |row| {
            let outcome: Option<String> = row.get(3)?;
            Ok(AgentProgress {
                finished_at: row.get(0)?,
                outcome: outcome.and_then(|recorded| serde_json::from_str(&recorded).ok()),
                input_tokens: row.get(1)?,
                output_tokens: row.get(2)?,
                repeated_calls: row.get(4)?,
                handoff: None,
                stall: None,
            })
        })
        .optional()?;
    let handoff = db
        .prepare_cached(
            "SELECT i.seq,i.consumed IS NOT NULL AND i.consumed<=?3
             FROM inbox i JOIN events e USING(run,seq)
             WHERE i.run=?1 AND i.recipient='core' AND i.seq<=?3 AND e.kind='agent.message'
               AND json_extract(e.payload,'$.from')=?2
             ORDER BY i.seq DESC LIMIT 1",
        )?
        .query_row(params![run, role, cursor], |row| {
            Ok(Handoff { seq: row.get(0)?, delivered: row.get(1)? })
        })
        .optional()?;
    Ok(AgentProgress { handoff, ..finished.unwrap_or_default() })
}

#[cfg(test)]
mod tests {
    use super::{AgentProgress, Handoff, read};
    use crate::turn_facts::Outcome;
    use anyhow::Result;
    use engine_core::lifecycle::CancelReason;
    use rusqlite::Connection;

    #[test]
    fn progress_reports_the_recorded_turn_and_delivery_at_the_cursor() -> Result<()> {
        let db = Connection::open_in_memory()?;
        db.execute_batch(
            r#"CREATE TABLE events(run TEXT,seq INTEGER,kind TEXT,payload TEXT);
             CREATE TABLE event_time(run TEXT,seq INTEGER,at TEXT);
             CREATE TABLE fact_metadata(run TEXT,seq INTEGER,turn TEXT);
             CREATE TABLE inbox(run TEXT,seq INTEGER,recipient TEXT,message TEXT,consumed INTEGER);
             INSERT INTO events VALUES
               ('r',4,'turn.finished','{"usage":{"input_tokens":1200,"output_tokens":80},"repeated_calls":2}'),
               ('r',5,'agent.message','{"from":"scout","to":"core","summary":"private"}'),
               ('r',6,'agent.message','{"from":"other","to":"core","summary":"private"}'),
               ('r',8,'turn.finished','{"outcome":{"kind":"failed"}}');
             INSERT INTO event_time VALUES ('r',4,'2026-01-01T12:00:00Z');
             INSERT INTO fact_metadata VALUES ('r',4,'node-1'),('r',8,'node-2');
             INSERT INTO inbox VALUES ('r',5,'core','private',9),('r',6,'core','private',NULL);"#,
        )?;
        let handoff = |delivered| Some(Handoff { seq: 5, delivered });
        let recorded = |handoff| AgentProgress {
            finished_at: Some("2026-01-01T12:00:00Z".to_owned()),
            outcome: None,
            input_tokens: Some(1200),
            output_tokens: Some(80),
            repeated_calls: Some(2),
            handoff,
            stall: None,
        };
        assert_eq!(read(&db, "r", 7, "scout", "node-1")?, recorded(handoff(false)));
        assert_eq!(read(&db, "r", 9, "scout", "node-1")?, recorded(handoff(true)));
        // A failed turn without usage stays unmeasured, and an open turn has no end.
        let failed = AgentProgress { outcome: Some(Outcome::Failed), ..AgentProgress::default() };
        assert_eq!(read(&db, "r", 9, "nobody", "node-2")?, failed);
        assert_eq!(read(&db, "r", 3, "scout", "node-1")?, AgentProgress::default());
        assert!(!serde_json::to_string(&read(&db, "r", 9, "scout", "node-1")?)?.contains("private"));
        Ok(())
    }

    #[test]
    fn progress_says_why_a_turn_was_cancelled_and_reads_an_older_journal() -> Result<()> {
        let db = Connection::open_in_memory()?;
        db.execute_batch(
            r#"CREATE TABLE events(run TEXT,seq INTEGER,kind TEXT,payload TEXT);
             CREATE TABLE event_time(run TEXT,seq INTEGER,at TEXT);
             CREATE TABLE fact_metadata(run TEXT,seq INTEGER,turn TEXT);
             CREATE TABLE inbox(run TEXT,seq INTEGER,recipient TEXT,message TEXT,consumed INTEGER);
             INSERT INTO events VALUES
               ('r',1,'turn.finished','{"outcome":{"kind":"cancelled","reason":"deadline"}}'),
               ('r',2,'turn.finished','{"outcome":{"kind":"cancelled","reason":"user"}}'),
               ('r',3,'turn.finished','{"outcome":{"kind":"cancelled"}}'),
               ('r',4,'turn.finished','{"outcome":{"kind":"cancelled","reason":"from_a_later_version"}}'),
               ('r',5,'turn.finished','{}');
             INSERT INTO fact_metadata VALUES ('r',1,'late'),('r',2,'stopped'),('r',3,'old'),('r',4,'new'),('r',5,'bare');"#,
        )?;
        let outcome = |turn| read(&db, "r", 9, "advisor", turn).map(|progress| progress.outcome);
        assert_eq!(outcome("late")?, Some(Outcome::Cancelled { reason: CancelReason::Deadline, plugin: None }));
        assert_eq!(outcome("stopped")?, Some(Outcome::Cancelled { reason: CancelReason::User, plugin: None }));
        for unknown in ["old", "new", "bare"] {
            assert_eq!(outcome(unknown)?, None, "{unknown}");
        }
        assert_eq!(
            serde_json::to_value(read(&db, "r", 9, "advisor", "late")?.outcome)?,
            serde_json::json!({"kind": "cancelled", "reason": "deadline"})
        );
        Ok(())
    }
}
