use super::super::{
    Feed, FrameRequest, HealthRequest, Registration, SourceFact, SourceLookup, SourceReceiver, frame, health, record,
    register,
};
use super::*;
use crate::{journal_reply::CommandReply, surface::NoticeDelivery};
use anyhow::{Context, bail};
#[expect(clippy::disallowed_types, reason = "asserts the serialized source wire")]
use serde_json::{Value, json};

struct Journal {
    folder: std::path::PathBuf,
    db: Connection,
    feed: Feed,
}

impl Drop for Journal {
    fn drop(&mut self) {
        drop(std::fs::remove_dir_all(&self.folder));
    }
}

fn registration() -> Result<Registration> {
    Ok(serde_json::from_value(json!({
        "source":"job", "plugin":"rex", "dialect":"status", "dialect_version":1,
        "schema_ref":"job-state", "transport":"push", "bounds":{"max_payload_bytes":1024},
        "facts":{"state":{"type":"object"}},
        "streams":{"status":{"mode":"latest_value","schema":{"type":"object"}}}
    }))?)
}

impl Journal {
    fn open(name: &str) -> Result<Self> {
        let folder = std::env::temp_dir().join(format!("source-standing-{name}-{}", std::process::id()));
        std::fs::create_dir(&folder)?;
        let mut db = crate::journal::open(&folder)?;
        db.execute("INSERT INTO runs VALUES('run')", [])?;
        db.execute("INSERT INTO run_state VALUES('run','active')", [])?;
        let tx = db.transaction()?;
        crate::journal::append_test_fact(&tx, "run", "run.started", 0, json!({}))?;
        tx.commit()?;
        let mut journal = Self { folder, db, feed: Feed::default() };
        journal.register()?;
        Ok(journal)
    }

    fn register(&mut self) -> Result<()> {
        register(&mut self.db, "run", registration()?, &self.feed).map(drop)
    }

    /// The runtime ends and starts again: only the journal is left.
    fn restart(&mut self) {
        self.feed = Feed::default();
    }

    /// Commit one state fact, and return the time the journal gave it.
    fn value(&mut self, id: &str, payload: &Value) -> Result<String> {
        let fact: SourceFact = serde_json::from_value(json!({
            "source":"job", "dialect":"status", "dialect_version":1, "id":id, "kind":"state",
            "cause":2, "payload":payload
        }))?;
        let seq = record(&mut self.db, "run", fact, &self.feed)?.into_wire()?["seq"].as_i64().context("sequence")?;
        Ok(self.db.query_row("SELECT at FROM event_time WHERE run='run' AND seq=?1", [seq], |row| row.get(0))?)
    }

    fn report(&self, state: &str) -> Result<()> {
        let request: HealthRequest = serde_json::from_value(
            json!({"source":"job", "dialect":"status", "dialect_version":1, "state":state}),
        )?;
        health(&self.db, "run", request, &self.feed).map(drop)
    }

    fn frame(&self, revision: u64) -> Result<()> {
        let request: FrameRequest = serde_json::from_value(json!({
            "source":"job", "dialect":"status", "dialect_version":1, "stream":"status",
            "frame":{"mode":"latest_value", "revision":revision, "payload":{"count":revision}}
        }))?;
        frame(&self.db, "run", request, &self.feed).map(drop)
    }

    /// The `source.snapshot` reply that the terminal, the Mac app and MCP read.
    fn snapshot(&self) -> Result<Value> {
        let lookup = SourceLookup { source: registration()?.source, view_id: None };
        let CommandReply::SourceSnapshot(mut reply) = crate::surface::source_snapshot(&self.db, "run", &lookup)? else {
            bail!("source_snapshot_reply_required");
        };
        reply.attach_live("run", &self.feed)?;
        Ok(serde_json::to_value(reply)?)
    }

    fn state(&self) -> Result<(String, Option<String>)> {
        let reply = self.snapshot()?;
        let at = reply.get("recorded_at").context("recorded_at is always sent")?;
        Ok((reply["standing"].as_str().context("standing")?.to_owned(), at.as_str().map(str::to_owned)))
    }

    fn subscribe(&self) -> Result<SourceReceiver> {
        self.feed.subscribe("run", Some(&registration()?.source))
    }

    /// The next queued health notice as `(standing, recorded_at)`.
    async fn notice(&self, panel: &mut SourceReceiver) -> Result<Option<(String, Option<String>)>> {
        // Every notice under test is already queued, so a zero deadline only rules out silence.
        let Ok(notice) = tokio::time::timeout(std::time::Duration::ZERO, panel.receive()).await else {
            return Ok(None);
        };
        let Some(NoticeDelivery::Source(source)) = self.feed.delivery(notice?)? else {
            bail!("expected_source_notice");
        };
        let body = serde_json::to_value(source.as_ref())?;
        Ok(Some((
            body["standing"].as_str().context("standing")?.to_owned(),
            body["recorded_at"].as_str().map(str::to_owned),
        )))
    }
}

fn state(standing: &str, at: Option<&str>) -> (String, Option<String>) {
    (standing.to_owned(), at.map(str::to_owned))
}

#[tokio::test]
async fn a_restart_leaves_the_last_value_stale_until_its_producer_is_back() -> Result<()> {
    let mut journal = Journal::open("restart")?;
    let at = journal.value("one", &json!({"count": 7}))?;
    journal.report("connected")?;
    assert_eq!(journal.state()?, state("live", Some(&at)));

    journal.restart();
    let reply = journal.snapshot()?;
    assert_eq!(journal.state()?, state("stale", Some(&at)));
    assert_eq!(reply["facts"]["state"]["fact"]["payload"], json!({"count": 7}));
    assert_eq!(reply["live"]["health"], json!("unavailable"));

    let mut panel = journal.subscribe()?;
    journal.register()?;
    assert_eq!(journal.notice(&mut panel).await?, Some(state("stale", Some(&at))));
    journal.report("connected")?;
    assert_eq!(journal.notice(&mut panel).await?, Some(state("live", Some(&at))));
    assert_eq!(journal.state()?, state("live", Some(&at)));
    Ok(())
}

#[test]
fn a_frame_after_a_restart_keeps_the_recorded_value_stale() -> Result<()> {
    let mut journal = Journal::open("frame")?;
    let at = journal.value("one", &json!({"count": 7}))?;
    journal.restart();
    journal.frame(8)?;
    assert_eq!(journal.state()?, state("stale", Some(&at)));
    Ok(())
}

#[tokio::test]
async fn the_first_frame_of_a_connected_source_makes_it_live() -> Result<()> {
    let journal = Journal::open("first-frame")?;
    journal.report("connected")?;
    let mut panel = journal.subscribe()?;
    journal.frame(1)?;
    let Some(NoticeDelivery::Source(first)) = journal.feed.delivery(panel.receive().await?)? else {
        bail!("expected_source_notice");
    };
    assert_eq!(serde_json::to_value(first.as_ref())?["kind"], json!("source.frame"));
    assert_eq!(journal.notice(&mut panel).await?, Some(state("live", None)));
    journal.frame(2)?;
    assert!(journal.feed.delivery(panel.receive().await?)?.is_some());
    assert_eq!(journal.notice(&mut panel).await?, None);
    Ok(())
}

#[test]
fn a_source_without_a_value_is_unavailable_even_when_connected() -> Result<()> {
    let mut journal = Journal::open("absent")?;
    assert_eq!(journal.state()?, state("unavailable", None));
    journal.report("connected")?;
    assert_eq!(journal.state()?, state("unavailable", None));
    journal.restart();
    assert_eq!(journal.state()?, state("unavailable", None));
    Ok(())
}

#[test]
fn a_record_that_cannot_be_read_is_unavailable_and_named() -> Result<()> {
    let mut journal = Journal::open("unreadable")?;
    journal.value("one", &json!({"count": 7}))?;
    // The journal is append-only, so the test points the head at a row of another shape.
    journal.db.execute("UPDATE surface_fact_heads SET seq=1 WHERE run='run' AND source='job'", [])?;
    journal.restart();
    let reply = journal.snapshot()?;
    assert_eq!(journal.state()?, state("unavailable", None));
    assert_eq!((&reply["unreadable_facts"], &reply["facts"]), (&json!(["state"]), &json!({})));
    journal.report("connected")?;
    assert_eq!(journal.state()?, state("unavailable", None));
    Ok(())
}

#[tokio::test]
async fn a_new_value_is_announced_only_when_it_changes_what_readers_show() -> Result<()> {
    let mut journal = Journal::open("announced")?;
    let mut panel = journal.subscribe()?;
    let first = journal.value("one", &json!({"count": 1}))?;
    assert_eq!(journal.notice(&mut panel).await?, Some(state("stale", Some(&first))));
    // A journal time has whole milliseconds, so the next value must fall in a later one.
    std::thread::sleep(std::time::Duration::from_millis(5));
    let second = journal.value("two", &json!({"count": 2}))?;
    assert_ne!(first, second);
    assert_eq!(journal.notice(&mut panel).await?, Some(state("stale", Some(&second))));
    journal.report("connected")?;
    assert_eq!(journal.notice(&mut panel).await?, Some(state("live", Some(&second))));
    journal.value("three", &json!({"count": 3}))?;
    assert_eq!(journal.notice(&mut panel).await?, None);
    Ok(())
}

#[test]
fn a_measurement_past_its_validity_is_stale_while_its_producer_is_connected() -> Result<()> {
    let mut journal = Journal::open("expired")?;
    let now = crate::surface::retained_measurement::now_ms()?;
    let reading = |cursor: i64, until: i64| {
        json!({"measurement": {"project":"Northwind", "source_cursor":cursor, "source_time_ms":now - 10_000,
            "valid_until_ms":until, "value":7}})
    };
    journal.report("connected")?;
    let at = journal.value("one", &reading(1, now + 600_000))?;
    assert_eq!(journal.state()?, state("live", Some(&at)));
    let at = journal.value("two", &reading(2, now - 1))?;
    assert_eq!(journal.state()?, state("stale", Some(&at)));
    Ok(())
}

#[test]
fn only_a_connected_producer_makes_a_value_live() {
    let kept = |finished| Record::Kept { at: Some("then".into()), finished, valid_until_ms: None };
    for feed in [Health::Connected, Health::Stale, Health::InDoubt, Health::Unavailable, Health::Error] {
        let live = feed == Health::Connected;
        for framed in [false, true] {
            let standing = |record: &Record| record.shown(feed, framed, 0).standing;
            assert_eq!(standing(&kept(false)), if live { Standing::Live } else { Standing::Stale }, "{feed:?}");
            assert_eq!(standing(&kept(true)), Standing::Finished, "{feed:?}");
            assert_eq!(standing(&Record::Unreadable), Standing::Unavailable, "{feed:?}");
            let unrecorded = match (framed, feed) {
                (true, Health::Connected) => Standing::Live,
                (false, _) | (true, Health::Unavailable) => Standing::Unavailable,
                (true, _) => Standing::Stale,
            };
            assert_eq!(standing(&Record::Absent), unrecorded, "{feed:?}");
        }
    }
}

#[test]
fn a_final_result_is_finished_and_a_running_one_is_not() -> Result<()> {
    let ended = |plugin: &str, payload: Value| -> Result<bool> {
        Ok(finished(plugin, &PluginData::from_serializable(payload)?))
    };
    for status in HARBOR_ENDED {
        assert!(ended("harbor", json!({"job":"j", "status":status}))?, "{status}");
        assert!(ended("jobs", json!({"status":status}))?, "{status}");
    }
    for status in ["timed_out", "launch_failed"] {
        assert!(ended("jobs", json!({"status":status}))?, "{status}");
        assert!(!ended("harbor", json!({"job":"j", "status":status}))?, "{status}");
    }
    for payload in [
        json!({"run":"r", "status":"completed", "local_review":{}}),
        json!({"run":"r", "hillclimb":{"lifecycle":"failed", "held_out":null}}),
        json!({"run":"r", "hillclimb":{"lifecycle":"cancelled"}}),
        json!({"run":"r", "hillclimb":{"lifecycle":"in_doubt"}}),
        json!({"run":"r", "hillclimb":{"lifecycle":"completed", "held_out":{"score":0.5}}}),
        json!({"run":"r", "eval":{"phase":"settled"}}),
        json!({"run":"r", "eval":{"phase":"incomplete"}}),
    ] {
        assert!(ended("glyph", payload.clone())?, "{payload}");
    }
    for (plugin, payload) in [
        ("harbor", json!({"job":"j", "status":"running"})),
        ("harbor", json!({"job":"", "status":"completed"})),
        ("jobs", json!({"status":"running"})),
        ("jobs", json!({"status":7})),
        ("glyph", json!({"status":"completed", "local_review":{}})),
        ("glyph", json!({"run":"r", "status":"completed"})),
        ("glyph", json!({"run":"r", "status":"running", "local_review":{}})),
        ("glyph", json!({"run":"r", "hillclimb":{"lifecycle":"completed", "held_out":null}})),
        ("glyph", json!({"run":"r", "hillclimb":{"lifecycle":"running", "held_out":{}}})),
        ("glyph", json!({"run":"r", "eval":{"phase":"running"}})),
        ("rex", json!({"status":"completed"})),
    ] {
        assert!(!ended(plugin, payload.clone())?, "{plugin} {payload}");
    }
    Ok(())
}
