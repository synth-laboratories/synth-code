"""Production, developer, staging, isolated, and unified ChatGPT profile resolution."""

from __future__ import annotations

import json
import os
import re
import stat
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .. import account, edition
from ..limits import LIMITS
from ..side_model_bindings import atomic_write_json
from ..synth_authority import SynthAuthority, default_credential_file
from .schema import AuthContractError, ChatGPTProfileChoice, ProfileMode

__all__ = [
    "DEFAULT_OAUTH_ORIGIN",
    "PRODUCTION_API_ORIGIN",
    "AuthProfile",
    "authority_for_profile",
    "detect_external_codex_auth",
    "disconnect_chatgpt_profile",
    "external_codex_dir",
    "read_chatgpt_profile_choice",
    "resolve_chatgpt_auth_path",
    "resolve_profile",
    "select_owned_chatgpt_profile",
    "synth_chatgpt_dir",
    "synth_code_config_root",
    "trusted_profiles_config_path",
    "write_chatgpt_profile_choice",
]

PRODUCTION_API_ORIGIN = account.PRODUCTION
DEFAULT_OAUTH_ORIGIN = "https://mcp.usesynth.ai"

_PROFILE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_FORBIDDEN_REPO_KEYS = frozenset(
    {
        "api_base",
        "oauth_base",
        "issuer",
        "auth_issuer",
        "credential_file",
        "auth_file",
        "codex_dir",
        "synth_api_base_url",
        "synth_oauth_base_url",
        "synth_auth_file",
    }
)
_ORIGIN_RE = re.compile(r"^(https://[^\s/]+|http://(?:127\.0\.0\.1|localhost|\[::1\])(?::[0-9]{1,5})?)$")


@dataclass(frozen=True, slots=True)
class AuthProfile:
    """Resolved auth authority, credential store, and ChatGPT profile paths."""

    name: str
    mode: ProfileMode
    api_base: str
    oauth_base: str
    synth_credential_file: Path
    chatgpt_codex_dir: Path
    session_cache_dir: Path
    state_dir: Path
    chatgpt_choice: ChatGPTProfileChoice | None
    isolated: bool


def synth_code_config_root() -> Path:
    """Trusted per-user Synth Code configuration directory (`~/.config/synth-code`)."""
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / "synth-code"


def synth_chatgpt_dir(*, config_root: Path | None = None) -> Path:
    """Shared Synth Code-owned ChatGPT directory used by Desktop and TUI."""
    root = config_root if config_root is not None else synth_code_config_root()
    return root / "chatgpt"


def external_codex_dir() -> Path:
    """Standalone Codex CLI default directory (`~/.codex`), never auto-copied."""
    return Path.home() / ".codex"


def trusted_profiles_config_path(*, config_root: Path | None = None) -> Path:
    root = config_root if config_root is not None else synth_code_config_root()
    return root / "auth-profiles.json"


def _chatgpt_choice_path(*, config_root: Path | None = None) -> Path:
    root = config_root if config_root is not None else synth_code_config_root()
    return root / "chatgpt-profile.json"


def _read_private_json(path: Path, *, error_code: str) -> dict[str, Any] | None:
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise AuthContractError(error_code, f"Could not open private file {path.name}.") from error
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or (info.st_mode & 0o077):
            raise AuthContractError(error_code, f"File {path.name} must be a user-private regular file.")
        cap = LIMITS.runtime_registry_credential_bytes_max
        raw = stream.read(cap + 1)
        if len(raw) > cap:
            raise AuthContractError(error_code, f"File {path.name} exceeds size limit.")
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as error:
        raise AuthContractError(error_code, f"File {path.name} contains invalid JSON.") from error
    if not isinstance(parsed, dict):
        raise AuthContractError(error_code, f"File {path.name} must contain a JSON object.")
    return parsed


def detect_external_codex_auth() -> tuple[bool, Path]:
    """Detect an existing standalone `~/.codex/auth.json` without copying or mutating it."""
    target = external_codex_dir() / "auth.json"
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(target, flags)
    except OSError:
        return False, target
    try:
        info = os.fstat(fd)
        usable = (
            stat.S_ISREG(info.st_mode)
            and info.st_uid == os.getuid()
            and (info.st_mode & 0o077) == 0
            and info.st_size > 0
        )
        return usable, target
    finally:
        os.close(fd)


def _saved_selection(config_root: Path | None) -> tuple[ChatGPTProfileChoice | None, bool]:
    doc = _read_private_json(
        _chatgpt_choice_path(config_root=config_root),
        error_code="chatgpt_profile_config_invalid",
    )
    if doc is None:
        return None, False
    if "disconnected" in doc:
        if (
            doc != {"schema": 1, "choice": ChatGPTProfileChoice.SYNTH_PROFILE.value, "disconnected": True}
            or doc["disconnected"] is not True
        ):
            raise AuthContractError("chatgpt_profile_config_invalid", "Invalid disconnected profile.")
        return None, True
    raw_choice = doc.get("choice")
    if raw_choice is None:
        return None, False
    try:
        return ChatGPTProfileChoice(raw_choice), False
    except ValueError as error:
        raise AuthContractError(
            "chatgpt_profile_config_invalid",
            f"Unsupported ChatGPT profile choice {raw_choice!r}.",
        ) from error


def read_chatgpt_profile_choice(*, config_root: Path | None = None) -> ChatGPTProfileChoice | None:
    """Read the user's explicit ChatGPT profile choice without touching external credentials."""
    return _saved_selection(config_root)[0]


def disconnect_chatgpt_profile(*, config_root: Path | None = None) -> None:
    """Detach from standalone Codex without selecting any other stored account."""
    target = _chatgpt_choice_path(config_root=config_root)
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Readers predating disconnect must at least avoid rediscovering standalone Codex.
    atomic_write_json(
        target.parent, target.name,
        {"schema": 1, "choice": ChatGPTProfileChoice.SYNTH_PROFILE.value, "disconnected": True},
        prefix="chatgpt_profile",
    )


def write_chatgpt_profile_choice(
    choice: ChatGPTProfileChoice, *, config_root: Path | None = None
) -> Path:
    """Persist the user's explicit ChatGPT profile choice (never copying external Codex files)."""
    target = _chatgpt_choice_path(config_root=config_root)
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    atomic_write_json(
        target.parent,
        target.name,
        {"schema": 1, "choice": choice.value},
        prefix="chatgpt_profile",
    )
    return target


def select_owned_chatgpt_profile() -> None:
    """Pin the shared profile for direct CLI login and removal."""
    write_chatgpt_profile_choice(ChatGPTProfileChoice.SYNTH_PROFILE)


def resolve_chatgpt_auth_path(
    *,
    profile: AuthProfile | None = None,
    explicit_choice: ChatGPTProfileChoice | None = None,
    config_root: Path | None = None,
    for_login: bool = False,
) -> tuple[Path | None, str]:
    """Resolve the active ChatGPT `auth.json` path and its source label.

    - Isolated profiles (`staging`, `isolated`) strictly use their own `chatgpt_codex_dir`.
    - Disconnected clients have no active path until an explicit sign-in or selection.
    - Explicit `CODEX_HOME` environment variable is honoured for Desktop launchers and tests.
    - Explicit user preference (`use_external_codex` vs `sign_in_synth_profile`) is honoured
      without ever copying credential files between directories.
    - Otherwise Desktop and TUI share `~/.config/synth-code/chatgpt/auth.json`.
    """
    if profile is not None and profile.isolated:
        return profile.chatgpt_codex_dir / "auth.json", profile.mode.value

    # Re-read the decision even for a long-lived client with an older AuthProfile.
    saved, disconnected = _saved_selection(config_root)
    if disconnected and not for_login:
        return None, "disconnected"
    configured_home = (os.environ.get("CODEX_HOME") or "").strip()
    if configured_home:
        return Path(configured_home).expanduser() / "auth.json", "env_codex_home"

    choice = explicit_choice or saved
    if choice is None and profile is not None and not disconnected:
        choice = profile.chatgpt_choice
    synth_dir = profile.chatgpt_codex_dir if profile is not None else synth_chatgpt_dir(config_root=config_root)
    synth_auth = synth_dir / "auth.json"
    ext_auth = external_codex_dir() / "auth.json"

    if for_login and explicit_choice is None:
        return synth_auth, "synth_profile"
    if choice is ChatGPTProfileChoice.EXTERNAL_CODEX:
        return ext_auth, "external_codex"
    if choice is ChatGPTProfileChoice.SYNTH_PROFILE:
        return synth_auth, "synth_profile"
    if synth_auth.exists():
        return synth_auth, "synth_profile"
    ext_detected, _ = detect_external_codex_auth()
    if ext_detected:
        return ext_auth, "external_codex"
    return synth_auth, "synth_profile"


def _validate_origin(value: object, *, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise AuthContractError("invalid_origin", f"{field_name} must be a non-empty origin URL.")
    cleaned = value.strip().rstrip("/")
    if not _ORIGIN_RE.fullmatch(cleaned):
        raise AuthContractError("invalid_origin", f"{field_name} must be an HTTPS or loopback HTTP origin.")
    return cleaned


def _validate_profile_name(name: str) -> str:
    if not _PROFILE_NAME_RE.fullmatch(name):
        raise AuthContractError("invalid_profile_name", "Profile name contains unsupported characters.")
    return name


def _reject_repo_overrides(repo_config: Mapping[str, Any] | None) -> None:
    if not repo_config:
        return
    present = sorted(_FORBIDDEN_REPO_KEYS.intersection(str(k).lower() for k in repo_config))
    if present:
        raise AuthContractError(
            "repo_issuer_override_refused",
            "Repository configuration cannot override auth issuer or credential store.",
        )


def _trusted_profile_entry(
    profile_name: str,
    *,
    launcher_config: Mapping[str, Any] | None,
    config_root: Path | None,
) -> Mapping[str, Any] | None:
    if launcher_config and isinstance(launcher_config.get("profiles"), Mapping):
        candidate = launcher_config["profiles"].get(profile_name)
        if isinstance(candidate, Mapping):
            return candidate
    if launcher_config and launcher_config.get("profile") == profile_name:
        return launcher_config
    doc = _read_private_json(
        trusted_profiles_config_path(config_root=config_root),
        error_code="auth_profiles_config_invalid",
    )
    if doc is None:
        return None
    profiles = doc.get("profiles")
    if isinstance(profiles, Mapping) and isinstance(profiles.get(profile_name), Mapping):
        return profiles[profile_name]
    return None


def resolve_profile(
    *,
    profile_name: str | None = None,
    launcher_config: Mapping[str, Any] | None = None,
    repo_config: Mapping[str, Any] | None = None,
    isolated_root: Path | None = None,
    config_root: Path | None = None,
) -> AuthProfile:
    """Resolve the active auth profile from trusted user config or paired launcher.

    - A repository can NEVER override issuer or credential storage.
    - Public builds always keep production origins and ignore env/staging issuer overrides.
    - Staging profiles isolate account namespace, issuer/API pair, Codex dir and cache.
    - Isolated profiles always get a unique isolated temporary directory and run state.
    """
    _reject_repo_overrides(repo_config)
    root = config_root if config_root is not None else synth_code_config_root()
    # Unset allows the same local read discovery as the TUI. Explicit choices
    # remain authoritative even when the selected file is absent.
    saved_choice = read_chatgpt_profile_choice(config_root=root)

    selected_name = profile_name
    if selected_name is None and launcher_config and isinstance(launcher_config.get("profile"), str):
        selected_name = launcher_config["profile"]
    selected_name = _validate_profile_name(selected_name or "production")

    is_public = edition.BUILD_EDITION is edition.Edition.PUBLIC

    if selected_name == "isolated" or isolated_root is not None:
        base_dir = (
            Path(isolated_root).expanduser()
            if isolated_root is not None
            else Path(tempfile.mkdtemp(prefix="synth-auth-isolated-"))
        )
        base_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        api_base = PRODUCTION_API_ORIGIN
        oauth_base = DEFAULT_OAUTH_ORIGIN
        if not is_public:
            entry = _trusted_profile_entry(selected_name, launcher_config=launcher_config, config_root=root)
            if entry is not None:
                if entry.get("api_base") is not None:
                    api_base = _validate_origin(entry["api_base"], field_name="api_base")
                if entry.get("oauth_base") is not None:
                    oauth_base = _validate_origin(entry["oauth_base"], field_name="oauth_base")
            else:
                env_api = edition.beta_env("SYNTH_API_BASE_URL")
                env_oauth = edition.beta_env("SYNTH_OAUTH_BASE_URL")
                if env_api:
                    api_base = _validate_origin(env_api, field_name="api_base")
                if env_oauth:
                    oauth_base = _validate_origin(env_oauth, field_name="oauth_base")
        return AuthProfile(
            name=selected_name if selected_name != "production" else "isolated",
            mode=ProfileMode.ISOLATED,
            api_base=api_base,
            oauth_base=oauth_base,
            synth_credential_file=base_dir / "synth-credentials.json",
            chatgpt_codex_dir=base_dir / "chatgpt",
            session_cache_dir=base_dir / "cache",
            state_dir=base_dir / "state",
            chatgpt_choice=ChatGPTProfileChoice.SYNTH_PROFILE,
            isolated=True,
        )

    if is_public or selected_name in ("production", "dev_against_prod"):
        mode = (
            ProfileMode.DEV_AGAINST_PROD
            if (selected_name == "dev_against_prod" and not is_public)
            else ProfileMode.PRODUCTION
        )
        return AuthProfile(
            name="production" if is_public else selected_name,
            mode=mode,
            api_base=PRODUCTION_API_ORIGIN,
            oauth_base=DEFAULT_OAUTH_ORIGIN,
            synth_credential_file=default_credential_file(),
            chatgpt_codex_dir=synth_chatgpt_dir(config_root=root),
            session_cache_dir=root / "cache" / "production",
            state_dir=root / "auth-state" / "production",
            chatgpt_choice=saved_choice,
            isolated=False,
        )

    entry = _trusted_profile_entry(selected_name, launcher_config=launcher_config, config_root=root)
    if entry is None:
        if selected_name == "staging":
            env_api = edition.beta_env("SYNTH_API_BASE_URL")
            env_oauth = edition.beta_env("SYNTH_OAUTH_BASE_URL")
            if not env_api or not env_oauth:
                raise AuthContractError(
                    "staging_profile_unconfigured",
                    "Staging profile requires a trusted api_base and oauth_base pair.",
                )
            api_base = _validate_origin(env_api, field_name="api_base")
            oauth_base = _validate_origin(env_oauth, field_name="oauth_base")
        else:
            raise AuthContractError(
                "unknown_auth_profile",
                f"Auth profile {selected_name!r} is not declared in trusted configuration.",
            )
    else:
        api_base = _validate_origin(entry.get("api_base"), field_name="api_base")
        oauth_base = _validate_origin(entry.get("oauth_base"), field_name="oauth_base")

    namespace_root = root / "profiles" / selected_name
    return AuthProfile(
        name=selected_name,
        mode=ProfileMode.STAGING,
        api_base=api_base,
        oauth_base=oauth_base,
        synth_credential_file=namespace_root / "synth-credentials.json",
        chatgpt_codex_dir=namespace_root / "chatgpt",
        session_cache_dir=namespace_root / "cache",
        state_dir=namespace_root / "state",
        chatgpt_choice=ChatGPTProfileChoice.SYNTH_PROFILE,
        isolated=True,
    )


def authority_for_profile(profile: AuthProfile) -> SynthAuthority:
    """Build a `SynthAuthority` bound explicitly to `profile`'s origin and store."""
    return SynthAuthority(
        api_base=profile.api_base,
        credential_file=profile.synth_credential_file,
        oauth_override=profile.oauth_base,
    )
