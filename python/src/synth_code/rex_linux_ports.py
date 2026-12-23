"""Publish only listening IPv4 loopback sockets held by a live Rex job child."""

import os
import sys
import time
from itertools import islice
from pathlib import Path

from .limits import LIMITS

_TCP_BYTES_MAX = LIMITS.rex_linux_ports_tcp_bytes_max
_FDS_MAX = LIMITS.rex_linux_ports_fds_max


def _loopback_listeners(pid: int) -> list[int]:
    process = Path("/proc") / str(pid)
    inodes = set()
    try:
        with os.scandir(process / "fd") as descriptors:
            for index, descriptor in enumerate(islice(descriptors, _FDS_MAX + 1)):
                if index == _FDS_MAX:
                    return []  # A partial scan cannot establish a unique listener.
                try:
                    target = os.readlink(descriptor.path)
                except FileNotFoundError:
                    continue  # The child closed this descriptor during inspection.
                if target.startswith("socket:[") and target.endswith("]"):
                    inodes.add(target[8:-1])
        if not inodes:
            return []
        with (process / "net" / "tcp").open("rb") as table:
            data = table.read(_TCP_BYTES_MAX + 1)
    except (FileNotFoundError, PermissionError):
        return []  # Process exit or restricted procfs leaves no verifiable listener.
    if len(data) > _TCP_BYTES_MAX:
        return []
    ports = set()
    for row in data.splitlines()[1:]:
        columns = row.split()
        if len(columns) >= 10 and columns[3] == b"0A" and columns[9].decode() in inodes:
            address, port = columns[1].split(b":")
            if address == b"0100007F":
                ports.add(int(port, 16))
    return sorted(ports)


class ListenerReceipt:
    def __init__(self, job, child, *, rex: bool):
        self.job = job
        self.child = child
        self.enabled = rex and sys.platform == "linux"
        self.next_observation = 0

    def observe(self):
        now = time.monotonic()
        if not self.enabled or now < self.next_observation:
            return
        self.next_observation = now + 1
        ports = _loopback_listeners(self.child.pid) if self.child.poll() is None else []
        self.job.write(
            "rex-ports",
            {
                "job": self.job.identity,
                "worker_pid": os.getpid(),
                "listener_pid": self.child.pid,
                "observed_at_ns": time.time_ns(),
                "ports": ports,
            },
        )

    def close(self):
        if self.enabled:
            (self.job.directory / "rex-ports.json").unlink(missing_ok=True)
