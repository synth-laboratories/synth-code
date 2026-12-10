//! Strict argv parsing and interpreter script-operand detection for probe monitors (SYN-6465).
//!
//! Pure parsing: no shell invocation, no filesystem I/O, no subprocess execution.
use super::super::model::ProbeObservationError;
use super::{PROBE_ARGS_MAX, TRUSTED_BIN_DIRS};
use std::path::{Component, Path};

#[derive(Clone, Debug, PartialEq, Eq)]
pub(super) struct ScriptOperand {
    pub(super) arg_index: usize,
    pub(super) raw: String,
    pub(super) is_executable: bool,
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Quote {
    None,
    Single,
    Double,
}

pub(super) fn parse_command(raw: &str) -> Result<Vec<String>, ProbeObservationError> {
    let invalid = |cause: &str| ProbeObservationError::ProbeCommandInvalid {
        cause: cause.to_owned(),
    };
    if raw.trim().is_empty() {
        return Err(invalid("empty_command"));
    }
    if raw
        .bytes()
        .any(|b| b == 0 || b == b'\n' || b == b'\r' || (b < 0x20 && b != b'\t') || b == 0x7f)
    {
        return Err(invalid("control_char_in_command"));
    }
    let mut argv = Vec::new();
    let mut current = String::new();
    let mut started = false;
    let mut quote = Quote::None;
    let mut chars = raw.chars().peekable();
    while let Some(ch) = chars.next() {
        match quote {
            Quote::None => match ch {
                ' ' | '\t' if started => {
                    argv.push(std::mem::take(&mut current));
                    started = false;
                }
                ' ' | '\t' => {}
                '\'' => {
                    quote = Quote::Single;
                    started = true;
                }
                '"' => {
                    quote = Quote::Double;
                    started = true;
                }
                '\\' => {
                    let Some(escaped) = chars.next() else {
                        return Err(invalid("dangling_backslash"));
                    };
                    current.push(escaped);
                    started = true;
                }
                ';' | '|' | '&' | '<' | '>' | '`' => {
                    return Err(invalid("shell_metacharacter_refused"));
                }
                '$' if matches!(chars.peek(), Some('(' | '{')) => {
                    return Err(invalid("shell_expansion_refused"));
                }
                other => {
                    current.push(other);
                    started = true;
                }
            },
            Quote::Single if ch == '\'' => quote = Quote::None,
            Quote::Single => current.push(ch),
            Quote::Double => match ch {
                '"' => quote = Quote::None,
                '\\' => {
                    let Some(next) = chars.next() else {
                        return Err(invalid("dangling_backslash"));
                    };
                    if !matches!(next, '\\' | '"' | '$' | '`') {
                        current.push('\\');
                    }
                    current.push(next);
                }
                other => current.push(other),
            },
        }
    }
    if quote != Quote::None {
        return Err(invalid("unclosed_quote"));
    }
    if started {
        argv.push(current);
    }
    if argv.is_empty() || argv[0].is_empty() {
        return Err(invalid("empty_command"));
    }
    if argv.len() > PROBE_ARGS_MAX {
        return Err(invalid("too_many_arguments"));
    }
    for arg in &argv {
        if Path::new(arg)
            .components()
            .any(|c| matches!(c, Component::ParentDir))
        {
            return Err(ProbeObservationError::ProbePathEscape { path: arg.clone() });
        }
    }
    Ok(argv)
}

pub(super) fn is_trusted_system_path(prog: &str) -> bool {
    let path = Path::new(prog);
    if !path.is_absolute() {
        return false;
    }
    let Some(parent) = path.parent().and_then(Path::to_str) else {
        return false;
    };
    let Some(file) = path.file_name().and_then(|s| s.to_str()) else {
        return false;
    };
    !file.is_empty() && TRUSTED_BIN_DIRS.contains(&parent)
}

pub(super) fn locate_script_operand(
    argv: &[String],
) -> Result<Option<ScriptOperand>, ProbeObservationError> {
    let invalid = |cause: &str| ProbeObservationError::ProbeCommandInvalid {
        cause: cause.to_owned(),
    };
    let prog = &argv[0];
    if prog == "." || prog == ".." {
        return Err(invalid("invalid_executable"));
    }
    let leaf = if prog.contains('/') {
        if !is_trusted_system_path(prog) {
            return Ok(Some(ScriptOperand {
                arg_index: 0,
                raw: prog.clone(),
                is_executable: true,
            }));
        }
        Path::new(prog)
            .file_name()
            .and_then(|name| name.to_str())
            .ok_or_else(|| invalid("invalid_executable"))?
    } else {
        prog.as_str()
    };
    if leaf == "env" {
        return Err(invalid("env_wrapper_not_allowed"));
    }
    if matches!(leaf, "sh" | "bash" | "dash" | "zsh" | "ksh") {
        return scan_shell_script(argv);
    }
    if leaf == "python" || leaf == "python3" || leaf.starts_with("python3.") {
        return scan_python_script(argv);
    }
    if matches!(leaf, "ruby" | "perl" | "node") {
        return scan_eval_interpreter_script(argv);
    }
    if matches!(leaf, "awk" | "gawk" | "mawk" | "sed" | "jq") {
        return scan_file_flag_script(argv);
    }
    Ok(None)
}

fn operand(arg_index: usize, raw: &str) -> ScriptOperand {
    ScriptOperand {
        arg_index,
        raw: raw.to_owned(),
        is_executable: false,
    }
}

fn scan_shell_script(argv: &[String]) -> Result<Option<ScriptOperand>, ProbeObservationError> {
    let invalid = |cause: &str| ProbeObservationError::ProbeCommandInvalid {
        cause: cause.to_owned(),
    };
    let mut i = 1;
    while i < argv.len() {
        let arg = argv[i].as_str();
        if arg == "--" {
            return Ok(argv.get(i + 1).map(|raw| operand(i + 1, raw)));
        }
        if arg == "-c" {
            return if i + 1 < argv.len() {
                Ok(None)
            } else {
                Err(invalid("missing_inline_command"))
            };
        }
        if arg == "-s" {
            return Err(invalid("stdin_script_not_allowed"));
        }
        if arg == "-o" || arg == "+o" {
            i += 2;
            continue;
        }
        if (arg.starts_with('-') || arg.starts_with('+')) && arg.len() > 1 {
            if !arg.starts_with("--") && arg.contains('c') {
                return if i + 1 < argv.len() {
                    Ok(None)
                } else {
                    Err(invalid("missing_inline_command"))
                };
            }
            if !arg.starts_with("--") && arg.contains('s') {
                return Err(invalid("stdin_script_not_allowed"));
            }
            i += 1;
            continue;
        }
        return Ok(Some(operand(i, arg)));
    }
    Err(invalid("missing_shell_operand"))
}

fn scan_python_script(argv: &[String]) -> Result<Option<ScriptOperand>, ProbeObservationError> {
    let invalid = |cause: &str| ProbeObservationError::ProbeCommandInvalid {
        cause: cause.to_owned(),
    };
    let mut i = 1;
    while i < argv.len() {
        let arg = argv[i].as_str();
        if arg == "--" {
            return Ok(argv.get(i + 1).map(|raw| operand(i + 1, raw)));
        }
        if arg == "-c" || arg == "-m" {
            return if i + 1 < argv.len() {
                Ok(None)
            } else {
                Err(invalid("missing_python_operand"))
            };
        }
        if (arg.starts_with("-c") || arg.starts_with("-m")) && arg.len() > 2 {
            return Ok(None);
        }
        if matches!(arg, "-W" | "-X" | "--check-hash-based-pycs") {
            i += 2;
            continue;
        }
        if arg == "-" {
            return Err(invalid("stdin_script_not_allowed"));
        }
        if arg.starts_with('-') && arg.len() > 1 {
            i += 1;
            continue;
        }
        return Ok(Some(operand(i, arg)));
    }
    Err(invalid("missing_python_operand"))
}

fn scan_eval_interpreter_script(
    argv: &[String],
) -> Result<Option<ScriptOperand>, ProbeObservationError> {
    let invalid = |cause: &str| ProbeObservationError::ProbeCommandInvalid {
        cause: cause.to_owned(),
    };
    let mut i = 1;
    while i < argv.len() {
        let arg = argv[i].as_str();
        if arg == "--" {
            return Ok(argv.get(i + 1).map(|raw| operand(i + 1, raw)));
        }
        if matches!(arg, "-e" | "--eval" | "-p" | "--print") {
            return if i + 1 < argv.len() {
                Ok(None)
            } else {
                Err(invalid("missing_inline_command"))
            };
        }
        if matches!(arg, "-r" | "--require" | "-I" | "-M") {
            return Err(invalid("interpreter_preload_flag_refused"));
        }
        if arg == "-" {
            return Err(invalid("stdin_script_not_allowed"));
        }
        if arg.starts_with('-') && arg.len() > 1 {
            i += 1;
            continue;
        }
        return Ok(Some(operand(i, arg)));
    }
    Err(invalid("missing_interpreter_operand"))
}

fn scan_file_flag_script(argv: &[String]) -> Result<Option<ScriptOperand>, ProbeObservationError> {
    let invalid = |cause: &str| ProbeObservationError::ProbeCommandInvalid {
        cause: cause.to_owned(),
    };
    let mut found: Option<ScriptOperand> = None;
    let mut i = 1;
    while i < argv.len() {
        let arg = argv[i].as_str();
        if arg == "--" {
            break;
        }
        if matches!(arg, "-f" | "--file" | "--from-file") {
            if found.is_some() {
                return Err(invalid("multiple_script_files_refused"));
            }
            let Some(path) = argv.get(i + 1) else {
                return Err(invalid("missing_script_file_arg"));
            };
            found = Some(operand(i + 1, path));
            i += 2;
            continue;
        }
        if (arg.starts_with("-f") && arg.len() > 2)
            || arg.starts_with("--file=")
            || arg.starts_with("--from-file=")
        {
            return Err(invalid("use_separate_file_flag"));
        }
        i += 1;
    }
    Ok(found)
}
