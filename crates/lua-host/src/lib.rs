//! The process that runs panel scripts: `src/host.c` over the pinned Lua source in `lua/`.
//!
//! The runtime ships it as `synth-code-runtime lua-host`, so a wheel carries one executable and one digest.

use std::ffi::{CString, OsString, c_char, c_int};
use std::os::unix::ffi::OsStringExt;

unsafe extern "C" {
    fn synth_lua_host(argc: c_int, argv: *const *const c_char) -> !;
}

/// The runtime's first argument that selects this process.
pub const COMMAND: &str = "lua-host";

/// `EXIT_USAGE` in `src/host.c`.
const USAGE: i32 = 64;

/// Run one library file over stdin and exit. Call it before the process starts a second thread.
pub fn run(arguments: impl Iterator<Item = OsString>) -> ! {
    let Ok(owned) = arguments.map(|argument| CString::new(argument.into_vec())).collect::<Result<Vec<_>, _>>() else {
        std::process::exit(USAGE)
    };
    let pointers: Vec<*const c_char> = owned.iter().map(|argument| argument.as_ptr()).collect();
    let Ok(count) = c_int::try_from(pointers.len()) else { std::process::exit(USAGE) };
    // SAFETY: `count` pointers to NUL-terminated strings, which `owned` keeps alive: the call never returns.
    unsafe { synth_lua_host(count, pointers.as_ptr()) }
}
