//! Native custody for a research job's Rex terminal (SYN-6289).

use super::{Reply, full_id, read_reply, rex};
use serde::{Deserialize, Serialize, de::DeserializeOwned};
use serde_json::value::RawValue;
use std::fs::File;
use std::io::Read;
use std::os::unix::fs::PermissionsExt;
use std::os::unix::process::CommandExt;
use std::path::Path;
use std::process::Command;

const SHELL_FLAVOR: &str = "com.superlogical.terminal.shell";

// Serialized structs here declare fields in key order: the job's wire encoding
// predates these types and sorted every object's keys.
#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
struct Anchor {
    block_id: String,
    host_id: String,
    session_id: String,
}

#[derive(Serialize)]
struct ServerAnchor {
    anchor: Anchor,
    instance_id: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Intent {
    anchor: Anchor,
    label: String,
}

#[derive(Deserialize)]
struct BoundBlock {
    block_id: String,
}

#[derive(Deserialize)]
struct Block {
    block_id: String,
    label: String,
    host_id: String,
    flavor: String,
    placement: String,
}

#[derive(Deserialize)]
struct Blocks {
    blocks: Vec<Block>,
}

#[derive(Deserialize)]
struct View {
    windows: Vec<Window>,
}

#[derive(Deserialize)]
struct Window {
    layers: Vec<Layer>,
}

#[derive(Deserialize)]
struct Layer {
    layer_id: String,
    kind: String,
    blocks: Vec<BoundBlock>,
}

/// The job's stdout reply for one successful action.
#[derive(Serialize)]
#[serde(untagged)]
enum JobReply {
    /// `anchor`: the caller's own pane.
    Anchor(Anchor),
    /// `remote-anchor`: the caller's pane on a routed Rex server.
    Routed(ServerAnchor),
    /// `launch` and `lookup`: the job's terminal in the caller's session.
    Located { block_id: String, session_id: String },
    /// `remote-target`: the job's terminal on a routed server.
    Target { block_id: String },
    /// `float` or `minimize` of an already floating layer.
    Layer {
        layer_id: String,
        revision: Option<Box<RawValue>>,
        state: LayerState,
    },
    /// `float` of a placed block and `ports`: Rex's reply, relayed verbatim.
    Relayed(Box<RawValue>),
}

#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
enum LayerState {
    Minimized,
    Normal,
}

/// The `request.json` binding; the job only reads its workspace.
#[derive(Deserialize)]
struct JobRequest {
    workspace: String,
}

#[derive(Deserialize)]
struct LayerRevision {
    revision: Option<Box<RawValue>>,
}

#[derive(Serialize)]
struct NoArgs {}

#[derive(Serialize)]
struct NewBlock<'a> {
    flavor: &'static str,
    label: &'a str,
    options: ShellOptions<'a>,
}

#[derive(Serialize)]
struct ShellOptions<'a> {
    command: [&'a Path; 5],
    cwd: &'a str,
    exit: ExitPolicy,
    shell: &'static str,
}

#[derive(Serialize)]
struct ExitPolicy {
    on_completion: bool,
}

#[derive(Serialize)]
struct SetLayerState<'a> {
    focus: bool,
    layer_id: &'a str,
    state: LayerState,
}

#[derive(Serialize)]
struct MoveBlock<'a> {
    anchor_block_id: &'a str,
    block_id: &'a str,
}

#[derive(Serialize)]
struct FloatBlock<'a> {
    block_id: &'a str,
    bounds: [f64; 4],
}

#[derive(Serialize)]
struct BlockMethod<'a> {
    args: NoArgs,
    block_id: &'a str,
    method: &'static str,
}

/// The job's stdout reply for a refused action.
#[derive(Serialize)]
struct JobRefusal<'a> {
    error: JobError<'a>,
}

#[derive(Serialize)]
struct JobError<'a> {
    code: Fault,
    service: &'static str,
    stage: &'a str,
}

/// Serialized as the stable `rex_job_*` wire code.
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
enum Fault {
    #[serde(rename = "rex_job_action_invalid")]
    ActionInvalid,
    #[serde(rename = "rex_job_binding_invalid")]
    BindingInvalid,
    #[serde(rename = "rex_job_not_owned")]
    NotOwned,
    #[serde(rename = "rex_job_not_floating")]
    NotFloating,
    #[serde(rename = "rex_job_unavailable")]
    Unavailable,
    #[serde(rename = "rex_job_in_doubt")]
    InDoubt,
    #[serde(rename = "rex_job_target_unverified")]
    TargetUnverified,
}

type Result<T> = std::result::Result<T, Fault>;

fn routed_command(route: Option<&str>) -> Command {
    let mut command = rex();
    if let Some(route) = route {
        command.args(["-S", route]);
    }
    command
}

fn rpc<T: DeserializeOwned>(session: &str, method: &str, body: &impl Serialize) -> Result<T> {
    routed_rpc(None, session, method, body)
}

fn routed_rpc<T: DeserializeOwned>(
    route: Option<&str>,
    session: &str,
    method: &str,
    body: &impl Serialize,
) -> Result<T> {
    let body = serde_json::to_string(body).map_err(|_| Fault::BindingInvalid)?;
    let mut command = routed_command(route);
    command.args(["api", "call", "-s", session, method, &body]);
    match read_reply(&mut command) {
        Reply::Received(bytes) => serde_json::from_slice(&bytes).map_err(|_| Fault::InDoubt),
        Reply::LocalSpawnFailed => Err(Fault::Unavailable),
        Reply::Uncertain => Err(Fault::InDoubt),
    }
}

fn current_anchor() -> Result<Anchor> {
    let block = std::env::var("REX_BLOCK").map_err(|_| Fault::Unavailable)?;
    Ok(anchor_on(None, &block, None)?.anchor)
}

fn anchor_on(
    route: Option<&str>,
    block: &str,
    explicit_session: Option<&str>,
) -> Result<ServerAnchor> {
    if !full_id(block, "block:") {
        return Err(Fault::BindingInvalid);
    }
    let mut command = routed_command(route);
    // Rex only resolves the caller's pane through REX_BLOCK on the local route.
    if route.is_none() {
        command.env("REX_BLOCK", block);
    }
    command.args(["whoami", "--json"]);
    let Reply::Received(bytes) = read_reply(&mut command) else {
        return Err(Fault::Unavailable);
    };
    #[derive(Deserialize)]
    struct Identity {
        host_id: String,
        instance_id: String,
        session_id: Option<String>,
        block_id: Option<String>,
    }
    let identity: Identity =
        serde_json::from_slice(&bytes).map_err(|_| Fault::Unavailable)?;
    let session_id = if let Some(session) = explicit_session {
        session.to_owned()
    } else {
        if identity.block_id.as_deref() != Some(block) {
            return Err(Fault::NotOwned);
        }
        identity.session_id.ok_or(Fault::NotOwned)?
    };
    if !full_id(&session_id, "session:") {
        return Err(Fault::NotOwned);
    }
    let session: Blocks = routed_rpc(route, &session_id, "session.list_blocks", &NoArgs {})
        .map_err(|error| {
            if error == Fault::InDoubt {
                Fault::TargetUnverified
            } else {
                error
            }
        })?;
    if !session.blocks.iter().any(|entry| {
        entry.block_id == block && entry.host_id == identity.host_id && entry.placement == "placed"
    }) {
        return Err(Fault::NotOwned);
    }
    Ok(ServerAnchor {
        anchor: Anchor {
            host_id: identity.host_id,
            session_id,
            block_id: block.to_owned(),
        },
        instance_id: identity.instance_id,
    })
}

fn binding<T: DeserializeOwned>(directory: &Path, name: &str) -> Result<T> {
    let file = File::open(directory.join(name)).map_err(|_| Fault::BindingInvalid)?;
    serde_json::from_reader(file.take(32 * 1024 + 1)).map_err(|_| Fault::BindingInvalid)
}

fn intent(directory: &Path, caller: &Anchor) -> Result<Intent> {
    let metadata = directory
        .metadata()
        .map_err(|_| Fault::BindingInvalid)?;
    if !metadata.is_dir() || metadata.permissions().mode() & 0o077 != 0 {
        return Err(Fault::BindingInvalid);
    }
    let intent: Intent = binding(directory, "rex-intent.json")?;
    if !intent
        .label
        .strip_prefix("synth-job-")
        .is_some_and(|nonce| {
            nonce.len() == 32 && nonce.bytes().all(|byte| byte.is_ascii_hexdigit())
        })
    {
        return Err(Fault::BindingInvalid);
    }
    if intent.anchor.session_id != caller.session_id || intent.anchor.host_id != caller.host_id {
        return Err(Fault::NotOwned);
    }
    Ok(intent)
}

fn owned_block(route: Option<&str>, intent: &Intent, expected: Option<&str>) -> Result<Block> {
    let blocks: Blocks = routed_rpc(
        route,
        &intent.anchor.session_id,
        "session.list_blocks",
        &NoArgs {},
    )?;
    select_block(blocks, intent, expected)
}

fn select_block(blocks: Blocks, intent: &Intent, expected: Option<&str>) -> Result<Block> {
    let mut matching = blocks
        .blocks
        .into_iter()
        .filter(|block| block.label == intent.label);
    let block = matching.next().ok_or(Fault::NotOwned)?;
    if matching.next().is_some()
        || !full_id(&block.block_id, "block:")
        || block.host_id != intent.anchor.host_id
        || block.flavor != SHELL_FLAVOR
        || expected.is_some_and(|expected| expected != block.block_id)
    {
        return Err(Fault::NotOwned);
    }
    Ok(block)
}

fn launch(directory: &Path, caller: &Anchor, intent: &Intent, python: &Path) -> Result<JobReply> {
    if caller != &intent.anchor || !python.is_absolute() {
        return Err(Fault::NotOwned);
    }
    let request: JobRequest = binding(directory, "request.json")?;
    let workspace = request.workspace.as_str();
    if !Path::new(workspace).is_absolute() {
        return Err(Fault::BindingInvalid);
    }
    let created: BoundBlock = rpc(
        &caller.session_id,
        "session.new_block",
        &NewBlock {
            flavor: SHELL_FLAVOR,
            label: &intent.label,
            options: ShellOptions {
                command: [
                    python,
                    Path::new("-m"),
                    Path::new("synth_code.research_job_worker"),
                    directory,
                    Path::new("--rex"),
                ],
                cwd: workspace,
                exit: ExitPolicy {
                    on_completion: false,
                },
                shell: "none",
            },
        },
    )?;
    let block = owned_block(None, intent, Some(&created.block_id))?;
    if block.placement != "detached" {
        return Err(Fault::InDoubt);
    }
    Ok(JobReply::Located {
        block_id: block.block_id,
        session_id: caller.session_id.clone(),
    })
}

fn layer(session: &str, block: &str) -> Result<Option<Layer>> {
    let view: View = rpc(session, "session.view", &NoArgs {})?;
    select_layer(view, block)
}

fn select_layer(view: View, block: &str) -> Result<Option<Layer>> {
    let mut matches = view
        .windows
        .into_iter()
        .flat_map(|window| window.layers)
        .filter(|layer| layer.blocks.iter().any(|entry| entry.block_id == block));
    let selected = matches.next();
    if matches.next().is_some() {
        return Err(Fault::NotOwned);
    }
    Ok(selected)
}

fn set_layer(session: &str, layer: Layer, state: LayerState) -> Result<JobReply> {
    if layer.blocks.len() != 1 || !full_id(&layer.layer_id, "layer:") {
        return Err(Fault::NotOwned);
    }
    let result: LayerRevision = rpc(
        session,
        "session.set_layer_state",
        &SetLayerState {
            focus: false,
            layer_id: &layer.layer_id,
            state,
        },
    )?;
    Ok(JobReply::Layer {
        layer_id: layer.layer_id,
        revision: result.revision,
        state,
    })
}

fn display(action: &str, caller: &Anchor, block: Block) -> Result<JobReply> {
    let session = &caller.session_id;
    let layer = layer(session, &block.block_id)?;
    if let Some(layer) = layer.filter(|layer| layer.kind == "floating") {
        let state = if action == "minimize" {
            LayerState::Minimized
        } else {
            LayerState::Normal
        };
        return set_layer(session, layer, state);
    }
    if action == "minimize" {
        return Err(Fault::NotFloating);
    }
    if block.placement == "detached" {
        rpc::<serde::de::IgnoredAny>(
            session,
            "session.move_block",
            &MoveBlock {
                anchor_block_id: &caller.block_id,
                block_id: &block.block_id,
            },
        )?;
    }
    rpc(
        session,
        "session.float_block",
        &FloatBlock {
            block_id: &block.block_id,
            bounds: [0.1, 0.1, 0.8, 0.8],
        },
    )
    .map(JobReply::Relayed)
}

fn forward(route: Option<&str>, caller: &Anchor, block: Block) -> Result<JobReply> {
    // Rex detects the terminal's port, opens a loopback listener and owns the
    // forward in this session. It remains open until this command is stopped.
    let mut command = routed_command(route);
    let error = command
        .args([
            "forward",
            "open",
            "-s",
            &caller.session_id,
            "--bind",
            "127.0.0.1",
            "--url-only",
            &block.block_id,
        ])
        .exec();
    eprintln!("rex_job_forward_exec_failed error={error}");
    Err(Fault::Unavailable)
}

fn call(action: &str, directory: &Path, python: Option<&Path>) -> Result<JobReply> {
    if !cfg!(target_os = "macos") {
        return Err(Fault::Unavailable);
    }
    let caller = current_anchor()?;
    if action == "anchor" {
        return Ok(JobReply::Anchor(caller));
    }
    let intent = intent(directory, &caller)?;
    match action {
        "launch" => launch(
            directory,
            &caller,
            &intent,
            python.ok_or(Fault::BindingInvalid)?,
        ),
        "lookup" => {
            let block = owned_block(None, &intent, None)?;
            Ok(JobReply::Located {
                block_id: block.block_id,
                session_id: caller.session_id,
            })
        }
        "float" | "minimize" | "tunnel" | "ports" => {
            let expected: BoundBlock = binding(directory, "rex-block.json")?;
            let block = owned_block(None, &intent, Some(&expected.block_id))?;
            match action {
                "tunnel" => forward(None, &caller, block),
                "ports" => rpc(
                    &caller.session_id,
                    "block.method",
                    &BlockMethod {
                        args: NoArgs {},
                        block_id: &block.block_id,
                        method: "ports",
                    },
                )
                .map(JobReply::Relayed),
                _ => display(action, &caller, block),
            }
        }
        _ => Err(Fault::ActionInvalid),
    }
}

fn remote(action: &str, directory: &Path, arguments: &[std::ffi::OsString]) -> Result<JobReply> {
    if !cfg!(target_os = "macos") {
        return Err(Fault::Unavailable);
    }
    let [route, session, block, tail @ ..] = arguments else {
        return Err(Fault::ActionInvalid);
    };
    let route = route
        .to_str()
        .filter(|value| !value.is_empty() && !value.chars().any(char::is_control))
        .ok_or(Fault::BindingInvalid)?;
    let session = session
        .to_str()
        .filter(|value| full_id(value, "session:"))
        .ok_or(Fault::BindingInvalid)?;
    let block = block.to_str().ok_or(Fault::BindingInvalid)?;
    let routed = anchor_on(Some(route), block, Some(session))?;
    if action == "remote-anchor" && tail.is_empty() {
        return Ok(JobReply::Routed(routed));
    }
    let [instance] = tail else {
        return Err(Fault::ActionInvalid);
    };
    if !matches!(action, "remote-tunnel" | "remote-target")
        || instance != routed.instance_id.as_str()
    {
        return Err(Fault::NotOwned);
    }
    let intent = intent(directory, &routed.anchor)?;
    let expected: BoundBlock = binding(directory, "rex-block.json")?;
    let block = owned_block(Some(route), &intent, Some(&expected.block_id))?;
    if action == "remote-target" {
        return Ok(JobReply::Target {
            block_id: block.block_id,
        });
    }
    forward(Some(route), &routed.anchor, block)
}

pub(crate) fn dispatch(arguments: &[std::ffi::OsString]) -> anyhow::Result<()> {
    let [action, directory, tail @ ..] = arguments else {
        anyhow::bail!("rex_job_arguments_invalid");
    };
    let action = action
        .to_str()
        .ok_or_else(|| anyhow::anyhow!("rex_job_action_invalid"))?;
    let directory = Path::new(directory);
    let result = if matches!(action, "remote-anchor" | "remote-tunnel" | "remote-target") {
        remote(action, directory, tail)
    } else {
        let python = match tail {
            [] => None,
            [path] => Some(Path::new(path)),
            _ => anyhow::bail!("rex_job_arguments_invalid"),
        };
        call(action, directory, python)
    };
    match result {
        Ok(response) => {
            println!("{}", serde_json::to_string(&response)?);
            Ok(())
        }
        Err(fault) => {
            let refusal = JobRefusal {
                error: JobError {
                    code: fault,
                    service: "rex",
                    stage: action,
                },
            };
            println!("{}", serde_json::to_string(&refusal)?);
            std::process::exit(2);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn block(id: &str, host: &str) -> Block {
        Block {
            block_id: id.to_owned(),
            label: "job".to_owned(),
            host_id: host.to_owned(),
            flavor: SHELL_FLAVOR.to_owned(),
            placement: "detached".to_owned(),
        }
    }

    #[test]
    fn detached_readback_requires_one_owned_id_on_the_expected_host() {
        let intent = Intent {
            anchor: Anchor {
                block_id: "block:parent".into(),
                session_id: "session:owner".into(),
                host_id: "host".into(),
            },
            label: "job".into(),
        };
        let select = |blocks| select_block(Blocks { blocks }, &intent, Some("block:job"));
        assert!(select(vec![block("block:job", "host")]).is_ok());
        for invalid in [
            vec![],
            vec![block("block:peer", "host")],
            vec![block("block:job", "peer")],
            vec![block("block:job", "host"), block("block:other", "host")],
        ] {
            assert!(matches!(select(invalid), Err(Fault::NotOwned)));
        }
    }

    const REPLIES: &str = include_str!("job_replies.json");

    fn anchor() -> Anchor {
        Anchor {
            block_id: "block:parent".into(),
            host_id: "host".into(),
            session_id: "session:owner".into(),
        }
    }

    fn raw(json: &str) -> anyhow::Result<Box<RawValue>> {
        Ok(RawValue::from_string(json.to_owned())?)
    }

    /// Every typed reply and request encodes byte-for-byte as the sorted-key
    /// objects the job emitted before it was typed.
    #[test]
    fn replies_and_requests_round_trip_the_fixture() -> anyhow::Result<()> {
        let encoded = [
            serde_json::to_string(&JobReply::Anchor(anchor()))?,
            serde_json::to_string(&JobReply::Routed(ServerAnchor {
                anchor: anchor(),
                instance_id: "instance:1".into(),
            }))?,
            serde_json::to_string(&JobReply::Located {
                block_id: "block:job".into(),
                session_id: "session:owner".into(),
            })?,
            serde_json::to_string(&JobReply::Target {
                block_id: "block:job".into(),
            })?,
            serde_json::to_string(&JobReply::Layer {
                layer_id: "layer:one".into(),
                revision: Some(raw("7")?),
                state: LayerState::Minimized,
            })?,
            serde_json::to_string(&JobReply::Layer {
                layer_id: "layer:one".into(),
                revision: None,
                state: LayerState::Normal,
            })?,
            serde_json::to_string(&JobReply::Relayed(raw(r#"{"ports":[8080]}"#)?))?,
            serde_json::to_string(&JobRefusal {
                error: JobError {
                    code: Fault::NotFloating,
                    service: "rex",
                    stage: "minimize",
                },
            })?,
            serde_json::to_string(&NewBlock {
                flavor: SHELL_FLAVOR,
                label: "synth-job-0",
                options: ShellOptions {
                    command: [
                        Path::new("/usr/bin/python3"),
                        Path::new("-m"),
                        Path::new("synth_code.research_job_worker"),
                        Path::new("/tmp/job"),
                        Path::new("--rex"),
                    ],
                    cwd: "/work",
                    exit: ExitPolicy {
                        on_completion: false,
                    },
                    shell: "none",
                },
            })?,
            serde_json::to_string(&SetLayerState {
                focus: false,
                layer_id: "layer:one",
                state: LayerState::Normal,
            })?,
            serde_json::to_string(&MoveBlock {
                anchor_block_id: "block:parent",
                block_id: "block:job",
            })?,
            serde_json::to_string(&FloatBlock {
                block_id: "block:job",
                bounds: [0.1, 0.1, 0.8, 0.8],
            })?,
            serde_json::to_string(&BlockMethod {
                args: NoArgs {},
                block_id: "block:job",
                method: "ports",
            })?,
        ];
        let fixture: Vec<&str> = REPLIES.lines().collect();
        assert_eq!(encoded.as_slice(), fixture.as_slice());
        // The untyped encoder built these objects by hand; it must agree too.
        let (python, directory) = (Path::new("/usr/bin/python3"), Path::new("/tmp/job"));
        let hand_built = [
            serde_json::json!({"host_id": "host", "session_id": "session:owner", "block_id": "block:parent"}),
            serde_json::json!({"anchor": {"host_id": "host", "session_id": "session:owner", "block_id": "block:parent"}, "instance_id": "instance:1"}),
            serde_json::json!({"block_id": "block:job", "session_id": "session:owner"}),
            serde_json::json!({"block_id": "block:job"}),
            serde_json::json!({"layer_id": "layer:one", "state": "minimized", "revision": 7}),
            serde_json::json!({"layer_id": "layer:one", "state": "normal", "revision": null}),
            serde_json::json!({"ports": [8080]}),
            serde_json::json!({"error": {"code": Fault::NotFloating, "service": "rex", "stage": "minimize"}}),
            serde_json::json!({
                "flavor": SHELL_FLAVOR,
                "label": "synth-job-0",
                "options": {
                    "shell": "none",
                    "command": [python, "-m", "synth_code.research_job_worker", directory, "--rex"],
                    "cwd": "/work",
                    "exit": {"on_completion": false},
                },
            }),
            serde_json::json!({"layer_id": "layer:one", "state": "normal", "focus": false}),
            serde_json::json!({"block_id": "block:job", "anchor_block_id": "block:parent"}),
            serde_json::json!({"block_id": "block:job", "bounds": [0.1, 0.1, 0.8, 0.8]}),
            serde_json::json!({"block_id": "block:job", "method": "ports", "args": {}}),
        ]
        .map(|value| value.to_string());
        assert_eq!(hand_built.as_slice(), fixture.as_slice());
        for line in fixture {
            let reparsed = serde_json::to_string(&serde_json::from_str::<Box<RawValue>>(line)?)?;
            assert_eq!(reparsed, line);
        }
        let revision: LayerRevision = serde_json::from_str(r#"{"revision":7,"extra":1}"#)?;
        assert_eq!(revision.revision.map(|raw| raw.get().to_owned()).as_deref(), Some("7"));
        let request: JobRequest = serde_json::from_str(r#"{"workspace":"/work","goal":"g"}"#)?;
        assert_eq!(request.workspace, "/work");
        Ok(())
    }

    #[test]
    fn floating_controls_refuse_ambiguous_or_shared_layers_before_rpc() {
        let layer = || Layer {
            layer_id: "layer:one".into(),
            kind: "floating".into(),
            blocks: vec![BoundBlock {
                block_id: "block:job".into(),
            }],
        };
        let view = View {
            windows: vec![Window {
                layers: vec![layer(), layer()],
            }],
        };
        assert!(matches!(
            select_layer(view, "block:job"),
            Err(Fault::NotOwned)
        ));
        let mut shared = layer();
        shared.blocks.push(BoundBlock {
            block_id: "block:peer".into(),
        });
        assert!(matches!(
            set_layer("session:owner", shared, LayerState::Minimized),
            Err(Fault::NotOwned)
        ));
    }
}
