//! The owner attachment records Hillclimb facts and submits a separate core wake intent.
use crate::domain_refusal::DomainRefusalCode;
use crate::fault::Refusal;
use crate::journal::{Command, identifier};
use crate::profiles::Profile;
use crate::run_facts::ActorRef;
use crate::surface::native;
use anyhow::{Context, Result, ensure};
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use serde_json::json;
use serde_json::value::RawValue;

pub const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS hillclimb_operations(
    run TEXT REFERENCES runs, operation TEXT, input TEXT NOT NULL, receipt TEXT NOT NULL,
    PRIMARY KEY(run,operation));
CREATE TABLE IF NOT EXISTS hillclimb_campaigns(
    run TEXT REFERENCES runs, id TEXT, revision INTEGER, seq INTEGER NOT NULL, cohort TEXT NOT NULL,
    PRIMARY KEY(run,id,revision), UNIQUE(run,seq));
CREATE TABLE IF NOT EXISTS hillclimb_candidates(
    run TEXT REFERENCES runs, campaign INTEGER, candidate TEXT, seq INTEGER NOT NULL,
    policy_sha256 TEXT NOT NULL, PRIMARY KEY(run,campaign,candidate), UNIQUE(run,seq));
CREATE TABLE IF NOT EXISTS hillclimb_wakes(
    run TEXT REFERENCES runs, grade INTEGER, profile TEXT NOT NULL, seq INTEGER NOT NULL,
    PRIMARY KEY(run,grade));";

pub const PLUGIN: &str = "hillclimb";
pub const CAPABILITIES: &[&str] = &[
    "hillclimb.campaign",
    "hillclimb.candidate",
    "hillclimb.grade",
    "core.wake",
];

const CAMPAIGN: &str = "hillclimb.campaign.revised";
const CANDIDATE: &str = "hillclimb.candidate.frozen";
const GRADE: &str = "hillclimb.grade.recorded";
const ADMITTED: &str = "hillclimb.wake.admitted";
const REJECTED: &str = "hillclimb.wake.rejected";

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Campaign {
    pub operation: String,
    id: String,
    expected_revision: u32,
    cohort: String,
    objective: String,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Artifact {
    scope: String,
    id: String,
    revision: u32,
    digest: String,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Candidate {
    pub operation: String,
    campaign: i64,
    candidate: String,
    policy_sha256: String,
    artifact: Artifact,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Grade {
    pub operation: String,
    campaign: i64,
    candidate: i64,
    constraint: i64,
    evaluator: String,
    cohort: String,
    seed: u64,
    metric: String,
    unit: String,
    baseline_sha256: String,
    #[serde(deserialize_with = "score")]
    baseline: Option<f64>,
    #[serde(deserialize_with = "score")]
    candidate_value: Option<f64>,
    measurement: Measurement,
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
enum Measurement {
    Scored,
    NotScored,
    CompileFailed,
    Refused,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct WakeIntent {
    pub operation: String,
    source: i64,
    profile: String,
    action: WakeAction,
    target: WakeTarget,
    goal: String,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
enum WakeAction {
    Wake,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
enum WakeTarget {
    Side,
}

#[derive(Serialize)]
pub(crate) struct SchemaVersion {
    name: &'static str,
    major: u16,
    minor: u16,
}

pub fn version(name: &'static str) -> SchemaVersion {
    SchemaVersion {
        name,
        major: 1,
        minor: 0,
    }
}

#[derive(Serialize)]
struct CapabilityRequirement {
    name: &'static str,
    major: u16,
    minor_min: u16,
    minor_max: u16,
}

#[derive(Serialize)]
pub(crate) struct Manifest {
    name: &'static str,
    namespace: &'static str,
    provides: [SchemaVersion; 3],
    requires: [CapabilityRequirement; 1],
    requests: [&'static str; 1],
}

pub fn manifest() -> Manifest {
    Manifest {
        name: PLUGIN,
        namespace: PLUGIN,
        provides: [
            version(CAPABILITIES[0]),
            version(CAPABILITIES[1]),
            version(CAPABILITIES[2]),
        ],
        requires: [CapabilityRequirement {
            name: "core.wake",
            major: 1,
            minor_min: 0,
            minor_max: 0,
        }],
        requests: ["core.intent.submit"],
    }
}

#[derive(Serialize)]
#[serde(untagged)]
pub(crate) enum ApplyReceipt<'a> {
    Recorded {
        run: &'a str,
        operation: &'a str,
        seq: i64,
        schema: SchemaVersion,
        #[serde(flatten)]
        detail: ReceiptDetail,
    },
    /// An idempotent retry returns the previously committed wire receipt.
    Replay(Box<RawValue>),
}

#[derive(Serialize)]
#[serde(untagged)]
pub(crate) enum ReceiptDetail {
    Revision { revision: u32 },
    Intent(IntentOutcome),
    Fact {},
}

#[derive(Serialize)]
#[serde(tag = "status", rename_all = "snake_case")]
pub(crate) enum IntentOutcome {
    Admitted {
        wake: i64,
    },
    Rejected {
        code: crate::fault::RefusalCode,
        refusal: Refusal,
    },
}

pub fn operation(command: &Command) -> Option<&str> {
    match command {
        Command::HillclimbCampaign(request) => Some(&request.operation),
        Command::HillclimbCandidate(request) => Some(&request.operation),
        Command::HillclimbGrade(request) => Some(&request.operation),
        Command::CoreIntent(request) => Some(&request.operation),
        _ => None,
    }
}

pub fn enabled(config: Option<&Profile>) -> bool {
    config.is_some_and(|profile| profile.plugin_enabled(PLUGIN))
}

pub fn wake_grant(config: Option<&Profile>) -> bool {
    enabled(config) && config.is_some_and(|profile| profile.hillclimb_wake == Some(true))
}

pub fn apply<'a>(
    db: &mut Connection,
    run: &'a str,
    operation: &'a str,
    command: &Command,
) -> Result<ApplyReceipt<'a>> {
    crate::edition::require(Some(run), crate::edition::EditionFeature::Hillclimb)?;
    ensure!(
        identifier(operation),
        DomainRefusalCode::InvalidOperation.required(Some(run), "operation_identifier")
    );
    let input = serde_json::to_string(command)?;
    let tx = db.transaction()?;
    let prior = tx
        .query_row(
            "SELECT input,receipt FROM hillclimb_operations WHERE run=? AND operation=?",
            params![run, operation],
            |row| Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?)),
        )
        .optional()?;
    if let Some((saved_input, receipt)) = prior {
        ensure!(
            saved_input == input,
            DomainRefusalCode::OperationIdentityConflict
                .required(Some(run), "operation_matches_previous")
        );
        let receipt = RawValue::from_string(receipt).context("invalid_hillclimb_receipt")?;
        return Ok(ApplyReceipt::Replay(receipt));
    }
    ensure!(
        !tx.query_row(
            "SELECT EXISTS(SELECT 1 FROM endings WHERE run=?)",
            [run],
            |row| row.get::<_, bool>(0)
        )?,
        DomainRefusalCode::RunEnded.required(Some(run), "run_open")
    );
    let active = tx
        .query_row(
            "SELECT rev,config FROM profiles WHERE run=? ORDER BY seq DESC LIMIT 1",
            [run],
            |row| Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?)),
        )
        .optional()?;
    let (profile, config) = match active {
        Some((profile, raw)) => (Some(profile), Some(crate::role_migration::profile(&raw)?)),
        None => (None, None),
    };
    if !matches!(command, Command::CoreIntent(_)) {
        ensure!(
            enabled(config.as_ref()),
            DomainRefusalCode::PluginHillclimbUnavailable
                .required(Some(run), "hillclimb_plugin_enabled")
        );
    }
    let (seq, kind, detail) = match command {
        Command::HillclimbCampaign(request) => {
            let (seq, revision) = revise(&tx, run, request)?;
            (seq, CAMPAIGN, ReceiptDetail::Revision { revision })
        }
        Command::HillclimbCandidate(request) => (
            freeze(&tx, run, request)?,
            CANDIDATE,
            ReceiptDetail::Fact {},
        ),
        Command::HillclimbGrade(request) => {
            (record(&tx, run, request)?, GRADE, ReceiptDetail::Fact {})
        }
        Command::CoreIntent(request) => {
            let (seq, kind, outcome) =
                submit(&tx, run, request, profile.as_deref(), config.as_ref())?;
            (seq, kind, ReceiptDetail::Intent(outcome))
        }
        _ => anyhow::bail!("unexpected_hillclimb_dispatch"),
    };
    let result = ApplyReceipt::Recorded {
        run,
        operation,
        seq,
        schema: version(kind),
        detail,
    };
    tx.execute(
        "INSERT INTO hillclimb_operations VALUES(?,?,?,?)",
        params![run, operation, input, serde_json::to_string(&result)?],
    )?;
    tx.commit()?;
    Ok(result)
}

fn revise(tx: &Transaction, run: &str, request: &Campaign) -> Result<(i64, u32)> {
    ensure!(
        identifier(&request.id) && identifier(&request.cohort),
        DomainRefusalCode::InvalidCampaign
            .required(Some(run), "valid_campaign_and_cohort_identifiers")
    );
    DomainRefusalCode::InvalidCampaign.text(
        Some(run),
        "campaign_objective",
        &request.objective,
        700,
    )?;
    let previous = tx.query_row(
        "SELECT revision,seq FROM hillclimb_campaigns WHERE run=? AND id=? ORDER BY revision DESC LIMIT 1",
        params![run, request.id],
        |row| Ok((row.get::<_, u32>(0)?, row.get::<_, i64>(1)?)),
    ).optional()?;
    let (current, cause) = previous.unwrap_or((0, 1));
    ensure!(
        current == request.expected_revision,
        DomainRefusalCode::CampaignRevisionConflict.limit(
            Some(run),
            "campaign_revision_eq",
            current.into(),
            request.expected_revision.into()
        )
    );
    let revision = current.checked_add(1).ok_or_else(|| {
        DomainRefusalCode::CampaignRevisionLimit.limit(
            Some(run),
            "campaign_revision_lt",
            u32::MAX.into(),
            current.into(),
        )
    })?;
    let seq = native::append(
        tx,
        run,
        CAMPAIGN,
        cause,
        json!({
            "operation":request.operation,"id":request.id,"revision":revision,
            "cohort":request.cohort,"objective":request.objective
        }),
        ActorRef::Plugin(PLUGIN),
        None,
    )?;
    tx.execute(
        "INSERT INTO hillclimb_campaigns VALUES(?,?,?,?,?)",
        params![run, request.id, revision, seq, request.cohort],
    )?;
    Ok((seq, revision))
}

fn freeze(tx: &Transaction, run: &str, request: &Candidate) -> Result<i64> {
    ensure!(
        identifier(&request.candidate)
            && sha256(&request.policy_sha256)
            && (request.artifact.scope == "workspace" || request.artifact.scope == run)
            && identifier(&request.artifact.id)
            && request.artifact.revision > 0
            && sha256(&request.artifact.digest),
        DomainRefusalCode::InvalidCandidate
            .required(Some(run), "valid_candidate_artifact_and_digest")
    );
    campaign_cohort(tx, run, request.campaign)?;
    ensure!(!tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM hillclimb_candidates WHERE run=? AND campaign=? AND candidate=?)",
        params![run, request.campaign, request.candidate], |row| row.get::<_, bool>(0)
    )?, DomainRefusalCode::CandidateAlreadyFrozen.required(Some(run), "candidate_absent"));
    let seq = native::append(
        tx,
        run,
        CANDIDATE,
        request.campaign,
        serde_json::to_value(request)?,
        ActorRef::Plugin(PLUGIN),
        None,
    )?;
    tx.execute(
        "INSERT INTO hillclimb_candidates VALUES(?,?,?,?,?)",
        params![
            run,
            request.campaign,
            request.candidate,
            seq,
            request.policy_sha256
        ],
    )?;
    Ok(seq)
}

fn record(tx: &Transaction, run: &str, request: &Grade) -> Result<i64> {
    ensure!(
        sha256(&request.baseline_sha256),
        DomainRefusalCode::InvalidGrade.required(Some(run), "valid_grade_policy_digest")
    );
    for (field, text) in [
        ("grade_evaluator", &request.evaluator),
        ("grade_metric", &request.metric),
        ("grade_unit", &request.unit),
    ] {
        DomainRefusalCode::InvalidGrade.text(Some(run), field, text, 700)?;
    }
    ensure!(
        matches!(request.measurement, Measurement::Scored) == request.candidate_value.is_some()
            && request.candidate_value.is_none_or(f64::is_finite)
            && request.baseline.is_none_or(f64::is_finite)
            && request
                .baseline
                .zip(request.candidate_value)
                .is_none_or(|(a, b)| (b - a).is_finite()),
        DomainRefusalCode::InvalidGradingMeasurement
            .required(Some(run), "finite_measurement_matches_state")
    );
    let cohort = campaign_cohort(tx, run, request.campaign)?;
    ensure!(
        cohort == request.cohort,
        DomainRefusalCode::GradeCohortConflict.required(Some(run), "grade_cohort_matches_campaign")
    );
    let candidate_sha256: String = tx
        .query_row(
            "SELECT policy_sha256 FROM hillclimb_candidates WHERE run=? AND seq=? AND campaign=?",
            params![run, request.candidate, request.campaign],
            |row| row.get(0),
        )
        .optional()?
        .ok_or_else(|| {
            DomainRefusalCode::FrozenCandidateRequired
                .required(Some(run), "frozen_candidate_exists")
        })?;
    ensure!(
        candidate_sha256 != request.baseline_sha256,
        DomainRefusalCode::IdenticalGradePolicies.required(Some(run), "distinct_grade_policies")
    );
    constraint(tx, run, request.constraint)?;
    #[derive(Serialize)]
    struct GradeFact<'a> {
        #[serde(flatten)]
        request: &'a Grade,
        pair: GradePair<&'a str>,
    }
    let payload = GradeFact {
        request,
        pair: GradePair {
            seed: request.seed,
            baseline_hash: &request.baseline_sha256,
            candidate_hash: &candidate_sha256,
            metric: &request.metric,
            baseline: request.baseline,
            candidate: request.candidate_value,
            split: &request.cohort,
            disposition: request.measurement,
        },
    };
    let seq = native::append(
        tx,
        run,
        GRADE,
        request.candidate,
        serde_json::to_value(payload)?,
        ActorRef::Plugin(PLUGIN),
        None,
    )?;
    Ok(seq)
}

#[derive(Deserialize, Serialize)]
struct GradePair<Text> {
    seed: u64,
    baseline_hash: Text,
    candidate_hash: Text,
    metric: Text,
    baseline: Option<f64>,
    candidate: Option<f64>,
    split: Text,
    disposition: Measurement,
}

#[derive(Deserialize)]
struct StoredGrade {
    constraint: i64,
    campaign: i64,
    candidate: i64,
    evaluator: String,
    unit: String,
    baseline: Option<f64>,
    candidate_value: Option<f64>,
    pair: GradePair<String>,
}

#[derive(Serialize)]
struct IntentFact<'a> {
    #[serde(flatten)]
    request: &'a WakeIntent,
    capability: &'static str,
    active_profile: Option<&'a str>,
    #[serde(skip_serializing_if = "Option::is_none")]
    code: Option<crate::fault::RefusalCode>,
    #[serde(skip_serializing_if = "Option::is_none")]
    refusal: Option<&'a Refusal>,
}

fn submit(
    tx: &Transaction,
    run: &str,
    request: &WakeIntent,
    profile: Option<&str>,
    config: Option<&Profile>,
) -> Result<(i64, &'static str, IntentOutcome)> {
    ensure!(
        sha256(&request.profile),
        DomainRefusalCode::InvalidWakeIntent.required(Some(run), "valid_wake_profile_digest")
    );
    DomainRefusalCode::InvalidWakeIntent.text(Some(run), "wake_goal", &request.goal, 700)?;
    let grade: String = tx
        .query_row(
            "SELECT payload FROM native_domain_events WHERE run=? AND seq=? AND kind=?",
            params![run, request.source, GRADE],
            |row| row.get(0),
        )
        .optional()?
        .ok_or_else(|| {
            DomainRefusalCode::HillclimbGradeRequired.required(Some(run), "grade_exists")
        })?;
    let grade: StoredGrade = serde_json::from_str(&grade).context("invalid_stored_grade")?;
    let refusal = wake_refusal(tx, run, request, profile, config, &grade)?;
    let kind = if refusal.is_some() {
        REJECTED
    } else {
        ADMITTED
    };
    let payload = IntentFact {
        request,
        capability: "core.wake",
        active_profile: profile,
        code: refusal.as_ref().map(|detail| detail.code),
        refusal: refusal.as_ref(),
    };
    let seq = native::append(
        tx,
        run,
        kind,
        request.source,
        serde_json::to_value(payload)?,
        ActorRef::Plugin(PLUGIN),
        None,
    )?;
    if let Some(refusal) = refusal {
        return Ok((
            seq,
            kind,
            IntentOutcome::Rejected {
                code: refusal.code,
                refusal,
            },
        ));
    }
    let config = config.context("hillclimb_grant_without_profile")?;
    let constraint_seq = grade.constraint;
    let wake_id = format!("wake-{}", request.source);
    let wake = crate::advice::facts::wake_schedule(
        tx,
        run,
        seq,
        &wake_id,
        crate::run_facts::ActorRef::Plugin(PLUGIN),
        crate::run_facts::CauseRef::System("hillclimb_wake_intent"),
        json!({
            "origin":"advice",
            "role":"side","profile":request.profile,"rule":config.wake,"grade":request.source,
            "constraint":constraint_seq,"constraint_text":constraint(tx, run, constraint_seq)?,
            "pair":grade.pair,"evaluator":grade.evaluator,"unit":grade.unit,
            "campaign":grade.campaign,"candidate":grade.candidate,"intent":seq,"goal":request.goal
        }),
    )?;
    tx.execute(
        "INSERT INTO hillclimb_wakes VALUES(?,?,?,?)",
        params![run, request.source, request.profile, wake],
    )?;
    crate::advice::enqueue(tx, run, request.source, wake, &request.profile)?;
    Ok((seq, kind, IntentOutcome::Admitted { wake }))
}

fn wake_refusal(
    tx: &Transaction,
    run: &str,
    request: &WakeIntent,
    profile: Option<&str>,
    config: Option<&Profile>,
    grade: &StoredGrade,
) -> Result<Option<crate::fault::Refusal>> {
    if profile != Some(request.profile.as_str()) {
        return Ok(Some(
            DomainRefusalCode::ProfileRevisionConflict
                .required(Some(run), "profile_revision_matches"),
        ));
    }
    if !wake_grant(config) {
        return Ok(Some(
            DomainRefusalCode::CapabilityGrantRequired
                .required(Some(run), "wake_capability_granted"),
        ));
    }
    let config = config.context("hillclimb_grant_without_profile")?;
    let duplicate = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM hillclimb_wakes WHERE run=? AND grade=?)",
        params![run, request.source],
        |row| row.get::<_, bool>(0),
    )?;
    if duplicate {
        return Ok(Some(
            DomainRefusalCode::GradeAlreadyWoken.required(Some(run), "grade_has_no_previous_wake"),
        ));
    }
    let (wake_limit, wake_count) = wake_budget(tx, run, &request.profile, config)?;
    if wake_count >= wake_limit {
        return Ok(Some(DomainRefusalCode::WakeBudgetExhausted.limit(
            Some(run),
            "profile_wakes_lt",
            wake_limit,
            wake_count,
        )));
    }
    if config.wake == "decision" {
        let delta = grade
            .candidate_value
            .zip(grade.baseline)
            .map(|(candidate, baseline)| candidate - baseline);
        let minimum_delta = config.effective_attention().min_delta;
        if let Some(delta) = delta {
            use crate::fault::CheckValue;
            if delta == 0.0 && minimum_delta == 0.0 {
                return Ok(Some(DomainRefusalCode::WakePredicateUnsatisfied.check(
                    Some(run),
                    "absolute_measurement_delta_gt",
                    CheckValue::Decimal(0.0),
                    CheckValue::Decimal(0.0),
                )));
            }
            if delta.abs() < minimum_delta {
                return Ok(Some(DomainRefusalCode::WakePredicateUnsatisfied.check(
                    Some(run),
                    "absolute_measurement_delta_gte",
                    CheckValue::Decimal(minimum_delta),
                    CheckValue::Decimal(delta.abs()),
                )));
            }
        }
    }
    Ok(None)
}

pub fn remaining_wakes(
    db: &Connection,
    run: &str,
    revision: &str,
    config: &Profile,
) -> Result<u64> {
    let (wake_limit, wake_count) = wake_budget(db, run, revision, config)?;
    Ok(wake_limit.saturating_sub(wake_count))
}

fn wake_budget(db: &Connection, run: &str, revision: &str, config: &Profile) -> Result<(u64, u64)> {
    let wake_limit = u64::from(config.effective_attention().limit);
    let wake_count: u64 = db.query_row(
        "SELECT count(*) FROM events WHERE run=? AND kind='wake.scheduled' AND json_extract(payload,'$.origin')='advice' AND json_extract(payload,'$.rescheduled_from') IS NULL AND json_extract(payload,'$.profile')=?",
        params![run, revision], |row| row.get(0),
    )?;
    Ok((wake_limit, wake_count))
}

fn campaign_cohort(db: &Connection, run: &str, seq: i64) -> Result<String> {
    db.query_row(
        "SELECT cohort FROM hillclimb_campaigns WHERE run=? AND seq=?",
        params![run, seq],
        |row| row.get(0),
    )
    .optional()?
    .ok_or_else(|| {
        DomainRefusalCode::CampaignRevisionRequired.required(Some(run), "campaign_revision_exists")
    })
    .map_err(Into::into)
}

fn constraint(db: &Connection, run: &str, seq: i64) -> Result<String> {
    db.query_row(
        "SELECT json_extract(payload,'$.summary') FROM native_domain_events WHERE run=? AND seq=? AND kind IN ('tanha.constraint.recorded','tanha.constraint.revised')",
        params![run, seq], |row| row.get(0)
    ).optional()?.ok_or_else(|| DomainRefusalCode::ConstraintRevisionRequired.required(Some(run), "constraint_revision_exists")).map_err(Into::into)
}

fn sha256(value: &str) -> bool {
    value.len() == 64
        && value
            .bytes()
            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
}

fn score<'de, D: serde::Deserializer<'de>>(deserializer: D) -> Result<Option<f64>, D::Error> {
    Option::<serde_json::Number>::deserialize(deserializer)?
        .map(|value| {
            const INTEGER_MAX: u64 = 1 << 53;
            if value
                .as_i64()
                .is_some_and(|integer| integer.unsigned_abs() > INTEGER_MAX)
                || value.as_u64().is_some_and(|integer| integer > INTEGER_MAX)
            {
                return Err(serde::de::Error::custom(
                    "Hillclimb integer score exceeds exact range",
                ));
            }
            value
                .as_f64()
                .ok_or_else(|| serde::de::Error::custom("Hillclimb score out of range"))
        })
        .transpose()
}
