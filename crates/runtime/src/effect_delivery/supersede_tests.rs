use anyhow::Result;
use rusqlite::Connection;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::path::PathBuf;

const RUN: &str = "supersede-run";
const FILE: &str = "supersede-07b-statement.txt";
const OTHER: &str = "supersede-07b-other.txt";

struct Fixture {
    directory: PathBuf,
    db: Connection,
}

impl Fixture {
    fn new() -> Result<Self> {
        let directory = std::env::temp_dir().join(format!(
            "effect-supersede-{}-{}", std::process::id(),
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

    fn apply(&mut self, command: Value) -> Result<Value> {
        let request = serde_json::from_value(json!({"version": 1, "run": RUN, "command": command}))?;
        crate::journal::apply(&mut self.db, request)
    }

    fn payloads(&self, kind: &str, effect: &str) -> Result<Vec<Value>> {
        let mut statement = self.db.prepare(
            "SELECT payload FROM events WHERE run=?1 AND kind=?2
               AND coalesce(json_extract(payload,'$.effect'),json_extract(payload,'$.proposal'))=?3 ORDER BY seq",
        )?;
        let rows = statement.query_map([RUN, kind, effect], |row| row.get::<_, String>(0))?;
        rows.map(|row| Ok(serde_json::from_str(&row?)?)).collect()
    }
}

impl Drop for Fixture {
    fn drop(&mut self) {
        drop(std::fs::remove_dir_all(&self.directory));
    }
}

fn digest(name: &str, content: &str) -> Result<String> {
    Ok(format!("{:x}", Sha256::digest(serde_json::to_vec(&(name, content))?)))
}

fn propose(effect: &str, name: &str, content: &str) -> Value {
    json!({"op": "propose", "cause": 1, "action": "create", "before": null, "effect": effect,
           "name": name, "content": content})
}

fn count(fixture: &Fixture, kind: &str) -> Result<i64> {
    Ok(fixture.db.query_row("SELECT count(*) FROM events WHERE run=?1 AND kind=?2", [RUN, kind], |row| row.get(0))?)
}

fn phase(fixture: &Fixture, effect: &str) -> Result<String> {
    Ok(fixture.db.query_row("SELECT phase FROM effects WHERE run=?1 AND id=?2", [RUN, effect], |row| row.get(0))?)
}

#[test]
fn a_replacing_proposal_settles_the_pending_one_at_once_and_later_decisions_write_nothing_more() -> Result<()> {
    let mut fixture = Fixture::new()?;
    fixture.apply(propose("other", OTHER, "kept"))?;
    fixture.apply(propose("narrow", FILE, "Taxes are excluded."))?;
    fixture.apply(propose("broader", FILE, "Taxes are excluded. Totals revised."))?;

    // The replacement alone settles the older proposal: no owner close, never a denial.
    let superseded = fixture.payloads("effect.superseded", "narrow")?;
    assert_eq!(superseded.len(), 1);
    assert_eq!(superseded[0]["replaced_by"], "broader");
    assert_eq!(superseded[0]["actor"], "runtime");
    assert_eq!(superseded[0]["change"], "supersede", "a replaced proposal reads as a denial");
    assert_eq!(count(&fixture, "effect.superseded")?, 1, "an unrelated or newer proposal was superseded");
    assert_eq!(count(&fixture, "effect.denied")?, 0);
    assert_eq!(phase(&fixture, "narrow")?, "superseded", "the owner denied nothing");
    assert_eq!(phase(&fixture, "broader")?, "proposed");
    assert_eq!(phase(&fixture, "other")?, "proposed");

    // A deny racing in for the replaced card writes nothing and names the replacement.
    let closed = fixture.apply(json!({"op": "deny", "effect": "narrow", "digest": digest(FILE, "Taxes are excluded.")?}))?;
    assert_eq!(closed["replaced_by"], "broader");
    assert_eq!(count(&fixture, "effect.superseded")?, 1);
    assert_eq!(count(&fixture, "effect.denied")?, 0);

    assert_eq!(phase(&fixture, "narrow")?, "superseded");

    // An approval for the replaced card is refused as before, and journaled once.
    let stale = json!({"op": "approve", "effect": "narrow", "digest": digest(FILE, "Taxes are excluded.")?});
    assert!(fixture.apply(stale.clone()).is_err(), "a replaced proposal was approved");
    assert!(fixture.apply(stale).is_err());
    let refused = fixture.payloads(super::APPROVAL_REFUSED, "narrow")?;
    assert_eq!(refused.len(), 1, "the same refused approval was journaled twice");
    assert_eq!(refused[0]["reason"], "superseded");
    assert_eq!(refused[0]["current"], "broader");
    assert_eq!(refused[0]["actor"], "owner");
    // A changed card that nothing replaced is refused as stale.
    assert!(fixture.apply(json!({"op": "approve", "effect": "other", "digest": digest(OTHER, "x")?})).is_err());
    let refused = fixture.payloads(super::APPROVAL_REFUSED, "other")?;
    assert_eq!(refused[0]["reason"], "stale");
    assert_eq!(refused[0]["current"], digest(OTHER, "kept")?);

    // The replacement is still approvable; a real denial of a live proposal is unchanged.
    fixture.apply(json!({"op": "approve", "effect": "broader", "digest": digest(FILE, "Taxes are excluded. Totals revised.")?}))?;
    assert_eq!(phase(&fixture, "broader")?, "approved");
    fixture.apply(json!({"op": "deny", "effect": "other", "digest": digest(OTHER, "kept")?}))?;
    let denied = fixture.payloads("effect.denied", "other")?;
    assert_eq!(denied.len(), 1);
    assert_eq!(denied[0]["actor"], "local_owner");
    assert_eq!(count(&fixture, "effect.superseded")?, 1);
    Ok(())
}

/// A journal 0.0.6 wrote: the fact says superseded, the stored phase says denied.
#[test]
fn an_upgrade_restores_the_phase_of_a_proposal_006_closed_as_denied() -> Result<()> {
    let mut fixture = Fixture::new()?;
    fixture.apply(propose("denied", OTHER, "kept"))?;
    fixture.apply(json!({"op": "deny", "effect": "denied", "digest": digest(OTHER, "kept")?}))?;
    fixture.apply(propose("narrow", FILE, "Taxes are excluded."))?;
    fixture.apply(propose("broader", FILE, "Taxes are excluded. Totals revised."))?;
    fixture.db.execute("UPDATE effects SET phase='denied' WHERE run=?1 AND id='narrow'", [RUN])?;

    for _ in 0..2 {
        fixture.db = crate::journal::open(&fixture.directory)?;
        assert_eq!(phase(&fixture, "narrow")?, "superseded");
        assert_eq!(phase(&fixture, "denied")?, "denied", "the owner's own denial changed");
        assert_eq!(phase(&fixture, "broader")?, "proposed");
    }
    let preview = fixture.apply(json!({"op": "preview", "effect": "narrow"}))?;
    assert_eq!(preview["phase"], "superseded");
    Ok(())
}
