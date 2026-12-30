//! One Glyph v2 row (`synth.trace-stream-event.v2`, written by `synth_glyph.Writer`) and
//! the lifecycle class the bridge gives it. Glyph's fold keys records by `subject`; the
//! bridge keeps that identity in `ids.subject`.
use serde::Deserialize;
use serde_json::{Map, Value, json};

use super::Kind;

pub(super) const SCHEMA_V2: &str = "synth.trace-stream-event.v2";
/// A namespaced run snapshot kind (`hillclimb:progress`); its body may name the `lifecycle`.
const PROGRESS_SUFFIX: &str = ":progress";
/// The worker of a job reports on it with this (`job_glyph.py`).
const JOB_STATUS: &str = "synth-code:job_status";

#[derive(Debug, Deserialize)]
pub(super) struct Row {
    schema: String,
    run_id: String,
    producer_id: String,
    epoch: String,
    seq: u64,
    kind: String,
    subject: String,
    #[serde(default)]
    body: Map<String, Value>,
}

/// What one row means to the bridge.
#[derive(Debug, PartialEq)]
pub(super) enum Class {
    /// A lifecycle fact, journaled one for one.
    Lifecycle { kind: Kind, ids: Value, values: Value },
    /// A measurement sample, folded into its name's window. `None` is an unavailable value.
    Metric { name: String, value: Option<f64>, unit: Option<String> },
    /// How far a job's own output says it is, as its worker read it.
    Counted { completed: f64, total: f64 },
    /// A run-subject `*:progress` snapshot naming the run's `lifecycle` (lane:advfail).
    Progress { lifecycle: String },
    /// The producer finalized the run subject: the source has ended.
    Ended,
    /// Outside the closed lifecycle (`state`, `policy_version`, namespaced kinds, ...).
    Skipped,
}

/// Why a line is not a Glyph v2 row. Counted on the source, never silently dropped.
#[derive(Debug, PartialEq, Eq)]
pub(super) enum Rejected {
    NotJson,
    SchemaUnsupported,
}

impl Row {
    pub(super) fn parse(line: &[u8]) -> Result<Self, Rejected> {
        let row: Self = serde_json::from_slice(line).map_err(|_| Rejected::NotJson)?;
        if row.schema != SCHEMA_V2 {
            return Err(Rejected::SchemaUnsupported);
        }
        Ok(row)
    }

    fn ids(&self, extra: &[(&str, &str)]) -> Value {
        let mut ids = json!({
            "subject": self.subject, "producer": self.producer_id, "epoch": self.epoch, "seq": self.seq,
        });
        for (key, field) in extra {
            if let Some(value) = self.body.get(*field) {
                ids[*key] = value.clone();
            }
        }
        ids
    }

    fn field(&self, name: &str) -> Value {
        self.body.get(name).cloned().unwrap_or(Value::Null)
    }

    /// The command worker emits a single terminal snapshot, including on timeout.
    /// Only read numeric exit evidence from that run, never from a child subject.
    pub(super) fn command_exit(&self) -> Option<(i32, u32)> {
        if self.kind != "command:progress" || self.subject != self.run_id
            || self.body.get("closed_by")?.as_str()? != "worker"
        {
            return None;
        }
        let status = i32::try_from(self.body.get("exit_status")?.as_i64()?).ok()?;
        let duration_ms = u32::try_from(self.body.get("duration_ms")?.as_u64()?).ok()?;
        match (self.body.get("lifecycle")?.as_str()?, status) {
            ("completed", 0) | ("failed", _) => Some((status, duration_ms)),
            _ => None,
        }
    }

    pub(super) fn classify(&self) -> Class {
        let lifecycle = |kind, ids, values| Class::Lifecycle { kind, ids, values };
        match self.kind.as_str() {
            "request" => lifecycle(Kind::Request, self.ids(&[]), json!({"operation": self.field("operation")})),
            "attempt" => lifecycle(Kind::AttemptStarted, self.ids(&[("request", "request")]), json!({})),
            "finish" => lifecycle(Kind::AttemptFinished, self.ids(&[]), json!({"termination": self.field("termination")})),
            "judgment" => lifecycle(Kind::Judgment, self.ids(&[("attempt", "attempt")]), judged(&self.field("value"))),
            "measurement" => match self.body.get("name").and_then(Value::as_str) {
                Some(name) if !name.is_empty() => {
                    let value = self.field("value");
                    let unit = value.get("unit").and_then(Value::as_str)
                        .filter(|unit| !unit.is_empty() && unit.len() <= engine_core::limits::GLYPH_UNIT_BYTES_MAX && !unit.chars().any(char::is_control));
                    Class::Metric { name: name.to_owned(), value: measured(&value), unit: unit.map(str::to_owned) }
                }
                _ => Class::Skipped,
            },
            JOB_STATUS => {
                let count = |name| self.body.get("progress")?.get(name)?.as_f64().filter(|count| count.is_finite());
                match (count("completed"), count("total")) {
                    (Some(completed), Some(total)) => Class::Counted { completed, total },
                    _ => Class::Skipped,
                }
            }
            "finalize" if self.subject == self.run_id => Class::Ended,
            kind if kind.ends_with(PROGRESS_SUFFIX) && self.subject == self.run_id => {
                match self.body.get("lifecycle").and_then(Value::as_str) {
                    Some(lifecycle) if !lifecycle.is_empty() => Class::Progress { lifecycle: lifecycle.to_owned() },
                    _ => Class::Skipped,
                }
            }
            _ => Class::Skipped,
        }
    }
}

/// A Glyph value `{kind:"measured", value, unit}`; anything else is unavailable.
pub(super) fn measured(value: &Value) -> Option<f64> {
    (value.get("kind").and_then(Value::as_str) == Some("measured"))
        .then(|| value.get("value").and_then(Value::as_f64))
        .flatten()
        .filter(|v| v.is_finite())
}

fn judged(value: &Value) -> Value {
    match measured(value) {
        Some(measured) => json!({"value": measured, "unit": value.get("unit").cloned().unwrap_or(Value::Null)}),
        None => json!({"unavailable": value.get("reason").cloned().unwrap_or(Value::Null)}),
    }
}
