"""Apply the Temper plugin lifecycle at SDK activation boundaries."""

from enum import StrEnum

from .contracts import Lifecycle
from .lifecycle_generated import TRANSITIONS


class Action(StrEnum):
    VALIDATE = "validate"
    MOUNT = "mount"
    ACTIVATE = "activate"
    DEGRADE = "degrade"
    RECOVER = "recover"
    UNMOUNT = "unmount"


class TransitionRefused(ValueError):
    def __init__(self, phase: Lifecycle, action: Action) -> None:
        super().__init__(f"Plugin lifecycle refuses {action.value} from {phase.value}")
        self.phase = phase
        self.action = action


class PluginLifecycle:
    def __init__(self) -> None:
        self._phase = Lifecycle.DISCOVERED

    @property
    def phase(self) -> Lifecycle:
        return self._phase

    @property
    def serving(self) -> bool:
        return self._phase in (Lifecycle.ACTIVE, Lifecycle.DEGRADED)

    def permits(self, action: Action) -> bool:
        return (self._phase.value, action.value) in TRANSITIONS

    def advance(self, action: Action) -> None:
        target = TRANSITIONS.get((self._phase.value, action.value))
        if target is None:
            raise TransitionRefused(self._phase, action)
        self._phase = Lifecycle(target)

    def observe_health(self, *, degraded: bool) -> None:
        if degraded and self._phase is Lifecycle.ACTIVE:
            self.advance(Action.DEGRADE)
        elif not degraded and self._phase is Lifecycle.DEGRADED:
            self.advance(Action.RECOVER)
