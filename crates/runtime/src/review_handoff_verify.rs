//! Evidence, paired-world receipt, interval, and scope-freshness verification for `finish_review`.

use anyhow::Result;
use rusqlite::{OptionalExtension, Transaction, params};
use serde::Deserialize;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

use super::{
    ConfidenceIntervalArg, DecisionAdvice, EvidenceRef, FINISHED, MAX_LOCATOR_BYTES, Outcome,
    PairedWorldRef, ReviewArgs, ReviewDisposition, ReviewScope, STATE_FACT_KIND, VerifiedWorld,
    bounded, review_refused, scope,
};
use crate::surface::paired::{
    Hillclimb, MEAN_DELTA_TOLERANCE, PAIRED_EVIDENCE_KIND, criterion_snapshot,
    state_fact_fingerprint,
};
use crate::tool_registry::{StepContext, ToolDispatch};

pub(super) enum EvidenceOutcome {
    Verified(Value, Option<VerifiedWorld>),
    Refused(ToolDispatch),
}

fn validate_interval(
    ci: &ConfidenceIntervalArg,
    bound_board: Option<&Hillclimb>,
) -> std::result::Result<(), &'static str> {
    if !ci.low.is_finite() || !ci.high.is_finite() || ci.low > ci.high {
        return Err("confidence_interval bounds must be finite with low <= high.");
    }
    if let Some(mean) = ci.mean
        && (!mean.is_finite()
            || mean < ci.low - MEAN_DELTA_TOLERANCE
            || mean > ci.high + MEAN_DELTA_TOLERANCE)
    {
        return Err("confidence_interval mean must be finite and lie within [low, high].");
    }
    if let Some(pairs) = ci.pairs
        && pairs < 2
    {
        return Err("confidence_interval requires pairs >= 2.");
    }
    if let Some(ref method) = ci.method
        && !bounded(method, MAX_LOCATOR_BYTES)
    {
        return Err("confidence_interval method must be bounded single-line text.");
    }
    if let Some(board) = bound_board {
        let (Some(low), Some(high)) = (board.held_out.ci_low, board.held_out.ci_high) else {
            return Err("bound source fact does not carry a confidence interval.");
        };
        if !low.is_finite()
            || !high.is_finite()
            || (ci.low - low).abs() > MEAN_DELTA_TOLERANCE
            || (ci.high - high).abs() > MEAN_DELTA_TOLERANCE
        {
            return Err("confidence_interval does not match the bound source fact.");
        }
    }
    Ok(())
}

fn load_source_fact(
    tx: &Transaction<'_>,
    run: &str,
    source: &str,
    seq: i64,
) -> Result<Option<(String, Value, Option<Hillclimb>)>> {
    let payload: Option<String> = tx
        .query_row(
            "SELECT payload FROM events
             WHERE run=?1 AND seq=?2 AND kind='source.fact'
               AND json_extract(payload,'$.source')=?3",
            params![run, seq, source],
            |row| row.get(0),
        )
        .optional()?;
    let Some(raw) = payload else {
        return Ok(None);
    };
    let digest = format!("{:x}", Sha256::digest(raw.as_bytes()));
    let fact: Value = serde_json::from_str(&raw)?;
    let board = fact
        .pointer("/payload/hillclimb")
        .filter(|node| node.get("paired_worlds").is_some())
        .and_then(|node| serde_json::from_value::<Hillclimb>(node.clone()).ok());
    Ok(Some((digest, fact, board)))
}

/// A native command measurement cites the job whose successful readback Core recorded.
pub(super) fn command_measurement_job(fact: &Value, source: &str, record: &str) -> bool {
    source == "native-experiment"
        && fact.get("kind").and_then(Value::as_str) == Some(crate::surface::native::MEASUREMENT_GRADE)
        && fact.pointer("/payload/job").and_then(Value::as_str) == Some(record)
}

pub(super) fn record_exists(value: &Value, record: &str) -> bool {
    match value {
        Value::Object(fields) => fields.iter().any(|(field, value)| {
            let identifies_record = matches!(
                field.as_str(),
                "id" | "key"
                    | "ref"
                    | "record"
                    | "ticket"
                    | "episode"
                    | "trial"
                    | "trace"
                    | "rollout"
                    | "receipt"
                    | "candidate_hash"
                    | "baseline_hash"
            ) || field.ends_with("_id")
                || field.ends_with("_ref")
                || field.ends_with("_receipt")
                || field.ends_with("_record");
            (identifies_record && value.as_str() == Some(record))
                || (field == record && matches!(value, Value::Object(_) | Value::Array(_)))
                || record_exists(value, record)
        }),
        Value::Array(values) => values.iter().any(|value| record_exists(value, record)),
        _ => false,
    }
}

fn unverified_evidence(index: usize, source: &str) -> ToolDispatch {
    let locator = if source == "tanha" {
        "Use the Tanha entry's read_receipt_seq and id from this turn."
    } else {
        "Use the producer fact sequence and an exact episode ID or receipt from its payload."
    };
    review_refused(
        "review_evidence_unverified",
        format!("evidence[{index}] could not be verified. {locator} Retry with valid evidence."),
    )
}

pub(super) fn verify_evidence_ref(
    tx: &Transaction<'_>,
    step: &StepContext<'_>,
    scope: &ReviewScope,
    index: usize,
    reference: &EvidenceRef,
) -> Result<EvidenceOutcome> {
    if reference.seq <= 0
        || reference.seq >= step.cause
        || !bounded(&reference.source, MAX_LOCATOR_BYTES)
        || !bounded(&reference.record, MAX_LOCATOR_BYTES)
    {
        return Ok(EvidenceOutcome::Refused(unverified_evidence(index, &reference.source)));
    }
    if reference.source == "tanha" {
        let standard: Option<String> = tx
            .query_row(
                "SELECT e.payload FROM events e JOIN fact_metadata f USING(run,seq)
             WHERE e.run=? AND e.seq=? AND e.kind='memory.read.recorded'
             AND f.turn=? AND json_extract(e.payload,'$.store')='tanha'
             AND json_extract(e.payload,'$.id')=?",
                params![step.run, reference.seq, step.turn, reference.record],
                |row| row.get(0),
            )
            .optional()?;
        return match standard {
            Some(payload) => {
                let fact: Value = serde_json::from_str(&payload)?;
                Ok(EvidenceOutcome::Verified(
                    json!({
                        "source": "tanha", "seq": reference.seq, "record": reference.record,
                        "scope": fact["scope"], "revision": fact["commit"], "sha256": fact["sha256"],
                    }),
                    None,
                ))
            }
            None => Ok(EvidenceOutcome::Refused(unverified_evidence(index, &reference.source))),
        };
    }
    if let ReviewScope::PairedProducer(paired) = scope {
        if reference.source != paired.source {
            return Ok(EvidenceOutcome::Refused(review_refused(
                "review_wrong_source",
                format!(
                    "evidence[{index}] references source '{}', expected '{}'.",
                    reference.source, paired.source
                ),
            )));
        }
        if reference.seq != paired.source_fact_seq {
            return Ok(EvidenceOutcome::Refused(review_refused(
                "review_source_fact_stale",
                format!(
                    "evidence[{index}] references seq {}, expected bound source fact {}.",
                    reference.seq, paired.source_fact_seq
                ),
            )));
        }
    }
    let Some((sha256, fact, board)) = load_source_fact(tx, step.run, &reference.source, reference.seq)? else {
        return Ok(EvidenceOutcome::Refused(unverified_evidence(index, &reference.source)));
    };
    if let Some(board) = board {
        return match board.resolve_world_record(&reference.record) {
            Ok(Some(matched)) => {
                let verified = VerifiedWorld {
                    source: reference.source.clone(),
                    seq: reference.seq,
                    world: matched.world,
                    seed_rollout: matched.seed_rollout,
                    champion_rollout: matched.champion_rollout,
                    sha256,
                };
                let value = verified.to_evidence_value(&reference.record);
                Ok(EvidenceOutcome::Verified(value, Some(verified)))
            }
            Ok(None) => Ok(EvidenceOutcome::Refused(review_refused(
                "review_world_not_found",
                format!(
                    "evidence[{index}] record '{}' was not found in paired_worlds at seq {}.",
                    reference.record, reference.seq
                ),
            ))),
            Err(()) => Ok(EvidenceOutcome::Refused(review_refused(
                "review_rollout_mismatch",
                format!(
                    "evidence[{index}] record '{}' lacks unique seed_rollout and champion_rollout receipts.",
                    reference.record
                ),
            ))),
        };
    }
    if !command_measurement_job(&fact, &reference.source, &reference.record)
        && !fact
            .get("payload")
            .is_some_and(|value| record_exists(value, &reference.record))
    {
        return Ok(EvidenceOutcome::Refused(unverified_evidence(index, &reference.source)));
    }
    Ok(EvidenceOutcome::Verified(
        json!({
            "source": reference.source, "seq": reference.seq, "record": reference.record,
            "sha256": sha256,
        }),
        None,
    ))
}

pub(super) fn verify_paired_world_ref(
    tx: &Transaction<'_>,
    step: &StepContext<'_>,
    scope: &ReviewScope,
    index: usize,
    reference: &PairedWorldRef,
) -> Result<std::result::Result<VerifiedWorld, ToolDispatch>> {
    if reference.seq <= 0
        || reference.seq >= step.cause
        || !bounded(&reference.source, MAX_LOCATOR_BYTES)
        || !bounded(&reference.world, MAX_LOCATOR_BYTES)
        || !bounded(&reference.seed_rollout, MAX_LOCATOR_BYTES)
        || !bounded(&reference.champion_rollout, MAX_LOCATOR_BYTES)
    {
        return Ok(Err(review_refused(
            "review_evidence_unverified",
            format!("paired_worlds[{index}] contains an invalid locator or sequence."),
        )));
    }
    if let ReviewScope::PairedProducer(paired) = scope {
        if reference.source != paired.source {
            return Ok(Err(review_refused(
                "review_wrong_source",
                format!(
                    "paired_worlds[{index}] references source '{}', expected '{}'.",
                    reference.source, paired.source
                ),
            )));
        }
        if reference.seq != paired.source_fact_seq {
            return Ok(Err(review_refused(
                "review_source_fact_stale",
                format!(
                    "paired_worlds[{index}] references seq {}, expected bound source fact {}.",
                    reference.seq, paired.source_fact_seq
                ),
            )));
        }
    }
    let Some((sha256, _, Some(board))) =
        load_source_fact(tx, step.run, &reference.source, reference.seq)?
    else {
        return Ok(Err(review_refused(
            "review_evidence_unverified",
            format!("paired_worlds[{index}] does not resolve to a paired producer source fact."),
        )));
    };
    match board.resolve_world_record(&reference.world) {
        Ok(Some(matched)) if matched.world == reference.world => {
            if matched.seed_rollout != reference.seed_rollout
                || matched.champion_rollout != reference.champion_rollout
            {
                return Ok(Err(review_refused(
                    "review_rollout_mismatch",
                    format!(
                        "paired_worlds[{index}] rollout receipts do not match world '{}'.",
                        reference.world
                    ),
                )));
            }
            Ok(Ok(VerifiedWorld {
                source: reference.source.clone(),
                seq: reference.seq,
                world: matched.world,
                seed_rollout: matched.seed_rollout,
                champion_rollout: matched.champion_rollout,
                sha256,
            }))
        }
        Ok(_) => Ok(Err(review_refused(
            "review_world_not_found",
            format!(
                "paired_worlds[{index}] world '{}' was not found at seq {}.",
                reference.world, reference.seq
            ),
        ))),
        Err(()) => Ok(Err(review_refused(
            "review_rollout_mismatch",
            format!(
                "paired_worlds[{index}] world '{}' lacks unique paired rollout receipts.",
                reference.world
            ),
        ))),
    }
}

pub(super) fn validate_scope_bindings(
    tx: &Transaction<'_>,
    step: &StepContext<'_>,
    scope: &ReviewScope,
    args: &ReviewArgs,
) -> Result<std::result::Result<(), ToolDispatch>> {
    let has_paired_pins = args.source_fact_seq.is_some()
        || args.source_fact_id.is_some()
        || args.criterion_digest.is_some();
    let has_producer_citation =
        args.evidence.iter().any(|reference| reference.source != "tanha") || !args.paired_worlds.is_empty();
    let bound_board = match scope {
        ReviewScope::NativeGrade(_) => {
            if has_paired_pins {
                return Ok(Err(review_refused(
                    "review_scope_mismatch",
                    "source_fact_seq, source_fact_id, and criterion_digest require a paired producer review scope.",
                )));
            }
            None
        }
        ReviewScope::PairedProducer(paired) => {
            if args.decision == Some(DecisionAdvice::Advance) {
                return Ok(Err(review_refused(
                    "paired_review_cannot_authorize_advance",
                    "Paired producer reviews cannot recommend advance; Core advance requires a native grade binding.",
                )));
            }
            let active_criterion = criterion_snapshot(tx, step.run, &paired.source)?;
            if active_criterion.criterion_digest != paired.criterion_digest {
                return Ok(Err(review_refused(
                    "review_criterion_stale",
                    "The active owner review criterion changed after this paired signal was emitted.",
                )));
            }
            if let Some(ref expected_digest) = args.criterion_digest
                && expected_digest != &paired.criterion_digest
            {
                return Ok(Err(review_refused(
                    "review_criterion_stale",
                    "criterion_digest does not match the bound owner review criterion revision.",
                )));
            }
            let state = paired_scope_state_status(
                tx,
                step.run,
                &paired.source,
                paired.signal_seq,
                paired.source_fact_seq,
                paired.fingerprint.as_deref(),
            )?;
            if !state.is_current {
                return Ok(Err(review_refused(
                    "review_source_fact_stale",
                    format!(
                        "Bound source fact {} (signal {}) has been superseded (head {:?}, latest signal {:?}).",
                        paired.source_fact_seq,
                        paired.signal_seq,
                        state.head_seq,
                        state.latest_signal_seq,
                    ),
                )));
            }
            if let Some(expected_seq) = args.source_fact_seq
                && expected_seq != paired.source_fact_seq
            {
                return Ok(Err(review_refused(
                    "review_source_fact_stale",
                    format!(
                        "source_fact_seq {expected_seq} does not match bound source fact {}.",
                        paired.source_fact_seq
                    ),
                )));
            }
            if let Some(ref expected_id) = args.source_fact_id
                && expected_id != &paired.source_fact_id
            {
                return Ok(Err(review_refused(
                    "review_source_fact_mismatch",
                    "source_fact_id does not match the bound producer source fact.",
                )));
            }
            if matches!(args.outcome, Outcome::NoChange) && !paired.withdrawn && !has_producer_citation {
                return Ok(Err(review_refused(
                    "review_citations_required",
                    "Paired producer no_change reviews require at least one verified producer citation unless evidence was withdrawn.",
                )));
            }
            if args.disposition == Some(ReviewDisposition::Satisfied)
                && paired.signal_disposition != Some(ReviewDisposition::Satisfied)
            {
                return Ok(Err(review_refused(
                    "review_disposition_mismatch",
                    "Cannot record disposition satisfied when the verified paired signal disposition is not satisfied.",
                )));
            }
            load_source_fact(tx, step.run, &paired.source, paired.source_fact_seq)?
                .and_then(|(_, _, board)| board)
        }
    };
    if args.disposition == Some(ReviewDisposition::Satisfied) && !has_producer_citation {
        return Ok(Err(review_refused(
            "review_citations_required",
            "Disposition satisfied requires at least one verified producer citation.",
        )));
    }
    if let Some(ref ci) = args.confidence_interval
        && let Err(reason) = validate_interval(ci, bound_board.as_ref())
    {
        return Ok(Err(review_refused("review_interval_invalid", reason)));
    }
    Ok(Ok(()))
}

struct PairedScopeStatus {
    is_current: bool,
    latest_withdrawn: bool,
    head_seq: Option<i64>,
    latest_signal_seq: Option<i64>,
}

#[derive(Deserialize)]
struct LatestSignalHeader {
    #[serde(default)]
    withdrawn: bool,
}

fn paired_scope_state_status(
    tx: &Transaction<'_>,
    run: &str,
    source: &str,
    signal_seq: i64,
    source_fact_seq: i64,
    pinned_fingerprint: Option<&str>,
) -> Result<PairedScopeStatus> {
    let latest_signal: Option<(i64, String)> = tx
        .query_row(
            "SELECT seq, payload FROM events
             WHERE run=?1 AND kind=?2 AND json_extract(payload,'$.source')=?3
             ORDER BY seq DESC LIMIT 1",
            params![run, PAIRED_EVIDENCE_KIND, source],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?;
    let head_seq: Option<i64> = tx
        .query_row(
            "SELECT seq FROM surface_fact_heads WHERE run=?1 AND source=?2 AND kind=?3",
            params![run, source, STATE_FACT_KIND],
            |row| row.get(0),
        )
        .optional()?;
    let (latest_signal_seq, latest_withdrawn) = match latest_signal {
        Some((seq, raw)) => {
            let withdrawn = serde_json::from_str::<LatestSignalHeader>(&raw)
                .map_or(true, |header| header.withdrawn);
            (Some(seq), withdrawn)
        }
        None => (None, false),
    };
    if latest_signal_seq != Some(signal_seq) {
        return Ok(PairedScopeStatus {
            is_current: false,
            latest_withdrawn,
            head_seq,
            latest_signal_seq,
        });
    }
    let Some(current_head) = head_seq else {
        return Ok(PairedScopeStatus {
            is_current: false,
            latest_withdrawn,
            head_seq,
            latest_signal_seq,
        });
    };
    if current_head == source_fact_seq {
        return Ok(PairedScopeStatus {
            is_current: true,
            latest_withdrawn,
            head_seq,
            latest_signal_seq,
        });
    }
    if current_head < source_fact_seq {
        return Ok(PairedScopeStatus {
            is_current: false,
            latest_withdrawn,
            head_seq,
            latest_signal_seq,
        });
    }
    // Telemetry-only `source.fact` updates advance the head seq without changing the canonical
    // paired measurement fingerprint; treat those as equivalent to the pinned review fact.
    let expected = match pinned_fingerprint {
        Some(fingerprint) => Some(fingerprint.to_owned()),
        None => state_fact_fingerprint(tx, run, source, source_fact_seq)?,
    };
    let current = state_fact_fingerprint(tx, run, source, current_head)?;
    Ok(PairedScopeStatus {
        is_current: expected.is_some() && expected == current,
        latest_withdrawn,
        head_seq,
        latest_signal_seq,
    })
}

/// The newest result of the comparison that `turn` was asked to review, when that is not the one it
/// was asked about. `None` for a turn that reviews no result.
pub(crate) fn newer_result(tx: &Transaction<'_>, run: &str, turn: &str) -> Result<Option<i64>> {
    match scope(tx, run, turn)? {
        None => Ok(None),
        Some(ReviewScope::NativeGrade(grade)) => {
            crate::advice::newer_grade(tx, run, grade.grade_seq, &grade.policy_revision)
        }
        Some(ReviewScope::PairedProducer(paired)) => {
            let state = paired_scope_state_status(
                tx,
                run,
                &paired.source,
                paired.signal_seq,
                paired.source_fact_seq,
                paired.fingerprint.as_deref(),
            )?;
            Ok(if state.is_current { None } else { state.latest_signal_seq.max(state.head_seq) })
        }
    }
}

#[derive(Deserialize)]
struct StoredReview {
    #[serde(default)]
    scope_kind: Option<String>,
    #[serde(default)]
    outcome: Option<Outcome>,
    #[serde(default)]
    source: Option<String>,
    #[serde(default)]
    source_fact_seq: Option<i64>,
    #[serde(default)]
    criterion_digest: Option<String>,
    #[serde(default)]
    review_scope: Option<StoredPairedScope>,
}

#[derive(Deserialize)]
struct StoredPairedScope {
    #[serde(default)]
    signal_seq: Option<i64>,
    #[serde(default)]
    fingerprint: Option<String>,
}

/// Whether the committed `advisor.review.finished` event at `review_seq` still matches its
/// source's active paired-evidence signal, paired-measurement fingerprint, and owner criterion.
/// Non-paired reviews (such as `native_grade`) return `true`; missing or malformed paired reviews
/// fail closed (`false`).
pub(crate) fn is_paired_review_current(
    tx: &Transaction<'_>,
    run: &str,
    review_seq: i64,
) -> Result<bool> {
    let raw: Option<String> = tx
        .query_row(
            "SELECT payload FROM events WHERE run=?1 AND seq=?2 AND kind=?3",
            params![run, review_seq, FINISHED],
            |row| row.get(0),
        )
        .optional()?;
    let Some(raw) = raw else {
        return Ok(false);
    };
    let Ok(review) = serde_json::from_str::<StoredReview>(&raw) else {
        return Ok(false);
    };
    if review.scope_kind.as_deref() != Some("paired_producer") {
        return Ok(true);
    }
    let (Some(source), Some(source_fact_seq), Some(criterion_digest), Some(scope)) = (
        review.source.as_deref(),
        review.source_fact_seq,
        review.criterion_digest.as_deref(),
        review.review_scope.as_ref(),
    ) else {
        return Ok(false);
    };
    let Some(signal_seq) = scope.signal_seq else {
        return Ok(false);
    };
    let active_criterion = criterion_snapshot(tx, run, source)?;
    if active_criterion.criterion_digest != criterion_digest {
        return Ok(false);
    }
    let state = paired_scope_state_status(
        tx,
        run,
        source,
        signal_seq,
        source_fact_seq,
        scope.fingerprint.as_deref(),
    )?;
    if !state.is_current {
        return Ok(false);
    }
    if matches!(review.outcome, Some(Outcome::Recommend)) && state.latest_withdrawn {
        return Ok(false);
    }
    Ok(true)
}
