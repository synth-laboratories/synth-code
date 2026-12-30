//! Auto-approve: a reviewer model looks at an action that waits for the person's yes (SUB-1539).
//!
//! Actor: the reviewer that the person named with `/auto-approve`. Operation: say whether one waiting action may run.
//! Resource: that exact action. Authority: in advice mode none, the answer stands on the card. While the person's window
//! for low-risk actions is open, a clear yes to a low-risk action lets that one run, once.
//!
//! It comes after the fixed rules and the standing approvals, and looks at nothing that is the person's alone
//! ([`reviewable`]). It reads the person's own messages, the action as it will run, the text that a replaced file holds now,
//! and the names of files that agents changed since the person wrote. It gets none of the agent's words about the action and
//! no tool result, so a file that says "approve this" does not reach it unless the action itself holds or replaces that
//! text. `python/synth_code/auto_approve_review.py` asks the model.
//!
//! The card is there at once and can be answered while the reviewer looks. A review is a journal fact, bound to the
//! action's digest, and there is one for each action: also one that failed is not repeated, and the action waits. What the
//! review decides is worked out in the transaction that keeps it, from the setting and the messages of that moment.
use std::path::PathBuf;
use std::sync::Arc;
use std::time::Duration;

use anyhow::{Context, Result};
use engine_core::lifecycle::EffectPhase;
use engine_core::limits::{
    AUTO_APPROVE_ANSWER_SECONDS, AUTO_APPROVE_CHECK_SECONDS, AUTO_APPROVE_DENIALS_AMONG, AUTO_APPROVE_DENIALS_IN_A_ROW,
    AUTO_APPROVE_DENIALS_MAX, AUTO_APPROVE_REQUEST_BYTES_MAX,
};
use rusqlite::{Connection, OptionalExtension, params};
use serde::{Deserialize, Serialize};
use serde_json::value::RawValue;

use crate::approval_grants::holder::{self, Asker};
use crate::approval_grants::standing::{self, Standing};
use crate::files::Action;
use crate::journal::append_explicit;
use crate::python_ask::Unanswered;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use crate::step_loop::StepJournal;

mod changed;
pub(crate) mod later;
pub(crate) mod report;
mod setting;
use changed::Changed;
use setting::{Place, Setting, Window};

pub(crate) const REVIEWED: &str = "auto_approve.reviewed";
pub(crate) const INDEX: &str =
    "CREATE INDEX IF NOT EXISTS auto_approve_reviewed ON events(run,seq) WHERE kind='auto_approve.reviewed';";

const MODULE: &str = "synth_code.auto_approve_review";

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
enum Risk {
    Low,
    Medium,
    High,
    Critical,
}

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
enum Authorization {
    High,
    Medium,
    Low,
    Unknown,
}

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
enum Outcome {
    Allow,
    Deny,
}

/// The reviewer's answer, in the form of OpenAI Codex, or why there is none.
#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(tag = "result", rename_all = "snake_case")]
enum Answer {
    Judged { reviewer: String, risk_level: Risk, user_authorization: Authorization, outcome: Outcome, rationale: String },
    Failed { code: String, cause: String },
}

impl Answer {
    /// Whether the action would run without the person. The reviewer's yes is needed and is not enough: these limits hold
    /// whatever the policy text says.
    const fn runs(&self) -> bool {
        match self {
            Self::Judged { outcome: Outcome::Allow, risk_level, user_authorization, .. } => match risk_level {
                Risk::Low => !matches!(user_authorization, Authorization::Unknown),
                Risk::Medium => matches!(user_authorization, Authorization::High | Authorization::Medium),
                Risk::High | Risk::Critical => false,
            },
            Self::Judged { outcome: Outcome::Deny, .. } | Self::Failed { .. } => false,
        }
    }
}

/// Why an action waits although its review came while the window was open.
#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
enum Hold {
    Denied,
    /// There is no answer.
    Failed,
    /// The reviewer allowed it and called it more than low risk, or found nothing that the person said for it.
    Risk,
    /// The reviewer did not see all that a replaced file loses.
    OldTextLeftOut,
    /// The exact change includes directional controls or otherwise invisible text.
    HiddenText,
    /// The command may write a file that a build or a shell runs.
    BuildFile,
    /// Since the review began it became the person's alone.
    Reserved,
    /// The reviewer had stopped for this turn.
    Stopped,
}

#[derive(Clone, Copy, Debug, Default, Deserialize, Eq, PartialEq, Serialize)]
#[serde(tag = "decision", content = "why", rename_all = "snake_case")]
enum Decision {
    /// The answer decides nothing.
    #[default]
    Advice,
    Runs,
    Waits(Hold),
}

#[derive(Deserialize, Serialize)]
struct Reviewed {
    effect: String,
    digest: String,
    #[serde(flatten)]
    answer: Answer,
    /// Its window for low-risk actions; none for advice.
    #[serde(default)]
    window: Option<Window>,
    #[serde(default)]
    decided: Decision,
    /// The reviewer is not asked again in this turn.
    #[serde(default)]
    stops: bool,
}

/// What a card says about its review.
#[derive(Debug, Serialize)]
pub(crate) struct Advice {
    /// Whether the action would run without the person, if the reviewer decided.
    runs: bool,
    #[serde(flatten)]
    answer: Answer,
    decided: Decision,
}

/// The review of exactly this action.
pub(crate) fn advice(db: &Connection, run: &str, effect: &str, digest: &str) -> Result<Option<Advice>> {
    let payload: Option<String> = db
        .prepare_cached(
            "SELECT payload FROM events WHERE run=?1 AND kind='auto_approve.reviewed'
             AND json_extract(payload,'$.effect')=?2 AND json_extract(payload,'$.digest')=?3 ORDER BY seq DESC LIMIT 1",
        )?
        .query_row(params![run, effect, digest], |row| row.get(0))
        .optional()?;
    payload
        .map(|payload| {
            let Reviewed { answer, decided, .. } = serde_json::from_str(&payload).context("auto_approve_reviewed")?;
            Ok(Advice { runs: answer.runs(), answer, decided })
        })
        .transpose()
}

#[derive(Debug, Serialize)]
struct Message {
    /// The agent it was written to.
    to: Option<String>,
    text: String,
}

/// The action as it will run: every field that decides what it does, and no word about why.
#[derive(Debug, Serialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
enum Exact {
    Command {
        command: Box<RawValue>,
        cwd: String,
        timeout_seconds: u64,
        writes: Vec<String>,
        network: crate::command_run::Network,
    },
    CreateFile { path: String, content: String },
    ReplaceFile { path: String, old: Old, content: String },
}

/// Directional overrides, invisible separators and Unicode tags can change what a person sees
/// on the approval card. Keep the bytes intact for review. Joiners in ordinary words and emoji
/// are not a reason by themselves to hold the action.
fn hidden_text(text: &str) -> bool {
    text.chars().any(|c| matches!(c,
        '\u{0000}'..='\u{0008}' | '\u{000b}'..='\u{001f}' | '\u{007f}'..='\u{009f}' |
        '\u{2028}' | '\u{2029}' | '\u{061c}' | '\u{200b}' | '\u{200e}' | '\u{200f}' | '\u{202a}'..='\u{202e}' |
        '\u{2060}'..='\u{206f}' | '\u{feff}' | '\u{e0001}' | '\u{e0020}'..='\u{e007f}' |
        '\u{e0100}'..='\u{e01ef}'
    ))
}

fn hidden_command(value: &serde_json::Value) -> bool {
    use serde_json::Value;
    match value {
        Value::String(text) => hidden_text(text),
        Value::Array(items) => items.iter().any(hidden_command),
        Value::Object(fields) => fields.iter().any(|(key, item)| hidden_text(key) || hidden_command(item)),
        Value::Null | Value::Bool(_) | Value::Number(_) => false,
    }
}

impl Exact {
    fn needs_visible_review(&self) -> Result<bool> {
        Ok(match self {
            Self::CreateFile { path, content } => hidden_text(path) || hidden_text(content),
            Self::ReplaceFile { path, old, content } => {
                hidden_text(path) || hidden_text(content)
                    || matches!(old, Old::Shown { content } if hidden_text(content))
            }
            Self::Command { command, cwd, writes, .. } => {
                // Inspect decoded strings. The original RawValue can contain JSON escapes.
                let decoded = serde_json::from_str::<serde_json::Value>(command.get())?;
                hidden_text(cwd) || writes.iter().any(|path| hidden_text(path)) || hidden_command(&decoded)
            }
        })
    }
}

/// What a replaced file holds now: the revision that the card pins.
#[derive(Debug, Serialize)]
#[serde(tag = "state", rename_all = "snake_case")]
enum Old {
    Shown { content: String },
    LeftOut { cause: &'static str },
}

/// The fields of a stored command card that the reviewer reads, and by name those that only draw it. A card with any
/// other field is not reviewed: that field may decide what the command does.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct CommandBody {
    #[serde(rename = "tool")]
    _tool: serde::de::IgnoredAny,
    #[serde(rename = "approval")]
    _approval: serde::de::IgnoredAny,
    command: Box<RawValue>,
    cwd: String,
    timeout_seconds: u64,
    writes: Vec<String>,
    network: crate::command_run::Network,
}

#[derive(Debug, Serialize)]
struct ActionShown {
    asked_by: holder::Level,
    #[serde(flatten)]
    exact: Exact,
}

/// All that the reviewer's process gets. The model reads `person`, `action`, `changed` and `waiting`.
#[derive(Debug, Serialize)]
struct Request {
    workspace: PathBuf,
    run: String,
    person: Vec<Message>,
    action: ActionShown,
    changed: Vec<Changed>,
    /// What already waits for the person: another way to the same end is no low risk.
    waiting: Vec<later::Open>,
    /// They hold a request to a lab back, and are shown to nobody.
    this_mac_only: Vec<String>,
    read_projects: Vec<PathBuf>,
}

impl Request {
    /// The old text of a replaced file is the one part that can go, and then the request says so.
    fn fit(mut self) -> Result<Self> {
        let bytes = serde_json::to_vec(&self)?.len();
        if let Exact::ReplaceFile { old, .. } = &mut self.action.exact
            && bytes > AUTO_APPROVE_REQUEST_BYTES_MAX
        {
            *old = Old::LeftOut { cause: "too long for this review" };
        }
        Ok(self)
    }
}

/// One waiting action and what its review goes by. The answer holds only while SETTING and HEARD are still so.
struct Asked {
    run: String,
    effect: String,
    digest: String,
    setting: Setting,
    heard: Heard,
    old_text_left_out: bool,
    hidden_text: bool,
}

struct Waiting {
    asked: Asked,
    request: Request,
}

/// The exact form of a waiting action, or `None` when it is the person's alone. Every kind but a file change and a
/// command is; so is all that a standing approval may not decide, and all that `effect_delivery` reserves. A standing
/// approval decides no command with the network, also where the project's rule allows any site.
fn reviewable(db: &Connection, run: &str, effect: &str) -> Result<Option<ActionShown>> {
    let asker = holder::of(db, run, effect)?;
    let Asker::Agent(asking) = &asker else { return Ok(None) };
    if crate::effect_delivery::persons_alone(db, run, effect)? || standing::of(db, run, effect, &asker)? != Standing::Allowed {
        return Ok(None);
    }
    let asked_by = asking.level();
    let (action, path, content, before): (String, String, String, Option<String>) = db.query_row(
        "SELECT f.action,e.name,e.body,f.before FROM effects e JOIN file_actions f USING(run,id) WHERE e.run=? AND e.id=?",
        [run, effect],
        |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?)),
    )?;
    let exact = match serde_json::from_str(&action).context("invalid_stored_action")? {
        Action::Create => Exact::CreateFile { path, content },
        Action::Replace => {
            let pinned = before.map(|pin| crate::journal::pinned_original(db, run, &path, &action, &pin)).transpose()?.flatten();
            let old = pinned.map_or(Old::LeftOut { cause: "not readable as text" }, |content| Old::Shown { content });
            Exact::ReplaceFile { path, old, content }
        }
        Action::CommandRun => {
            let Ok(CommandBody { command, cwd, timeout_seconds, writes, network, .. }) = serde_json::from_str(&content) else {
                return Ok(None);
            };
            Exact::Command { command, cwd, timeout_seconds, writes, network }
        }
        _ => return Ok(None),
    };
    Ok(Some(ActionShown { asked_by, exact }))
}

#[derive(Deserialize)]
struct Received {
    target: Option<String>,
    #[serde(default)]
    parts: Vec<Part>,
}

#[derive(Deserialize)]
struct Part {
    text: Option<String>,
}

/// How many messages of the person a run holds, and the event of the last one. One that they took back is not there.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
struct Heard {
    count: usize,
    last: i64,
}

/// What the person wrote in RUN, oldest first. A wake, another program and an agent write to it too, and are not here.
fn persons_messages(db: &Connection, run: &str) -> Result<(Heard, Vec<Message>)> {
    let rows = db
        .prepare_cached(&format!(
            "SELECT i.seq,i.payload FROM events i JOIN fact_metadata a ON a.run=i.run AND a.seq=i.seq
             WHERE i.run=?1 AND {} AND NOT EXISTS(SELECT 1 FROM events w WHERE w.run=i.run AND w.kind='input.withdrawn'
               AND json_extract(w.payload,'$.id')=json_extract(i.payload,'$.id')) ORDER BY i.seq",
            crate::security_change::PERSONS
        ))?
        .query_map([run], |row| Ok((row.get::<_, i64>(0)?, row.get::<_, String>(1)?)))?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let heard = Heard { count: rows.len(), last: rows.last().map_or(0, |(seq, _)| *seq) };
    let messages = rows.into_iter().map(|(_, payload)| {
        let Received { target, parts } = serde_json::from_str(&payload).context("input_received")?;
        let text = parts.into_iter().map(|part| part.text.unwrap_or_else(|| "[attachment, not shown]".into()));
        Ok(Message { to: target, text: text.collect::<Vec<_>>().join("\n") })
    });
    Ok((heard, messages.collect::<Result<_>>()?))
}

/// EFFECT with its digest, if it waits, is from after SETTING, has no review and may have one.
fn to_review(db: &Connection, run: &str, effect: &str, setting: &Setting) -> Result<Option<(String, ActionShown)>> {
    let digest: Option<String> = db
        .prepare_cached(
            "SELECT e.digest FROM effects e JOIN effect_delivery d USING(run,id)
             JOIN event_time t ON t.run=e.run AND t.seq=d.origin_seq
             JOIN run_state rs ON rs.run=e.run
             WHERE e.run=?1 AND e.id=?2 AND e.phase=?3 AND rs.phase=?4 AND julianday(t.at)>=julianday(?5)
               AND NOT EXISTS(SELECT 1 FROM endings en WHERE en.run=e.run)
               AND NOT EXISTS(SELECT 1 FROM jobs j WHERE j.run=d.run AND j.id=d.turn AND j.phase NOT IN (?6,?7))",
        )?
        .query_row(
            params![
                run,
                effect,
                EffectPhase::Proposed.as_str(),
                engine_core::lifecycle::Run::Active.phase(),
                setting.since,
                crate::turn_actor::JobPhase::Running.as_str(),
                crate::turn_actor::JobPhase::AwaitingApproval.as_str(),
            ],
            |row| row.get(0),
        )
        .optional()?;
    let Some(digest) = digest else { return Ok(None) };
    let open = setting.window.as_ref().map(|window| window.open(db)).transpose()? == Some(true);
    if advice(db, run, effect, &digest)?.is_some() || open && stopped(db, run, effect, setting)? {
        return Ok(None);
    }
    Ok(reviewable(db, run, effect)?.map(|action| (digest, action)))
}

/// The oldest waiting action from after SETTING that has no review and may have one.
fn next(db: &mut Connection, place: &Place, setting: &Setting) -> Result<Option<Waiting>> {
    let tx = db.transaction()?;
    let waiting = tx
        .prepare_cached(
            "SELECT e.run,e.id FROM effects e JOIN effect_delivery d USING(run,id)
             JOIN event_time t ON t.run=e.run AND t.seq=d.origin_seq
             JOIN run_state rs ON rs.run=e.run
             WHERE e.phase=?1 AND rs.phase=?2 AND julianday(t.at)>=julianday(?3)
               AND NOT EXISTS(SELECT 1 FROM endings en WHERE en.run=e.run)
               AND NOT EXISTS(SELECT 1 FROM jobs j WHERE j.run=d.run AND j.id=d.turn AND j.phase NOT IN (?4,?5))
             ORDER BY t.at,d.origin_seq",
        )?
        .query_map(
            params![
                EffectPhase::Proposed.as_str(),
                engine_core::lifecycle::Run::Active.phase(),
                &setting.since,
                crate::turn_actor::JobPhase::Running.as_str(),
                crate::turn_actor::JobPhase::AwaitingApproval.as_str(),
            ],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )?
        .collect::<rusqlite::Result<Vec<(String, String)>>>()?;
    for (run, effect) in waiting {
        let Some((digest, action)) = to_review(&tx, &run, &effect, setting)? else { continue };
        let (heard, person) = persons_messages(&tx, &run)?;
        let request = Request {
            workspace: place.workspace.clone(),
            person,
            action,
            changed: changed::since(&tx, &run, heard.last)?,
            waiting: later::beside(&tx, &run, &effect)?,
            this_mac_only: crate::turn_context::security_md::this_mac_only(&tx, &run)?,
            read_projects: crate::read_projects::of(&tx, &run)?.into_iter().collect(),
            run: run.clone(),
        }
        .fit()?;
        tx.commit()?;
        let old_text_left_out = matches!(request.action.exact, Exact::ReplaceFile { old: Old::LeftOut { .. }, .. });
        let hidden_text = request.action.exact.needs_visible_review()?;
        let asked = Asked { run, effect, digest, setting: setting.clone(), heard, old_text_left_out, hidden_text };
        return Ok(Some(Waiting { asked, request }));
    }
    Ok(None)
}

/// The reviews in the turn of EFFECT since the person made SETTING, the latest first.
fn earlier(db: &Connection, run: &str, effect: &str, setting: &Setting) -> Result<Vec<Reviewed>> {
    let rows = db
        .prepare_cached(
            "SELECT v.payload FROM events v
             JOIN effect_delivery d ON d.run=v.run AND d.id=json_extract(v.payload,'$.effect')
             WHERE v.run=?1 AND v.kind='auto_approve.reviewed' AND json_extract(v.payload,'$.window.since')=?3
               AND d.turn=(SELECT turn FROM effect_delivery WHERE run=?1 AND id=?2) ORDER BY v.seq DESC",
        )?
        .query_map(params![run, effect, setting.since], |row| row.get::<_, String>(0))?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    rows.iter().map(|payload| serde_json::from_str(payload).context("auto_approve_reviewed")).collect()
}

fn stopped(db: &Connection, run: &str, effect: &str, setting: &Setting) -> Result<bool> {
    Ok(earlier(db, run, effect, setting)?.iter().any(|review| review.stops))
}

const fn denied(answer: &Answer) -> bool {
    matches!(answer, Answer::Judged { outcome: Outcome::Deny, .. })
}

/// Whether ANSWER, after the EARLIER reviews of its turn, is the last one there. The count comes from the journal.
fn stops(answer: &Answer, earlier: &[Reviewed]) -> bool {
    let among = || std::iter::once(answer).chain(earlier.iter().map(|review| &review.answer));
    matches!(answer, Answer::Failed { .. })
        || among().take(AUTO_APPROVE_DENIALS_IN_A_ROW).filter(|answer| denied(answer)).count() == AUTO_APPROVE_DENIALS_IN_A_ROW
        || among().take(AUTO_APPROVE_DENIALS_AMONG).filter(|answer| denied(answer)).count() >= AUTO_APPROVE_DENIALS_MAX
}

/// What ANSWER is good for while the window is open.
fn decide(db: &Connection, asked: &Asked, answer: &Answer, earlier: &[Reviewed]) -> Result<Decision> {
    let Asked { run, effect, .. } = asked;
    let low = matches!(answer, Answer::Judged { risk_level: Risk::Low, .. });
    Ok(match answer {
        Answer::Failed { .. } => Decision::Waits(Hold::Failed),
        _ if denied(answer) => Decision::Waits(Hold::Denied),
        _ if !(low && answer.runs()) => Decision::Waits(Hold::Risk),
        _ if asked.old_text_left_out => Decision::Waits(Hold::OldTextLeftOut),
        _ if asked.hidden_text => Decision::Waits(Hold::HiddenText),
        _ if earlier.iter().any(|review| review.stops) => Decision::Waits(Hold::Stopped),
        // Again: a rule, a mark or a refusal of the person can be newer than the question.
        _ if reviewable(db, run, effect)?.is_none() || limited(db, run, effect)? => Decision::Waits(Hold::Reserved),
        _ if standing::may_write_build_file(db, run, effect)? => Decision::Waits(Hold::BuildFile),
        _ => Decision::Runs,
    })
}

/// Whether a Manager message began the turn: what the person switched on for their own work does not reach into it.
fn limited(db: &Connection, run: &str, effect: &str) -> Result<bool> {
    let turn: Option<String> =
        db.query_row("SELECT turn FROM effect_delivery WHERE run=? AND id=?", [run, effect], |row| row.get(0))?;
    turn.map_or(Ok(true), |turn| crate::wakes::core_manager::limits_reach(db, run, &turn))
}

/// What came of an answer.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
enum Kept {
    /// The action runs now.
    Runs,
    /// It waits, with the answer on its card.
    Waits,
    /// The question is out of date, and nothing was written.
    Dropped,
}

/// Keep the answer, if the action still waits, has no answer yet, and the person changed nothing meanwhile. Approve the
/// action in the same transaction if the answer lets it run.
fn record(db: &mut Connection, place: &Place, asked: &Asked, answer: Answer) -> Result<Kept> {
    let tx = db.transaction()?;
    let Asked { run, effect, digest, setting, heard, .. } = asked;
    let origin: Option<i64> = tx
        .query_row(
            "SELECT d.origin_seq FROM effects e JOIN effect_delivery d USING(run,id)
             JOIN run_state rs ON rs.run=e.run
             WHERE e.run=?1 AND e.id=?2 AND e.digest=?3 AND e.phase=?4 AND rs.phase=?5
               AND NOT EXISTS(SELECT 1 FROM endings en WHERE en.run=e.run)
               AND NOT EXISTS(SELECT 1 FROM jobs j WHERE j.run=d.run AND j.id=d.turn AND j.phase NOT IN (?6,?7))",
            params![
                run,
                effect,
                digest,
                EffectPhase::Proposed.as_str(),
                engine_core::lifecycle::Run::Active.phase(),
                crate::turn_actor::JobPhase::Running.as_str(),
                crate::turn_actor::JobPhase::AwaitingApproval.as_str(),
            ],
            |row| row.get(0),
        )
        .optional()?;
    let Some(origin) = origin else { return Ok(Kept::Dropped) };
    if advice(&tx, run, effect, digest)?.is_some()
        || persons_messages(&tx, run)?.0 != *heard
        || place.setting().as_ref() != Some(setting)
    {
        return Ok(Kept::Dropped);
    }
    let window = match &setting.window {
        Some(window) if window.open(&tx)? => Some(window.clone()),
        _ => None,
    };
    let (decided, stops) = if window.is_some() {
        let earlier = earlier(&tx, run, effect, setting)?;
        (decide(&tx, asked, &answer, &earlier)?, stops(&answer, &earlier))
    } else if asked.hidden_text && answer.runs() {
        // Advice alone must not imply that the engine would run this action.
        (Decision::Waits(Hold::HiddenText), false)
    } else {
        (Decision::Advice, false)
    };
    let fact = Reviewed { effect: effect.clone(), digest: digest.clone(), answer, window, decided, stops };
    let review = append_explicit(&tx, run, REVIEWED, origin, fact, FactMetadata {
        actor: ActorRef::Engine,
        cause: CauseRef::System("auto_approve"),
        subject: SubjectId::Run(run),
        turn: None,
        kind_version: 1,
    })?;
    if decided == Decision::Runs {
        let Asker::Agent(asker) = holder::of(&tx, run, effect)? else { anyhow::bail!("auto_approve_asker_unknown") };
        crate::effect_delivery::approve_reviewed(&tx, run, effect, crate::effect_delivery::ByReviewer { asker: &asker, review })?;
    }
    tx.commit()?;
    Ok(if decided == Decision::Runs { Kept::Runs } else { Kept::Waits })
}

/// Whoever answers a review; tests have their own.
trait Reviewer: Send + Sync + 'static {
    fn review(&self, request: &Request) -> Result<Answer, Unanswered>;
}

struct Model;

impl Reviewer for Model {
    fn review(&self, request: &Request) -> Result<Answer, Unanswered> {
        crate::python_ask::ask(MODULE, request, Duration::from_secs(AUTO_APPROVE_ANSWER_SECONDS))
    }
}

fn answer_of(reviewer: &dyn Reviewer, request: &Request) -> Answer {
    match serde_json::to_vec(request) {
        Ok(text) if text.len() > AUTO_APPROVE_REQUEST_BYTES_MAX => {
            Answer::Failed { code: "review_too_large".into(), cause: "This session or this action is too long for a review".into() }
        }
        Err(error) => Answer::Failed { code: "review_unreadable".into(), cause: error.to_string() },
        Ok(_) => reviewer.review(request).unwrap_or_else(|unanswered| Answer::Failed {
            code: "reviewer_unanswered".into(),
            cause: crate::effect_refusal::bounded_cause(&unanswered.cause),
        }),
    }
}

/// Review one waiting action, and run it if the review lets it. `None` when there was none.
async fn pass<J: StepJournal>(journal: &J, place: &Place, setting: Setting, reviewer: Arc<dyn Reviewer>) -> Result<Option<Kept>> {
    let here = place.clone();
    let Some(Waiting { asked, request }) = journal.transact(move |db| next(db, &here, &setting)).await? else {
        return Ok(None);
    };
    let answer = tokio::task::spawn_blocking(move || answer_of(&*reviewer, &request)).await.context("auto_approve_task")?;
    let (here, run, effect) = (place.clone(), asked.run.clone(), asked.effect.clone());
    let kept = journal.transact(move |db| record(db, &here, &asked, answer)).await?;
    if kept == Kept::Runs {
        // Approved already. If this fails, the card says that it is approved and not applied.
        journal.execute_effect(&run, &effect).await?;
    }
    Ok(Some(kept))
}

/// Look for waiting actions for as long as the runtime lives.
pub(crate) async fn watch(journal: crate::journal_actor::Journal) {
    let reviewer: Arc<dyn Reviewer> = Arc::new(Model);
    loop {
        tokio::time::sleep(Duration::from_secs(AUTO_APPROVE_CHECK_SECONDS)).await;
        let Ok(place) = Place::here() else { continue };
        // Read again for each action, so that switching it off holds for the next one.
        while let Some(setting) = place.setting() {
            let window = setting.clone();
            match journal.transact(move |db| later::go_on(db, &window)).await {
                Ok(wakes) => wakes.into_iter().for_each(crate::step_wake::WakeTurn::wake),
                Err(error) => eprintln!("auto_approve_go_on_failed {error:#}"),
            }
            match pass(&journal, &place, setting, reviewer.clone()).await {
                Ok(Some(_)) => {}
                Ok(None) => break,
                Err(error) => {
                    eprintln!("auto_approve_failed {error:#}");
                    break;
                }
            }
        }
    }
}

#[cfg(test)]
#[path = "auto_approve_tests.rs"]
mod tests;

#[cfg(test)]
#[test]
fn approval_holds_display_controls_but_accepts_normal_lines() {
    for control in ['\r', '\u{8}', '\u{1b}', '\u{85}', '\u{2028}', '\u{2029}'] {
        assert!(hidden_text(&format!("a{control}b")));
    }
    assert!(!hidden_text("ordinary\n\tlines"));
}

#[cfg(test)]
#[test]
fn approval_checks_controls_in_decoded_arguments() -> Result<()> {
    let request = |raw: &str| -> Result<bool> {
        Exact::Command {
            command: RawValue::from_string(raw.to_owned())?,
            cwd: ".".to_owned(),
            timeout_seconds: 10,
            writes: vec![],
            network: crate::command_run::Network::Off,
        }
        .needs_visible_review()
    };
    assert!(request(r#"{"argv":["show","line\rend"]}"#)?);
    assert!(!request(r#"{"argv":["show","line\n\tend"]}"#)?);
    Ok(())
}
