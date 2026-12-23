//! 09B contract: every `panel.updated` shape the runtime emits (mount, revise, hide, show, the
//! reopen's restore, retire) matches `tests/fixtures/panel_updated_shapes.json`, whose examples
//! `tests/test_panel_updated_contract.py` validates with the client wire schema.

use super::*;

const FIXTURE: &str = include_str!("../../tests/fixtures/panel_updated_shapes.json");

/// The JSON type tree of `value`: what the client schema reads, not the values.
fn shape(value: &Value) -> Value {
    match value {
        Value::Object(fields) => Value::Object(fields.iter().map(|(key, field)| (key.clone(), shape(field))).collect()),
        Value::Array(items) => Value::Array(items.first().map(shape).into_iter().collect()),
        Value::String(_) => json!("string"),
        Value::Number(_) => json!("number"),
        Value::Bool(_) => json!("bool"),
        Value::Null => json!("null"),
    }
}

fn name(payload: &Value) -> String {
    let op = payload["op"].as_str().unwrap_or("missing");
    if payload["restored"] == true { format!("{op}_restored") } else { op.to_owned() }
}

#[test]
fn every_panel_updated_shape_matches_the_client_contract_fixture() -> Result<()> {
    let mut journal = journal("wire-shapes")?;
    let cause = journal.cause;
    let tx = journal.db.transaction()?;
    call(&tx, cause, "shape-mount", &mount("progress", "timeline"))?;
    call(&tx, cause, "shape-revise", &json!({"op":"mount","panel_id":"progress","source":SOURCE,
        "view_spec":{"view":"timeline","stale_after_ms":STALE_MS + 1}}))?;
    call(&tx, cause, "shape-hide", &json!({"op": "hide", "panel_id": "progress"}))?;
    call(&tx, cause, "shape-show", &json!({"op": "show", "panel_id": "progress"}))?;
    tx.commit()?;
    let revision = crate::surface::view::load(&journal.db, RUN)?.revision;
    let unmount = serde_json::from_value(json!({
        "action": "apply", "args": {"expected_revision": revision, "changes": [{"change":"unmount","id":"progress"}]},
    }))?;
    crate::surface::view::manage(&mut journal.db, RUN, &unmount)?;
    let undo = serde_json::from_value(json!({"action":"undo","args":{"expected_revision":revision + 1}}))?;
    crate::surface::view::manage(&mut journal.db, RUN, &undo)?;
    let tx = journal.db.transaction()?;
    call(&tx, cause, "shape-retire", &json!({"op": "retire", "panel_id": "progress"}))?;
    let emitted = facts(&tx, "panel.updated")?;
    tx.commit()?;

    let fixture: serde_json::Map<String, Value> = serde_json::from_str(FIXTURE)?;
    let mut seen = std::collections::BTreeMap::new();
    for payload in &emitted {
        seen.insert(name(payload), payload.clone());
    }
    let names: Vec<&String> = seen.keys().collect();
    assert_eq!(names, ["hidden", "mounted", "mounted_restored", "retired", "revised", "shown"], "{emitted:#?}");
    let drifted: Vec<&String> = seen.iter()
        .filter(|(op, payload)| shape(payload) != shape(fixture.get(*op).unwrap_or(&Value::Null)))
        .map(|(op, _)| op).collect();
    assert!(drifted.is_empty(), "panel.updated {drifted:?} drifted from the client fixture; emitted:\n{}",
        serde_json::to_string_pretty(&seen)?);
    assert_eq!(fixture.len(), seen.len(), "the fixture names a shape the runtime no longer emits");
    Ok(())
}
