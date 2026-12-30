//! What the bound Advisor's next request carries for a pinned PNG.
use super::tests::{Journal, RUN, fixture, paired};
use super::*;
use crate::step_context::ContextPlan;
use crate::tool_registry::StepContext;
use crate::turn_steps::{
    StepCall, StepKey, rebuild_input, record_answered, record_call_settled, record_requested,
};
use serde_json::value::RawValue;

/// CRC-32 as the PNG specification defines it, independent of the zlib call under test.
fn crc(bytes: &[u8]) -> u32 {
    !bytes.iter().fold(u32::MAX, |state, byte| {
        (0..8).fold(state ^ u32::from(*byte), |bits, _| {
            (bits >> 1) ^ (0xedb8_8320 & (bits & 1).wrapping_neg())
        })
    })
}

fn chunk(kind: &[u8; 4], payload: &[u8]) -> Result<Vec<u8>> {
    let checked = [kind.as_slice(), payload].concat();
    Ok([
        u32::try_from(payload.len())?.to_be_bytes().as_slice(),
        &checked,
        &crc(&checked).to_be_bytes(),
    ]
    .concat())
}

/// One red and one blue pixel, with `padding` bytes in an ancillary chunk.
fn png(padding: usize) -> Result<Vec<u8>> {
    Ok([
        png::SIGNATURE.to_vec(),
        chunk(b"IHDR", &[0, 0, 0, 2, 0, 0, 0, 1, 8, 2, 0, 0, 0])?,
        chunk(b"teSt", &vec![0; padding])?,
        chunk(
            b"IDAT",
            &[120, 156, 99, 248, 207, 0, 4, 255, 1, 7, 0, 1, 255],
        )?,
        chunk(b"IEND", &[])?,
    ]
    .concat())
}

/// The fixture's Advisor on `provider`, with its default model.
fn bound(provider: &str) -> Result<(Journal, Connection, Binding)> {
    let (journal, mut db, mut binding) = fixture(20)?;
    if provider != binding.provider {
        let mut profile = serde_json::to_value(crate::profiles::load_active(&db, RUN)?.1)?;
        profile["side"] = json!(provider);
        crate::profiles::configure(&mut db, RUN, serde_json::from_value(profile)?, None)?;
        binding.profile_revision = crate::profiles::load_active(&db, RUN)?.0;
        binding.provider = provider.into();
        binding.model =
            crate::models::selected(&db, RUN, "advisor", provider)?.context("default model")?;
        binding.cap_micros = 0;
        binding.subscription_steps = 8;
    }
    Ok((journal, db, binding))
}

/// Pin `files` at one checkpoint and return its turn.
fn pinned(
    tx: &Transaction<'_>,
    journal: &Journal,
    b: &Binding,
    files: &[(&str, &[u8])],
) -> Result<String> {
    let mut pins: Vec<evidence::Pin> = Vec::new();
    for (name, bytes) in files {
        std::fs::write(journal.path.join("scope").join(name), bytes)?;
        pins.push(serde_json::from_value(
            json!({"root":0,"path":name,"sha256":digest(bytes)}),
        )?);
    }
    let receipt = paired(tx, b)?;
    let generation = receipt["generation"].as_str().context("generation")?;
    let tree = digest(&serde_json::to_vec(&pins)?);
    let event = serde_json::from_value(json!({
        "thread":"thread-a","origin":"codex","event_id":"id-1","position":1,"turn":"host-turn",
        "revision":"v1","kind":"draft_ready","tree_sha256":tree,"files":pins,
        "file_count":files.len(),"emitted_at":"2026-12-15T11:00:00Z","brief":"Review"
    }))?;
    let queued = delivery::ingest(tx, RUN, generation, &event)?;
    Ok(queued["turn"].as_str().context("turn")?.to_owned())
}

/// Step 0 reads each name; the settled outputs come back in call order.
fn read(tx: &Transaction<'_>, turn: &str, names: &[&str]) -> Result<Vec<Value>> {
    let key = StepKey { run: RUN, turn, step: 0 };
    record_requested(tx, &key, 1, &RawValue::from_string("{}".into())?)?;
    let calls: Vec<StepCall> = names
        .iter()
        .map(|name| StepCall {
            call_id: format!("read-{name}"),
            name: "advisor_read".into(),
            arguments: json!({"root":0,"path":name}).to_string(),
        })
        .collect();
    let receipt = RawValue::from_string(r#"{"turn":"resp_0"}"#.into())?;
    record_answered(tx, &key, &receipt, &[], &calls)?;
    let step = StepContext { run: RUN, turn, step: 0, actor: "advisor", cause: 1, identity: "read" };
    calls
        .iter()
        .map(|call| {
            let output = dispatch_read(tx, &step, &call.name, &call.arguments)?
                .context("scoped")?
                .settled_output()
                .context("settled")?;
            record_call_settled(tx, &key, &call.call_id, &output)?;
            Ok(serde_json::from_str::<Value>(&output)?["output"].take())
        })
        .collect()
}

/// The `function_call_output` payloads of step 1's request.
fn next_request(tx: &Transaction<'_>, turn: &str) -> Result<Vec<Value>> {
    let key = StepKey { run: RUN, turn, step: 1 };
    let user = RawValue::from_string(r#"{"type":"message","role":"user","content":"go"}"#.into())?;
    let input = serde_json::to_value(rebuild_input(tx, &key, user, &ContextPlan::WHOLE)?)?;
    Ok(input
        .as_array()
        .context("input")?
        .iter()
        .filter(|item| item["type"] == "function_call_output")
        .map(|item| item["output"].clone())
        .collect())
}

#[test]
fn an_image_model_is_sent_the_pinned_png_and_a_rebuild_repeats_it() -> Result<()> {
    let (journal, mut db, b) = bound("chatgpt-subscription")?;
    let tx = db.transaction()?;
    let picture = png(0)?;
    let turn = pinned(&tx, &journal, &b, &[("brief", b"dated brief"), ("render.png", &picture)])?;
    let outputs = read(&tx, &turn, &["render.png", "brief"])?;
    assert_eq!(outputs[0]["content"], json!({"image":{"state":"attached"},"width":2,"height":1}));
    assert_eq!(outputs[0]["reference"]["sha256"], digest(&picture));
    assert!(!outputs[0].to_string().contains("rgb"));

    let sent = next_request(&tx, &turn)?;
    assert_eq!(sent[0][0]["type"], "input_text");
    let url = sent[0][1]["image_url"].as_str().context("image part")?;
    // The two IDAT pixels, encoded by hand from the file's first bytes.
    assert!(url.starts_with("data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAIAAAAB"), "{url}");
    assert_eq!(sent[0][1]["type"], "input_image");
    assert!(sent[1].is_string(), "text reads stay text: {}", sent[1]);

    std::fs::write(journal.path.join("scope/render.png"), "replaced")?;
    assert_eq!(next_request(&tx, &turn)?, sent);
    Ok(())
}

#[test]
fn a_text_only_route_is_told_the_image_was_not_viewed() -> Result<()> {
    let (journal, mut db, b) = bound("inkling-2-mini")?;
    let tx = db.transaction()?;
    let picture = png(0)?;
    let turn = pinned(&tx, &journal, &b, &[("render.png", &picture)])?;
    let outputs = read(&tx, &turn, &["render.png"])?;
    let shown = json!({"state":"not_viewed","reason":"provider_text_only"});
    assert_eq!(outputs[0]["content"], json!({"image":shown,"width":2,"height":1}));
    assert_eq!(outputs[0]["reference"]["image"], shown);
    let sent = next_request(&tx, &turn)?;
    assert!(sent[0].as_str().context("text output")?.contains("not_viewed"));
    Ok(())
}

#[test]
fn pictures_past_the_turn_limit_are_not_viewed() -> Result<()> {
    let (journal, mut db, b) = bound("chatgpt-subscription")?;
    let tx = db.transaction()?;
    let most = usize::try_from(images::turn_bytes_max())? - 1024;
    let (first, second) = (png(most)?, png(1024)?);
    let turn = pinned(&tx, &journal, &b, &[("a.png", &first), ("b.png", &second)])?;
    let outputs = read(&tx, &turn, &["a.png", "b.png"])?;
    assert_eq!(outputs[0]["reference"]["image"]["state"], "attached");
    assert_eq!(
        outputs[1]["reference"]["image"],
        json!({"state":"not_viewed","reason":"turn_image_bytes_exhausted"})
    );
    // The adapter reads one request line; the pictures must leave room in it.
    let request = serde_json::to_string(&next_request(&tx, &turn)?)?;
    assert!(request.len() < crate::budgets::LIMITS.adapter_line_bytes);
    Ok(())
}

#[test]
fn a_damaged_png_is_refused_before_the_provider_sees_it() -> Result<()> {
    let (journal, mut db, b) = bound("chatgpt-subscription")?;
    let tx = db.transaction()?;
    let mut picture = png(0)?;
    let at = picture.len() - 20;
    picture[at] ^= 1;
    let turn = pinned(&tx, &journal, &b, &[("render.png", &picture)])?;
    let outputs = read(&tx, &turn, &["render.png"])?;
    assert_eq!(outputs[0]["code"], "invalid_png_crc");
    assert!(next_request(&tx, &turn)?[0].is_string());
    Ok(())
}

#[test]
fn binding_reports_a_listed_tool_the_step_cannot_offer() -> Result<()> {
    let (journal, mut db, b) = fixture(20)?;
    let policy = crate::agent_tools::policy_with_side_grant(
        r#""notify_user", "advisor_list", "advisor_count""#,
    )?;
    std::fs::write(journal.path.join("synth-code.toml"), policy)?;
    let tx = db.transaction()?;
    let turn = pinned(&tx, &journal, &b, &[("brief", b"dated brief")])?;
    let receipt = bind(&tx, RUN, &b)?;
    assert_eq!(receipt["unavailable_tools"], json!(["advisor_read"]));
    let mut offered = Vec::new();
    offer(&tx, RUN, &turn, "advisor", &mut offered)?;
    let names: Vec<&str> = offered.iter().map(|tool| tool.name).collect();
    assert_eq!(names, ["advisor_list", "advisor_count"]);
    let step = StepContext { run: RUN, turn: &turn, step: 0, actor: "advisor", cause: 1, identity: "read" };
    let refused = dispatch_read(&tx, &step, "advisor_read", r#"{"root":0,"path":"brief"}"#)?
        .context("scoped")?
        .settled_output()
        .context("refusal")?;
    assert!(refused.contains("tool_not_granted"), "{refused}");
    Ok(())
}
