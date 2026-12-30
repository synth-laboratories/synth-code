"""Push one branch that the person allowed (SUB-1527).

The commits are copied to a private repository, checked there and sent from there. The remote takes them only while
its branch is still where the card said, so a second try cannot do anything else than the first.
"""

from __future__ import annotations

import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Final

from .limits import LIMITS
from .outside_claim import claim, first_time, over, withdraw
from .outside_write import GITHUB, Exact, NotKnown, Permission, Prepared, Write, WriteCode, WriteRefused
from .project_git import GitCode, GitRead, GitRefused, Outgoing, Remote, opened, outgoing
from .share_check import Piece, check_content

__all__ = ("apply", "look", "prepare")

_SHORT: Final = 9
_WORKFLOWS: Final = (".github/workflows/", ".github/actions/")


def _remote(write: Write, permission: Permission) -> Remote:
    url = f"{permission.git}/{write.repo}.git"
    return Remote(url, permission.key if url.startswith("https:") else None)


@contextmanager
def _taken(write: Write, permission: Permission) -> Iterator[tuple[Outgoing, str]]:
    """The commits of the project's branch as it is now, in a repository of our own."""
    seconds = LIMITS.outside_write_git_seconds
    with opened(permission.rule.project) as project, outgoing(seconds) as out:
        found = project.read(GitRead.COMMIT, f"refs/heads/{write.branch}^{{commit}}", seconds=seconds, bytes_max=_ID_BYTES)
        if found.status:
            raise WriteRefused(WriteCode.INVALID, f"This project has no branch {write.branch}")
        commit = found.output.decode("ascii").strip()
        out.take(project, commit)
        yield out, commit


_ID_BYTES: Final = 65  # one commit id of either kind, and the end of the line


def _checked(out: Outgoing, write: Write, commit: str, branches: dict[str, str], permission: Permission) -> tuple[list[str], list[str]]:
    """The new commits and the files they touch, after every line that they add was looked at."""
    before = branches.get(write.branch)
    if before == commit:
        raise WriteRefused(WriteCode.NOTHING_NEW, f"{write.repo} has this commit on {write.branch} already")
    if before is not None and not (out.has(before) and out.follows(commit, before)):
        raise WriteRefused(WriteCode.BEHIND, f"{write.branch} on {write.repo} has commits that this project's branch does not have. "
                                             "Bring them in first")
    known, bytes_max = tuple(branches.values()), LIMITS.outside_write_checked_bytes_max

    def log(*arguments: str) -> bytes:
        return out.log(*arguments, commit=commit, known=known, bytes_max=bytes_max)

    messages = log("--format=%h %B")
    patch = log("--format=", "-p", "--unified=0", "--text")
    check_content(permission.rule.project, (Piece("A commit message", messages), *_added(patch)))
    files = sorted({name.strip("\n") for name in log("--format=", "--name-only", "-z").decode("utf-8", "replace").split("\0")} - {""})
    rows = (line.partition(" ") for line in log("--format=%H %s").decode("utf-8", "replace").splitlines())
    return [f"{commit[:_SHORT]} {subject}" for commit, _, subject in rows], files


def _added(patch: bytes) -> Iterator[Piece]:
    """What each file of PATCH gets. A line that is taken away was on GitHub already or never goes there alone."""
    name, lines = "", []
    for line in patch.split(b"\n"):
        if line.startswith(b"+++ "):
            if lines:
                yield Piece(name, b"\n".join(lines))
            named = line.removeprefix(b"+++ ")
            name, lines = named.decode("utf-8", "replace").removeprefix("b/"), [named]
        elif line.startswith(b"+"):
            lines.append(line[1:])
    if lines:
        yield Piece(name, b"\n".join(lines))


def _some(rows: list[str]) -> list[str]:
    shown = LIMITS.outside_write_listed_max
    return [*(f"  {row}" for row in rows[:shown]), *([f"  and {len(rows) - shown:,} more"] if len(rows) > shown else [])]


def prepare(write: Write, permission: Permission) -> Prepared:
    """Raises WriteRefused, KeyRefused, ShareRefused or GitRefused."""
    permission.rule.may_write(GITHUB)
    with _taken(write, permission) as (out, commit):
        branches = out.branches(_remote(write, permission))
        commits, files = _checked(out, write, commit, branches, permission)
    before = branches.get(write.branch)
    count = f"{len(commits):,} {'commit' if len(commits) == 1 else 'commits'}"
    risky = ["Changes what GitHub runs by itself · .github"] if any(name.startswith(_WORKFLOWS) for name in files) else []
    return Prepared(
        Exact(write, secrets.token_hex(16), commit, before), f"Push {count} to {write.repo}?",
        (f"Where · {write.repo} on GitHub · branch {write.branch} · {'new' if before is None else f'now at {before[:_SHORT]}'}",
         f"Commit · {commit}", *risky, f"Commits · {len(commits):,}", *_some(commits), f"Files · {len(files):,}", *_some(files),
         "Who can read the repository can read this. It cannot be called back"))


def apply(exact: Exact, permission: Permission) -> str:
    """Push exactly what the person allowed. Raises what :func:`prepare` raises, and NotKnown."""
    write = exact.write
    permission.rule.may_write(GITHUB)
    with _taken(write, permission) as (out, commit):
        if commit != exact.commit:
            raise WriteRefused(WriteCode.CHANGED, f"{write.branch} changed after the card was shown. Ask again")
        remote = _remote(write, permission)
        branches = out.branches(remote)
        if branches.get(write.branch) not in (exact.before, commit):
            raise WriteRefused(WriteCode.CHANGED, f"{write.branch} on {write.repo} moved after the card was shown. Ask again")
        if branches.get(write.branch) == commit:
            return _told(exact)
        first_time(permission.claims, exact.mark)
        _checked(out, write, commit, branches, permission)
        permission.rule.write(GITHUB, f"push · {write.repo} · {write.branch}")
        claim(permission.claims, exact.mark)
        try:
            out.push(remote, write.branch, commit, exact.before)
        except GitRefused as refused:
            return _after(out, remote, exact, refused)
    return _told(exact)


def _after(out: Outgoing, remote: Remote, exact: Exact, refused: GitRefused) -> str:
    """Git did not say that it worked. The branch itself does."""
    try:
        now = out.branches(remote).get(exact.write.branch)
    except GitRefused as error:
        raise NotKnown(f"GitHub gave no answer · {error.code.value}") from error
    if now == exact.commit:
        return _told(exact)
    if refused.code is GitCode.EXITED:
        raise WriteRefused(WriteCode.REFUSED, f"GitHub did not take the push to {exact.write.branch}. The key may not be allowed to, "
                                              "or the branch is protected") from refused
    raise NotKnown("The push was cut off") from refused


def look(exact: Exact, permission: Permission) -> str:
    """How a push that was cut off ended. Raises WriteRefused when nothing arrived, and NotKnown."""
    if withdraw(permission.claims, exact.mark):
        raise WriteRefused(WriteCode.NOT_SENT, "It was cut off before anything was sent. Ask again")
    permission.rule.read(GITHUB)
    with outgoing(LIMITS.outside_write_look_seconds) as out:
        now = out.branches(_remote(exact.write, permission)).get(exact.write.branch)
    if now == exact.commit:
        return _told(exact)
    if now == exact.before and over(permission.claims, exact.mark):
        raise WriteRefused(WriteCode.NOT_SENT, "It was cut off, and the branch did not change. Ask again")
    raise NotKnown(f"Look at {exact.write.branch} on {exact.write.repo}")


def _told(exact: Exact) -> str:
    return f"Pushed {str(exact.commit)[:_SHORT]} to {exact.write.repo} · branch {exact.write.branch}"
