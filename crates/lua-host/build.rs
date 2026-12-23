//! Compile the host and the Lua sources it needs. `lua/SOURCE.json` names every file and its digest.

const LUA: [&str; 27] = [
    "lapi", "lauxlib", "lbaselib", "lcode", "lctype", "ldblib", "ldebug", "ldo", "ldump", "lfunc", "lgc", "llex",
    "lmathlib", "lmem", "lobject", "lopcodes", "lparser", "lstate", "lstring", "lstrlib", "ltable", "ltablib", "ltm",
    "lundump", "lutf8lib", "lvm", "lzio",
];

fn main() {
    let mut build = cc::Build::new();
    build.std("gnu11").include("lua").file("src/host.c").files(LUA.map(|name| format!("lua/{name}.c")));
    // The kernel's part of the sandbox is chosen by the target, so a wrong target fails to compile.
    build.warnings(true).compile("synth_lua_host");
    println!("cargo:rerun-if-changed=src/host.c");
    println!("cargo:rerun-if-changed=lua");
}
