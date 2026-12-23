//! Versioned, paged event and compacted-context projections.
use crate::domain_refusal::DomainRefusalCode;
use crate::history_contract::{DurableEvent, HistorySchema, WireValue};
use crate::journal::{append_explicit, identifier};
use crate::protocol::MAX_PAGE_EVENTS;
use crate::run_facts::{
    ActorRef, CauseRef, FactMetadata, SubjectId, VIEWER_GRANTED, VIEWER_REVOKED,
};
use crate::journal_reply::CommandReply;
use anyhow::{Result, ensure};
use rusqlite::{Connection, OptionalExtension, Row, Transaction, params};
use serde::Serialize;
use std::collections::BTreeMap;
mod public;
pub(crate) use public::PublicEvent;

pub const SCHEMA:&str="
CREATE TABLE IF NOT EXISTS viewers(run TEXT,id TEXT,digest TEXT,revoked INTEGER,seq INTEGER,PRIMARY KEY(run,id),UNIQUE(digest));
CREATE TABLE IF NOT EXISTS checkpoints(run TEXT,id TEXT,through INTEGER,summary TEXT,seq INTEGER,PRIMARY KEY(run,id));
CREATE TABLE IF NOT EXISTS envelopes(run TEXT,seq INTEGER,actor TEXT,turn TEXT,profile TEXT,PRIMARY KEY(run,seq));";
pub fn stamp(
    tx: &Transaction,
    run: &str,
    seq: i64,
    cause: i64,
    kind: &str,
    payload: &str,
    metadata: &FactMetadata<'_>,
) -> Result<()> {
    // Optional producer hints only count when they are string scalars. This
    // keeps malformed or null hints from masking a valid parent/active revision.
    let active: Option<String> = tx.query_row(
        "SELECT coalesce(
            CASE WHEN ?4='config.changed' AND json_extract(?3,'$.field')='profile'
                       AND json_type(?3,'$.to.revision')='text'
                 THEN json_extract(?3,'$.to.revision') END,
            CASE WHEN json_type(?3,'$.profile')='text' THEN json_extract(?3,'$.profile') END,
            CASE WHEN json_type(?3,'$.revision')='text' THEN json_extract(?3,'$.revision') END,
            (SELECT profile FROM envelopes WHERE run=?1 AND seq=?2),
            (SELECT rev FROM profiles WHERE run=?1 ORDER BY seq DESC LIMIT 1)
         )",
        params![run, cause, payload, kind],
        |row| row.get(0),
    )?;
    tx.execute(
        "INSERT INTO envelopes VALUES(?,?,?,?,?)",
        params![run, seq, metadata.actor_label(), metadata.turn, active],
    )?;
    Ok(())
}

pub(crate) const EVENT_COLUMNS: &str =
    "e.seq,e.kind,e.cause,e.payload,t.at,m.actor,m.profile,f.kind_version,f.actor,f.turn,
     f.subject,f.cause,ch.change";
pub(crate) const EVENT_JOINS: &str = "JOIN event_time t ON t.run=e.run AND t.seq=e.seq
     JOIN envelopes m ON m.run=e.run AND m.seq=e.seq
     JOIN fact_metadata f ON f.run=e.run AND f.seq=e.seq
     LEFT JOIN history_events ch ON ch.run=e.run AND ch.seq=e.seq";

pub(crate) fn event(run: &str, row: &Row<'_>) -> Result<DurableEvent> {
    let seq: u64 = row.get(0)?;
    let kind: String = row.get(1)?;
    let at: String = row.get(4)?;
    let projected_payload: BTreeMap<String, WireValue> =
        serde_json::from_str(&row.get::<_, String>(3)?)?;
    let operation = projected_payload
        .get("operation")
        .or_else(|| projected_payload.get("effect"))
        .or_else(|| projected_payload.get("id"))
        .cloned();
    let event_id = format!("{run}/{seq}");
    Ok(DurableEvent {
        schema: HistorySchema::V2,
        version: 2,
        id: event_id.clone(),
        event_id,
        run: run.to_owned(),
        seq,
        kind,
        kind_version: row.get(7)?,
        payload: projected_payload,
        at: at.clone(),
        committed_at: at,
        actor: row.get(5)?,
        actor_ref: serde_json::from_str(&row.get::<_, String>(8)?)?,
        turn: row.get(9)?,
        subject: serde_json::from_str(&row.get::<_, String>(10)?)?,
        cause_ref: serde_json::from_str(&row.get::<_, String>(11)?)?,
        cause: row.get(2)?,
        profile: row.get(6)?,
        operation,
        history_change: row
            .get::<_, Option<String>>(12)?
            .as_deref()
            .map(serde_json::from_str)
            .transpose()?,
        source_schema: None,
        links: None,
    })
}

#[derive(Serialize)]
pub(crate) struct EventPage<Event> {
    version: u8,
    run: String,
    after: u64,
    cursor: u64,
    head: u64,
    terminal: bool,
    events: Vec<Event>,
}

pub fn page(db: &Connection, run: &str, after: u64, limit: u64) -> Result<CommandReply> {
    Ok(CommandReply::from(page_filtered(
        db, run, after, limit, None,
    )?))
}

pub(crate) fn trace(
    db: &Connection,
    run: &str,
    after: u64,
    limit: u64,
) -> Result<Vec<DurableEvent>> {
    Ok(page_filtered(db, run, after, limit, None)?.events)
}

fn ensure_source_registered(db: &Connection, run: &str, source: &str) -> Result<u64> {
    db.query_row(
        "SELECT seq FROM surface_sources WHERE run=?1 AND source=?2",
        params![run, source],
        |row| row.get::<_, u64>(0),
    )
    .optional()?
    .ok_or_else(|| {
        DomainRefusalCode::UnknownSource
            .check(
                Some(run),
                "source_registered",
                crate::fault::CheckValue::Flag(true),
                crate::fault::CheckValue::Text(source.into()),
            )
            .into()
    })
}

pub(crate) fn source_head(db: &Connection, run: &str, source: &str) -> Result<u64> {
    let registered_seq = ensure_source_registered(db, run, source)?;
    Ok(db.query_row(
        "SELECT max(seq) FROM (
            SELECT ?3 AS seq
            UNION ALL
            SELECT seq FROM events
             WHERE run=?1 AND kind='source.registered' AND json_extract(payload,'$.source')=?2
            UNION ALL
            SELECT seq FROM surface_fact_heads WHERE run=?1 AND source=?2
        )",
        params![run, source, registered_seq],
        |row| Ok(row.get::<_, Option<u64>>(0)?.unwrap_or(registered_seq)),
    )?)
}

pub(crate) fn source_page(
    db: &Connection,
    run: &str,
    source: &str,
    after: u64,
    limit: u64,
) -> Result<CommandReply> {
    ensure_source_registered(db, run, source)?;
    Ok(CommandReply::from(page_filtered(
        db,
        run,
        after,
        limit,
        Some(source),
    )?))
}

impl<Event> EventPage<Event> {
    pub(crate) fn cursor(&self) -> u64 {
        self.cursor
    }

    pub(crate) fn terminal(&self) -> bool {
        self.terminal
    }

    /// The head, terminal flag and events a subscription pushes.
    pub(crate) fn into_push(self) -> (u64, bool, Vec<Event>) {
        (self.head, self.terminal, self.events)
    }
}

fn page_filtered(
    db: &Connection,
    run: &str,
    after: u64,
    limit: u64,
    source: Option<&str>,
) -> Result<EventPage<DurableEvent>> {
    ensure!(
        (1..=MAX_PAGE_EVENTS).contains(&limit),
        DomainRefusalCode::InvalidPageLimit.range(
            Some(run),
            "page_limit",
            1,
            MAX_PAGE_EVENTS,
            limit
        )
    );
    let head: u64 = match source {
        Some(source) => source_head(db, run, source)?,
        None => db.query_row(
            "SELECT coalesce(max(seq),0) FROM events WHERE run=?",
            [run],
            |r| r.get(0),
        )?,
    };
    ensure!(
        after <= head,
        DomainRefusalCode::CursorAhead.limit(Some(run), "cursor_lte_head", head, after)
    );
    let select = format!("SELECT {EVENT_COLUMNS} FROM events e {EVENT_JOINS}");
    let filter = if source.is_some() {
        "e.run=?1 AND e.seq>?2 AND e.seq IN (
            SELECT seq FROM surface_sources WHERE run=?1 AND source=?4 AND seq>?2
            UNION
            SELECT seq FROM events
             WHERE run=?1 AND seq>?2 AND kind='source.registered'
               AND json_extract(payload,'$.source')=?4
            UNION
            SELECT seq FROM surface_fact_operations WHERE run=?1 AND source=?4 AND seq>?2
            ORDER BY seq LIMIT ?3
         )"
    } else {
        "e.run=?1 AND e.seq>?2 AND ?4 IS NULL"
    };
    let mut stmt = db.prepare(&format!("{select} WHERE {filter} ORDER BY e.seq LIMIT ?3"))?;
    let mut cursor = after;
    let mut rows = stmt.query(params![run, after, limit, source])?;
    let mut events = Vec::new();
    let mut bytes = 0;
    while let Some(row) = rows.next()? {
        let event = event(run, row)?;
        bytes += serde_json::to_vec(&event)?.len();
        if bytes > 768 * 1024 && !events.is_empty() {
            break;
        }
        ensure!(
            source.is_some() || event.seq == cursor + 1,
            "journal_metadata_gap: run={run}, after={cursor}"
        );
        cursor = event.seq;
        events.push(event);
    }
    ensure!(
        source.is_some() || cursor > after || cursor == head,
        "journal_metadata_gap: run={run}, after={cursor}"
    );
    let terminal:bool=db.query_row(&format!("SELECT EXISTS(SELECT 1 FROM endings WHERE run=?1) AND NOT EXISTS(SELECT 1 FROM jobs WHERE run=?1 AND phase IN ({}))", crate::turn_lifecycle::ACTIVE_JOB_PHASES_SQL),params![run],|r|r.get(0))?;
    Ok(EventPage {
        version: 1,
        run: run.to_owned(),
        after,
        cursor,
        head,
        terminal,
        events,
    })
}
pub(crate) const CHECKPOINT_READ: &str =
    "SELECT c.id,c.through,CAST(b.body AS TEXT),c.seq,rb.sha256,length(b.body)
    FROM checkpoints c JOIN events e USING(run,seq)
    JOIN run_blobs rb ON rb.run=c.run AND rb.sha256=json_extract(e.payload,'$.blob.sha256')
    JOIN blobs b ON b.sha256=rb.sha256";

#[derive(serde::Serialize)]
pub(crate) struct Checkpoint {
    id: String,
    pub(crate) through: i64,
    summary: String,
    event: i64,
    blob: crate::blobs::BlobRef,
}

#[derive(Serialize)]
pub(crate) struct CheckpointRef<'a> {
    id: &'a str,
    through: i64,
    event: i64,
    blob: &'a crate::blobs::BlobRef,
}

impl Checkpoint {
    pub(crate) fn reference(&self) -> CheckpointRef<'_> {
        CheckpointRef {
            id: &self.id,
            through: self.through,
            event: self.event,
            blob: &self.blob,
        }
    }
}

#[derive(Serialize)]
pub(crate) struct CheckpointReceipt {
    seq: i64,
    through: i64,
}

#[derive(Serialize)]
struct CheckpointRecorded<'a> {
    id: &'a str,
    through: i64,
    turn: Option<&'a str>,
    blob: &'a crate::blobs::BlobRef,
}

pub fn latest_checkpoint(db: &Connection, run: &str) -> Result<Option<Checkpoint>> {
    let sql = format!("{CHECKPOINT_READ} WHERE c.run=? ORDER BY c.seq DESC LIMIT 1");
    Ok(db
        .query_row(&sql, [run], |r| {
            Ok(Checkpoint {
                id: r.get(0)?,
                through: r.get(1)?,
                summary: r.get(2)?,
                event: r.get(3)?,
                blob: crate::blobs::BlobRef {
                    sha256: r.get(4)?,
                    bytes: r.get(5)?,
                },
            })
        })
        .optional()?)
}

pub fn checkpoint(
    db: &mut Connection,
    run: &str,
    id: &str,
    through: i64,
    summary: &str,
) -> Result<CommandReply> {
    ensure!(
        identifier(id),
        DomainRefusalCode::InvalidCheckpoint.required(Some(run), "checkpoint_identifier")
    );
    ensure!(
        through > 0,
        DomainRefusalCode::InvalidCheckpoint.signed(
            Some(run),
            "checkpoint_through_gte",
            1,
            through
        )
    );
    DomainRefusalCode::InvalidCheckpoint.text(Some(run), "checkpoint_summary", summary, 2048)?;
    let tx = db.transaction()?;
    if let Some((n, s, seq)) = tx
        .query_row(
            &format!("{CHECKPOINT_READ} WHERE c.run=? AND c.id=?"),
            params![run, id],
            |r| {
                Ok((
                    r.get::<_, i64>(1)?,
                    r.get::<_, String>(2)?,
                    r.get::<_, i64>(3)?,
                ))
            },
        )
        .optional()?
    {
        ensure!(
            n == through && s == summary,
            DomainRefusalCode::CheckpointIdentityConflict
                .required(Some(run), "checkpoint_matches_previous")
        );
        return Ok(CommandReply::from(CheckpointReceipt { seq, through: n }));
    }
    let previous = latest_checkpoint(&tx, run)?.map_or(0, |checkpoint| checkpoint.through);
    ensure!(
        through > previous,
        DomainRefusalCode::CheckpointOutOfOrder.signed(
            Some(run),
            "checkpoint_through_gt",
            previous,
            through
        )
    );
    let turn: Option<String> = tx
        .query_row(
            "SELECT turn FROM envelopes WHERE run=? AND seq=?",
            params![run, through],
            |row| row.get(0),
        )
        .optional()?
        .flatten();
    let blob = crate::blobs::put(&tx, run, summary.as_bytes())?;
    let seq = append_explicit(
        &tx,
        run,
        "context.checkpoint",
        through,
        serde_json::to_value(CheckpointRecorded {
            id,
            through,
            turn: turn.as_deref(),
            blob: &blob,
        })?,
        FactMetadata {
            actor: ActorRef::Owner,
            cause: turn
                .as_deref()
                .map_or(CauseRef::System("context_checkpoint"), CauseRef::Turn),
            subject: SubjectId::Artifact(&blob.sha256),
            turn: turn.as_deref(),
            kind_version: 1,
        },
    )?;
    tx.execute(
        "INSERT INTO checkpoints VALUES(?,?,?,NULL,?)",
        params![run, id, through, seq],
    )?;
    tx.commit()?;
    Ok(CommandReply::from(CheckpointReceipt { seq, through }))
}

#[derive(Serialize)]
pub(crate) struct ViewerReceipt {
    id: String,
    revoked: bool,
    seq: i64,
}

#[derive(Serialize)]
struct ViewerGranted<'a> {
    id: &'a str,
    scope: ViewerScope,
}

#[derive(Serialize)]
#[serde(rename_all = "snake_case")]
enum ViewerScope {
    ResearchHistory,
}

#[derive(Serialize)]
struct ViewerRevoked<'a> {
    id: &'a str,
}

pub fn viewer(
    db: &mut Connection,
    run: &str,
    id: &str,
    hash: &str,
    revoke: bool,
) -> Result<CommandReply> {
    ensure!(
        identifier(id),
        DomainRefusalCode::InvalidViewer.required(Some(run), "viewer_identifier")
    );
    ensure!(
        hash.len() == 64,
        DomainRefusalCode::InvalidViewer.limit(
            Some(run),
            "viewer_digest_bytes_eq",
            64,
            hash.len() as u64
        )
    );
    ensure!(
        hash.bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b)),
        DomainRefusalCode::InvalidViewer.required(Some(run), "viewer_digest_lowercase_hex")
    );
    let tx = db.transaction()?;
    let old = tx
        .query_row(
            "SELECT digest,revoked,seq FROM viewers WHERE run=? AND id=?",
            params![run, id],
            |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, bool>(1)?,
                    r.get::<_, i64>(2)?,
                ))
            },
        )
        .optional()?;
    if let Some((digest, closed, seq)) = old {
        ensure!(
            digest == hash,
            DomainRefusalCode::ViewerIdentityConflict.required(Some(run), "viewer_digest_matches")
        );
        if closed == revoke {
            return Ok(CommandReply::from(ViewerReceipt {
                id: id.to_owned(),
                revoked: closed,
                seq,
            }));
        }
        ensure!(
            revoke,
            DomainRefusalCode::ViewerRevoked.required(Some(run), "viewer_available")
        );
        let at = append_explicit(
            &tx,
            run,
            VIEWER_REVOKED,
            seq,
            serde_json::to_value(ViewerRevoked { id })?,
            FactMetadata {
                actor: ActorRef::Owner,
                cause: CauseRef::System("viewer_revocation_requested"),
                subject: SubjectId::Viewer(id),
                turn: None,
                kind_version: 1,
            },
        )?;
        tx.execute(
            "UPDATE viewers SET revoked=1,seq=? WHERE run=? AND id=?",
            params![at, run, id],
        )?;
        tx.commit()?;
        return Ok(CommandReply::from(ViewerReceipt {
            id: id.to_owned(),
            revoked: true,
            seq: at,
        }));
    }
    ensure!(
        !revoke,
        DomainRefusalCode::UnknownViewer.required(Some(run), "viewer_exists")
    );
    let n: u32 = tx.query_row("SELECT count(*) FROM viewers WHERE run=?", [run], |r| {
        r.get(0)
    })?;
    ensure!(
        n < 64,
        DomainRefusalCode::ViewerLimit.limit(Some(run), "viewer_grants_lt", 64, n.into())
    );
    let seq = append_explicit(
        &tx,
        run,
        VIEWER_GRANTED,
        1, // Legacy causal edge to the run root.
        serde_json::to_value(ViewerGranted {
            id,
            scope: ViewerScope::ResearchHistory,
        })?,
        FactMetadata {
            actor: ActorRef::Owner,
            cause: CauseRef::System("viewer_grant_requested"),
            subject: SubjectId::Viewer(id),
            turn: None,
            kind_version: 1,
        },
    )?;
    tx.execute(
        "INSERT INTO viewers VALUES(?,?,?,0,?)",
        params![run, id, hash, seq],
    )?;
    tx.commit()?;
    Ok(CommandReply::from(ViewerReceipt {
        id: id.to_owned(),
        revoked: false,
        seq,
    }))
}
pub fn scoped(
    db: &Connection,
    run: &str,
    token: &str,
    after: u64,
    limit: u64,
) -> Result<CommandReply> {
    use sha2::{Digest, Sha256};
    ensure!(
        token.len() == 64,
        DomainRefusalCode::ViewerAccessDenied.required(Some(run), "active_viewer_grant")
    );
    let digest = format!("{:x}", Sha256::digest(token.as_bytes()));
    ensure!(
        db.query_row(
            "SELECT EXISTS(SELECT 1 FROM viewers WHERE run=? AND digest=? AND revoked=0)",
            params![run, digest],
            |r| r.get::<_, bool>(0)
        )?,
        DomainRefusalCode::ViewerAccessDenied.required(Some(run), "active_viewer_grant")
    );
    let page = page_filtered(db, run, after, limit, None)?;
    let public = EventPage {
        version: page.version,
        run: page.run,
        after: page.after,
        cursor: page.cursor,
        head: page.head,
        terminal: page.terminal,
        events: page.events.into_iter().map(PublicEvent::from).collect(),
    };
    Ok(CommandReply::from(public))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn stamp_resolves_profile_hint_precedence_without_coercion() -> Result<()> {
        let mut db = Connection::open_in_memory()?;
        db.execute_batch(
            "CREATE TABLE envelopes(run TEXT,seq INTEGER,actor TEXT,turn TEXT,profile TEXT);
             CREATE TABLE profiles(run TEXT,seq INTEGER,rev TEXT);
             INSERT INTO profiles VALUES('run',1,'active');",
        )?;
        let tx = db.transaction()?;
        let metadata = FactMetadata {
            actor: ActorRef::Engine,
            cause: CauseRef::System("fixture"),
            subject: SubjectId::Run("run"),
            turn: None,
            kind_version: 1,
        };
        for (seq, cause, kind, payload, expected) in [
            (2, 0, "test", r#"{}"#, "active"),
            (3, 2, "test", r#"{"profile":"explicit"}"#, "explicit"),
            (4, 3, "test", r#"{"profile":{},"revision":18}"#, "explicit"),
            (
                5,
                4,
                "test",
                r#"{"profile":null,"revision":"fallback"}"#,
                "fallback",
            ),
            (
                6,
                5,
                "config.changed",
                r#"{"field":"profile","profile":"old","to":{"revision":"configured"}}"#,
                "configured",
            ),
            (
                7,
                6,
                "config.changed",
                r#"{"field":"profile","to":{"revision":true}}"#,
                "configured",
            ),
            (
                8,
                7,
                "test",
                r#"{"field":"profile","to":{"revision":"ignored"}}"#,
                "configured",
            ),
        ] {
            stamp(&tx, "run", seq, cause, kind, payload, &metadata)?;
            let active: String = tx.query_row(
                "SELECT profile FROM envelopes WHERE run='run' AND seq=?",
                [seq],
                |row| row.get(0),
            )?;
            assert_eq!(active, expected, "profile hint at event {seq}");
        }
        Ok(())
    }

    fn source_page_fixture() -> Result<Connection> {
        let db = Connection::open_in_memory()?;
        db.execute_batch(
            "CREATE TABLE runs(run TEXT PRIMARY KEY);
             CREATE TABLE events(run TEXT,seq INTEGER,kind TEXT,cause INTEGER,payload TEXT,PRIMARY KEY(run,seq));
             CREATE TABLE event_time(run TEXT,seq INTEGER,at TEXT,PRIMARY KEY(run,seq));
             CREATE TABLE envelopes(run TEXT,seq INTEGER,actor TEXT,turn TEXT,profile TEXT,PRIMARY KEY(run,seq));
             CREATE TABLE fact_metadata(run TEXT,seq INTEGER,kind_version INTEGER,actor TEXT,turn TEXT,subject TEXT,cause TEXT,PRIMARY KEY(run,seq));
             CREATE TABLE history_events(run TEXT,seq INTEGER,change TEXT,PRIMARY KEY(run,seq));
             CREATE TABLE endings(run TEXT PRIMARY KEY);
             CREATE TABLE jobs(run TEXT,id TEXT,phase TEXT);
             INSERT INTO runs VALUES('roles');",
        )?;
        crate::surface::initialize(&db)?;
        let actor = serde_json::to_string(&ActorRef::Plugin("glyph"))?;
        let cause = serde_json::to_string(&CauseRef::System("plugin_source_command"))?;
        let subject = serde_json::to_string(&SubjectId::Source("reg-hist"))?;
        for (seq, kind, payload) in [
            (19_i64, "source.registered", r#"{"source":"reg-hist","views":[]}"#),
            (22_i64, "source.fact", r#"{"source":"reg-hist","id":"f1","kind":"state","payload":{"count":1}}"#),
            (30_i64, "source.registered", r#"{"source":"reg-hist","views":["fixture-view"]}"#),
        ] {
            db.execute("INSERT INTO events VALUES('roles',?,?,1,?)", params![seq, kind, payload])?;
            db.execute("INSERT INTO event_time VALUES('roles',?,'2026-12-09T00:00:00Z')", [seq])?;
            db.execute("INSERT INTO envelopes VALUES('roles',?,'glyph',NULL,'default')", [seq])?;
            db.execute(
                "INSERT INTO fact_metadata VALUES('roles',?,1,?,NULL,?,?)",
                params![seq, actor, subject, cause],
            )?;
        }
        db.execute(
            "INSERT INTO surface_sources VALUES('roles','reg-hist',?,30)",
            [r#"{"source":"reg-hist","views":["fixture-view"]}"#],
        )?;
        db.execute(
            "INSERT INTO surface_fact_operations VALUES('roles','reg-hist','f1',22)",
            [],
        )?;
        db.execute(
            "INSERT INTO surface_fact_heads VALUES('roles','reg-hist','state',22)",
            [],
        )?;
        Ok(db)
    }

    #[test]
    fn source_page_refuses_unknown_source_matching_snapshot() -> Result<()> {
        let db = source_page_fixture()?;
        let error = source_page(&db, "roles", "mistyped-source", 0, 16)
            .err()
            .ok_or_else(|| anyhow::anyhow!("expected unknown_source refusal"))?;
        let refusal = error
            .downcast_ref::<crate::fault::Refusal>()
            .ok_or_else(|| anyhow::anyhow!("expected typed refusal"))?;
        assert_eq!(refusal.code, crate::fault::RefusalCode::Domain(DomainRefusalCode::UnknownSource));
        assert_eq!(refusal.failed_check, "source_registered");
        assert!(matches!(
            refusal.actual,
            crate::fault::CheckValue::Text(ref text) if text == "mistyped-source"
        ));
        Ok(())
    }

    #[test]
    fn source_page_preserves_historical_registration_events_after_upgrade() -> Result<()> {
        let db = source_page_fixture()?;
        let full = page_filtered(&db, "roles", 0, 16, Some("reg-hist"))?;
        let seqs: Vec<u64> = full.events.iter().map(|ev| ev.seq).collect();
        assert_eq!(seqs, vec![19, 22, 30]);
        assert_eq!((full.cursor, full.head), (30, 30));

        // Cursor stepping with limit = 1 matches full rewind and resumes cleanly after seq 22.
        let mut cursor = 0;
        let mut stepped = Vec::new();
        loop {
            let chunk = page_filtered(&db, "roles", cursor, 1, Some("reg-hist"))?;
            assert_eq!(chunk.head, 30);
            if chunk.events.is_empty() {
                break;
            }
            stepped.push(chunk.events[0].seq);
            cursor = chunk.cursor;
        }
        assert_eq!(stepped, vec![19, 22, 30]);
        let resumed = page_filtered(&db, "roles", 22, 16, Some("reg-hist"))?;
        assert_eq!(resumed.events.iter().map(|ev| ev.seq).collect::<Vec<_>>(), vec![30]);
        Ok(())
    }
}
