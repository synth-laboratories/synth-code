//! A closed, bounded JSON Schema vocabulary for source payloads.
//! Unknown keywords are rejected at registration. There are no resolvers.

use serde::{Deserialize, Serialize};
#[expect(
    clippy::disallowed_types,
    reason = "validates plugin-defined JSON against runtime-registered schemas"
)]
use serde_json::Value;
use std::collections::{BTreeMap, BTreeSet};

const SCHEMA_DEPTH_MAX: usize = 8;
const SCHEMA_NODES_MAX: usize = 128;
const PROPERTY_BYTES_MAX: usize = 96;
const PAYLOAD_DEPTH_MAX: usize = 24;
const PAYLOAD_NODES_MAX: usize = 4_096;

/// Plugin-defined JSON has no Rust model at registration time. Access stays
/// inside the schema boundary and only registered shapes enter source state.
#[allow(
    clippy::disallowed_types,
    reason = "payload of a runtime-registered JSON schema"
)]
#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(transparent)]
pub(super) struct PluginData(Value);

impl PluginData {
    pub(super) fn from_serializable(data: impl Serialize) -> serde_json::Result<Self> {
        serde_json::to_value(data).map(Self)
    }

    pub(super) fn text(data: String) -> Self {
        Self(Value::String(data))
    }

    pub(super) fn wire_bytes(&self) -> u64 {
        self.0.to_string().len() as u64
    }

    pub(super) fn identity(&self) -> Option<&str> {
        self.0
            .get("operation")
            .or_else(|| self.0.get("id"))?
            .as_str()
    }

    pub(super) fn decode_field<'a, T: Deserialize<'a>>(
        &'a self,
        name: &str,
    ) -> Option<serde_json::Result<T>> {
        self.0.get(name).map(T::deserialize)
    }

    pub(super) fn bounded(&self) -> bool {
        bounded_payload(&self.0)
    }
}

#[derive(Clone, Copy, Debug, Deserialize, Eq, Ord, PartialEq, PartialOrd, Serialize)]
#[serde(rename_all = "snake_case")]
pub(super) enum JsonType {
    Null,
    Boolean,
    Integer,
    Number,
    String,
    Array,
    Object,
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(untagged)]
enum Types {
    One(JsonType),
    Many(Vec<JsonType>),
}

impl Types {
    fn list(&self) -> &[JsonType] {
        match self {
            Self::One(single) => std::slice::from_ref(single),
            Self::Many(many) => many,
        }
    }
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct Schema {
    #[serde(rename = "type")]
    types: Types,
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    properties: BTreeMap<String, Schema>,
    #[serde(default, skip_serializing_if = "BTreeSet::is_empty")]
    required: BTreeSet<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    additional_properties: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    items: Option<Box<Schema>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    max_items: Option<u32>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    max_length: Option<u32>,
}

impl Schema {
    pub(super) fn scalar(kind: JsonType) -> Self {
        Self {
            types: Types::One(kind),
            properties: BTreeMap::new(),
            required: BTreeSet::new(),
            additional_properties: None,
            items: None,
            max_items: None,
            max_length: None,
        }
    }

    pub(super) fn nullable(kind: JsonType) -> Self {
        Self {
            types: Types::Many(vec![JsonType::Null, kind]),
            ..Self::scalar(kind)
        }
    }

    pub(super) fn nullable_object() -> Self {
        Self::nullable(JsonType::Object)
    }

    pub(super) fn object(fields: &[(&str, JsonType)]) -> Self {
        let properties = fields
            .iter()
            .map(|(name, kind)| ((*name).into(), Self::scalar(*kind)))
            .collect::<BTreeMap<String, Schema>>();
        let required = properties.keys().cloned().collect();
        Self {
            properties,
            required,
            ..Self::scalar(JsonType::Object)
        }
    }

    pub(super) fn optional(mut self, name: &str, property: Self) -> Self {
        self.properties.insert(name.into(), property);
        self
    }

    pub(super) fn closed(mut self) -> Self {
        self.additional_properties = Some(false);
        self
    }

    pub(super) fn valid(&self) -> bool {
        self.inspect(1, &mut 0)
    }

    fn inspect(&self, depth: usize, visited: &mut usize) -> bool {
        *visited += 1;
        let types = self.types.list();
        if depth > SCHEMA_DEPTH_MAX
            || *visited > SCHEMA_NODES_MAX
            || types.is_empty()
            || types.len() > 7
            || types.iter().collect::<BTreeSet<_>>().len() != types.len()
        {
            return false;
        }
        if (!self.properties.is_empty()
            || !self.required.is_empty()
            || self.additional_properties.is_some())
            && !types.contains(&JsonType::Object)
            || (self.items.is_some() || self.max_items.is_some())
                && !types.contains(&JsonType::Array)
            || self.max_length.is_some() && !types.contains(&JsonType::String)
        {
            return false;
        }
        self.required
            .iter()
            .all(|key| self.properties.contains_key(key))
            && self.properties.iter().all(|(key, child)| {
                !key.is_empty()
                    && key.len() <= PROPERTY_BYTES_MAX
                    && child.inspect(depth + 1, visited)
            })
            && self
                .items
                .as_ref()
                .is_none_or(|child| child.inspect(depth + 1, visited))
    }

    pub(super) fn is_object(&self) -> bool {
        self.types.list() == [JsonType::Object]
    }

    pub(super) fn accepts_append(&self) -> bool {
        self.types.list().contains(&JsonType::String) && self.max_length != Some(0)
    }

    pub(super) fn accepts(&self, value: &PluginData) -> bool {
        self.accepts_json(&value.0)
    }

    #[allow(
        clippy::disallowed_types,
        reason = "validates raw JSON against registered schema"
    )]
    fn accepts_json(&self, value: &Value) -> bool {
        let kind = match value {
            Value::Null => JsonType::Null,
            Value::Bool(_) => JsonType::Boolean,
            Value::Number(number)
                if number.is_i64()
                    || number.is_u64()
                    || number.as_f64().is_some_and(|number| number.fract() == 0.0) =>
            {
                JsonType::Integer
            }
            Value::Number(_) => JsonType::Number,
            Value::String(_) => JsonType::String,
            Value::Array(_) => JsonType::Array,
            Value::Object(_) => JsonType::Object,
        };
        let types = self.types.list();
        if !types.contains(&kind)
            && !(kind == JsonType::Integer && types.contains(&JsonType::Number))
        {
            return false;
        }
        match value {
            Value::Object(object) => {
                self.required.iter().all(|key| object.contains_key(key))
                    && object.iter().all(|(key, item)| {
                        self.properties.get(key).map_or_else(
                            || self.additional_properties != Some(false),
                            |schema| schema.accepts_json(item),
                        )
                    })
            }
            Value::Array(items) => {
                self.max_items.is_none_or(|max| items.len() <= max as usize)
                    && self
                        .items
                        .as_ref()
                        .is_none_or(|schema| items.iter().all(|item| schema.accepts_json(item)))
            }
            Value::String(text) => self
                .max_length
                .is_none_or(|max| text.chars().count() <= max as usize),
            _ => true,
        }
    }
}

#[allow(
    clippy::disallowed_types,
    reason = "checks raw JSON shape before accepting source data"
)]
fn bounded_payload(value: &Value) -> bool {
    fn count(value: &Value, depth: usize, visited: &mut usize) -> bool {
        *visited += 1;
        if depth > PAYLOAD_DEPTH_MAX || *visited > PAYLOAD_NODES_MAX {
            return false;
        }
        match value {
            Value::Object(object) => object
                .values()
                .all(|value| count(value, depth + 1, visited)),
            Value::Array(items) => items.iter().all(|value| count(value, depth + 1, visited)),
            _ => true,
        }
    }
    count(value, 0, &mut 0)
}
