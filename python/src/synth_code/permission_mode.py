"""Workspace permission modes the owner can pick for the core agent."""

from __future__ import annotations

from enum import Enum

from .edition import Edition, auto_approve_available

__all__ = ["PermissionMode", "available", "current"]


class PermissionMode(Enum):
    """Closed set of workspace permission modes; the value is the profile wire spelling."""

    MANUAL = "manual"
    YOLO = "yolo"

    @property
    def label(self) -> str:
        return _LABELS[self]

    @property
    def title(self) -> str:
        return _TITLES[self]

    @classmethod
    def parse(cls, spelling: str) -> PermissionMode:
        try:
            return cls(spelling)
        except ValueError as error:
            raise ValueError("Usage: /permissions [manual|yolo]") from error


_TITLES = {PermissionMode.MANUAL: "Manual", PermissionMode.YOLO: "YOLO"}
_LABELS = {
    PermissionMode.MANUAL: "Manual · Approve proposed file edits",
    PermissionMode.YOLO: "YOLO · Write, run, send and spend without asking",
}


def available(edition: Edition) -> tuple[PermissionMode, ...]:
    """Modes EDITION offers; editions without auto-approve never offer YOLO."""
    if auto_approve_available(edition):
        return tuple(PermissionMode)
    return (PermissionMode.MANUAL,)


def current(profile: dict) -> PermissionMode:
    """The profile's mode; an absent `permissions` field is the Manual default."""
    return PermissionMode(profile.get("permissions", PermissionMode.MANUAL.value))
