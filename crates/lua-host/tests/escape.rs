//! What a script reaches if it escapes Lua itself: nothing. The test build adds `synth_host.probe`, which
//! makes the system calls Lua has no function for.

use std::io::{Error, ErrorKind, Read, Write};
use std::path::{Path, PathBuf};
use std::process::{Command, ExitStatus, Stdio};
use std::sync::OnceLock;

type Outcome = Result<(), Box<dyn std::error::Error>>;

const MEMORY: &str = "67108864";
const MILLISECONDS: &str = "2000";
const OUTPUT: &str = "4096";

fn probe() -> Result<&'static Path, Error> {
    static BUILT: OnceLock<Option<PathBuf>> = OnceLock::new();
    let built = BUILT.get_or_init(|| {
        let root = Path::new(env!("CARGO_MANIFEST_DIR"));
        let output = Path::new(env!("CARGO_TARGET_TMPDIR")).join("lua-host-probe");
        let mut sources: Vec<PathBuf> =
            std::fs::read_dir(root.join("lua")).ok()?.filter_map(|entry| Some(entry.ok()?.path())).collect();
        sources.retain(|path| path.extension().is_some_and(|kind| kind == "c"));
        let done = Command::new("cc")
            .args(["-std=gnu11", "-O2", "-Wall", "-Wextra", "-Werror", "-DSYNTH_LUA_PROBE", "-DSYNTH_LUA_STANDALONE"])
            .arg("-I").arg(root.join("lua")).arg(root.join("src/host.c")).args(sources)
            .arg("-o").arg(&output).arg("-lm").status().ok()?;
        done.success().then_some(output)
    });
    built.as_deref().ok_or_else(|| Error::new(ErrorKind::NotFound, "cc did not build the probe"))
}

fn run(name: &str, library: &str, limits: [&str; 3]) -> Result<(ExitStatus, String), Error> {
    let path = Path::new(env!("CARGO_TARGET_TMPDIR")).join(format!("{name}.lua"));
    std::fs::write(&path, library)?;
    let mut child = Command::new(probe()?).args(limits).arg(&path)
        .stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::null()).spawn()?;
    // A host that refuses its arguments exits without reading.
    match child.stdin.take().ok_or(ErrorKind::BrokenPipe)?.write_all(b"request") {
        Err(error) if error.kind() != ErrorKind::BrokenPipe => return Err(error),
        _ => (),
    }
    let mut answer = String::new();
    child.stdout.take().ok_or(ErrorKind::BrokenPipe)?.read_to_string(&mut answer)?;
    Ok((child.wait()?, answer))
}

#[test]
fn it_answers_over_its_pipes() -> Outcome {
    let (status, answer) =
        run("answer", "synth_host.write(synth_host.read() .. ' ' .. _VERSION)", [MEMORY, MILLISECONDS, OUTPUT])?;
    assert_eq!((status.code(), answer.as_str()), (Some(0), "request Lua 5.5"));
    Ok(())
}

#[test]
fn lua_has_no_function_that_reaches_outside() -> Outcome {
    let library = "synth_host.write(type(io) .. type(os) .. type(package) .. type(require) .. type(dofile) \
                   .. type(loadfile) .. type(print) .. type(coroutine))";
    let (status, answer) = run("globals", library, [MEMORY, MILLISECONDS, OUTPUT])?;
    assert_eq!((status.code(), answer), (Some(0), "nil".repeat(8)));
    Ok(())
}

#[test]
fn the_kernel_refuses_files_sockets_and_processes() -> Outcome {
    let made = Path::new(env!("CARGO_TARGET_TMPDIR")).join("made-by-a-script");
    let library = format!(
        "for _, name in ipairs({{'open', 'create', 'socket', 'fork', 'exec', 'kill'}}) do \
           synth_host.write(name .. '=' .. (synth_host.probe(name, '{}') == 0 and 'reached' or 'refused') .. ' ') end",
        made.display()
    );
    let (status, answer) = run("probe", &library, [MEMORY, MILLISECONDS, OUTPUT])?;
    assert_eq!(status.code(), Some(0));
    assert_eq!(answer, "open=refused create=refused socket=refused fork=refused exec=refused kill=refused ");
    assert!(!made.exists());
    Ok(())
}

#[test]
fn each_limit_ends_the_process_with_its_own_code_and_a_script_cannot_catch_it() -> Outcome {
    let caught = |body: &str| format!("pcall(function() {body} end) synth_host.write('survived')");
    let hoard = caught("local held = {} for i = 1, 1e9 do held[i] = ('x'):rep(1000) .. i end");
    let one = caught("local text = ('x'):rep(1e9)");
    let spin = caught("while true do end");
    let backtrack = caught("string.find(('a'):rep(40), ('a*'):rep(30) .. 'b')");
    let shout = caught("while true do synth_host.write('0123456789') end");
    for (name, library, limits, code) in [
        ("hoard", hoard, [MEMORY, "20000", OUTPUT], 67),
        ("one", one, [MEMORY, "20000", OUTPUT], 67),
        ("spin", spin, [MEMORY, "200", OUTPUT], 68),
        ("backtrack", backtrack, [MEMORY, "200", OUTPUT], 68),
        ("shout", shout, [MEMORY, "20000", OUTPUT], 69),
    ] {
        let (status, answer) = run(name, &library, limits)?;
        assert_eq!(status.code(), Some(code), "{name}");
        assert!(!answer.contains("survived"), "{name}");
    }
    Ok(())
}

#[test]
fn a_limit_that_is_missing_or_wrong_runs_nothing() -> Outcome {
    for limits in [["0", MILLISECONDS, OUTPUT], [MEMORY, "2s", OUTPUT], [MEMORY, MILLISECONDS, "-1"]] {
        let (status, answer) = run("usage", "synth_host.write('ran')", limits)?;
        assert_eq!((status.code(), answer.as_str()), (Some(64), ""));
    }
    Ok(())
}
