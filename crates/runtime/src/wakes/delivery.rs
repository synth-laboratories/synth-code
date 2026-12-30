//! Durable wake delivery ledger keyed by `(run, role, condition, trigger_seq)`.
//!
//! Each firing commits its ledger row inside the same SQLite transaction as the
//! wake transition, `wake.fired` fact, and queued engine input so profile re-arms
//! and restarts never duplicate or silently lose a trigger. Compatibility source
//! registration notices (`source.registered` and `glyph.source.registered`) are
//! deduplicated per `(run, role, source)` activation identity.

use anyhow::Result;
use rusqlite::{OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};

use super::{SignalSource, Trigger, WAKE_FIRED, stale_card};

const SOURCE_REGISTRATION_PREFIX: &str = "source_registration:";
const PHASE_QUEUED: &str = "queued";
const PHASE_IN_FLIGHT: &str = "in_flight";
const SCHEMA_VERSION: i64 = 1;
/// Maximum journal distance linking a compatibility registration notice to an already-completed
/// sibling registration delivery when no causal link or intervening source activity separates them.
const SIBLING_REGISTRATION_SEQ_WINDOW: i64 = 8;

/// Explicit lifecycle disposition recorded for `(run, role, condition, trigger_seq)`.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum DeliveryDisposition {
    /// Emitted `wake.fired` (or advice reservation) and queued its input.
    Queued,
    /// The woken turn settled with a durable result.
    Completed,
    /// Superseded because a direct owner input already owns delivery for this role.
    Superseded,
    /// The role was removed or disabled while wake work was queued or in flight.
    RoleRemoved,
    /// Suppressed because an equivalent logical source activation already queued a wake.
    Deduplicated,
}

impl DeliveryDisposition {
    pub(crate) const fn as_str(self) -> &'static str {
        match self {
            Self::Queued => "queued",
            Self::Completed => "completed",
            Self::Superseded => "superseded",
            Self::RoleRemoved => "role_removed",
            Self::Deduplicated => "deduplicated",
        }
    }
}

/// Parameters required to insert a durable wake delivery ledger row.
pub(super) struct NewDelivery<'a> {
    pub(super) run: &'a str,
    pub(super) role: &'a str,
    pub(super) condition: &'a str,
    pub(super) trigger_seq: i64,
    pub(super) wake_key: &'a str,
    pub(super) trigger_kind: &'a str,
    pub(super) activation_key: Option<&'a str>,
    pub(super) observed_at: i64,
}

/// Stable sequence coordinate for a wake trigger within `(run, role, condition)`.
pub(super) fn trigger_identity(trigger: &Trigger, fallback_seq: i64) -> (i64, &str) {
    match trigger {
        Trigger::Signal { kind, seq } => (*seq, kind.as_str()),
        Trigger::Deadline { at_ms, .. } => (*at_ms, "deadline"),
        Trigger::Monitor(_) => (fallback_seq, "monitor"),
    }
}

/// Logical activation identity shared by compatibility registration notices for the
/// same source within a run, so one Glyph attach does not wake a role twice.
pub(super) fn registration_activation_key(
    source: &SignalSource,
    payload: &str,
) -> Result<Option<String>> {
    if !matches!(source, SignalSource::SourceRegistered | SignalSource::GlyphSourceRegistered) {
        return Ok(None);
    }
    #[derive(Deserialize)]
    struct Registered {
        #[serde(default)]
        source: Option<String>,
    }
    let Some(source) = serde_json::from_str::<Registered>(payload)
        .ok()
        .and_then(|registered| registered.source)
    else {
        return Ok(None);
    };
    let name = source.trim();
    if name.is_empty() {
        return Ok(None);
    }
    Ok(Some(format!("{SOURCE_REGISTRATION_PREFIX}{name}")))
}

/// Look up the logical registration activation identity from an already-committed event.
pub(super) fn activation_key_for_event(
    tx: &Transaction<'_>,
    run: &str,
    source: &SignalSource,
    seq: i64,
) -> Result<Option<String>> {
    if !matches!(source, SignalSource::SourceRegistered | SignalSource::GlyphSourceRegistered) {
        return Ok(None);
    }
    let payload: Option<String> = tx
        .query_row(
            "SELECT payload FROM events WHERE run=?1 AND seq=?2",
            params![run, seq],
            |row| row.get(0),
        )
        .optional()?;
    match payload {
        Some(raw) => registration_activation_key(source, &raw),
        None => Ok(None),
    }
}

/// Whether a durable delivery decision already exists for `(run, role, condition, trigger_seq)`.
pub(super) fn exists(
    tx: &Transaction<'_>,
    run: &str,
    role: &str,
    condition: &str,
    trigger_seq: i64,
) -> Result<bool> {
    Ok(tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM wake_deliveries
         WHERE run=?1 AND role=?2 AND condition=?3 AND trigger_seq=?4)",
        params![run, role, condition, trigger_seq],
        |row| row.get(0),
    )?)
}

/// Whether a compatibility registration wake (the sibling kind of `source.registered` vs
/// `glyph.source.registered`) already fired for the same logical registration cycle.
///
/// An open (`queued`) sibling row always suppresses its counterpart. An already-`completed`
/// sibling row only suppresses the candidate registration when it matches the same registration
/// cycle (direct causal linkage, shared non-root cause, or within
/// [`SIBLING_REGISTRATION_SEQ_WINDOW`] events) with no intervening source activity or newer
/// registration for that source.
pub(super) fn has_sibling_registration_delivery(
    tx: &Transaction<'_>,
    run: &str,
    role: &str,
    activation_key: &str,
    trigger_kind: &str,
) -> Result<bool> {
    let has_open: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM wake_deliveries
         WHERE run=?1 AND role=?2 AND activation_key=?3 AND trigger_kind!=?4
           AND disposition=?5)",
        params![
            run,
            role,
            activation_key,
            trigger_kind,
            DeliveryDisposition::Queued.as_str(),
        ],
        |row| row.get(0),
    )?;
    if has_open {
        return Ok(true);
    }
    let Some(source_name) = activation_key.strip_prefix(SOURCE_REGISTRATION_PREFIX) else {
        return Ok(false);
    };
    let sibling: Option<(i64, i64)> = tx
        .query_row(
            "SELECT d.trigger_seq, e.cause
             FROM wake_deliveries d
             JOIN events e ON e.run=d.run AND e.seq=d.trigger_seq
             WHERE d.run=?1 AND d.role=?2 AND d.activation_key=?3 AND d.trigger_kind!=?4
               AND d.disposition=?5
             ORDER BY d.trigger_seq DESC LIMIT 1",
            params![
                run,
                role,
                activation_key,
                trigger_kind,
                DeliveryDisposition::Completed.as_str(),
            ],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?;
    let Some((sibling_seq, sibling_cause)) = sibling else {
        return Ok(false);
    };
    let floor_seq: i64 = match trigger_kind {
        "source.registered" => {
            let direct = super::Condition::Signal { source: SignalSource::SourceRegistered }.encode()?;
            let monitorable = super::Condition::Signal { source: SignalSource::MonitorableSource }.encode()?;
            tx.query_row(
                "SELECT COALESCE(MIN(after_seq), 0) FROM wakes
                 WHERE run=?1 AND role=?2 AND condition IN (?3,?4) AND state=?5",
                params![run, role, direct, monitorable, super::WakeState::Live.as_str()],
                |row| row.get(0),
            )?
        }
        kind if kind == crate::glyph_bridge::REGISTERED_KIND => {
            let glyph = super::Condition::Signal { source: SignalSource::GlyphSourceRegistered }.encode()?;
            tx.query_row(
                "SELECT COALESCE(MIN(after_seq), 0) FROM wakes
                 WHERE run=?1 AND role=?2 AND condition=?3 AND state=?4",
                params![run, role, glyph, super::WakeState::Live.as_str()],
                |row| row.get(0),
            )?
        }
        _ => 0,
    };
    let candidate: Option<(i64, i64)> = tx
        .query_row(
            "SELECT e.seq, e.cause FROM events e
             WHERE e.run=?1 AND e.kind=?2 AND e.seq>?3
               AND json_valid(e.payload)
               AND json_type(e.payload,'$.source')='text'
               AND trim(json_extract(e.payload,'$.source'))=?4
               AND NOT EXISTS(
                   SELECT 1 FROM wake_deliveries d
                   WHERE d.run=e.run AND d.role=?5
                     AND d.trigger_kind=e.kind AND d.trigger_seq=e.seq
               )
             ORDER BY e.seq ASC LIMIT 1",
            params![run, trigger_kind, floor_seq, source_name, role],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?;
    let Some((candidate_seq, candidate_cause)) = candidate else {
        return Ok(false);
    };
    let (low_seq, high_seq) = if sibling_seq <= candidate_seq {
        (sibling_seq, candidate_seq)
    } else {
        (candidate_seq, sibling_seq)
    };
    let same_cycle_link = sibling_cause == candidate_seq
        || candidate_cause == sibling_seq
        || (sibling_cause > 1 && sibling_cause == candidate_cause)
        || (high_seq - low_seq) <= SIBLING_REGISTRATION_SEQ_WINDOW;
    if !same_cycle_link {
        return Ok(false);
    }
    let intervening_activity: bool = tx.query_row(
        "SELECT EXISTS(
             SELECT 1 FROM events e
             WHERE e.run=?1 AND e.seq>?2 AND e.seq<?3
               AND e.kind IN ('source.fact','glyph.event','glyph.paired_evidence','source.registered',?4)
               AND json_valid(e.payload)
               AND json_type(e.payload,'$.source')='text'
               AND trim(json_extract(e.payload,'$.source'))=?5
         )",
        params![
            run,
            low_seq,
            high_seq,
            crate::glyph_bridge::REGISTERED_KIND,
            source_name,
        ],
        |row| row.get(0),
    )?;
    Ok(!intervening_activity)
}

/// Look up the direct owner input id committed at `message_seq` for `(run, role)`, if any.
pub(super) fn direct_input_id(
    tx: &Transaction<'_>,
    run: &str,
    role: &str,
    message_seq: i64,
) -> Result<Option<String>> {
    Ok(tx
        .query_row(
            "SELECT id FROM input_queue WHERE run=?1 AND target=?2 AND message_seq=?3 LIMIT 1",
            params![run, role, message_seq],
            |row| row.get(0),
        )
        .optional()?)
}

/// Persist a newly queued wake delivery; PK collision fails closed inside the caller's tx.
pub(super) fn record_queued(
    tx: &Transaction<'_>,
    entry: &NewDelivery<'_>,
    wake_seq: i64,
    input_id: Option<&str>,
) -> Result<()> {
    tx.execute(
        "INSERT INTO wake_deliveries(
             schema_version,run,role,condition,trigger_seq,wake_key,trigger_kind,
             activation_key,disposition,wake_seq,input_id,observed_at,updated_at,detail
         ) VALUES(?1,?2,?3,?4,?5,?6,?7,?8,?9,?10,?11,?12,?12,NULL)",
        params![
            SCHEMA_VERSION,
            entry.run,
            entry.role,
            entry.condition,
            entry.trigger_seq,
            entry.wake_key,
            entry.trigger_kind,
            entry.activation_key,
            DeliveryDisposition::Queued.as_str(),
            wake_seq,
            input_id,
            entry.observed_at,
        ],
    )?;
    Ok(())
}

/// Persist an idempotent terminal non-firing disposition (`superseded` or `deduplicated`).
pub(super) fn record_skipped(
    tx: &Transaction<'_>,
    entry: &NewDelivery<'_>,
    disposition: DeliveryDisposition,
    input_id: Option<&str>,
    detail: &str,
) -> Result<()> {
    debug_assert!(matches!(
        disposition,
        DeliveryDisposition::Superseded | DeliveryDisposition::Deduplicated
    ));
    tx.execute(
        "INSERT OR IGNORE INTO wake_deliveries(
             schema_version,run,role,condition,trigger_seq,wake_key,trigger_kind,
             activation_key,disposition,wake_seq,input_id,observed_at,updated_at,detail
         ) VALUES(?1,?2,?3,?4,?5,?6,?7,?8,?9,NULL,?10,?11,?11,?12)",
        params![
            SCHEMA_VERSION,
            entry.run,
            entry.role,
            entry.condition,
            entry.trigger_seq,
            entry.wake_key,
            entry.trigger_kind,
            entry.activation_key,
            disposition.as_str(),
            input_id,
            entry.observed_at,
            detail,
        ],
    )?;
    Ok(())
}

/// Advance `queued` wake delivery rows to `completed` once their woken turn has recorded a result.
pub(super) fn mark_completed(tx: &Transaction<'_>, observed_at: i64) -> Result<usize> {
    Ok(tx.execute(
        "UPDATE wake_deliveries
         SET disposition=?1, updated_at=?2
         WHERE disposition=?3 AND input_id IS NOT NULL
           AND EXISTS(SELECT 1 FROM turns t
                      WHERE t.run=wake_deliveries.run
                        AND t.id=wake_deliveries.input_id
                        AND t.result IS NOT NULL)",
        params![
            DeliveryDisposition::Completed.as_str(),
            observed_at,
            DeliveryDisposition::Queued.as_str(),
        ],
    )?)
}

/// Transition every open (still-queued or in-flight) wake delivery for a removed role to
/// `role_removed`, settling ready queued engine inputs and recording a `wake.skipped` fact.
pub(super) fn mark_role_removed(
    tx: &Transaction<'_>,
    run: &str,
    role: &str,
    observed_at: i64,
) -> Result<usize> {
    mark_completed_for_role(tx, run, role, observed_at)?;
    let mut statement = tx.prepare(
        "SELECT d.condition, d.trigger_seq, d.wake_key, d.trigger_kind, d.input_id, q.status
         FROM wake_deliveries d
         LEFT JOIN input_queue q ON q.run=d.run AND q.id=d.input_id
         WHERE d.run=?1 AND d.role=?2 AND d.disposition=?3
         ORDER BY d.trigger_seq, d.wake_key",
    )?;
    let open = statement
        .query_map(
            params![run, role, DeliveryDisposition::Queued.as_str()],
            |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    row.get::<_, i64>(1)?,
                    row.get::<_, String>(2)?,
                    row.get::<_, String>(3)?,
                    row.get::<_, Option<String>>(4)?,
                    row.get::<_, Option<String>>(5)?,
                ))
            },
        )?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let ready_phase = engine_core::lifecycle::Input::Queued.phase();
    let mut transitioned = 0usize;
    for (condition, trigger_seq, wake_key, trigger_kind, input_id, input_status) in open {
        let phase = if input_status.as_deref() == Some(ready_phase) {
            PHASE_QUEUED
        } else {
            PHASE_IN_FLIGHT
        };
        if let Some(id) = input_id.as_deref() {
            crate::input_queue::settle_engine(tx, run, id)?;
        }
        tx.execute(
            "UPDATE wake_deliveries
             SET disposition=?1, updated_at=?2, detail=?3
             WHERE run=?4 AND role=?5 AND condition=?6 AND trigger_seq=?7 AND disposition=?8",
            params![
                DeliveryDisposition::RoleRemoved.as_str(),
                observed_at,
                phase,
                run,
                role,
                condition,
                trigger_seq,
                DeliveryDisposition::Queued.as_str(),
            ],
        )?;
        let trigger = if trigger_kind == "deadline" {
            Trigger::Deadline { at_ms: trigger_seq, by: None }
        } else {
            Trigger::Signal { kind: trigger_kind, seq: trigger_seq }
        };
        stale_card::journal_skip(
            tx,
            run,
            role,
            &wake_key,
            &trigger,
            stale_card::SkipReason::RoleRemoved,
            observed_at,
        )?;
        transitioned += 1;
    }
    transitioned += settle_legacy_queued_wakes(tx, run, role, observed_at)?;
    Ok(transitioned)
}

fn mark_completed_for_role(
    tx: &Transaction<'_>,
    run: &str,
    role: &str,
    observed_at: i64,
) -> Result<()> {
    tx.execute(
        "UPDATE wake_deliveries
         SET disposition=?1, updated_at=?2
         WHERE run=?3 AND role=?4 AND disposition=?5 AND input_id IS NOT NULL
           AND EXISTS(SELECT 1 FROM turns t
                      WHERE t.run=wake_deliveries.run
                        AND t.id=wake_deliveries.input_id
                        AND t.result IS NOT NULL)",
        params![
            DeliveryDisposition::Completed.as_str(),
            observed_at,
            run,
            role,
            DeliveryDisposition::Queued.as_str(),
        ],
    )?;
    Ok(())
}

/// Settle queued `wake.fired` inputs created before `wake_deliveries` existed for `role`.
fn settle_legacy_queued_wakes(
    tx: &Transaction<'_>,
    run: &str,
    role: &str,
    observed_at: i64,
) -> Result<usize> {
    let mut statement = tx.prepare(
        "SELECT q.id, e.seq, json_extract(e.payload,'$.key'), e.cause
         FROM input_queue q
         JOIN events e ON e.run=q.run AND e.seq=q.message_seq
         WHERE q.run=?1 AND q.target=?2 AND q.status=?3 AND e.kind=?4
           AND NOT EXISTS(SELECT 1 FROM wake_deliveries d
                          WHERE d.run=q.run AND d.role=q.target AND d.input_id=q.id)
         ORDER BY e.seq",
    )?;
    let rows = statement
        .query_map(
            params![run, role, engine_core::lifecycle::Input::Queued.phase(), WAKE_FIRED],
            |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    row.get::<_, i64>(1)?,
                    row.get::<_, String>(2)?,
                    row.get::<_, i64>(3)?,
                ))
            },
        )?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let mut settled = 0usize;
    for (input_id, wake_seq, wake_key, cause) in rows {
        crate::input_queue::settle_engine(tx, run, &input_id)?;
        tx.execute(
            "INSERT OR IGNORE INTO wake_deliveries(
                 schema_version,run,role,condition,trigger_seq,wake_key,trigger_kind,
                 activation_key,disposition,wake_seq,input_id,observed_at,updated_at,detail
             ) VALUES(?1,?2,?3,?4,?5,?6,?7,NULL,?8,?9,?10,?11,?11,?12)",
            params![
                SCHEMA_VERSION,
                run,
                role,
                wake_key,
                cause,
                wake_key,
                WAKE_FIRED,
                DeliveryDisposition::RoleRemoved.as_str(),
                wake_seq,
                input_id,
                observed_at,
                PHASE_QUEUED,
            ],
        )?;
        settled += 1;
    }
    Ok(settled)
}

#[cfg(test)]
mod tests {
    use super::*;
    use rusqlite::Connection;
    use serde_json::json;

    #[test]
    fn registration_activation_key_handles_escaped_and_invalid_payloads() -> Result<()> {
        let escaped = r#"{"source":"craftax\u002d\"live\""}"#;
        assert_eq!(
            registration_activation_key(&SignalSource::SourceRegistered, escaped)?,
            Some("source_registration:craftax-\"live\"".to_owned()),
        );
        assert_eq!(
            registration_activation_key(&SignalSource::GlyphSourceRegistered, r#"{"source":"  eval-1  "}"#)?,
            Some("source_registration:eval-1".to_owned()),
        );
        for payload in [
            r#"{"source":"   "}"#,
            r#"{"other":"eval-1"}"#,
            r#"{"source":null}"#,
            r#"{"source":42}"#,
            r#"{"source":["eval-1"]}"#,
            r#"{"source":"#,
        ] {
            assert_eq!(
                registration_activation_key(&SignalSource::SourceRegistered, payload)?,
                None,
                "payload={payload}"
            );
        }
        assert_eq!(
            registration_activation_key(&SignalSource::GradeRecorded, r#"{"source":"eval-1"}"#)?,
            None,
        );
        Ok(())
    }

    #[test]
    fn sibling_registration_dedupe_scopes_to_registration_cycle() -> Result<()> {
        let mut db = Connection::open_in_memory()?;
        db.execute_batch(
            "CREATE TABLE runs(run TEXT PRIMARY KEY);
             CREATE TABLE events(run TEXT,seq INTEGER,kind TEXT,cause INTEGER,payload TEXT,PRIMARY KEY(run,seq));
             INSERT INTO runs VALUES('r');",
        )?;
        db.execute_batch(super::super::SCHEMA)?;
        let tx = db.transaction()?;
        let glyph_kind = crate::glyph_bridge::REGISTERED_KIND;
        let native_kind = "source.registered";
        let activation = "source_registration:craftax";
        let source_payload = json!({"source": "craftax"}).to_string();

        tx.execute(
            "INSERT INTO events VALUES('r',2,?1,1,?2)",
            params![glyph_kind, source_payload],
        )?;
        let entry = NewDelivery {
            run: "r",
            role: "visualizer",
            condition: "glyph",
            trigger_seq: 2,
            wake_key: "signal:glyph.source.registered",
            trigger_kind: glyph_kind,
            activation_key: Some(activation),
            observed_at: 1_000,
        };
        record_queued(&tx, &entry, 10, Some("woken-10"))?;

        // An open (queued) sibling row suppresses the counterpart regardless of distance.
        tx.execute(
            "INSERT INTO events VALUES('r',20,?1,1,?2)",
            params![native_kind, source_payload],
        )?;
        assert!(has_sibling_registration_delivery(&tx, "r", "visualizer", activation, native_kind)?);

        // Once the sibling delivery completes, a distant re-registration with no link fires.
        tx.execute(
            "UPDATE wake_deliveries SET disposition='completed' WHERE run='r' AND trigger_seq=2",
            [],
        )?;
        assert!(!has_sibling_registration_delivery(&tx, "r", "visualizer", activation, native_kind)?);

        // An adjacent sibling within the same registration cycle (no intervening activity) dedupes.
        tx.execute("DELETE FROM events WHERE run='r' AND seq=20", [])?;
        tx.execute(
            "INSERT INTO events VALUES('r',3,?1,1,?2)",
            params![native_kind, source_payload],
        )?;
        assert!(has_sibling_registration_delivery(&tx, "r", "visualizer", activation, native_kind)?);

        // Record seq 3 as deduplicated; intervening source.fact starts a fresh cycle at seq 5.
        record_skipped(
            &tx,
            &NewDelivery {
                condition: "native",
                trigger_seq: 3,
                wake_key: "signal:source.registered",
                trigger_kind: native_kind,
                ..entry
            },
            DeliveryDisposition::Deduplicated,
            None,
            "logical_source_activation",
        )?;
        tx.execute(
            "INSERT INTO events VALUES('r',4,'source.fact',3,?1)",
            params![source_payload],
        )?;
        tx.execute(
            "INSERT INTO events VALUES('r',5,?1,1,?2)",
            params![native_kind, source_payload],
        )?;
        assert!(!has_sibling_registration_delivery(&tx, "r", "visualizer", activation, native_kind)?);
        Ok(())
    }
}
