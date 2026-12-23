//! Typed metadata for durable facts and the run, provider, and viewer vocabulary.

use anyhow::Result;
use rusqlite::{Transaction, params};
use serde::{Serialize, Serializer, ser::SerializeStruct};

pub(crate) const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS fact_metadata(
    run TEXT NOT NULL,
    seq INTEGER NOT NULL,
    kind_version INTEGER NOT NULL CHECK(kind_version > 0),
    actor TEXT NOT NULL,
    turn TEXT,
    subject TEXT NOT NULL,
    cause TEXT NOT NULL,
    PRIMARY KEY(run,seq),
    FOREIGN KEY(run,seq) REFERENCES events(run,seq)
);";

#[derive(Serialize)]
#[serde(tag = "kind", content = "id", rename_all = "snake_case")]
#[allow(dead_code)] // Variants shared by fact writers migrating to the v2 envelope.
pub(crate) enum ActorRef<'a> {
    Owner,
    Engine,
    Agent(&'a str),
    Provider(&'a str),
    Plugin(&'a str),
}

#[allow(dead_code)] // Variants shared by fact writers migrating to the v2 envelope.
pub(crate) enum CauseRef<'a> {
    Input(&'a str),
    Turn(&'a str),
    Tool(&'a str),
    Effect(&'a str),
    Node(&'a str),
    System(&'a str),
}

impl Serialize for CauseRef<'_> {
    fn serialize<S: Serializer>(&self, serializer: S) -> std::result::Result<S::Ok, S::Error> {
        let (kind, field, value) = match self {
            Self::Input(id) => ("input", "id", id),
            Self::Turn(id) => ("turn", "id", id),
            Self::Tool(id) => ("tool", "id", id),
            Self::Effect(id) => ("effect", "id", id),
            Self::Node(id) => ("node", "id", id),
            Self::System(reason) => ("system", "reason", reason),
        };
        let mut record = serializer.serialize_struct("Cause", 2)?;
        record.serialize_field("kind", kind)?;
        record.serialize_field(field, value)?;
        record.end()
    }
}

#[derive(Serialize)]
#[serde(tag = "kind", content = "id", rename_all = "snake_case")]
#[allow(dead_code)] // Variants shared by fact writers migrating to the v2 envelope.
pub(crate) enum SubjectId<'a> {
    Run(&'a str),
    Input(&'a str),
    Turn(&'a str),
    Tool(&'a str),
    Effect(&'a str),
    Node(&'a str),
    Provider(&'a str),
    Viewer(&'a str),
    Source(&'a str),
    Message(&'a str),
    Config(&'a str),
    Approval(&'a str),
    Artifact(&'a str),
    Wake(&'a str),
    Job(&'a str),
    Machine(&'a str),
}

pub(crate) struct FactMetadata<'a> {
    pub(crate) actor: ActorRef<'a>,
    pub(crate) cause: CauseRef<'a>,
    pub(crate) subject: SubjectId<'a>,
    pub(crate) turn: Option<&'a str>,
    pub(crate) kind_version: u16,
}

impl FactMetadata<'_> {
    pub(crate) fn insert(&self, tx: &Transaction, run: &str, seq: i64) -> Result<()> {
        tx.execute(
            "INSERT INTO fact_metadata VALUES(?,?,?,?,?,?,?)",
            params![
                run,
                seq,
                self.kind_version,
                serde_json::to_string(&self.actor)?,
                self.turn,
                serde_json::to_string(&self.subject)?,
                serde_json::to_string(&self.cause)?
            ],
        )?;
        Ok(())
    }

    pub(crate) fn actor_label(&self) -> &str {
        match self.actor {
            ActorRef::Owner => "owner",
            ActorRef::Engine => "engine",
            ActorRef::Agent(id) | ActorRef::Provider(id) | ActorRef::Plugin(id) => id,
        }
    }
}

pub(crate) const RUN_STARTED: &str = "run.started";
pub(crate) const RUN_FINISHED: &str = "run.finished";
pub(crate) const PROVIDER_PAUSED: &str = "provider.paused";
pub(crate) const PROVIDER_RESUMED: &str = "provider.resumed";
pub(crate) const VIEWER_GRANTED: &str = "viewer.granted";
pub(crate) const VIEWER_REVOKED: &str = "viewer.revoked";

#[derive(Clone, Copy, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum RunOutcome {
    Completed,
    Cancelled,
}
