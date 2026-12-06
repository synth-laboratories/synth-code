use super::*;

fn fake_reply(command: &'static str) -> Reply {
    let mut process = Command::new("/bin/sh");
    process.args(["-c", command]);
    read_reply(&mut process)
}

#[test]
fn fake_cli_lost_ack_recovers_only_exact_placed_identity() {
    let Reply::Received(bytes) = fake_reply(
        r#"printf '%s' '{"block":{"block_id":"block:fixture-1","label":"owned","placement":"placed"}}'"#,
    ) else {
        panic!("fake Rex reply missing");
    };
    assert_eq!(
        inspect_receipt(&bytes, "owned", None),
        Observation::Succeeded {
            block_id: "block:fixture-1".to_owned()
        }
    );
    assert_eq!(
        inspect_receipt(&bytes, "owned", Some("block:other")),
        Observation::InDoubt
    );
    assert_eq!(
        inspect_receipt(&bytes, "renamed-by-user", None),
        Observation::InDoubt
    );
    assert!(matches!(fake_reply("exit 3"), Reply::Uncertain));
    assert_eq!(
        close(),
        Observation::Refused {
            fault: Refusal::CloseCapabilityUnsupported
        }
    );
}

#[test]
fn fake_cli_refuses_ambiguous_split_receipts() {
    assert_eq!(
        split_receipt(br#"{"block_ids":["block:fixture-1"]}"#),
        Observation::Succeeded {
            block_id: "block:fixture-1".to_owned()
        }
    );
    assert_eq!(
        split_receipt(br#"{"block_ids":["block:fixture-1","block:fixture-2"]}"#),
        Observation::InDoubt
    );
    assert_eq!(split_receipt(br#"{"block_ids":[]}"#), Observation::InDoubt);
}

#[test]
fn viewer_scope_cannot_be_replaced_after_grant() -> Result<()> {
    let target = SourceView {
        revision: None,
        trial: None,
        source_id: "poster".into(),
        view_id: "panel".into(),
        session_id: "session:session-1".into(),
        parent_block_id: "block:fixture-1".into(),
        expected_label: "Viewer".into(),
    };
    let viewer = ViewerLaunch {
        source_id: "other".into(),
        view_id: target.view_id.clone(),
        state: PathBuf::new(),
        run: "trial".into(),
        key: PathBuf::new(),
    };
    let attempt = Attempt {
        operation: engine_core::lifecycle::OperationId("a".repeat(64)),
        dispatch_seq: 3,
    };
    let error = open(&target, &viewer, &attempt)
        .err()
        .context("scope admitted")?;
    assert_eq!(error.to_string(), "rex_viewer_scope_mismatch");
    Ok(())
}

#[test]
fn overlapping_label_observation_cannot_confirm_a_lost_open() {
    let duplicate = br#"{"blocks":[
        {"block_id":"block:one","label":"same","placement":"placed"},
        {"block_id":"block:two","label":"same","placement":"placed"}
    ]}"#;
    assert_eq!(unique_label(duplicate, "same"), None);
    assert_eq!(unique_label(br#"{"blocks":[]}"#, "same"), None);
    let one = br#"{"blocks":[{"block_id":"block:one","label":"same","placement":"placed"}]}"#;
    assert_eq!(unique_label(one, "same").as_deref(), Some("block:one"));
}

#[test]
fn large_inspect_reply_within_bound_succeeds_and_oversize_stays_uncertain() {
    let Reply::Received(bytes) = fake_reply(
        r#"printf '{"block":{"block_id":"block:fixture-1","label":"owned","placement":"placed"},"api":"'; dd if=/dev/zero bs=100000 count=1 2>/dev/null | tr '\0' 'a'; printf '"}'"#,
    ) else {
        panic!("100 KiB inspect reply should fit within MAX_OUTPUT_BYTES");
    };
    assert!(bytes.len() > 100_000 && bytes.len() <= MAX_OUTPUT_BYTES);
    assert_eq!(
        inspect_receipt(&bytes, "owned", Some("block:fixture-1")),
        Observation::Succeeded {
            block_id: "block:fixture-1".to_owned()
        }
    );
    assert!(matches!(
        fake_reply("dd if=/dev/zero bs=262200 count=1 2>/dev/null | tr '\\0' 'a'"),
        Reply::Uncertain
    ));
}

#[test]
fn viewer_cli_fails_closed_on_empty_or_control_override() {
    assert_eq!(
        viewer_cli_from(None).ok(),
        Some(std::ffi::OsString::from("synth-code"))
    );
    assert_eq!(
        viewer_cli_from(Some(std::ffi::OsString::from("/opt/venv/bin/synth-code"))).ok(),
        Some(std::ffi::OsString::from("/opt/venv/bin/synth-code"))
    );
    assert!(viewer_cli_from(Some(std::ffi::OsString::from(""))).is_err());
    assert!(viewer_cli_from(Some(std::ffi::OsString::from("   "))).is_err());
    assert!(viewer_cli_from(Some(std::ffi::OsString::from("synth-code\n"))).is_err());
}
