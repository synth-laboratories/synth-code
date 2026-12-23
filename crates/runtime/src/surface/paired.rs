//! Paired producer measurements shared by the Glyph reader, review handoff, and wake subscriptions.
use anyhow::Result;
use engine_core::view_state::{Layout, PairedReviewChecks};
use rusqlite::{OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value, json};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, BTreeSet};

/// Journal kind emitted transactionally alongside a Glyph `state` fact when paired evidence changes.
pub(crate) const PAIRED_EVIDENCE_KIND: &str = "glyph.paired_evidence";

/// Absolute tolerance comparing the equal-weight mean derived from all authoritative paired rows
/// against the producer-supplied `held_out.mean_delta`.
pub(crate) const MEAN_DELTA_TOLERANCE: f64 = 1e-6;

const VERIFIED_CI_METHOD: &str = "paired_t_95_gepa_live_v1";
const PAIRED_MEASUREMENT_SCHEMA_VERSION: u8 = 1;
const PAIRED_MEASUREMENT_WEIGHTING: &str = "equal";

/// Closed review and measurement evaluation disposition shared across Batch 2 contracts.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum ReviewDisposition {
    Satisfied,
    Violated,
    Unavailable,
    InDoubt,
}

impl ReviewDisposition {
    const fn severity(self) -> u8 {
        match self {
            Self::Satisfied => 0,
            Self::Unavailable => 1,
            Self::Violated => 2,
            Self::InDoubt => 3,
        }
    }

    pub(crate) fn combine(self, other: Self) -> Self {
        if other.severity() > self.severity() { other } else { self }
    }
}

/// Specific reason a paired measurement cannot be trusted as authoritative.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum InDoubtReason {
    PairCountMismatch,
    InvalidPolicies,
    MissingRowField,
    DuplicateOrEmptyIdentity,
    MissingAggregateMean,
    AggregateMeanMismatch,
    MalformedConfidenceInterval,
    BoardDecodeFailed,
}

/// Confidence-interval verification state computed relative to the row-derived paired mean.
#[derive(Clone, Copy, Debug, PartialEq, Serialize)]
#[serde(tag = "status", rename_all = "snake_case")]
pub(crate) enum ConfidenceIntervalState {
    Absent,
    Verified { low: f64, high: f64, positive: bool },
    UnverifiedMethod { low: f64, high: f64 },
    Malformed,
}

/// One authoritative paired world row bound to both rollout receipts.
#[derive(Clone, Debug, PartialEq, Serialize)]
pub(crate) struct PairedWorldBinding {
    pub(crate) world: String,
    pub(crate) seed_score: f64,
    pub(crate) champion_score: f64,
    pub(crate) delta: f64,
    pub(crate) seed_rollout: String,
    pub(crate) champion_rollout: String,
}

/// Verified, unavailable, or disputed aggregate derived from all authoritative paired rows.
#[derive(Clone, Debug, PartialEq, Serialize)]
#[serde(tag = "status", rename_all = "snake_case")]
pub(crate) enum PairedMeasurement {
    Verified {
        schema_version: u8,
        weighting: &'static str,
        pair_count: usize,
        derived_mean_delta: f64,
        declared_mean_delta: f64,
        tolerance: f64,
        baseline_policy: String,
        candidate_policy: String,
        pair_set_digest: String,
        policy_digest: String,
        confidence_interval: ConfidenceIntervalState,
        worlds: Vec<PairedWorldBinding>,
    },
    Unavailable {
        reason: &'static str,
    },
    InDoubt {
        reason: InDoubtReason,
        derived_mean_delta: Option<f64>,
        declared_mean_delta: Option<f64>,
        tolerance: f64,
    },
}

#[derive(Deserialize)]
pub(crate) struct Hillclimb {
    pub paired_worlds: Vec<World>,
    pub paired_policies: Policies,
    pub held_out: HeldOut,
}

#[derive(Clone, Serialize, Deserialize)]
pub(crate) struct Policies {
    pub seed: String,
    pub selected: String,
}

#[derive(Clone, Serialize, Deserialize)]
pub(crate) struct HeldOut {
    pub pairs: usize,
    pub mean_delta: Option<f64>,
    pub ci_low: Option<f64>,
    pub ci_high: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ci_method: Option<String>,
}

impl HeldOut {
    pub(crate) fn positive_interval(&self) -> Option<bool> {
        let mean = self.mean_delta.filter(|value| value.is_finite())?;
        match self.interval_state(mean) {
            ConfidenceIntervalState::Verified { positive, .. } => Some(positive),
            _ => None,
        }
    }

    pub(crate) fn interval_state(&self, mean: f64) -> ConfidenceIntervalState {
        match (self.ci_low, self.ci_high) {
            (None, None) => ConfidenceIntervalState::Absent,
            (Some(_), None) | (None, Some(_)) => ConfidenceIntervalState::Malformed,
            (Some(low), Some(high)) => {
                if !mean.is_finite()
                    || !low.is_finite()
                    || !high.is_finite()
                    || low > high
                    || mean < low - MEAN_DELTA_TOLERANCE
                    || mean > high + MEAN_DELTA_TOLERANCE
                {
                    ConfidenceIntervalState::Malformed
                } else if self.pairs >= 2 && self.ci_method.as_deref() == Some(VERIFIED_CI_METHOD) {
                    ConfidenceIntervalState::Verified { low, high, positive: low > 0.0 }
                } else {
                    ConfidenceIntervalState::UnverifiedMethod { low, high }
                }
            }
        }
    }
}

#[derive(Deserialize)]
pub(crate) struct World {
    pub world: String,
    seed: Option<f64>,
    champion: Option<f64>,
    pub seed_achievements: Option<Vec<String>>,
    pub champion_achievements: Option<Vec<String>>,
    pub seed_rollout: Option<String>,
    pub champion_rollout: Option<String>,
}

/// Resolved world and rollout receipt identities inside a Glyph paired payload.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct WorldReceiptRef {
    pub(crate) world: String,
    pub(crate) seed_rollout: String,
    pub(crate) champion_rollout: String,
}

/// Active owner review criteria for one source, read directly from persisted view state.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct CriterionSnapshot {
    pub(crate) layout_revision: i64,
    pub(crate) criterion_digest: String,
    pub(crate) criteria: Vec<String>,
    pub(crate) checks: Vec<PairedReviewChecks>,
}

fn in_doubt(
    reason: InDoubtReason,
    derived_mean_delta: Option<f64>,
    declared_mean_delta: Option<f64>,
) -> PairedMeasurement {
    PairedMeasurement::InDoubt {
        reason,
        derived_mean_delta,
        declared_mean_delta,
        tolerance: MEAN_DELTA_TOLERANCE,
    }
}

fn normalized_bits(value: f64) -> u64 {
    if value == 0.0 { 0.0_f64.to_bits() } else { value.to_bits() }
}

fn sha256_json(value: &Value) -> String {
    let canonical = canonicalize_json(value);
    let encoded = serde_json::to_vec(&canonical).unwrap_or_default();
    format!("{:x}", Sha256::digest(encoded))
}

fn canonicalize_json(value: &Value) -> Value {
    match value {
        Value::Number(number) => number
            .as_f64()
            .filter(|float| *float == 0.0 && number.is_f64())
            .and_then(serde_json::Number::from_f64)
            .map_or_else(|| value.clone(), Value::Number),
        Value::Array(items) => Value::Array(items.iter().map(canonicalize_json).collect()),
        Value::Object(entries) => {
            let sorted: BTreeMap<&str, Value> = entries
                .iter()
                .map(|(key, item)| (key.as_str(), canonicalize_json(item)))
                .collect();
            let mut out = Map::with_capacity(sorted.len());
            for (key, item) in sorted {
                out.insert(key.to_owned(), item);
            }
            Value::Object(out)
        }
        _ => value.clone(),
    }
}

impl PairedMeasurement {
    /// Derive and cross-check the paired mean across every authoritative row against `held_out`.
    pub(crate) fn from_board(board: &Hillclimb) -> Self {
        if board.paired_worlds.is_empty() {
            if board.held_out.pairs != 0 {
                return in_doubt(InDoubtReason::PairCountMismatch, None, board.held_out.mean_delta);
            }
            if board.held_out.mean_delta.is_some() {
                return in_doubt(InDoubtReason::AggregateMeanMismatch, None, board.held_out.mean_delta);
            }
            if board.held_out.ci_low.is_some() || board.held_out.ci_high.is_some() {
                return in_doubt(InDoubtReason::MalformedConfidenceInterval, None, None);
            }
            return Self::Unavailable { reason: "no_paired_worlds" };
        }
        if board.paired_worlds.len() != board.held_out.pairs {
            return in_doubt(InDoubtReason::PairCountMismatch, None, board.held_out.mean_delta);
        }
        if board.paired_policies.seed.is_empty()
            || board.paired_policies.selected.is_empty()
            || board.paired_policies.seed == board.paired_policies.selected
        {
            return in_doubt(InDoubtReason::InvalidPolicies, None, board.held_out.mean_delta);
        }
        let mut worlds_seen = BTreeSet::new();
        let mut receipts_seen = BTreeSet::new();
        let mut bindings = Vec::with_capacity(board.paired_worlds.len());
        let mut digest_rows = Vec::with_capacity(board.paired_worlds.len());
        let mut delta_sum = 0.0_f64;
        for row in &board.paired_worlds {
            let (Some(before), Some(after), Some(incumbent), Some(candidate), Some(first), Some(second)) = (
                row.seed,
                row.champion,
                &row.seed_achievements,
                &row.champion_achievements,
                &row.seed_rollout,
                &row.champion_rollout,
            ) else {
                return in_doubt(InDoubtReason::MissingRowField, None, board.held_out.mean_delta);
            };
            let delta = after - before;
            if !before.is_finite() || !after.is_finite() || !delta.is_finite() {
                return in_doubt(InDoubtReason::MissingRowField, None, board.held_out.mean_delta);
            }
            if row.world.is_empty()
                || !worlds_seen.insert(row.world.as_str())
                || first.is_empty()
                || second.is_empty()
                || !receipts_seen.insert(first.as_str())
                || !receipts_seen.insert(second.as_str())
            {
                return in_doubt(InDoubtReason::DuplicateOrEmptyIdentity, None, board.held_out.mean_delta);
            }
            delta_sum += delta;
            let mut seed_ach: Vec<&str> = incumbent.iter().map(String::as_str).collect();
            let mut champ_ach: Vec<&str> = candidate.iter().map(String::as_str).collect();
            seed_ach.sort_unstable();
            champ_ach.sort_unstable();
            digest_rows.push((
                row.world.as_str(),
                json!({
                    "world": row.world,
                    "seed_bits": normalized_bits(before),
                    "champion_bits": normalized_bits(after),
                    "seed_rollout": first,
                    "champion_rollout": second,
                    "seed_achievements": seed_ach,
                    "champion_achievements": champ_ach,
                }),
            ));
            bindings.push(PairedWorldBinding {
                world: row.world.clone(),
                seed_score: before,
                champion_score: after,
                delta,
                seed_rollout: first.clone(),
                champion_rollout: second.clone(),
            });
        }
        let derived_mean = delta_sum / (board.paired_worlds.len() as f64);
        if !derived_mean.is_finite() {
            return in_doubt(InDoubtReason::MissingRowField, None, board.held_out.mean_delta);
        }
        let Some(declared_mean) = board.held_out.mean_delta.filter(|value| value.is_finite()) else {
            return in_doubt(InDoubtReason::MissingAggregateMean, Some(derived_mean), board.held_out.mean_delta);
        };
        if (derived_mean - declared_mean).abs() > MEAN_DELTA_TOLERANCE {
            return in_doubt(InDoubtReason::AggregateMeanMismatch, Some(derived_mean), Some(declared_mean));
        }
        digest_rows.sort_by(|left, right| left.0.cmp(right.0));
        let ordered_rows: Vec<Value> = digest_rows.into_iter().map(|(_, entry)| entry).collect();
        let confidence_interval = board.held_out.interval_state(derived_mean);
        Self::Verified {
            schema_version: PAIRED_MEASUREMENT_SCHEMA_VERSION,
            weighting: PAIRED_MEASUREMENT_WEIGHTING,
            pair_count: bindings.len(),
            derived_mean_delta: derived_mean,
            declared_mean_delta: declared_mean,
            tolerance: MEAN_DELTA_TOLERANCE,
            baseline_policy: board.paired_policies.seed.clone(),
            candidate_policy: board.paired_policies.selected.clone(),
            pair_set_digest: sha256_json(&Value::Array(ordered_rows)),
            policy_digest: sha256_json(&json!({
                "seed": board.paired_policies.seed,
                "selected": board.paired_policies.selected,
            })),
            confidence_interval,
            worlds: bindings,
        }
    }
}

impl Hillclimb {
    pub(crate) fn measurement(&self) -> PairedMeasurement {
        PairedMeasurement::from_board(self)
    }

    pub(crate) fn owner_check_disposition(&self, checks: &PairedReviewChecks) -> ReviewDisposition {
        evaluate(self, Some(checks))
    }

    #[cfg(test)]
    pub(super) fn owner_check_unresolved(&self, checks: &PairedReviewChecks) -> bool {
        self.owner_check_disposition(checks) != ReviewDisposition::Satisfied
    }

    /// Resolve a world identifier or either rollout receipt directly against `paired_worlds`.
    /// Returns `Ok(Some(ref))` on a unique match with both non-empty rollout receipts,
    /// `Ok(None)` when absent, and `Err(())` when matched with missing/empty or duplicate rollout ids.
    pub(crate) fn resolve_world_record(&self, record: &str) -> std::result::Result<Option<WorldReceiptRef>, ()> {
        let mut matched = None;
        for row in &self.paired_worlds {
            let is_match = row.world == record
                || row.seed_rollout.as_deref() == Some(record)
                || row.champion_rollout.as_deref() == Some(record);
            if !is_match {
                continue;
            }
            if matched.is_some() || row.world.trim().is_empty() {
                return Err(());
            }
            let (Some(seed), Some(champion)) = (row.seed_rollout.as_deref(), row.champion_rollout.as_deref()) else {
                return Err(());
            };
            if seed.trim().is_empty() || champion.trim().is_empty() || seed == champion {
                return Err(());
            }
            matched = Some(WorldReceiptRef {
                world: row.world.clone(),
                seed_rollout: seed.to_owned(),
                champion_rollout: champion.to_owned(),
            });
        }
        Ok(matched)
    }
}

/// True only when every paired row has identifiable receipts, the derived paired mean across all
/// rows matches the supplied aggregate and is strictly positive, and no row regresses.
pub(super) fn improvement_preserves_all(board: &Hillclimb) -> bool {
    evaluate(board, None) == ReviewDisposition::Satisfied
}

pub(crate) fn evaluate(board: &Hillclimb, scope: Option<&PairedReviewChecks>) -> ReviewDisposition {
    let measurement = PairedMeasurement::from_board(board);
    let PairedMeasurement::Verified { derived_mean_delta, confidence_interval, .. } = measurement else {
        return match measurement {
            PairedMeasurement::Unavailable { .. } => ReviewDisposition::Unavailable,
            PairedMeasurement::InDoubt { .. } => ReviewDisposition::InDoubt,
            PairedMeasurement::Verified { .. } => ReviewDisposition::InDoubt,
        };
    };
    if scope.is_some() && matches!(confidence_interval, ConfidenceIntervalState::Malformed) {
        return ReviewDisposition::InDoubt;
    }
    let require_gain = scope.is_none_or(|checks| checks.positive_mean_gain);
    if require_gain && derived_mean_delta <= 0.0 {
        return ReviewDisposition::Violated;
    }
    let mut eligible = false;
    for row in &board.paired_worlds {
        let (Some(before), Some(after), Some(incumbent), Some(candidate)) =
            (row.seed, row.champion, &row.seed_achievements, &row.champion_achievements)
        else {
            return ReviewDisposition::InDoubt;
        };
        if let Some(checks) = scope {
            let protected = checks.preserve_achievement.as_str();
            if incumbent.iter().any(|id| id == protected) {
                eligible = true;
                if !candidate.iter().any(|id| id == protected) {
                    return ReviewDisposition::Violated;
                }
            }
        } else {
            let attained: BTreeSet<&str> = candidate.iter().map(String::as_str).collect();
            if after < before || incumbent.iter().any(|id| !attained.contains(id.as_str())) {
                return ReviewDisposition::Violated;
            }
        }
    }
    if let Some(checks) = scope {
        if !eligible {
            return ReviewDisposition::Unavailable;
        }
        if checks.positive_ci_lower_bound {
            return match confidence_interval {
                ConfidenceIntervalState::Verified { positive: true, .. } => ReviewDisposition::Satisfied,
                ConfidenceIntervalState::Verified { positive: false, .. } => ReviewDisposition::Violated,
                ConfidenceIntervalState::Malformed => ReviewDisposition::InDoubt,
                ConfidenceIntervalState::Absent | ConfidenceIntervalState::UnverifiedMethod { .. } => {
                    ReviewDisposition::Unavailable
                }
            };
        }
    }
    ReviewDisposition::Satisfied
}

/// Snapshot the active owner criterion text, checks, layout revision, and canonical digest for `source`.
pub(crate) fn criterion_snapshot(tx: &Transaction<'_>, run: &str, source: &str) -> Result<CriterionSnapshot> {
    let view = super::view::load(tx, run)?;
    Ok(criterion_snapshot_for_layout(&view.layout, view.revision, source))
}

fn criterion_snapshot_for_layout(layout: &Layout, layout_revision: i64, source: &str) -> CriterionSnapshot {
    let mut mounts: Vec<_> = layout
        .mounts
        .iter()
        .filter(|mount| {
            mount.source_id.as_str() == source
                && (mount.review_checks.is_some() || mount.review_criterion.is_some())
        })
        .collect();
    mounts.sort_by(|left, right| left.id.as_str().cmp(right.id.as_str()));
    let mut digest_entries = Vec::with_capacity(mounts.len());
    let mut criteria = Vec::new();
    let mut checks = Vec::new();
    for mount in mounts {
        let criterion_text = mount
            .review_criterion
            .as_ref()
            .and_then(|value| serde_json::to_value(value).ok())
            .and_then(|value| value.as_str().map(str::to_owned));
        if let Some(ref text) = criterion_text {
            criteria.push(text.clone());
        }
        if let Some(ref check) = mount.review_checks {
            checks.push(check.clone());
        }
        digest_entries.push(json!({
            "mount_id": mount.id.as_str(),
            "review_criterion": criterion_text,
            "review_checks": mount.review_checks,
        }));
    }
    CriterionSnapshot {
        layout_revision,
        criterion_digest: sha256_json(&Value::Array(digest_entries)),
        criteria,
        checks,
    }
}

/// Sources whose mounted owner review criterion digest differs between `before` and `after`.
pub(super) fn criterion_changed_sources(before: &Layout, after: &Layout) -> Vec<String> {
    let mut sources = BTreeSet::new();
    for mount in before.mounts.iter().chain(after.mounts.iter()) {
        if mount.review_checks.is_some() || mount.review_criterion.is_some() {
            sources.insert(mount.source_id.as_str());
        }
    }
    sources
        .into_iter()
        .filter(|source| {
            criterion_snapshot_for_layout(before, 0, source).criterion_digest
                != criterion_snapshot_for_layout(after, 0, source).criterion_digest
        })
        .map(str::to_owned)
        .collect()
}

/// Canonical paired-evidence fingerprint for a committed `source.fact` carrying `hillclimb.paired_worlds`.
pub(crate) fn state_fact_fingerprint(
    tx: &Transaction<'_>,
    run: &str,
    source: &str,
    seq: i64,
) -> Result<Option<String>> {
    let raw: Option<String> = tx
        .query_row(
            "SELECT json_extract(payload,'$.payload.hillclimb') FROM events
             WHERE run=?1 AND seq=?2 AND kind='source.fact'
               AND json_extract(payload,'$.source')=?3",
            params![run, seq, source],
            |row| row.get(0),
        )
        .optional()?
        .flatten();
    let Some(raw) = raw else {
        return Ok(None);
    };
    let Ok(board) = serde_json::from_str::<Value>(&raw) else {
        return Ok(None);
    };
    if board.get("paired_worlds").is_none() {
        return Ok(None);
    }
    Ok(Some(board_fingerprint(&board)))
}

fn board_fingerprint(board: &Value) -> String {
    sha256_json(&json!({
        "paired_worlds": board.get("paired_worlds").unwrap_or(&Value::Null),
        "held_out": board.get("held_out").unwrap_or(&Value::Null),
        "paired_policies": board.get("paired_policies").unwrap_or(&Value::Null),
    }))
}

fn empty_board_claims_metrics(board: &Value) -> bool {
    let Some(held_out) = board.get("held_out") else {
        return false;
    };
    if held_out.is_null() {
        return false;
    }
    let Some(fields) = held_out.as_object() else {
        return true;
    };
    fields.get("pairs").is_some_and(|value| !value.is_null() && value.as_u64() != Some(0))
        || fields.get("mean_delta").is_some_and(|value| !value.is_null())
        || fields.get("ci_low").is_some_and(|value| !value.is_null())
        || fields.get("ci_high").is_some_and(|value| !value.is_null())
}

#[derive(Deserialize)]
struct PriorSignal {
    #[serde(default)]
    withdrawn: bool,
    #[serde(default)]
    fingerprint: Option<String>,
    #[serde(default)]
    criterion_digest: Option<String>,
}

/// Build the `glyph.paired_evidence` signal payload when the current Glyph `state` fact adds
/// new paired evidence, evaluates existing pairs under a revised owner criterion, or withdraws
/// previously active paired evidence. Persisted `events` supply predecessor state across reloads.
pub(crate) fn paired_signal_payload(
    tx: &Transaction<'_>,
    run: &str,
    source: &str,
    seq: i64,
) -> Result<Option<Value>> {
    let fresh_raw: Option<String> = tx.query_row(
        "SELECT json_extract(payload,'$.payload.hillclimb') FROM events WHERE run=?1 AND seq=?2",
        params![run, seq],
        |row| row.get(0),
    )?;
    let Some(raw) = fresh_raw else { return Ok(None) };
    let Ok(fresh_value) = serde_json::from_str::<Value>(&raw) else { return Ok(None) };
    let Some(pairs_field) = fresh_value.get("paired_worlds") else { return Ok(None) };
    let is_empty_pairs = pairs_field.is_null() || pairs_field.as_array().is_some_and(Vec::is_empty);
    let fingerprint = board_fingerprint(&fresh_value);
    let criterion = criterion_snapshot(tx, run, source)?;
    let prior: Option<(i64, String)> = tx
        .query_row(
            "SELECT seq, payload FROM events
             WHERE run=?1 AND kind=?2 AND json_extract(payload,'$.source')=?3
             ORDER BY seq DESC LIMIT 1",
            params![run, PAIRED_EVIDENCE_KIND, source],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?;
    let prior_parsed = prior
        .as_ref()
        .and_then(|(prior_seq, body)| serde_json::from_str::<PriorSignal>(body).ok().map(|sig| (*prior_seq, sig)));
    let prior_seq = prior.as_ref().map(|(prior_seq, _)| *prior_seq);
    let prior_active_pairs = prior_parsed
        .as_ref()
        .map_or(prior.is_some(), |(_, sig)| !sig.withdrawn);
    let unchanged = prior_parsed.as_ref().is_some_and(|(_, sig)| {
        sig.fingerprint.as_deref() == Some(fingerprint.as_str())
            && sig.criterion_digest.as_deref() == Some(criterion.criterion_digest.as_str())
    });
    let claims_metrics_when_empty = is_empty_pairs && empty_board_claims_metrics(&fresh_value);
    let board = serde_json::from_value::<Hillclimb>(fresh_value).ok();
    let measurement = board
        .as_ref()
        .map_or_else(|| in_doubt(InDoubtReason::BoardDecodeFailed, None, None), Hillclimb::measurement);
    let scoped = !criterion.checks.is_empty();
    if is_empty_pairs && !claims_metrics_when_empty {
        if !prior_active_pairs {
            return Ok(None);
        }
        return Ok(Some(json!({
            "source": source,
            "source_fact": seq,
            "improvement_preserves_all": false,
            "owner_check_unresolved": scoped,
            "owner_checks_applied": scoped,
            "disposition": ReviewDisposition::Unavailable,
            "withdrawn": true,
            "supersedes_signal": prior_seq,
            "layout_revision": criterion.layout_revision,
            "criterion_digest": criterion.criterion_digest,
            "owner_criteria": criterion.criteria,
            "owner_checks": criterion.checks,
            "measurement": PairedMeasurement::Unavailable { reason: "evidence_withdrawn" },
            "fingerprint": fingerprint,
        })));
    }
    if unchanged {
        return Ok(None);
    }
    let preserved = board.as_ref().is_some_and(improvement_preserves_all);
    let disposition = if scoped {
        criterion.checks.iter().fold(ReviewDisposition::Satisfied, |acc, check| {
            let next = board
                .as_ref()
                .map_or(ReviewDisposition::InDoubt, |paired| paired.owner_check_disposition(check));
            acc.combine(next)
        })
    } else {
        board
            .as_ref()
            .map_or(ReviewDisposition::InDoubt, |paired| evaluate(paired, None))
    };
    let owner_check_unresolved = scoped && disposition != ReviewDisposition::Satisfied;
    Ok(Some(json!({
        "source": source,
        "source_fact": seq,
        "improvement_preserves_all": preserved,
        "owner_check_unresolved": owner_check_unresolved,
        "owner_checks_applied": scoped,
        "disposition": disposition,
        "withdrawn": false,
        "supersedes_signal": prior_seq,
        "layout_revision": criterion.layout_revision,
        "criterion_digest": criterion.criterion_digest,
        "owner_criteria": criterion.criteria,
        "owner_checks": criterion.checks,
        "measurement": measurement,
        "fingerprint": fingerprint,
    })))
}

#[cfg(test)]
#[path = "paired_tests.rs"]
mod tests;
