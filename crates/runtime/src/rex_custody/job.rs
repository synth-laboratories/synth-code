//! Native custody for a research job's Rex terminal (SYN-6289).

use super::{Reply, full_id, read_reply, rex};
use serde::{Deserialize, Serialize, de::DeserializeOwned};
use serde_json::{Value, json};
use std::fs::File;
use std::io::Read;
use std::os::unix::fs::PermissionsExt;
use std::os::unix::process::CommandExt;
use std::path::Path;
use std::process::Command;

const SHELL_FLAVOR: &str = "com.superlogical.terminal.shell";

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
struct Anchor {
    host_id: String,
    session_id: String,
    block_id: String,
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

#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
enum Fault {
    RexJobActionInvalid,
    RexJobBindingInvalid,
    RexJobNotOwned,
    RexJobNotFloating,
    RexJobUnavailable,
    RexJobInDoubt,
    RexJobTargetUnverified,
}

type Result<T> = std::result::Result<T, Fault>;

fn routed_command(route: Option<&str>) -> Command {
    let mut command = rex();
    if let Some(route) = route {
        command.args(["-S", route]);
    }
    command
}

fn rpc<T: DeserializeOwned>(session: &str, method: &str, body: Value) -> Result<T> {
    routed_rpc(None, session, method, body)
}

fn routed_rpc<T: DeserializeOwned>(
    route: Option<&str>,
    session: &str,
    method: &str,
    body: Value,
) -> Result<T> {
    let mut command = routed_command(route);
    command.args(["api", "call", "-s", session, method, &body.to_string()]);
    match read_reply(&mut command) {
        Reply::Received(bytes) => serde_json::from_slice(&bytes).map_err(|_| Fault::RexJobInDoubt),
        Reply::LocalSpawnFailed => Err(Fault::RexJobUnavailable),
        Reply::Uncertain => Err(Fault::RexJobInDoubt),
    }
}

fn current_anchor() -> Result<Anchor> {
    let block = std::env::var("REX_BLOCK").map_err(|_| Fault::RexJobUnavailable)?;
    Ok(anchor_on(None, &block, None)?.anchor)
}

fn anchor_on(
    route: Option<&str>,
    block: &str,
    explicit_session: Option<&str>,
) -> Result<ServerAnchor> {
    if !full_id(block, "block:") {
        return Err(Fault::RexJobBindingInvalid);
    }
    let mut command = routed_command(route);
    // Rex only resolves the caller's pane through REX_BLOCK on the local route.
    if route.is_none() {
        command.env("REX_BLOCK", block);
    }
    command.args(["whoami", "--json"]);
    let Reply::Received(bytes) = read_reply(&mut command) else {
        return Err(Fault::RexJobUnavailable);
    };
    #[derive(Deserialize)]
    struct Identity {
        host_id: String,
        instance_id: String,
        session_id: Option<String>,
        block_id: Option<String>,
    }
    let identity: Identity =
        serde_json::from_slice(&bytes).map_err(|_| Fault::RexJobUnavailable)?;
    let session_id = if let Some(session) = explicit_session {
        session.to_owned()
    } else {
        if identity.block_id.as_deref() != Some(block) {
            return Err(Fault::RexJobNotOwned);
        }
        identity.session_id.ok_or(Fault::RexJobNotOwned)?
    };
    if !full_id(&session_id, "session:") {
        return Err(Fault::RexJobNotOwned);
    }
    let session: Blocks = routed_rpc(route, &session_id, "session.list_blocks", json!({}))
        .map_err(|error| {
            if error == Fault::RexJobInDoubt {
                Fault::RexJobTargetUnverified
            } else {
                error
            }
        })?;
    if !session.blocks.iter().any(|entry| {
        entry.block_id == block && entry.host_id == identity.host_id && entry.placement == "placed"
    }) {
        return Err(Fault::RexJobNotOwned);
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
    let file = File::open(directory.join(name)).map_err(|_| Fault::RexJobBindingInvalid)?;
    serde_json::from_reader(file.take(32 * 1024 + 1)).map_err(|_| Fault::RexJobBindingInvalid)
}

fn intent(directory: &Path, caller: &Anchor) -> Result<Intent> {
    let metadata = directory
        .metadata()
        .map_err(|_| Fault::RexJobBindingInvalid)?;
    if !metadata.is_dir() || metadata.permissions().mode() & 0o077 != 0 {
        return Err(Fault::RexJobBindingInvalid);
    }
    let intent: Intent = binding(directory, "rex-intent.json")?;
    if !intent
        .label
        .strip_prefix("synth-job-")
        .is_some_and(|nonce| {
            nonce.len() == 32 && nonce.bytes().all(|byte| byte.is_ascii_hexdigit())
        })
    {
        return Err(Fault::RexJobBindingInvalid);
    }
    if intent.anchor.session_id != caller.session_id || intent.anchor.host_id != caller.host_id {
        return Err(Fault::RexJobNotOwned);
    }
    Ok(intent)
}

fn owned_block(route: Option<&str>, intent: &Intent, expected: Option<&str>) -> Result<Block> {
    let blocks: Blocks = routed_rpc(
        route,
        &intent.anchor.session_id,
        "session.list_blocks",
        json!({}),
    )?;
    select_block(blocks, intent, expected)
}

fn select_block(blocks: Blocks, intent: &Intent, expected: Option<&str>) -> Result<Block> {
    let mut matching = blocks
        .blocks
        .into_iter()
        .filter(|block| block.label == intent.label);
    let block = matching.next().ok_or(Fault::RexJobNotOwned)?;
    if matching.next().is_some()
        || !full_id(&block.block_id, "block:")
        || block.host_id != intent.anchor.host_id
        || block.flavor != SHELL_FLAVOR
        || expected.is_some_and(|expected| expected != block.block_id)
    {
        return Err(Fault::RexJobNotOwned);
    }
    Ok(block)
}

fn launch(directory: &Path, caller: &Anchor, intent: &Intent, python: &Path) -> Result<Value> {
    if caller != &intent.anchor || !python.is_absolute() {
        return Err(Fault::RexJobNotOwned);
    }
    let request: Value = binding(directory, "request.json")?;
    let workspace = request["workspace"]
        .as_str()
        .ok_or(Fault::RexJobBindingInvalid)?;
    if !Path::new(workspace).is_absolute() {
        return Err(Fault::RexJobBindingInvalid);
    }
    let created: BoundBlock = rpc(
        &caller.session_id,
        "session.new_block",
        json!({
            "flavor": SHELL_FLAVOR,
            "label": intent.label,
            "options": {
                "shell": "none",
                "command": [python, "-m", "synth_code.research_job_worker", directory, "--rex"],
                "cwd": workspace,
                "exit": {"on_completion": false},
            },
        }),
    )?;
    let block = owned_block(None, intent, Some(&created.block_id))?;
    if block.placement != "detached" {
        return Err(Fault::RexJobInDoubt);
    }
    Ok(json!({"block_id": block.block_id, "session_id": caller.session_id}))
}

fn layer(session: &str, block: &str) -> Result<Option<Layer>> {
    let view: View = rpc(session, "session.view", json!({}))?;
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
        return Err(Fault::RexJobNotOwned);
    }
    Ok(selected)
}

fn set_layer(session: &str, layer: Layer, state: &str) -> Result<Value> {
    if layer.blocks.len() != 1 || !full_id(&layer.layer_id, "layer:") {
        return Err(Fault::RexJobNotOwned);
    }
    let result: Value = rpc(
        session,
        "session.set_layer_state",
        json!({"layer_id": layer.layer_id, "state": state, "focus": false}),
    )?;
    Ok(json!({"layer_id": layer.layer_id, "state": state, "revision": result["revision"]}))
}

fn display(action: &str, caller: &Anchor, block: Block) -> Result<Value> {
    let session = &caller.session_id;
    let layer = layer(session, &block.block_id)?;
    if let Some(layer) = layer.filter(|layer| layer.kind == "floating") {
        let state = if action == "minimize" {
            "minimized"
        } else {
            "normal"
        };
        return set_layer(session, layer, state);
    }
    if action == "minimize" {
        return Err(Fault::RexJobNotFloating);
    }
    if block.placement == "detached" {
        rpc::<Value>(
            session,
            "session.move_block",
            json!({"block_id": block.block_id, "anchor_block_id": caller.block_id}),
        )?;
    }
    rpc(
        session,
        "session.float_block",
        json!({"block_id": block.block_id, "bounds": [0.1, 0.1, 0.8, 0.8]}),
    )
}

fn forward(route: Option<&str>, caller: &Anchor, block: Block) -> Result<Value> {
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
    Err(Fault::RexJobUnavailable)
}

fn call(action: &str, directory: &Path, python: Option<&Path>) -> Result<Value> {
    if !cfg!(target_os = "macos") {
        return Err(Fault::RexJobUnavailable);
    }
    let caller = current_anchor()?;
    if action == "anchor" {
        return serde_json::to_value(caller).map_err(|_| Fault::RexJobBindingInvalid);
    }
    let intent = intent(directory, &caller)?;
    match action {
        "launch" => launch(
            directory,
            &caller,
            &intent,
            python.ok_or(Fault::RexJobBindingInvalid)?,
        ),
        "lookup" => {
            let block = owned_block(None, &intent, None)?;
            Ok(json!({"block_id": block.block_id, "session_id": caller.session_id}))
        }
        "float" | "minimize" | "tunnel" | "ports" => {
            let expected: BoundBlock = binding(directory, "rex-block.json")?;
            let block = owned_block(None, &intent, Some(&expected.block_id))?;
            match action {
                "tunnel" => forward(None, &caller, block),
                "ports" => rpc(
                    &caller.session_id,
                    "block.method",
                    json!({"block_id": block.block_id, "method": "ports", "args": {}}),
                ),
                _ => display(action, &caller, block),
            }
        }
        _ => Err(Fault::RexJobActionInvalid),
    }
}

fn remote(action: &str, directory: &Path, arguments: &[std::ffi::OsString]) -> Result<Value> {
    if !cfg!(target_os = "macos") {
        return Err(Fault::RexJobUnavailable);
    }
    let [route, session, block, tail @ ..] = arguments else {
        return Err(Fault::RexJobActionInvalid);
    };
    let route = route
        .to_str()
        .filter(|value| !value.is_empty() && !value.chars().any(char::is_control))
        .ok_or(Fault::RexJobBindingInvalid)?;
    let session = session
        .to_str()
        .filter(|value| full_id(value, "session:"))
        .ok_or(Fault::RexJobBindingInvalid)?;
    let block = block.to_str().ok_or(Fault::RexJobBindingInvalid)?;
    let routed = anchor_on(Some(route), block, Some(session))?;
    if action == "remote-anchor" && tail.is_empty() {
        return serde_json::to_value(routed).map_err(|_| Fault::RexJobBindingInvalid);
    }
    let [instance] = tail else {
        return Err(Fault::RexJobActionInvalid);
    };
    if !matches!(action, "remote-tunnel" | "remote-target")
        || instance != routed.instance_id.as_str()
    {
        return Err(Fault::RexJobNotOwned);
    }
    let intent = intent(directory, &routed.anchor)?;
    let expected: BoundBlock = binding(directory, "rex-block.json")?;
    let block = owned_block(Some(route), &intent, Some(&expected.block_id))?;
    if action == "remote-target" {
        return Ok(json!({"block_id": block.block_id}));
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
            println!("{response}");
            Ok(())
        }
        Err(fault) => {
            println!(
                "{}",
                json!({"error": {"code": fault, "service": "rex", "stage": action}})
            );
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
            assert!(matches!(select(invalid), Err(Fault::RexJobNotOwned)));
        }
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
            Err(Fault::RexJobNotOwned)
        ));
        let mut shared = layer();
        shared.blocks.push(BoundBlock {
            block_id: "block:peer".into(),
        });
        assert!(matches!(
            set_layer("session:owner", shared, "minimized"),
            Err(Fault::RexJobNotOwned)
        ));
    }
}
