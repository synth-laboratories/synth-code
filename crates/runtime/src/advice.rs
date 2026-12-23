//! A grade may reserve exactly one advisory turn. Advice may steer, revise a panel or request attention.
use crate::run_facts::ActorRef;
use crate::set_aside::{self, Row, RowKind};
use crate::surface::native;
use crate::{domain_refusal::DomainRefusalCode, profiles};
use anyhow::{Context, Result, ensure};
use engine_core::lifecycle::Job as JobLifecycle;
use engine_core::lifecycle::Wake as WakeLifecycle;
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use serde_json::json;

mod agent_reply;
pub(crate) mod delivery;
mod evidence;
pub(crate) mod facts;
pub(crate) mod jobs;
pub(crate) mod measurements;
mod newer;

pub(crate) use evidence::Cohort;
pub(crate) use newer::newer_grade;
use evidence::{GradeEvidence, PairIdentity, ProviderReply, Wake};

/// The reason of a grade review that ended without a typed outcome.
pub(crate) const REVIEW_INCOMPLETE: &str = "advisor_review_incomplete";

pub const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS advice(run TEXT REFERENCES runs,grade INTEGER,wake INTEGER,revision TEXT,id TEXT,state TEXT,PRIMARY KEY(run,grade),UNIQUE(run,id));
CREATE TABLE IF NOT EXISTS inbox(run TEXT,seq INTEGER,recipient TEXT,message TEXT,consumed INTEGER,PRIMARY KEY(run,seq));
CREATE TABLE IF NOT EXISTS notices(run TEXT,seq INTEGER,delivered INTEGER,PRIMARY KEY(run,seq));";

pub fn enqueue(tx: &Transaction, run: &str, grade: i64, wake: i64, rev: &str) -> Result<()> {
    crate::edition::require_for_run(tx, run, crate::edition::EditionFeature::Advisor)?; // lane:pubedition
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
    delivery::register(tx, run, grade, rev)
}

/// Prefix of every advice wake key. [`comparison_key`] is the only constructor and
/// [`is_comparison_key`] the only recogniser, so a role's other wakes (`cadence`,
/// agent-chosen keys) never resolve to an advice turn.
const COMPARISON_KEY_PREFIX: &str = "advice:";

/// The wake key of the comparison a grade belongs to. A paired grade keys on profile
/// revision, constraint, baseline, candidate, metric and split, as one JSON array, so
/// grades of one comparison supersede each other. A hillclimb grade keys on its own
/// seq: today's supersession never crosses hillclimb grades, so neither does the key.
/// The registration and the fire-time lookup both build it here; nothing parses it.
/// `None` when `grade` is not a committed grade.
pub(crate) fn comparison_key(
    tx: &Transaction,
    run: &str,
    grade: i64,
    rev: &str,
) -> Result<Option<String>> {
    Ok(tx
        .query_row(
            "SELECT ?5 || CASE kind WHEN ?4 THEN json_array(?3,coalesce(json_extract(payload,'$.constraint'),cause), \
               json_extract(payload,'$.pair.baseline_hash'),json_extract(payload,'$.pair.candidate_hash'), \
               json_extract(payload,'$.pair.metric'),json_extract(payload,'$.pair.split')) \
               WHEN ?6 THEN json_array(?3,'hillclimb',seq) ELSE json_array(?3,kind,seq) END \
             FROM native_domain_events WHERE run=?1 AND seq=?2 AND kind IN (?4,?6,?7)",
            params![run, grade, rev, native::PAIRED_GRADE, COMPARISON_KEY_PREFIX, crate::wakes::condition::HILLCLIMB_GRADE, native::MEASUREMENT_GRADE],
            |r| r.get(0),
        )
        .optional()?)
}

/// Whether a wake key was built by [`comparison_key`].
pub(crate) fn is_comparison_key(key: &str) -> bool {
    key.starts_with(COMPARISON_KEY_PREFIX)
}

/// The advice turn a fired wake keyed `key` becomes: the first ready advice row
/// whose comparison key equals it. `None` means no ready row owns the key.
pub(crate) fn ready_identity(
    tx: &Transaction,
    run: &str,
    key: &str,
) -> Result<Option<crate::wakes::TurnIdentity>> {
    let ready = tx
        .prepare("SELECT grade,wake,revision FROM advice WHERE run=?1 AND state=?2 ORDER BY rowid")?
        .query_map(params![run, JobLifecycle::Ready.phase()], |r| {
            Ok((r.get::<_, i64>(0)?, r.get::<_, i64>(1)?, r.get::<_, String>(2)?))
        })?
        .collect::<Result<Vec<_>, _>>()?;
    for (grade, wake, rev) in ready {
        if comparison_key(tx, run, grade, &rev)?.as_deref() == Some(key) {
            return Ok(Some(crate::wakes::TurnIdentity::Advice { grade, wake }));
        }
    }
    Ok(None)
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

// Command grades carry scalar observations. Only paired evidence has a producer panel.
fn measurement_review(
    context: &str,
    comparison: &measurements::Comparison,
    typed: bool,
    standards: Option<&crate::agent_tools::memory::ReviewStandards>,
) -> Result<String> {
    let values = serde_json::to_string(comparison)?;
    let mut prompt = format!(
        "{context} Committed command measurements for this review: {values}. \
         Compare both candidates with the baseline on these seeds. Cite measurement sequences \
         and job receipts. Report uncertainty and distinguish development gains from promotion. \
         Check the experiment scope before recommending one feasible next test. When held-out \
         evaluation is reserved for the verifier, leave it there. Never promote without held-out evidence. Development \
         scores alone are insufficient. Avoid inferring causes from aggregate scores. \
         Treat these as aggregate-only measurements unless a producer explicitly provides episode rows. \
         Do not ask Core for unavailable breakdowns or more seeds. Use the current task and recent \
         changes to propose one controlled edit that can be judged by the existing metric on the \
         same inputs. Give a rejection criterion. Abstain if you cannot identify such a test."
    );
    if comparison.since_improvement >= 8 {
        prompt.push_str(" The measured search has plateaued. Observations are baseline, latest and best edit. \
            Challenge one assumption behind the current approach using the run goal and evidence. \
            Offer a falsifiable alternative mechanism and an in-scope comparison on the same inputs. \
            Treat prior_reviews as evidence only. Choose a different mechanism from those already proposed. \
            Never assume an accepted test was executed. Avoid requesting new seeds or treating a tie as progress.");
    }
    if let Some(standard) = standards {
        prompt.push_str(" Apply relevant approved standards from this snapshot: ");
        prompt.push_str(&standard.snapshot);
    }
    prompt.push_str(if typed {
        " Close with finish_review. Recommend one actionable change, use no_change if Core is \
         already doing it, or abstain if evidence is insufficient."
    } else {
        " Send an actionable finding to Core with queue_to only if it changes the next step."
    });
    Ok(prompt)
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
    let typed = role == "advisor" && crate::agent_tools::side_tools(tx, run, role)?
        .iter().any(|tool| tool == "finish_review");
    ensure!(
        role == delivery::queued_role(tx, run, id)? && id == format!("wake-{}", woken.grade),
        DomainRefusalCode::WakeIdentityConflict
            .required(Some(run), "wake_turn_identity_matches")
            .with_turn(id)
    );
    if let Some(comparison) = woken.measurements {
        let standards = crate::agent_tools::memory::grade_standards(tx, run, id, role)?;
        let mut prompt = measurement_review(context, &comparison, typed, standards.as_ref())?;
        if typed {
            let citations = serde_json::to_string(&comparison.citations(tx, run)?)?;
            prompt.push_str(&format!(
                " For these observations copy the matching finish_review evidence entries exactly: {citations}. \
                 Preserve the producer source, sequence and receipt together."
            ));
        }
        return Ok((prompt, None));
    }
    // The decision-JSON instruction is the legacy anonymous actor's contract only. A
    // profile agent acts through its typed tools, described by its own profile docs
    // (§0.1); asking it for JSON made the live Advisor drop its steer (SYN-6469).
    let ask = if role == delivery::ADVICE_ROLE {
        format!(" {PROMPT}")
    } else if let Some(standards) = crate::agent_tools::memory::grade_standards(tx, run, id, role)? {
        let snapshot = standards.snapshot;
        let priority = if standards.empty {
            "There is no active scoped standard. Choose the primary panel from the current research question. Identify the outcome the researcher asked about and lead with the producer that measures it. If the requested causal comparison is missing, show the observed outcome and describe the missing comparison."
        } else {
            "Use an applicable scoped standard to choose the first question. If none applies, use the outcome named in the current research question."
        };
        let delivery = if typed {
            "Close this grade review with finish_review. Use recommend to queue one action, no_change to close quietly, or abstain with the missing evidence."
        } else {
            "Deliver an actionable finding to Core with queue_to before finishing the review."
        };
        format!(" Current scoped standards for this review (approved memory snapshot): {snapshot}. {priority} Discover available producers with glyph_summarize({{}}) and inspect unfamiliar fields as needed. {delivery} Lead with the panel that answers that first question. Cite the producer, fact sequence, episode ID, and the original trace or receipt reference from that same row. Include the measured values and units. Ask one question that panel can answer. Put missing evidence or future experiments in a separate sentence. If another producer is essential, say what observation links the two and which panel answers the priority question first.")
    } else if typed {
        " Close this grade review with finish_review. Use recommend to queue one evidence-backed action, no_change to close quietly, or abstain with the missing evidence.".into()
    } else {
        String::new()
    };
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
        return Ok((format!("{context}{ask}"), None));
    }
    if let Some(pair) = woken.pair {
        let constraint = woken.constraint.context("missing_wake_constraint")?;
        let snap = cohort(tx, run, rev, constraint, &pair)?;
        let research_question = if role != delivery::ADVICE_ROLE {
            let question: Option<String> = tx.query_row(
                "SELECT substr(json_extract(payload,'$.summary'),1,2048) FROM native_domain_events
                 WHERE run=? AND seq=? AND kind='tanha.constraint.recorded'",
                params![run, constraint], |row| row.get(0),
            ).optional()?.flatten();
            question.map(|text| format!(" Research question (constraint {constraint}): {text}.")).unwrap_or_default()
        } else {
            String::new()
        };
        let text = format!(
            "{context}{research_question} Authoritative committed cohort snapshot at claim time (evaluate coverage across all grades here, not just the initial trigger grade): {}.{ask}",
            serde_json::to_string(&snap)?
        );
        return Ok((text, Some(snap)));
    }
    Ok((format!("{context}{ask}"), None))
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct Decision<Visual> {
    summary: String,
    steer: Option<String>,
    visual: Visual,
    notify: bool,
}

/// `visual` as models return it: the bare kind the prompt asks for, or a one-entry
/// object keyed by the kind (`{"decision_note": "<note>"}`). The note is display text
/// the panel does not carry; `summary` is the panel's text.
#[derive(Debug, Deserialize)]
#[serde(untagged)]
enum VisualReply {
    Kind(String),
    Keyed(std::collections::BTreeMap<String, String>),
}

impl VisualReply {
    fn kind(&self) -> Option<&str> {
        match self {
            Self::Kind(kind) => Some(kind),
            Self::Keyed(map) if map.len() == 1 => map.keys().next().map(String::as_str),
            Self::Keyed(_) => None,
        }
    }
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
    let decision: Decision<VisualReply> = serde_json::from_str(text).map_err(|err| {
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
    let visual = match decision.visual.kind() {
        Some("paired_scores") => Visual::PairedScores,
        Some("measurement_status") => Visual::MeasurementStatus,
        Some("decision_note") => Visual::DecisionNote,
        kind => {
            return Err((
                "invalid_advice_fields".to_owned(),
                format!("unsupported visual kind: {kind:?}"),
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

pub const PROMPT: &str = r#"Interpret the paired evidence and the user's constraints. Return only JSON with summary (1-700 UTF-8 bytes), steer (null or a bounded recommendation for Core), visual (one bare string: "paired_scores", "measurement_status" or "decision_note"), and notify (boolean). Include the reason for any intervention. Missing is distinct from zero. For agent messaging or event subscriptions, call the agent messaging tool."#;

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

/// The last message text of a settled turn's uncompacted receipt.
pub(crate) fn final_text(receipt: &serde_json::value::RawValue) -> Option<String> {
    let reply: ProviderReply<'_> = serde_json::from_str(receipt.get()).ok()?;
    reply.last_message().map(str::to_owned)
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
    let role: String = tx.query_row(
        "SELECT role FROM turns WHERE run=?1 AND id=?2",
        params![run, id],
        |r| r.get::<_, String>(0),
    )?;
    if role != delivery::ADVICE_ROLE && result.reason.is_none() {
        let incomplete = role == "advisor"
            && crate::agent_tools::side_tools(tx, run, &role)?
                .iter()
                .any(|tool| tool == "finish_review")
            && crate::review_handoff::mark_incomplete(tx, run, id, &role, seq)?;
        return settle_agent(tx, run, id, seq, result.last_message(), incomplete);
    }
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

/// Preserve the missing-handoff fact even for a legacy JSON reply. Report
/// the specific routing failure so the operator can tell that Core never
/// received the steer. Plain prose cannot substitute for a required review.
fn settle_agent(
    tx: &Transaction,
    run: &str,
    id: &str,
    seq: i64,
    final_text: Option<&str>,
    incomplete: bool,
) -> Result<()> {
    let completion = match agent_reply::classify(final_text) {
        agent_reply::AgentReply::Acted if incomplete => jobs::Completion::Failed {
            code: REVIEW_INCOMPLETE,
            detail: "Advisor ended the grade review without a committed outcome",
            fault: (),
        },
        agent_reply::AgentReply::Acted => jobs::Completion::Done,
        agent_reply::AgentReply::LegacyDecision(fields) => {
            let detail = fields.detail();
            return jobs::complete(
                tx,
                jobs::Queue::Advice,
                run,
                id,
                seq,
                jobs::Completion::Failed {
                    code: agent_reply::UNROUTED_DECISION,
                    detail: &detail,
                    fault: (),
                },
            )
            .map(drop);
        }
    };
    jobs::complete::<()>(tx, jobs::Queue::Advice, run, id, seq, completion)?;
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
        let row = Row::new(RowKind::PausedReviews, &run, &run);
        set_aside::guard_startup(db, row, |db| pause_after_restart(db, &run))?;
    }
    Ok(())
}

fn pause_after_restart(db: &mut Connection, run: &str) -> Result<()> {
    let tx = db.transaction()?;
    let source: i64 = tx.query_row("SELECT max(seq) FROM events WHERE run=?", [run], |r| r.get(0))?;
    let mut last = source;
    for queue in jobs::Queue::ALL {
        let table = queue.table();
        let source = queue.source_column();
        let grade = match queue {
            jobs::Queue::Advice => "grade,revision",
            jobs::Queue::Module => "NULL,NULL",
        };
        let rows = tx
            .prepare(&format!(
                "SELECT id,{source},{grade} FROM {table} WHERE run=?1 AND state=?2 ORDER BY rowid"
            ))?
            .query_map(params![run, JobLifecycle::Ready.phase()], |r| {
                Ok((r.get::<_, String>(0)?, r.get(1)?, r.get::<_, Option<i64>>(2)?, r.get::<_, Option<String>>(3)?))
            })?
            .collect::<Result<Vec<_>, _>>()?;
        for (id, wake, grade, rev) in rows {
            // An unfired advice wake delivers its row after the restart.
            if let (Some(grade), Some(rev)) = (grade, rev.as_deref())
                && delivery::wake_live(&tx, run, grade, rev)?
            {
                continue;
            }
            last = jobs::pause(&tx, queue, run, &id, wake, "daemon_restart", false)?;
        }
    }
    if last != source {
        crate::lifecycle::scheduler_restart(&tx, run, last)?;
    }
    Ok(tx.commit()?)
}

#[derive(Serialize)]
pub(crate) struct AdviceResumed {
    pub(crate) resumed: u64,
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
#[path = "advice/delivery_tests.rs"]
mod delivery_tests;

#[cfg(test)]
mod tests {
    use super::*;


    #[test]
    fn command_review_uses_job_evidence_and_respects_verifier_scope() -> Result<()> {
        let rows = [("baseline", 1.0), ("a", 2.0), ("b", 3.0)];
        let comparison = serde_json::from_value(json!({
            "metric":"score", "higher_is_better":true, "seed_count":8,
            "observations": rows.iter().enumerate().map(|(i, (candidate, value))|
                json!({"candidate":candidate,"seq":i+1,"value":value,"job":format!("job-{i}")})
            ).collect::<Vec<_>>()
        }))?;
        let standard = crate::agent_tools::memory::ReviewStandards {
            snapshot: "retain coverage".to_owned(), empty: false,
        };
        for typed in [true, false] {
            let prompt = measurement_review("development", &comparison, typed, Some(&standard))?;
            for evidence in ["job-2", "retain coverage", "reserved for the verifier", "Never promote"] {
                assert!(prompt.contains(evidence));
            }
            assert_eq!(prompt.contains("finish_review"), typed);
            assert_eq!(prompt.contains("queue_to"), !typed);
            assert!(!prompt.contains("glyph_summarize"));
        }
        Ok(())
    }

    fn comparison_journal() -> Result<Connection> {
        let db = Connection::open_in_memory()?;
        db.execute_batch(
            "CREATE TABLE runs(id TEXT PRIMARY KEY); INSERT INTO runs VALUES('r');
             CREATE TABLE native_domain_events(run TEXT,seq INTEGER,kind TEXT,cause INTEGER,payload TEXT);",
        )?;
        db.execute_batch(SCHEMA)?;
        let grade = |seq: i64, candidate: &str| {
            let payload = json!({"constraint":1,"pair":{"baseline_hash":"b",
                "candidate_hash":candidate,"metric":"m","split":"s"}});
            (seq, payload.to_string())
        };
        for (seq, payload) in [grade(2, "c"), grade(3, "c"), grade(4, "d")] {
            db.execute(
                "INSERT INTO native_domain_events VALUES('r',?1,?2,0,?3)",
                params![seq, native::PAIRED_GRADE, payload],
            )?;
        }
        db.execute("INSERT INTO native_domain_events VALUES('r',5,'hillclimb.grade.recorded',0,'{}')", [])?;
        Ok(db)
    }

    /// Guards: the key covers every comparison field (dropping candidate from
    /// `comparison_key` makes grades 2 and 4 collide), includes the revision, and
    /// only ready rows own a key (dropping the state filter resolves a running row).
    #[test]
    fn comparison_key_resolves_only_ready_rows_of_the_same_comparison() -> Result<()> {
        let mut db = comparison_journal()?;
        let tx = db.transaction()?;
        let same_a = comparison_key(&tx, "r", 2, "rev")?.context("grade 2 key")?;
        let same_b = comparison_key(&tx, "r", 3, "rev")?.context("grade 3 key")?;
        let other = comparison_key(&tx, "r", 4, "rev")?.context("grade 4 key")?;
        ensure!(same_a == same_b, "same comparison, same key");
        ensure!(same_a != other, "different candidate, different key");
        ensure!(comparison_key(&tx, "r", 2, "rev2")? != Some(same_a.clone()), "revision is keyed");
        ensure!(comparison_key(&tx, "r", 1, "rev")?.is_none(), "a non-grade has no key");
        ensure!(is_comparison_key(&same_a) && !is_comparison_key("cadence"), "keys are recognised");

        tx.execute("INSERT INTO advice VALUES('r',2,10,'rev','wake-2',?1)", [JobLifecycle::Running.phase()])?;
        ensure!(ready_identity(&tx, "r", &same_a)?.is_none(), "running row owns no key");
        tx.execute("INSERT INTO advice VALUES('r',3,11,'rev','wake-3',?1)", [JobLifecycle::Ready.phase()])?;
        tx.execute("INSERT INTO advice VALUES('r',4,12,'rev','wake-4',?1)", [JobLifecycle::Ready.phase()])?;
        ensure!(
            ready_identity(&tx, "r", &same_a)?
                == Some(crate::wakes::TurnIdentity::Advice { grade: 3, wake: 11 })
        );
        ensure!(
            ready_identity(&tx, "r", &other)?
                == Some(crate::wakes::TurnIdentity::Advice { grade: 4, wake: 12 })
        );
        Ok(())
    }

    /// Guard (owner decision H): each hillclimb grade keys alone, as today's
    /// supersession never crosses hillclimb grades. Keying hillclimb on anything
    /// shared (dropping `seq` from the hillclimb arm) fails the inequality.
    #[test]
    fn hillclimb_grades_key_per_grade() -> Result<()> {
        let mut db = comparison_journal()?;
        db.execute("INSERT INTO native_domain_events VALUES('r',6,'hillclimb.grade.recorded',0,'{}')", [])?;
        let tx = db.transaction()?;
        let five = comparison_key(&tx, "r", 5, "rev")?.context("hillclimb grade 5 key")?;
        let six = comparison_key(&tx, "r", 6, "rev")?.context("hillclimb grade 6 key")?;
        ensure!(five != six, "two hillclimb grades never share a key");
        ensure!(is_comparison_key(&five), "hillclimb keys are advice keys");
        tx.execute("INSERT INTO advice VALUES('r',5,13,'rev','wake-5',?1)", [JobLifecycle::Ready.phase()])?;
        ensure!(
            ready_identity(&tx, "r", &five)?
                == Some(crate::wakes::TurnIdentity::Advice { grade: 5, wake: 13 })
        );
        ensure!(ready_identity(&tx, "r", &six)?.is_none(), "grade 6 has no ready row");
        Ok(())
    }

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

        // SYN-6469: the keyed-object shape models return is read as its kind; a
        // multi-key object is still refused.
        let keyed = json!({"messages": [{"text": r#"{"summary":"ok","steer":"hold","visual":{"decision_note":"why"},"notify":false}"#}]});
        let decision = parse_decision(ProviderReply::deserialize(&keyed)?)
            .map_err(|(reason, detail)| anyhow::anyhow!("{reason}: {detail}"))?;
        ensure!(matches!(decision.visual, Visual::DecisionNote) && decision.steer.as_deref() == Some("hold"));
        let ambiguous = json!({"messages": [{"text": r#"{"summary":"ok","steer":null,"visual":{"decision_note":"a","paired_scores":"b"},"notify":false}"#}]});
        let (reason, _) = parse_decision(ProviderReply::deserialize(&ambiguous)?)
            .err()
            .context("a two-kind visual must fail")?;
        ensure!(reason == "invalid_advice_fields", "got: {reason}");

        let upstream = json!({"outcome": "refused", "reason": "quota"});
        let (reason, detail) = parse_decision(ProviderReply::deserialize(&upstream)?)
            .err()
            .context("upstream refusal must preserve reason")?;
        ensure!(reason == "quota", "got: {reason}");
        ensure!(detail == "turn_unresolved:quota", "got: {detail}");
        Ok(())
    }
}
