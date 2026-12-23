use anyhow::Result;
use rusqlite::Connection;
use serde_json::{Value, json};
use std::path::PathBuf;

const RUN: &str = "code-memory-owner";

struct Fixture {
    directory: PathBuf,
    db: Connection,
}

impl Fixture {
    fn new() -> Result<Self> {
        let directory = std::env::temp_dir().join(format!(
            "memory-record-{}-{}", std::process::id(),
            std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos(),
        ));
        std::fs::create_dir_all(&directory)?;
        let mut db = crate::journal::open(&directory)?;
        let tx = db.transaction()?;
        tx.execute("INSERT INTO runs VALUES(?1)", [RUN])?;
        tx.execute("INSERT INTO run_state VALUES(?1,'active')", [RUN])?;
        crate::journal::append_test_fact(&tx, RUN, "run.started", 0, json!({}))?;
        tx.commit()?;
        Ok(Self { directory, db })
    }

    fn apply(&mut self, viewer: Option<&str>, command: Value) -> Result<Value> {
        let request = serde_json::from_value(json!({"version":2, "run":RUN, "viewer":viewer, "command":command}))?;
        crate::journal::apply_writer(&mut self.db, request, &crate::surface::Feed::default())?.into_wire()
    }

    fn payloads(&self, kind: &str) -> Result<Vec<Value>> {
        let mut statement = self.db.prepare("SELECT payload FROM events WHERE run=?1 AND kind=?2 ORDER BY seq")?;
        let rows = statement.query_map([RUN, kind], |row| row.get::<_, String>(0))?;
        rows.map(|row| Ok(serde_json::from_str(&row?)?)).collect()
    }
}

impl Drop for Fixture {
    fn drop(&mut self) {
        drop(std::fs::remove_dir_all(&self.directory));
    }
}

fn record(request_id: &str, kind: &str, body: Value) -> Value {
    json!({"op":"memory.record", "request_id":request_id, "kind":kind, "project_id":"atlas", "body":body})
}

#[test]
fn memory_changes_are_journaled_once_per_request_with_typed_bodies() -> Result<()> {
    let mut fixture = Fixture::new()?;
    let revised = record("pref-1", "preference_revised",
        json!({"key":"reporting_units", "value":"thousands", "layer":"correction", "revision":2}));
    let first = fixture.apply(None, revised.clone())?;
    let again = fixture.apply(None, revised.clone())?;
    assert_eq!((first["replayed"].clone(), again["replayed"].clone()), (json!(false), json!(true)));
    assert_eq!(first["seq"], again["seq"]);
    assert_eq!(fixture.payloads("memory.preference_revised")?, [json!({
        "key":"reporting_units", "value":"thousands", "layer":"correction", "revision":2,
        "project_id":"atlas", "request_id":"pref-1", "actor":"owner",
    })]);
    let mut changed = revised.clone();
    changed["body"]["revision"] = json!(3);
    assert!(fixture.apply(None, changed).is_err(), "a reused request id with new content was accepted");
    assert!(fixture.apply(Some("viewer"), record("pref-v", "preference_revised",
        json!({"key":"k", "value":"v", "layer":"correction", "revision":1}))).is_err(), "a viewer recorded memory");
    assert!(fixture.apply(None, record("bad-1", "preference_revised",
        json!({"key":"k", "value":"v", "layer":"correction", "revision":1, "extra":true}))).is_err());
    assert!(fixture.apply(None, record("bad-2", "recall_changed", json!({"enabled":false}))).is_err());
    assert!(fixture.apply(None, record("bad-3", "unknown_kind", json!({}))).is_err());

    fixture.apply(None, record("undo-1", "preference_undone",
        json!({"key":"reporting_units", "value":"original", "revision":3, "action":"undo"})))?;
    fixture.apply(None, record("recall-1", "recall_changed",
        json!({"enabled":false, "generation":4, "revoked_entries":["ref-1"], "forgotten_optional":true})))?;
    fixture.apply(None, record("entry-1", "recall_entry_added", json!({"entry_id":"ref-1", "revision":1})))?;
    assert_eq!(fixture.payloads("memory.preference_undone")?[0]["action"], "undo");
    assert_eq!(fixture.payloads("memory.recall_changed")?[0]["revoked_entries"], json!(["ref-1"]));
    assert_eq!(fixture.payloads("memory.recall_entry_added")?[0]["entry_id"], "ref-1");
    // The remembered text never reaches the journal: a body carrying it is refused.
    assert!(fixture.apply(None, record("entry-text", "recall_entry_added",
        json!({"entry_id":"ref-2", "revision":1, "text":"private note"}))).is_err());
    let keys: Vec<String> = fixture.payloads("memory.recall_entry_added")?[0]
        .as_object().map(|fields| fields.keys().cloned().collect()).unwrap_or_default();
    assert_eq!(keys, ["actor", "entry_id", "project_id", "request_id", "revision"]);
    let total: i64 = fixture.db.query_row(
        "SELECT count(*) FROM events WHERE run=?1 AND kind LIKE 'memory.%'", [RUN], |row| row.get(0),
    )?;
    assert_eq!(total, 4, "a refused record wrote a fact");
    Ok(())
}
