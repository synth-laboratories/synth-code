//! What a bare `tool_arguments_invalid` says to the model.
//!
//! A tool refuses arguments it cannot decode with that code alone, and a model that reads only the
//! code repeats the call. The step loop asks here once for every tool: the arguments are compared
//! with the schema the model was given, and the first field that breaks it is named. Arguments that
//! fit the schema stay a bare refusal: the tool has a rule of its own, and nothing here knows it.
use engine_core::limits::REFUSED_VALUE_CHARS_MAX;
use serde_json::Value;

use crate::{
    effect_refusal::{EffectRefusal, bounded_cause},
    tool_registry::{FunctionTool, ToolDispatch, ToolRefusalCode, refused, refused_with},
};

/// The refusal of `arguments`, naming the wrong field when the schema `tool` was offered with shows it.
pub(crate) fn explained(tool: &str, arguments: &str, offered: &[FunctionTool]) -> ToolDispatch {
    let code = ToolRefusalCode::ToolArgumentsInvalid;
    let schema = offered.iter().find(|known| known.name == tool)
        .and_then(|known| serde_json::from_str::<Value>(known.parameters.get()).ok());
    match schema.and_then(|schema| cause(arguments, &schema)) {
        None => refused(code),
        Some(cause) => refused_with(code, EffectRefusal {
            code: "tool_arguments_invalid".to_owned(),
            stage: "admission".to_owned(),
            cause: bounded_cause(&cause),
        }),
    }
}

fn cause(arguments: &str, schema: &Value) -> Option<String> {
    match serde_json::from_str::<Value>(arguments) {
        Ok(value) => broken(&value, schema, ""),
        Err(error) => Some(format!("the arguments are not JSON: {error}")),
    }
}

/// The first part of `value` that `schema` does not allow. A rule this does not know is no fault.
fn broken(value: &Value, schema: &Value, at: &str) -> Option<String> {
    let place = if at.is_empty() { "the arguments" } else { at };
    if let Some(branches) = schema["anyOf"].as_array() {
        let faults: Vec<Option<String>> = branches.iter().map(|branch| broken(value, branch, at)).collect();
        if faults.iter().any(Option::is_none) {
            return None;
        }
        // The branch of the value's own type says what is wrong inside it.
        let own = branches.iter().position(|branch| names_type(value, branch) == Some(true));
        return match own {
            Some(own) => faults.into_iter().nth(own).flatten(),
            None => Some(format!("{place} must be {}, not {}", wanted(schema), written(value))),
        };
    }
    if names_type(value, schema) == Some(false) {
        return Some(format!("{place} must be {}, not {}", wanted(schema), written(value)));
    }
    if let Some(allowed) = schema["enum"].as_array()
        && !allowed.contains(value)
    {
        let allowed: Vec<String> = allowed.iter().map(Value::to_string).collect();
        return Some(format!("{place} must be one of {}, not {}", allowed.join(", "), written(value)));
    }
    match value {
        Value::Object(fields) => {
            let inside = |name: &str| if at.is_empty() { name.to_owned() } else { format!("{at}.{name}") };
            let known = schema["properties"].as_object();
            let wrong = known.into_iter().flatten()
                .find_map(|(name, schema)| fields.get(name).and_then(|value| broken(value, schema, &inside(name))));
            if wrong.is_some() {
                return wrong;
            }
            if schema["additionalProperties"] == Value::Bool(false)
                && let Some(extra) = fields.keys().find(|name| !known.is_some_and(|known| known.contains_key(*name)))
            {
                return Some(format!("{} is not a field of this tool", inside(extra)));
            }
            // Last, because some tools forgive an absent field: a wrong one above is the surer cause.
            schema["required"].as_array().into_iter().flatten().filter_map(Value::as_str)
                .find(|name| !fields.contains_key(*name))
                .map(|name| format!("{} is missing", inside(name)))
        }
        Value::Array(items) if schema["items"].is_object() => items.iter().enumerate()
            .find_map(|(index, item)| broken(item, &schema["items"], &format!("{at}[{index}]"))),
        _ => None,
    }
}

fn types(schema: &Value) -> Vec<&str> {
    match &schema["type"] {
        Value::String(one) => vec![one],
        Value::Array(many) => many.iter().filter_map(Value::as_str).collect(),
        _ => Vec::new(),
    }
}

/// Whether `value` has a type that `schema` names. `None` when it names none.
fn names_type(value: &Value, schema: &Value) -> Option<bool> {
    let named = types(schema);
    (!named.is_empty()).then(|| named.iter().any(|name| match *name {
        "object" => value.is_object(),
        "array" => value.is_array(),
        "string" => value.is_string(),
        "boolean" => value.is_boolean(),
        "null" => value.is_null(),
        "number" => value.is_number(),
        "integer" => value.is_i64() || value.is_u64(),
        _ => true,
    }))
}

fn wanted(schema: &Value) -> String {
    let branches = schema["anyOf"].as_array();
    let mut names: Vec<&str> = types(schema);
    names.extend(branches.into_iter().flatten().flat_map(types));
    names.dedup();
    if names.is_empty() { "another type".to_owned() } else { names.join(" or ") }
}

/// The value as the model wrote it when it is short, else its type.
fn written(value: &Value) -> String {
    let text = value.to_string();
    let kind = match value {
        Value::Null => return text,
        Value::Bool(_) => "boolean",
        Value::Number(_) => "number",
        Value::String(_) => "string",
        Value::Array(_) => return "an array".to_owned(),
        Value::Object(_) => return "an object".to_owned(),
    };
    if text.chars().count() > REFUSED_VALUE_CHARS_MAX { format!("a {kind}") } else { format!("the {kind} {text}") }
}

#[cfg(test)]
#[path = "argument_refusal_tests.rs"]
mod tests;
