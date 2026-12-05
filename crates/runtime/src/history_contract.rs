//! Engine v2 history data exchanged by snapshot and the durable push stream.

use schemars::JsonSchema;
use serde::{Deserialize, Deserializer, Serialize, Serializer};

/// Heterogeneous descriptors carried through the public history wire.
#[derive(Clone, Debug, PartialEq)]
pub(crate) struct WireValue(
    #[expect(
        clippy::disallowed_types,
        reason = "store opaque history descriptors without projecting them into domain state"
    )]
    serde_json::Value,
);

impl<'de> Deserialize<'de> for WireValue {
    #[expect(
        clippy::disallowed_types,
        reason = "decode opaque JSON at the history wire boundary"
    )]
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        serde_json::Value::deserialize(deserializer).map(Self)
    }
}

impl Serialize for WireValue {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        self.0.serialize(serializer)
    }
}

#[expect(
    clippy::disallowed_types,
    reason = "export the existing any-JSON descriptor schema without introducing a wrapper schema"
)]
impl JsonSchema for WireValue {
    fn is_referenceable() -> bool {
        serde_json::Value::is_referenceable()
    }

    fn schema_name() -> String {
        serde_json::Value::schema_name()
    }

    fn schema_id() -> std::borrow::Cow<'static, str> {
        serde_json::Value::schema_id()
    }

    fn json_schema(generator: &mut schemars::r#gen::SchemaGenerator) -> schemars::schema::Schema {
        serde_json::Value::json_schema(generator)
    }
}

impl WireValue {
    pub(crate) fn decode<'de, T: Deserialize<'de>>(&'de self) -> serde_json::Result<T> {
        T::deserialize(&self.0)
    }

    pub(crate) fn as_str(&self) -> Option<&str> {
        self.0.as_str()
    }

    pub(crate) fn as_u64(&self) -> Option<u64> {
        self.0.as_u64()
    }
}

#[derive(Clone, Copy, Debug, Deserialize, JsonSchema, Serialize, PartialEq, Eq)]
pub(crate) enum HistorySchema {
    #[serde(rename = "synth-code.v2")]
    V2,
}

#[derive(Clone, Debug, Deserialize, JsonSchema, Serialize, PartialEq, Eq)]
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
pub(crate) enum InputPart {
    Text { text: String },
    Blob { sha256: String, bytes: u64 },
}

#[derive(Clone, Debug, Deserialize, JsonSchema, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub(crate) struct BlobRef {
    pub(crate) sha256: String,
    pub(crate) bytes: u64,
}

#[derive(Clone, Debug, Deserialize, JsonSchema, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum MessagePhase {
    Commentary,
    Final,
}

#[derive(Clone, Debug, Deserialize, JsonSchema, Serialize, PartialEq)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub(crate) enum Block {
    Input {
        id: String,
        target: String,
        parts: Vec<InputPart>,
    },
    Message {
        turn: String,
        message_id: String,
        index: u64,
        phase: MessagePhase,
        #[serde(skip_serializing_if = "Option::is_none")]
        text: Option<String>,
        #[serde(skip_serializing_if = "Option::is_none")]
        text_ref: Option<BlobRef>,
        role: String,
        stream_final: bool,
    },
    Tool {
        turn: String,
        tool_id: String,
        tool_kind: String,
        target: String,
        actions: Vec<WireValue>,
        parent_tool_id: Option<String>,
        finish: Option<WireValue>,
    },
    Reasoning {
        turn: String,
        item: String,
        #[serde(skip_serializing_if = "Option::is_none")]
        text: Option<String>,
        #[serde(skip_serializing_if = "Option::is_none")]
        text_ref: Option<BlobRef>,
    },
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
pub(crate) struct TranscriptRow {
    pub(crate) seq: u64,
    #[serde(flatten)]
    pub(crate) block: Block,
}

impl JsonSchema for TranscriptRow {
    fn schema_name() -> String {
        "TranscriptRow".to_owned()
    }

    fn json_schema(generator: &mut schemars::r#gen::SchemaGenerator) -> schemars::schema::Schema {
        let mut schema = Block::json_schema(generator).into_object();
        let sequence = u64::json_schema(generator);
        if let Some(variants) = schema.subschemas().one_of.as_mut() {
            for variant in variants {
                let mut block =
                    std::mem::replace(variant, schemars::schema::Schema::Bool(false)).into_object();
                let object = block.object();
                object.required.insert("seq".to_owned());
                object.properties.insert("seq".to_owned(), sequence.clone());
                *variant = block.into();
            }
        }
        schema.into()
    }
}

#[derive(Clone, Debug, Deserialize, JsonSchema, Serialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub(crate) struct HistoryChange {
    pub(crate) cursor: u64,
    pub(crate) upsert: Option<TranscriptRow>,
    pub(crate) display: bool,
}

#[derive(Debug, Deserialize, JsonSchema, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct HistorySnapshot {
    pub(crate) schema: HistorySchema,
    pub(crate) run: String,
    pub(crate) cursor: u64,
    pub(crate) before: Option<u64>,
    pub(crate) rows: Vec<DurableEvent>,
    pub(crate) transcript: Vec<TranscriptRow>,
    pub(crate) active_turns: Vec<DurableEvent>,
    pub(crate) open_tools: Vec<TranscriptRow>,
    pub(crate) approvals: Vec<DurableEvent>,
}

#[derive(Debug, Deserialize, JsonSchema, Serialize)]
#[serde(
    tag = "kind",
    content = "id",
    rename_all = "snake_case",
    deny_unknown_fields
)]
pub(crate) enum Actor {
    Owner,
    Engine,
    Agent(String),
    Provider(String),
    Plugin(String),
}

#[derive(Debug, Deserialize, JsonSchema, Serialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub(crate) enum Cause {
    Input { id: String },
    Turn { id: String },
    Tool { id: String },
    Effect { id: String },
    Node { id: String },
    System { reason: String },
}

#[derive(Debug, Deserialize, JsonSchema, Serialize)]
#[serde(
    tag = "kind",
    content = "id",
    rename_all = "snake_case",
    deny_unknown_fields
)]
pub(crate) enum Subject {
    Run(String),
    Input(String),
    Turn(String),
    Tool(String),
    Effect(String),
    Node(String),
    Provider(String),
    Viewer(String),
    Source(String),
    Message(String),
    Config(String),
    Approval(String),
    Artifact(String),
    Wake(String),
    Job(String),
    Machine(String),
}

#[derive(Debug, Deserialize, JsonSchema, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct DurableEvent {
    pub(crate) schema: HistorySchema,
    pub(crate) version: u16,
    pub(crate) id: String,
    pub(crate) event_id: String,
    pub(crate) run: String,
    pub(crate) seq: u64,
    pub(crate) kind: String,
    pub(crate) kind_version: u16,
    pub(crate) payload: std::collections::BTreeMap<String, WireValue>,
    pub(crate) at: String,
    pub(crate) committed_at: String,
    pub(crate) actor: String,
    pub(crate) actor_ref: Actor,
    pub(crate) turn: Option<String>,
    pub(crate) subject: Subject,
    pub(crate) cause_ref: Cause,
    pub(crate) cause: u64,
    pub(crate) profile: Option<String>,
    pub(crate) operation: Option<WireValue>,
    pub(crate) history_change: Option<HistoryChange>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub(crate) source_schema: Option<WireValue>,
    #[serde(skip_serializing_if = "Option::is_none", default)]
    pub(crate) links: Option<Vec<WireValue>>,
}

pub(crate) fn schema_json() -> serde_json::Result<String> {
    serde_json::to_string_pretty(&schemars::schema_for!(HistorySnapshot)).map(|mut json| {
        json.push('\n');
        json
    })
}
