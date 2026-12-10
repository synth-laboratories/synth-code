//! Setup and judge context for a woken side agent (SYN-6427, SIDE_AGENTS_SPEC §3.2).
//!
//! Mechanism only; what an agent receives is its entry's profile data:
//! - **setup**: when the wake is a launch signal and the entry has `monitor_templates` for the
//!   launch kind, the turn gets the ready-made `monitor_create` arguments to issue;
//! - **judge**: otherwise, each judge item the entry's `context.items` names is rendered inline:
//!   `evidence_cohort` (latest grade facts), `hypothesis` (the latest campaign objective) and
//!   `prior_recommendations` (the agent's own earlier steers and summaries).
//!
//! The fired monitor's snapshot is already in the wake's trigger; this module adds the rest.
//! A role with no entry, or an entry naming none of these items, gets the wake unchanged.

use anyhow::Result;
use rusqlite::{OptionalExtension, Transaction, params};
use serde::Serialize;
use serde_json::{Value, json};

use crate::profile_agents::{AgentEntry, LaunchKind};

mod slug;
pub(crate) use slug::TargetSlug;

/// Facts per item (limits.toml `read_journal_rows_max`, the side-agent read bound).
const ROWS: usize = engine_core::limits::READ_JOURNAL_ROWS_MAX;

const EVIDENCE_ITEM: &str = "evidence_cohort";
const HYPOTHESIS_ITEM: &str = "hypothesis";
const PRIOR_ITEM: &str = "prior_recommendations";

const HILLCLIMB_GRADE_KIND: &str = "hillclimb.grade.recorded";
/// The journal kinds that carry graded evidence.
/// lane:advfail (SYN-6427): a refused evaluation is evidence too; its fact carries the typed cause.
const EVIDENCE_KINDS: [&str; 3] =
    [HILLCLIMB_GRADE_KIND, "experiment.paired_grade.recorded", crate::surface::native::WORKSPACE_EVALUATION_FAILED];
/// The failure facts a setup wake carries, so a launch that is itself a failure is not lost.
const FAILURE_KINDS: [&str; 1] = [crate::surface::native::WORKSPACE_EVALUATION_FAILED];
/// Evidence bytes in one woken input (limits.toml `rust_side_judge_evidence_bytes_max`).
const EVIDENCE_BYTES: usize = engine_core::limits::SIDE_JUDGE_EVIDENCE_BYTES_MAX;
/// Grade fields the judge does not read: operation ids and policy digests.
const EVIDENCE_OMITTED: [&str; 3] = ["operation", "baseline_sha256", "evaluator"];
/// A Hillclimb grade restates its `pair` at top level (`cohort`, `candidate_value`, ...); a
/// paired grade has only the `pair`, so it keeps it.
const COHORT_FIELD: &str = "cohort";
const PAIR_FIELD: &str = "pair";
const CAMPAIGN_KIND: &str = "hillclimb.campaign.revised";
const LAUNCH_KIND: &str = "source.registered";
const ASKED_KIND: &str = "input.received";
/// Where an owner input's text sits in its `input.received` payload.
const ASKED_TEXT: &str = "/parts/0/text";
const STEER_KIND: &str = "agent.message";
const SUMMARY_KIND: &str = "agent.notice";

/// The source plugins whose registration is a Hillclimb run or an eval; any other source is a job.
const HILLCLIMB_PLUGIN: &str = "hillclimb";
const GLYPH_PLUGIN: &str = "glyph";
const EVAL_PLUGIN: &str = "harbor";

/// Whether a Glyph-mounted source id (`craftax-<sha32>` or `hillclimb-*`) carries a Hillclimb
/// optimizer stream rather than a generic job dashboard.
fn is_hillclimb_glyph_target(target: &str) -> bool {
    target.starts_with("craftax-") || target.starts_with("hillclimb-")
}

/// The `FROM events` filter selecting the Hillclimb grades of a launch target (`?1` run, `?2`
/// target). Production grades are native facts: `source.fact` envelopes under `native-hillclimb`
/// whose numeric `campaign` is a `hillclimb.campaign.revised` seq. A grade belongs to the target
/// when it was journaled under the registered source `?2` (a Hillclimb launch's target), or when
/// its campaign seq is a revision of the campaign id `?2` (`hillclimb_campaigns`). Never by name.
pub(crate) const HILLCLIMB_GRADES_OF: &str = "WHERE run=?1 AND kind='source.fact'
    AND json_extract(payload,'$.source') GLOB 'native-*'
    AND json_extract(payload,'$.kind')='hillclimb.grade.recorded'
    AND (json_extract(payload,'$.source')=?2
         OR json_extract(payload,'$.payload.campaign') IN (SELECT seq FROM hillclimb_campaigns WHERE run=?1 AND id=?2))";

/// What launched: its kind and the id the monitors watch.
#[derive(Clone, Debug, PartialEq, Serialize)]
pub(crate) struct Launch {
    pub(crate) kind: LaunchKind,
    pub(crate) target: String,
}

/// A watch request: the owner's text (the setup reads it) and its slug, the launch target.
#[derive(Clone, Debug, PartialEq, Serialize)]
pub(crate) struct Asked {
    pub(crate) text: String,
}

/// One `monitor_create` call the setup turn should make.
#[derive(Clone, Debug, PartialEq, Serialize)]
pub(crate) struct PlannedMonitor {
    pub(crate) id: String,
    pub(crate) spec: Value,
}

/// The hypothesis under test. `Unstated` is the named absence.
#[derive(Clone, Debug, PartialEq, Serialize)]
#[serde(tag = "status", rename_all = "snake_case")]
pub(crate) enum Hypothesis {
    Stated { objective: String, seq: i64 },
    Unstated,
}

/// What an earlier output of this agent was.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum PriorKind {
    /// A message queued to another role.
    Steer,
    /// A notice to the user.
    Summary,
}

#[derive(Clone, Debug, PartialEq, Serialize)]
pub(crate) struct Prior {
    pub(crate) seq: i64,
    pub(crate) kind: PriorKind,
    pub(crate) text: String,
}

#[derive(Clone, Debug, PartialEq, Serialize)]
pub(crate) struct Evidence {
    pub(crate) seq: i64,
    pub(crate) kind: String,
    pub(crate) fact: Value,
}

/// The judge items an entry asked for; an item it did not name is `None`.
#[derive(Clone, Debug, Default, PartialEq, Serialize)]
pub(crate) struct JudgeContext {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) evidence: Option<Vec<Evidence>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) hypothesis: Option<Hypothesis>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) prior_recommendations: Option<Vec<Prior>>,
}

impl JudgeContext {
    fn is_empty(&self) -> bool {
        self.evidence.is_none() && self.hypothesis.is_none() && self.prior_recommendations.is_none()
    }
}

/// The text of the input a fired wake queues for `role`: `{"wake": woken}`, plus `setup` or
/// `judge` when the role's applied entry asks for them.
pub(crate) fn woken_text(tx: &Transaction, run: &str, role: &str, woken: Value) -> Result<String> {
    let entry = crate::profile_agents::store::active(tx, run)?
        .and_then(|set| set.agents.into_iter().find(|entry| entry.name == role));
    let Some(entry) = entry else {
        return Ok(json!({ "wake": woken }).to_string());
    };
    let mut input = trigger_context(tx, run, &entry, &woken)?;
    input["wake"] = woken;
    Ok(input.to_string())
}

/// Attach the configured self-ask context to the existing owner turn, without
/// creating another input. The owner's prompt retains its original identity.
pub(crate) fn direct_request_context(
    tx: &Transaction<'_>,
    run: &str,
    role: &str,
    cause: i64,
) -> Result<Option<Value>> {
    crate::wakes::policy::seed(tx, run)?;
    let entry = crate::profile_agents::store::working(tx, run)?
        .agents.into_iter().find(|entry| entry.enabled && entry.name == role);
    let Some(entry) = entry else { return Ok(None) };
    let signal = format!("user.asked:{role}");
    let configured = entry.wake.signals.iter().any(|item| item.0.trim() == signal);
    let condition = crate::wakes::Condition::Signal {
        source: crate::wakes::SignalSource::UserAsked { role: role.to_owned() },
    };
    let registered: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM wakes WHERE run=? AND role=? AND condition=? AND state='live')",
        params![run, role, condition.encode()?],
        |row| row.get(0),
    )?;
    if !configured && !registered {
        return Ok(None);
    }
    let ask = json!({"trigger":{"signal":{"kind":ASKED_KIND,"seq":cause}}});
    let supplemental = trigger_context(tx, run, &entry, &ask)?;
    Ok((supplemental != json!({})).then_some(supplemental))
}

fn trigger_context(tx: &Transaction<'_>, run: &str, entry: &AgentEntry, woken: &Value) -> Result<Value> {
    if woken.pointer("/trigger/signal/kind").and_then(Value::as_str) == Some("glyph.paired_evidence")
        && let Some(seq) = woken.pointer("/trigger/signal/seq").and_then(Value::as_i64)
    {
        let raw: String = tx.query_row("SELECT payload FROM events WHERE run=? AND seq=? AND kind='glyph.paired_evidence'",
            params![run, seq], |r| r.get(0))?;
        let source: Value = serde_json::from_str(&raw)?;
        return Ok(json!({"paired_evidence":source,"judge":judge_context(tx,run,entry)?}));
    }
    if let Some((launch, asked)) = launch(tx, run, woken)? {
        let monitors = setup_plan(entry, &launch);
        // A registration is a setup turn even when no template matches this launch.
        // Falling through would attach an unrelated evidence cohort and invite a second review.
        let registration_setup = asked.is_none() && !entry.monitor_templates.is_empty();
        if registration_setup || !monitors.is_empty() {
            let mut setup = json!({"launch": launch, "monitor_create": monitors});
            if let Some(asked) = asked {
                setup["asked"] = serde_json::to_value(asked)?;
            }
            let failures = failures(tx, run)?; // lane:advfail
            if !failures.is_empty() {
                setup["failures"] = serde_json::to_value(failures)?;
            }
            return Ok(json!({"setup": setup}));
        }
    }
    let judge = judge_context(tx, run, entry)?;
    if judge.is_empty() {
        return Ok(json!({}));
    }
    Ok(json!({"judge": judge}))
}

/// The entry's templates for `launch.kind`, instantiated for `launch.target`.
pub(crate) fn setup_plan(entry: &AgentEntry, launch: &Launch) -> Vec<PlannedMonitor> {
    entry
        .monitor_templates
        .iter()
        .filter(|template| template.launch == launch.kind)
        .map(|template| {
            let (id, spec) = template.instantiate(&launch.target);
            PlannedMonitor { id, spec }
        })
        .collect()
}

/// The launch a wake's signal names, or `None` for any other trigger.
///
/// - `source.registered`: the registered source is the target. Built-in domain folds
///   (`native-*`) are launches only for Hillclimb (its first campaign registers
///   `native-hillclimb`); a memory or research fold is not launched work.
/// - `input.received` (a `user.asked` wake): the owner's text, slugged into the target.
fn launch(tx: &Transaction, run: &str, woken: &Value) -> Result<Option<(Launch, Option<Asked>)>> {
    let Some(signal) = woken.pointer("/trigger/signal") else {
        return Ok(None);
    };
    let (Some(kind), Some(seq)) = (signal.get("kind").and_then(Value::as_str), signal.get("seq").and_then(Value::as_i64))
    else {
        return Ok(None);
    };
    let payload: Option<String> = tx
        .query_row("SELECT payload FROM events WHERE run=? AND seq=?", params![run, seq], |row| row.get(0))
        .optional()?;
    let Some(payload) = payload else { return Ok(None) };
    let payload: Value = serde_json::from_str(&payload)?;
    let text = |pointer: &str| payload.pointer(pointer).and_then(Value::as_str).map(str::to_owned);
    Ok(match kind {
        LAUNCH_KIND => registered_launch(&payload).map(|launch| (launch, None)),
        ASKED_KIND => text(ASKED_TEXT).and_then(|asked| {
            watch_request_target(&asked).map(|slug| {
                (Launch { kind: LaunchKind::Watch, target: slug.as_str().to_owned() }, Some(Asked { text: asked }))
            })
        }),
        _ => None,
    })
}

/// Leading prose words after `watch`/`monitor` that mark idiomatic English rather than
/// an explicit target identifier directive.
const NON_TARGET_LEAD_WORDS: &[&str] = &[
    "a",
    "all",
    "an",
    "any",
    "as",
    "both",
    "carefully",
    "closely",
    "each",
    "every",
    "for",
    "how",
    "if",
    "in",
    "it",
    "less",
    "more",
    "my",
    "on",
    "our",
    "out",
    "over",
    "regression",
    "regressions",
    "that",
    "the",
    "them",
    "these",
    "this",
    "those",
    "to",
    "what",
    "when",
    "where",
    "whether",
    "why",
    "your",
];

/// Extract a sanitized watch target only when the owner gives an explicit watch/monitor target
/// identifier directive (`watch <target>`, `monitor <target>`, or `watch: <target>`, optionally
/// prefixed with `please `). Ordinary questions and idiomatic prose phrases such as
/// `"watch out for regressions"` or `"monitor whether held-out drops"` return `None`.
fn watch_request_target(asked: &str) -> Option<TargetSlug> {
    let trimmed = asked.trim();
    if trimmed.is_empty() || trimmed.ends_with('?') || trimmed.contains(['\n', '\r', '!', ';', ',']) {
        return None;
    }
    let body = strip_ascii_prefix_word(trimmed, "please").unwrap_or(trimmed).trim_start();
    let (explicit_colon, raw_target) = strip_ascii_directive(body, "watch")
        .or_else(|| strip_ascii_directive(body, "monitor"))?;
    let target = compact_slash_target(raw_target.trim())?;
    if target.ends_with('.') {
        return None;
    }
    let lead = target.split('/').next().unwrap_or_default();
    if NON_TARGET_LEAD_WORDS.iter().any(|word| lead.eq_ignore_ascii_case(word)) {
        return None;
    }
    let has_identifier_shape = target
        .chars()
        .any(|ch| ch.is_ascii_digit() || matches!(ch, '-' | '_' | '/' | ':' | '.'));
    if !explicit_colon && !has_identifier_shape {
        return None;
    }
    TargetSlug::from_text(&target)
}

/// Normalize optional whitespace around `/` path separators (e.g. `"Job-3 / ../{target}"`),
/// returning `None` when whitespace separates distinct prose tokens.
fn compact_slash_target(raw: &str) -> Option<String> {
    if raw.is_empty() {
        return None;
    }
    let mut parts = Vec::new();
    for segment in raw.split('/') {
        let piece = segment.trim();
        if piece.is_empty() || piece.chars().any(char::is_whitespace) {
            return None;
        }
        parts.push(piece);
    }
    Some(parts.join("/"))
}

fn strip_ascii_prefix_word<'a>(text: &'a str, word: &str) -> Option<&'a str> {
    let rest = text.get(word.len()..)?;
    (text.get(..word.len())?.eq_ignore_ascii_case(word)
        && rest.chars().next().is_some_and(char::is_whitespace))
    .then_some(rest)
}

fn strip_ascii_directive<'a>(text: &'a str, verb: &str) -> Option<(bool, &'a str)> {
    let rest = text.get(verb.len()..)?;
    if !text.get(..verb.len())?.eq_ignore_ascii_case(verb) {
        return None;
    }
    let first = rest.chars().next()?;
    if first == ':' {
        Some((true, &rest[1..]))
    } else if first.is_whitespace() {
        Some((false, rest))
    } else {
        None
    }
}

/// Classify a registration once for both wake filtering and monitor setup.
pub(crate) fn registered_launch(payload: &Value) -> Option<Launch> {
    let target = payload.get("source")?.as_str()?;
    let kind = match payload.get("plugin").and_then(Value::as_str) {
        Some(HILLCLIMB_PLUGIN) => LaunchKind::Hillclimb,
        Some(GLYPH_PLUGIN) if is_hillclimb_glyph_target(target) => LaunchKind::Hillclimb,
        Some(crate::surface::native::WORKSPACE_DIALECT) => LaunchKind::WorkspaceEvaluation,
        _ if crate::surface::native::is_native_source(target) => return None,
        Some(EVAL_PLUGIN) => LaunchKind::Eval,
        _ => LaunchKind::Job,
    };
    Some(Launch { kind, target: target.into() })
}

/// The judge items `entry.context.items` names, read from the journal.
pub(crate) fn judge_context(tx: &Transaction, run: &str, entry: &AgentEntry) -> Result<JudgeContext> {
    let wants = |item: &str| entry.context.items.iter().any(|named| named == item);
    Ok(JudgeContext {
        evidence: if wants(EVIDENCE_ITEM) { Some(evidence(tx, run)?) } else { None },
        hypothesis: if wants(HYPOTHESIS_ITEM) { Some(hypothesis(tx, run)?) } else { None },
        prior_recommendations: if wants(PRIOR_ITEM) { Some(prior(tx, run, &entry.name)?) } else { None },
    })
}

/// The latest graded facts (native `source.fact` envelopes, unwrapped), oldest first: at most
/// [`ROWS`], each without its digest and bookkeeping fields ([`EVIDENCE_OMITTED`]), and only as
/// many of the newest as fit [`EVIDENCE_BYTES`], so the woken input stays under the inline bound.
fn evidence(tx: &Transaction, run: &str) -> Result<Vec<Evidence>> {
    let mut statement = tx.prepare(
        "SELECT seq,kind,payload FROM native_domain_events WHERE run=?1 AND kind IN (?2,?3,?4) ORDER BY seq DESC LIMIT ?5",
    )?;
    let rows = statement
        .query_map(params![run, EVIDENCE_KINDS[0], EVIDENCE_KINDS[1], EVIDENCE_KINDS[2], ROWS as i64], |row| {
            Ok((row.get::<_, i64>(0)?, row.get::<_, String>(1)?, row.get::<_, String>(2)?))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let mut kept = Vec::new();
    let mut bytes = 0usize;
    for (seq, kind, payload) in rows {
        let mut fact: Value = serde_json::from_str(&payload)?;
        if let Some(fields) = fact.as_object_mut() {
            let restates = fields.contains_key(COHORT_FIELD);
            fields.retain(|key, _| !EVIDENCE_OMITTED.contains(&key.as_str()) && !(restates && key == PAIR_FIELD));
            if kind == HILLCLIMB_GRADE_KIND {
                // The native grade carries one scored pair. Preserve measured bounds if a future producer adds them.
                fields.entry("confidence_interval").or_insert(Value::Null);
            }
        }
        let item = Evidence { seq, kind, fact };
        bytes += serde_json::to_string(&item)?.len();
        if bytes > EVIDENCE_BYTES {
            break;
        }
        kept.push(item);
    }
    kept.reverse();
    Ok(kept)
}

/// lane:advfail: the run's failure facts ([`FAILURE_KINDS`]), oldest first, at most [`ROWS`].
fn failures(tx: &Transaction, run: &str) -> Result<Vec<Evidence>> {
    let mut statement = tx.prepare(
        "SELECT seq,kind,payload FROM native_domain_events WHERE run=?1 AND kind=?2 ORDER BY seq DESC LIMIT ?3",
    )?;
    let rows = statement
        .query_map(params![run, FAILURE_KINDS[0], ROWS as i64], |row| {
            Ok((row.get::<_, i64>(0)?, row.get::<_, String>(1)?, row.get::<_, String>(2)?))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let mut failures = rows
        .into_iter()
        .map(|(seq, kind, payload)| Ok(Evidence { seq, kind, fact: serde_json::from_str(&payload)? }))
        .collect::<Result<Vec<_>>>()?;
    failures.reverse();
    Ok(failures)
}

fn hypothesis(tx: &Transaction, run: &str) -> Result<Hypothesis> {
    let row: Option<(i64, Option<String>)> = tx
        .query_row(
            "SELECT seq,json_extract(payload,'$.objective') FROM native_domain_events WHERE run=? AND kind=? ORDER BY seq DESC LIMIT 1",
            params![run, CAMPAIGN_KIND],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?;
    Ok(match row {
        Some((seq, Some(objective))) => Hypothesis::Stated { objective, seq },
        _ => Hypothesis::Unstated,
    })
}

/// `role`'s own earlier steers (`agent.message` it sent) and summaries (`agent.notice`).
fn prior(tx: &Transaction, run: &str, role: &str) -> Result<Vec<Prior>> {
    let mut statement = tx.prepare(
        "SELECT seq,kind,coalesce(json_extract(payload,'$.summary'),json_extract(payload,'$.text'),'')
         FROM events WHERE run=?1 AND kind IN (?2,?3) AND json_extract(payload,'$.from')=?4
         ORDER BY seq DESC LIMIT ?5",
    )?;
    let mut rows = statement
        .query_map(params![run, STEER_KIND, SUMMARY_KIND, role, ROWS as i64], |row| {
            Ok((row.get::<_, i64>(0)?, row.get::<_, String>(1)?, row.get::<_, String>(2)?))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    rows.reverse();
    Ok(rows
        .into_iter()
        .map(|(seq, kind, text)| Prior {
            seq,
            kind: if kind == STEER_KIND { PriorKind::Steer } else { PriorKind::Summary },
            text,
        })
        .collect())
}

#[cfg(test)]
#[path = "side_judge_tests.rs"]
mod tests;
