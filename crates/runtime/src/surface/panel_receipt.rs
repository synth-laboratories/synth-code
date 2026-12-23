//! What Core reads after it saved or removed one of its panels. The runtime does not know what a
//! person has on screen, so the receipt says how to open the panel and nothing about who sees it.
use serde::Serialize;

/// The terminal command of a panel, as `terminal_blocks.py` reads it: `/blocks ID`.
const OPEN_COMMAND: &str = "/blocks";

#[derive(Clone, Copy)]
pub(super) enum PanelChange<'a> {
    Save { title: &'a str },
    Remove,
}

#[derive(Serialize)]
#[serde(tag = "stage", rename_all = "snake_case")]
enum Stage<'a> {
    Saved { title: &'a str, terminal_command: String },
    Removed,
    /// Nothing changed yet: the owner confirms each change of a view.
    SaveNeedsConfirmation { title: &'a str },
    RemovalNeedsConfirmation,
}

#[derive(Serialize)]
pub(super) struct PanelReceipt<'a> {
    revision: i64,
    pending: bool,
    id: &'a str,
    surface_id: String,
    #[serde(flatten)]
    stage: Stage<'a>,
}

impl<'a> PanelReceipt<'a> {
    pub(super) fn new(revision: i64, id: &'a str, change: PanelChange<'a>, needs_confirmation: bool) -> Self {
        let stage = match (change, needs_confirmation) {
            (PanelChange::Save { title }, false) => Stage::Saved { title, terminal_command: format!("{OPEN_COMMAND} {id}") },
            (PanelChange::Save { title }, true) => Stage::SaveNeedsConfirmation { title },
            (PanelChange::Remove, false) => Stage::Removed,
            (PanelChange::Remove, true) => Stage::RemovalNeedsConfirmation,
        };
        Self { revision, pending: needs_confirmation, id, surface_id: format!("swift-{id}"), stage }
    }
}

#[cfg(test)]
mod tests {
    use crate::journal::append_test_fact;
    use crate::surface::agent_ui::{Policy, Terminals};
    use crate::tool_registry::{StepContext, ToolCall, ToolRegistry};
    use crate::turn_steps::StepKey;
    use anyhow::{Context, Result};
    use serde_json::{Value, json};

    const RUN: &str = "panel-receipt";
    const TURN: &str = "t1";

    /// The receipt of one `swift_panel` call on a new journal, whose owner's terminal has `policy`.
    fn receipt(policy: Policy, panel: &Value) -> Result<Value> {
        let dir = std::env::temp_dir().join(format!("panel-receipt-{policy:?}-{}-{}", panel.is_null(), std::process::id()));
        std::fs::create_dir_all(&dir)?;
        let mut db = crate::journal::open(&dir)?;
        let tx = db.transaction()?;
        tx.execute("INSERT INTO runs VALUES(?)", [RUN])?;
        tx.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
        let cause = append_test_fact(&tx, RUN, "run.started", 0, json!({}))?;
        let terminals = Terminals::default();
        let registry = ToolRegistry::with_terminals(terminals.clone());
        let _owner = terminals.attach(RUN, policy)?;
        registry.step_definitions(&tx, &StepKey { run: RUN, turn: TURN, step: 0 }, "core")?;
        let arguments = json!({"request": {"action": "swift_panel", "expected_revision": 0, "id": "runs", "panel": panel}}).to_string();
        let step = StepContext { run: RUN, identity: TURN, step: 0, turn: TURN, actor: "core", cause };
        let call = ToolCall { call_id: "c1", name: "ui", arguments: &arguments };
        let settled = registry.dispatch(&tx, &step, &call)?.settled_output().context("settled")?;
        let mut answer: Value = serde_json::from_str(&settled)?;
        let mut output = answer["output"].take();
        assert!(output["revision"].take().is_i64(), "{settled}");
        drop(tx);
        drop(db);
        std::fs::remove_dir_all(&dir)?;
        Ok(output)
    }

    #[test]
    fn a_panel_receipt_says_what_was_saved_and_how_to_open_it() -> Result<()> {
        let panel = json!({"title": "Build times", "subtitle": "", "style": "table", "unit": "", "rows": [{"label": "a", "value": 1}]});
        let known = |pending: bool, stage: &str| json!({
            "revision": null, "pending": pending, "id": "runs", "surface_id": "swift-runs", "stage": stage,
        });
        let mut saved = known(false, "saved");
        saved["title"] = json!("Build times");
        saved["terminal_command"] = json!("/blocks runs");
        assert_eq!(receipt(Policy::On, &panel)?, saved);
        assert_eq!(receipt(Policy::On, &Value::Null)?, known(false, "removed"));
        let mut asked = known(true, "save_needs_confirmation");
        asked["title"] = json!("Build times");
        assert_eq!(receipt(Policy::Ask, &panel)?, asked);
        assert_eq!(receipt(Policy::Ask, &Value::Null)?, known(true, "removal_needs_confirmation"));
        Ok(())
    }
}
