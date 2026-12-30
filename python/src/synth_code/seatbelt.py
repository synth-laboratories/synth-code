"""Seatbelt rules shared by every macOS profile that runs an agent's or a server's processes."""

from __future__ import annotations

from typing import Final

__all__ = ("CONFINED_PROGRAM", "HOMEBREW_LIBRARIES", "OWN_SIGNALS", "OWN_TERMINALS")

# A program that may read, run other programs and compute. What it may write, and which files it may
# not read, follow. It reaches no network, no Apple events and no system service but the ones libc
# and the toolchains need (never the keychain's SecurityServer).
CONFINED_PROGRAM: Final = """(version 1)
(deny default)
(allow process-fork process-exec)
(allow process-info* (target same-sandbox))
(allow sysctl-read)
(allow ipc-posix-shm-read* ipc-posix-shm-write-data ipc-posix-sem)
(allow mach-lookup (global-name "com.apple.system.opendirectoryd.libinfo")
  (global-name "com.apple.system.notification_center") (global-name "com.apple.system.logger")
  (global-name "com.apple.logd") (global-name "com.apple.diagnosticd"))
(allow file-read*)
(allow file-ioctl)
(deny file-read* file-write* (subpath "/System/Volumes/Data"))
"""

# For a profile that names what a Python may read. The modules of a Homebrew Python (`ssl`, `sqlite3`, `lzma`) load
# libraries that Homebrew keeps outside that Python: installed software, and the public certificates of its OpenSSL.
HOMEBREW_LIBRARIES: Final = """(allow file-read*
  (regex #"^(/opt/homebrew|/usr/local)/Cellar/[^/]+/[^/]+/lib/")
  (regex #"^(/opt/homebrew|/usr/local)/etc/openssl@3/(openssl[.]cnf$|cert[.]pem$|certs(/|$))")
  (regex #"^(/opt/homebrew|/usr/local)/etc/ca-certificates/"))
"""

# A process signals only what runs in its own sandbox: its children, never the user's programs.
OWN_SIGNALS: Final = """(deny signal)
(allow signal (target same-sandbox))
"""
# Terminals that other programs hold are closed. A process may open its controlling terminal and
# make its own pair; macOS marks a pair with the extension when this sandbox created it.
OWN_TERMINALS: Final = """(deny file-read* file-write* file-ioctl (regex #"^/dev/(tty|pty|cu)"))
(allow pseudo-tty)
(allow file-read* file-write* file-ioctl (literal "/dev/tty") (literal "/dev/ptmx"))
(allow file-read* file-write* file-ioctl
  (require-all (regex #"^/dev/ttys[0-9]+$") (extension "com.apple.sandbox.pty")))
"""
