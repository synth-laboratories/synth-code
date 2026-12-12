//! Resolve Apple's Python shim to the selected system toolchain's interpreter.

use super::super::model::ProbeObservationError;
use super::probe_sandbox::execute_bounded;
use super::{ProbeRunnerConfig, SAFE_PATH, is_executable_file};
use std::fs;
use std::os::unix::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

const PYTHON_PREFLIGHT_TIMEOUT: Duration = Duration::from_secs(2);
const SYSTEM_TOOL_OUTPUT_BYTES_MAX: usize = 1_024;
const COMMAND_LINE_TOOLS: &str = "/Library/Developer/CommandLineTools";
const PYTHON_FRAMEWORK: &str = "Python3.framework";
const PYTHON_FRAMEWORK_EXECUTABLE: &str =
    "Versions/Current/Resources/Python.app/Contents/MacOS/Python";

pub(super) fn resolve_python_shim(
    program: PathBuf,
    config: &ProbeRunnerConfig,
) -> Result<PathBuf, ProbeObservationError> {
    if program != Path::new("/usr/bin/python3") {
        return Ok(program);
    }
    config.run_within_pass(PYTHON_PREFLIGHT_TIMEOUT, |timeout| {
        resolve_toolchain_python(Instant::now() + timeout)
    })
}

fn resolve_toolchain_python(deadline: Instant) -> Result<PathBuf, ProbeObservationError> {
    // Read the system selection without inheriting DEVELOPER_DIR, PATH overrides, or DYLD settings.
    // Unlike xcrun, xcode-select does not load code from the selected developer directory.
    let mut selection = system_tool("/usr/bin/xcode-select");
    selection.arg("--print-path");
    let output = run_tool(&mut selection, deadline)?;
    let selected = std::str::from_utf8(&output)
        .map_err(|_| unavailable("python_developer_selection_invalid"))?;
    let selected = Path::new(selected.trim_end_matches('\n'));
    install_root(selected).ok_or_else(|| unavailable("python_developer_selection_untrusted"))?;
    // Stock Xcode also ships aliases such as Xcode.app -> Xcode_26.6.app. Recheck the
    // canonical path before looking up the runtime, so aliases cannot redirect to user paths.
    let developer = fs::canonicalize(selected)
        .map_err(|_| unavailable("python_developer_selection_unavailable"))?;
    install_root(&developer).ok_or_else(|| unavailable("python_developer_selection_untrusted"))?;
    let framework = developer.join("Library/Frameworks").join(PYTHON_FRAMEWORK);
    let executable = fs::canonicalize(framework.join(PYTHON_FRAMEWORK_EXECUTABLE))
        .map_err(|_| unavailable("python_toolchain_executable_missing"))?;

    if framework_for_executable(&executable) != Some(framework.as_path())
        || !is_executable_file(&executable)
    {
        return Err(unavailable("python_toolchain_executable_untrusted"));
    }
    // Official Xcode archives may be unpacked as the installer user. Verify the Apple
    // signature (including the framework's resource seal) instead of assuming root ownership.
    verify_apple_python(&framework, &executable, deadline)?;
    Ok(executable)
}

// This is called only for the resolved program, never for a path supplied as an argument.
pub(super) fn framework_for_executable(program: &Path) -> Option<&Path> {
    program.ancestors().find(|path| {
        path.file_name()
            .is_some_and(|name| name == PYTHON_FRAMEWORK)
    })
}

fn install_root(developer: &Path) -> Option<&Path> {
    if developer == Path::new(COMMAND_LINE_TOOLS) {
        return Some(developer);
    }
    let bundle = developer.parent()?.parent()?;
    if bundle.parent()? != Path::new("/Applications")
        || developer.strip_prefix(bundle).ok()? != Path::new("Contents/Developer")
    {
        return None;
    }
    let name = bundle.file_name()?.to_str()?;
    if name == "Xcode.app" {
        return Some(bundle);
    }
    let version = name.strip_prefix("Xcode_")?.strip_suffix(".app")?;
    if version
        .split('.')
        .all(|part| !part.is_empty() && part.bytes().all(|byte| byte.is_ascii_digit()))
    {
        return Some(bundle);
    }
    None
}

fn verify_apple_python(
    framework: &Path,
    executable: &Path,
    deadline: Instant,
) -> Result<(), ProbeObservationError> {
    let mut signature = system_tool("/usr/bin/codesign");
    signature
        .args([
            "--verify",
            "--strict",
            r#"-R=anchor apple and identifier "com.apple.python3""#,
        ])
        .arg(framework)
        .arg(executable);
    run_tool(&mut signature, deadline).map(|_| ())
}

fn system_tool(path: &str) -> Command {
    let mut command = Command::new(path);
    command
        .current_dir("/")
        .env_clear()
        .env("PATH", SAFE_PATH)
        .env("LC_ALL", "C")
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .process_group(0);
    command
}

fn run_tool(command: &mut Command, deadline: Instant) -> Result<Vec<u8>, ProbeObservationError> {
    let timeout = deadline.saturating_duration_since(Instant::now());
    if timeout.is_zero() {
        return Err(unavailable("python_toolchain_preflight_timeout"));
    }
    execute_bounded(command, timeout, SYSTEM_TOOL_OUTPUT_BYTES_MAX)
}

fn unavailable(cause: &str) -> ProbeObservationError {
    ProbeObservationError::ProbeSandboxUnavailable {
        platform: "macos",
        cause: cause.to_owned(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn selects_stock_python_toolchain_roots() {
        for app in ["Xcode.app", "Xcode_16.4.app", "Xcode_26.6.app"] {
            let bundle = Path::new("/Applications").join(app);
            let developer = bundle.join("Contents/Developer");
            assert_eq!(install_root(&developer), Some(bundle.as_path()));
            let framework = developer.join("Library/Frameworks/Python3.framework");
            let interpreter = framework.join(PYTHON_FRAMEWORK_EXECUTABLE);
            assert_eq!(
                framework_for_executable(&interpreter),
                Some(framework.as_path())
            );
        }
        let tools = Path::new(COMMAND_LINE_TOOLS);
        assert_eq!(install_root(tools), Some(tools));
        assert_eq!(framework_for_executable(Path::new("/usr/bin/cat")), None);
    }

    #[test]
    fn refuses_other_apple_signed_executable() {
        assert!(matches!(
            verify_apple_python(
                Path::new("/usr/bin/true"),
                Path::new("/usr/bin/true"),
                Instant::now() + PYTHON_PREFLIGHT_TIMEOUT,
            ),
            Err(ProbeObservationError::ProbeNonZeroExit { .. })
        ));
    }

    #[test]
    fn explicit_toolchain_paths_still_require_workspace_script_approval() {
        let path = "/Applications/Xcode_26.6.app/Contents/Developer/usr/bin/python3";
        let args = [path.to_owned(), "probe.py".to_owned()];
        assert!(matches!(
            super::super::probe_command::locate_script_operand(&args),
            Ok(Some(operand)) if operand.arg_index == 0 && operand.is_executable
        ));
    }

    #[test]
    fn selected_apple_python_is_the_real_framework_executable() {
        let config = ProbeRunnerConfig::new(PathBuf::from("/"));
        let program = resolve_python_shim(PathBuf::from("/usr/bin/python3"), &config);
        assert!(
            matches!(&program, Ok(path) if path != Path::new("/usr/bin/python3") && framework_for_executable(path).is_some()),
            "{program:?}"
        );
    }

    #[test]
    fn expired_pass_defers_before_looking_up_python() {
        let mut config = ProbeRunnerConfig::new(PathBuf::from("/"));
        config.pass_deadline = Some(Instant::now());
        assert!(matches!(
            resolve_python_shim(PathBuf::from("/usr/bin/python3"), &config),
            Err(ProbeObservationError::ProbePassBudgetExceeded { .. })
        ));
    }

    #[test]
    fn refuses_developer_paths_outside_stock_toolchain_roots() {
        for path in [
            "/opt/custom/Xcode_16.4.app/Contents/Developer",
            "/Applications/Xcode_16.4.app/Contents/Developer/../Developer",
            "/Applications/Xcode_16..4.app/Contents/Developer",
            "/Applications/Xcode_worktree.app/Contents/Developer",
            "/Applications/Other.app/Contents/Developer",
            "/Applications/Xcode_16.4.app/Contents/Extras",
        ] {
            assert_eq!(install_root(Path::new(path)), None, "{path}");
        }
    }
}
