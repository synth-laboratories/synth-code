//! VIEW_SCHEMA's literal group size bound stays equal to the generated limit (SYN-6457).

use engine_core::limits;

#[test]
fn view_schema_group_tools_max_items_is_the_generated_limit() {
    let bound = format!(
        r#""tool_ids":{{"type":"array","items":{{"type":"string"}},"minItems":2,"maxItems":{},"uniqueItems":true}}"#,
        limits::ACTIVITY_GROUP_TOOLS_MAX
    );
    assert!(super::VIEW_SCHEMA.contains(&bound), "VIEW_SCHEMA group_tools maxItems drifted from limits.toml");
}
