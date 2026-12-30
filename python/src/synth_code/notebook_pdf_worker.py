"""Read one PDF and emit a static copy under hard per-process resource limits."""

from __future__ import annotations

import hashlib
import io
import resource
import signal
import sys
from pathlib import Path

__all__ = ("main",)


def main() -> int:
    resource.setrlimit(resource.RLIMIT_CPU, (10, 10))
    memory = 1024 * 1024 * 1024
    if sys.platform == "darwin":
        # Darwin does not reliably enforce RLIMIT_AS. Its high-water RSS is in bytes.
        def check_memory(*_args: object) -> None:
            if resource.getrusage(resource.RUSAGE_SELF).ru_maxrss > memory:
                raise MemoryError("PDF worker footprint limit")

        previous = signal.signal(signal.SIGALRM, check_memory)
        try:
            signal.setitimer(signal.ITIMER_REAL, 0.05, 0.05)
            status = _copy()
            sys.stdout.buffer.flush()
            check_memory()
            return status
        finally:
            # A live interval timer can kill a completed worker during interpreter teardown.
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)
    resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
    return _copy()


def _copy() -> int:
    source, digest, version, byte_limit, page_limit = sys.argv[1:]
    maximum = int(byte_limit)
    if hashlib.sha256(Path(source).read_bytes()).hexdigest() != digest:
        return 1
    sys.path.insert(0, source)
    import pypdf

    if pypdf.__version__ != version or not Path(pypdf.__file__).is_relative_to(source):
        return 1
    content = sys.stdin.buffer.read(maximum + 1)
    if len(content) > maximum:
        return 1
    reader = pypdf.PdfReader(io.BytesIO(content), strict=True)
    if reader.is_encrypted or not 0 < len(reader.pages) <= int(page_limit):
        return 1
    writer = pypdf.PdfWriter()
    for page in reader.pages:
        writer.add_page(
            page,
            excluded_keys=(
                "/Annots", "/AA", "/Metadata", "/PieceInfo", "/PresSteps",
                "/Trans", "/AF", "/Dur", "/Thumb",
            ),
        )
    writer.metadata = None
    stream = io.BytesIO()
    writer.write(stream)
    if stream.tell() > maximum:
        return 1
    stream.seek(0)
    check = pypdf.PdfReader(stream, strict=True)
    if check.metadata or len(reader.pages) != len(check.pages):
        return 1
    sys.stdout.buffer.write(stream.getvalue())
    return 0


if __name__ == "__main__":
    sys.exit(main())
