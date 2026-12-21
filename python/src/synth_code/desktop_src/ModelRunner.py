"""Offline Whisper transcription. The speech process cannot produce a Manager reply."""

from __future__ import annotations

import hashlib
import json
import math
import os
import select
import sys
import zlib
from pathlib import Path

MAX_HEADER = 65536
MAX_TEXT = 4096
MAX_RATE = 192000
MAX_SECONDS = 55


class Rejected(Exception):
    """Input or output cannot be used. Never return the underlying data as an error."""


def offline(event, args):
    if event in {"socket.connect", "socket.getaddrinfo", "socket.gethostbyname", "socket.sendto"}:
        raise PermissionError("offline")


def verify(root: Path, files: dict) -> None:
    """A modified tokenizer can change interpretation just as easily as modified weights."""
    if root.is_symlink() or not root.is_dir():
        raise Rejected
    if {p.name for p in root.iterdir()} != set(files):
        raise Rejected
    for name, expected in files.items():
        path = root / name
        if path.is_symlink() or not path.is_file() or path.stat().st_size != expected["bytes"]:
            raise Rejected
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != expected["sha256"]:
                raise Rejected


def read_audio(stream, rate: int, frames: int):
    if type(rate) is not int or type(frames) is not int or not 8000 <= rate <= MAX_RATE:
        raise Rejected
    if not 0 < frames <= MAX_SECONDS * rate:
        raise Rejected
    raw = stream.read(frames * 4)
    if len(raw) != frames * 4:
        raise Rejected
    return raw


def samples(raw: bytes, rate: int):
    import numpy as np

    audio = np.frombuffer(raw, dtype="<f4")
    if not np.isfinite(audio).all() or np.abs(audio).max() > 4:
        raise Rejected
    if len(audio) < rate // 4 or np.abs(audio).max() < 0.002:
        return None
    if rate == 16000:
        return audio.copy()
    # Only accept microphone sample rates with a bounded polyphase filter.
    from scipy.signal import resample_poly

    divisor = math.gcd(rate, 16000)
    if rate // divisor > 1024:
        raise Rejected
    return resample_poly(audio, 16000 // divisor, rate // divisor).astype(np.float32, copy=False)


def prepare_speech(directory: Path):
    import mlx.core as mx
    import mlx_whisper
    from mlx_whisper.tokenizer import LANGUAGES
    from mlx_whisper.transcribe import ModelHolder

    path = str(directory)
    ModelHolder.get_model(path, mx.float16)

    def transcribe(request, stream):
        language = request["language"]
        if type(language) is not str or len(language) > 8:
            raise Rejected
        raw = read_audio(stream, request["rate"], request["frames"])
        audio = samples(raw, request["rate"])
        if audio is None:
            return ""
        result = mlx_whisper.transcribe(
            audio, path_or_hf_repo=path, verbose=None, condition_on_previous_text=False,
            language=language if language in LANGUAGES else None, temperature=0.0,
        )
        text = result["text"].strip()
        encoded = text.encode()
        if len(encoded) / max(1, len(zlib.compress(encoded))) > 2.4:
            return ""
        return text

    return transcribe


def serve_one(infer, stream, output) -> bool:
    # Read one header and exactly the declared amount of PCM. Discard the whole
    # connection on a malformed frame so bytes cannot become the next request.
    line = stream.readline(MAX_HEADER + 1)
    if not line:
        return False
    if len(line) > MAX_HEADER or not line.endswith(b"\n"):
        raise Rejected
    request = json.loads(line)
    if (type(request) is not dict or set(request) != {"id", "rate", "frames", "language"}
            or type(request["id"]) is not int or request["id"] <= 0):
        raise Rejected
    text = infer(request, stream)
    if type(text) is not str or "\0" in text or len(text.encode()) > MAX_TEXT:
        raise Rejected
    result = json.dumps({"id": request["id"], "text": text}, ensure_ascii=False).encode()
    output.write(result + b"\n")
    output.flush()
    return True


def main():
    if not sys.flags.isolated or len(sys.argv) != 2 or sys.argv[1] != "speech":
        return 2
    os.environ.update(HF_HUB_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1", TRANSFORMERS_OFFLINE="1")
    sys.addaudithook(offline)
    directory = Path.cwd() / "speech"
    manifest = json.loads(Path(__file__).with_name("Models.json").read_bytes())
    if set(manifest) != {"speech"}:
        raise Rejected
    verify(directory, manifest["speech"]["files"])
    infer = prepare_speech(directory)
    while select.select([sys.stdin.buffer], [], [], 180)[0]:
        if not serve_one(infer, sys.stdin.buffer, sys.stdout.buffer):
            break
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        # The UI owns error copy. Inputs, outputs and local paths stay out of logs.
        sys.exit(1)
