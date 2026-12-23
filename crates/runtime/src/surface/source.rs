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
#[path = "source_measurement.rs"]
mod measurement;
#[path = "source_standing.rs"]
mod standing;
use live::Health;
pub(super) use standing::{Shown, Standing};
use standing::Record;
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
CREATE TABLE IF NOT EXISTS surface_measurement_heads(
    run TEXT NOT NULL,
    source TEXT NOT NULL,
    seq INTEGER NOT NULL,
    PRIMARY KEY(run,source),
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
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub(crate) claim_epoch: bool,
    #[serde(skip)]
    pub(crate) connection_id: Option<u64>,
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
    pub(super) fn research_scores() -> Result<Self> {
        let mut registration = Self::workspace_score()?;
        registration.source = SourceId::try_from(super::native::RESEARCH_SCORES.to_owned())
            .map_err(|_| anyhow::anyhow!("research_score_identifier"))?;
        Ok(registration)
    }

    pub(super) fn workspace_score() -> Result<Self> {
        use super::schema::JsonType::{Array, Integer, String as Text};

        let score = Schema::object(&[
            ("run", Text),
            ("status", Text),
            ("planned", Integer),
            ("ended", Integer),
            ("judged", Integer),
            ("queued", Integer),
            ("running", Integer),
            ("metrics", Array),
        ])
        .closed();
        let mut registration =
            Self::built_in("glyph", "glyph-state", BTreeMap::from([("state".into(), score)]))?;
        registration.source = SourceId::try_from(super::native::WORKSPACE_SCORE_SOURCE.to_owned())
            .map_err(|_| anyhow::anyhow!("native_source_identifier"))?;
        registration.dialect_version = 2;
        registration.schema_ref = "glyph-state-v2".into();
        registration.transport = Transport::Journal;
        registration.views = vec!["glyph-status"
            .to_owned()
            .try_into()
            .map_err(|_| anyhow::anyhow!("native_view_identifier"))?];
        Ok(registration)
    }

    pub(super) fn script_launch(stream: &str) -> Result<Self> {
        use super::schema::JsonType::{Integer, Object, String as Text};

        let launch = Schema::object(&[
            ("effect", Text),
            ("operation_id", Text),
            ("run_id", Text),
            ("stream", Text),
            ("status", Text),
            ("window_ms", Integer),
        ])
        .closed();
        let event = Schema::object(&[
            ("source", Text),
            ("kind", Text),
            ("ids", Object),
            ("values", Object),
            ("observed_at", Integer),
        ])
        .closed();
        let source = SourceId::try_from(stream.to_owned())
            .map_err(|_| anyhow::anyhow!("script_launch_source_identifier"))?;
        Ok(Self {
            source,
            plugin: "glyph".into(),
            dialect: super::native::SCRIPT_LAUNCH_DIALECT.into(),
            dialect_version: 1,
            schema_ref: format!("{}.v1", super::native::SCRIPT_LAUNCH_DIALECT),
            transport: Transport::Journal,
            bounds: Bounds {
                max_payload_bytes: PAYLOAD_BYTES_MAX,
                max_tail_bytes: None,
            },
            status_tool: None,
            facts: BTreeMap::from([("launch".into(), launch), ("event".into(), event)]),
            streams: BTreeMap::new(),
            views: vec!["glyph-job"
                .to_owned()
                .try_into()
                .map_err(|_| anyhow::anyhow!("script_launch_view_identifier"))?],
            claim_epoch: false,
            connection_id: None,
        })
    }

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
            claim_epoch: false,
            connection_id: None,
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
    #[serde(skip_serializing_if = "Option::is_none")]
    generation: Option<u64>,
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
    if registration.plugin == "paired-review" {
        ensure!(
            registration.dialect == "paired-review-state"
                && registration.dialect_version == 1
                && registration.schema_ref == "paired-review-v1"
                && registration.status_tool.is_none()
                && registration.bounds.max_payload_bytes == 4096
                && registration.bounds.max_tail_bytes.is_none()
                && registration.facts.len() == 1
                && registration.facts.contains_key("state")
                && registration.streams.len() == 1
                && registration.streams.get("status").is_some_and(|stream| stream.mode == Mode::LatestValue)
                && registration.views.len() == 1
                && registration.views[0].as_str() == "paired-review-summary",
            Code::InvalidSourceRegistration.required(Some(run), "downloaded_pack_contract")
        );
    }
    let claim_epoch = registration.claim_epoch;
    let connection_id = registration.connection_id;
    let mut stored = registration;
    stored.claim_epoch = false;
    stored.connection_id = None;
    let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let (seq, created) = register_source(&tx, run, &stored, 1)?;
    tx.commit()?;
    // Identical same-connection retry preserves live streams, tail, and health (item 3.4);
    // explicit `claim_epoch` or a distinct IPC connection claims the next generation (item 3.5).
    let record = Record::read(db, run, &stored.source)?;
    let generation =
        feed.sync_registration_for_connection(run, &stored, !created && claim_epoch, connection_id, record)?;
    Ok(SourceReceipt {
        source: stored.source,
        seq,
        generation: Some(generation),
    }
    .into())
}

pub(super) fn ensure_registered(
    tx: &Transaction<'_>,
    run: &str,
    registration: &Registration,
    cause: i64,
) -> Result<(i64, bool)> {
    register_source(tx, run, registration, cause)
}

pub(super) fn registered_dialect(db: &Connection, run: &str, source: &str) -> Result<Option<String>> {
    let raw: Option<String> = db
        .query_row(
            "SELECT registration FROM surface_sources WHERE run=?1 AND source=?2",
            params![run, source],
            |row| row.get(0),
        )
        .optional()?;
    let Some(raw) = raw else {
        return Ok(None);
    };
    #[derive(Deserialize)]
    struct Header {
        dialect: String,
    }
    Ok(serde_json::from_str::<Header>(&raw).ok().map(|header| header.dialect))
}

fn register_source(
    tx: &Transaction<'_>,
    run: &str,
    registration: &Registration,
    cause: i64,
) -> Result<(i64, bool)> {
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
        incoming.claim_epoch = previous.claim_epoch;
        incoming.connection_id = previous.connection_id;
        if incoming.views.is_empty() {
            incoming.views.clone_from(&previous.views);
        }
        ensure!(
            incoming == previous,
            Code::SourceIdentityConflict.required(Some(run), "source_registration_immutable")
        );
        if !upgrade {
            return Ok((seq, false));
        }
        let declared = append_explicit(
            tx, run, "source.registered", cause, registration, registration.metadata(),
        )?;
        tx.execute(
            "UPDATE surface_sources SET registration=?1,seq=?2 WHERE run=?3 AND source=?4",
            params![body, declared, run, registration.source.as_str()],
        )?;
        return Ok((declared, false));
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
    Ok((seq, true))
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
            feed.degrade(run, &registration, Health::Error, refusal, Record::read(db, run, &fact.source)?)?;
        }
        return Err(error);
    }
    let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let seq = record_fact(&tx, run, &registration, &fact, None)?;
    tx.commit()?;
    if registration.transport == Transport::Push && fact.kind == "state"
        && let Some(until) = measurement::valid_until(run, &fact.payload)
    {
        feed.note_valid_until(run, &fact.source, until)?;
    }
    feed.recorded(run, &registration, Record::read(db, run, &fact.source)?)?;
    Ok(SourceReceipt {
        source: fact.source,
        seq,
        generation: None,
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
        let measurement = if registration.transport == Transport::Push && fact.kind == "state" {
            measurement::admit(tx, run, fact)?
        } else {
            measurement::Admission::Untracked
        };
        if let measurement::Admission::Replay { seq } = measurement {
            return Ok(seq);
        }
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
        if let measurement::Admission::Advance = measurement {
            measurement::advance(tx, run, fact.source.as_str(), seq)?;
        }
        if registration.plugin == "glyph" && fact.kind == "state" {
            paired_evidence_ready(tx, run, fact.source.as_str(), seq, registration)?;
        }
        tx.execute(
            "INSERT INTO surface_fact_heads(run,source,kind,seq) VALUES(?,?,?,?)
             ON CONFLICT(run,source,kind) DO UPDATE SET seq=excluded.seq",
            params![run, fact.source.as_str(), fact.kind, seq],
        )?;
        seq
    };
    Ok(seq)
}

/// Signal a new paired result, criterion revision re-evaluation, or withdrawal while the head
/// still points at its predecessor. General status and heartbeat changes do not wake a reviewer.
/// The signal, obsolete queued paired advice fencing, and triggering write commit together.
fn paired_evidence_ready(
    tx: &Transaction, run: &str, source: &str, seq: i64, registration: &Registration,
) -> Result<()> {
    if let Some(payload) = super::paired::paired_signal_payload(tx, run, source, seq)? {
        let signal_seq = append_explicit(
            tx, run, super::paired::PAIRED_EVIDENCE_KIND, seq, payload, registration.metadata(),
        )?;
        crate::review_handoff::supersede_paired_inbox(tx, run, source, signal_seq)?;
    }
    Ok(())
}

/// Re-evaluate paired evidence against `source`'s latest durable `state` fact inside a committed
/// layout transaction whenever mounted owner review criteria change during a quiet interval.
pub(super) fn reevaluate_paired_evidence(
    tx: &Transaction<'_>,
    run: &str,
    source: &str,
) -> Result<()> {
    let raw_registration: Option<String> = tx
        .query_row(
            "SELECT registration FROM surface_sources
             WHERE run=?1 AND source=?2 AND json_valid(registration)
               AND json_extract(registration,'$.plugin')='glyph'",
            params![run, source],
            |row| row.get(0),
        )
        .optional()?;
    let Some(body) = raw_registration else {
        return Ok(());
    };
    let head_seq: Option<i64> = tx
        .query_row(
            "SELECT seq FROM surface_fact_heads WHERE run=?1 AND source=?2 AND kind='state'",
            params![run, source],
            |row| row.get(0),
        )
        .optional()?;
    let Some(seq) = head_seq else {
        return Ok(());
    };
    let registration: Registration = serde_json::from_str(&body)?;
    paired_evidence_ready(tx, run, source, seq, &registration)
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
    /// The source's first `source.registered` seq: launch order, stable across reattach and
    /// re-registration, so a client can number same-named jobs (06B).
    registered_seq: i64,
}

pub(crate) fn index(db: &Connection, run: &str) -> Result<Vec<impl Serialize>> {
    let mut summaries = Vec::new();
    for (registration, registered_seq) in registered(db, run)? {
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
            registered_seq,
        });
    }
    Ok(summaries)
}

fn registered(db: &Connection, run: &str) -> Result<Vec<(Registration, i64)>> {
    // Receipt-bound journal sources hydrate through their pins. The single
    // workspace score board also appears beside other views, so attach includes it.
    // Launch order (first registration), never id order: same-named jobs keep their numbers.
    let mut query = db.prepare_cached(
        "SELECT s.registration,coalesce((SELECT min(e.seq) FROM events e WHERE e.run=s.run
                  AND e.kind='source.registered' AND json_extract(e.payload,'$.source')=s.source),s.seq) AS first
         FROM surface_sources s
         WHERE s.run=? AND (json_extract(s.registration,'$.transport')='push' OR s.source=?)
         ORDER BY first,s.source",
    )?;
    let mut rows = query.query(params![run, super::native::WORKSPACE_SCORE_SOURCE])?;
    let mut registrations = Vec::new();
    while let Some(row) = rows.next()? {
        let body: String = row.get(0)?;
        registrations.push((serde_json::from_str(&body)?, row.get(1)?));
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
    let mut unreadable_facts = Vec::new();
    while let Some(row) = rows.next()? {
        let kind: String = row.get(0)?;
        let seq: u64 = row.get(1)?;
        match serde_json::from_str(&row.get::<_, String>(2)?) {
            Ok(fact) => drop(facts.insert(kind, FactHead { seq, fact })),
            Err(_) => unreadable_facts.push(kind),
        }
    }
    let record = Record::read(db, run, &registration.source)?;
    let cursor = crate::stream::source_head(db, run, registration.source.as_str())?;
    Ok(SourceSnapshot {
        registration,
        cursor,
        facts,
        unreadable_facts,
        record,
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
    /// Kinds whose latest fact the journal holds but this build cannot read.
    #[serde(skip_serializing_if = "Vec::is_empty")]
    unreadable_facts: Vec<String>,
    #[serde(skip)]
    record: Record,
}

impl SourceSnapshot {
    /// The source's live state and the one state every reader shows for it.
    pub(super) fn live(&self, run: &str, feed: &Feed) -> Result<(super::LiveState, Shown)> {
        let now_ms = super::retained_measurement::now_ms()?;
        Ok(match self.registration.transport {
            Transport::Journal => (
                super::LiveState::Journal { health: "connected", streams: BTreeMap::new() },
                self.record.shown(Health::Connected, false, now_ms),
            ),
            Transport::Push => {
                let (live, shown) = feed.standing(run, &self.registration.source, &self.record, now_ms)?;
                (super::LiveState::Push(live), shown)
            }
        })
    }

    pub(super) fn plugin(&self) -> &str {
        &self.registration.plugin
    }
}

#[cfg(test)]
#[path = "source_tests.rs"]
mod tests;
