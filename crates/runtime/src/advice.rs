//! A grade may reserve exactly one advisory turn. Advice may steer, revise a panel or request attention.
use crate::run_facts::ActorRef;
use crate::surface::native;
use crate::turn_actor::JobPhase;
use crate::{domain_refusal::DomainRefusalCode, profiles, roles};
use anyhow::{Context, Result, ensure};
use engine_core::lifecycle::Job as JobLifecycle;
use engine_core::lifecycle::Wake as WakeLifecycle;
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use serde_json::json;

mod evidence;
pub(crate) mod facts;
pub(crate) mod jobs;

pub(crate) use evidence::Cohort;
use evidence::{GradeEvidence, PairIdentity, ProviderReply, Wake};

pub const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS advice(run TEXT REFERENCES runs,grade INTEGER,wake INTEGER,revision TEXT,id TEXT,state TEXT,PRIMARY KEY(run,grade),UNIQUE(run,id));
CREATE TABLE IF NOT EXISTS inbox(run TEXT,seq INTEGER,recipient TEXT,message TEXT,consumed INTEGER,PRIMARY KEY(run,seq));
CREATE TABLE IF NOT EXISTS notices(run TEXT,seq INTEGER,delivered INTEGER,PRIMARY KEY(run,seq));";

pub fn enqueue(tx: &Transaction, run: &str, grade: i64, wake: i64, rev: &str) -> Result<()> {
    crate::edition::require(Some(run), crate::edition::EditionFeature::Advisor)?;
    let new_id = format!("wake-{grade}");
    let stale: Vec<String> = {
        let mut q = tx.prepare(
            "SELECT a.id FROM advice a \
             JOIN native_domain_events eg ON eg.run=a.run AND eg.seq=a.grade \
             JOIN native_domain_events cur ON cur.run=?1 AND cur.seq=?2 \
             WHERE a.run=?1 AND a.revision=?3 AND a.state=?4 \
               AND cur.kind='experiment.paired_grade.recorded' AND eg.kind='experiment.paired_grade.recorded' \
               AND coalesce(json_extract(eg.payload,'$.constraint'),eg.cause)=coalesce(json_extract(cur.payload,'$.constraint'),cur.cause) \
               AND json_extract(eg.payload,'$.pair.baseline_hash')=json_extract(cur.payload,'$.pair.baseline_hash') \
               AND json_extract(eg.payload,'$.pair.candidate_hash')=json_extract(cur.payload,'$.pair.candidate_hash') \
               AND json_extract(eg.payload,'$.pair.metric')=json_extract(cur.payload,'$.pair.metric') \
               AND json_extract(eg.payload,'$.pair.split')=json_extract(cur.payload,'$.pair.split') \
             ORDER BY a.rowid",
        )?;
        q.query_map(params![run, grade, rev, JobLifecycle::Ready.phase()], |r| {
            r.get(0)
        })?
        .collect::<Result<Vec<_>, _>>()?
    };
    for old_id in stale {
        let (completed, prior) = jobs::cancel(
            tx,
            jobs::Queue::Advice,
            run,
            &old_id,
            wake,
            "ready",
            jobs::Cancellation::NewerGrade,
        )?;
        facts::wake_disposition(
            tx,
            run,
            completed,
            &old_id,
            prior,
            facts::WakeDisposition::Supersede,
            json!({"superseded_by":new_id,"grade":grade}),
        )?;
    }
    tx.execute(
        "INSERT INTO advice VALUES(?1,?2,?3,?4,?5,?6)",
        params![run, grade, wake, rev, new_id, JobLifecycle::Ready.phase()],
    )?;
    Ok(())
}

fn cohort(
    tx: &Transaction,
    run: &str,
    rev: &str,
    constraint: i64,
    pair: &PairIdentity,
) -> Result<Cohort> {
    let mut stmt = tx.prepare(
        "SELECT seq, json_extract(payload,'$.pair') FROM native_domain_events \
         WHERE run=?1 AND kind='experiment.paired_grade.recorded' \
           AND coalesce(json_extract(payload,'$.constraint'),cause)=?2 \
           AND json_extract(payload,'$.profile')=?3 \
           AND json_extract(payload,'$.pair.baseline_hash')=?4 \
           AND json_extract(payload,'$.pair.candidate_hash')=?5 \
           AND json_extract(payload,'$.pair.metric')=?6 \
           AND json_extract(payload,'$.pair.split')=?7 \
         ORDER BY seq ASC LIMIT 256",
    )?;
    let rows = stmt.query_map(
        params![
            run,
            constraint,
            rev,
            pair.baseline_hash,
            pair.candidate_hash,
            pair.metric,
            pair.split
        ],
        |r| Ok((r.get::<_, i64>(0)?, r.get::<_, String>(1)?)),
    )?;
    let measured = rows
        .map(|row| {
            let (grade, raw) = row?;
            let pair: GradeEvidence =
                serde_json::from_str(&raw).context("read committed cohort grade")?;
            Ok((grade, pair))
        })
        .collect::<Result<Vec<_>>>()?;
    Ok(Cohort::measured(measured))
}

#[allow(clippy::too_many_arguments)]
pub fn wake_delivery(
    tx: &Transaction,
    run: &str,
    id: &str,
    role: &str,
    cause: i64,
    rev: &str,
    payload: &str,
    context: &str,
) -> Result<(String, Option<Cohort>)> {
    let woken: Wake = serde_json::from_str(payload).context("read scheduled advice wake")?;
    ensure!(
        role == "side" && id == format!("wake-{}", woken.grade),
        DomainRefusalCode::WakeIdentityConflict
            .required(Some(run), "wake_turn_identity_matches")
            .with_turn(id)
    );
    if woken.intent.is_some() {
        ensure!(
            tx.query_row(
                "SELECT EXISTS(SELECT 1 FROM advice a JOIN hillclimb_wakes w USING(run,grade) \
                 WHERE a.run=?1 AND a.id=?2 AND a.wake=?3 AND w.profile=?4 AND a.state=?5)",
                params![run, id, cause, rev, JobLifecycle::Ready.phase()],
                |row| row.get::<_, bool>(0),
            )?,
            DomainRefusalCode::HillclimbWakeReservationRequired
                .required(Some(run), "hillclimb_wake_reservation_exists")
                .with_turn(id)
        );
        return Ok((format!("{context} {PROMPT}"), None));
    }
    if let Some(pair) = woken.pair {
        let constraint = woken.constraint.context("missing_wake_constraint")?;
        let snap = cohort(tx, run, rev, constraint, &pair)?;
        let text = format!(
            "{context} Authoritative committed cohort snapshot at claim time (evaluate coverage across all grades here, not just the initial trigger grade): {}. {PROMPT}",
            serde_json::to_string(&snap)?
        );
        return Ok((text, Some(snap)));
    }
    Ok((format!("{context} {PROMPT}"), None))
}

// The actor owns selection and reservation. Only the worker receives the dispatch payload.
pub(crate) fn claim(db: &mut Connection) -> Result<Option<jobs::Claim>> {
    let next = db
        .query_row(
            "SELECT a.run,a.id,a.wake,a.revision,(SELECT rev FROM profiles WHERE run=a.run ORDER BY seq DESC LIMIT 1) \
             FROM advice a WHERE a.state=?1 \
             AND (EXISTS(SELECT 1 FROM hillclimb_wakes hw WHERE hw.run=a.run AND hw.grade=a.grade) \
                  OR NOT EXISTS(SELECT 1 FROM event_time et WHERE et.run=a.run AND et.seq=a.wake AND et.at > strftime('%Y-%m-%dT%H:%M:%fZ','now','-0.150 seconds'))) \
             AND NOT EXISTS(SELECT 1 FROM endings e WHERE e.run=a.run) \
             AND NOT EXISTS(SELECT 1 FROM jobs j JOIN turns t USING(run,id) WHERE j.run=a.run AND t.role='side' AND j.phase IN (?2,?3)) \
             ORDER BY a.rowid LIMIT 1",
            params![JobLifecycle::Ready.phase(), JobPhase::Running.as_str(), JobPhase::Stopping.as_str()],
            |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, String>(1)?,
                    r.get::<_, i64>(2)?,
                    r.get::<_, String>(3)?,
                    r.get::<_, String>(4)?,
                ))
            },
        )
        .optional()?;
    let Some((run, id, wake, rev, active)) = next else {
        if let Some(module) = crate::composition::claim(db)? {
            return Ok(Some(module));
        }
        return next_wake_deadline(db);
    };
    let result = if rev != active {
        Err(anyhow::anyhow!("profile_superseded"))
    } else {
        roles::turn(db, &run, &id, "side", wake)
    };
    let reason = match result {
        Err(error) if crate::journal_contention(&error) => return Err(error),
        Err(error)
            if error
                .downcast_ref::<crate::fault::Refusal>()
                .is_some_and(|refusal| {
                    refusal.code == crate::fault::RefusalCode::WorkerCapacity
                }) =>
        {
            return Ok(None);
        }
        Ok(roles::TurnReservation::Dispatch(work)) => {
            return Ok(Some(jobs::Claim::Dispatch { run, id, work }));
        }
        Ok(_) => "reservation_exists".to_owned(),
        Err(err) => err.to_string(),
    };
    let tx = db.transaction()?;
    let paused = jobs::pause(&tx, jobs::Queue::Advice, &run, &id, wake, &reason, true)?;
    facts::wake_disposition(
        &tx,
        &run,
        paused,
        &id,
        facts::EVENT_GATED_WAKE,
        facts::WakeDisposition::Block,
        json!({"reason":reason}),
    )?;
    tx.commit()?;
    Ok(Some(jobs::Claim::Retry {
        retry_admission: true,
    }))
}

/// Legacy paired grades share a short coalescing window. Arm a one-shot wake
/// only when a ready row needs to finish that window.
fn next_wake_deadline(db: &Connection) -> Result<Option<jobs::Claim>> {
    let wait_ms: Option<u64> = db.query_row(
        "SELECT min(1 + max(0, CAST((julianday(et.at) - julianday('now', '-0.150 seconds')) * 86400000 AS INTEGER))) \
         FROM advice a JOIN event_time et ON et.run=a.run AND et.seq=a.wake \
         WHERE a.state=?1 \
         AND NOT EXISTS(SELECT 1 FROM hillclimb_wakes hw WHERE hw.run=a.run AND hw.grade=a.grade) \
         AND NOT EXISTS(SELECT 1 FROM endings e WHERE e.run=a.run) \
         AND NOT EXISTS(SELECT 1 FROM jobs j JOIN turns t USING(run,id) \
                        WHERE j.run=a.run AND t.role='side' AND j.phase IN (?2,?3))",
        params![JobLifecycle::Ready.phase(), JobPhase::Running.as_str(), JobPhase::Stopping.as_str()],
        |row| row.get(0),
    )?;
    Ok(wait_ms.map(|ready_after_ms| jobs::Claim::Deadline { ready_after_ms }))
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct Decision<Visual> {
    summary: String,
    steer: Option<String>,
    visual: Visual,
    notify: bool,
}

#[derive(Serialize)]
#[serde(rename_all = "snake_case")]
enum Visual {
    PairedScores,
    MeasurementStatus,
    DecisionNote,
}

fn parse_decision(
    result: ProviderReply<'_>,
) -> std::result::Result<Decision<Visual>, (String, String)> {
    if let Some(upstream_reason) = result.reason {
        return Err((
            upstream_reason.to_owned(),
            format!("turn_unresolved:{upstream_reason}"),
        ));
    }
    let text = result.last_message().ok_or_else(|| {
        (
            "missing_advice_message".to_owned(),
            "advisory turn result contained no final text message".to_owned(),
        )
    })?;
    let decision: Decision<String> = serde_json::from_str(text).map_err(|err| {
        (
            "invalid_advice_json".to_owned(),
            format!("failed to parse advisory decision JSON: {err}"),
        )
    })?;
    if decision.summary.trim().is_empty() || decision.summary.len() > 700 {
        return Err((
            "invalid_advice_fields".to_owned(),
            format!(
                "summary must be non-empty and <= 700 bytes (got {} bytes)",
                decision.summary.len()
            ),
        ));
    }
    let visual = match decision.visual.as_str() {
        "paired_scores" => Visual::PairedScores,
        "measurement_status" => Visual::MeasurementStatus,
        "decision_note" => Visual::DecisionNote,
        kind => {
            return Err((
                "invalid_advice_fields".to_owned(),
                format!("unsupported visual kind: {kind}"),
            ));
        }
    };
    if let Some(steer) = decision.steer.as_deref()
        && (steer.trim().is_empty() || steer.len() > 1200)
    {
        return Err((
            "invalid_advice_fields".to_owned(),
            format!(
                "steer must be non-empty and <= 1200 bytes (got {} bytes)",
                steer.len()
            ),
        ));
    }
    Ok(Decision {
        summary: decision.summary,
        steer: decision.steer,
        visual,
        notify: decision.notify,
    })
}

pub const PROMPT: &str = "Interpret the paired evidence and the user's constraints. Return only JSON with summary (1-700 UTF-8 bytes), steer (null or a bounded recommendation for Core), visual (paired_scores, measurement_status or decision_note), and notify (boolean). Include the reason for any intervention. Missing is distinct from zero. For agent messaging or event subscriptions, call the agent messaging tool.";

fn running_advice(tx: &Transaction, run: &str, id: &str) -> Result<Option<(i64, String)>> {
    Ok(tx
        .query_row(
            "SELECT grade,revision FROM advice WHERE run=?1 AND id=?2 AND state=?3",
            params![run, id, JobLifecycle::Running.phase()],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .optional()?)
}

pub(crate) fn fail(
    tx: &Transaction,
    run: &str,
    id: &str,
    seq: i64,
    fault: &crate::fault::EngineFault,
) -> Result<()> {
    if running_advice(tx, run, id)?.is_some() {
        let code = fault.detail.code.name();
        let detail = format!("turn_unresolved:{code}");
        jobs::complete(
            tx,
            jobs::Queue::Advice,
            run,
            id,
            seq,
            jobs::Completion::Failed {
                code,
                detail: &detail,
                fault,
            },
        )?;
    }
    Ok(())
}

pub fn settle<'de, D>(tx: &Transaction, run: &str, id: &str, seq: i64, result: D) -> Result<()>
where
    D: serde::Deserializer<'de>,
    D::Error: std::error::Error + Send + Sync + 'static,
{
    let Some((grade, rev)) = running_advice(tx, run, id)? else {
        return Ok(());
    };
    let result = ProviderReply::deserialize(result).context("read completed advice reply")?;
    let provider = result.provider;
    let provider_turn = result.turn;
    let d = match parse_decision(result) {
        Ok(decision) => decision,
        Err((reason, detail)) => {
            jobs::complete(
                tx,
                jobs::Queue::Advice,
                run,
                id,
                seq,
                jobs::Completion::Failed {
                    code: &reason,
                    detail: &detail,
                    fault: (),
                },
            )?;
            return Ok(());
        }
    };
    let (constraint, pair): (i64, String) = tx.query_row(
        "SELECT coalesce(json_extract(payload,'$.constraint'),cause),json_extract(payload,'$.pair') FROM native_domain_events WHERE run=? AND seq=?",
        params![run, grade],
        |r| Ok((r.get(0)?, r.get(1)?)),
    )?;
    let pair: GradeEvidence = serde_json::from_str(&pair).context("read committed advice grade")?;
    let recommendation = native::append(
        tx,
        run,
        native::RECOMMENDATION,
        seq,
        json!({
            "id": id,
            "role": "side",
            "grade": grade,
            "constraint": constraint,
            "summary": d.summary,
            "seed": pair.seed,
            "candidate_hash": pair.candidate_hash,
            "profile": rev,
            "producer": provider,
            "provider_turn": provider_turn,
        }),
        ActorRef::Agent("side"),
        Some(id),
    )?;
    if let Some(message) = d.steer {
        crate::messaging::advice(tx, run, recommendation, &message)?;
    }
    let panel = native::append(
        tx,
        run,
        native::PANEL_REVISED,
        recommendation,
        json!({
            "grade": grade,
            "constraint": constraint,
            "summary": d.summary,
            "visual": d.visual,
            "seed": pair.seed,
            "profile": rev,
            "producer": "side",
        }),
        ActorRef::Agent("side"),
        Some(id),
    )?;
    let profile = profiles::load_revision(tx, run, &rev)?;
    let enabled = profile.effective_attention().notify;
    if enabled && d.notify {
        let request = facts::notification_requested(tx, run, panel, grade, &d.summary, Some(id))?;
        tx.execute(
            "INSERT INTO notices VALUES(?,?,NULL)",
            params![run, request],
        )?;
    }
    jobs::complete::<()>(
        tx,
        jobs::Queue::Advice,
        run,
        id,
        seq,
        jobs::Completion::Done,
    )?;
    Ok(())
}

#[derive(Serialize)]
pub(crate) struct NoticeAcknowledged {
    seq: i64,
    notice: i64,
    first: bool,
}

pub(crate) fn acknowledge(
    db: &mut Connection,
    run: &str,
    notice: i64,
) -> Result<NoticeAcknowledged> {
    let tx = db.transaction()?;
    let sent: Option<i64> = tx
        .query_row(
            "SELECT delivered FROM notices WHERE run=? AND seq=?",
            params![run, notice],
            |r| r.get(0),
        )
        .optional()?
        .ok_or_else(|| {
            DomainRefusalCode::UnknownNotification.required(Some(run), "notification_exists")
        })?;
    let seq = if let Some(sent) = sent {
        sent
    } else {
        let seq = facts::notification_delivered(
            &tx,
            run,
            notice,
            "terminal",
            crate::run_facts::ActorRef::Owner,
        )?;
        tx.execute(
            "UPDATE notices SET delivered=? WHERE run=? AND seq=?",
            params![seq, run, notice],
        )?;
        seq
    };
    tx.commit()?;
    Ok(NoticeAcknowledged {
        seq,
        notice,
        first: sent.is_none(),
    })
}

/// Recover each run atomically, with a checkpoint in the journal for every
/// ready job that was made non-dispatchable by the daemon restart.
pub(crate) fn recover(db: &mut Connection) -> Result<()> {
    let runs = db.prepare(
        "SELECT run FROM advice WHERE state=?1 UNION SELECT run FROM module_jobs WHERE state=?1 ORDER BY run",
    )?.query_map(params![JobLifecycle::Ready.phase()], |row| row.get::<_, String>(0))?.collect::<Result<Vec<_>, _>>()?;
    for run in runs {
        let tx = db.transaction()?;
        let source: i64 = tx.query_row("SELECT max(seq) FROM events WHERE run=?", [&run], |r| {
            r.get(0)
        })?;
        let mut last = source;
        for queue in jobs::Queue::ALL {
            let table = queue.table();
            let source = queue.source_column();
            let rows = tx
                .prepare(&format!(
                    "SELECT id,{source} FROM {table} WHERE run=?1 AND state=?2 ORDER BY rowid"
                ))?
                .query_map(params![&run, JobLifecycle::Ready.phase()], |r| {
                    Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?))
                })?
                .collect::<Result<Vec<_>, _>>()?;
            for (id, wake) in rows {
                last = jobs::pause(&tx, queue, &run, &id, wake, "daemon_restart", false)?;
            }
        }
        if last != source {
            crate::lifecycle::scheduler_restart(&tx, &run, last)?;
        }
        tx.commit()?;
    }
    Ok(())
}

#[derive(Serialize)]
pub(crate) struct AdviceResumed {
    resumed: u64,
}

pub(crate) fn resume(db: &mut Connection, run: &str) -> Result<AdviceResumed> {
    let tx = db.transaction()?;
    let mut resumed = 0;
    for queue in jobs::Queue::ALL {
        let table = queue.table();
        let source = queue.source_column();
        let rows = tx
            .prepare(&format!(
                "SELECT id,{source},state FROM {table} a WHERE run=?1 AND state IN (?2,?3) \
             AND revision=(SELECT rev FROM profiles WHERE run=a.run ORDER BY seq DESC LIMIT 1) \
             AND NOT EXISTS(SELECT 1 FROM turns t WHERE t.run=a.run AND t.id=a.id) ORDER BY rowid"
            ))?
            .query_map(
                params![
                    run,
                    JobLifecycle::Paused.phase(),
                    WakeLifecycle::Blocked.phase()
                ],
                |row| {
                    Ok((
                        row.get::<_, String>(0)?,
                        row.get::<_, i64>(1)?,
                        row.get::<_, String>(2)?,
                    ))
                },
            )?
            .collect::<Result<Vec<_>, _>>()?;
        for (id, source, state) in rows {
            jobs::resume(&tx, queue, run, &id, source, &state)?;
            resumed += 1;
        }
    }
    if resumed > 0 {
        crate::lifecycle::scheduler_resume(&tx, run)?;
    }
    tx.commit()?;
    Ok(AdviceResumed { resumed })
}

pub fn reserve(tx: &Transaction, run: &str, id: &str, cause: i64, seq: i64) -> Result<()> {
    let wake = tx
        .query_row(
            "SELECT wake,state FROM advice WHERE run=? AND id=?",
            params![run, id],
            |r| Ok((r.get::<_, i64>(0)?, r.get::<_, String>(1)?)),
        )
        .optional()?;
    if let Some((w, state)) = wake {
        ensure!(
            w == cause && state == "ready",
            DomainRefusalCode::WakeIdentityConflict
                .required(Some(run), "wake_reservation_matches")
                .with_turn(id)
        );
        jobs::start(tx, jobs::Queue::Advice, run, id, cause, seq)?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn advice_parser_preserves_json_and_field_errors() -> Result<()> {
        let malformed = json!({"messages": [{"text": "{not-json"}]});
        let (reason, detail) = parse_decision(ProviderReply::deserialize(&malformed)?)
            .err()
            .context("malformed advice JSON must fail")?;
        ensure!(reason == "invalid_advice_json", "got: {reason}");
        ensure!(
            detail.contains("failed to parse advisory decision JSON"),
            "got: {detail}"
        );

        let bad_visual = json!({"messages": [{"text": r#"{"summary":"ok","steer":null,"visual":"bad","notify":false}"#}]});
        let (reason, detail) = parse_decision(ProviderReply::deserialize(&bad_visual)?)
            .err()
            .context("unsupported visual must fail")?;
        ensure!(reason == "invalid_advice_fields", "got: {reason}");
        ensure!(detail.contains("unsupported visual kind"), "got: {detail}");

        let upstream = json!({"outcome": "refused", "reason": "quota"});
        let (reason, detail) = parse_decision(ProviderReply::deserialize(&upstream)?)
            .err()
            .context("upstream refusal must preserve reason")?;
        ensure!(reason == "quota", "got: {reason}");
        ensure!(detail == "turn_unresolved:quota", "got: {detail}");
        Ok(())
    }
}
