use super::*;
use anyhow::Context;
use serde_json::json;

#[tokio::test]
async fn source_status_frames_project_live_state() -> Result<()> {
    let db = Connection::open_in_memory()?;
    db.execute_batch(
        "CREATE TABLE runs(run TEXT PRIMARY KEY);
         CREATE TABLE events(run TEXT,seq INTEGER,kind TEXT,cause INTEGER,payload TEXT,PRIMARY KEY(run,seq));
         CREATE TABLE event_time(run TEXT,seq INTEGER,at TEXT,PRIMARY KEY(run,seq));
         CREATE TABLE turns(run TEXT,id TEXT,role TEXT);
         CREATE TABLE jobs(run TEXT,id TEXT,phase TEXT);
         INSERT INTO runs VALUES('run');
         INSERT INTO events VALUES('run',1,'source.registered',0,'{}');
         INSERT INTO turns VALUES('run','one','core'),('run','two','side');
         INSERT INTO jobs VALUES('run','one','running'),('run','two','running');",
    )?;
    db.execute_batch(SCHEMA)?;
    let schema = json!({"type":"object","properties":{"count":{"type":"integer"},"label":{"type":"string"}}});
    let registration = json!({"source":"job","plugin":"fixture","dialect":"status",
        "dialect_version":1,"schema_ref":"fixture-state","transport":"push",
        "bounds":{"max_payload_bytes":128},
        "status_tool":{"name":"fixture_manage","operation":"status","approval":"read"},
        "facts":{"state":schema},"streams":{"status":{"mode":"latest_value","schema":schema}}});
    db.execute(
        "INSERT INTO surface_sources VALUES('run','job',?1,1)",
        [registration.to_string()],
    )?;
    db.execute(
        "INSERT INTO events VALUES('run',2,'source.fact',1,?1)",
        [json!({"source":"job","plugin":"fixture","id":"one","dialect":"status","dialect_version":1,
            "kind":"state","payload":{"count":1,"label":"durable"}}).to_string()],
    )?;
    db.execute("INSERT INTO event_time VALUES('run',2,'2026-12-21T09:30:00.000Z')", [])?;
    db.execute(
        "INSERT INTO surface_fact_heads VALUES('run','job','state',2)",
        [],
    )?;
    let feed = Feed::default();
    let source =
        SourceId::try_from("job".to_owned()).map_err(|_| anyhow::anyhow!("fixture source"))?;
    let mut subscriber = feed.subscribe("run", Some(&source))?;
    let stale = serde_json::from_value(
        json!({"source":"job","dialect":"status","dialect_version":1,
        "stream":"status","frame":{"mode":"latest_value","revision":2,"payload":{"count":0}}}),
    )?;
    frame(&db, "run", stale, &feed)?;
    let update = serde_json::from_value(
        json!({"source":"job","dialect":"status","dialect_version":1,
        "stream":"status","frame":{"mode":"latest_value","revision":3,"payload":{"count":2}}}),
    )?;
    assert_eq!(
        frame(&db, "run", update, &feed)?.into_wire()?,
        json!({"source":"job","generation":1,"stream":"status","state":{
            "mode":"latest_value","revision":3,"payload":{"count":2}
        }}),
    );
    assert!(feed.delivery(subscriber.receive().await?)?.is_none());
    assert_eq!(
        projected_source(feed.delivery(subscriber.receive().await?)?)?,
        Some(
            json!({"kind":"source.frame","run":"run","source":"job","plugin":"fixture",
            "dialect":"status","dialect_version":1,"generation":1,"stream":"status","frame":{
                "mode":"latest_value","revision":3,"payload":{"count":2}
            }})
        ),
    );
    let health_request = serde_json::from_value(json!({"source":"job","dialect":"status",
        "dialect_version":1,"state":"connected"}))?;
    let connected = health(&db, "run", health_request, &feed)?.into_wire()?;
    assert_eq!(
        connected,
        json!({"kind":"source.health","run":"run","source":"job","plugin":"fixture",
            "dialect":"status","dialect_version":1,"generation":1,"health_revision":1,
            "state":"connected","refusal":null,
            "standing":"live","recorded_at":"2026-12-21T09:30:00.000Z"}),
    );
    assert_eq!(
        projected_source(feed.delivery(subscriber.receive().await?)?)?,
        Some(connected)
    );
    Ok(())
}

#[expect(
    clippy::disallowed_types,
    reason = "asserts the exact serialized source wire frame"
)]
fn projected_source(delivery: Option<NoticeDelivery>) -> Result<Option<serde_json::Value>> {
    match delivery {
        None => Ok(None),
        Some(NoticeDelivery::Source(source)) => Ok(Some(serde_json::to_value(source.as_ref())?)),
        Some(NoticeDelivery::ViewChanged(_)) => anyhow::bail!("expected_source_notice"),
    }
}

#[test]
fn unreadable_stored_layout_is_a_typed_refusal() -> Result<()> {
    let db = Connection::open_in_memory()?;
    db.execute_batch(crate::surface::view::SCHEMA)?;
    db.execute(
        "INSERT INTO run_view_state(run,revision,layout) VALUES(?,?,?)",
        rusqlite::params![
            "run",
            7,
            json!({"layout_version":999,"from":"newer build"}).to_string()
        ],
    )?;
    let error = crate::surface::view::load(&db, "run")
        .err()
        .context("a newer layout must not decode")?;
    let refusal = error
        .downcast_ref::<crate::fault::Refusal>()
        .context("downgrade surfaces a typed refusal")?;
    assert_eq!(refusal.failed_check, "stored_layout_decodes");
    Ok(())
}

#[tokio::test]
async fn view_changed_notice_reaches_only_matching_run() -> Result<()> {
    let feed = Feed::default();
    let mut own = feed.subscribe("run-a", None)?;
    let mut sibling = feed.subscribe("run-b", None)?;
    feed.view_changed("run-a", 3)?;
    let received = tokio::time::timeout(std::time::Duration::ZERO, own.receive())
        .await
        .context("run-a did not receive its view.changed notice")??;
    assert!(matches!(
        feed.delivery(received)?,
        Some(NoticeDelivery::ViewChanged(3))
    ));
    let leaked = tokio::time::timeout(std::time::Duration::ZERO, sibling.receive()).await;
    assert!(leaked.is_err(), "sibling run received another run's view.changed");
    Ok(())
}

/// A run with one push source per name, each with a `latest_value` stream.
fn live_fixture(plugin: &str, names: &[String]) -> Result<(Connection, Vec<Registration>)> {
    let db = Connection::open_in_memory()?;
    db.execute_batch(
        "CREATE TABLE runs(run TEXT PRIMARY KEY);
         CREATE TABLE events(run TEXT,seq INTEGER,kind TEXT,cause INTEGER,payload TEXT,PRIMARY KEY(run,seq));
         CREATE TABLE event_time(run TEXT,seq INTEGER,at TEXT,PRIMARY KEY(run,seq));
         INSERT INTO runs VALUES('run');
         INSERT INTO events VALUES('run',1,'source.registered',0,'{}');",
    )?;
    db.execute_batch(SCHEMA)?;
    let schema = json!({"type":"object","properties":{"count":{"type":"integer"}}});
    let mut registrations = Vec::with_capacity(names.len());
    for name in names {
        let body = json!({"source":name,"plugin":plugin,"dialect":"status",
            "dialect_version":1,"schema_ref":"fixture-state","transport":"push",
            "bounds":{"max_payload_bytes":128},
            "facts":{"state":schema},"streams":{"status":{"mode":"latest_value","schema":schema}}});
        db.execute(
            "INSERT INTO surface_sources VALUES('run',?1,?2,1)",
            rusqlite::params![name, body.to_string()],
        )?;
        registrations.push(serde_json::from_value(body)?);
    }
    Ok((db, registrations))
}

fn latest(source: &str, revision: u64) -> Result<FrameRequest> {
    Ok(serde_json::from_value(json!({"source":source,"dialect":"status",
        "dialect_version":1,"stream":"status",
        "frame":{"mode":"latest_value","revision":revision,"payload":{"count":1}}}))?)
}

fn refusal_check(error: &anyhow::Error) -> Option<&'static str> {
    error.downcast_ref::<Refusal>().map(|refusal| refusal.failed_check)
}

#[tokio::test]
async fn re_registration_resets_a_restarted_plugins_live_state() -> Result<()> {
    let names = ["job".to_owned()];
    let (mut db, mut registrations) = live_fixture("rex", &names)?;
    let mut registration = registrations.remove(0);
    let feed = Feed::default();
    let source = registration.source.clone();
    frame(&db, "run", latest("job", 5)?, &feed)?;
    // Identical same-connection retry preserves live state instead of clearing it (item 3.4).
    let retry_reg = registration.clone();
    register(&mut db, "run", retry_reg, &feed)?;
    assert_eq!(
        serde_json::to_value(feed.snapshot("run", &source)?)?["streams"]["status"]["revision"],
        json!(5)
    );
    // The restarted plugin counts from 1 again; without a reset it is stale forever.
    let stale = frame(&db, "run", latest("job", 1)?, &feed).err().context("old incarnation")?;
    assert_eq!(refusal_check(&stale), Some("source_revision_gt"));
    assert_eq!(
        serde_json::to_value(feed.snapshot("run", &source)?)?["health"],
        json!("error")
    );
    let mut subscriber = feed.subscribe("run", Some(&source))?;
    registration.claim_epoch = true;
    register(&mut db, "run", registration, &feed)?;
    // The reset notice is already queued, so a zero deadline only rules out silence.
    let reset = tokio::time::timeout(std::time::Duration::ZERO, subscriber.receive())
        .await
        .context("re-registration told the panel nothing")??;
    assert_eq!(
        projected_source(feed.delivery(reset)?)?
            .map(|notice| (notice["kind"].clone(), notice["state"].clone(), notice["refusal"].clone())),
        Some((json!("source.health"), json!("unavailable"), json!(null))),
    );
    frame(&db, "run", latest("job", 1)?, &feed)?;
    let live = serde_json::to_value(feed.snapshot("run", &source)?)?;
    assert_eq!(live["health"], json!("unavailable"));
    assert_eq!(live["refusal"], json!(null));
    assert_eq!(live["streams"]["status"]["revision"], json!(1));
    Ok(())
}

#[tokio::test]
async fn a_source_past_the_live_limit_gets_a_typed_refusal_notice() -> Result<()> {
    let names: Vec<String> = (0..=live::LIVE_SOURCES_MAX).map(|index| format!("s{index}")).collect();
    let (db, _) = live_fixture("fixture", &names)?;
    let feed = Feed::default();
    let (overflow, admitted) = names.split_last().context("fixture has sources")?;
    for name in admitted {
        frame(&db, "run", latest(name, 1)?, &feed)?;
    }
    let source = SourceId::try_from(overflow.clone()).map_err(|_| anyhow::anyhow!("fixture source"))?;
    let mut subscriber = feed.subscribe("run", Some(&source))?;
    let refused = frame(&db, "run", latest(overflow, 1)?, &feed).err().context("live table is full")?;
    assert_eq!(refusal_check(&refused), Some("source_live_count_lt"));
    let health_request = serde_json::from_value(json!({"source":overflow,"dialect":"status",
        "dialect_version":1,"state":"connected"}))?;
    let refused = health(&db, "run", health_request, &feed).err().context("live table is full")?;
    assert_eq!(refusal_check(&refused), Some("source_live_count_lt"));
    for _ in 0..2 {
        // The notice is already queued, so a zero deadline only rules out silence.
        let notice = tokio::time::timeout(std::time::Duration::ZERO, subscriber.receive())
            .await
            .context("the panel heard nothing about the refused source")??;
        let notice = projected_source(feed.delivery(notice)?)?.context("health notice")?;
        assert_eq!(notice["state"], json!("error"));
        assert_eq!(notice["refusal"]["failed_check"], json!("source_live_count_lt"));
    }
    Ok(())
}

// lane:glyphhealth (SYN-6431, sa15-hcview finding 3c): producer liveness.
fn reported(source: &str, state: &str) -> Result<HealthRequest> {
    Ok(serde_json::from_value(
        json!({"source":source,"dialect":"status","dialect_version":1,"state":state}),
    )?)
}

/// The next queued notice as `(kind, state)`; `None` when the panel heard nothing.
async fn next_notice(subscriber: &mut SourceReceiver, feed: &Feed) -> Result<Option<(serde_json::Value, serde_json::Value)>> {
    // Every notice under test is already queued, so a zero deadline only rules out silence.
    let Ok(notice) = tokio::time::timeout(std::time::Duration::ZERO, subscriber.receive()).await else {
        return Ok(None);
    };
    Ok(projected_source(feed.delivery(notice?)?)?.map(|notice| (notice["kind"].clone(), notice["state"].clone())))
}

#[tokio::test]
async fn a_silent_producer_turns_stale_for_an_attached_panel_and_its_next_frame_reconnects() -> Result<()> {
    use std::time::{Duration, Instant};
    let names = ["job".to_owned()];
    let (db, registrations) = live_fixture("rex", &names)?;
    let source = registrations[0].source.clone();
    let feed = Feed::default();
    health(&db, "run", reported("job", "connected")?, &feed)?;
    frame(&db, "run", latest("job", 1)?, &feed)?;
    let silent = Duration::from_secs(engine_core::limits::SOURCE_SILENT_SECONDS);
    let mut panel = feed.subscribe("run", Some(&source))?;
    assert_eq!(feed.lapse(Instant::now(), silent)?, 0, "a producer heard just now lapsed");
    assert_eq!(next_notice(&mut panel, &feed).await?, None);
    let later = Instant::now() + silent;
    assert_eq!(feed.lapse(later, silent)?, 1, "a producer silent for the window did not lapse");
    assert_eq!(
        next_notice(&mut panel, &feed).await?,
        Some((json!("source.health"), json!("stale"))),
        "the attached panel was not told the producer went silent"
    );
    assert_eq!(serde_json::to_value(feed.snapshot("run", &source)?)?["health"], json!("stale"));
    assert_eq!(feed.lapse(later + silent, silent)?, 0, "one silence lapsed twice");
    frame(&db, "run", latest("job", 2)?, &feed)?;
    assert_eq!(next_notice(&mut panel, &feed).await?.map(|(kind, _)| kind), Some(json!("source.frame")));
    assert_eq!(
        next_notice(&mut panel, &feed).await?,
        Some((json!("source.health"), json!("connected"))),
        "the producer's next frame did not reconnect the panel"
    );
    assert_eq!(serde_json::to_value(feed.snapshot("run", &source)?)?["health"], json!("connected"));
    Ok(())
}

#[tokio::test]
async fn a_heartbeat_keeps_a_producer_live_and_reported_states_never_lapse_or_auto_restore() -> Result<()> {
    use std::time::{Duration, Instant};
    let names = ["job".to_owned()];
    let (db, registrations) = live_fixture("rex", &names)?;
    let source = registrations[0].source.clone();
    let feed = Feed::default();
    let silent = Duration::from_secs(engine_core::limits::SOURCE_SILENT_SECONDS);
    health(&db, "run", reported("job", "connected")?, &feed)?;
    let lapse_at = Instant::now() + silent;
    // A heartbeat (a connected report) after the earlier report moves the deadline.
    std::thread::sleep(Duration::from_millis(20));
    health(&db, "run", reported("job", "connected")?, &feed)?;
    assert_eq!(feed.lapse(lapse_at, silent)?, 0, "a heartbeat did not keep the producer live");
    // A producer that reports STALE itself (a clean stop) is not reconnected by the daemon.
    health(&db, "run", reported("job", "stale")?, &feed)?;
    assert_eq!(feed.lapse(Instant::now() + silent * 2, silent)?, 0, "a reported state lapsed");
    frame(&db, "run", latest("job", 1)?, &feed)?;
    assert_eq!(
        serde_json::to_value(feed.snapshot("run", &source)?)?["health"],
        json!("stale"),
        "a frame overrode the producer's own STALE report"
    );
    Ok(())
}

#[test]
fn separate_connection_registration_fences_outgoing_publisher() -> Result<()> {
    let names = ["job".to_owned()];
    let (mut db, mut registrations) = live_fixture("rex", &names)?;
    let mut first = registrations.remove(0);
    first.connection_id = Some(10);
    let source = first.source.clone();
    let feed = Feed::default();
    let r1 = serde_json::to_value(register(&mut db, "run", first.clone(), &feed)?)?;
    assert_eq!(r1["generation"], json!(1));
    let mut f1 = latest("job", 7)?;
    f1.connection_id = Some(10);
    frame(&db, "run", f1, &feed)?;
    let mut h1 = reported("job", "connected")?;
    h1.connection_id = Some(10);
    health(&db, "run", h1, &feed)?;
    // Same-connection identical retry keeps generation 1, stream rev 7, and connected health.
    let retry = serde_json::to_value(register(&mut db, "run", first, &feed)?)?;
    assert_eq!(retry["generation"], json!(1));
    let snap_retry = serde_json::to_value(feed.snapshot("run", &source)?)?;
    assert_eq!(snap_retry["health"], json!("connected"));
    assert_eq!(snap_retry["streams"]["status"]["revision"], json!(7));
    // Distinct connection advances generation 2 and fences un-fenced frames from connection 10.
    let mut replacement = live_fixture("rex", &names)?.1.remove(0);
    replacement.connection_id = Some(20);
    let r2 = serde_json::to_value(register(&mut db, "run", replacement, &feed)?)?;
    assert_eq!(r2["generation"], json!(2));
    let mut f2 = latest("job", 1)?;
    f2.connection_id = Some(20);
    frame(&db, "run", f2, &feed)?;
    let mut h2 = reported("job", "connected")?;
    h2.connection_id = Some(20);
    health(&db, "run", h2, &feed)?;
    let mut late = latest("job", 8)?;
    late.connection_id = Some(10);
    let refused = frame(&db, "run", late, &feed).err().context("outgoing connection must be fenced")?;
    assert_eq!(refusal_check(&refused), Some("source_generation_eq"));
    let snap_after = serde_json::to_value(feed.snapshot("run", &source)?)?;
    assert_eq!(snap_after["health"], json!("connected"));
    assert_eq!(snap_after["generation"], json!(2));
    assert_eq!(snap_after["streams"]["status"]["revision"], json!(1));
    Ok(())
}

#[test]
fn push_measurement_cursor_never_regresses_or_refreshes_on_replay() -> Result<()> {
    struct Fixture(std::path::PathBuf);

    impl Drop for Fixture {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }

    let fixture = Fixture(std::env::temp_dir().join(format!(
        "source-measurement-{}-{}",
        std::process::id(),
        std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos(),
    )));
    std::fs::create_dir(&fixture.0)?;
    let mut db = crate::journal::open(&fixture.0)?;
    db.execute("INSERT INTO runs VALUES('run')", [])?;
    db.execute("INSERT INTO run_state VALUES('run','active')", [])?;
    let tx = db.transaction()?;
    crate::journal::append_test_fact(&tx, "run", "run.started", 0, json!({}))?;
    tx.commit()?;

    let feed = Feed::default();
    let registration: Registration = serde_json::from_value(json!({
        "source":"measurement", "plugin":"rex", "dialect":"status", "dialect_version":1,
        "schema_ref":"measurement-state", "transport":"push", "bounds":{"max_payload_bytes":1024},
        "facts":{"state":{"type":"object"}}, "streams":{}
    }))?;
    let registered = register(&mut db, "run", registration, &feed)?.into_wire()?;
    let cause = registered["seq"].as_i64().context("registration sequence")?;
    let input = |id, cursor, measured_at, valid_until, value| {
        serde_json::from_value::<SourceFact>(json!({
            "source":"measurement", "dialect":"status", "dialect_version":1,
            "id":id, "kind":"state", "cause":cause,
            "payload":{"measurement":{
                "project":"Northwind", "source_cursor":cursor, "source_time_ms":measured_at,
                "valid_until_ms":valid_until, "value":value
            }}
        }))
    };
    let fresh = input("fresh", 42, 1_000, 2_000, 7)?;
    let first = record(&mut db, "run", fresh.clone(), &feed)?.into_wire()?;
    let seq = first["seq"].as_i64().context("measurement sequence")?;
    let expect_refusal = |result: Result<crate::journal_reply::CommandReply>, check| {
        let error = result.err().context("measurement should have been refused")?;
        let refusal = error.downcast_ref::<Refusal>().context("typed measurement refusal")?;
        assert_eq!(refusal.code, crate::fault::RefusalCode::Domain(Code::SourceIdentityConflict));
        assert_eq!(refusal.failed_check, check);
        Ok::<_, anyhow::Error>(())
    };

    expect_refusal(record(&mut db, "run", input("late", 41, 900, 9_000, 6)?, &feed),
        "source_measurement_cursor_gte")?;
    expect_refusal(record(&mut db, "run", input("conflict", 42, 1_000, 9_000, 8)?, &feed),
        "source_measurement_cursor_immutable")?;
    expect_refusal(record(&mut db, "run", input("fake-heartbeat", 42, 1_100, 9_000, 7)?, &feed),
        "source_measurement_cursor_immutable")?;
    assert_eq!(record(&mut db, "run", fresh.clone(), &feed)?.into_wire()?, first);
    assert_eq!(
        record(&mut db, "run", input("duplicate", 42, 1_000, 2_000, 7)?, &feed)?.into_wire()?,
        first,
    );

    let lookup = SourceLookup { source: fresh.source.clone(), view_id: None };
    let current = serde_json::to_value(snapshot(&db, "run", &lookup)?)?;
    assert_eq!(current["facts"]["state"]["seq"], seq);
    assert_eq!(current["facts"]["state"]["fact"]["payload"]["measurement"]["valid_until_ms"], 2_000);

    let extended = record(&mut db, "run", input("heartbeat", 42, 1_000, 3_000, 7)?, &feed)?.into_wire()?;
    assert_eq!(extended["seq"], seq + 1);
    assert_eq!(
        record(&mut db, "run", input("old-expiry", 42, 1_000, 2_000, 7)?, &feed)?.into_wire()?,
        extended,
    );
    let current = serde_json::to_value(snapshot(&db, "run", &lookup)?)?;
    let measurement = &current["facts"]["state"]["fact"]["payload"]["measurement"];
    assert_eq!(measurement["source_cursor"], 42);
    assert_eq!(measurement["source_time_ms"], 1_000);
    assert_eq!(measurement["valid_until_ms"], 3_000);
    assert_eq!(measurement["value"], 7);

    let mut unrelated = fresh;
    unrelated.id = "ordinary".to_owned();
    unrelated.payload = PluginData::from_serializable(json!({"status": "ready"}))?;
    let ordinary = record(&mut db, "run", unrelated, &feed)?.into_wire()?;
    assert_eq!(ordinary["seq"], seq + 2);
    expect_refusal(record(&mut db, "run", input("still-late", 41, 900, 9_000, 6)?, &feed),
        "source_measurement_cursor_gte")?;
    let next = record(&mut db, "run", input("next", 43, 1_200, 4_000, 9)?, &feed)?.into_wire()?;
    assert_eq!(next["seq"], seq + 3);
    Ok(())
}

/// 09B (qha39): a quiet producer whose retained measurement is still valid is not out of date;
/// once the measurement's own validity has passed, the silence lapse applies (case 04B).
#[tokio::test]
async fn a_quiet_producer_lapses_only_after_its_measurement_expires() -> Result<()> {
    use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
    let names = ["job".to_owned()];
    let (db, registrations) = live_fixture("rex", &names)?;
    let source = registrations[0].source.clone();
    let feed = Feed::default();
    health(&db, "run", reported("job", "connected")?, &feed)?;
    let silent = Duration::from_secs(engine_core::limits::SOURCE_SILENT_SECONDS);
    let later = Instant::now() + silent;
    let now_ms = i64::try_from(SystemTime::now().duration_since(UNIX_EPOCH)?.as_millis())?;
    feed.note_valid_until("run", &source, now_ms + 600_000)?;
    assert_eq!(feed.lapse(later, silent)?, 0, "a measurement valid for 10 minutes went stale after 15 s");
    assert_eq!(serde_json::to_value(feed.snapshot("run", &source)?)?["health"], json!("connected"));
    feed.note_valid_until("run", &source, now_ms - 1)?;
    assert_eq!(feed.lapse(later, silent)?, 1, "an expired measurement from a silent producer stayed live");
    assert_eq!(serde_json::to_value(feed.snapshot("run", &source)?)?["health"], json!("stale"));
    Ok(())
}

/// 06B (qna27): two jobs of one name come back in launch order with their first registration
/// seq, even when the first one wrote last and its id sorts after the second's.
#[test]
fn sources_list_in_launch_order_with_their_first_seq() -> Result<()> {
    let db = Connection::open_in_memory()?;
    db.execute_batch(
        "CREATE TABLE runs(run TEXT PRIMARY KEY);
         CREATE TABLE events(run TEXT,seq INTEGER,kind TEXT,cause INTEGER,payload TEXT,PRIMARY KEY(run,seq));
         CREATE TABLE event_time(run TEXT,seq INTEGER,at TEXT,PRIMARY KEY(run,seq));
         INSERT INTO runs VALUES('run');
         INSERT INTO events VALUES('run',1,'run.started',0,'{}');",
    )?;
    db.execute_batch(SCHEMA)?;
    let schema = json!({"type":"object","properties":{"count":{"type":"integer"}}});
    let body = |name: &str| json!({"source":name,"plugin":"jobs","dialect":"status",
        "dialect_version":1,"schema_ref":"fixture-state","transport":"push",
        "bounds":{"max_payload_bytes":128},
        "facts":{"state":schema},"streams":{"status":{"mode":"latest_value","schema":schema}}}).to_string();
    // The first export (id sorts last) registers at 2, the second at 3; the first re-registers at 5.
    for (seq, name) in [(2, "job-zzz-export"), (3, "job-aaa-export"), (5, "job-zzz-export")] {
        db.execute("INSERT INTO events VALUES('run',?1,'source.registered',1,?2)", rusqlite::params![seq, body(name)])?;
    }
    db.execute("INSERT INTO surface_sources VALUES('run','job-zzz-export',?1,5)", [body("job-zzz-export")])?;
    db.execute("INSERT INTO surface_sources VALUES('run','job-aaa-export',?1,3)", [body("job-aaa-export")])?;
    let listed = serde_json::to_value(index(&db, "run")?)?;
    let order: Vec<(String, i64)> = listed.as_array().context("source list")?.iter()
        .map(|row| (row["source"].as_str().unwrap_or_default().to_owned(), row["registered_seq"].as_i64().unwrap_or(0)))
        .collect();
    assert_eq!(order, [("job-zzz-export".to_owned(), 2), ("job-aaa-export".to_owned(), 3)]);
    Ok(())
}
