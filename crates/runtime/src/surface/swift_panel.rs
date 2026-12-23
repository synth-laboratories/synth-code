//! The panel Core saves with `swift_panel`: one decoder for what Core sends, and the form the journal keeps.
//! A strict tool schema allows no free keys, so Core sends a row's cells in the order of the columns, and the
//! runtime stores them by name. `python/synth_code/block_columns.py` reads the stored form;
//! `tests/fixtures/panel_columns.json` holds both to it.

use engine_core::limits::{
    CORE_PANEL_COLUMN_NAME_BYTES_MAX, CORE_PANEL_COLUMN_STATES_MAX, CORE_PANEL_COLUMNS_MAX, CORE_PANEL_LABEL_BYTES_MAX,
    CORE_PANEL_NUMBER_MAX, CORE_PANEL_ROWS_MAX, CORE_PANEL_TEXT_BYTES_MAX, CORE_PANEL_TITLE_BYTES_MAX, CORE_PANEL_UNIT_BYTES_MAX,
};
use serde::{Deserialize, Serialize};
use std::{collections::BTreeMap, fmt};

use super::{
    agent_ui::label,
    panel_json::{Json, Object},
};
use crate::effect_refusal::{EffectRefusal, bounded_cause};

/// Exact: every whole number up to 2^53 is an `f64`.
const NUMBER_SIZE: f64 = CORE_PANEL_NUMBER_MAX as f64;

// A panel describes data only. The owner client supplies all markup and styling.
#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(super) struct SwiftPanel {
    /// Written only beside `columns`, so a panel without them keeps the bytes it always had.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    schema: Option<PanelSchema>,
    pub(super) title: String,
    subtitle: String,
    style: PanelStyle,
    unit: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    columns: Option<Vec<Column>>,
    pub(super) rows: Vec<PanelRow>,
}

#[derive(Clone, Copy, Deserialize, Serialize)]
enum PanelSchema {
    #[serde(rename = "synth.panel.v2")]
    V2,
}

#[derive(Clone, Copy, Deserialize, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
enum PanelStyle {
    Bars,
    Metrics,
    Table,
}

#[derive(Clone, Deserialize, Serialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
enum Column {
    Text { name: String, title: String },
    Number { name: String, title: String, unit: String },
    /// The order of `states` is the order the column sorts in.
    State { name: String, title: String, states: Vec<String> },
}

#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(super) struct PanelRow {
    label: String,
    value: PanelValue,
    /// Each column's cell by its name. `None` is a cell nobody has given a value yet.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    fields: Option<BTreeMap<String, Option<PanelValue>>>,
}

#[derive(Clone, Deserialize, Serialize)]
#[serde(untagged)]
enum PanelValue {
    Number(f64),
    Text(String),
}

/// A panel as Core sent it.
#[derive(Clone, Deserialize, Serialize)]
#[serde(try_from = "Json")]
pub(super) struct PanelRequest {
    title: String,
    subtitle: String,
    style: PanelStyle,
    unit: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    columns: Option<Vec<Column>>,
    rows: Vec<SentRow>,
}

#[derive(Clone, Serialize)]
struct SentRow {
    label: String,
    value: PanelValue,
    /// One cell for each column, in their order.
    #[serde(skip_serializing_if = "Option::is_none")]
    cells: Option<Vec<Option<PanelValue>>>,
}

impl PanelRequest {
    pub(super) fn title(&self) -> &str {
        &self.title
    }

    /// The form the journal keeps. The runtime, not Core, says which schema it has.
    pub(super) fn stored(&self) -> SwiftPanel {
        let names = || self.columns.iter().flatten().map(|column| column.name().to_owned());
        SwiftPanel {
            schema: self.columns.is_some().then_some(PanelSchema::V2),
            title: self.title.clone(),
            subtitle: self.subtitle.clone(),
            style: self.style,
            unit: self.unit.clone(),
            columns: self.columns.clone(),
            rows: self.rows.iter().map(|row| PanelRow {
                label: row.label.clone(),
                value: row.value.clone(),
                fields: row.cells.as_ref().map(|cells| names().zip(cells.iter().cloned()).collect()),
            }).collect(),
        }
    }
}

/// What Core reads when its `swift_panel` request could not be decoded.
pub(super) fn refusal(error: &serde_json::Error) -> EffectRefusal {
    EffectRefusal {
        code: "swift_panel_malformed".to_owned(),
        stage: "swift_panel_decode".to_owned(),
        cause: bounded_cause(&error.to_string()),
    }
}

/// The field that is wrong, by its path in the panel, and the rule it breaks.
#[derive(Debug)]
pub(super) struct Malformed {
    field: String,
    rule: String,
}

impl fmt::Display for Malformed {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(formatter, "{} {}", self.field, self.rule)
    }
}

type Decoded<T> = Result<T, Malformed>;

fn wrong<T>(field: impl Into<String>, rule: impl Into<String>) -> Decoded<T> {
    Err(Malformed { field: field.into(), rule: rule.into() })
}

/// One object of the panel. `finish` refuses what no `take` asked for.
struct Fields {
    path: String,
    left: Object,
}

impl Fields {
    fn open(raw: Json, path: String) -> Decoded<Self> {
        match raw {
            Json::Object(left) => Ok(Self { path, left }),
            _ => wrong(path, "is an object"),
        }
    }

    fn at(&self, key: &str) -> String {
        format!("{}.{key}", self.path)
    }

    fn take(&mut self, key: &str) -> Decoded<Json> {
        match self.left.remove(key) {
            Some(value) => Ok(value),
            None => wrong(self.at(key), "is missing"),
        }
    }

    fn text(&mut self, key: &str, rule: &str, holds: impl Fn(&str) -> bool) -> Decoded<String> {
        match self.take(key)? {
            Json::Text(value) if holds(&value) => Ok(value),
            _ => wrong(self.at(key), rule),
        }
    }

    fn list(&mut self, key: &str, max: usize) -> Decoded<Vec<Json>> {
        match self.take(key)? {
            Json::List(items) if (1..=max).contains(&items.len()) => Ok(items),
            _ => wrong(self.at(key), format!("is a list of 1 to {max}")),
        }
    }

    fn finish(self) -> Decoded<()> {
        match self.left.keys().next() {
            Some(key) => wrong(self.at(&key.escape_debug().to_string()), "is not a field of this object"),
            None => Ok(()),
        }
    }
}

/// `str.isprintable` in Python, which the panel's readers use: `escape_debug` leaves exactly those characters
/// alone, except quotes and the backslash. The letter before keeps a combining mark from being escaped as a first one.
fn printable(text: &str) -> bool {
    text.chars().all(|c| matches!(c, '"' | '\'' | '\\') || format!("a{c}").escape_debug().count() == 2)
}

fn one_line(text: &str, max: usize) -> bool {
    !text.trim().is_empty() && text.len() <= max && printable(text)
}

fn column_name(text: &str) -> bool {
    text.len() <= CORE_PANEL_COLUMN_NAME_BYTES_MAX
        && text.starts_with(|c: char| c.is_ascii_lowercase())
        && text.bytes().all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'_')
}

impl TryFrom<Json> for PanelRequest {
    type Error = Malformed;

    fn try_from(raw: Json) -> Decoded<Self> {
        let mut panel = Fields::open(raw, "panel".to_owned())?;
        if panel.left.contains_key("schema") {
            return wrong("panel.schema", "is written by the runtime, so leave it out");
        }
        let title = panel.text("title", "is 1 to 96 bytes on one line", |s| label(s) && s.len() <= CORE_PANEL_TITLE_BYTES_MAX)?;
        let subtitle = panel.text("subtitle", "is 0 to 160 bytes on one line", |s| s.is_empty() || label(s))?;
        let unit = panel.text("unit", "is 0 to 16 bytes on one line", |s| {
            s.is_empty() || (label(s) && s.len() <= CORE_PANEL_UNIT_BYTES_MAX)
        })?;
        let style = match panel.take("style")? {
            Json::Text(style) if style == "bars" => PanelStyle::Bars,
            Json::Text(style) if style == "metrics" => PanelStyle::Metrics,
            Json::Text(style) if style == "table" => PanelStyle::Table,
            _ => return wrong("panel.style", "is bars, metrics or table"),
        };
        let columns = if panel.left.contains_key("columns") {
            if style != PanelStyle::Table {
                return wrong("panel.columns", "needs style table");
            }
            Some(columns(panel.list("columns", CORE_PANEL_COLUMNS_MAX)?)?)
        } else {
            None
        };
        let rows = panel.list("rows", CORE_PANEL_ROWS_MAX)?;
        let rows = rows.into_iter().enumerate()
            .map(|(at, row)| SentRow::decode(row, format!("panel.rows[{at}]"), style, &unit, columns.as_deref()))
            .collect::<Decoded<_>>()?;
        panel.finish()?;
        Ok(Self { title, subtitle, style, unit, columns, rows })
    }
}

fn columns(raw: Vec<Json>) -> Decoded<Vec<Column>> {
    let mut found: Vec<Column> = Vec::with_capacity(raw.len());
    for (at, item) in raw.into_iter().enumerate() {
        let path = format!("panel.columns[{at}]");
        let column = Column::decode(item, path.clone())?;
        if found.iter().any(|other| other.name() == column.name()) {
            return wrong(format!("{path}.name"), "is the name of an earlier column");
        }
        found.push(column);
    }
    Ok(found)
}

impl Column {
    fn name(&self) -> &str {
        match self {
            Self::Text { name, .. } | Self::Number { name, .. } | Self::State { name, .. } => name,
        }
    }

    fn decode(raw: Json, path: String) -> Decoded<Self> {
        let mut raw = Fields::open(raw, path)?;
        let name = raw.text("name", "matches [a-z][a-z0-9_]{0,31}", column_name)?;
        let title = raw.text("title", "is 1 to 80 bytes on one line", |s| one_line(s, CORE_PANEL_LABEL_BYTES_MAX))?;
        let column = match raw.take("kind")? {
            Json::Text(kind) if kind == "text" => Self::Text { name, title },
            Json::Text(kind) if kind == "number" => {
                let unit = raw.text("unit", "is 0 to 16 bytes on one line", |s| {
                    s.is_empty() || one_line(s, CORE_PANEL_UNIT_BYTES_MAX)
                })?;
                Self::Number { name, title, unit }
            }
            Json::Text(kind) if kind == "state" => {
                let path = raw.at("states");
                let mut states = Vec::new();
                for (at, state) in raw.list("states", CORE_PANEL_COLUMN_STATES_MAX)?.into_iter().enumerate() {
                    match state {
                        Json::Text(state) if one_line(&state, CORE_PANEL_LABEL_BYTES_MAX) && !states.contains(&state) => states.push(state),
                        _ => return wrong(format!("{path}[{at}]"), "is a new text of 1 to 80 bytes on one line"),
                    }
                }
                Self::State { name, title, states }
            }
            _ => return wrong(raw.at("kind"), "is text, number or state"),
        };
        raw.finish()?;
        Ok(column)
    }

    fn cell(&self, raw: Json, path: String) -> Decoded<Option<PanelValue>> {
        match (self, raw) {
            (_, Json::Null) => Ok(None),
            (Self::Text { .. }, Json::Text(text)) if one_line(&text, CORE_PANEL_TEXT_BYTES_MAX) => Ok(Some(PanelValue::Text(text))),
            (Self::Number { .. }, Json::Number(number)) if number.abs() <= NUMBER_SIZE => Ok(Some(PanelValue::Number(number))),
            (Self::State { states, .. }, Json::Text(text)) if states.contains(&text) => Ok(Some(PanelValue::Text(text))),
            (Self::Text { .. }, _) => wrong(path, format!("is null or 1 to 160 bytes on one line, for column {}", self.name())),
            (Self::Number { .. }, _) => wrong(path, format!("is null or a number of at most 1e15 in size, for column {}", self.name())),
            (Self::State { .. }, _) => wrong(path, format!("is null or one of the states of column {}", self.name())),
        }
    }
}

impl SentRow {
    fn decode(raw: Json, path: String, style: PanelStyle, unit: &str, columns: Option<&[Column]>) -> Decoded<Self> {
        let mut raw = Fields::open(raw, path)?;
        if raw.left.contains_key("fields") {
            return wrong(raw.at("fields"), "is written by the runtime, so send cells in the order of the columns");
        }
        let label_text = raw.text("label", "is 1 to 80 bytes on one line", |s| label(s) && s.len() <= CORE_PANEL_LABEL_BYTES_MAX)?;
        let value = match (style, raw.take("value")?) {
            (PanelStyle::Bars, Json::Number(n)) if (0.0..=NUMBER_SIZE).contains(&n) && (unit != "%" || n <= 100.0) => PanelValue::Number(n),
            (PanelStyle::Bars, _) => return wrong(raw.at("value"), "is a number from 0 to 1e15, and at most 100 for %, in style bars"),
            (_, Json::Number(n)) if n.abs() <= NUMBER_SIZE => PanelValue::Number(n),
            (_, Json::Text(text)) if label(&text) => PanelValue::Text(text),
            _ => return wrong(raw.at("value"), "is a number of at most 1e15 in size or 1 to 160 bytes on one line"),
        };
        let cells = match columns {
            None => None,
            Some(columns) => {
                let path = raw.at("cells");
                let sent = match raw.take("cells")? {
                    Json::List(sent) if sent.len() == columns.len() => sent,
                    _ => return wrong(path, format!("is a list of {}, one for each column in their order", columns.len())),
                };
                let cells = columns.iter().zip(sent).enumerate()
                    .map(|(at, (column, cell))| column.cell(cell, format!("{path}[{at}]")))
                    .collect::<Decoded<_>>()?;
                Some(cells)
            }
        };
        raw.finish()?;
        Ok(Self { label: label_text, value, cells })
    }
}

#[cfg(test)]
#[path = "swift_panel_tests.rs"]
mod tests;
