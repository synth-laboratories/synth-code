//! Whether a source's shown value is current: one rule, sent to the terminal, the Mac app and MCP.

use super::{FactEnvelope, PluginData, live::Health, measurement};
use anyhow::Result;
use engine_core::view_state::SourceId;
use rusqlite::{Connection, OptionalExtension, params};
use serde::{Deserialize, Serialize, de::IgnoredAny};
use std::collections::BTreeMap;

#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Standing {
    /// The producer is connected and the value is inside its validity.
    Live,
    /// A result that will not change, whether or not its producer is still there.
    Finished,
    /// The last value, from a producer that is not connected now.
    Stale,
    /// No value was ever produced, or its record cannot be read.
    Unavailable,
}

/// The state every reader shows, and when the value was recorded.
#[derive(Clone, Debug, Eq, PartialEq, Serialize)]
pub(crate) struct Shown {
    pub(super) standing: Standing,
    /// Null when the journal holds no value, or no time for it.
    recorded_at: Option<String>,
}

impl Shown {
    /// Whether a reader that was told `before` must be told again. A live or finished value
    /// shows no recorded time, so a newer one changes nothing for it.
    pub(super) fn changed_from(&self, before: &Self) -> bool {
        self.standing != before.standing || (self.standing == Standing::Stale && self != before)
    }
}

/// What the journal holds as a source's last value.
#[derive(Clone, Debug, Default, Eq, PartialEq)]
pub(super) enum Record {
    #[default]
    Absent,
    Unreadable,
    Kept {
        at: Option<String>,
        finished: bool,
        valid_until_ms: Option<i64>,
    },
}

impl Record {
    /// The `state` fact is the value. A source without one shows its newest fact.
    pub(super) fn read(db: &Connection, run: &str, source: &SourceId) -> Result<Self> {
        let head: Option<(String, String, Option<String>)> = db
            .prepare_cached(
                "SELECT f.kind,e.payload,t.at FROM surface_fact_heads f
                 JOIN events e ON e.run=f.run AND e.seq=f.seq
                 LEFT JOIN event_time t ON t.run=e.run AND t.seq=e.seq
                 WHERE f.run=?1 AND f.source=?2 ORDER BY f.kind='state' DESC,e.seq DESC LIMIT 1",
            )?
            .query_row(params![run, source.as_str()], |row| {
                Ok((row.get(0)?, row.get(1)?, row.get(2)?))
            })
            .optional()?;
        let Some((kind, payload, at)) = head else {
            return Ok(Self::Absent);
        };
        let Ok(fact) = serde_json::from_str::<FactEnvelope>(&payload) else {
            return Ok(Self::Unreadable);
        };
        let state = kind == "state";
        Ok(Self::Kept {
            at,
            finished: state && finished(&fact.plugin, &fact.payload),
            valid_until_ms: state.then(|| measurement::valid_until(run, &fact.payload)).flatten(),
        })
    }

    /// `framed` says the producer has sent a frame, a value the journal does not hold.
    pub(super) fn shown(&self, feed: Health, framed: bool, now_ms: i64) -> Shown {
        let (standing, recorded_at) = match self {
            Self::Unreadable => (Standing::Unavailable, None),
            Self::Kept { at, finished: true, .. } => (Standing::Finished, at.clone()),
            Self::Kept { at, valid_until_ms, .. } => {
                let valid = valid_until_ms.is_none_or(|until| now_ms < until);
                let standing = if feed == Health::Connected && valid { Standing::Live } else { Standing::Stale };
                (standing, at.clone())
            }
            Self::Absent if !framed || feed == Health::Unavailable => (Standing::Unavailable, None),
            Self::Absent if feed == Health::Connected => (Standing::Live, None),
            Self::Absent => (Standing::Stale, None),
        };
        Shown { standing, recorded_at }
    }
}

const JOB_ENDED: [&str; 9] = [
    "completed", "succeeded", "failed", "interrupted", "stopped", "cancelled", "in_doubt",
    "timed_out", "launch_failed",
];
const HARBOR_ENDED: [&str; 7] =
    ["completed", "succeeded", "failed", "interrupted", "stopped", "cancelled", "in_doubt"];

type Section = BTreeMap<String, IgnoredAny>;

#[derive(Deserialize)]
struct Lifecycle {
    lifecycle: String,
}

#[derive(Deserialize)]
struct HeldOut {
    #[serde(rename = "held_out")]
    _held_out: Section,
}

#[derive(Deserialize)]
struct Phase {
    phase: String,
}

/// A field that is missing or has another shape does not end a source.
fn field<'a, T: Deserialize<'a>>(state: &'a PluginData, name: &str) -> Option<T> {
    state.decode_field(name)?.ok()
}

/// Whether a state fact is a final result: its source stopped changing by design.
fn finished(plugin: &str, state: &PluginData) -> bool {
    let named = |name| field::<String>(state, name).is_some_and(|text| !text.is_empty());
    let status = field::<String>(state, "status").unwrap_or_default();
    match plugin {
        "harbor" => named("job") && HARBOR_ENDED.contains(&status.as_str()),
        "jobs" => JOB_ENDED.contains(&status.as_str()),
        "glyph" => {
            named("run")
                && ((status == "completed" && field::<Section>(state, "local_review").is_some())
                    || campaign_ended(state)
                    || field::<Phase>(state, "eval")
                        .is_some_and(|board| matches!(board.phase.as_str(), "settled" | "incomplete")))
        }
        _ => false,
    }
}

/// A completed campaign is final once its held-out result is in.
fn campaign_ended(state: &PluginData) -> bool {
    match field::<Lifecycle>(state, "hillclimb").as_ref().map(|board| board.lifecycle.as_str()) {
        Some("failed" | "cancelled" | "in_doubt") => true,
        Some("completed") => field::<HeldOut>(state, "hillclimb").is_some(),
        _ => false,
    }
}

#[cfg(test)]
#[path = "source_standing_tests.rs"]
mod tests;
