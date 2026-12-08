use super::schema::{PluginData, Schema};
use crate::{
    domain_refusal::DomainRefusalCode as Code,
    fault::{CheckValue, Refusal},
    journal::append_explicit,
    run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId},
};
use anyhow::{Result, ensure};
use engine_core::view_state::SourceId;
use rusqlite::{Connection, OptionalExtension, Transaction, TransactionBehavior, params};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

#[path = "source_live.rs"]
mod live;
use live::Health;
pub(crate) use live::{FrameReceipt, LiveSource};
pub(crate) use live::{Feed, FrameRequest, HealthRequest, Notice, NoticeDelivery, SourceReceiver};
pub(super) use live::{frame, health};
pub(crate) use live::watch_liveness; // lane:glyphhealth

pub(super) const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS surface_sources(
    run TEXT NOT NULL REFERENCES runs(run),
    source TEXT NOT NULL,
    registration TEXT NOT NULL,
    seq INTEGER NOT NULL,
    PRIMARY KEY(run,source),
    FOREIGN KEY(run,seq) REFERENCES events(run,seq)
);
CREATE TABLE IF NOT EXISTS surface_fact_operations(
    run TEXT NOT NULL,
    source TEXT NOT NULL,
    operation TEXT NOT NULL,
    seq INTEGER NOT NULL,
    PRIMARY KEY(run,source,operation),
    FOREIGN KEY(run,source) REFERENCES surface_sources(run,source),
    FOREIGN KEY(run,seq) REFERENCES events(run,seq)
);
CREATE TABLE IF NOT EXISTS surface_fact_heads(
    run TEXT NOT NULL,
    source TEXT NOT NULL,
    kind TEXT NOT NULL,
    seq INTEGER NOT NULL,
    PRIMARY KEY(run,source,kind),
    FOREIGN KEY(run,source) REFERENCES surface_sources(run,source),
    FOREIGN KEY(run,seq) REFERENCES events(run,seq)
);
CREATE INDEX IF NOT EXISTS surface_fact_source_seq
    ON surface_fact_operations(run,source,seq);
CREATE VIEW IF NOT EXISTS native_domain_events AS
    SELECT run,seq,cause,json_extract(payload,'$.kind') AS kind,
           json_extract(payload,'$.payload') AS payload
    FROM events WHERE kind='source.fact' AND json_extract(payload,'$.source') GLOB 'native-*';
CREATE INDEX IF NOT EXISTS native_domain_kind ON events(run,json_extract(payload,'$.kind'),seq)
    WHERE kind='source.fact' AND json_extract(payload,'$.source') GLOB 'native-*';";

const SOURCE_COUNT_MAX: u64 = 32;
const SCHEMA_COUNT_MAX: usize = 8;
const REGISTRATION_BYTES_MAX: usize = 12_288;
const PAYLOAD_BYTES_MAX: u32 = 32_768;
const TAIL_BYTES_MAX: u32 = 4_096;

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Transport {
    Push,
    Journal,
}

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
enum Mode {
    LatestValue,
    OffsetAppend,
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
struct Bounds {
    max_payload_bytes: u32,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    max_tail_bytes: Option<u32>,
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
struct Stream {
    mode: Mode,
    schema: Schema,
}

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
enum SourceOperation {
    Status,
}

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
enum SourceApproval {
    Read,
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
struct StatusTool {
    name: String,
    operation: SourceOperation,
    approval: SourceApproval,
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Registration {
    source: SourceId,
    plugin: String,
    dialect: String,
    dialect_version: u32,
    schema_ref: String,
    transport: Transport,
    bounds: Bounds,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    status_tool: Option<StatusTool>,
    facts: BTreeMap<String, Schema>,
    streams: BTreeMap<String, Stream>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    views: Vec<engine_core::view_state::ViewId>,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct SourceFact {
    source: SourceId,
    dialect: String,
    dialect_version: u32,
    id: String,
    kind: String,
    payload: PluginData,
    cause: i64,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct SourceLookup {
    pub(crate) source: SourceId,
    pub(crate) view_id: Option<engine_core::view_state::ViewId>,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct SourceEvents {
    pub(crate) source: SourceId,
    pub(crate) view_id: engine_core::view_state::ViewId,
    pub(crate) after: u64,
    pub(crate) limit: Option<u64>,
}

fn valid_name(name: &str) -> bool {
    !name.is_empty()
        && name.len() <= 96
        && name
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || b"_.-".contains(&byte))
}

impl Registration {
    pub(super) fn built_in(
        plugin: &str,
        dialect: &str,
        facts: BTreeMap<String, Schema>,
    ) -> Result<Self> {
        let source = SourceId::try_from(format!("native-{dialect}"))
            .map_err(|_| anyhow::anyhow!("native_source_identifier"))?;
        Ok(Self {
            source,
            plugin: plugin.into(),
            dialect: dialect.into(),
            dialect_version: 1,
            schema_ref: format!("{dialect}.v1"),
            transport: Transport::Push,
            bounds: Bounds {
                max_payload_bytes: PAYLOAD_BYTES_MAX,
                max_tail_bytes: None,
            },
            status_tool: None,
            facts,
            streams: BTreeMap::new(),
            views: Vec::new(),
        })
    }

    fn validate(&self, run: &str) -> Result<()> {
        let invalid = Code::InvalidSourceRegistration;
        ensure!(
            valid_name(&self.plugin) && valid_name(&self.dialect) && valid_name(&self.schema_ref),
            invalid.required(Some(run), "source_schema_identifiers")
        );
        ensure!(
            self.dialect_version > 0,
            invalid.limit(Some(run), "source_dialect_version_gte", 1, 0)
        );
        if let Some(tool) = &self.status_tool {
            let derived = format!("{}_manage", self.plugin.replace('-', "_"));
            ensure!(
                tool.name == derived && valid_name(&tool.name) && tool.name != "ui_manage",
                invalid.required(Some(run), "source_tool_matches_manifest_plugin")
            );
            let fact = self.facts.get("state");
            let status = self.streams.get("status");
            ensure!(
                (fact.is_some() || status.is_some())
                    && fact.is_none_or(Schema::is_object)
                    && status.is_none_or(
                        |stream| stream.mode == Mode::LatestValue && stream.schema.is_object()
                    ),
                invalid.required(Some(run), "source_tool_status_object")
            );
        }
        ensure!(
            self.views.len() <= 8,
            invalid.limit(Some(run), "source_views_lte", 8, self.views.len() as u64)
        );
        let count = self.facts.len() + self.streams.len();
        ensure!(
            (1..=SCHEMA_COUNT_MAX).contains(&count),
            invalid.range(
                Some(run),
                "source_schema_count",
                1,
                SCHEMA_COUNT_MAX as u64,
                count as u64
            )
        );
        let payload = self.bounds.max_payload_bytes;
        ensure!(
            (1..=PAYLOAD_BYTES_MAX).contains(&payload),
            invalid.range(
                Some(run),
                "source_payload_bytes",
                1,
                u64::from(PAYLOAD_BYTES_MAX),
                u64::from(payload)
            )
        );
        let has_tail = self
            .streams
            .values()
            .any(|stream| stream.mode == Mode::OffsetAppend);
        ensure!(
            if has_tail {
                self.bounds
                    .max_tail_bytes
                    .is_some_and(|tail| (1..=TAIL_BYTES_MAX).contains(&tail))
            } else {
                self.bounds.max_tail_bytes.is_none()
            },
            invalid.required(Some(run), "offset_append_tail_byte_bound")
        );
        ensure!(
            self.facts
                .iter()
                .all(|(kind, schema)| valid_name(kind) && schema.valid())
                && self.streams.iter().all(|(name, stream)| {
                    valid_name(name)
                        && stream.schema.valid()
                        && (stream.mode != Mode::OffsetAppend || stream.schema.accepts_append())
                }),
            invalid.required(Some(run), "bounded_source_schema")
        );
        Ok(())
    }

    fn metadata(&self) -> FactMetadata<'_> {
        FactMetadata {
            actor: ActorRef::Plugin(&self.plugin),
            cause: CauseRef::System("plugin_source_command"),
            subject: SubjectId::Source(self.source.as_str()),
            turn: None,
            kind_version: 1,
        }
    }

    fn payload(&self, run: &str, schema: &Schema, value: &PluginData) -> Result<()> {
        let bytes = value.wire_bytes();
        let limit = u64::from(self.bounds.max_payload_bytes);
        ensure!(
            bytes <= limit,
            Code::SourcePayloadLimit.limit(Some(run), "source_payload_bytes_lte", limit, bytes)
        );
        ensure!(
            value.bounded(),
            Code::InvalidSourcePayload.required(Some(run), "bounded_source_payload_shape")
        );
        ensure!(
            schema.accepts(value),
            Code::InvalidSourcePayload.check(
                Some(run),
                "source_payload_matches_schema",
                CheckValue::Text(self.schema_ref.clone()),
                CheckValue::Flag(false)
            )
        );
        Ok(())
    }
}

/// Receipt for an accepted source registration or fact.
#[derive(Serialize)]
pub(crate) struct SourceReceipt {
    source: SourceId,
    seq: i64,
}

pub(super) fn register(
    db: &mut Connection,
    run: &str,
    registration: Registration,
    feed: &Feed,
) -> Result<crate::journal_reply::CommandReply> {
    ensure!(
        !registration.source.as_str().starts_with("native-")
            && registration.transport == Transport::Push,
        Code::InvalidSourceRegistration.required(Some(run), "external_source_namespace")
    );
    crate::edition::require_source_plugin(run, &registration.plugin)?;
    let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let seq = register_source(&tx, run, &registration, 1)?;
    tx.commit()?;
    // A plugin registers on every start, so this is the restart boundary.
    feed.reset(run, &registration)?;
    Ok(SourceReceipt {
        source: registration.source,
        seq,
    }
    .into())
}

fn register_source(
    tx: &Transaction<'_>,
    run: &str,
    registration: &Registration,
    cause: i64,
) -> Result<i64> {
    registration.validate(run)?;
    let body = serde_json::to_string(&registration)?;
    let bytes = body.len();
    ensure!(
        bytes <= REGISTRATION_BYTES_MAX,
        Code::InvalidSourceRegistration.limit(
            Some(run),
            "source_registration_bytes_lte",
            REGISTRATION_BYTES_MAX as u64,
            bytes as u64,
        )
    );
    if let Some((old, seq)) = raw(tx, run, &registration.source)? {
        let mut previous: Registration = serde_json::from_str(&old)?;
        let upgrade = previous.views.is_empty() && !registration.views.is_empty();
        if upgrade {
            previous.views.clone_from(&registration.views);
        }
        let mut incoming = registration.clone();
        if incoming.views.is_empty() {
            incoming.views.clone_from(&previous.views);
        }
        ensure!(
            incoming == previous,
            Code::SourceIdentityConflict.required(Some(run), "source_registration_immutable")
        );
        if !upgrade {
            return Ok(seq);
        }
        let declared = append_explicit(
            tx, run, "source.registered", cause, registration, registration.metadata(),
        )?;
        tx.execute(
            "UPDATE surface_sources SET registration=?1,seq=?2 WHERE run=?3 AND source=?4",
            params![body, declared, run, registration.source.as_str()],
        )?;
        return Ok(declared);
    }
    let count: u64 = tx.query_row(
        "SELECT count(*) FROM surface_sources WHERE run=? AND source NOT GLOB 'native-*'",
        [run],
        |row| row.get(0),
    )?;
    ensure!(
        registration.source.as_str().starts_with("native-") || count < SOURCE_COUNT_MAX,
        Code::SourceRegistryLimit.limit(
            Some(run),
            "registered_sources_lt",
            SOURCE_COUNT_MAX,
            count
        )
    );
    let seq = append_explicit(
        tx,
        run,
        "source.registered",
        cause,
        serde_json::to_value(registration)?,
        registration.metadata(),
    )?;
    tx.execute(
        "INSERT INTO surface_sources(run,source,registration,seq) VALUES(?,?,?,?)",
        params![run, registration.source.as_str(), body, seq],
    )?;
    Ok(seq)
}

fn raw(db: &Connection, run: &str, source: &SourceId) -> Result<Option<(String, i64)>> {
    Ok(db
        .query_row(
            "SELECT registration,seq FROM surface_sources WHERE run=? AND source=?",
            params![run, source.as_str()],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?)
}

fn get(db: &Connection, run: &str, source: &SourceId) -> Result<Registration> {
    let (body, _) = raw(db, run, source)?.ok_or_else(|| {
        Code::UnknownSource.check(
            Some(run),
            "source_registered",
            CheckValue::Flag(true),
            CheckValue::Text(source.as_str().into()),
        )
    })?;
    Ok(serde_json::from_str(&body)?)
}

fn check_dialect(
    run: &str,
    registration: &Registration,
    dialect: &str,
    version: u32,
) -> Result<()> {
    if registration.dialect != dialect || registration.dialect_version != version {
        let expected = format!(
            "{}/{}:{}@{}",
            registration.plugin,
            registration.source.as_str(),
            registration.dialect,
            registration.dialect_version
        );
        let actual = if valid_name(dialect) {
            format!("{dialect}@{version}")
        } else {
            format!("<invalid>@{version}")
        };
        return Err(Code::SourceDialectMismatch
            .check(
                Some(run),
                "source_dialect_eq",
                CheckValue::Text(expected),
                CheckValue::Text(actual),
            )
            .into());
    }
    Ok(())
}

pub(super) fn record(
    db: &mut Connection,
    run: &str,
    fact: SourceFact,
    feed: &Feed,
) -> Result<crate::journal_reply::CommandReply> {
    ensure!(
        !fact.source.as_str().starts_with("native-"),
        Code::InvalidSourcePayload.required(Some(run), "external_source_namespace")
    );
    let registration = get(db, run, &fact.source)?;
    check_dialect(run, &registration, &fact.dialect, fact.dialect_version)?;
    ensure!(
        valid_name(&fact.id),
        Code::InvalidSourcePayload.required(Some(run), "source_fact_id")
    );
    let validation = match registration.facts.get(&fact.kind) {
        Some(schema) => registration.payload(run, schema, &fact.payload),
        None => Err(Code::InvalidSourcePayload
            .required(Some(run), "source_fact_kind_registered")
            .into()),
    };
    if let Err(error) = validation {
        if let Some(refusal) = error.downcast_ref::<Refusal>() {
            feed.degrade(run, &registration, Health::Error, refusal)?;
        }
        return Err(error);
    }
    let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let seq = record_fact(&tx, run, &registration, &fact, None)?;
    tx.commit()?;
    Ok(SourceReceipt {
        source: fact.source,
        seq,
    }
    .into())
}

fn record_fact(
    tx: &Transaction,
    run: &str,
    registration: &Registration,
    fact: &SourceFact,
    native: Option<FactMetadata<'_>>,
) -> Result<i64> {
    let previous: Option<(i64, i64, String)> = tx
        .query_row(
            "SELECT e.seq,e.cause,e.payload FROM surface_fact_operations o
         JOIN events e ON e.run=o.run AND e.seq=o.seq
         WHERE o.run=? AND o.source=? AND o.operation=?",
            params![run, fact.source.as_str(), fact.id],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
        )
        .optional()?;
    let payload = FactEnvelope {
        source: fact.source.clone(),
        plugin: registration.plugin.clone(),
        id: fact.id.clone(),
        dialect: fact.dialect.clone(),
        dialect_version: fact.dialect_version,
        kind: fact.kind.clone(),
        payload: fact.payload.clone(),
    };
    let seq = if let Some((seq, cause, body)) = previous {
        ensure!(
            fact.cause == cause && payload == serde_json::from_str::<FactEnvelope>(&body)?,
            Code::SourceIdentityConflict.required(Some(run), "source_fact_operation_immutable")
        );
        seq
    } else {
        let registered_seq: i64 = tx.query_row(
            "SELECT seq FROM surface_sources WHERE run=? AND source=?",
            params![run, fact.source.as_str()],
            |row| row.get(0),
        )?;
        ensure!(
            native.is_some() || fact.cause >= registered_seq,
            Code::InvalidCause.signed(
                Some(run),
                "source_fact_cause_gte_registration",
                registered_seq,
                fact.cause
            )
        );
        let seq = append_explicit(
            tx,
            run,
            "source.fact",
            fact.cause,
            serde_json::to_value(payload)?,
            native.unwrap_or_else(|| registration.metadata()),
        )?;
        tx.execute(
            "INSERT INTO surface_fact_operations(run,source,operation,seq) VALUES(?,?,?,?)",
            params![run, fact.source.as_str(), fact.id, seq],
        )?;
        tx.execute(
            "INSERT INTO surface_fact_heads(run,source,kind,seq) VALUES(?,?,?,?)
             ON CONFLICT(run,source,kind) DO UPDATE SET seq=excluded.seq",
            params![run, fact.source.as_str(), fact.kind, seq],
        )?;
        seq
    };
    Ok(seq)
}

pub(super) struct NativeFact<'a, P> {
    pub(crate) cause: i64,
    pub(crate) id: &'a str,
    pub(crate) kind: &'a str,
    pub(crate) payload: P,
    pub(crate) actor: ActorRef<'a>,
    pub(crate) cause_ref: CauseRef<'a>,
    pub(crate) turn: Option<&'a str>,
}

pub(super) fn record_native(
    tx: &Transaction<'_>,
    run: &str,
    registration: &Registration,
    fact: NativeFact<'_, impl Serialize>,
) -> Result<i64> {
    let schema = registration.facts.get(fact.kind).ok_or_else(|| {
        Code::InvalidSourcePayload.required(Some(run), "native_fact_kind_registered")
    })?;
    let payload = PluginData::from_serializable(fact.payload)?;
    registration.payload(run, schema, &payload)?;
    if raw(tx, run, &registration.source)?.is_none() {
        register_source(tx, run, registration, fact.cause)?;
    }
    let authority = FactMetadata {
        actor: fact.actor,
        cause: fact.cause_ref,
        subject: SubjectId::Source(registration.source.as_str()),
        turn: fact.turn,
        kind_version: 1,
    };
    let record = SourceFact {
        source: registration.source.clone(),
        dialect: registration.dialect.clone(),
        dialect_version: registration.dialect_version,
        id: fact.id.into(),
        kind: fact.kind.into(),
        payload,
        cause: fact.cause,
    };
    record_fact(tx, run, registration, &record, Some(authority))
}

#[derive(Serialize)]
struct SourceSummary {
    source: SourceId,
    plugin: String,
    dialect: String,
    dialect_version: u32,
    schema_ref: String,
}

pub(crate) fn index(db: &Connection, run: &str) -> Result<Vec<impl Serialize>> {
    let mut summaries = Vec::new();
    for registration in registered(db, run)? {
        let Registration {
            source,
            plugin,
            dialect,
            dialect_version,
            schema_ref,
            ..
        } = registration;
        summaries.push(SourceSummary {
            source,
            plugin,
            dialect,
            dialect_version,
            schema_ref,
        });
    }
    Ok(summaries)
}

fn registered(db: &Connection, run: &str) -> Result<Vec<Registration>> {
    // Receipt-bound journal sources hydrate directly from the bounded pin
    // projection. They do not participate in attach.
    let mut query = db.prepare_cached(
        "SELECT registration FROM surface_sources
         WHERE run=? AND json_extract(registration,'$.transport')='push' ORDER BY source",
    )?;
    let mut rows = query.query([run])?;
    let mut registrations = Vec::new();
    while let Some(row) = rows.next()? {
        let body: String = row.get(0)?;
        registrations.push(serde_json::from_str(&body)?);
    }
    Ok(registrations)
}

pub(super) fn snapshot(
    db: &Connection,
    run: &str,
    lookup: &SourceLookup,
) -> Result<SourceSnapshot> {
    let registration = get(db, run, &lookup.source)?;
    project_snapshot(db, run, registration)
}

fn project_snapshot(
    db: &Connection,
    run: &str,
    registration: Registration,
) -> Result<SourceSnapshot> {
    let mut query = db.prepare(
        "SELECT f.kind,e.seq,e.payload FROM surface_fact_heads f
         JOIN events e ON e.run=f.run AND e.seq=f.seq WHERE f.run=? AND f.source=? ORDER BY e.seq",
    )?;
    let mut rows = query.query(params![run, registration.source.as_str()])?;
    let mut facts = BTreeMap::new();
    while let Some(row) = rows.next()? {
        let kind: String = row.get(0)?;
        let seq: u64 = row.get(1)?;
        let fact = serde_json::from_str(&row.get::<_, String>(2)?)?;
        facts.insert(kind, FactHead { seq, fact });
    }
    let cursor = crate::stream::source_head(db, run, registration.source.as_str())?;
    Ok(SourceSnapshot {
        registration,
        cursor,
        facts,
    })
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
struct FactEnvelope {
    source: SourceId,
    plugin: String,
    id: String,
    dialect: String,
    dialect_version: u32,
    kind: String,
    payload: PluginData,
}

#[derive(Serialize)]
struct FactHead {
    seq: u64,
    fact: FactEnvelope,
}

#[derive(Serialize)]
pub(super) struct SourceSnapshot {
    registration: Registration,
    cursor: u64,
    facts: BTreeMap<String, FactHead>,
}

impl SourceSnapshot {
    pub(super) fn plugin(&self) -> &str {
        &self.registration.plugin
    }

    pub(crate) fn transport(&self) -> Transport {
        self.registration.transport
    }
}

#[cfg(test)]
#[path = "source_tests.rs"]
mod tests;
