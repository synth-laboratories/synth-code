"""Files that hold credentials, which no confined command opens and no agent reads by itself.

The owner can allow Core one read of one such file (``src/credential_read.rs``).

This is the one list. ``src/credential_files.rs`` holds the same values for ``read_file``, and
``tests/test_credential_files.py`` fails when either side refuses a path the other allows. The
macOS profiles take their rules from :func:`seatbelt_directory_rules`, :func:`seatbelt_file_rules`
and :func:`seatbelt_rename_rules`; Bubblewrap binds paths, not patterns, so Linux hides what
``bubblewrap.hidden`` finds. Names are compared without letter case, because the default macOS
volume opens ``.ENV`` as ``.env``.

A credential directory can have another name: the user sets ``CODEX_HOME`` or ``XDG_CONFIG_HOME``,
or ``~/.aws`` is a link into a dotfiles folder. :func:`credential_homes` finds those places, and
every rule here covers them like the usual ones.
"""

from __future__ import annotations

import os
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import Final

__all__ = (
    "CREDENTIAL_DIRECTORIES",
    "CREDENTIAL_WORDS",
    "USUAL_HOMES",
    "CredentialFile",
    "CredentialHomes",
    "credential_directory",
    "credential_file",
    "credential_homes",
    "holds_credentials",
    "one_look_at_homes",
    "process_homes",
    "project_credential",
    "public_files",
    "seatbelt_directory_rules",
    "seatbelt_file_rules",
    "seatbelt_rename_rules",
)


class CredentialFile(StrEnum):
    """What kind of credential a refused file holds (``CredentialFile`` in Rust)."""

    DOT_ENV = "DotEnv"
    SSH_KEY = "SshKey"
    KEY_FILE = "KeyFile"
    SAVED_SIGN_IN = "SavedSignIn"
    HISTORY = "History"


# What an approval card calls each kind.
CREDENTIAL_WORDS: Final[dict[CredentialFile, str]] = {
    CredentialFile.DOT_ENV: "an environment file with keys",
    CredentialFile.SSH_KEY: "an SSH private key",
    CredentialFile.KEY_FILE: "a private key or keystore",
    CredentialFile.SAVED_SIGN_IN: "a saved sign-in",
    CredentialFile.HISTORY: "a history of typed commands",
}

NAMES: Final[dict[str, CredentialFile]] = {
    "id_rsa": CredentialFile.SSH_KEY,
    "id_dsa": CredentialFile.SSH_KEY,
    "id_ecdsa": CredentialFile.SSH_KEY,
    "id_ecdsa_sk": CredentialFile.SSH_KEY,
    "id_ed25519": CredentialFile.SSH_KEY,
    "id_ed25519_sk": CredentialFile.SSH_KEY,
    ".netrc": CredentialFile.SAVED_SIGN_IN,
    "_netrc": CredentialFile.SAVED_SIGN_IN,
    ".git-credentials": CredentialFile.SAVED_SIGN_IN,
    ".pgpass": CredentialFile.SAVED_SIGN_IN,
    ".pypirc": CredentialFile.SAVED_SIGN_IN,
    ".npmrc": CredentialFile.SAVED_SIGN_IN,
    ".dockercfg": CredentialFile.SAVED_SIGN_IN,
    "application_default_credentials.json": CredentialFile.SAVED_SIGN_IN,
    "synth-credentials.json": CredentialFile.SAVED_SIGN_IN,
    ".envrc": CredentialFile.DOT_ENV,
    ".modal.toml": CredentialFile.SAVED_SIGN_IN,
    ".vault-token": CredentialFile.SAVED_SIGN_IN,
    ".terraformrc": CredentialFile.SAVED_SIGN_IN,
    "credentials.tfrc.json": CredentialFile.SAVED_SIGN_IN,
    ".rclone.conf": CredentialFile.SAVED_SIGN_IN,
    ".databrickscfg": CredentialFile.SAVED_SIGN_IN,
    ".s3cfg": CredentialFile.SAVED_SIGN_IN,
    ".s5cfg": CredentialFile.SAVED_SIGN_IN,
    ".boto": CredentialFile.SAVED_SIGN_IN,
    ".passwd-s3fs": CredentialFile.SAVED_SIGN_IN,
    ".my.cnf": CredentialFile.SAVED_SIGN_IN,
    ".mylogin.cnf": CredentialFile.SAVED_SIGN_IN,
    "kaggle.json": CredentialFile.SAVED_SIGN_IN,
    ".zsh_history": CredentialFile.HISTORY,
    ".bash_history": CredentialFile.HISTORY,
    ".sh_history": CredentialFile.HISTORY,
    "fish_history": CredentialFile.HISTORY,
    ".python_history": CredentialFile.HISTORY,
    ".node_repl_history": CredentialFile.HISTORY,
    ".psql_history": CredentialFile.HISTORY,
    ".mysql_history": CredentialFile.HISTORY,
    ".sqlite_history": CredentialFile.HISTORY,
}
KEY_EXTENSIONS: Final = ("pem", "key", "p12", "pfx", "ppk", "jks", "keystore")
# Certificate bundles that TLS clients must read.
PUBLIC_CERTIFICATES: Final = ("cacert.pem", "ca-bundle.pem", "ca-certificates.pem", "roots.pem")
SYSTEM_CERTIFICATES: Final = (
    (("etc", "ssl"), "cert.pem"),
    (("etc", "openssl@3"), "cert.pem"),
    (("etc", "ca-certificates"), "cert.pem"),
)
CREDENTIAL_DIRECTORIES: Final = (
    (".aws",),
    (".azure",),
    (".gnupg",),
    (".docker",),
    (".kube",),
    (".config", "gcloud"),
    (".config", "gh"),
    (".config", "synth"),
    (".config", "synth-code", "chatgpt"),
    (".config", "synth-code", "profiles"),
    (".synth-code", "mcp", "credentials"),
    (".synth-code", "provider-secrets"),
    # A worker has its key in its environment, so its sessions and logs can hold it.
    (".synth-code", "swarms"),
    (".codex",),
    ("library", "keychains"),
    (".config", "rclone"),
    (".config", "github-copilot"),
    (".kaggle",),
    (".runpod",),
    (".lambda_cloud",),
    (".zsh_sessions",),
    (".mozilla",),
    (".config", "google-chrome"),
    (".config", "chromium"),
    ("library", "cookies"),
    ("library", "safari"),
    ("library", "application support", "google", "chrome"),
    ("library", "application support", "firefox"),
    ("library", "application support", "microsoft edge"),
    ("library", "application support", "bravesoftware"),
    ("library", "application support", "arc"),
)
# How each one ends. A path with none of these is in no credential directory, which is quick to see.
_DIRECTORY_ENDS: Final = frozenset(directory[-1] for directory in CREDENTIAL_DIRECTORIES)
# Files directly inside a credential directory that hold no credential.
DIRECTORY_EXCEPTIONS: Final[dict[str, tuple[str, ...]]] = {
    ".aws": ("config",),
    ".codex": ("config.toml", "agents.md", "instructions.md"),
    ".docker": ("daemon.json",),
}
# Subdirectories of a credential directory that hold no credential.
SUBDIRECTORY_EXCEPTIONS: Final[dict[str, str]] = {".kube": "cache"}
SSH_PUBLIC: Final = ("known_hosts", "known_hosts.old", "config", "authorized_keys")
DIRECTORY_FILES: Final = (
    ((".claude",), ".credentials.json"),
    ((".synth-ai",), "auth.json"),
    ((".cache", "huggingface"), "token"),
    ((".cache", "huggingface"), "stored_tokens"),
    ((".huggingface",), "token"),
    ((".cargo",), "credentials"),
    ((".cargo",), "credentials.toml"),
    ((".gemini",), "oauth_creds.json"),
    ((".gemini",), "mcp-oauth-tokens.json"),
    ((".local", "share", "opencode"), "auth.json"),
    ((".local", "share", "opencode"), "mcp-auth.json"),
    ((".pi", "agent"), "auth.json"),
    ((".config", "pypoetry"), "auth.toml"),
    (("library", "application support", "pypoetry"), "auth.toml"),
    ((".databricks",), "token-cache.json"),
    ((".mc",), "config.json"),
    ((".config", "containers"), "auth.json"),
    ((".streamlit",), "secrets.toml"),
    ((".terraform.d",), "credentials.tfrc.json"),
    ((".local", "share", "fish"), "fish_history"),
    ((".config", "git"), "credentials"),
)
# Variables that move a directory: the usual directory each one replaces.
MOVED_DIRECTORIES: Final[dict[str, tuple[str, ...]]] = {
    "CODEX_HOME": (".codex",),
    "XDG_CONFIG_HOME": (".config",),
    "CLAUDE_CONFIG_DIR": (".claude",),
    "DOCKER_CONFIG": (".docker",),
    "GNUPGHOME": (".gnupg",),
    "GH_CONFIG_DIR": (".config", "gh"),
    "CLOUDSDK_CONFIG": (".config", "gcloud"),
    "AZURE_CONFIG_DIR": (".azure",),
    "HF_HOME": (".cache", "huggingface"),
    "CARGO_HOME": (".cargo",),
    "KAGGLE_CONFIG_DIR": (".kaggle",),
    "SYNTH_CODE_HOME": (".synth-code",),
    "XDG_DATA_HOME": (".local", "share"),
    "XDG_CACHE_HOME": (".cache",),
}
# Variables that name credential files; KUBECONFIG may name several.
MOVED_FILES: Final = (
    "AWS_SHARED_CREDENTIALS_FILE", "GOOGLE_APPLICATION_CREDENTIALS", "KUBECONFIG", "NETRC",
    "NPM_CONFIG_USERCONFIG", "PGPASSFILE", "SYNTH_AUTH_FILE", "DATABRICKS_CONFIG_FILE", "HF_TOKEN_PATH", "RCLONE_CONFIG", "REGISTRY_AUTH_FILE",
    "SYNTH_CODE_INFERENCE_GRANT_FILE", "SYNTH_CODE_SHOAL_PARENT_KEY_FILE",
)
# Downloaded packages. Their sample keys are public, and installers must be able to remove them.
PACKAGE_FOLDERS: Final = ("node_modules", "site-packages")


@dataclass(frozen=True, slots=True)
class CredentialHomes:
    """Credential places whose own path does not say so."""

    # The real directory, and the usual credential directory whose rules it follows.
    directories: tuple[tuple[Path, tuple[str, ...]], ...] = ()
    files: tuple[Path, ...] = ()


USUAL_HOMES: Final = CredentialHomes()


def _windows(parents: Sequence[str], directory: tuple[str, ...]) -> list[int]:
    """Where DIRECTORY ends inside PARENTS: the index after its last component."""
    size = len(directory)
    return [end for end in range(size, len(parents) + 1) if tuple(parents[end - size : end]) == directory]


def _in_directory(parents: Sequence[str], name: str, directory: tuple[str, ...]) -> bool:
    top = directory[-1]
    ends = _windows(parents, directory)
    if not ends:
        return False
    if ends[-1] == len(parents) and name in DIRECTORY_EXCEPTIONS.get(top, ()):
        return False
    child = SUBDIRECTORY_EXCEPTIONS.get(top)
    return child is None or not _windows(parents, (top, child))


def _public_certificate(parents: Sequence[str], name: str) -> bool:
    return name in PUBLIC_CERTIFICATES or any(
        name == known and tuple(parents[-len(directory) :]) == directory for directory, known in SYSTEM_CERTIFICATES
    )


def _named(path: str) -> CredentialFile | None:
    """What the names in PATH say, wherever it is."""
    import posixpath
    normalized = posixpath.normpath(path.lower().replace("\\", "/"))
    parts = [part for part in PurePosixPath(normalized).parts if part not in ("/", ".", "..")]
    if not parts:
        return None
    *parents, name = parts
    if name == ".env" or name.startswith(".env."):
        return CredentialFile.DOT_ENV
    if (kind := NAMES.get(name)) is not None:
        return kind
    if ".ssh" in parents and not name.endswith(".pub") and not (parents[-1] == ".ssh" and name in SSH_PUBLIC):
        return CredentialFile.SSH_KEY
    stem, dot, extension = name.rpartition(".")
    if stem and dot and extension in KEY_EXTENSIONS and not _public_certificate(parents, name):
        return CredentialFile.KEY_FILE
    if not _DIRECTORY_ENDS.isdisjoint(parents) and any(
        _in_directory(parents, name, directory) for directory in CREDENTIAL_DIRECTORIES
    ):
        return CredentialFile.SAVED_SIGN_IN
    if any(name == known and tuple(parents[-len(directory) :]) == directory for directory, known in DIRECTORY_FILES):
        return CredentialFile.SAVED_SIGN_IN
    return None


_DATA_VOLUME_PARTS: Final = ("/", "system", "volumes", "data")


def _strip_data_volume(parts: tuple[str, ...]) -> tuple[str, ...]:
    if parts[: len(_DATA_VOLUME_PARTS)] == _DATA_VOLUME_PARTS and len(parts) >= len(_DATA_VOLUME_PARTS):
        return ("/", *parts[len(_DATA_VOLUME_PARTS) :])
    return parts


def _below(path: PurePosixPath, place: Path) -> tuple[str, ...] | None:
    """The components of PATH below PLACE, without letter case; None when it is elsewhere."""
    parts, top = [_strip_data_volume(tuple(part.lower() for part in item.parts)) for item in (path, place)]
    return parts[len(top) :] if parts[: len(top)] == top else None


def credential_file(path: str, homes: CredentialHomes | None = None) -> CredentialFile | None:
    """The kind of credential PATH holds, or None for an ordinary file.

    HOMES are the moved places; None finds those of this process.
    """
    if (kind := _named(path)) is not None or not path.startswith("/"):
        return kind
    homes = process_homes() if homes is None else homes
    if homes == USUAL_HOMES:
        return None
    whole = PurePosixPath(os.path.normpath(path))
    for place, directory in homes.directories:
        if (rest := _below(whole, place)) is not None and (kind := _named("/".join((*directory, *rest)))) is not None:
            return kind
    if any(_below(whole, file) == () for file in homes.files):
        return CredentialFile.SAVED_SIGN_IN
    return None


def project_credential(root: Path, relative: str, homes: CredentialHomes | None = None) -> CredentialFile | None:
    """:func:`credential_file` for RELATIVE in the project ROOT, which may lie in a moved place."""
    return credential_file(str(root.resolve() / relative), homes)


def credential_homes(home: Path, environ: Mapping[str, str]) -> CredentialHomes:
    """The places where HOME's credentials really are, when their own path does not show it."""
    roots: list[tuple[Path, tuple[str, ...]]] = [(home, ())]
    roots.extend((_expanded(home, value), usual)
                 for name, usual in MOVED_DIRECTORIES.items() if (value := environ.get(name)))
    directories, files = [], []
    for base, usual in roots:
        for directory in ((".ssh",), *CREDENTIAL_DIRECTORIES):
            if directory[: len(usual)] == usual:
                place = base.joinpath(*directory[len(usual) :]).resolve()
                if tuple(part.lower() for part in place.parts[-len(directory) :]) != directory:
                    directories.append((place, directory))
        files.extend(base.joinpath(*directory[len(usual) :], name) for directory, name in DIRECTORY_FILES
                     if directory[: len(usual)] == usual)
    files.extend(home / name for name in (".env", *NAMES))
    for variable in MOVED_FILES:
        for name in (variable, variable.lower()):
            files.extend(_expanded(home, value)
                         for value in environ.get(name, "").split(os.pathsep) if value)
    real = dict.fromkeys(file.resolve() for file in files)
    return CredentialHomes(tuple(dict.fromkeys(directories)), tuple(file for file in real if _named(str(file)) is None))


_HELD: Final[ContextVar[CredentialHomes | None]] = ContextVar("homes_of_one_answer", default=None)


def _expanded(home: Path, value: str) -> Path:
    first, _, rest = value.partition("/")
    return home / rest if first == "~" else Path(os.path.abspath(value))


def process_homes() -> CredentialHomes:
    """:func:`credential_homes` of the user and environment this process runs with."""
    held = _HELD.get()
    return credential_homes(Path.home(), os.environ) if held is None else held


@contextmanager
def one_look_at_homes() -> Iterator[None]:
    """Find the moved places once for one answer that reads many files.

    Only around an answer that changes nothing: a place that moves meanwhile is seen by the next answer.
    """
    held = _HELD.set(process_homes())
    try:
        yield
    finally:
        _HELD.reset(held)


def credential_directory(path: Path, homes: CredentialHomes = USUAL_HOMES) -> bool:
    """True when PATH is, or is inside, a directory whose files hold credentials."""
    parts = [part.lower() for part in path.parts]
    return (
        ".ssh" in parts
        or any(_windows(parts, directory) for directory in CREDENTIAL_DIRECTORIES)
        or any(_below(PurePosixPath(path), place) is not None for place, _ in homes.directories)
    )


def _parents() -> tuple[tuple[str, ...], ...]:
    """Directories that contain a credential place under a usual name (``.config``, ``.claude``)."""
    above = [directory[:size] for directory in CREDENTIAL_DIRECTORIES for size in range(1, len(directory))]
    return tuple(dict.fromkeys((*above, *(directory for directory, _ in DIRECTORY_FILES))))


def holds_credentials(path: Path, homes: CredentialHomes = USUAL_HOMES) -> bool:
    """True when giving a process PATH also gives it a credential: PATH is one, is inside one, or contains one."""
    parts = tuple(part.lower() for part in path.parts)
    return (
        credential_directory(path, homes)
        or any(_named(part) is not None for part in parts)
        or any(parts[-len(directory) :] == directory for directory in _parents())
        or any(
            _below(PurePosixPath(place), path) is not None
            for place in (*(place for place, _ in homes.directories), *homes.files)
        )
        or any(_below(PurePosixPath(path), file) is not None for file in homes.files)
    )


def public_files(place: Path, directory: tuple[str, ...]) -> list[Path]:
    """What stays readable in PLACE, which follows the rules of the usual credential DIRECTORY."""
    if directory == (".ssh",):
        return [*(place / name for name in SSH_PUBLIC), *sorted(place.rglob("*.pub"))]
    top = directory[-1]
    names = ["AGENTS.md" if name == "agents.md" else name for name in DIRECTORY_EXCEPTIONS.get(top, ())]
    if top in SUBDIRECTORY_EXCEPTIONS:
        names.append(SUBDIRECTORY_EXCEPTIONS[top])
    return [place / name for name in names]


def _pattern(text: str) -> str:
    """TEXT as a Seatbelt regex that ignores letter case. An unusual character matches anything."""
    return "".join(
        f"[{ch.lower()}{ch.upper()}]" if ch.isascii() and ch.isalpha()
        else ch if ch.isascii() and ch.isdigit() or ch in "/_-"
        else "[.]" if ch == "."
        else ".*"
        for ch in text
    )


def _any(names: Sequence[str]) -> str:
    return "(" + "|".join(map(_pattern, names)) + ")"


def _at(directory: tuple[str, ...]) -> str:
    return "/" + "/".join(map(_pattern, directory))


def _regex(pattern: str) -> str:
    return f'(regex #"{pattern}")'


def _except(match: str, exceptions: Sequence[str]) -> str:
    if not exceptions:
        return match
    return f"(require-all {match} (require-not (require-any {' '.join(exceptions)})))"


def _directory_matches(homes: CredentialHomes) -> list[str]:
    places = [(_at(directory), directory) for directory in ((".ssh",), *CREDENTIAL_DIRECTORIES)]
    places.extend((f"^{_pattern(str(place))}", directory) for place, directory in homes.directories)
    rules = []
    for at, directory in places:
        top, exceptions = directory[-1], []
        if directory == (".ssh",):
            exceptions = [_regex(f"{at}/{_any(SSH_PUBLIC)}$"), _regex(f"{at}/.*{_pattern('.pub')}$")]
        if top in DIRECTORY_EXCEPTIONS:
            exceptions.append(_regex(f"{at}/{_any(DIRECTORY_EXCEPTIONS[top])}$"))
        if top in SUBDIRECTORY_EXCEPTIONS:
            exceptions.append(_regex(f"{at}/{_pattern(SUBDIRECTORY_EXCEPTIONS[top])}(/|$)"))
        rules.append(_except(_regex(at + "(/|$)"), exceptions))
    return rules


def _file_matches(homes: CredentialHomes) -> list[str]:
    public = [_regex(f"/{_any(PUBLIC_CERTIFICATES)}$")]
    public += [_regex(f"{_at(directory)}/{_pattern(name)}$") for directory, name in SYSTEM_CERTIFICATES]
    return [
        _regex(f"/{_pattern('.env')}([.][^/]*)?$"),
        # One rule for each name: a Seatbelt string holds at most 1023 characters.
        *(_regex(f"/{_pattern(name)}$") for name in NAMES),
        _except(_regex(f"/[^/]+[.]{_any(KEY_EXTENSIONS)}$"), public),
        *(_regex(f"{_at(directory)}/{_pattern(name)}$") for directory, name in DIRECTORY_FILES),
        *(_regex(f"^{_pattern(str(file))}$") for file in homes.files),
    ]


def seatbelt_directory_rules(homes: CredentialHomes = USUAL_HOMES) -> str:
    """Deny the credential directories, wherever they are, except their public files."""
    return "(deny file-read*\n  " + "\n  ".join(_directory_matches(homes)) + ")\n"


def seatbelt_file_rules(homes: CredentialHomes = USUAL_HOMES) -> str:
    """Deny the contents of credential files by name. Their size and dates stay visible to ``git status``."""
    return "(deny file-read-data file-read-xattr\n  " + "\n  ".join(_file_matches(homes)) + ")\n"


def seatbelt_rename_rules(homes: CredentialHomes = USUAL_HOMES) -> str:
    """Keep every credential file under its name: renamed, it would match no read rule.

    Seatbelt has one permission for a rename and a removal, so neither works. Place this after the
    rules that allow writes.
    """
    above = [f"{_at(directory)}$" for directory in _parents()]
    above += [f"^{_pattern(str(place))}$" for item in (*(place for place, _ in homes.directories), *homes.files)
              for place in item.parents if len(place.parts) > 1]
    dir_and_parent_rules = [*_directory_matches(homes), *map(_regex, dict.fromkeys(above))]
    file_rules = _file_matches(homes)
    packages = _regex(f"/{_any(PACKAGE_FOLDERS)}/")
    unlink_rules = [*dir_and_parent_rules, *(_except(rule, [packages]) for rule in file_rules)]
    link_rules = [*dir_and_parent_rules, *file_rules]
    return (
        "(deny file-write-unlink\n  " + "\n  ".join(unlink_rules) + ")\n"
        "(deny file-link\n  " + "\n  ".join(link_rules) + ")\n"
    )
