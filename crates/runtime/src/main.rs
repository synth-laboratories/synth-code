use anyhow::{Context, Result, ensure};
#[cfg(unix)]
use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
use std::{env, ffi::OsString, fs, path::Path};
use tokio::{net::UnixListener, task::JoinSet};
mod accounts;
mod adapter_frames;
mod adapter_stream;
mod advice;
mod agent_box; // SUB-1536
mod agent_progress;
mod agent_tools;
mod agent_tools_legacy;
mod automations;
mod blobs;
mod budgets;
mod budget_settle; // lane:budget402
mod capacity;
mod child_deadline;
mod claim_nudge; // lane:delivery
mod compaction;
mod composition;
mod documents;
mod default_pack_seals;
mod delegation;
mod domain_refusal;
mod edition;
mod effect_delivery;
mod effort_policy;
mod effect_refusal; // lane:refusecause
mod file_restore; // SYN-6694
#[cfg(all(test, not(feature = "public-edition")))]
mod craftax_005_fixture; // SYN-6715 recorded-run replay inputs
mod effect_worker;
mod memory_effect;
mod core_plugin;
mod mcp_bridge; // lane:mcpbridge
mod memory_origin;
mod memory_read_op;
mod outside_write;
mod pack_activation;
mod pack_offer;
mod package_install;
mod guides;
mod research_actions;
mod call_output;
mod output_status;
mod campaign_read; // lane:hcread
mod approval_summary; // lane:cardux
mod experiments;
mod credential_files; // SYN-6688
mod credential_gate;
mod credential_read;
mod fault;
mod file_edit_facts;
mod extra_folder;
mod files;
mod gateway;
mod hidden_text;
mod hillclimb;
mod history;
mod history_authority;
mod history_contract;
mod history_startup;
mod history_views;
mod input_queue;
mod install_command;
mod journal;
mod journal_actor;
mod job_launch_custody;
mod job_stop_refusal;
mod memory_record;
mod plugin_revocation;
mod context_selected;
mod journal_reply;
mod lifecycle;
mod messaging;
mod notebook_privacy;
mod off_limits;
mod project_rules;
mod review_handoff;
mod review_standing;
mod figures;
mod handoff_disposition;
mod handoff_decision;
// lane:monitors: wired into the ticker by the wakes lane (SYN-6424).
#[cfg_attr(not(test), allow(dead_code))]
mod model_io; // lane:traces
mod monitor_control;
mod monitors;
mod glyph_bridge; // lane:glyph
mod research_evaluation; // lane:bridge
mod script_launch; // lane:scriptlaunch SYN-6629
mod argument_refusal;
mod command_run; // SYN-6712
mod command_keys;
mod command_result; // SYN-6713
mod grade_record; // SYN-6714
mod evaluated_grade;
mod command_custody;
mod command_wake;
mod script_result; // lane:scriptlaunch SYN-6629
mod core_eligibility;
mod model_catalog;
mod model_discovery;
mod model_lists;
mod model_routes;
mod models;
mod node_actor;
mod pidfile;
mod project_file;
mod project_file_notice;
mod playbooks;
mod profile_agents;
mod profiles;
mod protocol;
mod approval_grants; // SYN-6659
mod provider_approval;
mod provider_receipt;
mod provider_session;
mod read_projects;
mod turn_marks;
mod reader_pool;
mod ready_adapter;
mod receipt_admission;
mod research;
mod reservation;
#[allow(dead_code)] // Wired by the source/view gateway owner.
mod rex_custody;
mod role_migration;
mod roles;
mod step_receipt;
mod set_aside;
mod settings_boundary;
mod secret_fields;
mod auto_approve;
mod security_change;
mod secret_shapes;
mod side_digest; // lane:manager
mod python_ask;
mod route_access;
mod run_facts;
mod run_supervisor;
mod runtime_idle; // SYN-6658
mod runtime_roots;
mod state_view;
mod stream;
mod surface;
mod swarms; // lane:swarms
mod system_refusal;
mod temper_config;
mod tool_groups;
mod tool_registry;
#[cfg(test)]
mod test_program;
#[cfg(test)]
mod tool_arguments_depth_tests;
mod settlement_cause;
mod topology;
mod turn_actor;
mod side_angel;
mod side_judge; // lane:advisoragent
mod turn_context;
mod turn_conversation;
mod side_outcome;
mod turn_facts;
mod turn_lifecycle;
mod turn_live;
mod turn_settlement;
mod step_loop;
mod completed_empty_step;
mod awaiting_wake;
mod tool_rows;
mod session_label;
mod step_inbox; // lane:steerstep
mod checkpoint_text;
mod step_context;
mod step_steering;
mod step_surface;
mod step_transport;
mod step_sends;
mod step_settle;
mod step_wake;
mod turn_steps;
mod wakes;
mod worker;
mod worker_stall; // SUB-241
mod review_limit; // SUB-684
use journal_actor::{Dispatch, JOURNAL_RETRY, Journal, call, journal_contention};
use runtime_roots::RuntimeRoots;
use turn_live::LiveRetries;

fn main() -> Result<()> {
    let mut args = env::args_os().skip(1).peekable();
    // The Lua host closes its own process to the kernel, so it starts before any other thread does.
    if args.next_if(|command| command == lua_host::COMMAND).is_some() {
        lua_host::run(args);
    }
    serve(args.collect())
}

#[tokio::main(flavor = "multi_thread", worker_threads = 2)]
async fn serve(args: Vec<OsString>) -> Result<()> {
    if args.first().is_some_and(|command| command == "rex-job") {
        return rex_custody::job::dispatch(&args[1..]);
    }
    if args.len() == 1 && args[0] == "export-history-schema" {
        print!("{}", history_contract::schema_json()?);
        return Ok(());
    }
    ensure!(
        args.len() == 2,
        "usage: synth-code-runtime PRIVATE_STATE TARGET"
    );
    gateway::runtime_sha256()?;
    let RuntimeRoots { state: directory, workspace: target } =
        RuntimeRoots::resolve(Path::new(&args[0]), Path::new(&args[1]))?;
    crate::history_startup::open_existing(&directory.join("journal.sqlite"))?;
    env::set_current_dir(&target)?;
    let mut lock_options = fs::OpenOptions::new();
    lock_options.create(true).truncate(false).write(true);
    #[cfg(unix)]
    lock_options.mode(0o600);
    let lock = lock_options.open(directory.join("writer.lock"))?;
    #[cfg(unix)]
    lock.set_permissions(fs::Permissions::from_mode(0o600))?;
    lock.try_lock().context("writer_lock_busy")?;
    let mut db = journal::open(&directory)?;
    let mut terminate = tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())?;
    let adapter_directory = pidfile::recover(&directory)?;
    db.execute(
        "INSERT OR IGNORE INTO binding VALUES(1,?)",
        [target.to_str().context("target_utf8")?],
    )?;
    let bound: String = db.query_row("SELECT target FROM binding WHERE id=1", [], |r| r.get(0))?;
    ensure!(
        Path::new(&bound) == target,
        "workspace_binding_conflict"
    );
    surface::view::recover_detached_panels(&mut db)?;
    turn_settlement::recover(&mut db)?;
    effect_delivery::recover(&mut db)?;
    rex_custody::delivery::recover(&mut db)?;
    advice::recover(&mut db)?;
    approval_grants::close_stale(&mut db)?; // SYN-6659: grants end with the process
    // Parked step turns whose approvals all settled while the node was down;
    // woken once the node waker is installed below.
    let settled_parked = turn_settlement::sweep_settled_parked_turns(&db)?;
    let socket = directory.join("agent.sock");
    match fs::remove_file(&socket) {
        Ok(()) => (),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => (),
        Err(e) => return Err(e.into()),
    }
    // Unix sockaddr paths are bounded even when the workspace path is valid.
    // Bind relative to state during single-threaded startup, before serving clients.
    env::set_current_dir(&directory)?;
    let listener = UnixListener::bind("agent.sock")?;
    #[cfg(unix)]
    fs::set_permissions("agent.sock", fs::Permissions::from_mode(0o600))?;
    match fs::remove_file("view.sock") {
        Ok(()) => (),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => (),
        Err(e) => return Err(e.into()),
    }
    let view = UnixListener::bind("view.sock")?;
    #[cfg(unix)]
    fs::set_permissions("view.sock", fs::Permissions::from_mode(0o600))?;
    env::set_current_dir(&target)?;
    let (bootstrap_tx, mut bootstrap_rx) = tokio::sync::watch::channel(false);
    let bootstrap_dir = directory.clone();
    tokio::task::spawn_blocking(move || {
        if let Err(error) = default_pack_seals::bootstrap_in(&bootstrap_dir) {
            eprintln!("default_pack_bootstrap_failed: {error:#}");
        }
        if bootstrap_tx.send(true).is_err() {
            eprintln!("default_pack_bootstrap_waiter_dropped");
        }
    });
    match tokio::time::timeout(
        default_pack_seals::STARTUP_WAIT,
        bootstrap_rx.wait_for(|done| *done),
    )
    .await
    {
        Ok(Ok(_)) => {}
        Ok(Err(error)) => eprintln!("default_pack_bootstrap_channel_closed: {error}"),
        Err(_) => eprintln!("default_pack_bootstrap_startup_wait_elapsed"),
    }
    let boxes_of = directory.clone();
    tokio::task::spawn_blocking(move || match agent_box::remove_leftovers(&boxes_of) {
        Ok(removed) => removed.iter().for_each(|name| eprintln!("agent_box_leftover_removed: {name}")),
        Err(refusal) => eprintln!("agent_box_leftovers_not_checked: {refusal}"),
    });
    let hints = journal_actor::CommitHints::default();
    let (actor, mut writer_task) = Journal::start(db, &directory, hints.clone())?;
    let liveness_task = tokio::spawn(surface::watch_liveness(actor.surfaces().clone())); // lane:glyphhealth
    let mut connections = JoinSet::new();
    let mut eligibility = JoinSet::new();
    eligibility.spawn(core_eligibility::watch());
    if let Some(program) = env::var_os("SYNTH_CODE_PROVIDER_PYTHON") {
        ready_adapter::prepare(&program, &adapter_directory, provider_session::Ahead::Modules);
    }
    let live = LiveRetries::default();
    let runs =
        run_supervisor::RunSupervisors::start(actor.clone(), adapter_directory.clone(), live.clone());
    let claims = runs.clone();
    let nudges = runs.clone(); // lane:delivery
    claim_nudge::install(Box::new(move || nudges.wake_advice()))?; // lane:delivery
    approval_grants::install(actor.clone())?; // SYN-6659
    step_settle::install_node_waker(
        actor.clone(),
        adapter_directory,
        live.clone(),
        runs.clone(),
        Box::new(move || claims.wake_advice()),
    )?;
    for wake in settled_parked {
        wake.wake();
    }
    let activity = runtime_idle::install(&directory)?;
    let mut idle_check = tokio::time::interval(runtime_idle::CHECK_INTERVAL);
    idle_check.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
    let exit_code: i32 = loop {
        tokio::select! {
            _ = terminate.recv() => break 128 + libc::SIGTERM,
            Some(result) = eligibility.join_next() => {
                if result.is_err() {
                    eprintln!("core_eligibility_worker_stopped");
                }
            }
            exited = &mut writer_task => {
                exited.context("journal_writer_failed")?;
                anyhow::bail!("journal_writer_stopped");
            }
            accepted = listener.accept(), if connections.len()<48 => {
                match accepted {
                    Ok((stream, _)) => {
                        connections.spawn(gateway::serve(stream, actor.clone(), false, runs.clone(), live.clone(), hints.clone(), bootstrap_rx.clone()));
                        activity.connections_changed(connections.len(), false);
                    }
                    Err(error) => {
                        eprintln!("agent_socket_accept_failed: {error}");
                        tokio::time::sleep(JOURNAL_RETRY).await;
                    }
                }
            }
            incoming = view.accept(), if connections.len()<32 => {
                match incoming {
                    Ok((stream, _)) => {
                        connections.spawn(gateway::serve(stream, actor.clone(), true, runs.clone(), live.clone(), hints.clone(), bootstrap_rx.clone()));
                        activity.connections_changed(connections.len(), false);
                    }
                    Err(error) => {
                        eprintln!("view_socket_accept_failed: {error}");
                        tokio::time::sleep(JOURNAL_RETRY).await;
                    }
                }
            }
            Some(completed) = connections.join_next(), if !connections.is_empty() => {
                // A failed connection task counts as a client: restarting the clock is the safe side.
                let client = completed.unwrap_or_else(|error| {
                    eprintln!("connection_task_failed: {error}");
                    true
                });
                activity.connections_changed(connections.len(), client);
            }
            _ = idle_check.tick(), if connections.is_empty() => {
                if activity.exit_due().await {
                    runtime_idle::log_idle_exit();
                    break 0;
                }
            }
        }
    };
    ready_adapter::release();
    runtime_idle::unlink_sockets(&directory);
    drop(listener);
    drop(view);
    eligibility.abort_all();
    while eligibility.join_next().await.is_some() {}
    liveness_task.abort();
    drop(liveness_task.await);
    connections.abort_all();
    while connections.join_next().await.is_some() {}
    runs.shutdown();
    drop(runs);
    if tokio::time::timeout(
        std::time::Duration::from_secs(5),
        actor.shutdown_and_checkpoint(&mut writer_task),
    )
    .await
    .is_err()
    {
        eprintln!("journal_shutdown_checkpoint_timeout");
    }
    pidfile::shutdown(&directory, exit_code)
}
