use super::{PanelRequest, SwiftPanel};
use crate::journal::append_test_fact;
use crate::surface::agent_ui::{Policy, Terminals};
use crate::tool_registry::{StepContext, ToolCall, ToolDispatch, ToolRefusalCode, ToolRegistry};
use crate::turn_steps::StepKey;
use anyhow::{Context, Result};
use rusqlite::Connection;
use serde::Deserialize;
use serde_json::{Value, json};
use std::path::PathBuf;

const RUN: &str = "swift-panel";
const TURN: &str = "t1";
/// A panel as every version up to 0.0.6 wrote it. The journal keeps its keys in order.
const PLAIN: &str = r#"{"rows":[{"label":"Passed","value":30.0}],"style":"bars","subtitle":"","title":"Runs","unit":"%"}"#;

/// Core sends one form and the journal keeps another. `Panel.decode` in Python takes each `stored`, and refuses
/// the file's `refused_stored`.
#[derive(Deserialize)]
struct Cases {
    accepted: Vec<Accepted>,
    refused_sent: Vec<Refused>,
}

#[derive(Deserialize)]
struct Accepted {
    case: String,
    sent: Value,
    stored: Value,
}

#[derive(Deserialize)]
struct Refused {
    case: String,
    field: String,
    sent: Value,
}

fn cases() -> Result<Cases> {
    Ok(serde_json::from_str(include_str!("../../tests/fixtures/panel_columns.json"))?)
}

struct Desk {
    db: Connection,
    dir: PathBuf,
    registry: ToolRegistry,
    terminals: Terminals,
    cause: i64,
}

impl Desk {
    fn open(name: &str) -> Result<Self> {
        let dir = std::env::temp_dir().join(format!("swift-panel-{name}-{}", std::process::id()));
        std::fs::create_dir_all(&dir)?;
        let mut db = crate::journal::open(&dir)?;
        let tx = db.transaction()?;
        tx.execute("INSERT INTO runs VALUES(?)", [RUN])?;
        tx.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
        let cause = append_test_fact(&tx, RUN, "run.started", 0, json!({}))?;
        tx.commit()?;
        let terminals = Terminals::default();
        Ok(Self { db, dir, registry: ToolRegistry::with_terminals(terminals.clone()), terminals, cause })
    }

    /// Answer one request on a journal without panels, and hand back what the journal holds after it.
    fn ask(&mut self, policy: Policy, panel: &str) -> Result<(ToolDispatch, Option<String>)> {
        let _owner = self.terminals.attach(RUN, policy)?;
        let tx = self.db.transaction()?;
        self.registry.step_definitions(&tx, &StepKey { run: RUN, turn: TURN, step: 0 }, "core")?;
        let arguments = format!(r#"{{"request":{{"action":"swift_panel","expected_revision":0,"id":"runs","panel":{panel}}}}}"#);
        let step = StepContext { run: RUN, identity: TURN, step: 0, turn: TURN, actor: "core", cause: self.cause };
        let answer = self.registry.dispatch(&tx, &step, &ToolCall { call_id: "c1", name: "ui", arguments: &arguments })?;
        let mut events = tx.prepare("SELECT payload FROM events WHERE kind='agent.ui.changed'")?;
        let saved = events.query_map([], |row| row.get(0))?.next().transpose()?;
        Ok((answer, saved))
    }

    fn close(self) -> Result<()> {
        drop(self.db);
        Ok(std::fs::remove_dir_all(self.dir)?)
    }
}

/// JSON keeps no difference between 12 and 12.0, and `Value` does.
fn as_numbers(value: Value) -> Value {
    match value {
        Value::Number(number) => json!(number.as_f64()),
        Value::Array(items) => items.into_iter().map(as_numbers).collect(),
        Value::Object(object) => object.into_iter().map(|(key, value)| (key, as_numbers(value))).collect(),
        other => other,
    }
}

#[test]
fn a_panel_with_columns_is_stored_with_its_schema_and_its_cells_by_name() -> Result<()> {
    let mut desk = Desk::open("accepted")?;
    for Accepted { case, sent, stored } in cases()?.accepted {
        let (answer, saved) = desk.ask(Policy::On, &sent.to_string())?;
        assert!(matches!(answer, ToolDispatch::Completed { .. }), "{case}: {answer:?}");
        let event: Value = serde_json::from_str(&saved.context("saved")?)?;
        let (sent, stored) = (as_numbers(sent), as_numbers(stored));
        assert_eq!(event["panel"], sent, "{case}");
        assert_eq!(event["state"]["presentation"]["swift_panels"]["runs"], stored, "{case}");
        let reopened: SwiftPanel = serde_json::from_value(stored.clone())?;
        assert_eq!(serde_json::to_value(reopened)?, stored, "{case}");
        // A panel that waits for the owner is read back from the form Core sent.
        let waiting: PanelRequest = serde_json::from_value(event["panel"].clone())?;
        assert_eq!(serde_json::to_value(waiting.stored())?, stored, "{case}");
    }
    desk.close()
}

#[test]
fn a_malformed_panel_is_refused_by_field_and_saves_nothing() -> Result<()> {
    let mut desk = Desk::open("refused")?;
    let sent_schema = PLAIN.replacen('{', r#"{"schema":"synth.panel.v2","#, 1);
    let mut refused = cases()?.refused_sent.into_iter()
        .map(|Refused { case, field, sent }| (case, format!("panel.{field} "), sent.to_string()))
        .collect::<Vec<_>>();
    refused.push(("a schema from Core".to_owned(), "panel.schema ".to_owned(), sent_schema));
    refused.push(("a key twice".to_owned(), "the panel names \"title\" twice".to_owned(), PLAIN.replacen('{', r#"{"title":"Other","#, 1)));
    for (case, start, panel) in refused {
        let (answer, saved) = desk.ask(Policy::On, &panel)?;
        let ToolDispatch::RefusedWith { code, refusal } = answer else {
            anyhow::bail!("{case}: {answer:?}");
        };
        assert_eq!(code, ToolRefusalCode::ToolArgumentsInvalid, "{case}");
        assert_eq!(refusal.code, "swift_panel_malformed", "{case}");
        assert!(refusal.cause.starts_with(&start), "{case}: {}", refusal.cause);
        assert_eq!(saved, None, "{case}");
    }
    desk.close()
}

#[test]
fn a_panel_without_columns_keeps_its_bytes_and_a_waiting_one_is_kept_as_sent() -> Result<()> {
    let mut desk = Desk::open("plain")?;
    let (_, saved) = desk.ask(Policy::On, PLAIN)?;
    let saved = saved.context("saved")?;
    assert!(saved.contains(&format!(r#""panel":{PLAIN}"#)), "{saved}");
    assert!(saved.contains(&format!(r#""swift_panels":{{"runs":{PLAIN}}}"#)), "{saved}");
    let old: SwiftPanel = serde_json::from_str(PLAIN)?;
    assert_eq!(serde_json::to_value(&old)?.to_string(), PLAIN);
    let (_, asked) = desk.ask(Policy::Ask, PLAIN)?;
    let asked = asked.context("asked")?;
    let action = format!(r#"{{"action":"swift_panel","expected_revision":0,"id":"runs","panel":{PLAIN}}}"#);
    assert!(asked.contains(&format!(r#""pending":{{"action":{action},"turn":"t1"}}"#)), "{asked}");
    desk.close()
}

/// The schema Core reads names the fields the decoder takes, and leaves the panel without columns as it was.
#[test]
fn core_is_told_of_columns_only_for_a_table() -> Result<()> {
    let schema: Value = serde_json::from_str(include_str!("swift_panel.schema.json"))?;
    let panels = schema["properties"]["panel"]["anyOf"].as_array().context("panels")?;
    let told = |panel: &Value| -> Vec<bool> {
        let row = &panel["properties"]["rows"]["items"]["properties"];
        vec![panel["properties"].get("columns").is_some(), row.get("cells").is_some(), panel["properties"].get("schema").is_some()]
    };
    assert_eq!(told(&panels[0]), [false, false, false]);
    assert_eq!(told(&panels[1]), [true, true, false]);
    assert_eq!(panels[1]["properties"]["style"]["enum"], json!(["table"]));
    assert_eq!(panels[2], json!({"type": "null"}));
    Ok(())
}
