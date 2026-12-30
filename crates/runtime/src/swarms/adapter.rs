//! The one way to the program that knows swarms (`python/synth_code/swarm_adapter.py`): a request on its standard
//! input, one answer on its standard output, within [`super::LAUNCH_TIMEOUT`]. A refusal keeps its code and sentence.

use std::{
    ffi::OsStr,
    process::{Command, Stdio},
    time::Instant,
};

use anyhow::{Context, Result, anyhow};
use serde_json::Value;

use crate::{
    child_deadline::{Exit, Output, read_output, wait_exit},
    effect_delivery::file_authority::ApplyFailure,
    effect_refusal::{EffectRefusal, ResearchRefused},
};

const ANSWER_BYTES_MAX: usize = engine_core::limits::CORE_SWARM_ANSWER_BYTES_MAX;

/// Asks the program once. The tests hand in a stand-in.
pub(super) type Ask<'a> = &'a dyn Fn(&Value) -> Result<Value, ApplyFailure>;

pub(super) fn ask(request: &Value) -> Result<Value, ApplyFailure> {
    let python = std::env::var_os("SYNTH_CODE_PROVIDER_PYTHON")
        .context("swarm_launcher_python_missing")
        .map_err(ApplyFailure::Refused)?;
    ask_with(&python, request)
}

/// Refused before anything could start is `Refused`; no clear answer after the request was sent is `InDoubt`.
fn ask_with(python: &OsStr, request: &Value) -> Result<Value, ApplyFailure> {
    let encoded = serde_json::to_vec(request).context("swarm_request_encode").map_err(ApplyFailure::Refused)?;
    let mut child = Command::new(python)
        .args(["-I", "-m", "synth_code.swarm_adapter"])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .context("swarm_launcher_spawn_failed")
        .map_err(ApplyFailure::Refused)?;
    let answer = converse(&mut child, &encoded);
    if answer.is_err() {
        // It ended already, or it is ended here; either way it is waited for.
        let _ = child.kill();
        let _ = child.wait();
    }
    answer.map_err(ApplyFailure::InDoubt)
}

fn converse(child: &mut std::process::Child, encoded: &[u8]) -> Result<Value> {
    let deadline = Instant::now() + super::LAUNCH_TIMEOUT;
    let input = child.stdin.take().context("swarm_launch_stdin_missing")?;
    crate::child_deadline::write_input(input, encoded, deadline)
        .context("swarm_launch_stdin_write")?;
    let stdout = child.stdout.take().context("swarm_launch_stdout_missing")?;
    let bytes = match read_output(stdout, ANSWER_BYTES_MAX, deadline)? {
        Output::Complete(bytes) => bytes,
        Output::Oversize => return Err(anyhow!("swarm_launch_output_oversize")),
        Output::DeadlinePassed => return Err(anyhow!("swarm_launch_output_timeout")),
    };
    if !matches!(wait_exit(child, deadline)?, Exit::Exited) {
        return Err(anyhow!("swarm_launch_timeout"));
    }
    let status = child.wait()?;
    anyhow::ensure!(status.success(), "swarm_launch_failed: exit {:?}", status.code());
    serde_json::from_slice(&bytes).context("swarm_launch_output_invalid")
}

/// The part NAME of an answer, or its typed refusal.
pub(super) fn part(mut answer: Value, name: &str) -> Result<Value, ApplyFailure> {
    if let Some(refused) = answer.get("refused") {
        let detail = refused.to_string();
        let refusal = EffectRefusal::from_adapter(&detail);
        return Err(ApplyFailure::Refused(anyhow::Error::new(ResearchRefused { refusal, detail })));
    }
    match answer.get_mut(name).map(Value::take) {
        Some(found) if found.is_object() => Ok(found),
        _ => Err(ApplyFailure::InDoubt(anyhow!("swarm_launch_output_invalid: no {name}"))),
    }
}

#[cfg(test)]
mod tests {
    use std::os::unix::fs::PermissionsExt;

    use super::*;

    /// A stand-in program that takes the request and does BODY.
    fn answered(name: &str, body: &str) -> Result<Result<Value, ApplyFailure>> {
        let dir = std::env::temp_dir().join(format!("sc-swarm-adapter-{name}-{}", std::process::id()));
        std::fs::create_dir_all(&dir)?;
        let program = dir.join("python");
        std::fs::write(&program, format!("#!/bin/sh\nasked=$(cat)\n{body}\n"))?;
        std::fs::set_permissions(&program, std::fs::Permissions::from_mode(0o700))?;
        let answer = ask_with(program.as_os_str(), &serde_json::json!({"do": "card"}));
        std::fs::remove_dir_all(&dir)?;
        Ok(answer)
    }

    #[test]
    fn the_program_gets_the_request_and_no_clear_answer_is_a_doubt() -> Result<()> {
        let echoed = answered("echo", r#"printf '{"card":%s,"args":"%s"}' "$asked" "$*""#)?;
        assert!(matches!(echoed, Ok(answer)
            if answer == serde_json::json!({"card": {"do": "card"}, "args": "-I -m synth_code.swarm_adapter"})));
        for (name, body) in [("words", "echo no json"), ("exit", "echo '{}'; exit 3"), ("silent", "exit 0")] {
            assert!(matches!(answered(name, body)?, Err(ApplyFailure::InDoubt(_))), "{name}");
        }
        assert!(matches!(ask_with(OsStr::new("/nowhere/python"), &Value::Null), Err(ApplyFailure::Refused(_))));
        Ok(())
    }
}
