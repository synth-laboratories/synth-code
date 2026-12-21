"""The local companion for an explicitly selected, owner-controlled session."""

from ..edition import BUILD_EDITION, Edition

# The exported client has no optional context modules. This is a build
# property, never a preference, environment variable or runtime capability.
SOURCE_CONTEXT = BUILD_EDITION is Edition.BETA
CONTEXT_OPERATIONS = (
    "intent", "intent-edit", "intent-choice", "priority", "priority-edit", "priority-prompt",
    "guidance-preview", "guidance-permit", "guidance-withdraw",
)
