"""Start the reviewed module after installing platform restrictions, without site hooks."""

import ctypes
import errno
import runpy
import socket
import sys
from pathlib import Path


def _linux_filter(spawn, network):
    # Resolve the system library before adding pack-controlled modules to the search path.
    seccomp = ctypes.CDLL("libseccomp.so.2")
    seccomp.seccomp_init.argtypes = [ctypes.c_uint32]
    seccomp.seccomp_init.restype = ctypes.c_void_p
    seccomp.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    seccomp.seccomp_rule_add.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_int,
        ctypes.c_uint,
    ]
    seccomp.seccomp_load.argtypes = [ctypes.c_void_p]
    seccomp.seccomp_release.argtypes = [ctypes.c_void_p]
    context = seccomp.seccomp_init(0x7FFF0000)  # SCMP_ACT_ALLOW
    if not context:
        return 125
    denied = [
        "unshare",
        "setns",
        "mount",
        "umount2",
        "ptrace",
        "bpf",
        "io_uring_setup",
        "process_vm_readv",
        "process_vm_writev",
        "open_by_handle_at",
    ]
    if spawn == "0":
        denied.extend(["clone", "clone3", "fork", "vfork", "execve", "execveat"])
    if network == "0":
        denied.extend(["socket", "socketpair", "socketcall"])
    try:
        for name in denied:
            number = seccomp.seccomp_syscall_resolve_name(name.encode("ascii"))
            if number >= 0 and seccomp.seccomp_rule_add(
                context, 0x50000 | errno.EPERM, number, 0
            ):
                return 125
        if seccomp.seccomp_load(context):
            return 125
    finally:
        seccomp.seccomp_release(context)
    return 0


def main():
    module, environment, spawn, network = sys.argv[1:]
    if sys.platform == "linux":
        if _linux_filter(spawn, network):
            return 125
    elif sys.platform == "darwin" and network == "0":
        # Seatbelt denies network traffic. Also refuse creation through Python
        # before pack imports, even where the kernel permits an unused socket.
        # Unix sockets stay usable; Seatbelt confines them to the pack's own state directory.
        def restrict_socket(event, args):
            if event == "socket.__new__" and args[1] != socket.AF_UNIX:
                raise PermissionError(errno.EPERM, "socket capability denied")

        sys.addaudithook(restrict_socket)
    sys.prefix = sys.exec_prefix = environment
    # Do not evaluate executable .pth files or sitecustomize.
    sys.path.append(
        str(
            Path(environment)
            / "lib"
            / f"python{sys.version_info.major}.{sys.version_info.minor}"
            / "site-packages"
        )
    )
    sys.argv = [module]
    runpy.run_module(module, run_name="__main__", alter_sys=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
