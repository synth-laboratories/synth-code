//! Writer-owned envelopes for scheduling and configuration.
use crate::journal::append_explicit;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use anyhow::Result;
use engine_core::Timestamp;
use engine_core::lifecycle::{Wake, WakeChange};
use rusqlite::{OptionalExtension, Transaction};
use serde::{Deserialize, Serialize};
use serde_json::json;

pub(crate) const WAKE_SCHEDULED: &str = "wake.scheduled";
pub(crate) const WAKE_FIRED: &str = "wake.fired";
pub(crate) const ADVICE_PAUSED: &str = "advice.paused";
pub(crate) const MACHINE_TRANSITION: &str = "machine.transition";

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum WakeOrigin {
    Advice,
    Box,
    Delegated,
    Machine,
    Message,
    Monitor,
}

pub(crate) fn wake_origin(kind: &str, payload: &str) -> Result<Option<WakeOrigin>> {
    if kind != WAKE_SCHEDULED {
        return Ok(None);
    }
    #[derive(Deserialize)]
    struct Scheduled {
        origin: WakeOrigin,
    }
    Ok(Some(serde_json::from_str::<Scheduled>(payload)?.origin))
}

#[derive(Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum MachineAction {
    Message,
    Panel,
    Wake,
    Block,
    Return,
}

#[allow(clippy::too_many_arguments)]
pub(crate) fn machine_transition(
    tx: &Transaction<'_>,
    run: &str,
    source: i64,
    machine: &str,
    from: &str,
    to: &str,
    action: MachineAction,
    turn: Option<&str>,
    detail: impl Serialize,
) -> Result<i64> {
    #[derive(Serialize)]
    struct Transition<'a, T> {
        machine: &'a str,
        from: &'a str,
        to: &'a str,
        action: MachineAction,
        #[serde(flatten)]
        detail: T,
    }
    append_explicit(
        tx,
        run,
        MACHINE_TRANSITION,
        source,
        serde_json::to_value(Transition {
            machine,
            from,
            to,
            action,
            detail,
        })?,
        FactMetadata {
            actor: ActorRef::Engine,
            cause: turn.map_or(CauseRef::System("composition_trigger"), CauseRef::Turn),
            subject: SubjectId::Machine(machine),
            turn,
            kind_version: 1,
        },
    )
}

pub(crate) fn wake_schedule(
    tx: &Transaction<'_>,
    run: &str,
    source: i64,
    id: &str,
    actor: ActorRef<'_>,
    cause: CauseRef<'_>,
    detail: impl Serialize,
) -> Result<i64> {
    wake_fact(tx, run, source, id, actor, cause, WAKE_SCHEDULED, detail)
}

/// Reschedule the committed wake while retaining its original origin and evidence.
pub(crate) fn wake_rescheduled(
    tx: &Transaction<'_>,
    run: &str,
    parent: i64,
    id: &str,
    previous: i64,
) -> Result<i64> {
    Wake::Blocked.advance(&WakeChange::Reschedule { at: Timestamp(0) })?;
    let raw: String = tx.query_row(
        "SELECT json_set(payload, '$.wake_id', ?1, '$.rescheduled_from', ?2)
         FROM events WHERE run=?3 AND seq=?2 AND kind=?4 AND json_type(payload)='object'",
        rusqlite::params![id, previous, run, WAKE_SCHEDULED],
        |row| row.get(0),
    )?;
    append_explicit(
        tx,
        run,
        WAKE_SCHEDULED,
        parent,
        serde_json::from_str::<&serde_json::value::RawValue>(&raw)?,
        FactMetadata {
            actor: ActorRef::Owner,
            cause: CauseRef::System("scheduler_resume"),
            subject: SubjectId::Wake(id),
            turn: None,
            kind_version: 1,
        },
    )
}

pub(crate) enum WakeDisposition {
    Fire,
    Block,
    Supersede,
}

#[allow(clippy::too_many_arguments)]
pub(crate) fn wake_disposition(
    tx: &Transaction<'_>,
    run: &str,
    source: i64,
    id: &str,
    previous: Wake,
    disposition: WakeDisposition,
    detail: impl Serialize,
) -> Result<i64> {
    let (kind, change) = match disposition {
        WakeDisposition::Fire => (WAKE_FIRED, WakeChange::Fire { at: Timestamp(0) }),
        WakeDisposition::Block => ("wake.blocked", WakeChange::Block),
        WakeDisposition::Supersede => ("wake.superseded", WakeChange::Supersede),
    };
    // This wake is gated by a committed event, rather than a clock deadline.
    previous.advance(&change)?;
    wake_fact(
        tx,
        run,
        source,
        id,
        ActorRef::Engine,
        CauseRef::System("wake_dispatch"),
        kind,
        detail,
    )
}

pub(crate) fn wake_fired_for_turn(
    tx: &Transaction<'_>,
    run: &str,
    claim: i64,
    id: &str,
    scheduled: i64,
) -> Result<i64> {
    EVENT_GATED_WAKE.advance(&WakeChange::Fire { at: Timestamp(0) })?;
    let monitor_id: Option<String> = tx.query_row(
        "SELECT json_extract(payload,'$.monitor_id') FROM events WHERE run=? AND seq=?",
        rusqlite::params![run, scheduled],
        |row| row.get(0),
    )?;
    let (key, role, trigger) = claimed_wake(tx, run, id, scheduled)?;
    append_explicit(
        tx,
        run,
        WAKE_FIRED,
        claim,
        json!({
            "key": key,
            "role": role,
            "trigger": trigger,
            "wake_id": id,
            "scheduled": scheduled,
            "turn": id,
            "monitor_id": monitor_id
        }),
        FactMetadata {
            actor: ActorRef::Engine,
            cause: CauseRef::Turn(id),
            subject: SubjectId::Wake(id),
            turn: Some(id),
            kind_version: 1,
        },
    )
}

/// The general `wake.fired` fields of a claimed job turn `id` (the shape `wakes::fire`
/// journals and the TUI wire validates): an advice turn keys on its comparison and is
/// triggered by its grade; a module turn keys on its id and is triggered by `scheduled`.
fn claimed_wake(
    tx: &Transaction<'_>,
    run: &str,
    id: &str,
    scheduled: i64,
) -> Result<(String, String, crate::wakes::Trigger)> {
    // The turn row is written after the claim, so the role comes from what queued it:
    // an advice turn's input target, a module turn's job row.
    let advice: Option<(i64, String)> = tx
        .query_row(
            "SELECT grade,revision FROM advice WHERE run=?1 AND id=?2",
            rusqlite::params![run, id],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?;
    let (key, role, kind, seq) = match advice {
        Some((grade, rev)) => {
            let key = super::comparison_key(tx, run, grade, &rev)?.unwrap_or_else(|| id.to_owned());
            let kind: String = tx.query_row(
                "SELECT kind FROM native_domain_events WHERE run=?1 AND seq=?2",
                rusqlite::params![run, grade],
                |row| row.get(0),
            )?;
            (key, super::delivery::queued_role(tx, run, id)?, kind, grade)
        }
        None => {
            let (role, kind): (String, String) = tx.query_row(
                "SELECT m.role,e.kind FROM module_jobs m JOIN events e ON e.run=m.run AND e.seq=?3 \
                 WHERE m.run=?1 AND m.id=?2",
                rusqlite::params![run, id, scheduled],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )?;
            (id.to_owned(), role, kind, scheduled)
        }
    };
    Ok((key, role, crate::wakes::Trigger::Signal { kind, seq }))
}

pub(crate) const EVENT_GATED_WAKE: Wake = Wake::Scheduled { at: Timestamp(0) };

#[allow(clippy::too_many_arguments)]
fn wake_fact(
    tx: &Transaction<'_>,
    run: &str,
    source: i64,
    id: &str,
    actor: ActorRef<'_>,
    cause: CauseRef<'_>,
    kind: &str,
    detail: impl Serialize,
) -> Result<i64> {
    #[derive(Serialize)]
    struct WakeFact<'a, T> {
        wake_id: &'a str,
        #[serde(flatten)]
        detail: T,
    }
    append_explicit(
        tx,
        run,
        kind,
        source,
        serde_json::to_value(WakeFact {
            wake_id: id,
            detail,
        })?,
        FactMetadata {
            actor,
            cause,
            subject: SubjectId::Wake(id),
            turn: None,
            kind_version: 1,
        },
    )
}

#[derive(Serialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub(crate) enum ConfigScope<'a> {
    Run {
        run: &'a str,
    },
    Role {
        role: &'a str,
        provider: &'a str,
        #[serde(skip_serializing_if = "Option::is_none")]
        model: Option<&'a str>,
    },
}

#[derive(Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum ConfigField {
    Profile,
    Model,
    ServiceTier,
}

pub(crate) fn config_changed<T: Serialize>(
    tx: &Transaction<'_>,
    run: &str,
    parent: Option<i64>,
    scope: ConfigScope<'_>,
    field: ConfigField,
    from: T,
    to: T,
) -> Result<i64> {
    let source = match parent {
        Some(source) => source,
        None => tx.query_row("SELECT max(seq) FROM events WHERE run=?", [run], |r| {
            r.get(0)
        })?,
    };
    let subject = match scope {
        ConfigScope::Run { run } => run,
        ConfigScope::Role { role, .. } => role,
    };
    #[derive(Serialize)]
    struct ConfigChange<'a, T> {
        scope: ConfigScope<'a>,
        field: ConfigField,
        from: T,
        to: T,
        by: &'static str,
    }
    let payload = serde_json::to_value(ConfigChange {
        scope,
        field,
        from,
        to,
        by: "owner",
    })?;
    append_explicit(
        tx,
        run,
        "config.changed",
        source,
        payload,
        FactMetadata {
            actor: ActorRef::Owner,
            cause: CauseRef::System("configuration_command"),
            subject: SubjectId::Config(subject),
            turn: None,
            kind_version: 1,
        },
    )
}

pub(crate) fn rule_paused(
    tx: &Transaction<'_>,
    run: &str,
    source: i64,
    rule: &str,
    reason: &'static str,
    detail: impl Serialize,
) -> Result<i64> {
    #[derive(Serialize)]
    struct Paused<'a, T> {
        job: &'a str,
        reason: &'static str,
        #[serde(flatten)]
        detail: T,
    }
    append_explicit(
        tx,
        run,
        ADVICE_PAUSED,
        source,
        serde_json::to_value(Paused {
            job: rule,
            reason,
            detail,
        })?,
        FactMetadata {
            actor: ActorRef::Engine,
            cause: CauseRef::System(reason),
            subject: SubjectId::Job(rule),
            turn: None,
            kind_version: 1,
        },
    )
}

pub(crate) fn notification_requested(
    tx: &Transaction<'_>,
    run: &str,
    panel: i64,
    grade: i64,
    summary: &str,
    turn: Option<&str>,
) -> Result<i64> {
    let notice_id = format!("panel-{panel}");
    append_explicit(
        tx,
        run,
        "notification.requested",
        panel,
        json!({"notice_id":notice_id,"panel":panel,"grade":grade,"summary":summary}),
        FactMetadata {
            actor: turn.map_or(ActorRef::Engine, |_| ActorRef::Agent("side")),
            cause: turn.map_or(CauseRef::System("notification_policy"), CauseRef::Turn),
            subject: SubjectId::Wake(&notice_id),
            turn,
            kind_version: 1,
        },
    )
}

pub(crate) fn notification_delivered(
    tx: &Transaction<'_>,
    run: &str,
    notice: i64,
    surface: &'static str,
    actor: ActorRef<'_>,
) -> Result<i64> {
    let notice_id: String = tx.query_row(
        "SELECT json_extract(payload,'$.notice_id') FROM events
         WHERE run=? AND seq=? AND kind='notification.requested'",
        rusqlite::params![run, notice],
        |row| row.get(0),
    )?;
    append_explicit(
        tx,
        run,
        "notification.delivered",
        notice,
        json!({"notice_id":notice_id,"notice":notice,"surface":surface}),
        FactMetadata {
            actor,
            cause: CauseRef::System("notification_delivery"),
            subject: SubjectId::Wake(&notice_id),
            turn: None,
            kind_version: 1,
        },
    )
}
