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
    let card = validated(&args.to_string()).map_err(|r| anyhow::anyhow!("{}: {}", r.code, r.cause))?;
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
        let Err(refusal) = validated(&args.to_string()) else {
            panic!("accepted invalid {field}={value}");
        };
        assert_eq!(refusal.code, "command_arguments_invalid", "{field}={value}");
        assert_eq!(refusal.stage, "propose");
    }
    let unknown = json!({"argv": ["ls"], "command": null, "cwd": ".", "timeout_seconds": 1,
        "writes": [], "network": "off", "shell": true});
    let Err(refusal) = validated(&unknown.to_string()) else {
        panic!("accepted an unknown command argument field");
    };
    assert_eq!(refusal.code, "command_arguments_invalid");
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
    let card = validated(&base().to_string()).map_err(|r| anyhow::anyhow!(r.code))?;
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
    for guidance in ["read_file", "offset and limit", "json_index", "one bounded command", "writes=[]", "network=off",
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

/// Owner, 2026-12-11: only a card with no writes and the network off is read-only.
#[test]
fn a_card_is_read_only_only_with_no_writes_and_no_network() -> Result<()> {
    let card = |args: serde_json::Value| -> Result<String> {
        validated(&args.to_string()).map_err(|r| anyhow::anyhow!(r.code))?.body()
    };
    let mut read_only = base();
    read_only["writes"] = json!([]);
    ensure!(is_read_only(&card(read_only.clone())?)?, "writes=[] network=off is read-only");
    ensure!(!is_read_only(&card(base())?)?, "a card that writes zig-out is not read-only");
    let mut networked = read_only;
    networked["network"] = json!("on");
    ensure!(!is_read_only(&card(networked)?)?, "a card with network on is not read-only");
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
        let card = validated(&args.to_string()).map_err(|r| anyhow::anyhow!(r.code))?;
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
    ensure!(validated(&args.to_string()).is_err());
    Ok(())
}

#[test]
fn code_mode_requires_one_source_and_keeps_command_scope() -> Result<()> {
    let mut args = base();
    for bad in [json!(["synth-js"]), json!(["synth-js", " "]), json!(["synth-js", "x", "y"])] {
        args["argv"] = bad;
        ensure!(validated(&args.to_string()).is_err());
    }
    args["argv"] = json!(["synth-js", "text(1)"]);
    for (writes, network, read_only) in [
        (json!(["scratch"]), "off", false),
        (json!([]), "on", false),
        (json!([]), "off", true),
    ] {
        args["writes"] = writes;
        args["network"] = json!(network);
        let card = validated(&args.to_string())
            .map_err(|r| anyhow::anyhow!("{}: {}", r.code, r.cause))?;
        let body = card.body()?;
        ensure!(body.contains("text(1)"));
        ensure!(is_read_only(&body)? == read_only);
    }
    Ok(())
}
