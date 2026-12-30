#![allow(clippy::unwrap_used, clippy::expect_used)]
use super::*;

const SCHEMA: &str = r#"{"type":"object","properties":{
    "path":{"type":"string"},
    "limit":{"type":["integer","null"]},
    "mode":{"type":"string","enum":["fast","full"]},
    "rows":{"anyOf":[{"type":"array","items":{"type":"object","properties":{"id":{"type":"string"}},
        "required":["id"],"additionalProperties":false}},{"type":"null"}]}},
    "required":["path","limit","mode","rows"],"additionalProperties":false}"#;

fn said(arguments: &str) -> Option<String> {
    cause(arguments, &serde_json::from_str(SCHEMA).expect("schema"))
}

#[test]
fn the_first_wrong_field_is_named_with_what_it_must_be() {
    for (arguments, expected) in [
        (r#"{"path":"a","limit":null,"mode":"fast"}"#, "rows is missing"),
        (r#"{"path":"a","limit":null,"mode":"fast","rows":null,"note":"x"}"#, "note is not a field of this tool"),
        (r#"{"path":"a","limit":"5","mode":"fast","rows":null}"#, r#"limit must be integer or null, not the string "5""#),
        (r#"{"path":"a","limit":1,"mode":"slow","rows":null}"#, r#"mode must be one of "fast", "full", not the string "slow""#),
        (r#"{"path":"a","limit":1,"mode":"full","rows":"none"}"#, r#"rows must be array or null, not the string "none""#),
        (r#"{"path":"a","limit":1,"mode":"full","rows":[{"id":"1"},{"id":2}]}"#, "rows[1].id must be string, not the number 2"),
        (r#"{"path":7,"mode":"full","rows":null}"#, "path must be string, not the number 7"),
        ("[]", "the arguments must be object, not an array"),
    ] {
        assert_eq!(said(arguments).as_deref(), Some(expected), "{arguments}");
    }
    assert!(said(r#"{"path":"#).is_some_and(|said| said.starts_with("the arguments are not JSON: ")));
}

#[test]
fn a_call_that_fits_its_schema_and_an_unknown_tool_stay_a_bare_refusal() -> anyhow::Result<()> {
    let fits = r#"{"path":"a","limit":null,"mode":"fast","rows":[{"id":"1"}]}"#;
    assert_eq!(said(fits), None);
    let offered = [FunctionTool {
        kind: "function", name: "sample", description: "", strict: true, parameters: serde_json::from_str(SCHEMA)?,
    }];
    let bare = refused(ToolRefusalCode::ToolArgumentsInvalid);
    assert_eq!(explained("sample", fits, &offered), bare);
    assert_eq!(explained("other", "{}", &offered), bare);
    let ToolDispatch::RefusedWith { code, refusal } = explained("sample", "{}", &offered) else {
        anyhow::bail!("the field was not named")
    };
    assert_eq!((code, refusal.cause.as_str()), (ToolRefusalCode::ToolArgumentsInvalid, "path is missing"));
    Ok(())
}
