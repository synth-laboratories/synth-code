"""Where a person's provider keys lie, where each may be sent, and which of them agents may use.

One folder is in force: the one that is named, or else XDG's, or else the usual one. Every program uses that folder and
no other. Saving, replacing, switching and settings change it alone. `delete_key` alone deletes a key, in the places
that the person was shown.

The usual one is the installed app's folder once it exists, and before that the default one. So a key of the default one
is carried over, once, when the app's folder has none (`folder_to_read`).

Beside a key lies its place: the address it was given for, and how it is sent. A key whose place is not known is not
used.

A permission is a grant in one file at a fixed place below the person's home. It names the folder, the provider and the
place of the key. Off ends every grant of the provider in it, so a folder that is away brings none back. No grant that
fits: no use.

A keyed digest ties a place and a grant to the stored key: HMAC-SHA256 over their names and a random salt, with the key
as the HMAC key. So neither file reveals a key, nobody makes one without the key, and one that was changed fits no key.
"""

from __future__ import annotations

import fcntl
import hmac
import json
import os
import secrets
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Final

from . import notebook_project
from .known_notebooks import grants_file, installed_owner, notebook_places
from .limits import LIMITS
from .notebook_lock import let_go
from .notebook_project import ProjectError
from .notebook_runtime import RuntimeConfigError, default_owner_dir, ensure_private_dir, host_home

__all__ = (
    "GrantLimitError",
    "allow_use",
    "allowed",
    "carried_from",
    "delete_here",
    "delete_key",
    "end_every_use",
    "end_use",
    "folder_in_force",
    "folder_to_read",
    "granted_in",
    "grants_are_readable",
    "is_linked",
    "keep_place",
    "key_folders",
    "key_places",
    "old_word",
    "place_of_key",
    "put_key",
    "shown",
    "stands_alone",
    "take_over",
    "use_had_ended",
)

_GRANTS: Final = "synth.agent-key-grants.v1", "grants"
_PLACES: Final = "synth.provider-key-places.v1", "places"
_NAMED: Final = "SYNTH_NOTEBOOK_STATE"
_DATA: Final = "XDG_DATA_HOME"
# The parts of a usual folder that are Synth Code's own. A person may link what lies above them.
_OWN_ROOTS: Final = ("Synth Code", "synth-code")


def _same(one: Path, other: Path) -> bool:
    """Whether both are one folder, by whatever way it is reached."""
    try:
        return os.path.samestat(os.stat(one), os.stat(other))
    except OSError:
        return os.path.realpath(one) == os.path.realpath(other)


def _among(folder: Path, folders: Iterable[Path]) -> bool:
    return any(_same(folder, other) for other in folders)


def _placed(path: Path) -> Path:
    """PATH without the links above Synth Code's own part. One inside that part stays, for `is_linked`."""
    parts = path.parts
    own = next((at for at in range(len(parts) - 1, 0, -1) if parts[at] in _OWN_ROOTS), len(parts) - 1)
    return Path(os.path.realpath(Path(*parts[:own])), *parts[own:])


def _keys_in(folder: Path) -> Path:
    from .notebook_provider_registry import SECRETS_DIR

    return folder / SECRETS_DIR


def is_linked(folder: Path) -> bool:
    """Whether FOLDER, or the folder of the keys in it, is a link. Nothing is read, written or deleted behind one."""
    return os.path.realpath(folder) != str(folder) or os.path.islink(_keys_in(folder))


def shown(folder: Path) -> str:
    """The place of the keys in FOLDER, as a person reads it."""
    home, place = host_home(), _keys_in(folder)
    return f"~/{place.relative_to(home)}" if place.is_relative_to(home) else str(place)


def _usual() -> tuple[Path, Path]:
    """The installed app's folder and the default one, whatever a variable says."""
    return _placed(installed_owner(host_home(), {})), _placed(default_owner_dir())


def folder_in_force() -> Path:
    """The one folder that a change goes to."""
    if named := os.environ.get(_NAMED):
        return _placed(Path(os.path.abspath(named)))
    if os.environ.get(_DATA):
        return _placed(installed_owner(host_home(), os.environ))
    installed, default = _usual()
    return installed if os.path.isdir(installed) else default


def stands_alone(folder: Path) -> bool:
    """Whether FOLDER is one that somebody named, as for a trial."""
    return not _among(folder, _usual())


def key_folders(owner: Path | None = None) -> tuple[Path, ...]:
    """Every folder that Synth Code knows of here, OWNER or the one in force first."""
    found: list[Path] = []
    for folder in (folder_in_force() if owner is None else owner, *_usual(),
                   *map(_placed, notebook_places(host_home(), os.environ).owners),
                   *(Path(grant.folder) for grant in _read_grants() or ())):
        if os.path.lexists(folder) and not _among(folder, found):
            found.append(folder)
    return tuple(found)


# What is tied to a key.

@dataclass(frozen=True, slots=True)
class _Tie:
    """A place of a key, and in a grant also the folder that holds it."""

    folder: str
    provider: str
    address: str
    auth: str
    header: str
    salt: str
    tie: str

    def __post_init__(self) -> None:
        for value in asdict(self).values():
            if not isinstance(value, str) or "\0" in value:
                raise ValueError("it holds words only")
            value.encode()

    def fits(self, secret: str) -> bool:
        names = self.folder, self.provider, self.address, self.auth, self.header, self.salt
        return hmac.compare_digest(self.tie.encode(), _digest(secret, *names).encode())


def _digest(secret: str, *names: str) -> str:
    return hmac.new(secret.encode(), json.dumps(names).encode(), "sha256").hexdigest()


def _tied(secret: str, folder: Path | None, provider: str, place: Sequence[object]) -> _Tie:
    names = ("" if folder is None else os.path.realpath(folder), provider, *_words(place), secrets.token_hex(16))
    return _Tie(*names, tie=_digest(secret, *names))


def _words(place: Sequence[object]) -> tuple[str, ...]:
    return tuple(str(part or "") for part in place)


def _read_ties(path: Path, kind: tuple[str, str]) -> list[_Tie] | None:
    """None for a file that is damaged, or that others can change."""
    from .notebook_provider_registry import _read_private_file

    text, fault = _read_private_file(path, LIMITS.notebook_key_grants_bytes_max)
    if fault == "missing":
        return []
    schema, name = kind
    try:
        record = json.loads(text or "")
        return [_Tie(**tie) for tie in record[name]] if record["schema"] == schema else None
    except (ValueError, TypeError, KeyError, RecursionError):
        return None


def _write_ties(directory: int, name: str, kind: tuple[str, str], ties: Iterable[_Tie]) -> None:
    schema, member = kind
    text = json.dumps({"schema": schema, member: [asdict(tie) for tie in ties]}, indent=1)
    notebook_project._write(directory, name, text.encode())


def _place_path(folder: Path, provider: str) -> Path:
    return _keys_in(folder) / f"{provider}.place"


def place_of_key(folder: Path, provider: str, secret: str, older: Sequence[object] | None) -> list[str] | None:
    """The address that SECRET, the key in FOLDER, was given for, and how it is sent. None: nobody knows.

    OLDER is what the record of the provider says. It counts for a key that an earlier version stored, with no place.
    """
    ties = _read_ties(_place_path(folder, provider), _PLACES)
    if ties is None:
        return None
    for tie in ties:
        if tie.provider == provider and tie.fits(secret):
            return [tie.address, tie.auth, tie.header]
    return None if older is None else list(_words(older))


def keep_place(folder: Path, provider: str, secret: str, place: Sequence[object]) -> None:
    """Write PLACE beside the key that an earlier version stored."""
    if place_of_key(folder, provider, secret, None) == list(_words(place)):
        return
    directory = os.open(_keys_in(folder), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _write_ties(directory, _place_path(folder, provider).name, _PLACES, [_tied(secret, None, provider, place)])
    finally:
        os.close(directory)


# Grants.

class GrantLimitError(ValueError):
    """The file holds as many grants as it may, each for a key that is there. No grant is dropped in silence."""


def _grants_path() -> Path:
    return _placed(grants_file(host_home()))


def _read_grants() -> list[_Tie] | None:
    path = _grants_path()
    with suppress(OSError):
        if path.lstat().st_size == 0:  # What Off leaves on a full disk.
            return []
    return _read_ties(path, _GRANTS)


def grants_are_readable() -> bool:
    return _read_grants() is not None


def _change_grants(change: Callable[[list[_Tie]], list[_Tie]], *, only_first: bool = False) -> None:
    from .notebook_provider_registry import ProviderRegistryError, _holds_key

    path = _grants_path()
    try:
        directory = os.open(ensure_private_dir(path.parent), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(directory, fcntl.LOCK_EX)
            if only_first and os.path.lexists(path):
                return
            grants = change(_read_grants() or [])
            if len(grants) > LIMITS.notebook_key_grants_max:
                grants = [grant for grant in grants if _holds_key(Path(grant.folder), grant.provider)]
            if len(grants) > LIMITS.notebook_key_grants_max:
                raise GrantLimitError(f"agents may use {len(grants) - 1} keys already; turn one off first")
            _write_ties(directory, path.name, _GRANTS, grants)
        finally:
            let_go(directory)
    except (OSError, ProjectError, RuntimeConfigError, GrantLimitError) as error:
        raise ProviderRegistryError("agent_use_not_written", str(error)) from error


def allowed(folder: Path, provider: str, place: Sequence[object], secret: str) -> bool:
    """Whether the person lets agents use SECRET, the key in FOLDER, at PLACE."""
    names = provider, *_words(place)
    return any((grant.provider, grant.address, grant.auth, grant.header) == names and _same(Path(grant.folder), folder)
               and grant.fits(secret) for grant in _read_grants() or ())


def allow_use(folder: Path, provider: str, place: Sequence[object], secret: str) -> None:
    grant = _tied(secret, folder, provider, place)
    _change_grants(lambda grants: [*(old for old in grants if not _is_for(old, folder, provider)), grant])


def _is_for(grant: _Tie, folder: Path, provider: str) -> bool:
    return grant.provider == provider and _same(Path(grant.folder), folder)


def granted_in(provider: str) -> list[str]:
    """The places of the keys that agents may use for PROVIDER."""
    return [shown(Path(grant.folder)) for grant in _read_grants() or () if grant.provider == provider]


def old_word(folder: Path, provider: str) -> Path:
    """Where an earlier version kept the permission: beside the key. `take_over` reads it once."""
    return _keys_in(folder) / f"{provider}.agents"


def use_had_ended(folder: Path, provider: str) -> bool:
    """Whether a list of an earlier version, in any folder, says that the word in FOLDER ended, or cannot be read."""
    from .notebook_provider_registry import _read_private_file

    for other in key_folders(folder):
        text, fault = _read_private_file(old_word(other, provider).with_suffix(".ended"))
        if fault == "missing":
            continue
        try:
            if any(_same(Path(name), folder) for name in json.loads(text or "")):
                return True
        except (ValueError, TypeError, RecursionError):
            return True
    return False


def take_over(found: Sequence[tuple[Path, str, Sequence[object], str]]) -> None:
    """The permissions of an earlier version. Once: as soon as the file exists, no old word counts any more."""
    _change_grants(lambda _: [_tied(secret, folder, provider, place) for folder, provider, place, secret in found],
                   only_first=True)


def end_use(folder: Path, provider: str, secret: str | None = None) -> None:
    """Agents lose the key in FOLDER, and SECRET under any other name that the folder had."""
    if os.path.lexists(_grants_path()) or os.path.lexists(old_word(folder, provider)):
        _end(lambda grant: _is_for(grant, folder, provider)
             or (secret is not None and grant.provider == provider and grant.fits(secret)))


def end_every_use(provider: str) -> None:
    """The person's Off: no key of PROVIDER is used by agents, whatever folder holds it and wherever that is now."""
    _end(lambda grant: grant.provider == provider)


def _end(ends: Callable[[_Tie], bool]) -> None:
    from .notebook_provider_registry import ProviderRegistryError

    try:
        _change_grants(lambda grants: [grant for grant in grants if not ends(grant)])
    except ProviderRegistryError as error:
        # As on a full disk. An empty file grants nothing.
        try:
            os.close(os.open(_grants_path(), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600))
        except OSError:
            raise error from None


# Keys.

def put_key(owner: Path, provider: str, text: bytes, place: Sequence[object],
            write_record: Callable[[], None] | None = None, set_use: Callable[[], None] | None = None) -> None:
    """Write TEXT beside the stored key, read it back, and only then let it take the place. PLACE is where it is sent.

    WRITE_RECORD comes before the change too. So whatever fails, the stored key is still there, with its own place.
    SET_USE says who may use the new key. Without it nobody does: another key is switched on for agents again.
    """
    from .notebook_provider_registry import ProviderRegistryError

    try:
        _put_key(owner, provider, text, place, write_record or (lambda: None),
                 set_use or (lambda: end_use(owner, provider)))
    except (OSError, ProjectError) as error:
        raise ProviderRegistryError("key_not_written", f"{provider}: {error}") from error


def _put_key(owner: Path, provider: str, text: bytes, place: Sequence[object],
             write_record: Callable[[], None], set_use: Callable[[], None]) -> None:
    from .notebook_provider_registry import ProviderRegistryError, _read_private_file

    if is_linked(owner):
        raise ProviderRegistryError("symlink_escape", "the folder of the keys must not be a link")
    # A command of an agent opens no file with this ending.
    path, new = _keys_in(owner) / f"{provider}.key", f".{provider}.new.key"
    path.parent.mkdir(mode=0o700, exist_ok=True)
    os.chmod(path.parent, 0o700)
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for left in _leftovers(owner, provider):
            left.unlink()
        notebook_project._write(directory, new, text)
        if notebook_project._read(directory, new) != text:
            raise ProviderRegistryError("write_verification_failed", "secret readback mismatch")
        old = (_read_private_file(path)[0] or "").strip()
        places = [tie for tie in _read_ties(_place_path(owner, provider), _PLACES) or () if old and tie.fits(old)]
        _write_ties(directory, _place_path(owner, provider).name, _PLACES,
                    [*places, _tied(text.decode().strip(), None, provider, place)])
        write_record()
        set_use()
        os.replace(new, path.name, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        with suppress(OSError):
            os.unlink(new, dir_fd=directory)
        os.close(directory)


def _leftovers(folder: Path, provider: str) -> list[Path]:
    """What a save that was killed left beside the key: files that hold a key too. A key's own name has one dot."""
    try:
        return [path for path in _keys_in(folder).iterdir()
                if path.name.count(".") > 1 and {provider, "key"} <= set(path.name.split("."))]
    except OSError:
        return []


def _address_in(folder: Path, provider: str) -> str | None:
    """Where the key of PROVIDER in FOLDER goes. None where no record says it."""
    from .notebook_provider_registry import ProviderProfile, _read_record, _read_store

    try:
        directory = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            profile = _read_record(provider, _read_store(directory)["providers"].get(provider))
        finally:
            os.close(directory)
    except (OSError, ValueError, ProjectError):
        return None
    return profile.base_url if isinstance(profile, ProviderProfile) else None


def _holding(owner: Path, provider: str) -> list[Path]:
    """The folders that hold a key of PROVIDER, OWNER first. One that cannot be looked into counts. Another address
    under the same name is another account."""
    from .notebook_provider_registry import _holds_key

    own = _address_in(owner, provider)
    return [folder for folder in ((owner,) if stands_alone(owner) else key_folders(owner))
            if (_holds_key(folder, provider) or _leftovers(folder, provider))
            and (folder == owner or not own or _address_in(folder, provider) in (None, own))]


def key_places(owner: Path, provider: str) -> list[str]:
    """What a person is shown before a key is deleted."""
    return [shown(folder) for folder in _holding(owner, provider)]


def delete_key(owner: Path, provider: str, places: Iterable[str] | None = None) -> tuple[bool, list[str]]:
    """Delete the key in OWNER, or in the PLACES that the person was shown. Whether there was one, and where
    one remains. A save in one of these folders is over before, or starts after. The caller holds none of their locks.
    """
    from .notebook_provider_registry import private_owner

    private_owner(owner)
    chosen = [owner] if places is None else [one for one in _holding(owner, provider) if shown(one) in places]
    with _locked(chosen):
        found = [delete_here(folder, provider) for folder in chosen]
    return any(found), key_places(owner, provider)


@contextmanager
def _locked(chosen: Iterable[Path]) -> Iterator[None]:
    """All folders of CHOSEN for one program alone, taken in one order by every program. One that is not private, or
    gone, has no lock: no save goes there either."""
    from .notebook_provider_registry import ProviderRegistryError, private_owner

    held: list[int] = []
    try:
        for folder in sorted(set(chosen)):
            with suppress(OSError, ProviderRegistryError):
                held.append(os.open(private_owner(folder), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW))
                fcntl.flock(held[-1], fcntl.LOCK_EX)
        yield
    finally:
        for descriptor in reversed(held):
            let_go(descriptor)


def delete_here(folder: Path, provider: str) -> bool:
    """Delete the key in FOLDER, whose lock the caller holds, and say whether there was one. None behind a link goes."""
    from .notebook_provider_registry import _read_private_file

    path = _keys_in(folder) / f"{provider}.key"
    secret, _ = (None, "") if is_linked(folder) else _read_private_file(path)
    end_use(folder, provider, (secret or "").strip() or None)
    if is_linked(folder) or path.is_symlink():
        return False
    app, default = _usual()
    if folder == app and _may_hold(default, provider):
        _mark_carried(app, provider)  # Before the key goes, so that no other one follows it.
    files = [*_leftovers(folder, provider), *([path] if path.exists() else [])]
    for one in files:
        with suppress(OSError):
            one.unlink(missing_ok=True)
    if not path.exists():
        with suppress(OSError):
            _place_path(folder, provider).unlink(missing_ok=True)
    return bool(files)


# From the default folder to the installed app's.

def _may_hold(folder: Path, provider: str) -> bool:
    from .notebook_provider_registry import _holds_key

    return _holds_key(folder, provider)


def _carried(app: Path, provider: str) -> Path:
    """Says that nothing is carried to APP any more: it was done, or the person deleted the key there."""
    return _keys_in(app) / f"{provider}.carried"


def _mark_carried(app: Path, provider: str) -> None:
    with suppress(OSError):
        os.close(os.open(_carried(app, provider), os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600))


def carried_from(provider: str) -> Path | None:
    """The default folder, if its key of PROVIDER is still to be carried to the installed app's folder.

    Only between these two of one home, and only while no variable names a folder.
    """
    app, default = _usual()
    if (os.environ.get(_NAMED) or os.environ.get(_DATA) or not os.path.isdir(app) or _same(app, default)
            or is_linked(app) or is_linked(default) or _may_hold(app, provider)
            or os.path.lexists(_carried(app, provider)) or not _may_hold(default, provider)):
        return None
    return default


def folder_to_read(provider: str, owner: Path | None = None) -> Path:
    """OWNER, or the folder in force. If that is the installed app's folder and it has no key of PROVIDER, the key, its
    place and its use are copied there from the default folder first. The old one stays as it is. If it cannot be done
    now, the next look does it."""
    from .notebook_provider_registry import ProviderRegistryError

    folder = folder_in_force()
    if (owner is not None and owner != folder) or carried_from(provider) is None:
        return owner or folder
    app, default = _usual()
    with suppress(OSError, ProjectError, ProviderRegistryError), _locked((app, default)):
        if carried_from(provider) is not None:  # Another program may have done it.
            _carry(default, app, provider)
    return folder


def _carry(default: Path, app: Path, provider: str) -> None:
    from . import notebook_provider_registry as registry

    source = os.open(registry.private_owner(default), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        records = registry._read_store(source)["providers"]
    finally:
        os.close(source)
    record = registry._read_record(provider, records.get(provider))
    secret = (registry._read_private_file(registry._secret_file_path(default, provider))[0] or "").strip()
    if not secret or not isinstance(record, registry.ProviderProfile) or not record.enabled:
        return
    place = registry._key_place(record.to_dict()) or ()
    if registry._key_address(default, provider, records[provider], secret) != place:
        return
    directory = os.open(registry.private_owner(app), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        store = registry._read_store(directory)
        if provider in store["providers"]:
            own = registry._read_record(provider, store["providers"][provider])
            if not isinstance(own, registry.ProviderProfile) or registry._key_place(own.to_dict()) != place:
                return  # Another account under the same name.
        elif len(store["providers"]) >= registry._MAX_PROVIDERS:
            return

        def write_record() -> None:
            if provider not in store["providers"]:
                store["providers"][provider] = records[provider]
                registry._write_store_verified(directory, store)

        put_key(app, provider, secret.encode() + b"\n", place, write_record,
                lambda: _carry_use(default, app, provider, place, secret))
        _mark_carried(app, provider)
    finally:
        os.close(directory)


def _carry_use(default: Path, app: Path, provider: str, place: Sequence[object], secret: str) -> None:
    """The key in APP may be used if the one in DEFAULT may be when this is written. So an Off is before or after."""
    def change(grants: list[_Tie]) -> list[_Tie]:
        kept = [grant for grant in grants if not _is_for(grant, app, provider)]
        on = any(_is_for(grant, default, provider) and grant.fits(secret) for grant in kept)
        return [*kept, _tied(secret, app, provider, place)] if on else kept

    if granted_in(provider):
        _change_grants(change)
