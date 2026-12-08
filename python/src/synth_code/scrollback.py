"""Print the attached conversation after curses has restored the main screen."""

from heapq import merge

from .cells import graphemes, sanitize_text
from .conversation import conversation_rows
from .terminal_journal import JOURNAL_ERRORS


class Scrollback:
    def __init__(self):
        self.journal = None

    def capture(self, journal, commands, width):
        self.journal = journal
        self.commands = commands
        self.width = width

    def write(self, stream):
        journal = self.journal
        if journal is None:
            return
        # Finish paging the same pinned snapshot used by the viewer. New events
        # after detach belong to the next attach and must not leak into this one.
        events_by_seq = {event["seq"]: event for event in journal.timeline}
        before = journal.history_before
        try:
            while before is not None:
                page = journal.client.history_page(at=journal.history_at, before=before)
                history, _ = page
                if history["cursor"] != journal.history_at:
                    raise ValueError("history_cursor_changed")
                next_before = history.get("before")
                if next_before is not None and next_before >= before:
                    raise ValueError("history_cursor_did_not_advance")
                anchors = {block["seq"]: block for block in history["transcript"]}
                for event in history["rows"]:
                    seq = event["seq"]
                    if seq in events_by_seq:
                        continue
                    if seq in anchors:
                        event = {**event, "history_change": {
                            "cursor": seq, "display": True, "upsert": anchors[seq],
                        }}
                    events_by_seq[seq] = event
                before = next_before
        except JOURNAL_ERRORS:
            stream.write("Earlier transcript unavailable\n")
        timeline = (events_by_seq[seq] for seq in sorted(events_by_seq))
        events = merge(timeline, self.commands, key=lambda event: event["seq"])
        rows = conversation_rows(events, self.width, core_only=True, live_transcript=journal.live.transcript)
        for _, value in rows:
            line = value if isinstance(value, str) else "".join(segment.text for segment in value)
            stream.write("".join(cluster for cluster, _ in graphemes(sanitize_text(line))).rstrip() + "\n")
