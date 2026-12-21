//! A side agent's journal digest since its checkpoint (SIDE_AGENTS_SPEC.md §3.1, SYN-6426).
//!
//! The digest is typed run facts for one agent: other roles' turns and outcomes, tool
//! calls, job facts and failures, and recent source facts since the agent's checkpoint
//! (its last settled turn), plus current state: pending approvals, spend, monitors and
//! their recent fires, and the agent's previous notes. Its content hash is stable: positions
//! (`since_seq`, `through_seq`) and the agent's own notes are outside it, so a quiet journal
//! hashes the same at every heartbeat.
//!
//! Which agents get a digest and which may skip is profile data: the context recipe
//! item [`DIGEST_ITEM`] and the wake policy's `skip_when_unchanged` ([`gate`]).

pub(crate) mod build;
pub(crate) mod gate;
pub(crate) mod owner_controls;
pub(crate) mod spend;
#[cfg(test)]
mod tests;

use std::collections::BTreeMap;

use anyhow::Result;
use serde::{Deserialize, Serialize};
use sha2::{Digest as _, Sha256};

pub(crate) use build::build;
pub(crate) use gate::{Gate, gate, recorded_context};

/// The context-recipe item that asks for a digest. A mechanism key, not an agent.
pub(crate) const DIGEST_ITEM: &str = "journal_digest_since_last_review";

/// Rows per digest list; the same bound `read_journal` applies to one page.
pub(crate) const DIGEST_ROWS_MAX: usize = engine_core::limits::READ_JOURNAL_ROWS_MAX;

/// The core role: the run's working agent, whose input is the goal. A mechanism role.
pub(crate) const CORE_ROLE: &str = "core";
/// Goal text bytes in a digest (limits.toml `rust_side_digest_goal_bytes_max`).
pub(crate) const GOAL_BYTES_MAX: usize = engine_core::limits::SIDE_DIGEST_GOAL_BYTES_MAX;
/// Final text bytes per turn row (limits.toml `rust_side_digest_turn_text_bytes_max`).
pub(crate) const TURN_TEXT_BYTES_MAX: usize = engine_core::limits::SIDE_DIGEST_TURN_TEXT_BYTES_MAX;
/// Maximum recent `source.fact` summaries carried in one digest window (SYN-6640).
pub(crate) const SOURCE_FACTS_MAX: usize = 16;
/// Maximum distinct unmeasured field counts kept per `source.fact` summary (SYN-6640).
pub(crate) const SOURCE_FACT_FIELDS_MAX: usize = 8;

/// Text cut to a byte bound on a char boundary; `truncated` says the source was longer.
#[derive(Clone, Debug, Serialize, PartialEq, Eq)]
pub(crate) struct Bounded {
    pub(crate) text: String,
    pub(crate) truncated: bool,
}

impl Bounded {
    pub(crate) fn new(text: &str, max: usize) -> Self {
        if text.len() <= max {
            return Self { text: text.to_owned(), truncated: false };
        }
        let mut end = max;
        while !text.is_char_boundary(end) {
            end -= 1;
        }
        Self { text: text[..end].to_owned(), truncated: true }
    }
}

/// The run's goal: the first owner input to the core role (SIDE_AGENTS_SPEC.md §3.1,
/// "the goal or first user message"). State, so it is hashed and survives [`Content::quiet`].
#[derive(Clone, Debug, Serialize, PartialEq, Eq)]
#[serde(tag = "status", rename_all = "snake_case")]
pub(crate) enum Goal {
    /// No owner input has reached the core role yet.
    NotGiven,
    Given(Bounded),
}

/// A turn's final message, as recorded when it settled.
#[derive(Clone, Debug, Serialize, PartialEq, Eq)]
#[serde(tag = "status", rename_all = "snake_case")]
pub(crate) enum TurnText {
    /// Not settled, or settled with no final message.
    NoFinal,
    Final(Bounded),
}

/// Another role's turn that started or settled in the window.
#[derive(Clone, Debug, Serialize, PartialEq, Eq)]
pub(crate) struct TurnRow {
    pub(crate) id: String,
    pub(crate) role: String,
    /// The job phase at build time (`running`, `complete`, `failed`, ...).
    pub(crate) phase: String,
    pub(crate) final_text: TurnText,
}

/// How a finished tool call ended, from its journaled `outcome` and `exit_code`.
#[derive(Clone, Copy, Debug, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum ToolOutcome {
    Completed,
    Failed,
    Declined,
    Superseded,
    Cancelled,
    /// Inferred at settlement: the provider never reported the finish.
    Incomplete,
}

/// The tool call's result: named absence for rows that report no outcome.
#[derive(Clone, Copy, Debug, Serialize, PartialEq, Eq)]
#[serde(tag = "status", rename_all = "snake_case")]
pub(crate) enum ToolResult {
    NotReported,
    Reported { outcome: ToolOutcome, exit_code: Option<i32> },
}

/// A finished tool call of another role's turn. `tool` is the canonical name from
/// `turn_step_calls` for a Temper stepped call, else the fact's `name`/`tool`/`kind`.
/// `arguments_digest` is sha256 of the call's canonical input: `{name,arguments}` from
/// `turn_step_calls` for a Temper stepped call, else the fact's `{kind,target,actions}`.
/// Repeats of one call show the same digest.
#[derive(Clone, Debug, Serialize, PartialEq, Eq)]
pub(crate) struct ToolRow {
    pub(crate) seq: i64,
    pub(crate) role: String,
    pub(crate) tool: Option<String>,
    pub(crate) arguments_digest: Option<String>,
    pub(crate) result: ToolResult,
}

/// A `job.finished` / `job.failed` fact in the window.
#[derive(Clone, Debug, Serialize)]
pub(crate) struct JobRow {
    pub(crate) seq: i64,
    pub(crate) kind: String,
    pub(crate) payload: Box<serde_json::value::RawValue>,
}

/// A failed job, turn, settled tool call, effect, or monitor probe in the window.
#[derive(Clone, Debug, Serialize, PartialEq, Eq)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub(crate) enum Failure {
    /// A failed job, named first by its workflow node so the Manager can say it in words;
    /// `seq` is for tools that take one, never for the answer.
    /// The digest serializes with sorted keys, so `about` (the plain sentence) reads first.
    Job {
        about: String,
        name: String,
        #[serde(skip_serializing_if = "Option::is_none")]
        attempt: Option<u64>,
        #[serde(skip_serializing_if = "Option::is_none")]
        exit_code: Option<i64>,
        #[serde(skip_serializing_if = "Option::is_none")]
        state: Option<String>,
        seq: i64,
    },
    CommandExit { seq: i64, source: String, code: i64 },
    Denied {
        seq: i64,
        #[serde(skip_serializing_if = "Option::is_none")]
        advisor_message_seq: Option<i64>,
        recent_command_denials: i64,
    },
    Turn { id: String, role: String },
    /// A refused effect. When it settled a tool call, `seq` names the settlement and
    /// `repeat` counts consecutive settled calls with the same tool and class.
    /// Standalone effect facts have a repeat of one and keep their own journal sequence.
    Effect {
        seq: i64,
        #[serde(skip_serializing_if = "Option::is_none")]
        effect: Option<String>,
        #[serde(skip_serializing_if = "Option::is_none")]
        tool: Option<String>,
        #[serde(skip_serializing_if = "Option::is_none")]
        error_class: Option<String>,
        #[serde(skip_serializing_if = "Option::is_none")]
        stage: Option<String>,
        #[serde(skip_serializing_if = "Option::is_none")]
        cause: Option<String>,
        repeat: u64,
    },
    /// A typed refusal from a tool call that settled without proposing an effect.
    Tool {
        seq: i64,
        #[serde(skip_serializing_if = "Option::is_none")]
        tool: Option<String>,
        #[serde(skip_serializing_if = "Option::is_none")]
        error_class: Option<String>,
        #[serde(skip_serializing_if = "Option::is_none")]
        stage: Option<String>,
        #[serde(skip_serializing_if = "Option::is_none")]
        cause: Option<String>,
        repeat: u64,
    },
    /// Failed probes of one monitor with one code in the window (`monitor.probe.refused`,
    /// `monitor.probe.quarantined`), collapsed to one row (SYN-6707). `seq` is the latest;
    /// `repeat` counts them; `stderr` is the latest bounded stderr line (or cause). Listed at
    /// [`PROBE_REPEAT_MIN`] repeats, or at once when the monitor was quarantined.
    Probe {
        seq: i64,
        monitor: String,
        #[serde(skip_serializing_if = "Option::is_none")]
        code: Option<String>,
        #[serde(skip_serializing_if = "Option::is_none")]
        exit_code: Option<i64>,
        #[serde(skip_serializing_if = "Option::is_none")]
        stderr: Option<String>,
        quarantined: bool,
        repeat: u64,
    },
}

/// Failed probes of one monitor with one code needed before the digest lists them.
pub(crate) const PROBE_REPEAT_MIN: u64 = 3;

/// An approval still pending at build time (state, not window). Untagged: the two
/// sources carry disjoint fields, and the provider row keeps its original wire shape.
#[derive(Clone, Debug, Serialize, PartialEq, Eq)]
#[serde(untagged)]
pub(crate) enum PendingApproval {
    /// A provider adapter approval request (`provider_approvals`).
    Provider { turn: String, request: i64 },
    /// A Temper stepped call whose effect waits for approval (`tool.approval_pending`).
    /// `requested_seq` is that fact's seq: the card's name in citations, and the `seq` an
    /// `approval.pending>N` wake's trigger carries for it. Absent only for a row written
    /// without the fact.
    Stepped {
        turn: String,
        call_id: String,
        tool: String,
        #[serde(skip_serializing_if = "Option::is_none")]
        requested_seq: Option<i64>, // lane:mgrnotice
    },
}

/// Run spend from journaled step receipt usage. State, not change: it moves with every
/// model step (the reviewing agent's own included), so it sits outside the hash; only
/// [`BudgetState`] is hashed.
#[derive(Clone, Copy, Debug, Serialize, PartialEq, Eq)]
#[serde(tag = "status", rename_all = "snake_case")]
pub(crate) enum Spend {
    /// No step receipt in the run reports usage.
    NotJournaled,
    Reported {
        steps: u64,
        input_tokens: u64,
        output_tokens: u64,
        total_tokens: u64,
        budget: Budget,
    },
}

/// The profile's budget, as reported against spend.
#[derive(Clone, Copy, Debug, Serialize, PartialEq, Eq)]
#[serde(tag = "status", rename_all = "snake_case")]
pub(crate) enum Budget {
    /// The agent's profile entry sets no budget.
    Unset,
    Tokens { total_tokens: u64, threshold_percent: u8, used_percent: u64 },
}

/// Where spend stands against the profile's threshold (hashed once per milestone).
#[derive(Clone, Copy, Debug, Serialize, PartialEq, Eq)]
#[serde(tag = "status", rename_all = "snake_case")]
pub(crate) enum BudgetState {
    Unset,
    Under,
    Crossed { threshold_percent: u8 },
}

/// A live monitor (any owner) and its fire count.
#[derive(Clone, Debug, Serialize, PartialEq, Eq)]
pub(crate) struct MonitorRow {
    pub(crate) id: String,
    pub(crate) owner: String,
    pub(crate) fire_count: u64,
}

/// A monitor fire in the window (`wake.fired` with a `monitor:` key).
#[derive(Clone, Debug, Serialize, PartialEq, Eq)]
pub(crate) struct MonitorFire {
    pub(crate) seq: i64,
    pub(crate) role: String,
    pub(crate) key: String,
}

/// Bounded summary of a `source.fact` journal entry in the window (SYN-6640).
///
/// Explicit JSON `null` values and keys omitted relative to peer object rows are counted as
/// unmeasured — never coerced to `0.0`.
#[derive(Clone, Debug, Serialize, PartialEq, Eq)]
pub(crate) struct SourceFactRow {
    pub(crate) seq: i64,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) source: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) dialect: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) kind: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) phase: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) status: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) row_count: Option<u64>,
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    pub(crate) unmeasured_fields: BTreeMap<String, u64>,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub(crate) fields_truncated: bool,
}

/// The agent's previous review notes.
#[derive(Clone, Debug, Serialize, PartialEq, Eq)]
#[serde(tag = "status", rename_all = "snake_case")]
pub(crate) enum Notes {
    /// No earlier reviewed turn of this agent has a final message.
    None,
    Previous { turn: String, text: String },
}

/// What changed since the checkpoint, and the state now. Hashed (see [`Digest::hash`]).
#[derive(Clone, Debug, Serialize)]
pub(crate) struct ResearchProgress {
    pub(crate) last_measurement_seq: i64,
    pub(crate) new_measurements: i64,
    pub(crate) core_commands: i64,
    pub(crate) inspect_stall: bool,
}

#[derive(Clone, Debug, Serialize)]
pub(crate) struct Content {
    pub(crate) goal: Goal,
    pub(crate) recent_owner_requests: Vec<(i64, Bounded)>,
    pub(crate) turns: Vec<TurnRow>,
    pub(crate) tool_calls: Vec<ToolRow>,
    pub(crate) jobs: Vec<JobRow>,
    pub(crate) failures: Vec<Failure>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) research_progress: Option<ResearchProgress>,
    pub(crate) pending_approvals: Vec<PendingApproval>,
    pub(crate) budget: BudgetState,
    pub(crate) monitors: Vec<MonitorRow>,
    pub(crate) monitor_fires: Vec<MonitorFire>,
    /// The owner's own pause, resume and remove of monitors in the window: decisions, not faults.
    #[serde(skip_serializing_if = "Vec::is_empty")]
    pub(crate) owner_controls: Vec<owner_controls::OwnerControl>,
    pub(crate) source_facts: Vec<SourceFactRow>,
    /// Any list hit its digest row bound; page the rest with `read_journal`.
    pub(crate) truncated: bool,
}

impl Content {
    /// Nothing happened in the window: the state lists alone remain.
    pub(crate) fn quiet(&self) -> Self {
        Self {
            turns: Vec::new(),
            tool_calls: Vec::new(),
            jobs: Vec::new(),
            failures: Vec::new(),
            research_progress: None,
            monitor_fires: Vec::new(),
            owner_controls: Vec::new(),
            source_facts: Vec::new(),
            truncated: false,
            ..self.clone()
        }
    }

    /// The window holds nothing but the owner's own monitor controls.
    pub(crate) fn only_owner_controls(&self) -> bool {
        !self.owner_controls.is_empty()
            && self.turns.is_empty()
            && self.tool_calls.is_empty()
            && self.jobs.is_empty()
            && self.failures.is_empty()
            && self.research_progress.as_ref().is_none_or(|progress| {
                progress.new_measurements == 0 && progress.core_commands == 0 && !progress.inspect_stall
            })
            && self.monitor_fires.is_empty()
            && self.source_facts.is_empty()
            && !self.truncated
    }

    /// The quiet state without the monitor list, which an owner control changes.
    pub(crate) fn state_without_monitors(&self) -> Self {
        Self { monitors: Vec::new(), ..self.quiet() }
    }
}

/// One side agent's digest.
#[derive(Clone, Debug, Serialize)]
pub(crate) struct Digest {
    pub(crate) role: String,
    /// The checkpoint: facts after this seq are in the window. `0` before any review.
    pub(crate) since_seq: i64,
    /// The latest seq the digest read.
    pub(crate) through_seq: i64,
    pub(crate) content: Content,
    pub(crate) spend: Spend,
    pub(crate) notes: Notes,
}

impl Digest {
    /// The stable content hash: sha256 of the canonical (sorted-key) content.
    pub(crate) fn hash(&self) -> Result<String> {
        content_hash(&self.content)
    }

    /// The text appended to the side turn's context.
    pub(crate) fn context_section(&self) -> Result<String> {
        Ok(format!(
            "Journal digest since your checkpoint (seq {} to {}):\n{}",
            self.since_seq,
            self.through_seq,
            crate::provider_receipt::canonical(self)?.get()
        ))
    }
}

/// sha256 hex of canonical content.
pub(crate) fn content_hash(content: &Content) -> Result<String> {
    let bytes = crate::provider_receipt::canonical(content)?;
    Ok(format!("{:x}", Sha256::digest(bytes.get().as_bytes())))
}
