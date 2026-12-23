//! Characterization goldens for provider receipts (PROVIDER_RECEIPT_DESIGN.md, step 0).
//!
//! Every literal below was captured by running the code once at beta `dev`
//! c288fd3 and pasting the output. They freeze today's persisted and returned
//! bytes: `turns.result`, the receipt blob (sha and body), `turn.finished`,
//! each `message.completed`, the `usage_ref` blob, the settlement reply, the
//! inferred `tool.finished` facts and the `turn.diff` manifest. The typed
//! receipt refactor (steps 1-3) must keep every golden byte for byte.
//!
//! Receipts enter as the adapter wire lines the Python producers emit
//! (`provider.py` 620-716, `shoal.py` 200-213, `services.py` 67,
//! `provider_frames.py` 197) and go through `AdapterFrame::decode`, then
//! `turn_settlement::finish` exactly as the journal writer runs it. Runs of 32
//! or more identical characters are rendered as `<c*N>` so the large-text
//! edges stay readable; every other byte is literal.
use super::reserve_provider_turn;
use super::{initialize, request};
use crate::adapter_frames::AdapterFrame;
use crate::fault::{EngineFault, FaultCode, FaultIds, Stage};
use crate::journal_reply::CommandReply;
use crate::worker::AdapterOutcome;
use anyhow::{Context, Result, bail, ensure};
use rusqlite::{Connection, OptionalExtension, params};
use serde::Deserialize;
use serde_json::json;

const RUN: &str = "routing";
const TURN: &str = "golden-turn";

#[derive(Deserialize)]
struct Ref {
    sha256: String,
}

#[derive(Deserialize)]
struct FinishedRefs {
    receipt_ref: Option<Ref>,
    usage_ref: Option<Ref>,
}

#[derive(Deserialize)]
struct DiffRefs {
    diff_ref: Ref,
}

fn fixture(provider: &str) -> Result<Connection> {
    let mut db = initialize(Connection::open_in_memory()?)?;
    request(&mut db, json!({"op":"start"}))?;
    request(
        &mut db,
        json!({"op":"configure","profile":{"protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual"}}),
    )?;
    reserve_provider_turn(&mut db, TURN, "core", provider)?;
    Ok(db)
}

/// Decode one adapter wire line into the outcome the worker hands to settlement.
fn outcome(service: &str, line: &str) -> Result<AdapterOutcome> {
    Ok(match AdapterFrame::decode(line.as_bytes())? {
        AdapterFrame::Receipt(receipt) => AdapterOutcome::Complete(receipt),
        AdapterFrame::Fault {
            fault,
            partial_receipt,
        } => AdapterOutcome::Failed {
            fault: EngineFault::from_provider(service, fault, FaultIds::turn(RUN, TURN)),
            partial: partial_receipt,
        },
        _ => bail!("golden input must be a receipt or fault frame"),
    })
}

fn update(db: &mut Connection, fact: &str) -> Result<()> {
    let frame: Box<serde_json::value::RawValue> = serde_json::from_str(fact)?;
    let pulse = crate::turn_facts::PulseUpdate::decode(&frame)?;
    crate::turn_settlement::update(db, RUN, TURN, Some(pulse))?;
    Ok(())
}

/// Settle the turn as `journal_actor` does and return the reply bytes.
fn settle(db: &mut Connection, outcome: AdapterOutcome) -> Result<String> {
    let reply = CommandReply::Encoded(crate::turn_settlement::finish(db, RUN, TURN, outcome)?.into_raw());
    let CommandReply::Encoded(raw) = reply else {
        bail!("settlement reply must be pre-encoded");
    };
    Ok(raw.get().to_owned())
}

fn blob(db: &Connection, sha: &str) -> Result<String> {
    let body: Vec<u8> = db.query_row("SELECT body FROM blobs WHERE sha256=?", [sha], |row| {
        row.get(0)
    })?;
    Ok(String::from_utf8(body)?)
}

fn payloads(db: &Connection, kind: &str) -> Result<Vec<String>> {
    Ok(db
        .prepare(
            "SELECT payload FROM events WHERE run=? AND kind=?
             AND cause=(SELECT seq FROM jobs WHERE run=? AND id=?) ORDER BY seq",
        )?
        .query_map(params![RUN, kind, RUN, TURN], |row| row.get(0))?
        .collect::<Result<Vec<String>, _>>()?)
}

/// Render every frozen byte for the settled turn as labelled lines.
fn capture(db: &Connection, reply: Option<&str>) -> Result<String> {
    let mut lines = Vec::new();
    let result: Option<String> = db
        .query_row(
            "SELECT result FROM turns WHERE run=? AND id=?",
            params![RUN, TURN],
            |row| row.get(0),
        )
        .optional()?
        .flatten();
    lines.push(format!(
        "result: {}",
        result.context("turn result missing")?
    ));
    if let Some(reply) = reply {
        lines.push(format!("reply: {reply}"));
    }
    for message in payloads(db, "message.completed")? {
        lines.push(format!("message.completed: {message}"));
    }
    for tool in payloads(db, "tool.finished")? {
        lines.push(format!("tool.finished: {tool}"));
    }
    for diff in payloads(db, "turn.diff")? {
        let refs: DiffRefs = serde_json::from_str(&diff)?;
        lines.push(format!("turn.diff: {diff}"));
        lines.push(format!(
            "diff manifest: {}",
            blob(db, &refs.diff_ref.sha256)?
        ));
    }
    let [finished] = payloads(db, "turn.finished")?
        .try_into()
        .map_err(|_| anyhow::anyhow!("expected exactly one turn.finished"))?;
    let refs: FinishedRefs = serde_json::from_str(&finished)?;
    lines.push(format!("turn.finished: {finished}"));
    if let Some(receipt) = refs.receipt_ref {
        lines.push(format!("receipt sha: {}", receipt.sha256));
        lines.push(format!("receipt blob: {}", blob(db, &receipt.sha256)?));
    }
    if let Some(usage) = refs.usage_ref {
        lines.push(format!("usage sha: {}", usage.sha256));
        lines.push(format!("usage blob: {}", blob(db, &usage.sha256)?));
    }
    Ok(lines.iter().map(|line| squeeze(line)).collect::<Vec<_>>().join("\n"))
}

/// Replace runs of 32 or more identical characters with `<c*N>`.
fn squeeze(line: &str) -> String {
    let mut out = String::new();
    let mut chars = line.chars().peekable();
    while let Some(current) = chars.next() {
        let mut count = 1;
        while chars.peek() == Some(&current) {
            chars.next();
            count += 1;
        }
        if count >= 32 {
            out.push_str(&format!("<{current}*{count}>"));
        } else {
            out.extend(std::iter::repeat_n(current, count));
        }
    }
    out
}

/// Compare line by line so a failure names the frozen field that moved.
fn assert_golden(case: &str, actual: &str, expected: &str) {
    if actual != expected {
        // Re-capture after an intended change: paste this block over the literal.
        println!("=== GOLDEN {case} ===\n{actual}\n=== END ===");
    }
    let actual_lines: Vec<_> = actual.lines().collect();
    let expected_lines: Vec<_> = expected.lines().collect();
    for (index, (left, right)) in actual_lines.iter().zip(&expected_lines).enumerate() {
        assert_eq!(left, right, "case {case}: golden line {index} changed");
    }
    assert_eq!(
        actual_lines.len(),
        expected_lines.len(),
        "case {case}: golden line count changed"
    );
}

fn run_receipt(provider: &str, line: &str) -> Result<String> {
    let mut db = fixture(provider)?;
    let reply = settle(&mut db, outcome(provider, line)?)?;
    capture(&db, Some(&reply))
}

const CODEX_FAULT_PARTIAL: &str = r#"{"version":2,"kind":"fault","fault":{"code":"provider_disconnected","cause":"Codex app-server closed the stream","stage":"provider","upstream_status":null,"retryable":false},"partial_receipt":{"version":2,"kind":"receipt","provider":"codex","thread":"thr-c","turn":"turn-c","messages":[{"message_id":"msg-c0","index":0,"phase":"commentary","text":"Reading the module","stream_final":true},{"message_id":"msg-c1","index":1,"phase":"final","text":"The fix is","stream_final":false}],"usage":null,"history_verified":false}}"#;

/// Legacy reader: a receipt the retired provider wrote before removal still
/// decodes, so recorded history stays readable. Nothing dispatches it.
fn legacy_decode(line: &str) -> Result<AdapterOutcome> {
    outcome("codex", line)
}

#[test]
fn legacy_codex_complete_resident_session_decodes() -> Result<()> {
    let decoded = legacy_decode(
        r#"{"version":2,"kind":"receipt","provider":"codex","model":"gpt-5.2-codex","thread":"thr-a","turn":"turn-a","messages":[{"message_id":"msg-a0","index":0,"phase":"commentary","text":"Checking the tests","stream_final":true},{"message_id":"msg-a1","index":1,"phase":"final","text":"All tests pass.","stream_final":true}],"usage":{"inputTokens":1200,"cachedInputTokens":800,"outputTokens":45,"reasoningOutputTokens":12,"totalTokens":1245},"session_reusable":true,"provider_thread_binding":"resume","dynamic_agent_tools":true,"dynamic_agent_sources":[{"source":"plugin","plugin":"github","name":"search_issues"},{"source":"mcp","plugin":"linear","name":"get_issue"}]}"#,
    )?;
    ensure!(matches!(decoded, AdapterOutcome::Complete(_)), "A must decode as a receipt");
    Ok(())
}

#[test]
fn legacy_codex_archival_read_decodes() -> Result<()> {
    let decoded = legacy_decode(
        r#"{"version":2,"kind":"receipt","provider":"codex","model":"gpt-5.2-codex","thread":"thr-b","turn":"turn-b","messages":[{"message_id":"msg-b0","index":0,"phase":"final","text":"Recovered answer","stream_final":true}],"usage":{"inputTokens":10,"cachedInputTokens":0,"outputTokens":3,"reasoningOutputTokens":0,"totalTokens":13},"history_verified":true}"#,
    )?;
    ensure!(matches!(decoded, AdapterOutcome::Complete(_)), "B must decode as a receipt");
    Ok(())
}

#[test]
fn legacy_codex_partial_fault_decodes() -> Result<()> {
    let decoded = legacy_decode(CODEX_FAULT_PARTIAL)?;
    ensure!(
        matches!(decoded, AdapterOutcome::Failed { partial: Some(_), .. }),
        "C must decode as a fault carrying its partial receipt"
    );
    Ok(())
}

#[test]
fn reservation_refuses_the_retired_provider() {
    let refused = fixture("codex").err().map(|error| format!("{error:#}"));
    assert!(
        refused.as_deref().is_some_and(|cause| cause.contains("provider_retired")),
        "reservation admitted the retired provider: {refused:?}"
    );
}

#[test]
fn d_inkling_complete() -> Result<()> {
    let actual = run_receipt(
        "inkling-2-mini",
        r#"{"version":2,"kind":"receipt","provider":"inkling-2-mini","organization":"org_golden","usage_record_id":"ur_123","funding_source":"credits","model":"inkling-2-mini-2026-11","thread":null,"turn":"resp_d","usage":{"input_tokens":30,"input_tokens_details":{"cached_tokens":0},"output_tokens":9,"output_tokens_details":{"reasoning_tokens":0},"total_tokens":39},"checkpoint":"ckpt-7","fixture":null,"history_verified":false,"messages":[{"message_id":"msg_d/0","index":0,"phase":"final","text":"Inkling answer","stream_final":true}]}"#,
    )?;
    assert_golden("D", &actual, r#"result: {"checkpoint":"ckpt-7","fixture":null,"funding_source":"credits","history_verified":false,"messages":[{"index":0,"message_id":"msg_d/0","phase":"final","stream_final":true,"text":"Inkling answer"}],"model":"inkling-2-mini-2026-11","organization":"org_golden","provider":"inkling-2-mini","seq":5,"thread":null,"turn":"resp_d","usage":{"input_tokens":30,"input_tokens_details":{"cached_tokens":0},"output_tokens":9,"output_tokens_details":{"reasoning_tokens":0},"total_tokens":39},"usage_record_id":"ur_123"}
reply: {"checkpoint":"ckpt-7","fixture":null,"funding_source":"credits","history_verified":false,"messages":[{"index":0,"message_id":"msg_d/0","phase":"final","stream_final":true,"text":"Inkling answer"}],"model":"inkling-2-mini-2026-11","organization":"org_golden","provider":"inkling-2-mini","seq":5,"thread":null,"turn":"resp_d","usage":{"input_tokens":30,"input_tokens_details":{"cached_tokens":0},"output_tokens":9,"output_tokens_details":{"reasoning_tokens":0},"total_tokens":39},"usage_record_id":"ur_123"}
message.completed: {"actor":"core","index":0,"message_id":"msg_d/0","phase":"final","role":"core","stream_final":true,"text":"Inkling answer"}
turn.finished: {"message_ids":["msg_d/0"],"outcome":{"kind":"completed"},"provider":"inkling-2-mini","receipt_ref":{"bytes":498,"sha256":"05493dcb6f31c3e6fe6917720215320e8c3142d97e969e74b9f87fa6545fc24d"},"role":"core","usage":{"input_tokens":30,"input_tokens_details":{"cached_tokens":0},"output_tokens":9,"output_tokens_details":{"reasoning_tokens":0},"total_tokens":39}}
receipt sha: 05493dcb6f31c3e6fe6917720215320e8c3142d97e969e74b9f87fa6545fc24d
receipt blob: {"checkpoint":"ckpt-7","fixture":null,"funding_source":"credits","history_verified":false,"messages":[{"index":0,"message_id":"msg_d/0","phase":"final","stream_final":true,"text":"Inkling answer"}],"model":"inkling-2-mini-2026-11","organization":"org_golden","provider":"inkling-2-mini","thread":null,"turn":"resp_d","usage":{"input_tokens":30,"input_tokens_details":{"cached_tokens":0},"output_tokens":9,"output_tokens_details":{"reasoning_tokens":0},"total_tokens":39},"usage_record_id":"ur_123"}"#);
    Ok(())
}

/// Case D with the receipt shape `shoal.py` writes today: a typed `accounting`
/// block (`accounting.py`) instead of flat `usage_record_id`/`funding_source`.
/// The block is a provider-specific key: it reaches the result, reply and
/// receipt blob with its content intact, re-encoded in the engine's canonical
/// key order like every other extra (case I). Case D keeps the legacy flat shape.
#[test]
fn d_inkling_complete_with_typed_accounting() -> Result<()> {
    let line = r#"{"version":2,"kind":"receipt","provider":"inkling-2-mini","organization":"org_golden","request_idempotency_key":"key_d","shoal_receipt_id":"rcpt_d","accounting":{"usage_record":{"status":"unreported","reason":"not_reported_by_shoal"},"funding_source":{"status":"reported","value":"credits"}},"pricing":null,"model":"inkling-2-mini-2026-11","thread":null,"turn":"resp_d","usage":{"input_tokens":30,"input_tokens_details":{"cached_tokens":0},"output_tokens":9,"output_tokens_details":{"reasoning_tokens":0},"total_tokens":39},"checkpoint":"ckpt-7","fixture":null,"history_verified":false,"messages":[{"message_id":"msg_d/0","index":0,"phase":"final","text":"Inkling answer","stream_final":true}]}"#;
    let actual = run_receipt("inkling-2-mini", line)?;
    assert_golden("D-accounting", &actual, r#"result: {"accounting":{"funding_source":{"status":"reported","value":"credits"},"usage_record":{"reason":"not_reported_by_shoal","status":"unreported"}},"checkpoint":"ckpt-7","fixture":null,"history_verified":false,"messages":[{"index":0,"message_id":"msg_d/0","phase":"final","stream_final":true,"text":"Inkling answer"}],"model":"inkling-2-mini-2026-11","organization":"org_golden","pricing":null,"provider":"inkling-2-mini","request_idempotency_key":"key_d","seq":5,"shoal_receipt_id":"rcpt_d","thread":null,"turn":"resp_d","usage":{"input_tokens":30,"input_tokens_details":{"cached_tokens":0},"output_tokens":9,"output_tokens_details":{"reasoning_tokens":0},"total_tokens":39}}
reply: {"accounting":{"funding_source":{"status":"reported","value":"credits"},"usage_record":{"reason":"not_reported_by_shoal","status":"unreported"}},"checkpoint":"ckpt-7","fixture":null,"history_verified":false,"messages":[{"index":0,"message_id":"msg_d/0","phase":"final","stream_final":true,"text":"Inkling answer"}],"model":"inkling-2-mini-2026-11","organization":"org_golden","pricing":null,"provider":"inkling-2-mini","request_idempotency_key":"key_d","seq":5,"shoal_receipt_id":"rcpt_d","thread":null,"turn":"resp_d","usage":{"input_tokens":30,"input_tokens_details":{"cached_tokens":0},"output_tokens":9,"output_tokens_details":{"reasoning_tokens":0},"total_tokens":39}}
message.completed: {"actor":"core","index":0,"message_id":"msg_d/0","phase":"final","role":"core","stream_final":true,"text":"Inkling answer"}
turn.finished: {"message_ids":["msg_d/0"],"outcome":{"kind":"completed"},"provider":"inkling-2-mini","receipt_ref":{"bytes":665,"sha256":"5f87f0fbaddee91b39ac3a5dc94073dc0ada90156d9ae4c84517e67bf0340db2"},"role":"core","usage":{"input_tokens":30,"input_tokens_details":{"cached_tokens":0},"output_tokens":9,"output_tokens_details":{"reasoning_tokens":0},"total_tokens":39}}
receipt sha: 5f87f0fbaddee91b39ac3a5dc94073dc0ada90156d9ae4c84517e67bf0340db2
receipt blob: {"accounting":{"funding_source":{"status":"reported","value":"credits"},"usage_record":{"reason":"not_reported_by_shoal","status":"unreported"}},"checkpoint":"ckpt-7","fixture":null,"history_verified":false,"messages":[{"index":0,"message_id":"msg_d/0","phase":"final","stream_final":true,"text":"Inkling answer"}],"model":"inkling-2-mini-2026-11","organization":"org_golden","pricing":null,"provider":"inkling-2-mini","request_idempotency_key":"key_d","shoal_receipt_id":"rcpt_d","thread":null,"turn":"resp_d","usage":{"input_tokens":30,"input_tokens_details":{"cached_tokens":0},"output_tokens":9,"output_tokens_details":{"reasoning_tokens":0},"total_tokens":39}}"#);
    Ok(())
}

#[test]
fn d_inkling_partial_with_null_usage() -> Result<()> {
    let actual = run_receipt(
        "inkling-2-mini",
        r#"{"version":2,"kind":"fault","fault":{"code":"provider_unavailable","cause":"Responses stream ended","stage":"provider","upstream_status":503,"retryable":false},"partial_receipt":{"version":2,"kind":"receipt","provider":"inkling-2-mini","thread":null,"turn":"resp_dp","messages":[{"message_id":"msg_dp/0","index":0,"phase":"final","text":"Half an ans","stream_final":false}],"usage":null,"history_verified":false}}"#,
    )?;
    assert_golden("D-partial", &actual, r#"result: {"fault":{"cause":"Responses stream ended","code":"provider_unavailable","ids":{"run":"routing","turn":"golden-turn"},"in_doubt":false,"label":"Provider unavailable","retryable":false,"service":"inkling-2-mini","stage":"provider","upstream_status":503},"id":"golden-turn","outcome":"failed","partial_receipt":{"history_verified":false,"kind":"receipt","messages":[{"index":0,"message_id":"msg_dp/0","phase":"final","stream_final":false,"text":"Half an ans"}],"provider":"inkling-2-mini","thread":null,"turn":"resp_dp","usage":null,"version":2},"partial_text":"Half an ans","provider":"inkling-2-mini","reason":"provider_unavailable","role":"core","seq":5,"upstream_acceptance":"accepted"}
reply: {"fault":{"cause":"Responses stream ended","code":"provider_unavailable","ids":{"run":"routing","turn":"golden-turn"},"in_doubt":false,"label":"Provider unavailable","retryable":false,"service":"inkling-2-mini","stage":"provider","upstream_status":503},"id":"golden-turn","outcome":"failed","partial_receipt":{"history_verified":false,"kind":"receipt","messages":[{"index":0,"message_id":"msg_dp/0","phase":"final","stream_final":false,"text":"Half an ans"}],"provider":"inkling-2-mini","thread":null,"turn":"resp_dp","usage":null,"version":2},"partial_text":"Half an ans","provider":"inkling-2-mini","reason":"provider_unavailable","role":"core","seq":5,"upstream_acceptance":"accepted"}
message.completed: {"actor":"core","index":0,"message_id":"msg_dp/0","phase":"final","role":"core","stream_final":false,"text":"Half an ans"}
turn.finished: {"fault":{"cause":"Responses stream ended","code":"provider_unavailable","ids":{"run":"routing","turn":"golden-turn"},"in_doubt":false,"label":"Provider unavailable","retryable":false,"service":"inkling-2-mini","stage":"provider","upstream_status":503},"message_ids":["msg_dp/0"],"outcome":{"kind":"failed"},"provider":"inkling-2-mini","receipt_ref":{"bytes":234,"sha256":"62b466eefb06e0309b930be77dfd6978ee43830c98134195c04c234bf7c91fa0"},"role":"core","upstream_acceptance":"accepted","usage":null}
receipt sha: 62b466eefb06e0309b930be77dfd6978ee43830c98134195c04c234bf7c91fa0
receipt blob: {"history_verified":false,"kind":"receipt","messages":[{"index":0,"message_id":"msg_dp/0","phase":"final","stream_final":false,"text":"Half an ans"}],"provider":"inkling-2-mini","thread":null,"turn":"resp_dp","usage":null,"version":2}"#);
    Ok(())
}

#[test]
fn e_swarms_dispatch_receipt() -> Result<()> {
    let actual = run_receipt(
        "synth-swarms",
        r#"{"version":2,"kind":"receipt","provider":"synth-swarms","organization":"org_golden","request":"idem-e","remote_run":"run_e","state":"queued","ceiling":"5.00","charge":null}"#,
    )?;
    assert_golden("E", &actual, r#"result: {"ceiling":"5.00","charge":null,"organization":"org_golden","provider":"synth-swarms","remote_run":"run_e","request":"idem-e","seq":4,"state":"queued"}
reply: {"ceiling":"5.00","charge":null,"organization":"org_golden","provider":"synth-swarms","remote_run":"run_e","request":"idem-e","seq":4,"state":"queued"}
turn.finished: {"message_ids":[],"outcome":{"kind":"completed"},"provider":"synth-swarms","receipt_ref":{"bytes":143,"sha256":"a913839d74d4282a547bde5b4a82193fe0f966bcd4cac2dce2cfa2b3626709fd"},"role":"core"}
receipt sha: a913839d74d4282a547bde5b4a82193fe0f966bcd4cac2dce2cfa2b3626709fd
receipt blob: {"ceiling":"5.00","charge":null,"organization":"org_golden","provider":"synth-swarms","remote_run":"run_e","request":"idem-e","state":"queued"}"#);
    Ok(())
}

#[test]
fn f_rust_built_partial_after_deadline() -> Result<()> {
    // `AdapterStream::partial_receipt` (adapter_stream.rs:244) needs a live
    // `Turn` with a journal handle; this is the exact shape it builds, paired
    // with the worker's deadline fault (worker.rs:269).
    let mut db = fixture("inkling-2-mini")?;
    let fault = EngineFault::new(
        "inkling-2-mini",
        Stage::Adapter,
        FaultCode::Deadline,
        "adapter exceeded turn deadline",
        FaultIds::turn(RUN, TURN),
    );
    let partial = json!({
        "provider": "inkling-2-mini", "turn": TURN, "thread": null,
        "messages": [
            {"message_id":"msg-f0","index":0,"phase":"commentary","text":"Done reading","stream_final":true},
            {"message_id":"msg-f1","index":1,"phase":"final","text":"Partial fin","stream_final":false},
        ],
    });
    let reply = settle(
        &mut db,
        AdapterOutcome::Failed {
            fault,
            partial: Some(serde_json::from_value(partial)?),
        },
    )?;
    let actual = capture(&db, Some(&reply))?;
    assert_golden("F", &actual, r#"result: {"fault":{"cause":"adapter exceeded turn deadline","code":"deadline","ids":{"run":"routing","turn":"golden-turn"},"in_doubt":false,"label":"Turn timed out","retryable":false,"service":"inkling-2-mini","stage":"adapter","upstream_status":null},"id":"golden-turn","outcome":"cancelled","partial_receipt":{"messages":[{"index":0,"message_id":"msg-f0","phase":"commentary","stream_final":true,"text":"Done reading"},{"index":1,"message_id":"msg-f1","phase":"final","stream_final":false,"text":"Partial fin"}],"provider":"inkling-2-mini","thread":null,"turn":"golden-turn"},"partial_text":"Done readingPartial fin","provider":"inkling-2-mini","reason":"deadline","role":"core","seq":6,"upstream_acceptance":"accepted"}
reply: {"fault":{"cause":"adapter exceeded turn deadline","code":"deadline","ids":{"run":"routing","turn":"golden-turn"},"in_doubt":false,"label":"Turn timed out","retryable":false,"service":"inkling-2-mini","stage":"adapter","upstream_status":null},"id":"golden-turn","outcome":"cancelled","partial_receipt":{"messages":[{"index":0,"message_id":"msg-f0","phase":"commentary","stream_final":true,"text":"Done reading"},{"index":1,"message_id":"msg-f1","phase":"final","stream_final":false,"text":"Partial fin"}],"provider":"inkling-2-mini","thread":null,"turn":"golden-turn"},"partial_text":"Done readingPartial fin","provider":"inkling-2-mini","reason":"deadline","role":"core","seq":6,"upstream_acceptance":"accepted"}
message.completed: {"actor":"core","index":0,"message_id":"msg-f0","phase":"commentary","role":"core","stream_final":true,"text":"Done reading"}
message.completed: {"actor":"core","index":1,"message_id":"msg-f1","phase":"final","role":"core","stream_final":false,"text":"Partial fin"}
turn.finished: {"fault":{"cause":"adapter exceeded turn deadline","code":"deadline","ids":{"run":"routing","turn":"golden-turn"},"in_doubt":false,"label":"Turn timed out","retryable":false,"service":"inkling-2-mini","stage":"adapter","upstream_status":null},"message_ids":["msg-f0","msg-f1"],"outcome":{"kind":"cancelled","reason":"deadline"},"provider":"inkling-2-mini","receipt_ref":{"bytes":266,"sha256":"4eb0a59e545b4d618583bb41db7fa17f25693c6310dc283019a00176e2345c3d"},"role":"core","upstream_acceptance":"accepted"}
receipt sha: 4eb0a59e545b4d618583bb41db7fa17f25693c6310dc283019a00176e2345c3d
receipt blob: {"messages":[{"index":0,"message_id":"msg-f0","phase":"commentary","stream_final":true,"text":"Done reading"},{"index":1,"message_id":"msg-f1","phase":"final","stream_final":false,"text":"Partial fin"}],"provider":"inkling-2-mini","thread":null,"turn":"golden-turn"}"#);
    Ok(())
}

fn inkling_receipt(texts: &[&str]) -> String {
    let messages: Vec<_> = texts
        .iter()
        .enumerate()
        .map(|(index, text)| {
            json!({"message_id":format!("msg-g{index}"),"index":index,"phase":"final","text":text,"stream_final":true})
        })
        .collect();
    json!({"version":2,"kind":"receipt","provider":"inkling-2-mini","thread":null,"turn":"turn-g","messages":messages,"usage":null})
        .to_string()
}

#[test]
fn g_escaped_length_exceeds_limit_while_raw_length_fits() -> Result<()> {
    // 50,000 quotes: raw 50,000 bytes, JSON-escaped 100,002 > 98,304.
    let text = "\"".repeat(50_000);
    let actual = run_receipt("inkling-2-mini", &inkling_receipt(&[&text]))?;
    assert_golden("G-escaped", &actual, r#"result: {"messages":[{"index":0,"message_id":"msg-g0","phase":"final","stream_final":true,"text_ref":{"bytes":50000,"sha256":"da362e736698e50937b1da5347ca9864f7b0cae504c6b49f13af19ccb1f9de07"}}],"provider":"inkling-2-mini","seq":5,"thread":null,"turn":"turn-g","usage":null}
reply: {"messages":[{"index":0,"message_id":"msg-g0","phase":"final","stream_final":true,"text_ref":{"bytes":50000,"sha256":"da362e736698e50937b1da5347ca9864f7b0cae504c6b49f13af19ccb1f9de07"}}],"provider":"inkling-2-mini","seq":5,"thread":null,"turn":"turn-g","usage":null}
message.completed: {"actor":"core","index":0,"message_id":"msg-g0","phase":"final","role":"core","stream_final":true,"text_ref":{"bytes":50000,"sha256":"da362e736698e50937b1da5347ca9864f7b0cae504c6b49f13af19ccb1f9de07"}}
turn.finished: {"message_ids":["msg-g0"],"outcome":{"kind":"completed"},"provider":"inkling-2-mini","receipt_ref":{"bytes":258,"sha256":"472bd87c5759802bffad27de328d93d6186eee7430cf75f4ac4a231c3c90a705"},"role":"core","usage":null}
receipt sha: 472bd87c5759802bffad27de328d93d6186eee7430cf75f4ac4a231c3c90a705
receipt blob: {"messages":[{"index":0,"message_id":"msg-g0","phase":"final","stream_final":true,"text_ref":{"bytes":50000,"sha256":"da362e736698e50937b1da5347ca9864f7b0cae504c6b49f13af19ccb1f9de07"}}],"provider":"inkling-2-mini","thread":null,"turn":"turn-g","usage":null}"#);
    Ok(())
}

#[test]
fn g_text_exactly_at_the_inline_limit() -> Result<()> {
    // 98,302 bytes encode to exactly 98,304 with quotes and stay inline.
    let text = "a".repeat(98_302);
    let actual = run_receipt("inkling-2-mini", &inkling_receipt(&[&text]))?;
    assert_golden("G-at-limit", &actual, r#"result: {"messages":[{"index":0,"message_id":"msg-g0","phase":"final","stream_final":true,"text":"<a*98302>"}],"provider":"inkling-2-mini","seq":5,"thread":null,"turn":"turn-g","usage":null}
reply: {"messages":[{"index":0,"message_id":"msg-g0","phase":"final","stream_final":true,"text":"<a*98302>"}],"provider":"inkling-2-mini","seq":5,"thread":null,"turn":"turn-g","usage":null}
message.completed: {"actor":"core","index":0,"message_id":"msg-g0","phase":"final","role":"core","stream_final":true,"text":"<a*98302>"}
turn.finished: {"message_ids":["msg-g0"],"outcome":{"kind":"completed"},"provider":"inkling-2-mini","receipt_ref":{"bytes":98467,"sha256":"62223bb6db2c8ed7e6970bec08f87c496de34499576a56b645cb742cad5d088a"},"role":"core","usage":null}
receipt sha: 62223bb6db2c8ed7e6970bec08f87c496de34499576a56b645cb742cad5d088a
receipt blob: {"messages":[{"index":0,"message_id":"msg-g0","phase":"final","stream_final":true,"text":"<a*98302>"}],"provider":"inkling-2-mini","thread":null,"turn":"turn-g","usage":null}"#);
    Ok(())
}

#[test]
fn g_text_one_byte_over_the_inline_limit() -> Result<()> {
    let text = "a".repeat(98_303);
    let actual = run_receipt("inkling-2-mini", &inkling_receipt(&[&text]))?;
    assert_golden("G-over-limit", &actual, r#"result: {"messages":[{"index":0,"message_id":"msg-g0","phase":"final","stream_final":true,"text_ref":{"bytes":98303,"sha256":"9d53afe93093cd300e2d723901b35fe6d5aeaed0f409595cddb2b7e643fa7d48"}}],"provider":"inkling-2-mini","seq":5,"thread":null,"turn":"turn-g","usage":null}
reply: {"messages":[{"index":0,"message_id":"msg-g0","phase":"final","stream_final":true,"text_ref":{"bytes":98303,"sha256":"9d53afe93093cd300e2d723901b35fe6d5aeaed0f409595cddb2b7e643fa7d48"}}],"provider":"inkling-2-mini","seq":5,"thread":null,"turn":"turn-g","usage":null}
message.completed: {"actor":"core","index":0,"message_id":"msg-g0","phase":"final","role":"core","stream_final":true,"text_ref":{"bytes":98303,"sha256":"9d53afe93093cd300e2d723901b35fe6d5aeaed0f409595cddb2b7e643fa7d48"}}
turn.finished: {"message_ids":["msg-g0"],"outcome":{"kind":"completed"},"provider":"inkling-2-mini","receipt_ref":{"bytes":258,"sha256":"441032a8ae4ee4d4277d4d21723e84cf76c54b96d6006f34ed88ea9883dc0107"},"role":"core","usage":null}
receipt sha: 441032a8ae4ee4d4277d4d21723e84cf76c54b96d6006f34ed88ea9883dc0107
receipt blob: {"messages":[{"index":0,"message_id":"msg-g0","phase":"final","stream_final":true,"text_ref":{"bytes":98303,"sha256":"9d53afe93093cd300e2d723901b35fe6d5aeaed0f409595cddb2b7e643fa7d48"}}],"provider":"inkling-2-mini","thread":null,"turn":"turn-g","usage":null}"#);
    Ok(())
}

#[test]
fn g_cumulative_budget_crosses_at_the_second_message() -> Result<()> {
    let first = "x".repeat(60_000);
    let second = "y".repeat(60_000);
    let actual = run_receipt("inkling-2-mini", &inkling_receipt(&[&first, &second]))?;
    assert_golden("G-cumulative", &actual, r#"result: {"messages":[{"index":0,"message_id":"msg-g0","phase":"final","stream_final":true,"text":"<x*60000>"},{"index":1,"message_id":"msg-g1","phase":"final","stream_final":true,"text_ref":{"bytes":60000,"sha256":"3871d3653a191bda1576de7206703ce27e79f99882cd73f1d6a02802513d982f"}}],"provider":"inkling-2-mini","seq":6,"thread":null,"turn":"turn-g","usage":null}
reply: {"messages":[{"index":0,"message_id":"msg-g0","phase":"final","stream_final":true,"text":"<x*60000>"},{"index":1,"message_id":"msg-g1","phase":"final","stream_final":true,"text_ref":{"bytes":60000,"sha256":"3871d3653a191bda1576de7206703ce27e79f99882cd73f1d6a02802513d982f"}}],"provider":"inkling-2-mini","seq":6,"thread":null,"turn":"turn-g","usage":null}
message.completed: {"actor":"core","index":0,"message_id":"msg-g0","phase":"final","role":"core","stream_final":true,"text":"<x*60000>"}
message.completed: {"actor":"core","index":1,"message_id":"msg-g1","phase":"final","role":"core","stream_final":true,"text":"<y*60000>"}
turn.finished: {"message_ids":["msg-g0","msg-g1"],"outcome":{"kind":"completed"},"provider":"inkling-2-mini","receipt_ref":{"bytes":60338,"sha256":"c046e8d58eb6ace78bbeed91bec93ac451280d2c1902cf6563b994f6c7070adc"},"role":"core","usage":null}
receipt sha: c046e8d58eb6ace78bbeed91bec93ac451280d2c1902cf6563b994f6c7070adc
receipt blob: {"messages":[{"index":0,"message_id":"msg-g0","phase":"final","stream_final":true,"text":"<x*60000>"},{"index":1,"message_id":"msg-g1","phase":"final","stream_final":true,"text_ref":{"bytes":60000,"sha256":"3871d3653a191bda1576de7206703ce27e79f99882cd73f1d6a02802513d982f"}}],"provider":"inkling-2-mini","thread":null,"turn":"turn-g","usage":null}"#);
    Ok(())
}

#[test]
fn g_oversized_partial_text() -> Result<()> {
    let text = "b".repeat(98_303);
    let line = json!({"version":2,"kind":"fault","fault":{"code":"provider_disconnected","cause":"closed","stage":"provider","upstream_status":null,"retryable":false},
        "partial_receipt":{"version":2,"kind":"receipt","provider":"inkling-2-mini","thread":null,"turn":"turn-gp",
        "messages":[{"message_id":"msg-gp0","index":0,"phase":"final","text":text,"stream_final":false}],"usage":null,"history_verified":false}})
    .to_string();
    let actual = run_receipt("inkling-2-mini", &line)?;
    assert_golden("G-partial", &actual, r#"result: {"fault":{"cause":"closed","code":"provider_disconnected","ids":{"run":"routing","turn":"golden-turn"},"in_doubt":false,"label":"Provider connection closed","retryable":false,"service":"inkling-2-mini","stage":"provider","upstream_status":null},"id":"golden-turn","outcome":"failed","partial_receipt":{"history_verified":false,"kind":"receipt","messages":[{"index":0,"message_id":"msg-gp0","phase":"final","stream_final":false,"text_ref":{"bytes":98303,"sha256":"224886bb5c348bbbfbabd42b699c7bbab0b62cd495da23a0fc2e4a3318a92743"}}],"provider":"inkling-2-mini","thread":null,"turn":"turn-gp","usage":null,"version":2},"partial_text_ref":{"bytes":98303,"sha256":"224886bb5c348bbbfbabd42b699c7bbab0b62cd495da23a0fc2e4a3318a92743"},"provider":"inkling-2-mini","reason":"provider_disconnected","role":"core","seq":5,"upstream_acceptance":"accepted"}
reply: {"fault":{"cause":"closed","code":"provider_disconnected","ids":{"run":"routing","turn":"golden-turn"},"in_doubt":false,"label":"Provider connection closed","retryable":false,"service":"inkling-2-mini","stage":"provider","upstream_status":null},"id":"golden-turn","outcome":"failed","partial_receipt":{"history_verified":false,"kind":"receipt","messages":[{"index":0,"message_id":"msg-gp0","phase":"final","stream_final":false,"text_ref":{"bytes":98303,"sha256":"224886bb5c348bbbfbabd42b699c7bbab0b62cd495da23a0fc2e4a3318a92743"}}],"provider":"inkling-2-mini","thread":null,"turn":"turn-gp","usage":null,"version":2},"partial_text_ref":{"bytes":98303,"sha256":"224886bb5c348bbbfbabd42b699c7bbab0b62cd495da23a0fc2e4a3318a92743"},"provider":"inkling-2-mini","reason":"provider_disconnected","role":"core","seq":5,"upstream_acceptance":"accepted"}
message.completed: {"actor":"core","index":0,"message_id":"msg-gp0","phase":"final","role":"core","stream_final":false,"text_ref":{"bytes":98303,"sha256":"224886bb5c348bbbfbabd42b699c7bbab0b62cd495da23a0fc2e4a3318a92743"}}
turn.finished: {"fault":{"cause":"closed","code":"provider_disconnected","ids":{"run":"routing","turn":"golden-turn"},"in_doubt":false,"label":"Provider connection closed","retryable":false,"service":"inkling-2-mini","stage":"provider","upstream_status":null},"message_ids":["msg-gp0"],"outcome":{"kind":"failed"},"provider":"inkling-2-mini","receipt_ref":{"bytes":315,"sha256":"54eacfe437f77b7a182764f7b835d4b0a5789252b5f321377dc542fdabd8c63a"},"role":"core","upstream_acceptance":"accepted","usage":null}
receipt sha: 54eacfe437f77b7a182764f7b835d4b0a5789252b5f321377dc542fdabd8c63a
receipt blob: {"history_verified":false,"kind":"receipt","messages":[{"index":0,"message_id":"msg-gp0","phase":"final","stream_final":false,"text_ref":{"bytes":98303,"sha256":"224886bb5c348bbbfbabd42b699c7bbab0b62cd495da23a0fc2e4a3318a92743"}}],"provider":"inkling-2-mini","thread":null,"turn":"turn-gp","usage":null,"version":2}"#);
    Ok(())
}

#[test]
fn h_usage_over_the_inline_limit_moves_to_usage_ref() -> Result<()> {
    let detail = "u".repeat(98_400);
    let line = format!(
        r#"{{"version":2,"kind":"receipt","provider":"inkling-2-mini","thread":null,"turn":"turn-h","messages":[{{"message_id":"msg-h0","index":0,"phase":"final","text":"ok","stream_final":true}}],"usage":{{"inputTokens":1,"outputTokens":1,"totalTokens":2,"detail":"{detail}"}},"session_reusable":false,"provider_thread_binding":"fresh","dynamic_agent_tools":false,"dynamic_agent_sources":[]}}"#
    );
    let actual = run_receipt("inkling-2-mini", &line)?;
    assert_golden("H", &actual, r#"result: {"dynamic_agent_sources":[],"dynamic_agent_tools":false,"messages":[{"index":0,"message_id":"msg-h0","phase":"final","stream_final":true,"text":"ok"}],"provider":"inkling-2-mini","provider_thread_binding":"fresh","seq":5,"session_reusable":false,"thread":null,"turn":"turn-h","usage":{"detail":"<u*98400>","inputTokens":1,"outputTokens":1,"totalTokens":2}}
reply: {"dynamic_agent_sources":[],"dynamic_agent_tools":false,"messages":[{"index":0,"message_id":"msg-h0","phase":"final","stream_final":true,"text":"ok"}],"provider":"inkling-2-mini","provider_thread_binding":"fresh","seq":5,"session_reusable":false,"thread":null,"turn":"turn-h","usage":{"detail":"<u*98400>","inputTokens":1,"outputTokens":1,"totalTokens":2}}
message.completed: {"actor":"core","index":0,"message_id":"msg-h0","phase":"final","role":"core","stream_final":true,"text":"ok"}
turn.finished: {"message_ids":["msg-h0"],"outcome":{"kind":"completed"},"provider":"inkling-2-mini","receipt_ref":{"bytes":98739,"sha256":"b469c9cc4a452a9c7418fd7d08d1feb79971aff25c7f3c2c43bd17f0866a9248"},"role":"core","usage_ref":{"bytes":98462,"sha256":"011f7530d9ea6cc88b6a781eea11c6c6c8f78736fbe009e17fb3e102ee195729"}}
receipt sha: b469c9cc4a452a9c7418fd7d08d1feb79971aff25c7f3c2c43bd17f0866a9248
receipt blob: {"dynamic_agent_sources":[],"dynamic_agent_tools":false,"messages":[{"index":0,"message_id":"msg-h0","phase":"final","stream_final":true,"text":"ok"}],"provider":"inkling-2-mini","provider_thread_binding":"fresh","session_reusable":false,"thread":null,"turn":"turn-h","usage":{"detail":"<u*98400>","inputTokens":1,"outputTokens":1,"totalTokens":2}}
usage sha: 011f7530d9ea6cc88b6a781eea11c6c6c8f78736fbe009e17fb3e102ee195729
usage blob: {"detail":"<u*98400>","inputTokens":1,"outputTokens":1,"totalTokens":2}"#);
    Ok(())
}

#[test]
fn i_extras_with_floats_u64_max_and_non_ascii() -> Result<()> {
    // Python emits `ensure_ascii=False`, so non-ASCII arrives as raw UTF-8.
    let actual = run_receipt(
        "inkling-2-mini",
        r#"{"version":2,"kind":"receipt","provider":"inkling-2-mini","thread":null,"turn":"turn-i","messages":[{"message_id":"msg-i0","index":0,"phase":"final","text":"héllo ✓ 漢字 😀 tab\tquote\"nl\n","stream_final":true}],"usage":{"inputTokens":18446744073709551615,"ratio":0.1,"cost":1e300,"delta":-2.5,"whole":3.0},"history_verified":true,"zeta_extra":{"float":0.30000000000000004,"max":18446744073709551615,"min":-9223372036854775808,"tiny":5e-324,"text":"naïve – ünïcödé 🚀","escape":"\u0001\u001f "}}"#,
    )?;
    assert_golden("I", &actual, r#"result: {"history_verified":true,"messages":[{"index":0,"message_id":"msg-i0","phase":"final","stream_final":true,"text":"héllo ✓ 漢字 😀 tab\tquote\"nl\n"}],"provider":"inkling-2-mini","seq":5,"thread":null,"turn":"turn-i","usage":{"cost":1e+300,"delta":-2.5,"inputTokens":18446744073709551615,"ratio":0.1,"whole":3.0},"zeta_extra":{"escape":"\u0001\u001f ","float":0.30000000000000004,"max":18446744073709551615,"min":-9223372036854775808,"text":"naïve – ünïcödé 🚀","tiny":5e-324}}
reply: {"history_verified":true,"messages":[{"index":0,"message_id":"msg-i0","phase":"final","stream_final":true,"text":"héllo ✓ 漢字 😀 tab\tquote\"nl\n"}],"provider":"inkling-2-mini","seq":5,"thread":null,"turn":"turn-i","usage":{"cost":1e+300,"delta":-2.5,"inputTokens":18446744073709551615,"ratio":0.1,"whole":3.0},"zeta_extra":{"escape":"\u0001\u001f ","float":0.30000000000000004,"max":18446744073709551615,"min":-9223372036854775808,"text":"naïve – ünïcödé 🚀","tiny":5e-324}}
message.completed: {"actor":"core","index":0,"message_id":"msg-i0","phase":"final","role":"core","stream_final":true,"text":"héllo ✓ 漢字 😀 tab\tquote\"nl\n"}
turn.finished: {"message_ids":["msg-i0"],"outcome":{"kind":"completed"},"provider":"inkling-2-mini","receipt_ref":{"bytes":486,"sha256":"66a5e1c3a8eb72aa10039e8aa71761008d303da6e5e4287875e5dfff9b3d6c6e"},"role":"core","usage":{"cost":1e+300,"delta":-2.5,"inputTokens":18446744073709551615,"ratio":0.1,"whole":3.0}}
receipt sha: 66a5e1c3a8eb72aa10039e8aa71761008d303da6e5e4287875e5dfff9b3d6c6e
receipt blob: {"history_verified":true,"messages":[{"index":0,"message_id":"msg-i0","phase":"final","stream_final":true,"text":"héllo ✓ 漢字 😀 tab\tquote\"nl\n"}],"provider":"inkling-2-mini","thread":null,"turn":"turn-i","usage":{"cost":1e+300,"delta":-2.5,"inputTokens":18446744073709551615,"ratio":0.1,"whole":3.0},"zeta_extra":{"escape":"\u0001\u001f ","float":0.30000000000000004,"max":18446744073709551615,"min":-9223372036854775808,"text":"naïve – ünïcödé 🚀","tiny":5e-324}}"#);
    Ok(())
}

#[test]
fn j_daemon_restart_with_open_tool_and_file_changes() -> Result<()> {
    let mut db = fixture("inkling-2-mini")?;
    update(
        &mut db,
        r#"{"kind":"tool.started","tool_id":"tool-j1","tool_kind":"command","target":"cargo test","actions":[{"type":"unknown","command":"cargo test"}]}"#,
    )?;
    update(
        &mut db,
        r#"{"kind":"tool.started","tool_id":"tool-j2","tool_kind":"command","target":"ls","actions":[]}"#,
    )?;
    update(
        &mut db,
        r#"{"kind":"tool.finished","tool_id":"tool-j2","tool_kind":"command","target":"ls","actions":[],"outcome":"completed","exit_code":0,"duration_ms":4,"preview":["src"],"omitted_lines":0}"#,
    )?;
    update(
        &mut db,
        r#"{"kind":"file.changed","tool_id":"tool-j1","path":"src/lib.rs","change":"update","diff":"@@ -1 +1 @@\n-a\n+b\n"}"#,
    )?;
    update(
        &mut db,
        r#"{"kind":"file.changed","path":"notes/ünï.md","change":"add","diff":"+hello\n"}"#,
    )?;
    update(
        &mut db,
        r#"{"kind":"message.completed","message_id":"msg-j0","index":0,"phase":"commentary","text":"Running tests","stream_final":true}"#,
    )?;
    // Changed expectation (SYN-6436 follow-up): this Inkling turn was reserved and
    // claimed but never stepped, so while its input rebuilds restart now parks it for
    // resume instead of cancelling it. J freezes the cancel that remains when its input
    // no longer rebuilds; the bytes are unchanged (the edit adds no fact).
    let mut resumable = fixture("inkling-2-mini")?;
    crate::turn_settlement::recover(&mut resumable)?;
    let parked: String =
        resumable.query_row("SELECT phase FROM jobs WHERE run=? AND id=?", params![RUN, TURN], |row| row.get(0))?;
    ensure!(parked == "awaiting_approval", "a rebuildable never-stepped turn must park, got {parked}");
    db.execute(
        "UPDATE events SET payload=json_set(payload,'$.context_ref.sha256','gone')
         WHERE run=?1 AND seq=(SELECT seq FROM jobs WHERE run=?1 AND id=?2)",
        params![RUN, TURN],
    )?;
    crate::turn_settlement::recover(&mut db)?;
    // `recover` discards the settlement reply, so J freezes no reply line.
    let actual = capture(&db, None)?;
    assert_golden("J", &actual, r#"result: {"fault":{"cause":"daemon restarted before adapter settlement","code":"daemon_restarted","ids":{"run":"routing","turn":"golden-turn"},"in_doubt":true,"label":"Harness restarted during the turn","retryable":false,"service":"engine","stage":"settlement","upstream_status":null},"id":"golden-turn","outcome":"cancelled","partial_text":"","provider":"inkling-2-mini","reason":"daemon_restarted","role":"core","seq":12,"upstream_acceptance":"unknown"}
message.completed: {"actor":"core","index":0,"message_id":"msg-j0","phase":"commentary","role":"core","stream_final":true,"text":"Running tests"}
tool.finished: {"actions":[],"duration_ms":4,"exit_code":0,"inferred":false,"kind":"command","omitted_lines":0,"outcome":"completed","preview":["src"],"role":"core","target":"ls","tool_id":"tool-j2","touched":[]}
tool.finished: {"actions":[{"command":"cargo test","type":"unknown"}],"inferred":true,"kind":"command","omitted_lines":0,"outcome":"cancelled","preview":[],"role":"core","target":"cargo test","tool_id":"tool-j1","touched":[]}
turn.diff: {"diff_ref":{"bytes":341,"sha256":"3ec7a62115f17b66e285ad073f341b80e815a7008680e2d1a1f50239081a1aba"},"turn":"golden-turn"}
diff manifest: {"changes":[{"change":"modify","diff_ref":{"bytes":18,"sha256":"e66fa3de3ec593c4b23137378a0b59e5d819381338db5491eac41874b05c698c"},"path":"src/lib.rs","seq":7,"tool_id":"tool-j1"},{"change":"add","diff_ref":{"bytes":7,"sha256":"d6d42da1393f60328455d0a78a25c1719e277486de5431816ecbd2190ec8c4ce"},"path":"notes/ünï.md","seq":8}],"version":1}
turn.finished: {"fault":{"cause":"daemon restarted before adapter settlement","code":"daemon_restarted","ids":{"run":"routing","turn":"golden-turn"},"in_doubt":true,"label":"Harness restarted during the turn","retryable":false,"service":"engine","stage":"settlement","upstream_status":null},"message_ids":["msg-j0"],"outcome":{"kind":"cancelled","reason":"daemon_restart"},"provider":"inkling-2-mini","role":"core","upstream_acceptance":"unknown"}"#);
    Ok(())
}

/// Step-protocol goldens (TEMPER_TOOL_LOOP.md §2, §4): the `step.receipt`
/// wire line `provider.py` emits, decoded through `StepFrame::decode`, and the
/// canonical bytes `step.answered` and the stepped turn receipt persist.
mod step_goldens {
    use anyhow::{Result, bail};

    use crate::adapter_frames::StepFrame;
    use crate::provider_receipt::canonical;
    use crate::step_receipt::tests::{expect, wire};
    use crate::step_receipt::{PartialStepReceipt, StepReceipt, StepsTurnReceipt, admit_step};

    const CALL: &str = r#"{"call_id":"c1","name":"read_file","arguments":"{\"path\":\"a\"}"}"#;

    fn frame(step: u32, calls: &str, text: &str) -> String {
        let body = wire(step, calls, text);
        format!(r#"{{"version":2,"kind":"step.receipt",{}"#, &body[1..])
    }

    fn decode(line: &str) -> Result<StepReceipt> {
        match StepFrame::decode(line.as_bytes())? {
            StepFrame::StepReceipt(receipt) => Ok(receipt),
            _ => bail!("expected step.receipt"),
        }
    }

    #[test]
    fn k_step_receipt_with_function_calls() -> Result<()> {
        let admitted = admit_step(decode(&frame(0, CALL, ""))?, &expect(0))?;
        super::assert_golden(
            "k_step_receipt_with_function_calls",
            admitted.canonical.get(),
            r#"{"accounting":{"funding_source":{"status":"reported","value":"fs_1"},"usage_record":{"reason":"not_reported_by_shoal","status":"unreported"}},"checkpoint":null,"fixture":false,"function_calls":[{"arguments":"{\"path\":\"a\"}","call_id":"c1","name":"read_file"}],"history_verified":false,"messages":[],"model":"inkling-2-mini","organization":null,"pricing":null,"provider":"inkling-2-mini","request_idempotency_key":"ab12","shoal_receipt_id":"rcpt_0","step":0,"turn":"resp_0","usage":{"input_tokens":20,"output_tokens":5,"total_tokens":25}}"#,
        );
        Ok(())
    }

    #[test]
    fn k_step_receipt_without_function_calls() -> Result<()> {
        let admitted = admit_step(decode(&frame(1, "", "done"))?, &expect(1))?;
        super::assert_golden(
            "k_step_receipt_without_function_calls",
            admitted.canonical.get(),
            r#"{"accounting":{"funding_source":{"status":"reported","value":"fs_1"},"usage_record":{"reason":"not_reported_by_shoal","status":"unreported"}},"checkpoint":null,"fixture":false,"function_calls":[],"history_verified":false,"messages":[{"index":0,"message_id":"m1","phase":"final","stream_final":true,"text":"done"}],"model":"inkling-2-mini","organization":null,"pricing":null,"provider":"inkling-2-mini","request_idempotency_key":"ab12","shoal_receipt_id":"rcpt_1","step":1,"turn":"resp_1","usage":{"input_tokens":20,"output_tokens":5,"total_tokens":25}}"#,
        );
        Ok(())
    }

    #[test]
    fn k_partial_step_receipt_on_the_fault_path() -> Result<()> {
        let line = r#"{"version":2,"kind":"fault","fault":{"code":"provider_protocol","stage":"provider","retryable":false,"upstream_status":null,"cause":"malformed_function_call: output[1] lacks string name"},"partial_receipt":{"version":2,"kind":"step.receipt","provider":"inkling-2-mini","turn":"resp_0","step":0,"messages":[{"message_id":"m0","index":0,"phase":"final","text":"half","stream_final":true}],"function_calls":[],"usage":null,"history_verified":false}}"#;
        let StepFrame::Fault { fault, partial_receipt: Some(partial) } = StepFrame::decode(line.as_bytes())? else {
            bail!("expected fault with partial");
        };
        assert!(fault.cause.starts_with("malformed_function_call"));
        let partial = PartialStepReceipt::from_partial(&partial)?;
        super::assert_golden(
            "k_partial_step_receipt_on_the_fault_path",
            canonical(&partial)?.get(),
            r#"{"function_calls":[],"history_verified":false,"messages":[{"index":0,"message_id":"m0","phase":"final","stream_final":true,"text":"half"}],"provider":"inkling-2-mini","step":0,"turn":"resp_0","usage":null}"#,
        );
        Ok(())
    }

    #[test]
    fn k_two_step_turn_receipt() -> Result<()> {
        let steps = vec![
            admit_step(decode(&frame(0, CALL, ""))?, &expect(0))?,
            admit_step(decode(&frame(1, "", "done"))?, &expect(1))?,
        ];
        let turn = StepsTurnReceipt::assemble(steps)?;
        let bytes = canonical(&turn)?;
        let step = |n: u32, calls: &str, messages: &str| {
            format!(r#"{{"accounting":{{"funding_source":{{"status":"reported","value":"fs_1"}},"usage_record":{{"reason":"not_reported_by_shoal","status":"unreported"}}}},"checkpoint":null,"fixture":false,"function_calls":[{calls}],"history_verified":false,"messages":[{messages}],"model":"inkling-2-mini","organization":null,"pricing":null,"provider":"inkling-2-mini","request_idempotency_key":"ab12","shoal_receipt_id":"rcpt_{n}","step":{n},"turn":"resp_{n}","usage":{{"input_tokens":20,"output_tokens":5,"total_tokens":25}}}}"#)
        };
        let done = r#"{"index":0,"message_id":"m1","phase":"final","stream_final":true,"text":"done"}"#;
        let call = r#"{"arguments":"{\"path\":\"a\"}","call_id":"c1","name":"read_file"}"#;
        let expected = format!(
            r#"{{"messages":[{done}],"provider":"inkling-2-mini","steps":[{},{}],"thread":null}}"#,
            step(0, call, ""),
            step(1, "", done),
        );
        super::assert_golden("k_two_step_turn_receipt", bytes.get(), &expected);
        // The `turn.finished` receipt_ref blob carries the same steps[] receipts.
        let finished = canonical(&crate::turn_settlement::stepped_turn_receipt(&turn)?)?;
        let expected = format!(
            r#"{{"messages":[{done}],"model":"inkling-2-mini","provider":"inkling-2-mini","steps":[{},{}],"thread":null,"turn":"resp_1","usage":{{"input_tokens":40,"output_tokens":10,"total_tokens":50}}}}"#,
            step(0, call, ""),
            step(1, "", done),
        );
        super::assert_golden("k_two_step_finished_receipt", finished.get(), &expected);
        Ok(())
    }
}
