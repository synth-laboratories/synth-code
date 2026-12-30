"""Whether swarms are offered: the one switch for the command line, the app, the runtime and the agents.

The runtime reads the last line of this file when it is built (`src/swarms.rs`), so it needs a new build to follow.
"""

from typing import Final

__all__ = ("SWARMS_OFFERED",)

SWARMS_OFFERED: Final = False
