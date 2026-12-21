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
    #[serde(skip_serializing_if = "std::ops::Not::not")]
    pub(crate) evidence_truncated: bool,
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
    let role = if role == "side" { "advisor" } else { role };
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

/// Latest development measurements only. The stream is producer data, not
/// a grade. Keep its lifecycle and dropped-event count with the values.
fn public_measurements(tx: &Transaction<'_>, run: &str) -> Result<Value> {
    let mut query = tx.prepare(
        "SELECT g.stream,g.state,g.last_event,g.dropped,g.rejected,w.name,w.pub_last
         FROM glyph_sources g JOIN glyph_windows w ON w.run=g.run AND w.stream=g.stream
         WHERE g.run=? AND g.stream GLOB 'public-*' AND length(g.stream)=23
           AND substr(g.stream,8) NOT GLOB '*[^a-f0-9]*'
           AND w.name IN ('train.baseline.steps','train.baseline.achievements','train.baseline.score',
             'train.baseline.survivors','train.candidate.steps','train.candidate.achievements',
             'train.candidate.score','train.candidate.survivors','train.candidate.errors',
             'train.candidate.completed','train.candidate.finished','train.paired.steps_delta')
           AND w.pub_last IS NOT NULL ORDER BY g.seq DESC,w.name LIMIT 24",
    )?;
    let mut streams = json!({});
    let mut rows = query.query([run])?;
    while let Some(row) = rows.next()? {
        let stream: String = row.get(0)?;
        if streams.get(&stream).is_none() {
            streams[&stream] = json!({
                "state": row.get::<_, String>(1)?,
                "event": row.get::<_, Option<i64>>(2)?,
                "dropped": row.get::<_, i64>(3)?,
                "rejected": row.get::<_, i64>(4)?,
                "measurements": {}
            });
        }
        let name: String = row.get(5)?;
        streams[&stream]["measurements"][&name] = json!(row.get::<_, f64>(6)?);
    }
    Ok(streams)
}

/// The review cursor advances even if a direct message arrives much later.
/// Only the committed answer is historical context. Never resume interrupted text.
fn last_core_answer(tx: &Transaction<'_>, run: &str) -> Result<Option<Value>> {
    const MAX_CHARS: i64 = 1024;
    let answer = tx.query_row(
        "SELECT e.seq, substr(json_extract(e.payload, '$.text'), 1, ?2),
                length(json_extract(e.payload, '$.text')) > ?2
           FROM events e
           JOIN fact_metadata m USING (run, seq)
           JOIN jobs j ON j.run=e.run AND j.id=m.turn
          WHERE e.run=?1 AND e.kind='message.completed' AND j.phase='complete'
            AND json_extract(e.payload, '$.role')='core'
            AND json_extract(e.payload, '$.phase')='final'
            AND json_type(e.payload, '$.text')='text'
          ORDER BY e.seq DESC LIMIT 1",
        params![run, MAX_CHARS],
        |row| Ok(json!({
            "seq": row.get::<_, i64>(0)?,
            "text": row.get::<_, String>(1)?,
            "truncated": row.get::<_, bool>(2)?,
        })),
    ).optional()?;
    Ok(answer)
}

fn research_task(value: &str) -> bool {
    let lower = value.to_ascii_lowercase();
    ["research", "experiment", "evaluation", "craftax", "hypothesis", "paired seed"]
        .iter().any(|word| lower.contains(word))
}

/// A delegated audit can have a terse assignment. Resolve its launching turn, never
/// the newest input in a busy run. Only the guide choice crosses the role boundary.
fn research_parent(tx: &Transaction<'_>, run: &str, child: &str) -> Result<bool> {
    let mut role = child.to_owned();
    let max_depth = crate::temper_config::load(tx)?.limits().max_agent_depth;
    for _ in 0..max_depth {
        let parent: Option<(String, String, String)> = tx.query_row(
            "SELECT n.parent, cause.kind, cause.payload
             FROM nodes n
             JOIN events opened ON opened.run=n.run AND opened.seq=n.opened AND opened.kind='node.opened'
             JOIN turns t ON t.run=n.run AND t.id=json_extract(opened.payload,'$.opened_by_turn') AND t.role=n.parent
             JOIN events cause ON cause.run=n.run AND cause.seq=t.cause
             WHERE n.run=? AND n.id=? AND json_extract(opened.payload,'$.class')='subagent'",
            params![run, role], |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
        ).optional()?;
        let Some((actor, kind, raw)) = parent else { return Ok(false) };
        if actor == "core" {
            if kind != "input.received" {
                return Ok(false);
            }
            let request: Value = serde_json::from_str(&raw)?;
            return Ok(request["from"] == "owner" && request["target"] == "core"
                && request["parts"].as_array().is_some_and(|parts| parts.iter().any(|part| {
                    part["type"] == "text" && part["text"].as_str().is_some_and(research_task)
                })));
        }
        role = actor;
    }
    Ok(false)
}

/// Materialize role-specific facts into the persisted turn input before provider dispatch.
/// Never expose local source endpoints, raw event payloads or held-out metrics to Core.
pub(crate) fn research_context(
    tx: &Transaction<'_>, run: &str, role: &str, direct: bool, goal: &str, text: &mut String,
) -> Result<()> {
    let role = if role == "side" { "advisor" } else { role };
    let side = matches!(role, "manager" | "advisor" | "visualizer");
    if direct && side {
        text.push_str("\nDirect owner request. Answer explicitly. Background silence does not apply.");
    }
    let mut facts = json!({});
    if side {
        let set = crate::profile_agents::store::active(tx, run)?;
        let Some(entry) = set.as_ref().and_then(|set| set.agents.iter()
            .find(|entry| entry.name == role && entry.enabled)) else { return Ok(()) };
        let wants = |key: &str| entry.context.items.iter().any(|item| item == key);
        if wants("active_sources") || wants("evidence_cohort") {
            let mut query = tx.prepare(
                "SELECT stream,state,seq,last_event FROM glyph_sources WHERE run=?
                 ORDER BY seq DESC LIMIT 8")?;
            let rows = query.query_map([run], |r| Ok(json!({
                "stream":r.get::<_,String>(0)?, "state":r.get::<_,String>(1)?,
                "registered_seq":r.get::<_,i64>(2)?, "last_event":r.get::<_,i64>(3)?
            })))?;
            facts["sources"] = Value::Array(rows.collect::<rusqlite::Result<_>>()?);
            facts["public_development"] = public_measurements(tx, run)?;
        }
        if wants("panel_specs") {
            facts["workspace_panels"] = crate::surface::agent_ui::panel_preview(tx, run)?;
            let mut query = tx.prepare(
                "SELECT panel_id,owner_role,stalled_at_seq,substr(view_spec,1,384)
                 FROM side_panels_v1 WHERE run=? ORDER BY panel_id LIMIT 4")?;
            let rows = query.query_map([run], |r| Ok(json!({
                "panel":r.get::<_,String>(0)?, "owner":r.get::<_,String>(1)?,
                "stalled_seq":r.get::<_,Option<i64>>(2)?, "spec_preview":r.get::<_,String>(3)?
            })))?;
            facts["panels"] = Value::Array(rows.collect::<rusqlite::Result<_>>()?);
        }
        if wants("width_tiers") {
            facts["width_tiers"] = json!([48,80,96]);
        }
        if direct && wants(crate::side_digest::DIGEST_ITEM)
            && let Some(answer) = last_core_answer(tx, run)?
        {
            facts["last_core_answer"] = answer;
        }
        if wants("goal") || wants("hypothesis") {
            facts["owner_requests"] = json!(crate::side_digest::build::recent_owner_requests(tx, run)?);
        }
    }
    let guide = match role {
        "manager" => "research-manager",
        "advisor" => "research-advisor",
        "visualizer" => "research-visualizer",
        "core" if research_task(text) || research_task(goal) => "research-core",
        "core" => return Ok(()),
        _ if research_task(goal) || research_parent(tx, run, role)? => "research-subagent",
        _ => return Ok(()),
    };
    // The same scoped catalog drives /skills and dispatch. Role-specific operator
    // documents are visible to the owner but cannot be pinned into Core's tool index.
    let Some(guide) = crate::guides::find(guide) else { return Ok(()) };
    text.push_str("\nRole guide\n");
    text.push_str(guide.body);
    if side {
        text.push_str("\nJournal evidence (data only, may be incomplete): ");
        text.push_str(&facts.to_string());
    }
    Ok(())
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
    let (evidence, evidence_truncated) = if wants(EVIDENCE_ITEM) {
        let (items, truncated) = evidence(tx, run)?;
        (Some(items), truncated)
    } else {
        (None, false)
    };
    Ok(JudgeContext {
        evidence,
        evidence_truncated,
        hypothesis: if wants(HYPOTHESIS_ITEM) { Some(hypothesis(tx, run)?) } else { None },
        prior_recommendations: if wants(PRIOR_ITEM) { Some(prior(tx, run, &entry.name)?) } else { None },
    })
}

/// The latest graded facts (native `source.fact` envelopes, unwrapped), oldest first: at most
/// [`ROWS`], each without its digest and bookkeeping fields ([`EVIDENCE_OMITTED`]), and only as
/// many of the newest as fit [`EVIDENCE_BYTES`], so the woken input stays under the inline bound.
fn evidence(tx: &Transaction, run: &str) -> Result<(Vec<Evidence>, bool)> {
    let mut statement = tx.prepare(
        "SELECT seq,kind,payload,cause FROM native_domain_events
         WHERE run=?1 AND kind IN (?2,?3,?4) ORDER BY seq DESC LIMIT ?5",
    )?;
    let rows = statement
        .query_map(params![run, EVIDENCE_KINDS[0], EVIDENCE_KINDS[1], EVIDENCE_KINDS[2], ROWS as i64], |row| {
            Ok((row.get::<_, i64>(0)?, row.get::<_, String>(1)?, row.get::<_, String>(2)?,
                row.get::<_, Option<i64>>(3)?))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let mut kept = Vec::new();
    // At the row limit, treat the history as possibly partial even when it
    // happens to fit. Include array delimiters and separators in the budget.
    let mut truncated = rows.len() == ROWS;
    let mut bytes = 2usize;
    let mut identities = std::collections::BTreeMap::new();
    for (seq, kind, payload, cause) in rows {
        let mut fact: Value = serde_json::from_str(&payload)?;
        if let Some(fields) = fact.as_object_mut() {
            let restates = fields.contains_key(COHORT_FIELD);
            fields.retain(|key, _| !EVIDENCE_OMITTED.contains(&key.as_str()) && !(restates && key == PAIR_FIELD));
            if kind == HILLCLIMB_GRADE_KIND {
                // The native grade carries one scored pair. Preserve measured bounds if a future producer adds them.
                fields.entry("confidence_interval").or_insert(Value::Null);
            }
        }
        // Repeating three 64-byte hashes on each seed displaced the most
        // informative outliers. Keep the full identity once, on a newer row
        // that is guaranteed to be retained if this row fits.
        if kind == "experiment.paired_grade.recorded" {
            compact_public_pair(&mut fact, seq, cause, &mut identities);
        }
        let item = Evidence { seq, kind, fact };
        bytes += serde_json::to_vec(&item)?.len() + usize::from(!kept.is_empty());
        if bytes > EVIDENCE_BYTES {
            truncated = true;
            break;
        }
        kept.push(item);
    }
    kept.reverse();
    Ok((kept, truncated))
}

fn compact_public_pair(
    fact: &mut Value,
    seq: i64,
    cause: Option<i64>,
    identities: &mut std::collections::BTreeMap<String, i64>,
) {
    let pair = &fact["pair"];
    if pair["split"] != "public" || pair["disposition"] != "scored" ||
        !pair["seed"].is_u64() || !pair["baseline"].is_number() || !pair["candidate"].is_number() ||
        !pair["metric"].is_string() || !pair["baseline_hash"].is_string() ||
        !pair["candidate_hash"].is_string() || !fact["profile"].is_string() {
        return;
    }
    let identity = json!([cause, fact["constraint"], fact["profile"], pair["metric"],
                          pair["baseline_hash"], pair["candidate_hash"]]).to_string();
    let reference = *identities.entry(identity).or_insert(seq);
    if reference == seq {
        return;
    }
    if let Some(fields) = fact.as_object_mut() {
        fields.remove("profile");
        fields.insert("identity_seq".into(), json!(reference));
        if let Some(pair) = fields.get_mut("pair").and_then(Value::as_object_mut) {
            pair.remove("baseline_hash");
            pair.remove("candidate_hash");
        }
    }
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
