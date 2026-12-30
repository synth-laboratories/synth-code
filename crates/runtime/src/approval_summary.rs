//! The typed, plain-language summary a research approval card shows first (SYN-6441).
//!
//! The runtime builds it from the validated arguments and the files they pin, never from
//! model text, and writes it into the digest-bound proposal body: what the owner reads in
//! the summary is part of what the digest approves.

use anyhow::Result;
use serde::{Deserialize, Serialize};
use serde_json::Value;

/// Where an approved workspace evaluation runs: the OS sandbox with no network or writes
/// outside its snapshot (`python/synth_code/workspace_evaluator.py`).
#[derive(Debug, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Sandbox {
    Offline,
}

/// What an approved action may charge.
#[derive(Debug, Serialize, PartialEq, Eq)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub(crate) enum Spend {
    /// Runs locally; no provider or backend is billed.
    None,
}

/// The training seeds an evaluation runs on; `Unreadable` names a task file without a
/// `seeds.train` array (the evaluator still accepts it, so the card says so instead).
#[derive(Debug, Serialize, PartialEq, Eq)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub(crate) enum Seeds {
    Count { train: usize },
    Unreadable,
}

/// Who pays for a hosted Index call, as the server that will make it answered
/// (`python/synth_code/mcp_host/index_payer.py`). `Unknown` is shown as such, never guessed.
#[derive(Debug, Serialize, Deserialize, PartialEq, Eq)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub(crate) enum Payer {
    Named { organization: String, org_id: String, person: Option<String> },
    Unknown { cause: String },
}

#[derive(Debug, Serialize, PartialEq, Eq)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub(crate) enum ApprovalSummary {
    Evaluate {
        policy: &'static str,
        evaluator: &'static str,
        task: &'static str,
        split: &'static str,
        seeds: Seeds,
        sandbox: Sandbox,
        spend: Spend,
    },
    /// An MCP write card: "<server> · <tool> · <arguments preview>" (lane:mcpbridge).
    McpCall {
        server: String,
        tool: String,
        arguments: String,
        /// Present on each call that may charge the person.
        #[serde(skip_serializing_if = "Option::is_none")]
        payer: Option<Payer>,
    },
    PluginRead {
        package: String,
        tool: String,
        read_scope: Vec<String>,
        arguments: String,
    },
    /// A bundled pack enablement card: "Enable <pack> pack".
    EnablePack {
        pack: String,
    },
}

pub(crate) const POLICY: &str = "policy.py";
pub(crate) const EVALUATOR: &str = "evaluate.py";
pub(crate) const TASK: &str = "task.json";
const TRAINING_SPLIT: &str = "train";

/// Count `seeds.train` in TASK_JSON, the bytes whose digest the arguments pin.
pub(crate) fn train_seeds(task_json: &str) -> Seeds {
    serde_json::from_str::<Value>(task_json)
        .ok()
        .and_then(|task| task.pointer("/seeds/train").and_then(Value::as_array).map(Vec::len))
        .map_or(Seeds::Unreadable, |train| Seeds::Count { train })
}

pub(crate) fn evaluate(task_json: &str) -> ApprovalSummary {
    ApprovalSummary::Evaluate {
        policy: POLICY,
        evaluator: EVALUATOR,
        task: TASK,
        split: TRAINING_SPLIT,
        seeds: train_seeds(task_json),
        sandbox: Sandbox::Offline,
        spend: Spend::None,
    }
}

pub(crate) fn to_value(summary: &ApprovalSummary) -> Result<Value> {
    Ok(serde_json::to_value(summary)?)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn evaluate_summary_counts_training_seeds_and_names_missing_ones() -> Result<()> {
        let summary = to_value(&evaluate(r#"{"seeds":{"train":[1,2,3],"heldout":[9]}}"#))?;
        assert_eq!(
            summary,
            json!({"kind":"evaluate","policy":"policy.py","evaluator":"evaluate.py","task":"task.json",
                   "split":"train","seeds":{"kind":"count","train":3},"sandbox":"offline",
                   "spend":{"kind":"none"}})
        );
        assert_eq!(train_seeds(r#"{"seeds":{}}"#), Seeds::Unreadable);
        assert_eq!(train_seeds("not json"), Seeds::Unreadable);
        Ok(())
    }
}
