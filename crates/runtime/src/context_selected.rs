//! The project context a step actually carried (case 12): the adapter reports it on the step
//! receipt as `project_context`, and the runtime journals it as its own `context.selected`
//! fact beside `step.answered`, so a journal reader sees which preference revision and recall
//! entries reached the model without the adapter's private traces. Older adapters omit it.

use std::collections::BTreeMap;

use anyhow::Result;
use rusqlite::Transaction;
use serde::{Deserialize, Serialize};
use serde_json::json;
use serde_json::value::RawValue;

use crate::run_facts::FactMetadata;

pub(crate) const KIND: &str = "context.selected";

/// One preference as the step saw it.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub(crate) struct SelectedPreference {
    value: serde_json::Value,
    source: String,
    revision: u64,
}

/// One recall entry that reached the step.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub(crate) struct SelectedEntry {
    id: String,
    revision: u64,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub(crate) struct ProjectContext {
    project_id: String,
    preferences: BTreeMap<String, SelectedPreference>,
    recall_enabled: bool,
    selected: Vec<SelectedEntry>,
    omitted: u64,
}

#[derive(Deserialize)]
struct Carrier {
    #[serde(default)]
    project_context: Option<ProjectContext>,
}

/// Journal `context.selected {turn, step, …project_context}` when the step receipt carries one.
pub(crate) fn record(
    tx: &Transaction,
    run: &str,
    turn: &str,
    step: u32,
    receipt: &RawValue,
    cause: i64,
    metadata: FactMetadata<'_>,
) -> Result<Option<i64>> {
    let Some(context) = serde_json::from_str::<Carrier>(receipt.get())?.project_context else {
        return Ok(None);
    };
    let mut payload = serde_json::to_value(&context)?;
    if let Some(fields) = payload.as_object_mut() {
        fields.insert("turn".into(), json!(turn));
        fields.insert("step".into(), json!(step));
    }
    Ok(Some(crate::journal::append_explicit(tx, run, KIND, cause, payload, metadata)?))
}

#[cfg(test)]
mod tests {
    use anyhow::Result;
    use serde_json::{Value, json};
    use serde_json::value::RawValue;

    use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};

    const RUN: &str = "context-selected-run";

    #[test]
    fn a_receipts_project_context_is_journaled_as_context_selected() -> Result<()> {
        let directory = std::env::temp_dir().join(format!(
            "context-selected-{}-{}", std::process::id(),
            std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos(),
        ));
        std::fs::create_dir_all(&directory)?;
        let mut db = crate::journal::open(&directory)?;
        let tx = db.transaction()?;
        tx.execute("INSERT INTO runs VALUES(?1)", [RUN])?;
        crate::journal::append_test_fact(&tx, RUN, "run.started", 0, json!({}))?;
        let metadata = || FactMetadata {
            actor: ActorRef::Engine, cause: CauseRef::System("test"), subject: SubjectId::Turn("t1"),
            turn: Some("t1"), kind_version: 1,
        };
        let older = RawValue::from_string(json!({"model": "m", "step": 0}).to_string())?;
        assert_eq!(super::record(&tx, RUN, "t1", 0, &older, 1, metadata())?, None, "an older adapter's receipt");
        let context = json!({
            "project_id": "atlas",
            "preferences": {"reporting_units": {"value": "thousands", "source": "correction", "revision": 2}},
            "recall_enabled": true, "selected": [{"id": "ref-1", "revision": 1}], "omitted": 0,
        });
        let receipt = RawValue::from_string(json!({"model": "m", "step": 1, "project_context": context}).to_string())?;
        let seq = super::record(&tx, RUN, "t1", 1, &receipt, 1, metadata())?;
        let payload: String = tx.query_row(
            "SELECT payload FROM events WHERE run=?1 AND seq=?2 AND kind=?3",
            rusqlite::params![RUN, seq, super::KIND], |row| row.get(0),
        )?;
        let mut expected = context;
        expected["turn"] = json!("t1");
        expected["step"] = json!(1);
        assert_eq!(serde_json::from_str::<Value>(&payload)?, expected);
        drop(tx);
        drop(std::fs::remove_dir_all(&directory));
        Ok(())
    }
}
