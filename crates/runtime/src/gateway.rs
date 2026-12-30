//! Persistent Unix NDJSON transport, Engine v2 §6.
use anyhow::{Context, Result};
use serde::Serialize;
#[expect(
    clippy::disallowed_types,
    reason = "the gateway carries serialized request replies to the Unix socket"
)]
use serde_json::{Value, json};
use std::{
    collections::HashSet,
    sync::{
        Arc,
        atomic::{AtomicBool, AtomicU64, Ordering},
    },
    time::Duration,
};
use tokio::{
    io::AsyncWriteExt,
    net::{UnixStream, unix::OwnedWriteHalf},
    task::JoinSet,
    time::timeout,
};

use crate::{
    Dispatch, Journal, call, composition,
    journal_reply::CommandReply,
    roles::TurnReservation,
    fault::{CheckValue, EngineFault, FaultCode, FaultIds, Refusal, RefusalCode, Stage},
    hillclimb,
    journal_actor::CommitHints,
    protocol::{Command, GatewayCommand, Request},
    run_supervisor::{CommitWake, RunSupervisors},
    step_loop::StepJournal,
    turn_live::LiveRetries,
};

#[path = "gateway_subscription.rs"]
mod subscription;
#[path = "gateway_wire.rs"]
mod wire;
use subscription::{Selection, Subscription};
use wire::{Frame, Incoming, Reader};

const CONNECTION_COMMANDS_MAX: usize = 8;
const FRAME_TIMEOUT: Duration = Duration::from_millis(crate::protocol::FRAME_TIMEOUT_MS);
// A temporarily paused subscription reader may still drain and receive its
// lag notice. Only a peer that cannot drain within this deadline loses transport.
const PUSH_WRITE_TIMEOUT: Duration = Duration::from_secs(20);

/// Reply to `initialize`: protocol schema, transport limits and capabilities.
#[derive(Serialize)]
pub(crate) struct Initialized {
    schema: u8,
    offline: bool,
    edition: crate::edition::Edition,
    limits: InitializeLimits,
    capabilities: &'static [&'static str],
}

#[derive(Serialize)]
struct InitializeLimits {
    frame_bytes: usize,
    in_flight: usize,
    page: u64,
    live_events: u64,
    push_write_ms: u128,
    budgets: &'static crate::budgets::Budgets,
}

/// Reply to `describe`: the engine's command, plugin and capability catalog.
#[derive(Serialize)]
pub(crate) struct Described {
    versions: [u8; 2],
    retention: &'static str,
    target: std::path::PathBuf,
    commands: &'static [&'static str],
    plugins: &'static [&'static str],
    manifests: [hillclimb::Manifest; 1],
    capabilities: Vec<hillclimb::SchemaVersion>,
    max_depth: u8,
    max_page: u8,
    /// SHA-256 of the executable bytes this process started from.
    #[serde(rename = "runtimeSha256")]
    runtime_sha256: &'static str,
    #[serde(rename = "agentActions")]
    agent_actions: crate::research_actions::Capabilities,
    /// Pid, clients, idle time and work in flight, so a client can list and stop runtimes (SYN-6658).
    #[serde(skip_serializing_if = "Option::is_none")]
    lifecycle: Option<crate::runtime_idle::Lifecycle>,
}

static RUNTIME_SHA256: std::sync::OnceLock<std::result::Result<String, String>> =
    std::sync::OnceLock::new();

/// Hash the running executable once. `main` forces this before serving, so a
/// later upgrade that replaces the file on disk cannot change the reported identity.
pub(crate) fn runtime_sha256() -> Result<&'static str> {
    use sha2::{Digest, Sha256};
    let pinned = RUNTIME_SHA256.get_or_init(|| {
        let executable = std::env::current_exe().map_err(|error| error.to_string())?;
        let bytes = std::fs::read(&executable)
            .map_err(|error| format!("{}: {error}", executable.display()))?;
        Ok(format!("{:x}", Sha256::digest(bytes)))
    });
    match pinned {
        Ok(digest) => Ok(digest),
        Err(cause) => Err(anyhow::anyhow!("runtime_identity_unavailable: {cause}")),
    }
}

/// Reply to `subscribe`: the cursor the subscription starts after.
#[derive(Serialize)]
pub(crate) struct Subscribed {
    after: u64,
}

static NEXT_CONNECTION_ID: AtomicU64 = AtomicU64::new(1);

#[derive(Clone)]
struct Gateway {
    connection_id: u64,
    /// Set once the peer sends anything but `describe`. A describe-only probe (`synth-code
    /// runtimes`, the session-start notice) is not a client and must not restart the idle clock.
    client: Arc<AtomicBool>,
    actor: Journal,
    scoped: bool,
    runs: RunSupervisors,
    live: LiveRetries,
    hints: CommitHints,
    bootstrap_done: tokio::sync::watch::Receiver<bool>,
}

pub(crate) async fn serve(
    stream: UnixStream,
    actor: Journal,
    scoped: bool,
    runs: RunSupervisors,
    live: LiveRetries,
    hints: CommitHints,
    bootstrap_done: tokio::sync::watch::Receiver<bool>,
) -> bool {
    let client = Arc::new(AtomicBool::new(false));
    let gateway = Gateway {
        connection_id: NEXT_CONNECTION_ID.fetch_add(1, Ordering::Relaxed),
        client: client.clone(),
        actor,
        scoped,
        runs,
        live,
        hints,
        bootstrap_done,
    };
    if let Err(error) = gateway.connect(stream).await {
        eprintln!("gateway_connection_closed: {error}");
    }
    client.load(Ordering::Relaxed)
}

impl Gateway {
    async fn connect(&self, stream: UnixStream) -> Result<()> {
        let (reader, mut writer) = stream.into_split();
        let mut reader = Reader::new(reader);
        let Some(frame) = reader.next().await else {
            return Ok(());
        };
        if frame.version != 2 {
            let result = match frame.request {
                Ok((_, Incoming::Command(request))) => {
                    self.note_client(matches!(request.command, Command::Describe));
                    self.dispatch(request).await
                }
                Ok(_) => Err(invalid_request("legacy_command", FaultIds::default()).into()),
                Err(error) => Err(error),
            };
            return write(&mut writer, response(result)).await;
        }

        let mut commands = JoinSet::new();
        let result = self
            .multiplex(reader, &mut writer, frame, &mut commands)
            .await;
        // Accepted commands keep custody through peer disconnect, including after a failed write.
        while let Some(completed) = commands.join_next().await {
            if let Err(error) = completed {
                eprintln!("gateway_command_failed: {error}");
            }
        }
        result
    }

    async fn multiplex(
        &self,
        mut reader: Reader,
        writer: &mut OwnedWriteHalf,
        first: Frame,
        commands: &mut JoinSet<(u64, Result<CommandReply>)>,
    ) -> Result<()> {
        let mut active = HashSet::with_capacity(CONNECTION_COMMANDS_MAX);
        let mut subscription = None;
        // Native chat has no event subscription. Drop its presentation grant at EOF.
        let mut panel_host = None;
        let mut buffered = Some(first);
        let mut reading = true;
        // The connection lives until EOF, a transport failure or a server shutdown.
        while reading || !commands.is_empty() {
            tokio::select! {
                incoming = next_frame(&mut buffered, &mut reader), if reading => {
                    match incoming {
                        Some(frame) => {
                            self.receive(frame, writer, commands, &mut active, &mut subscription, &mut panel_host).await?;
                        }
                        None => {
                            reading = false;
                            panel_host = None;
                            subscription = None;
                        }
                    }
                }
                Some(done) = commands.join_next(), if !commands.is_empty() => {
                    let (id, result) = done.context("gateway_command_task_failed")?;
                    let removed = active.remove(&id);
                    debug_assert!(removed);
                    write(writer, command_reply(Some(id), result)).await?;
                }
                pushed = subscription::receive(&mut subscription), if subscription.is_some() => {
                    match (subscription.as_mut(), pushed) {
                        (Some(active), Some(push)) => {
                            let frame = active.frame(push).await?;
                            if frame.closes_subscription {
                                subscription = None;
                            }
                            write_for(writer, frame.body, PUSH_WRITE_TIMEOUT).await?;
                        }
                        _ => subscription = None,
                    }
                }
            }
        }
        Ok(())
    }

    /// Marks this connection a client unless the request was a `describe` probe.
    fn note_client(&self, describe: bool) {
        if !describe {
            self.client.store(true, Ordering::Relaxed);
        }
    }

    async fn receive(
        &self,
        frame: Frame,
        writer: &mut OwnedWriteHalf,
        commands: &mut JoinSet<(u64, Result<CommandReply>)>,
        active: &mut HashSet<u64>,
        subscription: &mut Option<Subscription>,
        panel_host: &mut Option<Arc<crate::surface::agent_ui::Policy>>,
    ) -> Result<()> {
        if frame.fatal {
            write(
                writer,
                command_reply(frame.id, frame.request.map(|_| CommandReply::Empty(()))),
            )
            .await?;
            anyhow::bail!("gateway_unrecoverable_frame");
        }
        if frame.version != 2 {
            return write(
                writer,
                command_reply(frame.id, Err(wire::version_error(2, frame.version))),
            )
            .await;
        }
        let (id, request) = match frame.request {
            Ok((Some(id), request)) => (id, request),
            Err(error) => return write(writer, command_reply(frame.id, Err(error))).await,
            Ok((None, _)) => {
                let refusal = invalid_request("positive_request_id", FaultIds::default());
                return write(writer, command_reply(None, Err(refusal.into()))).await;
            }
        };
        if active.contains(&id) {
            let refusal = invalid_request("request_id_not_in_flight", FaultIds::default());
            return write(writer, command_reply(Some(id), Err(refusal.into()))).await;
        }
        self.note_client(matches!(&request, Incoming::Command(command) if matches!(command.command, Command::Describe)));
        match request {
            Incoming::Gateway {
                run,
                viewer,
                command,
            } => {
                let result = match command {
                    GatewayCommand::Initialize {
                        client_version,
                        capabilities,
                    } => initialize(&client_version, &capabilities, self.scoped || viewer.is_some()),
                    GatewayCommand::MacPanelHost { enabled } => {
                        if self.scoped || viewer.is_some() || !run.starts_with("code-") {
                            Err(invalid_request("panel_host_requires_owner", run_ids(&run)).into())
                        } else {
                            *panel_host = if enabled {
                                Some(self.actor.surfaces().terminals.attach(
                                    &run, crate::surface::agent_ui::Policy::MacPanels,
                                )?)
                            } else {
                                None
                            };
                            Ok(CommandReply::Empty(()))
                        }
                    }
                    GatewayCommand::Subscribe { after, agent_ui } => {
                        if agent_ui.is_some() && (self.scoped || viewer.is_some()) {
                            Err(invalid_request("terminal_requires_owner", run_ids(&run)).into())
                        } else {
                            self.subscribe(subscription, run, viewer, after, None, agent_ui).await
                        }
                    }
                    GatewayCommand::SourceSubscribe {
                        after,
                        source,
                        view_id,
                    } => {
                        self.subscribe(
                            subscription,
                            run,
                            viewer,
                            after,
                            Some(Selection { source, view_id }),
                            None,
                        )
                        .await
                    }
                };
                write(writer, command_reply(Some(id), result)).await
            }
            Incoming::Command(request) => {
                if active.len() == CONNECTION_COMMANDS_MAX {
                    let ids = run_ids(&request.run);
                    let mut refusal = Refusal::limit(
                        RefusalCode::InvalidRequest,
                        Stage::Request,
                        "in_flight_commands_lt",
                        CONNECTION_COMMANDS_MAX as u64,
                        active.len() as u64,
                        ids,
                    );
                    refusal.retryable = true;
                    return write(writer, command_reply(Some(id), Err(refusal.into()))).await;
                }
                let inserted = active.insert(id);
                debug_assert!(inserted);
                let gateway = self.clone();
                commands.spawn(async move { (id, gateway.dispatch(request).await) });
                Ok(())
            }
        }
    }

    async fn subscribe(
        &self,
        active: &mut Option<Subscription>,
        run: String,
        viewer: Option<String>,
        after: u64,
        selection: Option<Selection>,
        policy: Option<crate::surface::agent_ui::Policy>,
    ) -> Result<CommandReply> {
        let terminal = policy.map(|p| self.actor.surfaces().terminals.attach(&run, p)).transpose()?;
        let mut opened = Subscription::open(self.clone(), run, viewer, after, selection).await?;
        opened.terminal = terminal;
        *active = Some(opened);
        Ok(Subscribed { after }.into())
    }

    async fn dispatch(&self, request: Request) -> Result<CommandReply> {
        if matches!(
            &request.command,
            Command::ModelList(_) | Command::ModelSelect(_) | Command::ModelInspect(_)
        ) {
            let ids = run_ids(&request.run);
            return self
                .dispatch_inner(request)
                .await
                .map_err(|error| catalog_refusal(error, ids));
        }
        self.dispatch_inner(request).await
    }

    async fn dispatch_inner(&self, mut request: Request) -> Result<CommandReply> {
        match &mut request.command {
            Command::SourceRegister(registration) => {
                registration.connection_id = Some(self.connection_id);
            }
            Command::SourceFrame(frame) => {
                frame.connection_id = Some(self.connection_id);
            }
            Command::SourceHealth(health) => {
                health.connection_id = Some(self.connection_id);
            }
            _ => {}
        }
        if self.scoped || request.viewer.is_some() {
            check_scope(
                &request.run,
                request.viewer.as_deref(),
                matches!(
                    request.command,
                    Command::Events { .. }
                        | Command::Watch { .. }
                        | Command::SourceSnapshot(_)
                        | Command::SourceEvents(_)
                ),
            )?;
        }
        if let Command::Watch {
            after,
            limit,
            wait_ms,
        } = &request.command
        {
            if request.version == 2 {
                return Err(invalid_request("subscribe_transport", run_ids(&request.run)).into());
            }
            return self.legacy_watch(&request, *after, *limit, *wait_ms).await;
        }
        if let Command::TurnLive { id, after } = &request.command {
            return CommandReply::encoded(&self.live.page(&request.run, id, *after)?);
        }
        if request.version != 2 && crate::surface::is_command(&request.command) {
            return Err(invalid_request("surface_protocol_v2", run_ids(&request.run)).into());
        }
        if let Command::Describe = request.command {
            return describe(crate::runtime_idle::lifecycle().await);
        }
        if !*self.bootstrap_done.borrow() {
            let mut wait = self.bootstrap_done.clone();
            wait.wait_for(|done| *done)
                .await
                .context("default_pack_bootstrap_aborted")?;
        }
        if let Some(reply) = crate::agent_box::session::person(&self.actor, &request.run, &request.command).await? {
            return Ok(reply);
        }
        if let Some(reply) = crate::agent_box::agent_run::person(&self.actor, &request.run, &request.command).await? {
            return Ok(reply);
        }
        if let Command::ModelList(list) = &request.command {
            crate::model_discovery::refresh(&self.actor, &request.run, list).await?;
        }
        if let Command::SourceSnapshot(_) = &request.command {
            let run = request.run.clone();
            let reply = call(&self.actor, Dispatch::Request(request), false).await?;
            let CommandReply::SourceSnapshot(mut snapshot) = reply else {
                anyhow::bail!("invalid_source_snapshot_reply");
            };
            snapshot.attach_live(&run, self.actor.surfaces())?;
            return Ok(snapshot.into());
        }
        if let Command::GetInputResult { .. } = &request.command {
            let run = request.run.clone();
            let reply = call(&self.actor, Dispatch::Request(request), false).await?;
            let CommandReply::InputResult(mut receipt) = reply else {
                anyhow::bail!("invalid_input_result_reply");
            };
            if !receipt.has_result()
                && let Some(turn) = receipt.admitted_turn()
            {
                receipt.attempt_state = self.live.retry_status(&run, turn)?;
            }
            return Ok(receipt.into());
        }
        let turn = match &request.command {
            Command::Turn { id, .. } => Some((request.run.clone(), id.clone())),
            _ => None,
        };
        let wake = CommitWake::for_request(&request);
        let ended = matches!(&request.command, Command::End { .. }).then(|| request.run.clone());
        let retain_custody = turn.is_some()
            || wake.is_some()
            || (!crate::journal::is_read(&request) && crate::surface::is_command(&request.command));
        if let Some((run, id)) = &turn {
            self.runs.require_account(run, id).await?;
        }
        let observed = crate::core_eligibility::checked_denial(&self.actor, &request).await?;
        let reply = match observed {
            Some(denial) => {
                let surfaces = self.actor.surfaces().clone();
                self.actor.transact(move |db| {
                    crate::journal::apply_writer_with_checked_denial(db, request, &surfaces, Some(&denial))
                }).await?
            }
            None => call(&self.actor, Dispatch::Request(request), retain_custody).await?,
        };
        if let CommandReply::SideControls(controls) = &reply {
            for (worker, turn) in &controls.stopped {
                self.runs.wake_turn(worker, turn);
            }
        }
        if let Some(wake) = wake {
            self.runs.wake(wake);
        }
        if let Some(run) = ended {
            // The changes were kept after each call, so nothing waits for this.
            tokio::task::spawn_blocking(move || {
                crate::agent_box::agent_run::end(&run);
                if let Err(refusal) = crate::agent_box::session::end(&run) {
                    eprintln!("agent_box_not_ended: {refusal}");
                }
            });
        }
        if let Some((run, id)) = turn {
            return match reply {
                CommandReply::TurnReservation(TurnReservation::Dispatch(work)) => self
                    .runs
                    .admit(run, id, work)
                    .await?
                    .await
                    .context("turn_actor_receipt_closed")?,
                CommandReply::TurnReservation(TurnReservation::Saved(result)) => {
                    Ok(CommandReply::Encoded(result))
                }
                _ => anyhow::bail!("invalid_turn_reservation"),
            };
        }
        Ok(reply)
    }

    async fn legacy_watch(
        &self,
        request: &Request,
        after: u64,
        limit: Option<u64>,
        wait_ms: Option<u64>,
    ) -> Result<CommandReply> {
        let wait = wait_ms.unwrap_or(crate::protocol::WATCH_DEFAULT_MS);
        if wait > crate::protocol::WATCH_MAX_MS {
            return Err(Refusal::limit(
                RefusalCode::WatchTimeoutLimit,
                Stage::Request,
                "watch_ms_lte",
                crate::protocol::WATCH_MAX_MS,
                wait,
                run_ids(&request.run),
            )
            .into());
        }
        let deadline = tokio::time::Instant::now() + Duration::from_millis(wait);
        let mut hints = self.hints.subscribe();
        loop {
            hints.borrow_and_update();
            let batch = self
                .page(&request.run, request.viewer.as_deref(), after, limit, None)
                .await?;
            let (cursor, terminal) = match &batch {
                CommandReply::EventPage(page) => (page.cursor(), page.terminal()),
                CommandReply::PublicPage(page) => (page.cursor(), page.terminal()),
                _ => anyhow::bail!("invalid_watch_page"),
            };
            if cursor != after || terminal {
                return Ok(batch);
            }
            match tokio::time::timeout_at(deadline, hints.changed()).await {
                Err(_) => return Ok(batch),
                Ok(result) => result.context("commit_hints_closed")?,
            }
        }
    }

    async fn page(
        &self,
        run: &str,
        viewer: Option<&str>,
        after: u64,
        limit: Option<u64>,
        selection: Option<&Selection>,
    ) -> Result<CommandReply> {
        let command = match selection {
            Some(Selection { source, view_id }) => {
                Command::SourceEvents(crate::surface::SourceEvents {
                    source: source.clone(),
                    view_id: view_id.clone(),
                    after,
                    limit,
                })
            }
            None => Command::Events { after, limit },
        };
        let request = Request {
            version: 2,
            viewer: viewer.map(str::to_owned),
            run: run.to_owned(),
            command,
        };
        call(&self.actor, Dispatch::Request(request), false)
            .await
            .map_err(|error| {
                if error.downcast_ref::<Refusal>().is_some_and(|refusal| {
                    refusal.code
                        == RefusalCode::Domain(
                            crate::domain_refusal::DomainRefusalCode::ViewerAccessDenied,
                        )
                }) {
                    scope_refusal(run).into()
                } else {
                    error
                }
            })
    }
}

async fn next_frame(first: &mut Option<Frame>, reader: &mut Reader) -> Option<Frame> {
    if let Some(frame) = first.take() {
        return Some(frame);
    }
    reader.next().await
}

fn initialize(client_version: &str, capabilities: &[String], scoped: bool) -> Result<CommandReply> {
    const CLIENT_VERSION_BYTES_MAX: usize = 128;
    const CAPABILITIES_MAX: usize = 32;

    let client_version_bytes = client_version.len();
    if client_version_bytes == 0 {
        return Err(Refusal::limit(
            RefusalCode::InvalidRequest,
            Stage::Request,
            "client_version_bytes_gte",
            1,
            0,
            FaultIds::default(),
        )
        .into());
    }
    if client_version_bytes > CLIENT_VERSION_BYTES_MAX {
        return Err(Refusal::limit(
            RefusalCode::InvalidRequest,
            Stage::Request,
            "client_version_bytes_lte",
            CLIENT_VERSION_BYTES_MAX as u64,
            client_version_bytes as u64,
            FaultIds::default(),
        )
        .into());
    }
    if capabilities.len() > CAPABILITIES_MAX {
        return Err(Refusal::limit(
            RefusalCode::InvalidRequest,
            Stage::Request,
            "initialize_capabilities_lte",
            CAPABILITIES_MAX as u64,
            capabilities.len() as u64,
            FaultIds::default(),
        )
        .into());
    }
    let supported: &'static [&'static str] = if scoped {
        &["subscribe", "source.subscribe", "source.snapshot"]
    } else {
        &[
            "subscribe",
            "live_frames",
            "multiplexed_commands",
            "surface_state",
            "agent_ui",
            "agent_ui_views",
            "mac_panel_host",
            "side_angel_v1",
            "side_angel_manager_v1",
            "side_angel_team_v1",
            "job_launch_custody",
            "input_sender",
        ]
    };
    Ok(Initialized {
        schema: 2,
        offline: crate::core_eligibility::is_offline(),
        edition: crate::edition::EDITION,
        limits: InitializeLimits {
            frame_bytes: wire::FRAME_BYTES_MAX,
            in_flight: CONNECTION_COMMANDS_MAX,
            page: subscription::PAGE_EVENTS_MAX,
            live_events: subscription::LIVE_BACKLOG_MAX,
            push_write_ms: PUSH_WRITE_TIMEOUT.as_millis(),
            budgets: &crate::budgets::LIMITS,
        },
        capabilities: supported,
    }
    .into())
}

const COMMAND_NAMES: &[&str] = &[
    "start",
    "trace",
    "read",
    "read_blob",
    "put_input_blob",
    "get_input",
    "get_input_result",
    "submit_input",
    "withdraw_input",
    "give_input",
    "wake.fire_now",
    "propose",
    "approve",
    "clear_grants",
    "deny",
    "defer",
    "execute",
    "record",
    "describe",
    "configure",
    "set_model",
    "set_settings_apply",
    "set_service_tier",
    "turn",
    "assess",
    "spawn",
    "close",
    "documents",
    "revise",
    "snapshot",
    "cancel",
    "steer",
    "edit_request",
    "preview",
    "end",
    "resume_provider",
    "resolve_provider_approval",
    "turn_live",
    "resume",
    "checkpoint",
    "events",
    "composition",
    "acknowledge",
    "watch",
    "viewer",
    "hillclimb.campaign.revise",
    "hillclimb.candidate.freeze",
    "hillclimb.grade.record",
    "core.intent.submit",
    "review.decision.open",
    "initialize",
    "subscribe",
    "ui_manage",
    "source.register",
    "glyph.register",
    "hillclimb.evidence.bind",
    "memory.read.record",
    "source.fact",
    "source.frame",
    "source.health",
    "source.snapshot",
    "source.events",
    "source.subscribe",
    "source.viewer",
    "nodes.active",
    "hillclimb.results",
    "rex_open_view",
    "rex_lookup_view",
    "rex_close_view",
    "owner_view",
    "approvals.list",
    "panels.standing",
    "auto_approve.report",
    "inline.views",
    "mcp.results",
    "mcp.follow",
    "build_wake_authority",
    "monitor.control",
    "monitor.control_status",
    "monitor.control_identity",
    "automation.list",
    "automation.control",
    "automation.link",
    "job.launch.bind",
    "job.launch.settle",
    "job.stop.refused",
    "memory.record",
    "plugin.access.revoked",
    "glyph.view_intent.record",
    "glyph.view_intent.resolve",
    "mcp.event.record",
    "side_angel",
    "portal",
    "agent_ui_owner",
    "playbook",
    "plan",
    "set_goal",
    "workflow.replay",
    "workflow.bind",
    "workflow.preview_trigger",
    "command_log",
    "model/list",
    "model/inspect",
    "model/select",
    "fork",
    "project_history",
    "project_continue",
    "folder_add",
    "folder_remove",
    "extra_folder",
    "box_plan",
    "box_start",
    "box_changes",
    "box_change",
    "box_check",
    "box_copy_back",
    "box_agent",
    "mac_panel_host",
];

#[cfg(test)]
#[test]
fn described_commands_match_both_wire_enums() -> Result<()> {
    // Serde lists the complete expected variant set for an unknown tag.
    let unknown = r#"{"op":"not_a_command"}"#;
    let mut names = std::collections::BTreeSet::new();
    for message in [
        serde_json::from_str::<Command>(unknown)
            .err()
            .context("unknown command accepted")?
            .to_string(),
        serde_json::from_str::<GatewayCommand>(unknown)
            .err()
            .context("unknown gateway command accepted")?
            .to_string(),
    ] {
        let variants = message
            .split_once("expected one of ")
            .map(|(_, rest)| rest)
            .unwrap_or("");
        names.extend(variants.split('`').skip(1).step_by(2).map(str::to_owned));
    }
    assert_eq!(names.len(), COMMAND_NAMES.len());
    assert!(COMMAND_NAMES.iter().all(|name| names.contains(*name)));
    Ok(())
}

fn describe(lifecycle: Option<crate::runtime_idle::Lifecycle>) -> Result<CommandReply> {
    Ok(Described {
        lifecycle,
        versions: [1, 2],
        retention: "local_until_removed",
        target: std::env::current_dir()?,
        commands: COMMAND_NAMES,
        plugins: &["research","memory","skills","swarms","hillclimb"],
        manifests: [hillclimb::manifest()],
        capabilities: composition::installed_capabilities(),
        max_depth: 4,
        max_page: 100,
        runtime_sha256: runtime_sha256()?,
        agent_actions: crate::research_actions::capabilities(),
    }
    .into())
}

fn check_scope(run: &str, token: Option<&str>, read_only: bool) -> Result<()> {
    if token.is_none() || !read_only {
        return Err(scope_refusal(run).into());
    }
    Ok(())
}

fn scope_refusal(run: &str) -> Refusal {
    Refusal {
        code: RefusalCode::ViewerAccessDenied,
        stage: Stage::Request,
        retryable: false,
        retry_after_ms: None,
        failed_check: "viewer_scoped_read",
        expected: CheckValue::Flag(true),
        actual: CheckValue::Flag(false),
        ids: run_ids(run),
    }
}

fn catalog_refusal(error: anyhow::Error, ids: FaultIds) -> anyhow::Error {
    use crate::model_catalog::{CatalogContractError, CatalogContractErrorCode as Code};
    let Some(contract) = error.downcast_ref::<CatalogContractError>() else {
        return error;
    };
    let check = match contract.code {
        Code::InvalidValue => "catalog_value_valid",
        Code::InvalidCursor => "catalog_cursor_valid",
        Code::RevisionMismatch => "catalog_revision_matches",
        Code::SchemaVersionIncompatible => "catalog_schema_supported",
        _ => return error,
    };
    invalid_request(check, ids).into()
}

fn invalid_request(check: &'static str, ids: FaultIds) -> Refusal {
    Refusal {
        code: RefusalCode::InvalidRequest,
        stage: Stage::Request,
        retryable: false,
        retry_after_ms: None,
        failed_check: check,
        expected: CheckValue::Flag(true),
        actual: CheckValue::Flag(false),
        ids,
    }
}

fn run_ids(run: &str) -> FaultIds {
    FaultIds {
        run: crate::journal::identifier(run).then(|| run.to_owned()),
        turn: None,
    }
}

#[expect(
    clippy::disallowed_types,
    reason = "returns or forwards the serialized Unix protocol reply"
)]
fn command_reply(id: Option<u64>, result: Result<CommandReply>) -> Value {
    let mut reply = response(result);
    reply["type"] = json!("reply");
    reply["id"] = json!(id);
    reply
}

#[expect(
    clippy::disallowed_types,
    reason = "returns or forwards the serialized Unix protocol reply"
)]
fn response(result: Result<CommandReply>) -> Value {
    // The gateway frame is the one place a typed reply becomes JSON.
    match result.and_then(|reply| Ok(serde_json::to_value(reply)?)) {
        Ok(result) => json!({"ok":true,"result":result}),
        Err(error) => {
            if let Some(fault) = error.downcast_ref::<EngineFault>() {
                json!({"ok":false,"error":error.to_string(),"code":fault.detail.code,"fault":fault})
            } else if let Some(refusal) = error.downcast_ref::<Refusal>() {
                json!({"ok":false,"error":error.to_string(),"code":refusal.code,"refusal":refusal})
            } else if let Some(refusal) = error.downcast_ref::<crate::mcp_bridge::host::HostRefusal>() {
                json!({"ok":false,"error":error.to_string(),"code":refusal.code,"refusal":refusal})
            } else if let Some(refused) = error.downcast_ref::<crate::effect_refusal::ResearchRefused>() {
                json!(crate::effect_refusal::RefusedAnswer::of(refused)) // lane:followups
            } else if let Some(missing) = error.downcast_ref::<composition::Unavailable>() {
                json!({"ok":false,"error":error.to_string(),"code":missing.refusal.code,"detail":missing.requirement,"refusal":missing.refusal})
            } else {
                // The client gets the plain code. The cause belongs in the private daemon log.
                eprintln!("gateway_command_failed: {error:#}");
                let fault = EngineFault::new(
                    "daemon",
                    Stage::Request,
                    FaultCode::CommandFailed,
                    FaultCode::CommandFailed.name(),
                    FaultIds::default(),
                );
                json!({"ok":false,"error":fault.to_string(),"code":fault.detail.code,"fault":fault})
            }
        }
    }
}

#[expect(
    clippy::disallowed_types,
    reason = "returns or forwards the serialized Unix protocol reply"
)]
async fn write(writer: &mut OwnedWriteHalf, frame: Value) -> Result<()> {
    write_for(writer, frame, FRAME_TIMEOUT).await
}

async fn write_for(
    writer: &mut OwnedWriteHalf,
    frame: impl Serialize,
    deadline: Duration,
) -> Result<()> {
    let mut line = serde_json::to_vec(&frame).context("encode_gateway_frame")?;
    line.push(b'\n');
    timeout(deadline, writer.write_all(&line))
        .await
        .context("gateway_write_timeout")?
        .context("gateway_write")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn initialize_advertises_the_compiled_edition() -> Result<()> {
        let CommandReply::Initialized(reply) = initialize("test", &[], false)? else {
            anyhow::bail!("initialize returned another reply");
        };
        let wire = serde_json::to_value(&reply)?;
        let expected = if cfg!(feature = "public-edition") { "public" } else { "beta" };
        assert_eq!(wire["edition"], expected);
        Ok(())
    }

    #[test]
    fn initialize_job_launch_custody_is_owner_only() -> Result<()> {
        for (scoped, expected) in [(false, true), (true, false)] {
            let CommandReply::Initialized(reply) = initialize("test", &[], scoped)? else {
                anyhow::bail!("initialize returned another reply");
            };
            assert_eq!(reply.capabilities.contains(&"job_launch_custody"), expected);
        }
        Ok(())
    }

    /// lane:followups guard: an execute whose research effect was refused answers with the
    /// typed refusal, never the generic `command_failed`. Dropping the gateway's
    /// `ResearchRefused` arm fails this.
    #[test]
    fn refused_research_effect_answers_typed() {
        let detail = json!({"code":"workspace_evaluator_refused","stage":"evaluate","cause":"evaluator_exit_1"}).to_string();
        let refused = crate::effect_refusal::ResearchRefused {
            refusal: crate::effect_refusal::EffectRefusal::from_adapter(&detail),
            detail,
        };
        let reply = response(Err(anyhow::Error::new(refused).context("execute")));
        assert_eq!(reply["code"], "research_effect_refused", "{reply}");
        assert_eq!(reply["refusal"]["code"], "workspace_evaluator_refused");
        assert_eq!(reply["refusal"]["cause"], "evaluator_exit_1");
        assert!(reply.get("fault").is_none(), "{reply}");
    }

    #[test]
    fn saved_turn_replays_the_existing_wire_object() -> Result<()> {
        let body = json!({"outcome":"complete","id":"turn","future_field":{"receipt":17}});
        let saved = serde_json::value::RawValue::from_string(body.to_string())?;
        let reply = response(Ok(CommandReply::Encoded(saved)));
        assert_eq!(reply["result"], body);
        Ok(())
    }

    #[test]
    fn describe_reports_the_running_executable_sha256() -> Result<()> {
        use sha2::{Digest, Sha256};
        let expected = format!("{:x}", Sha256::digest(std::fs::read(std::env::current_exe()?)?));
        assert_eq!(runtime_sha256()?, expected);
        let reply = response(describe(None));
        assert_eq!(reply["result"]["runtimeSha256"], expected.as_str());
        Ok(())
    }
}

#[cfg(test)]
#[test]
fn catalog_validation_preserves_request_and_run() -> Result<()> {
    use crate::model_catalog::{CatalogContractError, CatalogContractErrorCode as Code};
    for (code, check) in [
        (Code::InvalidValue, "catalog_value_valid"),
        (Code::InvalidCursor, "catalog_cursor_valid"),
        (Code::RevisionMismatch, "catalog_revision_matches"),
        (Code::SchemaVersionIncompatible, "catalog_schema_supported"),
    ] {
        let error = CatalogContractError::new(code, "field", "invalid");
        let refusal = catalog_refusal(error.into(), run_ids("catalog-run"));
        let typed = refusal.downcast_ref::<Refusal>().context("typed catalog refusal")?;
        assert_eq!(typed.ids.run.as_deref(), Some("catalog-run"));
        assert_eq!(typed.failed_check, check);
        assert_eq!(typed.code, RefusalCode::InvalidRequest);
        assert!(matches!(typed.stage, Stage::Request));
        assert!(!typed.retryable);
        let reply = command_reply(Some(41), Err(refusal));
        assert_eq!(reply["id"], 41);
        assert_eq!(reply["refusal"]["ids"]["run"], "catalog-run");
        assert_eq!(reply["refusal"]["failed_check"], check);
    }
    for code in [
        Code::PluginAuthorizationForbidden,
        Code::AuthorizationInvariantViolated,
        Code::DuplicateModelIdentity,
    ] {
        let error = CatalogContractError::new(code, "field", "invalid");
        let preserved = catalog_refusal(error.into(), run_ids("catalog-run"));
        assert_eq!(preserved.downcast_ref::<CatalogContractError>().map(|e| e.code), Some(code));
    }
    Ok(())
}
