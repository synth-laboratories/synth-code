use crate::advice::facts::{self, ADVICE_PAUSED};
use crate::domain_refusal::DomainRefusalCode;
use crate::journal::identifier;
use crate::profiles;
use crate::run_facts::{ActorRef, CauseRef};
use crate::surface::native;
use anyhow::{Result, ensure};
use rusqlite::{Connection, OptionalExtension, params};
use serde::{Deserialize, Serialize};
use serde_json::json;

#[derive(Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Pair {
    seed: u64,
    baseline_hash: String,
    candidate_hash: String,
    metric: String,
    baseline: Option<f64>,
    candidate: Option<f64>,
    split: String,
    disposition: String,
}

#[derive(Deserialize, Serialize)]
pub(crate) struct AssessmentReceipt {
    grade: i64,
    profile: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    wake: Option<i64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    steer: Option<i64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    rule_paused: Option<i64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    panel: Option<i64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    notification: Option<i64>,
}

pub fn assess(
    db: &mut Connection,
    run: &str,
    id: &str,
    constraint: i64,
    pair: Pair,
) -> Result<AssessmentReceipt> {
    crate::edition::require(Some(run), crate::edition::EditionFeature::Research)?;
    ensure!(
        identifier(id)
            && matches!(
                pair.metric.as_str(),
                "scout" | "craftax_classic" | "craftax_full"
            )
            && pair.split == "public",
        DomainRefusalCode::InvalidComparison.required(Some(run), "supported_public_comparison")
    );
    ensure!(
        [&pair.baseline_hash, &pair.candidate_hash]
            .iter()
            .all(|s| s.len() == 64 && s.bytes().all(|b| b.is_ascii_hexdigit()))
            && pair.baseline_hash != pair.candidate_hash,
        DomainRefusalCode::InvalidPolicyIdentity.required(Some(run), "distinct_policy_digests")
    );
    ensure!(
        matches!(
            pair.disposition.as_str(),
            "scored" | "not_scored" | "compile_failed" | "refused"
        ),
        DomainRefusalCode::InvalidDisposition.required(Some(run), "supported_disposition")
    );
    ensure!(
        (pair.disposition == "scored") == pair.candidate.is_some(),
        DomainRefusalCode::CandidateMeasurementConflict
            .required(Some(run), "candidate_measurement_matches_disposition")
    );
    let input = serde_json::to_string(&(constraint, &pair))?;
    let tx = db.transaction()?;
    if let Some((prior, result)) = tx
        .query_row(
            "SELECT input,result FROM assessments WHERE run=? AND id=?",
            params![run, id],
            |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?)),
        )
        .optional()?
    {
        ensure!(
            prior == input,
            DomainRefusalCode::AssessmentIdentityConflict
                .required(Some(run), "assessment_matches_previous")
        );
        return Ok(serde_json::from_str(&result)?);
    }
    let constraint_text: String = tx
        .query_row(
            "SELECT json_extract(payload,'$.summary') FROM native_domain_events WHERE run=? AND seq=? AND kind IN ('tanha.constraint.recorded','tanha.constraint.revised')",
            params![run, constraint],
            |r| r.get(0),
        )
        .optional()?
        .ok_or_else(|| DomainRefusalCode::ConstraintRevisionRequired.required(Some(run), "constraint_revision_exists"))?;
    let (rev, profile) = profiles::load_active(&tx, run)?;
    let grade = native::append(
        &tx,
        run,
        native::PAIRED_GRADE,
        constraint,
        json!({"id": id, "pair": pair, "profile": rev}),
        ActorRef::Plugin("research"),
        None,
    )?;
    let mut result = AssessmentReceipt {
        grade,
        profile: rev.clone(),
        wake: None,
        steer: None,
        rule_paused: None,
        panel: None,
        notification: None,
    };
    if profile.wake == "observation" || profile.wake == "decision" {
        let delta = pair.baseline.zip(pair.candidate).map(|(a, b)| b - a);
        let (choice, summary) = match delta {
            Some(d) if d > 0.0 => (
                "replicate",
                "Replicate the gain on another public seed before selecting this policy.",
            ),
            Some(d) if d < 0.0 => (
                "inspect_regression",
                "Inspect the first divergent decision before keeping the edit.",
            ),
            Some(_) => (
                "keep_baseline",
                "Keep the incumbent. The paired score was unchanged.",
            ),
            None => (
                "repair_measurement",
                "Restore comparable measurements before ranking the policies.",
            ),
        };
        let attention = profile.effective_attention();
        attention.validate(run)?;
        let threshold = attention.min_delta;
        let budget = u64::from(attention.limit);
        let automatic = profile.advisor_enabled();
        let previous: Option<String> = tx
            .query_row(
                "SELECT json_extract(payload,'$.choice') FROM native_domain_events \
                 WHERE run=?1 AND kind IN ('research.recommendation.recorded','research.policy.selected') \
                 AND json_extract(payload,'$.choice') IS NOT NULL \
                 AND json_extract(payload,'$.candidate_hash')=?2 \
                 AND json_extract(payload,'$.profile')=?3 \
                 AND json_extract(payload,'$.constraint')=?4 \
                 AND json_extract(payload,'$.baseline_hash')=?5 \
                 AND json_extract(payload,'$.metric')=?6 \
                 ORDER BY seq DESC LIMIT 1",
                params![
                    run,
                    pair.candidate_hash,
                    rev,
                    constraint,
                    pair.baseline_hash,
                    pair.metric
                ],
                |r| r.get(0),
            )
            .optional()?;
        let wakes: u64 = tx.query_row(
            "SELECT count(*) FROM events WHERE run=? AND kind='wake.scheduled' AND json_extract(payload,'$.origin')='advice' AND json_extract(payload,'$.rescheduled_from') IS NULL AND json_extract(payload,'$.profile')=?",
            params![run, rev],
            |r| r.get(0),
        )?;
        let changed = previous.as_deref() != Some(choice)
            && delta.is_none_or(|d| d != 0.0 && d.abs() >= threshold);
        let eligible = profile.wake == "observation" || (profile.wake == "decision" && changed);
        let should_wake = eligible && wakes < budget;
        let docs = if profile.plugin_enabled("memory") {
            crate::documents::context(&tx, run)?
        } else {
            Vec::new()
        };
        let mut cause = grade;
        if should_wake {
            let wake_id = format!("wake-{grade}");
            let wake = facts::wake_schedule(
                &tx,
                run,
                grade,
                &wake_id,
                ActorRef::Engine,
                CauseRef::System("research_policy"),
                json!({
                    "origin":"advice",
                    "role": "side",
                    "profile": rev,
                    "rule": profile.wake,
                    "grade": grade,
                    "constraint": constraint,
                    "constraint_text": constraint_text,
                    "pair": pair,
                    "documents": docs,
                }),
            )?;
            cause = native::append(
                &tx,
                run,
                if automatic {
                    native::POLICY_SELECTED
                } else {
                    native::RECOMMENDATION
                },
                wake,
                json!({
                    "choice": choice,
                    "summary": summary,
                    "grade": grade,
                    "constraint": constraint,
                    "constraint_text": constraint_text,
                    "seed": pair.seed,
                    "candidate_hash": pair.candidate_hash,
                    "baseline_hash": pair.baseline_hash,
                    "metric": pair.metric,
                    "producer": "deterministic-policy",
                    "profile": rev,
                    "documents": docs,
                }),
                ActorRef::Plugin("research"),
                None,
            )?;
            if automatic {
                crate::advice::enqueue(&tx, run, grade, wake, &rev)?;
                result.wake = Some(wake);
            } else {
                facts::wake_disposition(
                    &tx,
                    run,
                    cause,
                    &wake_id,
                    facts::EVENT_GATED_WAKE,
                    facts::WakeDisposition::Fire,
                    json!({"scheduled":wake,"policy":choice}),
                )?;
                result.steer = Some(cause);
            }
        } else if eligible && wakes >= budget {
            let already_paused: bool = tx.query_row(
                "SELECT EXISTS(SELECT 1 FROM events \
                 WHERE run=? AND kind=? \
                 AND json_extract(payload,'$.revision')=? \
                 AND json_extract(payload,'$.cause')='wake_budget_exhausted' \
                 AND seq>(SELECT COALESCE(MAX(seq),0) FROM profiles WHERE run=?))",
                params![run, ADVICE_PAUSED, rev, run],
                |r| r.get(0),
            )?;
            if !already_paused {
                let paused = facts::rule_paused(
                    &tx,
                    run,
                    grade,
                    &profile.wake,
                    "wake_budget_exhausted",
                    json!({
                        "revision": rev,
                        "cause": "wake_budget_exhausted",
                        "rule": profile.wake,
                        "limit": attention.limit,
                        "wakes": wakes,
                        "refusal": DomainRefusalCode::WakeBudgetExhausted.limit(
                            Some(run), "profile_wakes_lt", budget, wakes,
                        ),
                        "grade": grade,
                    }),
                )?;
                result.rule_paused = Some(paused);
                cause = paused;
            }
        }
        let panel = native::append(
            &tx,
            run,
            native::PANEL_REVISED,
            cause,
            json!({
                "grade": grade,
                "seed": pair.seed,
                "summary": summary,
                "profile": rev,
                "choice": choice,
                "delta": delta,
                "constraint": constraint,
                "visual": if delta.is_some() { "paired_scores" } else { "measurement_status" },
            }),
            ActorRef::Plugin("research"),
            None,
        )?;
        result.panel = Some(panel);
        if !automatic && should_wake && attention.notify {
            let notice = facts::notification_requested(&tx, run, panel, grade, summary, None)?;
            let delivered =
                facts::notification_delivered(&tx, run, notice, "journal", ActorRef::Engine)?;
            result.notification = Some(delivered);
        }
    }
    tx.execute(
        "INSERT INTO assessments VALUES(?,?,?,?)",
        params![run, id, input, serde_json::to_string(&result)?],
    )?;
    tx.commit()?;
    Ok(result)
}
