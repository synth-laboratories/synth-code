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

use super::{LaneTool, once};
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
    source: String,
}

#[derive(Serialize)]
struct FactHead {
    kind: String,
    seq: i64,
    payload: Box<RawValue>,
}

/// What the run persists for a source. `Unregistered` is the named absence.
#[derive(Serialize)]
#[serde(tag = "status", rename_all = "snake_case")]
enum GlyphSummary {
    Folded { source: String, registration: Box<RawValue>, heads: Vec<FactHead>, truncated: bool },
    Unregistered { source: String },
}

fn glyph_summarize(tx: &Transaction, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<ToolDispatch> {
    let Ok(args) = serde_json::from_str::<GlyphArgs>(call.arguments) else {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    };
    once(tx, step, call, |_| {
        let registration: Option<String> = tx
            .query_row(
                "SELECT registration FROM surface_sources WHERE run=? AND source=?",
                params![step.run, args.source],
                |row| row.get(0),
            )
            .optional()?;
        let Some(registration) = registration else {
            return complete(&GlyphSummary::Unregistered { source: args.source });
        };
        let mut statement = tx.prepare(
            "SELECT h.kind,h.seq,e.payload FROM surface_fact_heads h JOIN events e ON e.run=h.run AND e.seq=h.seq
             WHERE h.run=? AND h.source=? ORDER BY h.kind LIMIT ?",
        )?;
        let heads = statement
            .query_map(params![step.run, args.source, ROWS as i64 + 1], |row| {
                Ok((row.get::<_, String>(0)?, row.get::<_, i64>(1)?, row.get::<_, String>(2)?))
            })?
            .collect::<rusqlite::Result<Vec<_>>>()?
            .into_iter()
            .map(|(kind, seq, payload)| Ok(FactHead { kind, seq, payload: RawValue::from_string(payload)? }))
            .collect::<Result<Vec<_>>>()?;
        let (heads, truncated) = bounded(heads);
        complete(&GlyphSummary::Folded {
            source: args.source,
            registration: RawValue::from_string(registration)?,
            heads,
            truncated,
        })
    })
}

pub(crate) const HILLCLIMB_READ: LaneTool = LaneTool {
    name: "hillclimb_read",
    description: "Read the Hillclimb store: `campaigns`, `candidates` of a campaign seq, or grade facts after a journal seq. Read-only; at most 64 rows, `truncated` when more match.",
    parameters: HILLCLIMB_READ_SCHEMA,
    handler: hillclimb_read,
};

pub(crate) const GLYPH_SUMMARIZE: LaneTool = LaneTool {
    name: "glyph_summarize",
    description: "The folded summary the run persists for a Glyph source: its registration and latest fact per kind. Read-only.",
    parameters: GLYPH_SUMMARIZE_SCHEMA,
    handler: glyph_summarize,
};

/// `query` selects the variant; `campaign` belongs to `candidates`, `since` to `grades`.
const HILLCLIMB_READ_SCHEMA: &str = r#"{"type":"object","properties":{"query":{"enum":["campaigns","candidates","grades"]},"campaign":{"type":"integer"},"since":{"type":"integer"}},"required":["query"],"additionalProperties":false}"#;
const GLYPH_SUMMARIZE_SCHEMA: &str = r#"{"type":"object","properties":{"source":{"type":"string"}},"required":["source"],"additionalProperties":false}"#;

#[cfg(test)]
#[path = "advisor_tests.rs"]
mod tests;
