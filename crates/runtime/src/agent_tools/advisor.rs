//! Evidence read tools for judging side agents (SYN-6427, SIDE_AGENTS_SPEC §3.2 Tools row):
//! `hillclimb_read` and `glyph_summarize`, registered in `LANE_TOOLS` (`// lane:advisoragent`).
//!
//! Both are read-only. The registry checks the caller's class grant before routing here, and
//! each call runs through [`super::once`], so a replayed call returns the output it first
//! recorded even if the store has moved on since.
//!
//! `glyph_summarize`: Glyph's `summarize` is Python (the Glyph package); the runtime has no
//! Rust fold of it. This tool reads the fold the run already persists: the source's
//! registration (`surface_sources`) and its latest fact per kind (`surface_fact_heads`).

use anyhow::Result;
use rusqlite::{OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use serde_json::value::RawValue;

use super::panel::{self, MountedPanel};
use super::{LaneTool, once};
use crate::surface::retained_measurement::{self, RetainedMeasurement};
use crate::tool_registry::{StepContext, ToolCall, ToolDispatch, ToolRefusalCode, complete, refused};

/// Rows one read returns (limits.toml `read_journal_rows_max`, shared with `read_journal`).
const ROWS: usize = engine_core::limits::READ_JOURNAL_ROWS_MAX;

/// The journal kind that carries Hillclimb grades.
const GRADE_KIND: &str = "hillclimb.grade.recorded";

/// The closed query set over the Hillclimb store.
#[derive(Deserialize)]
#[serde(tag = "query", rename_all = "snake_case", deny_unknown_fields)]
enum HillclimbQuery {
    /// Every campaign revision: id, revision, cohort.
    Campaigns {},
    /// Producer-bound status of a campaign launched in this session.
    Status { producer_run: String },
    /// The frozen candidates of campaign `campaign` (its seq).
    Candidates { campaign: i64 },
    /// Grade facts after journal seq `since`, oldest first.
    Grades { since: i64 },
}

#[derive(Serialize)]
struct CampaignRow {
    id: String,
    revision: i64,
    seq: i64,
    cohort: String,
}

#[derive(Serialize)]
struct CandidateRow {
    candidate: String,
    seq: i64,
    policy_sha256: String,
}

#[derive(Serialize)]
struct FactRow {
    seq: i64,
    kind: String,
    payload: Box<RawValue>,
}

#[derive(Serialize)]
#[serde(tag = "query", rename_all = "snake_case")]
enum HillclimbOutput {
    Campaigns { rows: Vec<CampaignRow>, truncated: bool },
    Status { results: crate::campaign_read::Results },
    Candidates { rows: Vec<CandidateRow>, truncated: bool },
    Grades { rows: Vec<FactRow>, truncated: bool },
}

/// Cut `rows` to [`ROWS`]; `true` when more matched.
fn bounded<T>(mut rows: Vec<T>) -> (Vec<T>, bool) {
    let truncated = rows.len() > ROWS;
    rows.truncate(ROWS);
    (rows, truncated)
}

fn hillclimb_read(tx: &Transaction, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<ToolDispatch> {
    let Ok(query) = serde_json::from_str::<HillclimbQuery>(call.arguments) else {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    };
    let limit = ROWS as i64 + 1;
    once(tx, step, call, |_| {
        let output = match query {
            HillclimbQuery::Campaigns {} => {
                let mut statement = tx.prepare(
                    "SELECT id,revision,seq,cohort FROM hillclimb_campaigns WHERE run=? ORDER BY seq LIMIT ?",
                )?;
                let rows = statement
                    .query_map(params![step.run, limit], |row| {
                        Ok(CampaignRow { id: row.get(0)?, revision: row.get(1)?, seq: row.get(2)?, cohort: row.get(3)? })
                    })?
                    .collect::<rusqlite::Result<Vec<_>>>()?;
                let (rows, truncated) = bounded(rows);
                HillclimbOutput::Campaigns { rows, truncated }
            }
            HillclimbQuery::Status { producer_run } => HillclimbOutput::Status {
                results: crate::campaign_read::read(tx, step.run, Some(&producer_run))?,
            },
            HillclimbQuery::Candidates { campaign } => {
                let mut statement = tx.prepare(
                    "SELECT candidate,seq,policy_sha256 FROM hillclimb_candidates WHERE run=? AND campaign=?
                     ORDER BY seq LIMIT ?",
                )?;
                let rows = statement
                    .query_map(params![step.run, campaign, limit], |row| {
                        Ok(CandidateRow { candidate: row.get(0)?, seq: row.get(1)?, policy_sha256: row.get(2)? })
                    })?
                    .collect::<rusqlite::Result<Vec<_>>>()?;
                let (rows, truncated) = bounded(rows);
                HillclimbOutput::Candidates { rows, truncated }
            }
            HillclimbQuery::Grades { since } => {
                let (rows, truncated) = bounded(facts(tx, step.run, &[GRADE_KIND], since, limit)?);
                HillclimbOutput::Grades { rows, truncated }
            }
        };
        complete(&output)
    })
}

/// Native facts (unwrapped `source.fact` envelopes) of `kinds` after `since`, oldest first, at most `limit`.
fn facts(tx: &Transaction, run: &str, kinds: &[&str], since: i64, limit: i64) -> Result<Vec<FactRow>> {
    let kinds = serde_json::to_string(kinds)?;
    let mut statement = tx.prepare(
        "SELECT seq,kind,payload FROM native_domain_events WHERE run=?1 AND seq>?2
         AND kind IN (SELECT value FROM json_each(?3)) ORDER BY seq LIMIT ?4",
    )?;
    let rows = statement
        .query_map(params![run, since, kinds, limit], |row| {
            Ok((row.get::<_, i64>(0)?, row.get::<_, String>(1)?, row.get::<_, String>(2)?))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    rows.into_iter()
        .map(|(seq, kind, payload)| Ok(FactRow { seq, kind, payload: RawValue::from_string(payload)? }))
        .collect()
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct GlyphArgs {
    source: Option<String>,
    fact_seq: Option<i64>,
    achievement: Option<String>,
}

#[derive(Serialize)]
struct FactHead {
    kind: String,
    seq: i64,
    payload: Box<RawValue>,
}

/// Array paths usable in an episode comparison, relative to the renderer input.
/// Sample only keys and scalar types; values and identities stay in the original fact.
#[derive(Serialize)]
struct EpisodeTable {
    rows: Vec<String>,
    count: usize,
    fields: std::collections::BTreeMap<String, &'static str>,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    missing_examples: Vec<MissingFields>,
}

#[derive(Serialize)]
struct MissingFields {
    row_index: usize,
    labels: std::collections::BTreeMap<String, String>,
    unmeasured: Vec<String>,
}

fn episode_tables(heads: &[FactHead], glyph: bool) -> Result<Vec<EpisodeTable>> {
    fn visit(value: &serde_json::Value, path: &mut Vec<String>, out: &mut Vec<EpisodeTable>) {
        if path.len() > 4 || out.len() >= 8 { return; }
        if let Some(rows) = value.as_array() {
            let mut fields = std::collections::BTreeMap::new();
            for row in rows.iter().take(32).filter_map(|row| row.as_object()) {
                for (name, value) in row {
                    let kind = match value {
                        serde_json::Value::Number(_) => "number",
                        serde_json::Value::String(_) => "string",
                        _ => continue,
                    };
                    if fields.len() < 24 || fields.contains_key(name) {
                        fields.entry(name.clone()).and_modify(|old| {
                            if *old != kind { *old = "mixed"; }
                        }).or_insert(kind);
                    }
                }
            }
            if !fields.is_empty() {
                // Sample the same rows as the field catalogue. Include row identifiers next to
                // each gap so an agent can distinguish a missing metric from its neighbor's value.
                let missing_examples = rows.iter().take(32).enumerate().filter_map(|(row_index, value)| {
                    let row = value.as_object()?;
                    let unmeasured: Vec<_> = fields.iter().filter(|(name, kind)| **kind == "number"
                        && !row.get(*name).is_some_and(|value| value.is_number()))
                        .map(|(name, _)| name.clone()).collect();
                    if unmeasured.is_empty() { return None; }
                    let labels = row.iter().filter_map(|(name, value)| {
                        let label = value.as_str()?;
                        (label.len() <= 96).then(|| (name.clone(), label.to_owned()))
                    }).take(4).collect();
                    Some(MissingFields { row_index, labels, unmeasured })
                }).take(8).collect();
                out.push(EpisodeTable { rows: path.clone(), count: rows.len(), fields, missing_examples });
            }
        } else if let Some(object) = value.as_object() {
            for (name, field) in object {
                path.push(name.clone());
                visit(field, path, out);
                path.pop();
            }
        }
    }
    let mut tables = Vec::new();
    for head in heads {
        if glyph && head.kind != "state" { continue; }
        let envelope: serde_json::Value = serde_json::from_str(head.payload.get())?;
        let mut path = if glyph { vec![] } else { vec![head.kind.clone()] };
        if let Some(data) = envelope.get("payload") {
            visit(data, &mut path, &mut tables);
        }
    }
    Ok(tables)
}

/// What the run persists for a source. `Unregistered` is the named absence.
#[derive(Serialize)]
#[serde(tag = "status", rename_all = "snake_case")]
enum GlyphSummary {
    Folded {
        source: String, registration: Box<RawValue>, heads: Vec<FactHead>, episode_tables: Vec<EpisodeTable>, truncated: bool,
        #[serde(skip_serializing_if = "Vec::is_empty")]
        reviews: Vec<MountedReview>,
        #[serde(skip_serializing_if = "Vec::is_empty")]
        mounted_panels: Vec<MountedPanel>,
        #[serde(skip_serializing_if = "Vec::is_empty")]
        owner_mounts: Vec<OwnerMount>,
        /// The source's current reading, also when `fact_seq` cites an older one.
        #[serde(skip_serializing_if = "Option::is_none")]
        measurement: Option<RetainedMeasurement>,
    },
    Unregistered { source: String },
}

/// An existing owner view can be referenced but never revised by a side agent.
#[derive(Serialize)]
struct OwnerMount {
    panel_id: engine_core::view_state::MountId,
    view: engine_core::view_state::ViewId,
}

#[derive(Serialize)]
struct MountedReview {
    mount: engine_core::view_state::MountId,
    #[serde(skip_serializing_if = "Option::is_none")]
    criterion: Option<engine_core::view_state::ReviewCriterion>,
    #[serde(skip_serializing_if = "Option::is_none")]
    checks: Option<engine_core::view_state::PairedReviewChecks>,
}

/// Project an exact, owner-selected achievement from the existing paired producer receipt.
mod achievement {
    use super::*;
    use std::collections::BTreeSet;

    #[derive(Deserialize)]
    struct Envelope { payload: Board }
    #[derive(Deserialize)]
    struct Board { hillclimb: Option<Hillclimb> }
    use crate::surface::paired::{Hillclimb, Policies, HeldOut};
    #[derive(Serialize)]
    struct Row { world: String, seed: Option<bool>, selected: Option<bool>, seed_rollout: Option<String>, selected_rollout: Option<String> }
    #[derive(Default, Serialize)]
    struct Retention {
        baseline_eligible: usize,
        retained: usize,
        lost: usize,
        eligible_outcome_unknown: usize,
        eligibility_unknown: usize,
    }

    impl Retention {
        fn from_rows(rows: &[Row]) -> Self {
            let mut counts = Self::default();
            for row in rows {
                match row.seed {
                    Some(true) => {
                        counts.baseline_eligible += 1;
                        match row.selected {
                            Some(true) => counts.retained += 1,
                            Some(false) => counts.lost += 1,
                            None => counts.eligible_outcome_unknown += 1,
                        }
                    }
                    None => counts.eligibility_unknown += 1,
                    Some(false) => {}
                }
            }
            counts
        }
    }

    #[derive(Serialize)]
    struct Measurements {
        positive_mean_gain: Option<bool>,
        all_eligible_retained: Option<bool>,
        positive_ci_lower_bound: Option<bool>,
    }

    impl Measurements {
        fn paired(held: &HeldOut, counts: &Retention) -> Self {
            let all_eligible_retained = if counts.lost > 0 {
                Some(false)
            } else if counts.baseline_eligible == 0 || counts.eligibility_unknown > 0 || counts.eligible_outcome_unknown > 0 {
                None
            } else {
                Some(true)
            };
            Self {
                positive_mean_gain: held.mean_delta.map(|delta| delta > 0.0),
                all_eligible_retained,
                positive_ci_lower_bound: held.positive_interval(),
            }
        }
    }

    #[derive(Serialize)]
    struct Report<'a> {
        status: &'static str, source: &'a str, seq: i64, achievement: &'a str,
        observed_in_pair: bool,
        #[serde(skip_serializing_if = "Vec::is_empty")]
        observed_id_examples: Vec<String>,
        policies: Policies, held_out: HeldOut, retention: Retention, measurements: Measurements, rows: Vec<Row>,
    }
    pub(super) fn project(source: &str, achievement: &str, heads: &[FactHead]) -> Result<ToolDispatch> {
        let head = heads.iter().find(|h| h.kind == "state");
        let unavailable = || complete(&serde_json::json!({"status":"paired_evidence_unavailable", "source":source,
            "achievement":achievement, "seq":head.map(|h| h.seq)}));
        let Some(head) = head else { return unavailable() };
        let Some(board) = serde_json::from_str::<Envelope>(head.payload.get()).ok().and_then(|e| e.payload.hillclimb)
            else { return unavailable() };
        let mut worlds = BTreeSet::new();
        if board.paired_worlds.is_empty() || board.paired_worlds.len() > ROWS
            || board.paired_worlds.len() != board.held_out.pairs
            || board.paired_worlds.iter().any(|row| row.world.is_empty() || !worlds.insert(&row.world)) {
            return unavailable();
        }
        let ids: BTreeSet<_> = board.paired_worlds.iter()
            .flat_map(|row| [row.seed_achievements.as_ref(), row.champion_achievements.as_ref()])
            .flatten().flatten().map(String::as_str).collect();
        let observed_in_pair = ids.contains(achievement);
        let observed_id_examples = if observed_in_pair { Vec::new() } else {
            ids.iter().filter(|name| name.contains(achievement))
                .chain(ids.iter().filter(|name| !name.contains(achievement)))
                .take(ROWS).map(|name| (*name).to_owned()).collect()
        };
        let attained = |list: Option<Vec<String>>| list.map(|names| names.iter().any(|n| n == achievement));
        let rows: Vec<_> = board.paired_worlds.into_iter().map(|row| Row { world: row.world,
            seed: attained(row.seed_achievements), selected: attained(row.champion_achievements),
            seed_rollout: row.seed_rollout, selected_rollout: row.champion_rollout }).collect();
        let retention = Retention::from_rows(&rows);
        let measurements = Measurements::paired(&board.held_out, &retention);
        complete(&Report {status:"paired_achievement", source, seq:head.seq, achievement,
            policies:board.paired_policies, held_out:board.held_out, observed_in_pair, observed_id_examples,
            retention, measurements, rows})
    }
}

fn glyph_summarize(tx: &Transaction, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<ToolDispatch> {
    let Ok(args) = serde_json::from_str::<GlyphArgs>(call.arguments) else {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    };
    once(tx, step, call, |_| {
        if let Some(seq) = args.fact_seq {
            if seq < 1 || args.source.is_some() || args.achievement.is_some() {
                return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
            }
            let fact = tx.query_row(
                "SELECT s.source,s.registration,json_extract(e.payload,'$.kind'),e.payload FROM events e
                 JOIN surface_sources s ON s.run=e.run AND s.source=json_extract(e.payload,'$.source')
                 WHERE e.run=? AND e.seq=? AND e.kind='source.fact' AND (s.source NOT GLOB 'native-*' OR s.source='native-research-scores')",
                params![step.run, seq], |r| Ok((r.get::<_,String>(0)?, r.get::<_,String>(1)?,
                    r.get::<_,String>(2)?, r.get::<_,String>(3)?)),
            ).optional()?;
            let Some((source, registration, kind, payload)) = fact else {
                return complete(&serde_json::json!({"status":"source_fact_unavailable","fact_seq":seq}));
            };
            let heads = vec![FactHead { kind, seq, payload:RawValue::from_string(payload)? }];
            return folded(tx, step.run, source, registration, heads, false, false);
        }
        let Some(source) = args.source else {
            if args.achievement.is_some() {
                return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
            }
            // The index exposes field names from one small committed head. Full data and
            // unindexed heads remain available by source, including before the first measurement.
            let mut statement = tx.prepare(
                "SELECT s.source, json_extract(s.registration,'$.dialect'), json_extract(s.registration,'$.plugin'),
                        h.kind, h.seq, CASE WHEN length(CAST(e.payload AS BLOB)) <= 8192 THEN e.payload END
                 FROM surface_sources s LEFT JOIN surface_fact_heads h ON h.run=s.run AND h.source=s.source
                    AND h.seq=(SELECT max(t.seq) FROM surface_fact_heads t WHERE t.run=s.run AND t.source=s.source)
                 LEFT JOIN events e ON e.run=h.run AND e.seq=h.seq
                 WHERE s.run=? AND (s.source NOT GLOB 'native-*' OR s.source='native-research-scores')
                 ORDER BY (s.source='native-research-scores') DESC,s.source LIMIT ?",
            )?;
            let rows = statement.query_map(params![step.run, ROWS as i64 + 1], |r| {
                Ok((r.get::<_, String>(0)?, r.get::<_, Option<String>>(1)?, r.get::<_, Option<String>>(2)?,
                    r.get::<_, Option<String>>(3)?, r.get::<_, Option<i64>>(4)?, r.get::<_, Option<String>>(5)?))
            })?.collect::<rusqlite::Result<Vec<_>>>()?;
            let (rows, mut truncated) = bounded(rows);
            let mut sources = Vec::with_capacity(rows.len());
            for (source, dialect, plugin, kind, seq, payload) in rows {
                let mut entry = serde_json::json!({"source":source, "dialect":dialect});
                if let Some(measurement) = measurement(tx, step.run, &source)? {
                    entry["measurement"] = serde_json::to_value(measurement)?;
                }
                if let (Some(kind), Some(seq), Some(raw)) = (kind, seq, payload) {
                    let head = FactHead { kind, seq, payload: RawValue::from_string(raw)? };
                    let fields: std::collections::BTreeSet<_> = episode_tables(&[head], plugin.as_deref() == Some("glyph"))?
                        .into_iter().flat_map(|table| table.fields).filter_map(|(name, kind)|
                            (kind == "number" && name.len() <= 64).then_some(name)).collect();
                    if !fields.is_empty() {
                        entry["measurement_fields"] = serde_json::json!(fields.into_iter().take(8).collect::<Vec<_>>());
                        entry["fact_seq"] = seq.into();
                    }
                }
                sources.push(entry);
            }
            // Include bridge-only registrations, but never disclose their filesystem endpoints.
            let mut streams = tx.prepare(
                "SELECT stream,state,lifecycle FROM glyph_sources g WHERE run=?1 AND NOT EXISTS
                 (SELECT 1 FROM surface_sources s WHERE s.run=g.run AND s.source=g.stream)
                 ORDER BY seq DESC LIMIT ?2")?;
            let remaining = ROWS.saturating_sub(sources.len());
            let rows = streams.query_map(params![step.run, (remaining+1) as i64], |r|
                Ok((r.get::<_,String>(0)?,r.get::<_,String>(1)?,r.get::<_,Option<String>>(2)?)))?;
            for row in rows {
                let (stream,state,lifecycle) = row?;
                if sources.len() == ROWS { truncated = true; break; }
                sources.push(serde_json::json!({"source":stream,"dialect":"glyph-stream",
                    "state":state,"lifecycle":lifecycle,"views":[]}));
            }
            let mounted_panels = panel::list_mounted(tx, step.run, None)?;
            let mut summary = serde_json::json!({"status":"sources", "sources":sources, "truncated":truncated});
            if !mounted_panels.is_empty() {
                summary["mounted_panels"] = serde_json::to_value(mounted_panels)?;
            }
            return complete(&summary);
        };
        let registration: Option<String> = tx
            .query_row(
                "SELECT registration FROM surface_sources WHERE run=? AND source=?",
                params![step.run, source],
                |row| row.get(0),
            )
            .optional()?;
        let Some(registration) = registration else {
            let stream = tx.query_row(
                "SELECT state,lifecycle,last_event,rejected,dropped FROM glyph_sources WHERE run=? AND stream=?",
                params![step.run,source], |r| Ok(serde_json::json!({
                    "source":source, "status":"stream","views":[], "state":r.get::<_,String>(0)?,
                    "lifecycle":r.get::<_,Option<String>>(1)?, "last_event":r.get::<_,i64>(2)?,
                    "rejected":r.get::<_,i64>(3)?, "dropped":r.get::<_,i64>(4)?
                }))).optional()?;
            if let Some(summary) = stream { return complete(&summary); }
            return complete(&GlyphSummary::Unregistered { source });
        };
        let mut statement = tx.prepare(
            "SELECT h.kind,h.seq,e.payload FROM surface_fact_heads h JOIN events e ON e.run=h.run AND e.seq=h.seq
             WHERE h.run=? AND h.source=? ORDER BY h.kind LIMIT ?",
        )?;
        let heads = statement
            .query_map(params![step.run, source, ROWS as i64 + 1], |row| {
                Ok((row.get::<_, String>(0)?, row.get::<_, i64>(1)?, row.get::<_, String>(2)?))
            })?
            .collect::<rusqlite::Result<Vec<_>>>()?
            .into_iter()
            .map(|(kind, seq, payload)| Ok(FactHead { kind, seq, payload: RawValue::from_string(payload)? }))
            .collect::<Result<Vec<_>>>()?;
        let (heads, truncated) = bounded(heads);
        if let Some(achievement) = &args.achievement {
            if !crate::journal::identifier(achievement) {
                return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
            }
            return achievement::project(&source, achievement, &heads);
        }
        folded(tx, step.run, source, registration, heads, truncated, true)
    })
}

/// This tool sees the journal only, so a reading inside its validity is `unknown`, never `fresh`.
fn measurement(tx: &Transaction, run: &str, source: &str) -> Result<Option<RetainedMeasurement>> {
    let stalled = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM side_panels_v1 WHERE run=? AND source=? AND stalled_at_seq IS NOT NULL)",
        params![run, source], |row| row.get(0),
    )?;
    retained_measurement::read(tx, run, source, retained_measurement::now_ms()?, stalled, || Ok(None))
}

fn folded(
    tx: &Transaction, run: &str, source: String, registration: String, heads: Vec<FactHead>,
    truncated: bool, include_reviews: bool,
) -> Result<ToolDispatch> {
    let mut reviews = Vec::new();
    let mut owner_mounts = Vec::new();
    for mount in crate::surface::view::load(tx, run)?.layout.mounts {
        if mount.source_id.as_str() != source {
            continue;
        }
        if mount.mounted_by.is_none() {
            owner_mounts.push(OwnerMount { panel_id: mount.id.clone(), view: mount.view_id });
        }
        if include_reviews && (mount.review_criterion.is_some() || mount.review_checks.is_some()) {
            reviews.push(MountedReview {
                mount: mount.id, criterion: mount.review_criterion, checks: mount.review_checks,
            });
        }
    }
    let mounted_panels = panel::list_mounted(tx, run, Some(&source))?;
    let measurement = measurement(tx, run, &source)?;
    let registered: serde_json::Value = serde_json::from_str(&registration)?;
    let episode_tables = episode_tables(&heads, registered["plugin"] == "glyph")?;
    complete(&GlyphSummary::Folded {
        reviews, mounted_panels, owner_mounts, measurement, source, registration: RawValue::from_string(registration)?, episode_tables, heads, truncated,
    })
}

pub(crate) const HILLCLIMB_READ: LaneTool = LaneTool {
    name: "hillclimb_read",
    description: "Read Hillclimb evidence: `status` for a producer_run launched in this session, `campaigns`, `candidates` of a campaign seq, or `grades` after a journal seq. Read-only; store queries return at most 64 rows and flag truncation.",
    parameters: HILLCLIMB_READ_SCHEMA,
    handler: hillclimb_read,
};

pub(crate) const GLYPH_SUMMARIZE: LaneTool = LaneTool {
    name: "glyph_summarize",
    description: "Call with no arguments to list registered producers and a bounded sample of measured fields from their latest facts. Use those fields to identify the producer that measures the first required comparison. Given a journal citation, supply fact_seq alone to resolve that exact producer fact and its source ID. Supply a source ID to read the current fold and its mounted review checks. Reuse an existing owner_mounts entry for the requested view without calling panel_update. An unregistered name can be recovered by listing sources. Supply achievement to inspect exact paired attainment, policy identities, and rollout receipts.",
    parameters: GLYPH_SUMMARIZE_SCHEMA,
    handler: glyph_summarize,
};

/// `query` selects the variant; `campaign` belongs to `candidates`, `since` to `grades`.
const HILLCLIMB_READ_SCHEMA: &str = r#"{"type":"object","properties":{"query":{"enum":["campaigns","status","candidates","grades"]},"producer_run":{"type":"string"},"campaign":{"type":"integer"},"since":{"type":"integer"}},"required":["query"],"additionalProperties":false}"#;
const GLYPH_SUMMARIZE_SCHEMA: &str = r#"{"type":"object","properties":{"source":{"type":"string"},"fact_seq":{"type":"integer","minimum":1},"achievement":{"type":"string"}},"additionalProperties":false}"#;

#[cfg(test)]
#[path = "advisor_tests.rs"]
mod tests;
