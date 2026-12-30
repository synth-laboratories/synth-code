"""Persistent companion-side thread preferences and saved session summaries."""
from __future__ import annotations

import hashlib
import hmac
import logging
import math
import os
import stat
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final
from uuid import uuid4

from ..synth_home import synth_home
from . import storage

log = logging.getLogger(__name__)

PREFS_FILENAME = "thread-prefs.json"
PREFS_VERSION = 1
_MAX_PREFS_BYTES = 1024 * 1024
_MAX_SNAPSHOT_BYTES = 4 * 1024 * 1024
_MAX_THREADS = 500
_MAX_WORKSPACES = 200
_PREF_FIELDS = ("model", "provider", "effort")
_PROVIDER_ALIASES = {
    "synth": "inkling-2-mini",
    "codex": "chatgpt-subscription",
    "morph": "morph-subscription",
    "reflection": "reflection-subscription",
    "local": "on-device",
}
_DEFAULT_PROVIDER = "inkling-2-mini"
_NON_FATAL_ERRORS = (RuntimeError, ValueError, TypeError, OSError, KeyError, LookupError)
_AUTO: Final[object] = object()


def _default_base_dir() -> Path:
    return synth_home() / "sessions"


def _resolve_base_dir(base_dir: Path | None) -> Path:
    return Path(base_dir) if base_dir is not None else _default_base_dir()


def _normalize_workspace(workspace: Path | str) -> str:
    return str(Path(workspace))


def _workspace_key(workspace: Path | str) -> str:
    return hashlib.sha256(_normalize_workspace(workspace).encode("utf-8")).hexdigest()[:32]


def prefs_key(workspace: Path | str, run: str) -> str:
    """Return a deterministic SHA-256 hex prefix matching desktop session filenames."""
    raw = f"{_normalize_workspace(workspace)}\n{run}".encode()
    return hashlib.sha256(raw).hexdigest()[:32]


def _ensure_private_dir(folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = folder.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise ValueError("unsafe_sessions_directory")
    mode = info.st_mode & 0o777
    if mode != 0o700:
        os.chmod(folder, 0o700)
    return folder


def _sync_dir(folder: Path) -> None:
    dir_fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    folder = _ensure_private_dir(path.parent)
    encoded = storage.canonical(payload)
    if len(encoded) > _MAX_PREFS_BYTES:
        raise ValueError("thread_prefs_limit")
    pending = folder / f".pending-{path.name}-{uuid4().hex}"
    fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(pending, path)
    finally:
        pending.unlink(missing_ok=True)
    _sync_dir(folder)


def _canonical_provider(provider: str | None) -> str | None:
    if not isinstance(provider, str):
        return None
    cleaned = provider.strip()
    if not cleaned:
        return None
    return _PROVIDER_ALIASES.get(cleaned.lower(), cleaned)


def _clean_account_digest(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned if cleaned and cleaned.isascii() else None


def _generation_record(provider_name: str) -> tuple[str, int, str | None] | None:
    from ..auth_session.locking import AccountGenerationStore
    from ..auth_session.profiles import resolve_profile
    from ..auth_session.schema import AuthContractError, AuthProvider

    auth_provider = AuthProvider.CHATGPT if provider_name == "chatgpt-subscription" else AuthProvider.SYNTH
    try:
        profile = resolve_profile()
        lock_target = (
            profile.chatgpt_codex_dir / "auth.json"
            if auth_provider is AuthProvider.CHATGPT
            else profile.synth_credential_file
        )
        store = AccountGenerationStore(profile.state_dir, lock_target=lock_target, profile_name=profile.name)
        record = store.read(auth_provider)
    except (AuthContractError, OSError, ValueError):
        return None
    return (record.profile_name, record.account_generation, record.organization_id)


def current_account_digest(provider: str | None = None) -> str | None:
    """Return a non-secret local account/profile digest for PROVIDER without network I/O.

    Returns None when no active account is signed in for PROVIDER (or for on-device).
    """
    from .. import account, codex_sub, enrollment, morph_sub, reflection_sub, shoal
    from ..account_http import AdapterError
    from ..edition import beta_env
    from ..sign_in_token import AuthorityRefused, sign_in_mark

    canonical = _canonical_provider(provider)
    if canonical == "on-device":
        return None

    parts: list[Any] = []
    if canonical in (None, "chatgpt-subscription"):
        try:
            auth = codex_sub.read_auth()
        except (shoal.ShoalError, OSError, ValueError):
            auth = None
        if auth is not None:
            entry: list[Any] = ["chatgpt", codex_sub.account_fingerprint("thread-prefs.v1", auth)]
            gen = _generation_record("chatgpt-subscription")
            if gen is not None:
                entry.append(list(gen))
            parts.append(entry)

    if canonical in (None, "inkling-2-mini"):
        synth_parts: list[Any] = []
        if customer := beta_env("SYNTH_CODE_CUSTOMER_KEY"):
            synth_parts.append(["customer", hashlib.sha256(customer.encode("utf-8")).hexdigest()])
        configured = beta_env("SYNTH_AUTH_FILE")
        store = Path(configured).expanduser() if configured else Path.home() / ".config/synth/credentials.json"
        if os.path.lexists(store):
            try:
                authority = account.authority()
                records = authority.read_tokens()
                lease, consent = enrollment.stored_lease(records.get(enrollment.SHOAL))
                if lease is not None and isinstance(consent, dict) and isinstance(consent.get("binding"), dict):
                    person = enrollment.person(consent["binding"])
                    if all(isinstance(v, str) and v for v in person.values()):
                        synth_parts.append(person)
                if (record := records.get(authority.api_base)) is not None:
                    mark = sign_in_mark(record) or hashlib.sha256(record.access_token.encode("utf-8")).hexdigest()
                    synth_parts.append([authority.api_base, mark])
            except (AdapterError, AuthorityRefused, OSError, shoal.ShoalError, ValueError):
                pass
        if synth_parts:
            gen = _generation_record("inkling-2-mini")
            if gen is not None:
                synth_parts.append(list(gen))
            parts.append(["synth", synth_parts])

    if canonical in (None, "morph-subscription"):
        try:
            morph_auth = morph_sub.read_auth()
        except (shoal.ShoalError, OSError, ValueError):
            morph_auth = None
        if morph_auth is not None and morph_auth.api_key:
            parts.append(["morph", hashlib.sha256(morph_auth.api_key.encode("utf-8")).hexdigest()])

    if canonical in (None, "reflection-subscription"):
        try:
            refl_auth = reflection_sub.read_auth()
        except (shoal.ShoalError, OSError, ValueError):
            refl_auth = None
        if refl_auth is not None and refl_auth.api_key:
            parts.append(["reflection", hashlib.sha256(refl_auth.api_key.encode("utf-8")).hexdigest()])

    if not parts:
        return None
    return hashlib.sha256(storage.canonical(["thread-prefs.v1", canonical or "all", parts])).hexdigest()[:32]


def _entry_matches_account(entry: Mapping[str, Any], *, expected: str | None, explicit: bool) -> bool:
    saved = _clean_account_digest(entry.get("account_digest"))
    if saved is not None:
        return expected is not None and hmac.compare_digest(saved, expected)
    if "account_digest" in entry:
        return False
    # Backwards-compatible read/fallback ONLY for legacy entries when no account digest was provided.
    return not (explicit and expected is not None)


def _empty_prefs_doc() -> dict[str, Any]:
    return {"version": PREFS_VERSION, "threads": {}, "workspaces": {}, "defaults": {}}


def _read_prefs_doc(path: Path) -> dict[str, Any]:
    try:
        raw = storage.read(path, limit=_MAX_PREFS_BYTES)
    except _NON_FATAL_ERRORS as err:
        log.debug("thread prefs unreadable: %s", err)
        return _empty_prefs_doc()
    if raw is None:
        return _empty_prefs_doc()
    try:
        doc = storage.decode(raw)
    except _NON_FATAL_ERRORS as err:
        log.debug("thread prefs corrupt: %s", err)
        return _empty_prefs_doc()
    threads = doc.get("threads")
    workspaces = doc.get("workspaces")
    defaults = doc.get("defaults")
    return {
        "version": PREFS_VERSION,
        "defaults": dict(defaults) if isinstance(defaults, dict) else {},
        "threads": dict(threads) if isinstance(threads, dict) else {},
        "workspaces": dict(workspaces) if isinstance(workspaces, dict) else {},
    }


def _finite_timestamp(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    numeric = float(value)
    return numeric if math.isfinite(numeric) else 0.0


def _clean_pref_value(field: str, value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if field == "effort":
        return cleaned.lower()
    return cleaned


def _prune_table(table: dict[str, Any], limit: int) -> dict[str, Any]:
    if len(table) <= limit:
        return table
    ranked = sorted(
        table.items(),
        key=lambda item: _finite_timestamp(item[1].get("updatedAt") if isinstance(item[1], dict) else 0.0),
        reverse=True,
    )
    return dict(ranked[:limit])


def remember_thread_prefs(
    workspace: Path | str,
    run: str,
    *,
    permissions: str | None = None,
    model: str | None = None,
    provider: str | None = None,
    effort: str | None = None,
    update_workspace: bool = True,
    base_dir: Path | None = None,
    account_digest: str | None | object = _AUTO,
) -> dict[str, Any]:
    """Persist per-thread and workspace-default model preferences atomically (`0700` dir, `0600` file).

    Permissions (such as YOLO) are deliberately never persisted or inherited across threads.
    """
    _ = permissions  # Never persist permissions across threads or folders.
    folder = _ensure_private_dir(_resolve_base_dir(base_dir))
    path = folder / PREFS_FILENAME
    ws_text = _normalize_workspace(workspace)
    tkey = prefs_key(ws_text, run)
    wkey = _workspace_key(ws_text)
    now = time.time()

    updates = {
        field: cleaned
        for field, raw in (
            ("model", model),
            ("provider", provider),
            ("effort", effort),
        )
        if (cleaned := _clean_pref_value(field, raw)) is not None
    }

    with storage.exclusive(folder, "thread-prefs"):
        doc = _read_prefs_doc(path)
        threads = doc["threads"]
        workspaces = doc["workspaces"]

        existing_thread = threads.get(tkey)
        thread_entry: dict[str, Any] = dict(existing_thread) if isinstance(existing_thread, dict) else {}
        thread_entry.pop("permissions", None)
        effective_provider = updates.get("provider") or (
            thread_entry.get("provider") if isinstance(thread_entry.get("provider"), str) else None
        )
        resolved_digest = (
            current_account_digest(effective_provider)
            if account_digest is _AUTO
            else _clean_account_digest(account_digest)
        )
        if not _entry_matches_account(thread_entry, expected=resolved_digest, explicit=False):
            for field in _PREF_FIELDS:
                thread_entry.pop(field, None)
        if "model" in updates and "effort" not in updates:
            thread_entry.pop("effort", None)
        thread_entry.update(updates)
        if resolved_digest is not None:
            thread_entry["account_digest"] = resolved_digest
        else:
            thread_entry.pop("account_digest", None)
        thread_entry["workspace"] = ws_text
        thread_entry["run"] = run
        thread_entry["updatedAt"] = now
        threads[tkey] = thread_entry

        if update_workspace:
            # An explicit choice replaces the entire route. An effort from a different model cannot carry over.
            ws_record: dict[str, Any] = {**updates, "workspace": ws_text, "updatedAt": now}
            if resolved_digest is not None:
                ws_record["account_digest"] = resolved_digest
            workspaces[wkey] = ws_record

        doc["threads"] = _prune_table(threads, _MAX_THREADS)
        doc["workspaces"] = _prune_table(workspaces, _MAX_WORKSPACES)
        _atomic_write_json(path, doc)
        return dict(thread_entry)


def load_thread_prefs(
    workspace: Path | str,
    run: str,
    *,
    base_dir: Path | None = None,
    account_digest: str | None | object = _AUTO,
) -> dict[str, Any]:
    """Load saved per-thread preferences merged over workspace default preferences."""
    path = _resolve_base_dir(base_dir) / PREFS_FILENAME
    doc = _read_prefs_doc(path)
    ws_text = _normalize_workspace(workspace)
    ws_entry = doc["workspaces"].get(_workspace_key(ws_text))
    thread_entry = doc["threads"].get(prefs_key(ws_text, run))
    if not isinstance(ws_entry, dict) and not isinstance(thread_entry, dict):
        return {}

    explicit = account_digest is not _AUTO
    explicit_digest = _clean_account_digest(account_digest) if explicit else None

    def _matches(entry: dict[str, Any]) -> bool:
        entry_provider = _clean_pref_value(
            "provider", entry.get("provider") if isinstance(entry.get("provider"), str) else None
        )
        expected = explicit_digest if explicit else current_account_digest(entry_provider)
        return _entry_matches_account(entry, expected=expected, explicit=explicit)

    matched_ws = ws_entry if isinstance(ws_entry, dict) and _matches(ws_entry) else None
    matched_thread = thread_entry if isinstance(thread_entry, dict) and _matches(thread_entry) else None
    if matched_ws is None and matched_thread is None:
        return {}

    merged: dict[str, Any] = {}
    if matched_ws is not None:
        for field in _PREF_FIELDS:
            cleaned = _clean_pref_value(
                field, matched_ws.get(field) if isinstance(matched_ws.get(field), str) else None
            )
            if cleaned is not None:
                merged[field] = cleaned
        if (digest := _clean_account_digest(matched_ws.get("account_digest"))) is not None:
            merged["account_digest"] = digest
        merged["workspace"] = ws_text
        if "updatedAt" in matched_ws:
            merged["updatedAt"] = _finite_timestamp(matched_ws["updatedAt"])

    if matched_thread is not None:
        for field in _PREF_FIELDS:
            raw = matched_thread.get(field)
            cleaned = _clean_pref_value(field, raw if isinstance(raw, str) else None)
            if cleaned is not None:
                merged[field] = cleaned
        if (digest := _clean_account_digest(matched_thread.get("account_digest"))) is not None:
            merged["account_digest"] = digest
        merged["workspace"] = ws_text
        merged["run"] = run
        if "updatedAt" in matched_thread:
            merged["updatedAt"] = _finite_timestamp(matched_thread["updatedAt"])
    return merged


def _chatgpt_selection(entry: object) -> tuple[str, str] | None:
    from ..agent_accounts import CHATGPT
    from ..model_capabilities import documented_capability
    from ..model_list_view import still_sold

    if not isinstance(entry, dict) or entry.get("provider") != CHATGPT.provider:
        return None
    model, effort = entry.get("model"), entry.get("effort")
    if not isinstance(model, str) or not isinstance(effort, str):
        return None
    routes = CHATGPT.models
    if model not in routes.models or not still_sold((model,)) or effort not in routes.efforts.levels:
        return None
    doc = documented_capability(model)
    if doc is None or effort in doc.rejected_efforts:
        return None
    if doc.documented_efforts is not None and effort not in doc.documented_efforts:
        return None
    return model, effort


def set_chatgpt_default(
    choice: tuple[str, str] | None,
    *,
    base_dir: Path | None = None,
    account_digest: str | None | object = _AUTO,
) -> None:
    """Pin a new-thread model and effort for this app profile. Passing None removes the pin."""
    from ..agent_accounts import CHATGPT

    entry: dict[str, Any] | None = None
    if choice is not None:
        model, effort = choice
        entry = {"provider": CHATGPT.provider, "model": model, "effort": effort}
        if _chatgpt_selection(entry) != choice:
            raise ValueError("invalid_chatgpt_default")
        resolved_digest = (
            current_account_digest(CHATGPT.provider)
            if account_digest is _AUTO
            else _clean_account_digest(account_digest)
        )
        if resolved_digest is not None:
            entry["account_digest"] = resolved_digest
    folder = _ensure_private_dir(_resolve_base_dir(base_dir))
    path = folder / PREFS_FILENAME
    with storage.exclusive(folder, "thread-prefs"):
        prefs = _read_prefs_doc(path)
        if entry is None:
            prefs["defaults"].pop(CHATGPT.provider, None)
        else:
            prefs["defaults"][CHATGPT.provider] = entry
        _atomic_write_json(path, prefs)


def project_chatgpt_target(
    workspace: Path | None,
    provider: str,
    *,
    base_dir: Path | None = None,
    account_digest: str | None | object = _AUTO,
) -> tuple[str, str] | None:
    """Honor a pin before project history. A model preference cannot authorize a different provider."""
    from ..agent_accounts import CHATGPT

    if provider != CHATGPT.provider:
        return None
    explicit = account_digest is not _AUTO
    expected = (
        _clean_account_digest(account_digest)
        if explicit
        else current_account_digest(CHATGPT.provider)
    )
    prefs = _read_prefs_doc(_resolve_base_dir(base_dir) / PREFS_FILENAME)
    default_entry = prefs["defaults"].get(provider)
    if isinstance(default_entry, dict) and _entry_matches_account(
        default_entry, expected=expected, explicit=explicit
    ):
        pinned = _chatgpt_selection(default_entry)
        if pinned is not None:
            return pinned
    if workspace is None:
        return None
    name = _normalize_workspace(workspace)
    entry = prefs["workspaces"].get(_workspace_key(name))
    if not isinstance(entry, dict) or entry.get("workspace") != name:
        return None
    if not _entry_matches_account(entry, expected=expected, explicit=explicit):
        return None
    return _chatgpt_selection(entry)


def desktop_chatgpt_target(
    workspace: Path | None,
    provider: str,
    *,
    base_dir: Path | None = None,
    account_digest: str | None | object = _AUTO,
) -> tuple[str, str] | None:
    """Resolve the same initial selection for the picker and the first desktop turn."""
    from ..agent_accounts import CHATGPT

    if provider != CHATGPT.provider:
        return None
    saved = project_chatgpt_target(
        workspace, provider, base_dir=base_dir, account_digest=account_digest
    )
    if saved is not None:
        return saved
    default = _chatgpt_selection({"provider": provider, "model": "gpt-6.3-astra", "effort": "low"})
    if default is None:
        raise ValueError("desktop_model_unavailable")
    return default


def _current_core_target(owner: Mapping[str, Any], profile: Mapping[str, Any]) -> tuple[str, str, str]:
    targets = owner.get("model_targets")
    if isinstance(targets, list):
        for entry in targets:
            if isinstance(entry, Mapping) and entry.get("role") == "core":
                provider = str(entry.get("provider") or profile.get("core") or "")
                model = str(entry.get("model") or "")
                effort = str(entry.get("effort") or "").lower()
                return provider, model, effort
    return str(profile.get("core") or ""), "", ""


def _resolve_provider_binding(raw_provider: str, bindings: Mapping[str, str]) -> tuple[str, str] | None:
    candidate = _PROVIDER_ALIASES.get(raw_provider.lower(), raw_provider)
    for key, binding in bindings.items():
        if binding == candidate:
            return key, binding
    return None


def _refresh_profile_revision(client: Any, fallback: Any) -> Any:
    try:
        snapshot = client.send("snapshot")
    except _NON_FATAL_ERRORS:
        return fallback
    if isinstance(snapshot, Mapping) and snapshot.get("profile_revision"):
        return snapshot["profile_revision"]
    return fallback


def restore_prefs_on_resume(
    client: Any,
    owner: Mapping[str, Any],
    workspace: Path | str,
    *,
    base_dir: Path | None = None,
    account_digest: str | None | object = _AUTO,
) -> list[str]:
    """Best-effort restore of saved Core provider/model/effort on thread resume (never permissions)."""
    applied: list[str] = []
    run = getattr(client, "run", "")
    if not isinstance(run, str) or not run:
        return applied
    try:
        prefs = load_thread_prefs(workspace, run, base_dir=base_dir, account_digest=account_digest)
    except _NON_FATAL_ERRORS as err:
        log.debug("load_thread_prefs ignored on resume: %s", err)
        return applied
    if not prefs:
        return applied

    profile = dict(owner.get("profile") or {}) if isinstance(owner.get("profile"), Mapping) else {}
    revision = owner.get("profile_revision")

    saved_provider = prefs.get("provider")
    saved_model = prefs.get("model")
    saved_effort = prefs.get("effort")
    has_non_default = bool(
        (saved_provider and saved_provider != _DEFAULT_PROVIDER)
        or (saved_model and saved_model != _DEFAULT_PROVIDER)
        or saved_effort
    )
    if not has_non_default:
        return applied

    current_provider, current_model, current_effort = _current_core_target(owner, profile)
    target_provider_raw = saved_provider or current_provider or _DEFAULT_PROVIDER

    try:
        from .. import subscriptions

        resolved = _resolve_provider_binding(target_provider_raw, subscriptions.BINDINGS)
        if resolved is None:
            return applied
        provider_key, provider_binding = resolved
        if not subscriptions.signed_in(provider_key):
            return applied
    except _NON_FATAL_ERRORS as err:
        log.debug("provider connectivity check ignored: %s", err)
        return applied

    if provider_binding != current_provider and revision:
        try:
            updated_profile = dict(profile)
            updated_profile["core"] = provider_binding
            receipt = client.send("configure", profile=updated_profile, expected_revision=revision)
            if isinstance(receipt, Mapping) and receipt.get("profile_revision"):
                revision = receipt["profile_revision"]
            current_provider = provider_binding
            applied.append(f"provider={provider_binding}")
        except _NON_FATAL_ERRORS as err:
            log.debug("restore provider ignored: %s", err)
            return applied

    if saved_model or saved_effort:
        model_differs = bool(saved_model and saved_model != current_model)
        effort_differs = bool(saved_effort and saved_effort != current_effort)
        if model_differs or effort_differs:
            try:
                client.send(
                    "set_model",
                    role="core",
                    provider=provider_binding,
                    model=saved_model or current_model or None,
                    effort=saved_effort or current_effort or None,
                )
                if model_differs:
                    applied.append(f"model={saved_model}")
                if effort_differs:
                    applied.append(f"effort={saved_effort}")
            except _NON_FATAL_ERRORS as err:
                log.debug("restore model/effort ignored: %s", err)

    return applied


def list_saved_sessions(*, base_dir: Path | None = None) -> list[dict[str, Any]]:
    """List saved desktop session snapshot summaries sorted by `updatedAt` descending."""
    folder = _resolve_base_dir(base_dir)
    if not folder.is_dir() or folder.is_symlink():
        return []

    summaries: list[dict[str, Any]] = []
    try:
        entries = list(folder.iterdir())
    except OSError as err:
        log.debug("list_saved_sessions failed: %s", err)
        return []

    for path in entries:
        name = path.name
        if not name.endswith(".json") or name.startswith(".") or name == PREFS_FILENAME:
            continue
        try:
            raw = storage.read(path, limit=_MAX_SNAPSHOT_BYTES)
            if raw is None:
                continue
            data = storage.decode(raw)
        except _NON_FATAL_ERRORS as err:
            log.debug("skipping unreadable session %s: %s", name, err)
            continue

        workspace = data.get("workspace")
        run = data.get("run")
        if not isinstance(workspace, str) or not isinstance(run, str) or not workspace or not run:
            continue

        core_messages = data.get("coreMessages")
        manager_messages = data.get("managerMessages")
        queued_changes = data.get("queuedChanges")
        queued_messages = data.get("queuedMessages")
        summaries.append({
            "path": str(path),
            "version": data.get("version", 1),
            "workspace": workspace,
            "run": run,
            "title": str(data.get("title") or ""),
            "updatedAt": _finite_timestamp(data.get("updatedAt")),
            "cursor": data.get("cursor"),
            "model": str(data.get("model") or ""),
            "coreProvider": data.get("coreProvider"),
            "permission": str(data.get("permission") or ""),
            "coreMessageCount": len(core_messages) if isinstance(core_messages, list) else 0,
            "managerMessageCount": len(manager_messages) if isinstance(manager_messages, list) else 0,
            "queuedChangeCount": len(queued_changes) if isinstance(queued_changes, list) else 0,
            "queuedMessageCount": len(queued_messages) if isinstance(queued_messages, list) else 0,
        })

    summaries.sort(key=lambda item: (item["updatedAt"], item["run"]), reverse=True)
    return summaries
