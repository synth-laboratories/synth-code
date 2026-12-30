"""Isolated ephemeral child subprocess for approved Notebook model turns & loopback probes.

Keeps ``notebook_transport.offline()`` strictly intact inside the main worker
process while executing only explicitly approved provider turns or user-triggered
loopback probes in a clean ``python3 -I -B`` child with bounded JSONL I/O and
zero secrets on argv.
"""

from __future__ import annotations

import json
import os
import queue
import select
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from types import MappingProxyType
from typing import Any

from . import notebook_local_runtime as local_runtime
from . import notebook_model_providers as providers
from . import notebook_provider_registry as registry
from . import outgoing
from .edition import provider_environment
from .limits import LIMITS
from .notebook_outbound_gate import OutboundGateError
from .notebook_provider_registry import ProviderRegistryError

__all__ = ("probe_loopback_subprocess", "provider_keys", "stream_provider_subprocess", "test_custom_provider_subprocess")

_MAX_REQ_BYTES, _MAX_LINE_BYTES, _POLL_SECONDS = 512 * 1024, 512 * 1024, 0.05
_CHILD_BOOTSTRAP = (
    "import sys; sys.path.insert(0, sys.argv[1]); "
    "from synth_code.notebook_provider_worker import _child_main; "
    "raise SystemExit(_child_main())"
)
_REMOTE_ENV_KEYS = (
    "LANG", "TMPDIR", "XDG_CONFIG_HOME", "CODEX_HOME", "SYNTH_AUTH_FILE",
    "SYNTH_CODE_INFERENCE_GRANT_FILE", "SYNTH_CODE_INFERENCE_SESSION",
    "SYNTH_CODE_ORG", "SYNTH_CODE_OFFLINE", "SYNTH_NOTEBOOK_HOST_HOME",
    "SYNTH_NOTEBOOK_STATE",
    "SSL_CERT_FILE", "SSL_CERT_DIR",
    "HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy",
    "SYNTH_API_BASE_URL", "SYNTH_OAUTH_BASE_URL",
)


def _child_env(env: Mapping[str, str], *, remote: bool) -> dict[str, str]:
    out: dict[str, str] = {"PATH": "/usr/bin:/bin", "LANG": env.get("LANG", "en_US.UTF-8")}
    env = provider_environment(env)
    keys = _REMOTE_ENV_KEYS if remote else ("HOME", "TMPDIR")
    for key in keys:
        if (val := env.get(key)) is not None and "\x00" not in val and (remote or val.startswith("/")):
            out[key] = val
    if remote:
        host_home = env.get("SYNTH_NOTEBOOK_HOST_HOME")
        if host_home and host_home.startswith("/") and "\x00" not in host_home and Path(host_home).is_dir():
            out["HOME"] = host_home
        elif (home := env.get("HOME")) and home.startswith("/") and "\x00" not in home:
            out["HOME"] = home
    return out


def provider_keys(owner: Path | None, provider: str, env: Mapping[str, str]) -> dict[str, str]:
    """The variables that PROVIDER's own record names as its key. A worker sees no other provider's key."""
    if owner is None or provider in {kind.value for kind in providers.ProviderKind}:
        return {}
    env = provider_environment(env)
    sources = registry.get_provider(owner, provider).credential_sources
    return {source.env_var: env[source.env_var] for source in sources
            if source.kind is registry.SecretSourceKind.ENV and source.env_var in env}


def _kill_proc(proc: subprocess.Popen[bytes]) -> None:
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError:
            proc.kill()
        try:
            proc.wait(timeout=LIMITS.notebook_child_stop_seconds)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=LIMITS.notebook_child_stop_seconds)


def _spawn_child(payload: dict[str, Any], env: Mapping[str, str], *, remote: bool,
                 keys: Mapping[str, str] = MappingProxyType({})) -> subprocess.Popen[bytes]:
    encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
    if len(encoded) > _MAX_REQ_BYTES:
        raise providers.ModelProviderError(providers.ProviderErrorCode.INPUT_LIMIT, "request exceeds worker limit")
    root = Path(__file__).resolve().parents[1]
    if not root.is_dir():
        raise providers.ModelProviderError(providers.ProviderErrorCode.UNAVAILABLE, "python root unavailable")
    proc = subprocess.Popen(
        [sys.executable, "-I", "-B", "-c", _CHILD_BOOTSTRAP, str(root)],
        env={**_child_env(env, remote=remote), **keys}, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True,
    )
    assert proc.stdin is not None
    try:
        proc.stdin.write(encoded + b"\n")
        proc.stdin.flush()
        if not payload.get("takes_messages"):
            proc.stdin.close()
    except OSError as exc:
        _kill_proc(proc)
        raise providers.ModelProviderError(providers.ProviderErrorCode.PROVIDER_FAILED, "child stdin write failed") from exc
    return proc


def _iter_child_events(
    proc: subprocess.Popen[bytes], *, timeout_seconds: float, check: Callable[[], None] | None,
    cancel_event: threading.Event | None, is_loopback: bool, steer_queue: Any = None,
) -> Iterator[dict[str, Any]]:
    assert proc.stdout is not None
    fd, buf, deadline = proc.stdout.fileno(), bytearray(), time.monotonic() + float(timeout_seconds)
    try:
        while True:
            while (nl := buf.find(b"\n")) != -1:
                raw = bytes(buf[:nl])
                del buf[: nl + 1]
                if len(raw) > _MAX_LINE_BYTES:
                    raise providers.ModelProviderError(providers.ProviderErrorCode.PROVIDER_FAILED, "child frame too large")
                if check is not None:
                    check()
                try:
                    ev = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, ValueError) as exc:
                    raise providers.ModelProviderError(providers.ProviderErrorCode.PROVIDER_FAILED, "invalid child event") from exc
                if not isinstance(ev, dict) or not isinstance(ev.get("event"), str):
                    raise providers.ModelProviderError(providers.ProviderErrorCode.PROVIDER_FAILED, "malformed child event")
                yield ev
                if ev["event"] in ("done", "cancelled", "error", "probe_result"):
                    return
            if len(buf) > _MAX_LINE_BYTES:
                raise providers.ModelProviderError(providers.ProviderErrorCode.PROVIDER_FAILED, "child buffer exceeded")
            if check is not None:
                check()
            if cancel_event is not None and cancel_event.is_set():
                raise (local_runtime.LocalRuntimeError(local_runtime.LocalRuntimeErrorCode.CANCELLED, "cancelled") if is_loopback else providers.ModelProviderError(providers.ProviderErrorCode.CANCELLED, "cancelled"))
            if (message := local_runtime.next_steer(steer_queue)) is not None:
                _send_message(proc, message)
            if (rem := deadline - time.monotonic()) <= 0:
                raise (local_runtime.LocalRuntimeError(local_runtime.LocalRuntimeErrorCode.TIMEOUT, "timed out") if is_loopback else providers.ModelProviderError(providers.ProviderErrorCode.TIMEOUT, "provider timed out"))
            if not select.select([fd], [], [], min(_POLL_SECONDS, rem))[0]:
                continue
            if not (chunk := os.read(fd, 8192)):
                raise (local_runtime.LocalRuntimeError(local_runtime.LocalRuntimeErrorCode.UNAVAILABLE, "worker exited") if is_loopback else providers.ModelProviderError(providers.ProviderErrorCode.PROVIDER_FAILED, "worker exited"))
            buf.extend(chunk)
    finally:
        _kill_proc(proc)


def _send_message(proc: subprocess.Popen[bytes], message: str) -> None:
    assert proc.stdin is not None
    try:
        proc.stdin.write(json.dumps({"instruction": message}, ensure_ascii=False).encode("utf-8") + b"\n")
        proc.stdin.flush()
    except BrokenPipeError:
        # The answer ended first. The message was not taken up, so its turn says so when the run closes.
        return


def _read_messages(steers: queue.Queue[Any]) -> None:
    """Hand each later input line to the stream. The parent alone writes here."""
    for line in sys.stdin.buffer:
        steers.put(json.loads(line))


def _raise_child_error(ev: Mapping[str, Any], *, is_loopback: bool) -> None:
    code, detail = str(ev.get("code") or ""), str(ev.get("detail") or "")
    if ev.get("error_kind") == "local_runtime" or is_loopback:
        try:
            err_code = local_runtime.LocalRuntimeErrorCode(code)
        except ValueError:
            err_code = local_runtime.LocalRuntimeErrorCode.PROTOCOL_ERROR
        raise local_runtime.LocalRuntimeError(err_code, detail or err_code.value)
    raise providers.ModelProviderError(code or providers.ProviderErrorCode.PROVIDER_FAILED, detail)


def test_custom_provider_subprocess(
    owner: Path, provider_id: str, *, timeout_seconds: float = 15.0, env: Mapping[str, str] | None = None
) -> dict[str, Any]:
    """Execute a live `/models` test for a custom provider inside an ephemeral child process."""
    payload = {"op": "test_custom", "owner": str(owner), "provider": provider_id, "timeout_seconds": float(timeout_seconds)}
    active = provider_environment(os.environ if env is None else env)
    proc = _spawn_child(payload, active, remote=True, keys=provider_keys(owner, provider_id, active))
    for ev in _iter_child_events(proc, timeout_seconds=max(timeout_seconds + 2.0, 5.0), check=None, cancel_event=None, is_loopback=False):
        if ev["event"] == "error":
            _raise_child_error(ev, is_loopback=False)
        if ev["event"] == "probe_result" and isinstance(ev.get("result"), dict):
            return dict(ev["result"])
    return {"ok": False, "provider": provider_id, "status_code": 0, "discovered_models": [], "error": "worker_no_result"}


def probe_loopback_subprocess(
    config: local_runtime.LocalRuntimeConfig, *, timeout_seconds: float = 5.0, env: Mapping[str, str] | None = None
) -> local_runtime.LocalRuntimeProbe:
    """Execute a verified loopback-only ``/models`` probe inside an isolated child process."""
    validated = local_runtime.validate_runtime_config(config.kind, base_url=config.base_url, model_name=config.model_name)
    if validated.kind == local_runtime.LocalRuntimeKind.BUNDLED or validated.base_url is None:
        raise local_runtime.LocalRuntimeError(local_runtime.LocalRuntimeErrorCode.INVALID_CONFIG, "loopback runtime required")
    payload = {"op": "probe", "runtime": {"kind": validated.kind.value, "base_url": validated.base_url, "model_name": validated.model_name}, "timeout_seconds": float(timeout_seconds)}
    proc = _spawn_child(payload, os.environ if env is None else env, remote=False)
    for ev in _iter_child_events(proc, timeout_seconds=max(timeout_seconds + 2.0, 5.0), check=None, cancel_event=None, is_loopback=True):
        if ev["event"] == "error":
            _raise_child_error(ev, is_loopback=True)
        if ev["event"] == "probe_result" and isinstance(ev.get("probe"), dict):
            p = ev["probe"]
            return local_runtime.LocalRuntimeProbe(local_runtime.LocalRuntimeKind(p["kind"]), str(p["base_url"]), bool(p["available"]), tuple(p.get("models") or ()), p.get("selected_model"), error_code=p.get("error_code"))
    return local_runtime.LocalRuntimeProbe(validated.kind, validated.base_url, False, (), validated.model_name, error_code=local_runtime.LocalRuntimeErrorCode.UNAVAILABLE.value)


def stream_provider_subprocess(
    *, provider: str, model_id: str | None, messages: Sequence[Mapping[str, Any]], limit: int,
    timeout_seconds: float, check: Callable[[], None] | None, cancel_event: threading.Event | None,
    env: Mapping[str, str], offline: bool, runtime_config: local_runtime.LocalRuntimeConfig | None = None,
    tools: Sequence[Mapping[str, Any]] = (), conversation: str | None = None, step_index: int = 0,
    reasoning_effort: str | None = None, expected_codex_binding: str | None = None,
    steer_queue: Any = None, owner: Path | None = None, approval_id: str | None = None,
) -> Iterator[dict[str, Any]]:
    """Run one approved model step inside an ephemeral ``python3 -I -B`` child process.

    The child receives tool definitions but no project path, owner store or grant. The caller has checked that the
    project's rule lets this model get the words (``stream_provider_generate``).
    """
    raw_p = provider.strip().lower()
    is_loopback = raw_p == "local_loopback"
    if not is_loopback and providers.is_offline(env, offline=offline):
        raise providers.ModelProviderError(providers.ProviderErrorCode.REMOTE_OFFLINE_REFUSED, f"{raw_p} blocked while offline")
    if check is not None:
        check()
    if cancel_event is not None and cancel_event.is_set():
        raise (local_runtime.LocalRuntimeError(local_runtime.LocalRuntimeErrorCode.CANCELLED, "cancelled") if is_loopback else providers.ModelProviderError(providers.ProviderErrorCode.CANCELLED, "cancelled"))
    rt_dict: dict[str, Any] | None = None
    if is_loopback:
        src = runtime_config if runtime_config is not None else local_runtime.config_from_env(env)
        validated = local_runtime.validate_runtime_config(src.kind, base_url=src.base_url, model_name=model_id or src.model_name)
        rt_dict = {"kind": validated.kind.value, "base_url": validated.base_url, "model_name": validated.model_name}
    payload = {
        "reasoning_effort": reasoning_effort, "expected_codex_binding": expected_codex_binding,
        "op": "generate", "provider": raw_p, "model_id": model_id,
        "messages": [dict(m) for m in messages], "limit": int(limit),
        "timeout_seconds": float(timeout_seconds), "offline": bool(offline), "runtime": rt_dict,
        "tools": [dict(tool) for tool in tools], "conversation": conversation, "step_index": int(step_index),
        "takes_messages": steer_queue is not None, "this_mac_only": list(outgoing.kept_here().known),
        "owner": str(owner) if owner is not None else None, "approval_id": approval_id,
    }
    proc = _spawn_child(payload, env, remote=not is_loopback, keys=provider_keys(owner, provider, env))
    for ev in _iter_child_events(proc, timeout_seconds=float(timeout_seconds) + 5.0, check=check, cancel_event=cancel_event, is_loopback=is_loopback, steer_queue=steer_queue):
        if ev["event"] == "error":
            _raise_child_error(ev, is_loopback=is_loopback)
        yield ev


def _emit(out: Any, obj: Mapping[str, Any]) -> None:
    out.write(json.dumps(obj, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8") + b"\n")
    out.flush()


def _child_main() -> int:
    protocol_fd, devnull_fd = os.dup(1), os.open(os.devnull, os.O_WRONLY)
    try:
        os.dup2(devnull_fd, 1)
    finally:
        os.close(devnull_fd)
    with open(os.devnull, "w", encoding="utf-8") as null_out, os.fdopen(protocol_fd, "wb", buffering=0) as out:
        sys.stdout = null_out
        raw = sys.stdin.buffer.readline(_MAX_REQ_BYTES + 1)
        if not raw or len(raw) > _MAX_REQ_BYTES:
            _emit(out, {"event": "error", "error_kind": "provider", "code": "model_input_limit", "detail": "request size invalid"})
            return 1
        try:
            req = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            _emit(out, {"event": "error", "error_kind": "provider", "code": "model_input_limit", "detail": "invalid json"})
            return 1
        try:
            if req.get("op") == "test_custom":
                from . import notebook_provider_transport as custom_tr

                res = custom_tr.test_provider_connection(Path(req["owner"]), str(req["provider"]), timeout_seconds=float(req.get("timeout_seconds", 15.0)))
                _emit(out, {"event": "probe_result", "result": res})
                return 0
            if req.get("op") == "probe":
                rt = req["runtime"]
                cfg = local_runtime.LocalRuntimeConfig(local_runtime.LocalRuntimeKind(rt["kind"]), rt.get("base_url"), rt.get("model_name"))
                p = local_runtime.probe_local_runtime(cfg, timeout_seconds=float(req.get("timeout_seconds", 5.0)))
                _emit(out, {"event": "probe_result", "probe": {"kind": p.kind.value, "available": p.available, "base_url": p.base_url, "models": list(p.models), "selected_model": p.selected_model, "error_code": p.error_code}})
                return 0
            if req.get("op") == "generate":
                outgoing.keep_here(req["this_mac_only"])
                rt = req.get("runtime")
                cfg = local_runtime.LocalRuntimeConfig(local_runtime.LocalRuntimeKind(rt["kind"]), rt.get("base_url"), rt.get("model_name")) if isinstance(rt, dict) else None
                steers: queue.Queue[Any] | None = None
                if req.get("takes_messages"):
                    steers = queue.Queue()
                    threading.Thread(target=_read_messages, args=(steers,), daemon=True).start()
                child_owner = Path(req["owner"]) if isinstance(req.get("owner"), str) and req["owner"] else None
                for ev in providers.stream_admitted(req["messages"], provider=str(req["provider"]), model_id=req.get("model_id"), reasoning_effort=req.get("reasoning_effort"), expected_codex_binding=req.get("expected_codex_binding"), limit=int(req.get("limit", 256)), timeout_seconds=float(req.get("timeout_seconds", 150.0)), offline=bool(req.get("offline", False)), owner=child_owner, approval_id=req.get("approval_id"), runtime_config=cfg, tools=req.get("tools") or (), conversation=req.get("conversation"), step_index=int(req.get("step_index", 0)), steer_queue=steers):
                    _emit(out, ev)
                return 0
            _emit(out, {"event": "error", "error_kind": "provider", "code": "provider_inference_failed", "detail": "unknown op"})
            return 1
        except local_runtime.LocalRuntimeError as exc:
            _emit(out, {"event": "error", "error_kind": "local_runtime", "code": exc.code.value, "detail": exc.detail})
            return 1
        except (providers.ModelProviderError, ProviderRegistryError, OutboundGateError) as exc:
            _emit(out, {"event": "error", "error_kind": "provider", "code": exc.code, "detail": exc.detail})
            return 1
        except Exception as exc:  # noqa: BLE001 — bounded sanitized error frame across subprocess boundary
            _emit(out, {"event": "error", "error_kind": "provider", "code": "provider_inference_failed", "detail": type(exc).__name__})
            return 1
