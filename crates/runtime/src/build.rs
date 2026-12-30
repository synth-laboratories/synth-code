//! Link choices of the runtime. It must start on every Linux from glibc 2.34 on.
//!
//! The standard library asks for these two functions only if they are there, and works without them
//! (a child's pidfd). A linker on a system that has them writes GLIBC_2.39 into the program all the
//! same, and an older system's loader then refuses the whole program. Defined as absent, they leave
//! no version behind. `scripts/package.py` reads the versions that are left and names the wheel by them.

const ABSENT: [&str; 2] = ["pidfd_spawnp", "pidfd_getpid"];

fn main() {
    println!("cargo:rerun-if-changed=src/build.rs");
    let target = |name: &str| std::env::var(name).unwrap_or_default();
    if target("CARGO_CFG_TARGET_OS") == "linux" && target("CARGO_CFG_TARGET_ENV") == "gnu" {
        for function in ABSENT {
            println!("cargo:rustc-link-arg-bins=-Wl,--defsym={function}=0");
        }
    }
}
