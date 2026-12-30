//! SYN-6712: the card digest binds command, cwd, timeout, writes and network; a stale digest
//! is refused at approval; bad arguments are typed refusals before any card.
use super::*;
use crate::domain_refusal::DomainRefusalCode;
use crate::fault::{Refusal, RefusalCode};
use anyhow::ensure;
use serde_json::json;

fn base() -> serde_json::Value {
    json!({"argv": ["zig", "build", "-Doptimize=ReleaseFast"], "command": null, "cwd": ".",
        "timeout_seconds": 600, "writes": ["zig-out"], "network": "off"})
}

fn digest_of(args: &serde_json::Value) -> Result<String> {
    let card = validated(&args.to_string(), None).map_err(|r| anyhow::anyhow!("{}: {}", r.code, r.cause))?;
    crate::effect_delivery::intent_digest(&Action::CommandRun, "command-run-x.json", &card.body()?, None)
}

#[test]
fn card_digest_changes_with_each_bound_field() -> Result<()> {
    let original = digest_of(&base())?;
    let variants = [
        ("argv", json!(["zig", "build"])),
        ("cwd", json!("sub")),
        ("timeout_seconds", json!(601)),
        ("writes", json!(["zig-out", "results"])),
        ("network", json!("on")),
    ];
    for (field, value) in variants {
        let mut changed = base();
        changed[field] = value;
        ensure!(digest_of(&changed)? != original, "digest ignores {field}");
    }
    let mut shell = base();
    shell["argv"] = json!(null);
    shell["command"] = json!("zig build -Doptimize=ReleaseFast");
    ensure!(digest_of(&shell)? != original, "digest ignores argv vs shell command");
    ensure!(digest_of(&base())? == original, "digest is not deterministic");
    Ok(())
}

#[test]
fn invalid_arguments_are_typed_refusals() {
    let cases: [(&str, serde_json::Value); 9] = [
        ("argv", json!(null)),
        ("command", json!("echo both")),
        ("cwd", json!("/etc")),
        ("cwd", json!("../up")),
        ("timeout_seconds", json!(1801)),
        ("timeout_seconds", json!(0)),
        ("writes", json!(["/tmp/out"])),
        ("writes", json!(["a/../../b"])),
        ("writes", json!(["out", "out"])),
    ];
    for (field, value) in cases {
        let mut args = base();
        args[field] = value.clone();
        let Err(refusal) = validated(&args.to_string(), None) else {
            panic!("accepted invalid {field}={value}");
        };
        assert_eq!(refusal.code, "command_arguments_invalid", "{field}={value}");
        assert_eq!(refusal.stage, "propose");
    }
    let unknown = json!({"argv": ["ls"], "command": null, "cwd": ".", "timeout_seconds": 1,
        "writes": [], "network": "off", "shell": true});
    let Err(refusal) = validated(&unknown.to_string(), None) else {
        panic!("accepted an unknown command argument field");
    };
    assert_eq!(refusal.code, "command_arguments_invalid");
}

/// A Core once sent the same wrong call twelve times, because the refusal named the rule and not the field.
#[test]
fn a_refusal_names_the_field_and_the_repair() {
    let of = |changes: &[(&str, serde_json::Value)]| {
        let mut args = base();
        for (field, value) in changes {
            args[*field] = value.clone();
        }
        validated(&args.to_string(), None).err().map(|refusal| refusal.cause).unwrap_or_default()
    };
    let cases = [
        (of(&[("command", json!("null"))]), r#"command is the text "null""#, r#""command":null"#),
        (of(&[("command", json!("pwd"))]), "argv and command are both filled", "set the other to null"),
        (of(&[("argv", json!(null))]), "argv and command are both null", "Fill one"),
        (of(&[("cwd", json!("/srv/data"))]), "cwd_outside_workspace", "relative to it"),
        (of(&[("writes", json!(["../out"]))]), "write_path_outside_workspace", "relative to it"),
    ];
    for (cause, field, repair) in &cases {
        assert!(cause.starts_with(field) && cause.contains(repair), "{field}: {cause}");
        assert!(!cause.ends_with('…'), "the repair was cut: {cause}");
    }
    let twice = r#"{"argv":null,"command":"ls","command":"pwd","cwd":".","timeout_seconds":1,"writes":[],"network":"off"}"#;
    let cause = validated(twice, None).err().map(|refusal| refusal.cause).unwrap_or_default();
    assert!(cause.contains("duplicate field `command`") && cause.ends_with("Write each field once"), "{cause}");
}

#[test]
fn approving_a_stale_digest_is_refused() -> Result<()> {
    let dir = std::env::temp_dir().join(format!("sc-command-run-{}", std::process::id()));
    drop(std::fs::remove_dir_all(&dir));
    std::fs::create_dir_all(&dir)?;
    let mut db = crate::journal::open(&dir)?;
    let run = "command-run";
    let tx = db.transaction()?;
    tx.execute("INSERT INTO runs VALUES(?)", [run])?;
    let cause = crate::journal::append_explicit(
        &tx,
        run,
        "run.started",
        0,
        json!({}),
        crate::run_facts::FactMetadata {
            actor: crate::run_facts::ActorRef::Owner,
            cause: crate::run_facts::CauseRef::System("test"),
            subject: crate::run_facts::SubjectId::Run(run),
            turn: None,
            kind_version: 1,
        },
    )?;
    let card = validated(&base().to_string(), None).map_err(|r| anyhow::anyhow!(r.code))?;
    let receipt = crate::effect_delivery::propose(
        &tx,
        run,
        ProposalInput {
            cause,
            origin: ProposalOrigin::Owner,
            action: Action::CommandRun,
            before: None,
            effect: "command-run-e1".into(),
            name: "command-run-e1.json".into(),
            content: card.body()?,
        },
    )?;
    let mut networked = base();
    networked["network"] = json!("on");
    let stale = digest_of(&networked)?;
    let Err(error) = crate::effect_delivery::approve(&tx, run, &receipt.effect, &stale) else {
        anyhow::bail!("accepted a stale command approval digest");
    };
    let code = error.downcast_ref::<Refusal>().map(|refusal| refusal.code);
    ensure!(
        matches!(code, Some(RefusalCode::Domain(DomainRefusalCode::ApprovalDigestConflict))),
        "stale digest not refused as approval_digest_conflict: {error:#}"
    );
    crate::effect_delivery::approve(&tx, run, &receipt.effect, &receipt.digest)?;
    // The adapter re-reads the approved card through `preview`: phase and exact card body.
    let request = serde_json::from_value(json!({
        "version": crate::protocol::WIRE_VERSION, "run": run,
        "command": {"op": "preview", "effect": receipt.effect},
    }))?;
    let preview = serde_json::to_value(crate::journal::read(&tx, request)?)?;
    ensure!(preview["phase"] == "approved", "preview phase: {preview}");
    ensure!(preview["content"] == json!(card.body()?), "preview content: {preview}");
    ensure!(preview["digest"] == json!(receipt.digest), "preview digest: {preview}");
    drop(tx);
    drop(db);
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

#[test]
fn tool_is_offered_to_core_on_both_editions() -> Result<()> {
    assert!(ADVERTISED, "the launcher, wake, cancel and lifecycle are in place");
    assert!(serde_json::from_str::<serde_json::Value>(SCHEMA).is_ok());
    assert!(!DESCRIPTION.contains("Beta only"), "the owner wants command_run on the public build");
    assert!(DESCRIPTION.contains("command_cancelled"));
    for (description, result) in [(DESCRIPTION, "command_result"), (crate::script_launch::DESCRIPTION, "script_result")] {
        assert!(description.contains(result));
        if result == "command_result" {
            assert!(description.contains("Short jobs include result"));
            assert!(!description.contains("call command_result directly"));
        }
        assert!(description.contains("Only if the job is still running"));
        assert!(description.contains("monitor_create for missing finished and failed"));
        assert!(!description.contains("Right after the started receipt"));
    }
    let tools = crate::research_actions::definitions()?;
    ensure!(tools.iter().filter(|tool| tool.name == TOOL).count() == 1, "command_run is not in Core's definitions");
    ensure!(tools.iter().filter(|tool| tool.name == crate::command_result::TOOL).count() == 1, "command_result is not in Core's definitions");
    assert!(DESCRIPTION.contains("command_result"), "command_run points Core at its read side");
    let command = tools.iter().find(|tool| tool.name == TOOL).context("missing Core command_run")?;
    // How to read a part of a file is said once, by `read_file` itself.
    let registry = crate::tool_registry::ToolRegistry::for_edition().definitions()?;
    let read = registry.iter().find(|tool| tool.name == "read_file").context("missing read_file")?;
    assert!(read.description.contains("offset and limit") && read.description.contains("json_index"));
    for guidance in ["read_file", "one bounded command", "writes=[]", "network=off",
        "needs an output folder", r#""-outdir=build""#, r#"writes=["build"]"#] {
        assert!(command.description.contains(guidance), "missing inspection guidance: {guidance}");
    }
    let parameters: serde_json::Value = serde_json::from_str(command.parameters.get())?;
    let writes = parameters["properties"]["writes"]["description"]
        .as_str()
        .context("missing command_run writes guidance")?;
    for guidance in [
        "not a pattern",
        "pass it to the program as its output folder",
        "created as directories",
        "fresh child path",
        "Leave the child out of writes",
    ] {
        assert!(writes.contains(guidance), "missing output path guidance: {guidance}");
    }
    Ok(())
}

#[test]
fn started_receipt_must_name_this_effect_and_dispatch() -> Result<()> {
    let operation = engine_core::lifecycle::OperationId("d".repeat(64));
    let receipt = |effect: &str, job: &str| -> Result<Box<serde_json::value::RawValue>> {
        Ok(serde_json::value::to_raw_value(&json!({
            "effect": effect, "status": "started", "job": job, "timeout_seconds": 30, "network": false,
            "stream": format!("command-{}", &job[..12]), "window_ms": engine_core::limits::SCRIPT_LAUNCH_WINDOW_MS,
            "run_id": "1b8821b0-3a72-5a30-b0b6-1df27ff745cd",
        }))?)
    };
    check_started("command-run-e1", &operation, &receipt("command-run-e1", &"d".repeat(64))?)?;
    ensure!(check_started("command-run-e2", &operation, &receipt("command-run-e1", &"d".repeat(64))?).is_err());
    ensure!(check_started("command-run-e1", &operation, &receipt("command-run-e1", &"c".repeat(64))?).is_err());
    Ok(())
}

/// SUB-1526: a key is used by name, on the card, and never beside the whole network.
#[test]
fn a_card_with_a_key_is_never_read_only_and_never_has_the_whole_network() -> Result<()> {
    let mut args = base();
    args["writes"] = json!([]);
    args["keys"] = json!(["github.read:synth/code"]);
    let card = validated(&args.to_string(), None).map_err(|r| anyhow::anyhow!(r.cause))?.body()?;
    ensure!(card.contains("github.read:synth/code") && !is_read_only(&card)?, "{card}");
    args["network"] = json!("on");
    ensure!(validated(&args.to_string(), None).is_err(), "a key beside the whole network");
    Ok(())
}

/// Owner, 2026-12-11: only a card with no writes and the network off is read-only.
#[test]
fn a_card_is_read_only_only_with_no_writes_and_no_network() -> Result<()> {
    let card = |args: serde_json::Value| -> Result<String> {
        validated(&args.to_string(), None).map_err(|r| anyhow::anyhow!(r.code))?.body()
    };
    let mut read_only = base();
    read_only["writes"] = json!([]);
    ensure!(is_read_only(&card(read_only.clone())?)?, "writes=[] network=off is read-only");
    ensure!(!is_read_only(&card(base())?)?, "a card that writes zig-out is not read-only");
    for network in ["on", "listed"] {
        let mut networked = read_only.clone();
        networked["network"] = json!(network);
        ensure!(!is_read_only(&card(networked.clone())?)?, "a card with network {network} is not read-only");
        networked["off_limits_reads"] = json!(["/closed"]);
        ensure!(card(networked).is_err(), "off-limits text and network {network} on one card");
    }
    Ok(())
}

/// Owner, 2026-12-11: the read-only rule approves a read-only card itself, as actor
/// `read_only_command` and as the engine's own fact: the owner decided nothing (q6149c19 04B).
/// The launcher accepts it only for a read-only card (`command_launch.verify_dispatch`). A card
/// that writes or uses the network stays proposed for the owner. No edition gate.
#[test]
fn the_read_only_rule_approves_only_read_only_cards() -> Result<()> {
    let dir = std::env::temp_dir().join(format!("sc-command-read-only-{}", std::process::id()));
    drop(std::fs::remove_dir_all(&dir));
    std::fs::create_dir_all(&dir)?;
    let mut db = crate::journal::open(&dir)?;
    let run = "command-read-only";
    let tx = db.transaction()?;
    tx.execute("INSERT INTO runs VALUES(?)", [run])?;
    let cause = crate::journal::append_explicit(
        &tx,
        run,
        "run.started",
        0,
        json!({}),
        crate::run_facts::FactMetadata {
            actor: crate::run_facts::ActorRef::Owner,
            cause: crate::run_facts::CauseRef::System("test"),
            subject: crate::run_facts::SubjectId::Run(run),
            turn: None,
            kind_version: 1,
        },
    )?;
    let mut read_only = base();
    read_only["writes"] = json!([]);
    let mut networked = read_only.clone();
    networked["network"] = json!("on");
    let mut effects = Vec::new();
    for (name, args) in [("ro", read_only), ("writes", base()), ("net", networked)] {
        let card = validated(&args.to_string(), None).map_err(|r| anyhow::anyhow!(r.code))?;
        let receipt = crate::effect_delivery::propose(
            &tx,
            run,
            ProposalInput {
                cause,
                origin: ProposalOrigin::Owner,
                action: Action::CommandRun,
                before: None,
                effect: format!("command-run-{name}"),
                name: format!("command-run-{name}.json"),
                content: card.body()?,
            },
        )?;
        effects.push(receipt.effect);
    }
    let approved: Vec<bool> = effects
        .iter()
        .map(|effect| crate::effect_delivery::approve_read_only_command(&tx, run, effect))
        .collect::<Result<_>>()?;
    ensure!(approved == [true, false, false], "approved: {approved:?}");
    ensure!(!crate::effect_delivery::approve_read_only_command(&tx, run, &effects[0])?, "approves once");
    let phase = |effect: &str| -> Result<serde_json::Value> {
        let request = serde_json::from_value(json!({
            "version": crate::protocol::WIRE_VERSION, "run": run,
            "command": {"op": "preview", "effect": effect},
        }))?;
        Ok(serde_json::to_value(crate::journal::read(&tx, request)?)?["phase"].clone())
    };
    ensure!(phase(&effects[0])? == "approved", "read-only card approved");
    ensure!(phase(&effects[1])? == "proposed" && phase(&effects[2])? == "proposed", "others wait");
    let (actor, authority): (String, String) = tx.query_row(
        "SELECT json_extract(e.payload,'$.actor'), json_extract(m.actor,'$.kind')
         FROM events e JOIN fact_metadata m USING(run,seq)
         WHERE e.run=?1 AND e.kind='effect.approved' AND json_extract(e.payload,'$.effect')=?2",
        rusqlite::params![run, effects[0]],
        |row| Ok((row.get(0)?, row.get(1)?)),
    )?;
    ensure!(actor == crate::effect_delivery::READ_ONLY_COMMAND_ACTOR, "actor {actor}");
    ensure!(authority == "engine", "authority {authority}");
    drop(tx);
    drop(db);
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

#[test]
fn advisor_reference_cannot_change_a_command_or_grant() -> Result<()> {
    let mut args = base();
    let original = digest_of(&args)?;
    args["advisor_message_seq"] = json!(123);
    ensure!(digest_of(&args)? == original);
    args["advisor_message_seq"] = json!(0);
    ensure!(validated(&args.to_string(), None).is_err());
    Ok(())
}

#[test]
fn code_mode_requires_one_source_and_keeps_command_scope() -> Result<()> {
    let mut args = base();
    for bad in [json!(["synth-js"]), json!(["synth-js", " "]), json!(["synth-js", "x", "y"])] {
        args["argv"] = bad;
        ensure!(validated(&args.to_string(), None).is_err());
    }
    args["argv"] = json!(["synth-js", "text(1)"]);
    for (writes, network, read_only) in [
        (json!(["scratch"]), "off", false),
        (json!([]), "on", false),
        (json!([]), "off", true),
    ] {
        args["writes"] = writes;
        args["network"] = json!(network);
        let card = validated(&args.to_string(), None)
            .map_err(|r| anyhow::anyhow!("{}: {}", r.code, r.cause))?;
        let body = card.body()?;
        ensure!(body.contains("text(1)"));
        ensure!(is_read_only(&body)? == read_only);
    }
    Ok(())
}

#[test]
fn delegated_subagents_receive_command_tools_while_side_is_refused() -> Result<()> {
    let dir = std::env::temp_dir().join(format!("sc-command-subagent-{}", std::process::id()));
    drop(std::fs::remove_dir_all(&dir));
    std::fs::create_dir_all(&dir)?;
    let mut db = crate::journal::open(&dir)?;
    let run = "command-subagent";
    let tx = db.transaction()?;
    tx.execute("INSERT INTO runs VALUES(?)", [run])?;
    let cause = crate::journal::append_explicit(
        &tx,
        run,
        "run.started",
        0,
        json!({}),
        crate::run_facts::FactMetadata {
            actor: crate::run_facts::ActorRef::Owner,
            cause: crate::run_facts::CauseRef::System("test"),
            subject: crate::run_facts::SubjectId::Run(run),
            turn: None,
            kind_version: 1,
        },
    )?;
    tx.execute(
        "INSERT INTO nodes(run,id,parent,state,opened,input,result) VALUES(?1,'lemma-1','core','open',1,'[\"lemma-1\",\"subagent\",\"Prove lemma 1\"]','')",
        [run],
    )?;
    tx.execute(
        "INSERT INTO turns(run,id,role,cause) VALUES(?1,'sub-turn','lemma-1',?2)",
        params![run, cause],
    )?;
    tx.execute(
        "INSERT INTO turns(run,id,role,cause) VALUES(?1,'side-turn','side',?2)",
        params![run, cause],
    )?;
    let registry = crate::tool_registry::ToolRegistry::for_edition();
    let sub_tools = registry.step_definitions(
        &tx,
        &crate::turn_steps::StepKey { run, turn: "sub-turn", step: 0 },
        "lemma-1",
    )?;
    ensure!(sub_tools.iter().any(|t| t.name == TOOL), "subagent missing command_run");
    ensure!(
        sub_tools.iter().any(|t| t.name == crate::command_result::TOOL),
        "subagent missing command_result"
    );
    let side_tools = registry.step_definitions(
        &tx,
        &crate::turn_steps::StepKey { run, turn: "side-turn", step: 0 },
        "side",
    )?;
    ensure!(!side_tools.iter().any(|t| t.name == TOOL), "side must not receive command_run");
    let sub_ctx = StepContext {
        run,
        turn: "sub-turn",
        actor: "lemma-1",
        identity: "id-sub",
        step: 0,
        cause,
    };
    let args = json!({"argv": ["lean", "--version"], "command": null, "cwd": ".", "timeout_seconds": 30, "writes": [], "network": "off"}).to_string();
    let sub_call = ToolCall { call_id: "c1", name: TOOL, arguments: &args };
    let dispatched = propose(&tx, &sub_ctx, &sub_call)?;
    ensure!(matches!(dispatched, ToolDispatch::AwaitingApproval { .. }), "subagent propose: {dispatched:?}");
    let side_ctx = StepContext { actor: "side", turn: "side-turn", ..sub_ctx };
    let side_dispatched = propose(&tx, &side_ctx, &sub_call)?;
    ensure!(side_dispatched == refused(ToolRefusalCode::UnknownTool), "side propose: {side_dispatched:?}");
    drop(tx);
    drop(db);
    drop(std::fs::remove_dir_all(&dir));
    Ok(())
}

#[test]
fn a_write_through_a_link_out_of_the_workspace_is_refused_before_the_card() -> Result<()> {
    let nonce = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos();
    let root = std::env::temp_dir().join(format!("sc-command-grant-link-{}-{nonce}", std::process::id()));
    let workspace = root.join("workspace");
    let external = root.join("elsewhere");
    std::fs::create_dir_all(workspace.join("links"))?;
    std::fs::create_dir_all(external.join("jobs"))?;
    std::os::unix::fs::symlink(&external, workspace.join("links/elsewhere"))?;
    std::fs::create_dir_all(workspace.join("real_out"))?;
    std::os::unix::fs::symlink(workspace.join("real_out"), workspace.join("links/inside"))?;

    // Lexical validation accepts `links/elsewhere/jobs/out.json` (relative_path is lexical only).
    let mut args = base();
    args["writes"] = json!(["links/elsewhere/jobs/out.json"]);
    let card = validated(&args.to_string(), None).map_err(|r| anyhow::anyhow!("{}: {}", r.code, r.cause))?;
    ensure!(card.writes == ["links/elsewhere/jobs/out.json"]);

    // Real-path containment refuses external Read-only `/grant` symlinks with an explicit explanation.
    let Err(refusal) = contained_writes(Some(&workspace), &card.writes) else {
        anyhow::bail!("external symlink write must be refused");
    };
    ensure!(refusal.code == "command_write_path_escapes_workspace", "code: {}", refusal.code);
    ensure!(
        refusal.cause.contains("elsewhere")
            && refusal.cause.contains("links/")
            && refusal.cause.contains("Read-only")
            && refusal.cause.contains("Agent Access"),
        "cause: {}",
        refusal.cause
    );

    // Internal symlinks staying inside the workspace and missing workspace children still pass.
    ensure!(contained_writes(Some(&workspace), &["links/inside/run.json".to_owned(), "results/new.json".to_owned()]).is_ok());

    let _ = std::fs::remove_dir_all(&root);
    Ok(())
}

#[test]
fn writable_grant_manifest_allows_rw_link_and_still_blocks_ro_and_escapes() -> Result<()> {
    use std::os::unix::fs::PermissionsExt;

    let nonce = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos();
    let root = std::env::temp_dir().join(format!("sc-command-grant-rw-{}-{nonce}", std::process::id()));
    let workspace = root.join("workspace");
    let rw_ext = root.join("SharedRepo");
    let ro_ext = root.join("Papers");
    let escape_ext = root.join("Outside");
    std::fs::create_dir_all(workspace.join("links"))?;
    std::fs::create_dir_all(workspace.join(".synth-notebook"))?;
    std::fs::set_permissions(workspace.join(".synth-notebook"), std::fs::Permissions::from_mode(0o700))?;
    std::fs::create_dir_all(rw_ext.join("jobs"))?;
    std::fs::create_dir_all(ro_ext.join("pdfs"))?;
    std::fs::create_dir_all(&escape_ext)?;
    std::os::unix::fs::symlink(&rw_ext, workspace.join("links/sharedrepo"))?;
    std::os::unix::fs::symlink(&ro_ext, workspace.join("links/papers"))?;
    std::os::unix::fs::symlink(&escape_ext, rw_ext.join("escape"))?;

    let manifest_path = workspace.join(".synth-notebook/workspace-grants.json");
    let manifest = json!({
        "schema": "synth.workspace-grants.v1",
        "grants": {
            "sharedrepo": {"path": rw_ext.canonicalize()?, "mode": "rw", "granted_at": "2026-12-24T22:00:00Z"},
            "papers": {"path": ro_ext.canonicalize()?, "mode": "ro", "granted_at": "2026-12-24T22:00:00Z"}
        }
    });
    std::fs::write(&manifest_path, serde_json::to_vec_pretty(&manifest)?)?;
    std::fs::set_permissions(&manifest_path, std::fs::Permissions::from_mode(0o600))?;

    // Explicitly "rw"-granted folder allows writes inside the granted root (existing and missing tails).
    ensure!(
        contained_writes(
            Some(&workspace),
            &["links/sharedrepo/jobs/out.json".to_owned(), "links/sharedrepo".to_owned()]
        )
        .is_ok()
    );

    // Explicitly "ro"-granted folder stays refused with alias + Read-only explanation.
    let Err(ro_refusal) = contained_writes(Some(&workspace), &["links/papers/pdfs/a.pdf".to_owned()]) else {
        anyhow::bail!("ro grant write must be refused");
    };
    ensure!(ro_refusal.code == "command_write_path_escapes_workspace", "code: {}", ro_refusal.code);
    ensure!(
        ro_refusal.cause.contains("papers") && ro_refusal.cause.contains("Read-only"),
        "cause: {}",
        ro_refusal.cause
    );

    // Symlink inside an "rw"-granted folder escaping outside that root is refused.
    let Err(escape_refusal) = contained_writes(Some(&workspace), &["links/sharedrepo/escape/pwn.txt".to_owned()]) else {
        anyhow::bail!("symlink escaping rw grant root must be refused");
    };
    ensure!(escape_refusal.code == "command_write_path_escapes_workspace", "code: {}", escape_refusal.code);

    // Non-private manifest permissions (e.g. 0644) fail closed: rw grant is ignored and refused.
    std::fs::set_permissions(&manifest_path, std::fs::Permissions::from_mode(0o644))?;
    let Err(perm_refusal) = contained_writes(Some(&workspace), &["links/sharedrepo/jobs/out.json".to_owned()]) else {
        anyhow::bail!("non-0600 manifest must fail closed");
    };
    ensure!(perm_refusal.code == "command_write_path_escapes_workspace", "code: {}", perm_refusal.code);

    let _ = std::fs::remove_dir_all(&root);
    Ok(())
}
