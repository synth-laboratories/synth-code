//! Every tool the runtime sends with `strict: true` fits a strict schema. A provider that enforces the rules
//! refuses the whole request over one tool that does not, so this looks at every schema, not only the changed ones.
//! `audit_tool_schema_strictness` in `python/synth_code/codex_sub.py` holds the same rules.
use super::{FunctionTool, TOOLS, ToolRegistry, ToolSurface};
use crate::surface::agent_ui::{Policy, Terminals};
use crate::turn_steps::StepKey;
use anyhow::{Context, Result};
use serde_json::Value;
use std::collections::BTreeSet;

const RUN: &str = "strict-tools";

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
enum Rule {
    /// The parameters of a function are one object.
    RootObject,
    /// `additionalProperties` is false on every object.
    ClosedObject,
    /// `required` lists every property, and only those.
    RequiredListsAll,
    NoOneOf,
    ExplicitType,
    ArrayHasItems,
}

type Broken = BTreeSet<(String, Rule)>;

fn names_type(node: &Value, wanted: &str) -> bool {
    match &node["type"] {
        Value::String(one) => one == wanted,
        Value::Array(many) => many.iter().any(|one| one == wanted),
        _ => false,
    }
}

fn audit(node: &Value, path: &str, broken: &mut Broken) {
    let mut breaks = |rule| broken.insert((path.to_owned(), rule));
    if node.get("oneOf").is_some() {
        breaks(Rule::NoOneOf);
    }
    if ["type", "anyOf", "oneOf", "allOf", "$ref"].iter().all(|key| node.get(key).is_none()) {
        breaks(Rule::ExplicitType);
    }
    if names_type(node, "object") || node.get("properties").is_some() {
        if node.get("additionalProperties") != Some(&Value::Bool(false)) {
            breaks(Rule::ClosedObject);
        }
        let properties: BTreeSet<&str> = node["properties"].as_object().into_iter().flatten().map(|(name, _)| name.as_str()).collect();
        let required: BTreeSet<&str> = node["required"].as_array().into_iter().flatten().filter_map(Value::as_str).collect();
        if properties != required {
            breaks(Rule::RequiredListsAll);
        }
    }
    if names_type(node, "array") && !node["items"].is_object() {
        breaks(Rule::ArrayHasItems);
    }
    for (name, property) in node["properties"].as_object().into_iter().flatten() {
        audit(property, &format!("{path}.{name}"), broken);
    }
    if node["items"].is_object() {
        audit(&node["items"], &format!("{path}[]"), broken);
    }
    for combiner in ["anyOf", "oneOf", "allOf"] {
        for (at, branch) in node[combiner].as_array().into_iter().flatten().enumerate() {
            audit(branch, &format!("{path}.{combiner}[{at}]"), broken);
        }
    }
    for shelf in ["$defs", "definitions"] {
        for (name, shared) in node[shelf].as_object().into_iter().flatten() {
            audit(shared, &format!("{path}.{shelf}.{name}"), broken);
        }
    }
}

fn broken(schema: &str) -> Result<Broken> {
    let schema: Value = serde_json::from_str(schema)?;
    let mut found = Broken::new();
    if schema["type"] != "object" {
        found.insert((String::new(), Rule::RootObject));
    }
    audit(&schema, "", &mut found);
    Ok(found)
}

/// The tools a terminal or the Mac app adds to Core's step: `ui` in each of its forms, and `portal`.
fn terminal_tools(policy: Policy) -> Result<Vec<FunctionTool>> {
    let dir = std::env::temp_dir().join(format!("strict-tools-{policy:?}-{}", std::process::id()));
    std::fs::create_dir_all(&dir)?;
    let mut db = crate::journal::open(&dir)?;
    let tx = db.transaction()?;
    tx.execute("INSERT INTO runs VALUES(?)", [RUN])?;
    tx.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
    crate::journal::append_test_fact(&tx, RUN, "run.started", 0, serde_json::json!({}))?;
    let terminals = Terminals::default();
    let _owner = terminals.attach(RUN, policy)?;
    let tools = ToolRegistry::with_terminals(terminals).step_definitions(&tx, &StepKey { run: RUN, turn: "t1", step: 0 }, "core")?;
    drop(tx);
    drop(db);
    std::fs::remove_dir_all(&dir)?;
    Ok(tools)
}

/// Every schema by the name of its tool, whatever a run was granted. `ui` is here once for each form.
fn schemas() -> Result<Vec<(String, String)>> {
    let mut tools = ToolRegistry::new(ToolSurface::WorkspaceAndAgent).definitions()?;
    tools.extend(crate::core_plugin::definitions()?);
    tools.extend(crate::research_actions::definitions()?);
    tools.push(crate::campaign_read::tool()?);
    tools.push(crate::automations::tool::definition()?);
    tools.push(crate::tool_groups::definition()?);
    tools.extend(crate::side_angel::advertised()?);
    for policy in [Policy::On, Policy::MacPanels] {
        let added = terminal_tools(policy)?;
        assert!(added.iter().any(|tool| tool.name == "ui"), "{policy:?}");
        tools.extend(added);
    }
    assert!(tools.iter().any(|tool| tool.name == "portal"));
    let mut schemas: Vec<(String, String)> = tools.iter().filter(|tool| tool.strict)
        .map(|tool| (tool.name.to_owned(), tool.parameters.get().to_owned())).collect();
    schemas.extend(TOOLS.iter().map(|tool| (tool.name.to_owned(), tool.parameters.to_owned())));
    schemas.extend(crate::agent_tools::LANE_TOOLS.iter().map(|tool| (tool.name.to_owned(), tool.parameters.to_owned())));
    // A side agent, and a journal from before panels, get `ui` in one of these forms.
    for form in [include_str!("surface/agent_ui.schema.json"), include_str!("surface/agent_ui_legacy.schema.json")] {
        schemas.push(("ui".to_owned(), form.to_owned()));
    }
    Ok(schemas)
}

#[test]
fn every_strict_tool_fits_the_strict_rules() -> Result<()> {
    let mut found = BTreeSet::new();
    for (name, schema) in schemas()? {
        for (path, rule) in broken(&schema).with_context(|| name.clone())? {
            found.insert(format!("{name}{path} {rule:?}"));
        }
    }
    let known: BTreeSet<String> = KNOWN.lines().map(str::to_owned).collect();
    let new: Vec<_> = found.difference(&known).collect();
    let mended: Vec<_> = known.difference(&found).collect();
    assert!(new.is_empty() && mended.is_empty(), "not strict: {new:#?}\nno longer broken, so take it out of strict_tool_debt.txt: {mended:#?}");
    Ok(())
}

#[test]
fn each_strict_rule_is_checked() -> Result<()> {
    let object = |inner: &str| format!(r#"{{"type":"object","properties":{{"a":{inner}}},"required":["a"],"additionalProperties":false}}"#);
    assert_eq!(broken(&object(r#"{"type":["string","null"]}"#))?, Broken::new());
    for (schema, path, rule) in [
        (r#"{"type":"string"}"#.to_owned(), "", Rule::RootObject),
        (object(r#"{"type":"object","additionalProperties":{"type":"string"}}"#), ".a", Rule::ClosedObject),
        (object(r#"{"type":"object","properties":{"b":{"type":"null"}},"required":[],"additionalProperties":false}"#), ".a", Rule::RequiredListsAll),
        (object(r#"{"oneOf":[{"type":"null"}]}"#), ".a", Rule::NoOneOf),
        (object(r#"{"anyOf":[{"description":"any"}]}"#), ".a.anyOf[0]", Rule::ExplicitType),
        (object(r#"{"type":"array"}"#), ".a", Rule::ArrayHasItems),
    ] {
        assert_eq!(broken(&schema)?, Broken::from([(path.to_owned(), rule)]), "{schema}");
    }
    Ok(())
}

/// What broke a rule before this test began: the tool, the path in its schema and the rule. The list may only get
/// shorter: a new line needs its own reason, and `every_strict_tool_fits_the_strict_rules` refuses a line that is mended.
const KNOWN: &str = include_str!("strict_tool_debt.txt");
