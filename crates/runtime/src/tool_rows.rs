//! 02B (qra7): every function call a stepped turn makes gets exactly one `tool.started` /
//! `tool.finished` pair, whatever the tool, so stored history counts the same calls as the live
//! client. This names the row's kind (the client's `ToolKind`) and target for each tool.
//! MCP bridge and plugin calls are named by their own modules (`mcp`).

/// The kind and target of a call's tool row.
pub(crate) fn display(name: &str, arguments: &str) -> (&'static str, String) {
    let kind = match name {
        "read_file" | "count_bytes" | "read_journal" | "memory_read" | "hillclimb_read"
        | "hillclimb_evidence" | "research_record_query" | "research_record_summary"
        | "research_record_verify_citations" | "result_walkthrough_read" | "glyph_summarize"
        | crate::campaign_read::NAME | crate::script_launch::CREDENTIAL_LIST
        | crate::script_result::TOOL | crate::command_result::TOOL
        | crate::agent_box::agent_run::core_tools::STATUS_TOOL => "read",
        "monitor_list" | crate::tool_groups::TOOL => "list",
        "create_file" | "replace_file" => "patch",
        "hillclimb_launch" | "glyph_mount" | "workspace_evaluate" | "workspace_compare"
        | "enable_pack" | "run_bounded_comparison" | crate::script_launch::TOOL
        | crate::command_run::TOOL | crate::agent_box::agent_run::core_tools::LAUNCH_TOOL => "command",
        crate::guides::TOOL => return ("read", crate::guides::transcript_target(arguments).to_owned()),
        // Agent, panel, monitor, playbook, record and review tools act on the run, not a file.
        _ => "agent",
    };
    let target = match name {
        "glyph_summarize" => summarized(arguments),
        _ => name.to_owned(),
    };
    (kind, target)
}

/// `glyph_summarize` reads one source (or one journal fact): name it.
fn summarized(arguments: &str) -> String {
    let value: serde_json::Value = serde_json::from_str(arguments).unwrap_or_default();
    if let Some(source) = value.get("source").and_then(serde_json::Value::as_str) {
        format!("glyph_summarize {source}")
    } else if let Some(seq) = value.get("fact_seq").and_then(serde_json::Value::as_i64) {
        format!("glyph_summarize fact {seq}")
    } else {
        "glyph_summarize".to_owned()
    }
}
