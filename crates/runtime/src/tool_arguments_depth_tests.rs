//! A model writes a tool call's arguments, so their nesting is its choice. However deep, they are
//! refused with a code: the parser stops at its own depth and never at the end of the stack.
use anyhow::{Result, ensure};
use serde_json::json;

use crate::tool_registry::{StepContext, ToolCall, ToolDispatch, ToolRefusalCode, ToolRegistry, ToolSurface};

const RUN: &str = "deep-arguments";
const TURN: &str = "turn-1";
const DEPTH: usize = 200_000;

/// One known argument whose value nests DEPTH arrays, objects, or both, closed or cut off.
fn deep(field: &str) -> [String; 4] {
    let nested = |open: &str, close: &str, count: usize| {
        format!(r#"{{"{field}":{}1{}}}"#, open.repeat(count), close.repeat(count))
    };
    [
        nested("[", "]", DEPTH),
        nested(r#"{"a":"#, "}", DEPTH),
        nested(r#"[{"a":"#, "}]", DEPTH / 2),
        format!(r#"{{"{field}":{}"#, "[".repeat(DEPTH)),
    ]
}

#[test]
fn deeply_nested_tool_arguments_get_a_typed_refusal() -> Result<()> {
    let dir = std::env::temp_dir().join(format!("deep-arguments-{}", std::process::id()));
    std::fs::create_dir_all(&dir)?;
    let mut db = crate::journal::open(&dir)?;
    let tx = db.transaction()?;
    tx.execute("INSERT INTO runs VALUES(?)", [RUN])?;
    tx.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
    let cause = crate::journal::append_test_fact(&tx, RUN, "run.started", 0, json!({}))?;
    tx.execute("INSERT INTO turns VALUES(?,?,'core',?,NULL)", rusqlite::params![RUN, TURN, cause])?;
    let step = StepContext { run: RUN, identity: "deep-arguments/turn-1", step: 0, turn: TURN, actor: "core", cause };
    let registry = ToolRegistry::new(ToolSurface::WorkspaceAndAgent);
    // `definition` and `spec` are decoded into typed trees; the others are plain fields.
    for (tool, field) in [
        (crate::command_run::TOOL, "argv"),
        (crate::command_result::TOOL, "job"),
        (crate::grade_record::TOOL, "job"),
        (crate::script_launch::CREDENTIAL_LIST, "deep"),
        (crate::automations::tool::TOOL_NAME, "definition"),
    ] {
        for arguments in deep(field) {
            let dispatch = registry.dispatch(&tx, &step, &ToolCall { call_id: "call-1", name: tool, arguments: &arguments })?;
            let code = match dispatch {
                ToolDispatch::Refused { code } | ToolDispatch::RefusedWith { code, .. } => code,
                other => anyhow::bail!("{tool} took deep arguments: {other:?}"),
            };
            ensure!(!matches!(code, ToolRefusalCode::UnknownTool), "{tool} was not reached");
        }
    }
    let effects: i64 = tx.query_row("SELECT count(*) FROM effects", [], |row| row.get(0))?;
    ensure!(effects == 0, "a refused call proposed an effect");
    drop(tx);
    drop(db);
    std::fs::remove_dir_all(&dir)?;
    Ok(())
}

/// The readers the wire uses besides typed structs: raw text, an open value, and a skipped field.
#[test]
fn every_way_the_runtime_reads_json_stops_at_a_depth() {
    #[derive(Debug, serde::Deserialize)]
    struct Known {
        #[expect(dead_code, reason = "only whether it decodes matters")]
        name: Option<String>,
    }
    #[expect(clippy::disallowed_types, reason = "the open reader is what this checks")]
    type Open = serde_json::Value;
    for text in deep("other") {
        assert!(serde_json::from_str::<Open>(&text).is_err());
    }
    // A raw or skipped field is walked, not built; it must return rather than overflow.
    for text in deep("other") {
        let whole = text.ends_with('}');
        let skipped = serde_json::from_str::<Known>(&text);
        let raw = serde_json::from_str::<&serde_json::value::RawValue>(&text);
        assert!(whole || (skipped.is_err() && raw.is_err()));
    }
}
