"""Warm persistent streaming local model worker confined inside sandbox-exec (SUB-1144)."""

from __future__ import annotations

import atexit
import hashlib
import importlib.util
import json
import math
import os
import platform
import select
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

from . import notebook_local_runtime as local_runtime
from . import notebook_model_providers as model_providers
from .limits import LIMITS
from .seatbelt import HOMEBREW_LIBRARIES

__all__ = (
    "DEFAULT_IDLE_TTL_SECONDS", "ModelError", "describe", "describe_bundled", "generate",
    "shutdown_workers", "stream_generate", "worker_status",
)

DEFAULT_IDLE_TTL_SECONDS = LIMITS.notebook_model_default_idle_ttl_seconds
_MIN_IDLE_TTL_SECONDS = LIMITS.notebook_model_min_idle_ttl_seconds
_MAX_IDLE_TTL_SECONDS = LIMITS.notebook_model_max_idle_ttl_seconds
_MAX_REQUEST_BYTES = LIMITS.notebook_model_max_request_bytes
OUTPUT_TOKENS_MAX = LIMITS.notebook_model_output_tokens_max
_MAX_OUTPUT_BYTES = LIMITS.notebook_model_max_output_bytes
_MAX_EVENT_LINE_BYTES = LIMITS.notebook_model_max_event_line_bytes
_POLL_INTERVAL_SECONDS = LIMITS.notebook_model_poll_interval_seconds
_ALLOWED_DEVICES = frozenset({"cpu", "mps", "mlx", "auto"})
_SANDBOX = "/usr/bin/sandbox-exec"
_FILES = ("config.json", "tokenizer.json", "tokenizer_config.json", "model.safetensors")

_CPU_PROFILE = """
(version 1)
(deny default)
(allow process-exec
  (literal (param "executable"))
  (literal (param "framework_executable")))
(allow sysctl-read)
(allow file-read-metadata)
(allow file-read*
  (subpath "/System") (subpath "/usr/lib")
  (subpath (param "runtime")) (subpath (param "weights"))
  (subpath (param "scratch"))
  (literal "/") (literal "/dev/null") (literal "/dev/urandom") (literal "/dev/random"))
(allow file-write* (literal "/dev/null") (subpath (param "scratch")))
"""

# Metal profile extends _CPU_PROFILE; still denies default and grants zero network access.
_METAL_PROFILE = (
    _CPU_PROFILE
    + """
(allow file-read* (subpath "/Library/GPUBundles"))
(allow iokit-open
  (iokit-user-client-class "AGXDeviceUserClient")
  (iokit-user-client-class "IOAccelDevice2")
  (iokit-user-client-class "IOAccelContext2")
  (iokit-user-client-class "IOAccelSharedUserClient2")
  (iokit-user-client-class "IOAccelSubmitter2"))
(allow iokit-get-properties)
(allow mach-lookup (global-name "com.apple.MTLCompilerService"))
"""
)

# Persistent JSON-lines local inference worker. Runs with -I -S -B (no sitecustomize).
_WORKER = r"""
import json, os, resource, select, stat, sys, sysconfig, threading
from pathlib import Path
resource.setrlimit(resource.RLIMIT_CPU, (3600, 3600))
sys.path.append(sysconfig.get_path('purelib'))
_exe_parents = Path(sys.executable).resolve().parents
if len(_exe_parents) >= 2:
    _venv_root = _exe_parents[1]
    try:
        if stat.S_ISREG(os.lstat(_venv_root / 'pyvenv.cfg').st_mode):
            _venv_site = _venv_root / 'lib' / f'python{sys.version_info.major}.{sys.version_info.minor}' / 'site-packages'
            if stat.S_ISDIR(os.lstat(_venv_site).st_mode) and str(_venv_site) not in sys.path:
                sys.path.append(str(_venv_site))
    except OSError:
        pass

model_path = sys.argv[1]
device_mode = sys.argv[2]
idle_ttl = float(sys.argv[3])

def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + '\n')
    sys.stdout.flush()

backend = 'torch'
device_name = 'CPU'
fallback_reason = None
mlx_model = None
mlx_tokenizer = None
mlx_stream_generate = None
torch_mod = None
tokenizer = None
model = None
torch_device = None

if device_mode in ('mlx', 'auto'):
    try:
        import mlx_lm
        mlx_model, mlx_tokenizer = mlx_lm.load(model_path)
        mlx_stream_generate = mlx_lm.stream_generate
        backend = 'mlx'
        device_name = 'MLX'
    except Exception:
        if device_mode == 'mlx':
            fallback_reason = 'mlx_unavailable'
        backend = 'torch'

if backend == 'torch':
    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer, TextIteratorStreamer
    torch_mod = torch
    torch.set_num_threads(4)
    torch.set_num_interop_threads(1)
    mps_ok = bool(
        device_mode in ('mps', 'auto')
        and hasattr(torch.backends, 'mps')
        and torch.backends.mps.is_available()
    )
    if device_mode == 'mps' and not mps_ok:
        fallback_reason = 'mps_unavailable'
    tokenizer = AutoTokenizer.from_pretrained(
        model_path, local_files_only=True, trust_remote_code=False
    )
    model = AutoModelForCausalLM.from_pretrained(
        model_path, local_files_only=True, trust_remote_code=False,
        use_safetensors=True, dtype='auto'
    )
    if mps_ok:
        try:
            torch_device = torch.device('mps')
            model = model.to(torch_device)
            device_name = 'MPS'
        except Exception:
            torch_device = torch.device('cpu')
            model = model.to(torch_device)
            device_name = 'CPU'
            fallback_reason = 'mps_load_fallback'
    else:
        torch_device = torch.device('cpu')
        device_name = 'CPU'
    model.eval()

emit({'event': 'ready', 'device': device_name, 'backend': backend, 'fallback_reason': fallback_reason})

while True:
    readable, _, _ = select.select([sys.stdin], [], [], idle_ttl)
    if not readable:
        sys.exit(0)
    raw_line = sys.stdin.readline()
    if not raw_line:
        sys.exit(0)
    req = json.loads(raw_line)
    if req.get('event') == 'shutdown':
        sys.exit(0)
    req_id = req['request_id']
    messages = req['messages']
    limit = int(req['limit'])
    if backend == 'mlx':
        prompt = mlx_tokenizer.apply_chat_template(
            messages, add_generation_prompt=True, tokenize=False
        )
        input_tokens = len(mlx_tokenizer.encode(prompt))
        if input_tokens > 4096:
            emit({'event': 'error', 'request_id': req_id, 'code': 'model_input_limit'})
            continue
        pieces = []
        output_tokens = None
        for step in mlx_stream_generate(mlx_model, mlx_tokenizer, prompt=prompt, max_tokens=limit):
            chunk = getattr(step, 'text', str(step))
            output_tokens = getattr(step, 'generation_tokens', None)
            if chunk:
                pieces.append(chunk)
                emit({'event': 'delta', 'request_id': req_id, 'delta': chunk, 'output_tokens': output_tokens})
        emit({
            'event': 'done', 'request_id': req_id, 'answer': ''.join(pieces),
            'input_tokens': input_tokens, 'output_tokens': output_tokens,
            'device': device_name, 'backend': backend, 'fallback_reason': fallback_reason,
        })
        continue

    text = tokenizer.apply_chat_template(messages, add_generation_prompt=True, tokenize=False)
    inputs = tokenizer(text, return_tensors='pt')
    count = int(inputs['input_ids'].shape[1])
    if count > 4096:
        emit({'event': 'error', 'request_id': req_id, 'code': 'model_input_limit'})
        continue
    if torch_device.type != 'cpu':
        inputs = {k: v.to(torch_device) for k, v in inputs.items()}
    streamer = TextIteratorStreamer(tokenizer, skip_prompt=True, skip_special_tokens=True)
    holder = {}
    def _run_generate():
        try:
            with torch_mod.inference_mode():
                holder['output'] = model.generate(
                    **inputs, max_new_tokens=limit, do_sample=False, streamer=streamer
                )
        except Exception as exc:
            holder['error'] = repr(exc)
            try:
                streamer.end()
            except Exception:
                pass
    worker_thread = threading.Thread(target=_run_generate, daemon=True)
    worker_thread.start()
    for chunk in streamer:
        if chunk:
            emit({'event': 'delta', 'request_id': req_id, 'delta': chunk, 'output_tokens': None})
    worker_thread.join()
    if 'error' in holder or 'output' not in holder:
        emit({'event': 'error', 'request_id': req_id, 'code': 'local_model_failed'})
        sys.exit(1)
    output = holder['output']
    output_tokens = int(output.shape[1] - count)
    answer = tokenizer.decode(output[0][count:], skip_special_tokens=True)
    del inputs, output
    if device_name == 'MPS' and hasattr(torch_mod, 'mps'):
        torch_mod.mps.empty_cache()
    emit({
        'event': 'done', 'request_id': req_id, 'answer': answer,
        'input_tokens': count, 'output_tokens': output_tokens,
        'device': device_name, 'backend': backend, 'fallback_reason': fallback_reason,
    })
"""


class ModelError(ValueError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _device_mode() -> str:
    raw = os.environ.get("SYNTH_NOTEBOOK_MODEL_DEVICE", "cpu").strip().lower()
    if not raw:
        return "cpu"
    if raw not in _ALLOWED_DEVICES:
        raise ModelError("invalid_model_device")
    return raw


def _resolve_idle_ttl(override: float | None) -> float:
    raw: Any = override
    if raw is None:
        if not (env_raw := os.environ.get("SYNTH_NOTEBOOK_MODEL_IDLE_TTL", "").strip()):
            return DEFAULT_IDLE_TTL_SECONDS
        try:
            raw = float(env_raw)
        except ValueError as exc:
            raise ModelError("invalid_idle_ttl") from exc
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(ttl := float(raw)) or not _MIN_IDLE_TTL_SECONDS <= ttl <= _MAX_IDLE_TTL_SECONDS:
        raise ModelError("invalid_idle_ttl")
    return ttl


def _passive_device_label(mode: str) -> str:
    is_arm64 = sys.platform == "darwin" and platform.machine() == "arm64"
    if mode == "cpu" or not is_arm64:
        return "CPU"
    mlx_present = importlib.util.find_spec("mlx_lm") is not None
    if mode == "mlx":
        return "MLX" if mlx_present else "CPU"
    if mode == "mps":
        return "MPS"
    return "MLX" if mlx_present else "MPS"


def _locations() -> tuple[Path, Path]:
    raw = os.environ.get("SYNTH_NOTEBOOK_MODEL", "")
    if not raw.startswith("/") or sys.platform != "darwin" or not Path(_SANDBOX).is_file():
        raise ModelError("local_model_unavailable")
    path = Path(raw).resolve(strict=True)
    root = path.parent.parent if path.parent.name == "snapshots" else path
    if len(root.parts) < 4:
        raise ModelError("invalid_model_directory")
    return path, root


def _describe_bundled() -> dict[str, Any]:
    try:
        mode = _device_mode()
        path, root = _locations()
        pins = {}
        for name in _FILES:
            source = (path / name).resolve(strict=True)
            info = source.stat()
            if not source.is_relative_to(root) or not stat.S_ISREG(info.st_mode):
                raise ModelError("invalid_model_file")
            pins[name] = [str(source), info.st_ino, info.st_size, info.st_mtime_ns]
        digest = hashlib.sha256(json.dumps(pins).encode()).hexdigest()
        return {
            "available": True, "path": str(path), "name": root.name.removeprefix("models--"),
            "identity": digest, "device": _passive_device_label(mode), "network": False,
            "streaming": True, "runtime": "bundled", "supports_streaming": True,
            "supports_live_steering": False, "loopback_only": True,
        }
    except (OSError, ModelError, RuntimeError):
        return {"available": False, "network": False}


def describe_bundled() -> dict[str, Any]:
    """Inspect only the sandboxed weights, regardless of the selected provider."""
    return _describe_bundled()


def describe(
    *, probe_loopback: bool = False,
    runtime_config: local_runtime.LocalRuntimeConfig | None = None,
    owner: Path | None = None, provider: str | None = None,
    model_name: str | None = None, offline: bool = False,
) -> dict[str, Any]:
    """Passive readiness only by default. Never triggers ambient network traffic when unselected."""
    cfg = runtime_config if runtime_config is not None else local_runtime.config_from_env()
    if provider is None and "SYNTH_NOTEBOOK_PROVIDER" not in os.environ and cfg.kind != local_runtime.LocalRuntimeKind.BUNDLED:
        return local_runtime.resolve_active_runtime(cfg, bundled_describe=_describe_bundled, probe=probe_loopback)
    return model_providers.describe_active_provider(
        owner=owner, provider=provider, model_name=model_name, runtime_config=runtime_config,
        probe_loopback=probe_loopback, offline=offline, bundled_describe=_describe_bundled,
    )


def _sandbox_profile(device_mode: str) -> str:
    metal = device_mode in ("mps", "mlx", "auto") and platform.machine() == "arm64"
    return (_METAL_PROFILE if metal else _CPU_PROFILE) + HOMEBREW_LIBRARIES


def _worker_env(scratch: str) -> dict[str, str]:
    return {
        "HOME": scratch, "TMPDIR": scratch, "HF_HOME": scratch, "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1", "HF_HUB_DISABLE_TELEMETRY": "1", "TOKENIZERS_PARALLELISM": "false",
        "OMP_NUM_THREADS": "4", "MPLCONFIGDIR": scratch, "HF_HUB_DISABLE_PROGRESS_BARS": "1", "LANG": "en_US.UTF-8",
    }


def _framework_executable(runtime: Path, executable: Path) -> Path:
    candidate = runtime / "Resources" / "Python.app" / "Contents" / "MacOS" / "Python"
    try:
        resolved = candidate.resolve(strict=True)
        if stat.S_ISREG(os.lstat(resolved).st_mode) and resolved.is_relative_to(runtime):
            return resolved
    except OSError:
        pass
    return executable


def _build_worker_command(*, runtime: Path, exe: Path, root: Path, scratch: str, model_path: Path, device_mode: str, idle_ttl: float) -> list[str]:
    return [
        _SANDBOX, "-D", f"runtime={runtime}", "-D", f"executable={exe}",
        "-D", f"framework_executable={_framework_executable(runtime, exe)}",
        "-D", f"weights={root}", "-D", f"scratch={scratch}", "-p", _sandbox_profile(device_mode),
        str(exe), "-I", "-S", "-B", "-c", _WORKER, str(model_path), device_mode, f"{idle_ttl:.3f}",
    ]


class _WarmWorker:
    """Single confined warm worker process with bounded line reader and idle TTL."""

    def __init__(
        self, *, key: tuple[str, ...], identity: str, owner: Path,
        scratch: tempfile.TemporaryDirectory[str], proc: subprocess.Popen[bytes], idle_ttl: float,
    ) -> None:
        self.key, self.identity, self.owner = key, identity, owner
        self._scratch, self.proc, self.idle_ttl = scratch, proc, idle_ttl
        self.device, self.backend, self.fallback_reason = "CPU", "torch", None
        self.busy_lock, self.last_used = threading.Lock(), time.monotonic()
        self._rx_buf, self._timer, self._closed = bytearray(), None, False

    def is_alive(self) -> bool:
        return not self._closed and self.proc.poll() is None

    def cancel_idle_timer(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def arm_idle_timer(self, on_expire: Callable[[_WarmWorker], None]) -> None:
        self.cancel_idle_timer()
        if self._closed:
            return
        self.last_used = time.monotonic()
        timer = threading.Timer(self.idle_ttl, on_expire, args=(self,))
        timer.daemon = True
        timer.start()
        self._timer = timer

    def read_event(self, *, check: Callable[[], None], deadline: float) -> dict[str, Any]:
        assert self.proc.stdout is not None
        fd = self.proc.stdout.fileno()
        while True:
            newline = self._rx_buf.find(b"\n")
            if newline != -1:
                raw_line = bytes(self._rx_buf[:newline])
                del self._rx_buf[: newline + 1]
                if len(raw_line) > _MAX_EVENT_LINE_BYTES:
                    raise ModelError("invalid_model_output")
                check()
                try:
                    event = json.loads(raw_line)
                except ValueError as exc:
                    raise ModelError("invalid_model_output") from exc
                if not isinstance(event, dict) or not isinstance(event.get("event"), str):
                    raise ModelError("invalid_model_output")
                return event
            if len(self._rx_buf) > _MAX_EVENT_LINE_BYTES:
                raise ModelError("invalid_model_output")
            check()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ModelError("local_model_timeout")
            wait = min(_POLL_INTERVAL_SECONDS, remaining)
            readable, _, _ = select.select([fd], [], [], wait)
            if not readable:
                continue
            chunk = os.read(fd, 8192)
            if not chunk:
                rc = self.proc.poll()
                if rc == 42:
                    raise ModelError("model_input_limit")
                raise ModelError("local_model_failed")
            self._rx_buf.extend(chunk)

    def send_request(self, payload: bytes) -> None:
        assert self.proc.stdin is not None
        try:
            self.proc.stdin.write(payload + b"\n")
            self.proc.stdin.flush()
        except OSError as exc:
            raise ModelError("local_model_failed") from exc

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.cancel_idle_timer()
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        if self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except OSError:
                self.proc.kill()
            try:
                self.proc.wait(timeout=LIMITS.notebook_child_stop_seconds)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=LIMITS.notebook_child_stop_seconds)
        self._scratch.cleanup()


class _WarmWorkerPool:
    """Process-local registry of warm confined workers keyed by owner, identity, and device."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._workers: dict[tuple[str, ...], _WarmWorker] = {}

    def acquire(
        self, *, key: tuple[str, ...], identity: str, owner: Path, runtime: Path,
        exe: Path, root: Path, model_path: Path, device_mode: str, idle_ttl: float,
        check: Callable[[], None], deadline: float,
    ) -> tuple[_WarmWorker, bool]:
        stale_to_close: list[_WarmWorker] = []
        existing: _WarmWorker | None = None
        with self._lock:
            candidate = self._workers.get(key)
            if candidate is not None:
                if (
                    candidate.is_alive()
                    and candidate.idle_ttl == idle_ttl
                    and (time.monotonic() - candidate.last_used) < candidate.idle_ttl
                ):
                    existing = candidate
                else:
                    self._workers.pop(key, None)
                    stale_to_close.append(candidate)
        for dead in stale_to_close:
            dead.close()
        if existing is not None:
            existing.busy_lock.acquire()
            existing.cancel_idle_timer()
            if existing.is_alive():
                return existing, True
            existing.busy_lock.release()
            self.evict(existing)

        check()
        scratch = tempfile.TemporaryDirectory(prefix="inference-", dir=owner)
        scratch_resolved = str(Path(scratch.name).resolve())
        cmd = _build_worker_command(
            runtime=runtime, exe=exe, root=root, scratch=scratch_resolved,
            model_path=model_path, device_mode=device_mode, idle_ttl=idle_ttl,
        )
        try:
            proc = subprocess.Popen(
                cmd, env=_worker_env(scratch_resolved), cwd=scratch_resolved,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                start_new_session=True, close_fds=True,
            )
        except OSError as exc:
            scratch.cleanup()
            raise ModelError("local_model_failed") from exc

        worker = _WarmWorker(
            key=key, identity=identity, owner=owner, scratch=scratch, proc=proc, idle_ttl=idle_ttl
        )
        worker.busy_lock.acquire()
        try:
            ready = worker.read_event(check=check, deadline=deadline)
            if ready.get("event") != "ready":
                raise ModelError("local_model_failed")
            device = ready.get("device")
            if device not in ("CPU", "MPS", "MLX"):
                raise ModelError("invalid_model_output")
            worker.device = device
            worker.backend = str(ready.get("backend") or "torch")
            worker.fallback_reason = (
                str(ready["fallback_reason"]) if ready.get("fallback_reason") else None
            )
        except BaseException:
            worker.busy_lock.release()
            worker.close()
            raise

        replaced: _WarmWorker | None = None
        with self._lock:
            replaced = self._workers.get(key)
            self._workers[key] = worker
        if replaced is not None and replaced is not worker:
            replaced.close()
        return worker, False

    def release_healthy(self, worker: _WarmWorker) -> None:
        worker.arm_idle_timer(self._expire_if_idle)
        worker.busy_lock.release()

    def evict(self, worker: _WarmWorker) -> None:
        with self._lock:
            if self._workers.get(worker.key) is worker:
                del self._workers[worker.key]
        worker.close()

    def _expire_if_idle(self, worker: _WarmWorker) -> None:
        if not worker.busy_lock.acquire(blocking=False):
            return
        try:
            if (time.monotonic() - worker.last_used) >= worker.idle_ttl - 0.05:
                self.evict(worker)
        finally:
            worker.busy_lock.release()

    def shutdown(self, owner: Path | None = None) -> int:
        resolved_owner = owner.resolve() if owner is not None else None
        removed: list[_WarmWorker] = []
        with self._lock:
            for key in list(self._workers):
                worker = self._workers[key]
                if resolved_owner is None or worker.owner.resolve() == resolved_owner:
                    removed.append(self._workers.pop(key))
        for worker in removed:
            worker.close()
        return len(removed)

    def status(self) -> dict[str, Any]:
        with self._lock:
            alive = [w for w in self._workers.values() if w.is_alive()]
            return {
                "active_workers": len(alive),
                "workers": [
                    {"identity": w.identity, "device": w.device, "backend": w.backend, "idle_ttl": w.idle_ttl, "pid": w.proc.pid}
                    for w in alive
                ],
            }


_POOL = _WarmWorkerPool()
atexit.register(_POOL.shutdown)


def shutdown_workers(owner: Path | None = None) -> int:
    """Terminate and clean up warm sandboxed local model workers."""
    return _POOL.shutdown(owner=owner)


def worker_status() -> dict[str, Any]:
    """Passive telemetry of currently live warm workers (never spawns or loads weights)."""
    return _POOL.status()


def _stream_bundled(
    owner: Path, project_root: Path, messages: list[dict[str, Any]], *, identity: str,
    limit: int, check: Callable[[], None], idle_ttl_seconds: float | None,
    timeout_seconds: float, extra_receipt: dict[str, Any] | None = None,
) -> Iterator[dict[str, Any]]:
    device_mode = _device_mode()
    idle_ttl = _resolve_idle_ttl(idle_ttl_seconds)
    if (
        isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float))
        or not math.isfinite(timeout_seconds) or not 0.1 <= timeout_seconds <= 600.0
    ):
        raise ModelError("invalid_model_timeout")
    info = _describe_bundled()
    if not info["available"] or info["identity"] != identity:
        raise ModelError("local_model_unavailable")
    path, root = _locations()
    exe, runtime = Path(sys.executable).resolve(), Path(sys.base_prefix).resolve()
    owner_resolved, project_resolved = owner.resolve(), project_root.resolve()
    for scope in (root, runtime):
        if any(scope.is_relative_to(p) or p.is_relative_to(scope) for p in (owner_resolved, project_resolved)):
            raise ModelError("unsafe_model_location")
    request_id = uuid4().hex
    payload = json.dumps(
        {"request_id": request_id, "messages": messages, "limit": limit, "stream": True}, ensure_ascii=False
    ).encode("utf-8")
    if (
        isinstance(limit, bool) or type(limit) is not int or not 1 <= limit <= OUTPUT_TOKENS_MAX
        or len(payload) > _MAX_REQUEST_BYTES or not exe.is_relative_to(runtime)
    ):
        raise ModelError("model_input_limit")

    check()
    started = time.monotonic()
    deadline = started + float(timeout_seconds)
    key = (str(owner_resolved), identity, device_mode, str(path), str(exe))
    worker, warm_hit = _POOL.acquire(
        key=key, identity=identity, owner=owner_resolved, runtime=runtime, exe=exe,
        root=root, model_path=path, device_mode=device_mode, idle_ttl=idle_ttl,
        check=check, deadline=deadline,
    )
    keep_warm = False
    try:
        check()
        worker.send_request(payload)
        streamed_bytes = 0
        while True:
            event = worker.read_event(check=check, deadline=deadline)
            kind = event["event"]
            if event.get("request_id") != request_id:
                raise ModelError("invalid_model_output")
            if kind == "delta":
                delta = event.get("delta")
                if not isinstance(delta, str):
                    raise ModelError("invalid_model_output")
                streamed_bytes += len(delta.encode("utf-8"))
                if streamed_bytes > _MAX_OUTPUT_BYTES * 2:
                    raise ModelError("invalid_model_output")
                raw_out_tokens = event.get("output_tokens")
                if raw_out_tokens is None:
                    out_tokens: int | None = None
                elif type(raw_out_tokens) is int and raw_out_tokens >= 0:
                    out_tokens = raw_out_tokens
                else:
                    raise ModelError("invalid_model_output")
                yield {
                    "event": "delta", "request_id": request_id, "delta": delta,
                    "output_tokens": out_tokens,
                }
                continue
            if kind == "error":
                code = str(event.get("code") or "local_model_failed")
                if code == "model_input_limit":
                    keep_warm = True
                raise ModelError(code)
            if kind != "done":
                raise ModelError("invalid_model_output")
            answer, in_tok, out_tok = event.get("answer"), event.get("input_tokens"), event.get("output_tokens")
            if (
                not isinstance(answer, str) or not answer.strip()
                or len(answer.encode("utf-8")) > _MAX_OUTPUT_BYTES
                or type(in_tok) is not int or type(out_tok) is not int or in_tok < 0 or out_tok < 0
            ):
                raise ModelError("invalid_model_output")
            check()
            resolved_device = str(event.get("device") or worker.device)
            fallback_reason = event.get("fallback_reason") or worker.fallback_reason
            receipt: dict[str, Any] = {
                "answer": answer, "input_tokens": in_tok, "output_tokens": out_tok,
                "elapsed_seconds": round(time.monotonic() - started, 3), "limit_reached": out_tok >= limit,
                "model": info["name"], "identity": identity, "warm_hit": warm_hit, "device": resolved_device,
                "runtime": "bundled", "supports_streaming": True, "supports_live_steering": False,
                "loopback_only": True,
            }
            if fallback_reason:
                receipt["fallback_reason"] = str(fallback_reason)
            if extra_receipt:
                receipt.update(extra_receipt)
            keep_warm = True
            yield {"event": "done", **receipt}
            return
    finally:
        if keep_warm and worker.is_alive():
            _POOL.release_healthy(worker)
        else:
            try:
                _POOL.evict(worker)
            finally:
                worker.busy_lock.release()


def _resolve_remote_provider(
    owner: Path, *, provider: str | None, model_name: str | None,
    runtime_config: local_runtime.LocalRuntimeConfig | None, offline: bool,
) -> tuple[str | None, str | None]:
    non_local = ("local_loopback", "bundled", "")
    if provider is not None:
        raw = provider.strip().lower()
        return (raw, model_name) if raw not in non_local else (None, model_name)
    if runtime_config is not None or "SYNTH_NOTEBOOK_MODEL_RUNTIME" in os.environ or "SYNTH_NOTEBOOK_MODEL_URL" in os.environ:
        return None, model_name
    if (env_p := (os.environ.get("SYNTH_NOTEBOOK_PROVIDER") or "").strip().lower()):
        return (env_p, model_name) if env_p not in non_local else (None, model_name)
    if "SYNTH_NOTEBOOK_MODEL" in os.environ:
        return None, model_name
    cat = model_providers.describe_catalog(owner=owner, model_name=model_name, offline=offline)
    sel = str(cat["selected_provider"])
    return (sel, model_name or str(cat["selected_model"])) if sel not in non_local else (None, model_name)


def stream_generate(
    owner: Path, project_root: Path, messages: list[dict[str, Any]], *, identity: str,
    limit: int = 256, check: Callable[[], None], idle_ttl_seconds: float | None = None,
    timeout_seconds: float = 150.0, runtime_config: local_runtime.LocalRuntimeConfig | None = None,
    cancel_event: threading.Event | None = None, steer_queue: Any = None,
    fallback_to_bundled: bool = True, provider: str | None = None, model_name: str | None = None,
    offline: bool = False, approval_id: str | None = None, codex_executor: Callable[..., Any] | None = None,
    shoal_executor: Callable[..., Any] | None = None, expected_codex_binding: str | None = None,
    reasoning_effort: str | None = None,
) -> Iterator[dict[str, Any]]:
    """Run inference on Codex/GPT, Inkling (Shoal/Synth), loopback runtime, or explicit weights."""
    remote_provider, eff_model = _resolve_remote_provider(
        owner, provider=provider, model_name=model_name, runtime_config=runtime_config, offline=offline
    )
    if remote_provider is not None:
        yield from model_providers.stream_provider_generate(
            messages, project=project_root, provider=remote_provider, model_id=eff_model, limit=limit, check=check,
            cancel_event=cancel_event, timeout_seconds=timeout_seconds, offline=offline, owner=owner,
            reasoning_effort=reasoning_effort, approval_id=approval_id, expected_codex_binding=expected_codex_binding, codex_executor=codex_executor, shoal_executor=shoal_executor,
        )
        return
    cfg = runtime_config if runtime_config is not None else local_runtime.config_from_env()
    if cfg.kind == local_runtime.LocalRuntimeKind.BUNDLED:
        yield from _stream_bundled(owner, project_root, messages, identity=identity, limit=limit, check=check, idle_ttl_seconds=idle_ttl_seconds, timeout_seconds=timeout_seconds)
        return
    emitted = False
    try:
        stream_iter = model_providers.stream_provider_generate(
            messages, project=project_root, provider="local_loopback", model_id=model_name, limit=limit, check=check,
            cancel_event=cancel_event, steer_queue=steer_queue, timeout_seconds=timeout_seconds, offline=offline,
            owner=owner, runtime_config=cfg,
        )
        for ev in stream_iter:
            emitted = True
            yield ev
    except local_runtime.LocalRuntimeError as exc:
        retryable = exc.code in (local_runtime.LocalRuntimeErrorCode.UNAVAILABLE, local_runtime.LocalRuntimeErrorCode.TIMEOUT)
        if not emitted and fallback_to_bundled and retryable and (bundled := _describe_bundled()).get("available"):
            yield from _stream_bundled(owner, project_root, messages, identity=bundled["identity"], limit=limit, check=check, idle_ttl_seconds=idle_ttl_seconds, timeout_seconds=timeout_seconds, extra_receipt={"requested_runtime": cfg.kind.value, "fallback_used": True, "fallback_reason": exc.code.value})
            return
        raise


def generate(
    owner: Path, project_root: Path, messages: list[dict[str, Any]], *, identity: str,
    limit: int = 256, check: Callable[[], None], on_delta: Callable[[dict[str, Any]], None] | None = None,
    on_steered: Callable[[dict[str, Any]], None] | None = None, provider: str | None = None,
    model_name: str | None = None, offline: bool = False, **kwargs: Any,
) -> dict[str, Any]:
    """Run notebook model inference and return the terminal done or cancelled receipt."""
    final: dict[str, Any] | None = None
    for event in stream_generate(
        owner, project_root, messages, identity=identity, limit=limit, check=check,
        provider=provider, model_name=model_name, offline=offline, **kwargs,
    ):
        kind = event["event"]
        if kind == "delta" and on_delta is not None:
            on_delta(event)
        elif kind == "steered" and on_steered is not None:
            on_steered(event)
        elif kind in ("done", "cancelled"):
            final = {k: v for k, v in event.items() if k != "event"}
    if final is None:
        raise ModelError("local_model_failed")
    return final
