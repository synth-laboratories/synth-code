//! The fixed settings of a Docker box, and the check that Docker made what was asked.
use engine_core::limits::{BOX_MEMORY_BYTES, BOX_PROCESSES_MAX, BOX_TEMPORARY_BYTES_MAX, BOX_WORK_BYTES_MAX};
use serde_json::{Value, json};

use super::{BoxFault, BoxImage, BoxRefusal, BoxStage};

/// The package's copy, in the box's own memory: Docker mounts no folder of the Mac.
pub(super) const WORK: &str = "/work";
const TEMPORARY: &str = "/tmp";
/// Keeps the box open. Another user than [`AGENT`], so that ending every process of the agent does not end the box.
const KEEPER: &str = "65533:65533";
/// Runs commands and file tools.
pub(super) const AGENT: &str = "65534:65534";
/// Ends when the runtime's side of its input closes, also when the runtime is killed. The box ends with it.
const KEEP_OPEN: &str = "exec cat >/dev/null";
const ENVIRONMENT: [(&str, &str); 2] = [("HOME", TEMPORARY), ("TMPDIR", TEMPORARY)];
/// Marks the boxes of one state folder; [`RUN_LABEL`] marks those of one runtime process.
pub(super) const OWNER_LABEL: &str = "dev.synth-code.box";
pub(super) const RUN_LABEL: &str = "dev.synth-code.box.run";

pub(super) struct Settings<'a> {
    pub(super) name: &'a str,
    pub(super) owner: &'a str,
    pub(super) run: &'a str,
    pub(super) image: &'a BoxImage,
    /// The variables that the image itself sets.
    pub(super) image_environment: &'a [String],
    pub(super) cpus: u64,
}

/// Whether TOP, Docker's own list of a box's processes as user, number and state, shows none of the agent's.
/// Docker makes it outside the box, so nothing in the box can change it.
pub(super) fn agent_is_gone(top: &str) -> bool {
    let mut rows = top.lines().skip(1).map(|row| row.split_whitespace().collect::<Vec<_>>()).peekable();
    let keeper = KEEPER.split(':').next().unwrap_or(KEEPER);
    rows.peek().is_some() && rows.all(|row| matches!(row[..], [user, _, state, ..] if user == keeper || state.starts_with('Z')))
}

fn writable(bytes: u64) -> String {
    let (user, group) = AGENT.split_once(':').unwrap_or((AGENT, AGENT));
    format!("rw,exec,nosuid,nodev,size={bytes},mode=0700,uid={user},gid={group}")
}

impl Settings<'_> {
    pub(super) fn arguments(&self) -> Vec<String> {
        let mut arguments: Vec<String> = [
            "create", "--interactive", "--rm", "--init", "--pull", "never", "--no-healthcheck",
            "--network", "none", "--ipc", "none", "--cgroupns", "private", "--log-driver", "none",
            "--user", KEEPER, "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--read-only",
            "--hostname", "box", "--workdir", "/", "--entrypoint", "/bin/sh",
        ]
        .map(str::to_owned)
        .to_vec();
        for (option, value) in [
            ("--name", self.name.to_owned()),
            ("--label", format!("{OWNER_LABEL}={}", self.owner)),
            ("--label", format!("{RUN_LABEL}={}", self.run)),
            ("--tmpfs", format!("{WORK}:{}", writable(BOX_WORK_BYTES_MAX))),
            ("--tmpfs", format!("{TEMPORARY}:{}", writable(BOX_TEMPORARY_BYTES_MAX))),
            ("--memory", BOX_MEMORY_BYTES.to_string()),
            ("--memory-swap", BOX_MEMORY_BYTES.to_string()),
            ("--pids-limit", BOX_PROCESSES_MAX.to_string()),
            ("--cpus", self.cpus.to_string()),
        ] {
            arguments.extend([option.to_owned(), value]);
        }
        for (name, value) in ENVIRONMENT {
            arguments.extend(["--env".to_owned(), format!("{name}={value}")]);
        }
        arguments.extend([self.image.as_str(), "-c", KEEP_OPEN].map(str::to_owned));
        arguments
    }

    /// Every setting that decides what a box reaches, and what it must be. `null` also stands for
    /// an empty text, list or map, which Docker writes in more than one way.
    pub(super) fn asked(&self) -> Vec<(&'static str, Value)> {
        let none = Value::Null;
        let mut asked = vec![
            ("/Image", json!(self.image.as_str())),
            ("/Mounts", none.clone()),
            ("/Config/User", json!(KEEPER)),
            ("/Config/Entrypoint", json!(["/bin/sh"])),
            ("/Config/Cmd", json!(["-c", KEEP_OPEN])),
            ("/HostConfig/NetworkMode", json!("none")),
            ("/HostConfig/IpcMode", json!("none")),
            ("/HostConfig/CgroupnsMode", json!("private")),
            ("/HostConfig/CapDrop", json!(["ALL"])),
            ("/HostConfig/SecurityOpt", json!(["no-new-privileges"])),
            ("/HostConfig/Privileged", json!(false)),
            ("/HostConfig/PublishAllPorts", json!(false)),
            ("/HostConfig/ReadonlyRootfs", json!(true)),
            ("/HostConfig/AutoRemove", json!(true)),
            ("/HostConfig/Memory", json!(BOX_MEMORY_BYTES)),
            ("/HostConfig/MemorySwap", json!(BOX_MEMORY_BYTES)),
            ("/HostConfig/PidsLimit", json!(BOX_PROCESSES_MAX)),
            ("/HostConfig/NanoCpus", json!(self.cpus * 1_000_000_000)),
            ("/HostConfig/Tmpfs", json!({WORK: writable(BOX_WORK_BYTES_MAX), TEMPORARY: writable(BOX_TEMPORARY_BYTES_MAX)})),
        ];
        asked.extend(
            [
                "/Config/Volumes", "/HostConfig/Binds", "/HostConfig/Mounts", "/HostConfig/VolumesFrom",
                "/HostConfig/CapAdd", "/HostConfig/GroupAdd", "/HostConfig/Devices", "/HostConfig/DeviceRequests",
                "/HostConfig/DeviceCgroupRules", "/HostConfig/PidMode", "/HostConfig/UTSMode", "/HostConfig/UsernsMode",
                "/HostConfig/Links", "/HostConfig/ExtraHosts", "/HostConfig/PortBindings", "/HostConfig/Sysctls",
            ]
            .map(|empty| (empty, none.clone())),
        );
        asked
    }

    /// Refuse a box whose settings, as Docker reports them, are not the ones that were asked.
    pub(super) fn check(&self, inspected: &Value) -> Result<(), BoxRefusal> {
        let differs = |what: &str| BoxRefusal::new(BoxFault::SettingsDiffer, BoxStage::Create, &format!("the box differs from what was asked in {what}, so it is not used"));
        for (at, asked) in self.asked() {
            let found = inspected.pointer(at).map_or(Value::Null, plain);
            if found != asked {
                return Err(differs(at.trim_start_matches('/')));
            }
        }
        let networks = inspected.pointer("/NetworkSettings/Networks").and_then(Value::as_object);
        if networks.is_none_or(|networks| networks.keys().any(|network| network != "none")) {
            return Err(differs("NetworkSettings/Networks"));
        }
        // Only the image's own variables and the two that point at the temporary folder.
        let ours = ENVIRONMENT.map(|(name, value)| format!("{name}={value}"));
        let of_image = self.image_environment.iter().filter(|set| !ENVIRONMENT.iter().any(|(name, _)| set.split('=').next() == Some(name)));
        let mut asked: Vec<&str> = of_image.chain(&ours).map(String::as_str).collect();
        let mut found: Vec<&str> = inspected.pointer("/Config/Env").and_then(Value::as_array).into_iter().flatten().map(|set| set.as_str().unwrap_or_default()).collect();
        asked.sort_unstable();
        found.sort_unstable();
        // The names only: a value can be a key.
        if asked != found { Err(differs("Config/Env")) } else { Ok(()) }
    }
}

fn plain(value: &Value) -> Value {
    let empty = match value {
        Value::String(text) => text.is_empty(),
        Value::Array(items) => items.is_empty(),
        Value::Object(fields) => fields.is_empty(),
        _ => false,
    };
    if empty { Value::Null } else { value.clone() }
}
