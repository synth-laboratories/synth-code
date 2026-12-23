"""Every bound Index Lite applies, in one place."""

from __future__ import annotations

__all__ = [
    "CANDIDATES_MAX",
    "CHECKPOINT_BYTES",
    "CLOSEST_MAX",
    "FILE_BYTES_MAX",
    "LOOKS_MAX",
    "OPEN_CHARS",
    "PASSAGE_CHARS",
    "PASSAGE_CHARS_MAX",
    "QUERY_CHARS_MAX",
    "QUERY_TERMS_MAX",
    "READ_PASSAGES_MAX",
    "READ_PER_DOCUMENT_MAX",
    "REPLIES_MAX",
    "RESULTS_MAX",
    "SKIPPED_EXAMPLES_MAX",
    "TOTAL_BYTES_MAX",
    "TRACES_MAX",
]

FILE_BYTES_MAX = 8 * 2**20
TOTAL_BYTES_MAX = 256 * 2**20
SKIPPED_EXAMPLES_MAX = 5
TRACES_MAX = 4096

# A passage ends at the first blank line after PASSAGE_CHARS.
PASSAGE_CHARS = 1200
PASSAGE_CHARS_MAX = 2400

QUERY_CHARS_MAX = 1024
QUERY_TERMS_MAX = 32
CANDIDATES_MAX = 512
RESULTS_MAX = 20
OPEN_CHARS = 8192

READ_PASSAGES_MAX = 20
READ_PER_DOCUMENT_MAX = 5
# A second look searches for other words before the answer is null.
LOOKS_MAX = 2
CLOSEST_MAX = 3
# One reply, and one more when the first breaks a rule.
REPLIES_MAX = 2

# Clients stop waiting after 15 seconds, so a first index of a large folder is saved
# in parts of this size and the next call continues it.
CHECKPOINT_BYTES = 8 * 2**20
