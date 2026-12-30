"""Every bound Index Lite applies, in one place."""

from __future__ import annotations

__all__ = [
    "CANDIDATES_MAX",
    "CHECKPOINT_BYTES",
    "CLOSEST_MAX",
    "FILE_BYTES_MAX",
    "LABEL_CHARS_MAX",
    "LABEL_REACH",
    "LOOKS_MAX",
    "OPEN_CHARS",
    "PASSAGE_CHARS",
    "PASSAGE_CHARS_MAX",
    "QUERY_CHARS_MAX",
    "QUERY_TERMS_MAX",
    "QUOTE_LETTERS_MIN",
    "MERGE_RANK",
    "READ_PASSAGES_MAX",
    "READ_PER_DOCUMENT_MAX",
    "REPLIES_MAX",
    "RESULTS_MAX",
    "RESULT_CHARS",
    "RESULT_SEEN",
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

# How far from an excerpt its label and its result can be, as in the hosted engine.
LABEL_REACH = 16384
LABEL_CHARS_MAX = 60
# How much of a result is shown beside an idea, and how much an excerpt must show itself.
RESULT_CHARS = 300
RESULT_SEEN = 120

READ_PASSAGES_MAX = 20
# One document gives more only when the others leave room.
READ_PER_DOCUMENT_MAX = 2
# How far down a list still counts when lists are merged; 60 is the usual value.
MERGE_RANK = 60
# A second look reads other matches, also of other words, before the answer is null.
LOOKS_MAX = 2
CLOSEST_MAX = 3
# One reply, and one more when the first breaks a rule.
REPLIES_MAX = 2
# The fewest letters of a quote without a number. "the" or "of the" is in every passage and
# proves nothing. Letters, not words, because some scripts put no spaces between words.
QUOTE_LETTERS_MIN = 8

# Clients stop waiting after 15 seconds, so a first index of a large folder is saved
# in parts of this size and the next call continues it.
CHECKPOINT_BYTES = 8 * 2**20
