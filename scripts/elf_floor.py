"""Read the oldest glibc that Linux programs run on from the symbol versions in their files.

The dynamic loader refuses a program when one GLIBC_X.Y version that the file lists is missing,
also when only an optional (weak) symbol asks for it. So the newest listed version is the floor.
The reader needs no objdump: packages are also assembled on a Mac. Standard library only.

``scripts/elf_floor.py FILE …`` prints the floor of each program, and of every program inside a wheel.
"""

from __future__ import annotations

import argparse
import io
import re
import struct
import sys
import zipfile
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

ELF_MAGIC = b"\x7fELF"
ELF64_LITTLE_ENDIAN = b"\x02\x01"
MACHINE_X86_64 = 62
SECTION_DYNAMIC_SYMBOLS, SECTION_VERSION_NEEDS, SECTION_SYMBOL_VERSIONS = 11, 0x6FFFFFFE, 0x6FFFFFFF
VERSION_INDEX_MASK = 0x7FFF
SECTION = struct.Struct("<IIQQQQIIQQ")
SYMBOL = struct.Struct("<IBBHQQ")
VERSION_NEED = struct.Struct("<HHIII")
VERSION_AUX = struct.Struct("<IHHII")
GLIBC = "GLIBC_"
GLIBC_VERSION = re.compile(r"GLIBC_(\d+)\.(\d+)(?:\.\d+)?", re.ASCII)
MANYLINUX = re.compile(r"manylinux_(\d+)_(\d+)_x86_64", re.ASCII)
ARCHIVE_SUFFIXES = (".whl", ".zip")
ARCHIVE_DEPTH_MAX = 3
SYMBOLS_SHOWN = 6

Version = tuple[int, int]


class ElfFault(StrEnum):
    OTHER_KIND = "elf_not_x86_64"
    DAMAGED = "elf_damaged"
    VERSION_UNKNOWN = "elf_glibc_version_unknown"
    ARCHIVE_TOO_DEEP = "elf_archive_too_deep"
    NO_DYNAMIC_PROGRAM = "elf_no_dynamic_program"


class ElfRefused(ValueError):
    """Programs whose floor cannot be read, with the fault and what was found."""

    def __init__(self, code: ElfFault, cause: str):
        self.code, self.cause = code, cause
        super().__init__(f"{code}: {cause}")


@dataclass(frozen=True, slots=True)
class Floor:
    """The oldest glibc a set of programs runs on, with the program and the symbols that decide it."""

    version: Version
    program: str
    symbols: tuple[str, ...]

    @property
    def tag(self) -> str:
        return "manylinux_{}_{}_x86_64".format(*self.version)

    def __str__(self) -> str:
        shown = ", ".join(self.symbols[:SYMBOLS_SHOWN])
        return "{} needs glibc {}.{} for {}".format(self.program, *self.version, shown or "no named symbol")


def tag_version(tag: str) -> Version:
    """The glibc a manylinux tag names."""
    match = MANYLINUX.fullmatch(tag)
    if match is None:
        raise ElfRefused(ElfFault.VERSION_UNKNOWN, tag)
    return int(match[1]), int(match[2])


def _text(strings: bytes, offset: int) -> str:
    return strings[offset : strings.index(b"\0", offset)].decode("ascii")


def _version_needs(data: bytes, strings: bytes, count: int) -> Iterator[tuple[int, str]]:
    """Each version the program asks its libraries for, with the index its symbols use."""
    at = 0
    for _ in range(count):
        _, entries, _, first, following = VERSION_NEED.unpack_from(data, at)
        aux = at + first
        for _ in range(entries):
            _, _, index, name, next_aux = VERSION_AUX.unpack_from(data, aux)
            yield index, _text(strings, name)
            aux += next_aux
        at += following


def glibc_symbols(program: bytes) -> dict[Version, tuple[str, ...]]:
    """The glibc versions ``program`` asks for and the symbols it wants of each; empty for a static program."""
    if program[4:6] != ELF64_LITTLE_ENDIAN or program[18:20] != MACHINE_X86_64.to_bytes(2, "little"):
        raise ElfRefused(ElfFault.OTHER_KIND, f"header {program[:20].hex()}")
    try:
        return _glibc_symbols(program)
    except (struct.error, IndexError, ValueError) as error:
        if isinstance(error, ElfRefused):
            raise
        raise ElfRefused(ElfFault.DAMAGED, f"{type(error).__name__}: {error}") from error


def _glibc_symbols(program: bytes) -> dict[Version, tuple[str, ...]]:
    (table,) = struct.unpack_from("<Q", program, 40)
    size, count = struct.unpack_from("<HH", program, 58)
    sections = [SECTION.unpack_from(program, table + index * size) for index in range(count)]
    if not sections:
        raise ElfRefused(ElfFault.DAMAGED, "no section table")

    def body(section: tuple[int, ...]) -> bytes:
        offset, length = section[4], section[5]
        if offset + length > len(program):
            raise ElfRefused(ElfFault.DAMAGED, f"a section ends at {offset + length} of {len(program)} bytes")
        return program[offset : offset + length]

    needs: dict[int, Version] = {}
    wanted: dict[Version, list[str]] = {}
    for section in sections:
        if section[1] == SECTION_VERSION_NEEDS:
            for index, name in _version_needs(body(section), body(sections[section[6]]), section[7]):
                if name.startswith(GLIBC):
                    needs[index] = _version(name)
                    wanted.setdefault(needs[index], [])
    for section in sections:
        if section[1] == SECTION_SYMBOL_VERSIONS:
            symbols = sections[section[6]]
            if symbols[1] != SECTION_DYNAMIC_SYMBOLS:
                raise ElfRefused(ElfFault.DAMAGED, "the symbol versions name no symbol table")
            strings = body(sections[symbols[6]])
            indexes = struct.iter_unpack("<H", body(section))
            for (index,), symbol in zip(indexes, SYMBOL.iter_unpack(body(symbols)), strict=True):
                if (version := needs.get(index & VERSION_INDEX_MASK)) is not None:
                    wanted[version].append(_text(strings, symbol[0]))
    return {version: tuple(sorted(names)) for version, names in wanted.items()}


def _version(name: str) -> Version:
    """X.Y of GLIBC_X.Y. Any other GLIBC_ name, such as GLIBC_PRIVATE, promises no release it runs on."""
    match = GLIBC_VERSION.fullmatch(name)
    if match is None:
        raise ElfRefused(ElfFault.VERSION_UNKNOWN, name)
    return int(match[1]), int(match[2])


def programs(name: str, data: bytes, depth: int = 0) -> Iterator[tuple[str, bytes]]:
    """Every ELF file in ``data``: itself, or a member of the wheel or zip it is, at any level."""
    if data[:4] == ELF_MAGIC:
        yield name, data
    elif name.endswith(ARCHIVE_SUFFIXES):
        if depth == ARCHIVE_DEPTH_MAX:
            raise ElfRefused(ElfFault.ARCHIVE_TOO_DEEP, name)
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                for member in archive.namelist():
                    yield from programs(f"{name}!{member}", archive.read(member), depth + 1)
        except zipfile.BadZipFile as error:
            raise ElfRefused(ElfFault.DAMAGED, f"{name}: {error}") from error


def floors(files: Mapping[str, bytes]) -> Iterator[Floor]:
    """The floor of every dynamic program in ``files``, those inside wheels included."""
    for member, content in files.items():
        for name, program in programs(member, content):
            try:
                symbols = glibc_symbols(program)
            except ElfRefused as error:
                raise ElfRefused(error.code, f"{name}: {error.cause}") from error
            if symbols:
                version = max(symbols)
                yield Floor(version, name, symbols[version])


def floor(files: Mapping[str, bytes]) -> Floor:
    """The one floor of all programs in ``files``: the newest that any of them needs."""
    newest = max(floors(files), key=lambda item: item.version, default=None)
    if newest is None:
        raise ElfRefused(ElfFault.NO_DYNAMIC_PROGRAM, f"none in {len(files)} files")
    return newest


def main(paths: list[Path]) -> int:
    for path in paths:
        for item in floors({path.name: path.read_bytes()}):
            print(item)
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("files", nargs="+", type=Path)
    sys.exit(main(parser.parse_args().files))
