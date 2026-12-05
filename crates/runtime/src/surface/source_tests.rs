use super::*;
use serde_json::json;

#[tokio::test]
async fn source_status_frames_project_live_state() -> Result<()> {
    let db = Connection::open_in_memory()?;
    db.execute_batch(
        "CREATE TABLE runs(run TEXT PRIMARY KEY);
         CREATE TABLE events(run TEXT,seq INTEGER,kind TEXT,cause INTEGER,payload TEXT,PRIMARY KEY(run,seq));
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
        [json!({"payload":{"count":1,"label":"durable"}}).to_string()],
    )?;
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
        json!({"source":"job","stream":"status","state":{
            "mode":"latest_value","revision":3,"payload":{"count":2}
        }}),
    );
    assert!(feed.delivery(subscriber.receive().await?)?.is_none());
    assert_eq!(
        projected_source(feed.delivery(subscriber.receive().await?)?)?,
        Some(
            json!({"kind":"source.frame","run":"run","source":"job","plugin":"fixture",
            "dialect":"status","dialect_version":1,"stream":"status","frame":{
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
            "dialect":"status","dialect_version":1,"state":"connected","refusal":null}),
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
