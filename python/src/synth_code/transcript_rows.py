"""Incremental display rows with immutable prefixes published to the painter."""

from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from collections.abc import Mapping, Sequence
from copy import copy

from .activity_grouping import TURN_CALLS_PREFIX, AutoEffectRows, ToolRows, TurnReply, group_activity
from .render_types import Row
from .turn_speed import TurnSpeeds

ROW_CHUNK = 256
CHUNK_BRANCH = 16


def _chunk_at(node, stride, index):
    while stride > 1:
        branch, index = divmod(index, stride)
        node = node[branch]
        stride //= CHUNK_BRANCH
    return node[index]


def _put_chunk(node, stride, index, chunk):
    branch, rest = divmod(index, stride)
    if stride > 1:
        child = node[branch] if branch < len(node) else ()
        chunk = _put_chunk(child, stride // CHUNK_BRANCH, rest, chunk)
    return (*node[:branch], chunk, *node[branch + 1:])


def _take_chunks(node, stride, count):
    if count >= stride * len(node):
        return node
    branch, rest = divmod(count, stride)
    head = node[:branch]
    if not rest:
        return head
    return (*head, _take_chunks(node[branch], stride // CHUNK_BRANCH, rest))


class RowBuffer:
    """Keep complete row chunks immutable and fork only the changed path and tail."""

    def __init__(self):
        self._root = ()
        self._stride = 1
        self._tail: list[Row] = []
        self.length = 0

    def __len__(self):
        return self.length

    def __getitem__(self, index):
        if isinstance(index, slice):
            return [self[i] for i in range(*index.indices(self.length))]
        chunk, offset = divmod(index, ROW_CHUNK)
        tail = (self.length - len(self._tail)) // ROW_CHUNK
        if chunk == tail:
            return self._tail[offset]
        return _chunk_at(self._root, self._stride, chunk)[offset]

    def append(self, row: Row) -> None:
        if len(self._tail) == ROW_CHUNK:
            index = self.length // ROW_CHUNK - 1
            if index == CHUNK_BRANCH * self._stride:
                self._root = (self._root,)
                self._stride *= CHUNK_BRANCH
            self._root = _put_chunk(self._root, self._stride, index, tuple(self._tail))
            self._tail = []
        self._tail.append(row)
        self.length += 1

    def extend(self, rows):
        # Fill the tail a chunk-sized slice at a time: one C-level extend per chunk,
        # not a Python call per row (catch-up re-emits thousands of rows per frame).
        rows = rows if isinstance(rows, (list, tuple)) else list(rows)
        taken = 0
        count = len(rows)
        while taken < count:
            if len(self._tail) == ROW_CHUNK:
                self.append(rows[taken])
                taken += 1
                continue
            room = ROW_CHUNK - len(self._tail)
            piece = rows[taken:taken + room]
            self._tail.extend(piece)
            self.length += len(piece)
            taken += len(piece)

    def span(self, start, stop):
        """Rows `[start, stop)` as a list, copied a chunk slice at a time."""
        out = []
        root_rows = self.length - len(self._tail)
        while start < stop:
            if start >= root_rows:
                piece = self._tail[start - root_rows:stop - root_rows]
            else:
                chunk, offset = divmod(start, ROW_CHUNK)
                piece = _chunk_at(self._root, self._stride, chunk)[offset:offset + stop - start]
            out.extend(piece)
            start += len(piece)
        return out

    def prefix(self, length):
        result = RowBuffer()
        full = (length - 1) // ROW_CHUNK if length else 0
        remainder = length - full * ROW_CHUNK
        root_count = (self.length - len(self._tail)) // ROW_CHUNK
        if remainder:
            chunk = self._tail if full == root_count else _chunk_at(self._root, self._stride, full)
            result._tail = list(chunk[:remainder])
        result._stride = self._stride
        result._root = _take_chunks(self._root, self._stride, full)
        result.length = length
        return result


class RowPrefix(Sequence):
    """Keep a returned row span's length as later frames append to its backing rows."""

    def __init__(self, rows):
        self._rows = rows
        self._length = len(rows)

    def __len__(self):
        return self._length

    def __getitem__(self, index):
        if isinstance(index, slice):
            start, stop, step = index.indices(self._length)
            if step == 1:
                rows = self._rows
                return rows.span(start, stop) if isinstance(rows, RowBuffer) else rows[start:stop]
            return [self._rows[i] for i in range(start, stop, step)]
        if index < 0:
            index += self._length
        if not 0 <= index < self._length:
            raise IndexError(index)
        return self._rows[index]

    def __iter__(self):
        if isinstance(self._rows, RowBuffer):
            # A chunk slice at a time, not an indexed lookup per row.
            return iter(self._rows.span(0, self._length))
        return (self._rows[index] for index in range(self._length))

    def __eq__(self, other):
        if not isinstance(other, Sequence):
            return NotImplemented
        return len(self) == len(other) and all(a == b for a, b in zip(self, other, strict=True))


class Frame:
    """Checkpoints at block boundaries let a redraw reuse its unchanged prefix."""

    def __init__(self):
        self.width = None
        self.rows = RowBuffer()
        self.checkpoints = [(0, None)]
        self.blocks = []
        self.block_rows = {}
        self._anchors = []
        self.tool_rows = {}
        self.tools = {}
        self.children = defaultdict(set)
        self._tool_blocks = {}
        self._auto_effect_blocks: dict[int, AutoEffectRows] = {}
        self._reply_blocks: dict[int, TurnReply] = {}
        self.tool_revision = 0
        self._group_key = None
        self._group_overlay = None

    @property
    def count(self):
        return len(self.blocks)

    def rewind(self, start, row):
        if start == 0:
            # A full rebuild drops every record at once instead of popping per block.
            self.rows = RowBuffer()
            if self.tools or self._auto_effect_blocks or self._reply_blocks:
                self.tool_revision += 1
            self.blocks.clear()
            self.block_rows.clear()
            self._anchors.clear()
            self.tool_rows.clear()
            self.tools.clear()
            self.children.clear()
            self._tool_blocks.clear()
            self._auto_effect_blocks.clear()
            self._reply_blocks.clear()
            del self.checkpoints[1:]
            return
        if row < len(self.rows):
            self.rows = self.rows.prefix(row)
        for index in range(self.count - 1, start - 1, -1):
            sequence, key = self.blocks[index]
            span = self.block_rows.get(sequence)
            if span is not None and span[0] >= row:
                self.block_rows.pop(sequence)
                self._anchors.pop()
            if self._auto_effect_blocks.pop(index, None) is not None:
                self.tool_revision += 1
            if self._reply_blocks.pop(index, None) is not None:
                self.tool_revision += 1
            if key is not None:
                self.tool_rows.pop(key, None)
                anchor = self._tool_blocks.pop(index, None)
                tool = self.tools.pop(anchor, None)
                if tool is not None:
                    self.tool_revision += 1
                if tool is not None and tool.parent is not None:
                    children = self.children[tool.parent]
                    children.remove(tool.anchor)
                    if not children:
                        self.children.pop(tool.parent)
        del self.blocks[start:]
        del self.checkpoints[start + 1:]

    def detach(self):
        """Start an empty frame; return the earlier one, whose records stay intact."""
        earlier = copy(self)
        self.rows = RowBuffer()
        if self.tools or self._auto_effect_blocks or self._reply_blocks:
            self.tool_revision += 1
        self.checkpoints = self.checkpoints[:1]
        self.blocks = []
        self.block_rows = {}
        self._anchors = []
        self.tool_rows = {}
        self.tools = {}
        self.children = defaultdict(set)
        self._tool_blocks = {}
        self._auto_effect_blocks = {}
        self._reply_blocks = {}
        return earlier

    def splice(self, earlier, first, stop):
        """Append blocks `[first, stop)` of `earlier`, whose rows are unchanged, shifted."""
        row = earlier.checkpoints[first][0]
        shift = len(self.rows) - row
        self.rows.extend(earlier.rows.span(row, earlier.checkpoints[stop][0]))
        block_rows, tool_rows = earlier.block_rows, earlier.tool_rows
        tool_blocks, tools = earlier._tool_blocks, earlier.tools
        entries = earlier.blocks[first:stop]
        # Bulk records: per-block method calls dominate a long splice.
        own = self.block_rows
        spans = [
            (sequence, (span[0] + shift, span[1] + shift))
            for sequence, _ in entries
            if (span := block_rows.get(sequence)) is not None and span[0] >= row and sequence not in own
        ]
        own.update(spans)
        self._anchors.extend((span[0], sequence) for sequence, span in spans)
        own_tool_rows, own_tool_blocks, own_tools, children = (
            self.tool_rows, self._tool_blocks, self.tools, self.children,
        )
        earlier_effects, own_effects = earlier._auto_effect_blocks, self._auto_effect_blocks
        shifted = False
        for index, (_, key) in enumerate(entries, first):
            if (reply := earlier._reply_blocks.get(index)) is not None:
                self._reply_blocks[index] = reply if not shift else TurnReply(reply.turn, reply.start + shift)
                shifted = True
            if (effect := earlier_effects.get(index)) is not None:
                own_effects[index] = (
                    effect if not shift else AutoEffectRows(effect.turn, effect.start + shift, effect.stop + shift)
                )
                shifted = True
            if key is None:
                continue
            if (tool_row := tool_rows.get(key)) is not None:
                own_tool_rows[key] = tool_row + shift
            if (tool := tools.get(tool_blocks.get(index))) is not None:
                # Inline `set_tool`: one revision bump for the whole splice.
                anchor = tool.anchor
                own_tool_blocks[index] = anchor
                own_tools[anchor] = tool if not shift else ToolRows(
                    anchor, tool.parent, tool.kind, tool.handled, tool.start + shift, tool.stop + shift,
                    settled=tool.settled,
                )
                if tool.parent is not None:
                    children[tool.parent].add(anchor)
                shifted = True
        if shifted:
            self.tool_revision += 1
        self.blocks.extend(entries)
        self.checkpoints.extend(
            (end + shift, style) for end, style in earlier.checkpoints[first + 1 : stop + 1]
        )

    def set_block(self, sequence, start, stop):
        if sequence not in self.block_rows:
            self.block_rows[sequence] = (start, stop)
            self._anchors.append((start, sequence))

    def anchor_at(self, row):
        index = bisect_right(self._anchors, row, key=lambda anchor: anchor[0]) - 1
        if index >= 0:
            return self._anchors[index][1]
        return None

    def set_tool(self, index, tool):
        self.tool_revision += 1
        self._tool_blocks[index] = tool.anchor
        self.tools[tool.anchor] = tool
        if tool.parent is not None:
            self.children[tool.parent].add(tool.anchor)

    def set_auto_effect(self, index: int, effect: AutoEffectRows) -> None:
        self.tool_revision += 1
        self._auto_effect_blocks[index] = effect

    def set_reply(self, index: int, reply: TurnReply) -> None:
        self.tool_revision += 1
        self._reply_blocks[index] = reply

    def group_overlay(
        self, groups, width, *, consolidate_tools: bool = False,
        expanded_auto_groups: frozenset[str] = frozenset(), work_times=None, replying=frozenset(),
        turn_calls=None, unfolded: str | None = None, speeds: TurnSpeeds | None = None,
    ):
        key = groups, width, self.tool_revision, consolidate_tools, expanded_auto_groups
        key = key, len(work_times or ()), replying, getattr(turn_calls, "revision", 0), unfolded
        key = key, 0 if speeds is None else speeds.revision
        rows = RowPrefix(self.rows)
        if key != self._group_key:
            tools = (
                sorted(self.tools.values(), key=lambda tool: tool.start)
                if consolidate_tools
                else self.group_tools(groups)
            )
            hidden, insertions = group_activity(
                rows,
                tools,
                groups,
                width,
                consolidate_tools=consolidate_tools,
                expanded_auto_groups=expanded_auto_groups, work_times=work_times, replying=replying,
                turn_calls=None if turn_calls is None else turn_calls.turn_calls,
                auto_effects=tuple(self._auto_effect_blocks.values()) if consolidate_tools else (),
                replies=tuple(self._reply_blocks.values()) if consolidate_tools else (),
                unfolded=unfolded, speeds=speeds,
            )
            self._group_overlay = RowOverlay(rows, hidden, insertions)
            self._group_key = key
        return self._group_overlay.with_rows(rows)

    def group_tools(self, groups):
        anchors = {anchor for group in groups for anchor in group.selected}
        pending = set()
        for group in groups:
            if group.anchor not in self.tools:
                continue
            anchors.add(group.anchor)
            children = self.children.get(group.anchor, ())
            if group.include_descendants:
                pending.update(children)
            else:
                anchors.update(children)
        descendants = set()
        while pending:
            anchor = pending.pop()
            descendants.add(anchor)
            children = self.children.get(anchor)
            if children:
                pending.update(children - descendants)
        anchors.update(descendants)
        return sorted(
            (self.tools[anchor] for anchor in anchors if anchor in self.tools),
            key=lambda tool: tool.start,
        )


class RowOverlay(RowPrefix):
    """Map sparse row insertions and hidden intervals onto an existing row view."""

    def __init__(self, rows, hidden, insertions):
        self._rows = rows
        self._length = 0
        self.inserted = {}
        self._parts = []
        self._starts = []
        self._base = []
        self._base_starts = []
        counts = defaultdict(int)
        entries = defaultdict(list)
        for start, stop in hidden:
            counts[start] += 1
            counts[stop] -= 1
        for offset, key, row in insertions:
            entries[offset].append((key, row))
        previous = 0
        depth = 0
        for offset in sorted(counts.keys() | entries.keys()):
            if depth == 0 and previous < offset:
                self._base_starts.append(previous)
                self._base.append((offset, self._length))
                self._starts.append(self._length)
                self._parts.append((previous, None))
                self._length += offset - previous
            for key, row in entries.get(offset, ()):
                self.inserted[key] = self._length
                self._starts.append(self._length)
                self._parts.append((offset, row))
                self._length += 1
            previous = offset
            depth += counts.get(offset, 0)

        assert depth == 0
        self._tail_base = previous
        self._tail_visible = self._length
        self._length += len(rows) - previous

    def with_rows(self, rows):
        view = copy(self)
        view._rows = rows
        view._length = self._tail_visible + len(rows) - self._tail_base
        return view

    def __getitem__(self, index):
        if isinstance(index, slice):
            return [self[i] for i in range(*index.indices(len(self)))]
        if index < 0:
            index += len(self)
        if not 0 <= index < len(self):
            raise IndexError(index)
        if index >= self._tail_visible:
            return self._rows[self._tail_base + index - self._tail_visible]
        part = bisect_right(self._starts, index) - 1
        start, inserted = self._parts[part]
        return inserted if inserted is not None else self._rows[start + index - self._starts[part]]

    def __iter__(self):
        return (self[index] for index in range(len(self)))

    def base_index(self, index):
        if index >= self._tail_visible:
            return self._tail_base + index - self._tail_visible
        part = bisect_right(self._starts, index) - 1
        if part < 0:
            return -1
        start, inserted = self._parts[part]
        if inserted is not None:
            return self.previous_visible_base(start - 1)
        return start + index - self._starts[part]

    def previous_visible_base(self, index):
        if index >= self._tail_base:
            return min(index, len(self._rows) - 1)
        part = bisect_right(self._base_starts, index) - 1
        if part >= 0:
            stop, _ = self._base[part]
            return min(index, stop - 1)
        return -1

    def position(self, index):
        if index >= self._tail_base:
            return self._tail_visible + index - self._tail_base
        part = bisect_right(self._base_starts, index) - 1
        if part >= 0:
            stop, position = self._base[part]
            if index < stop:
                return position + index - self._base_starts[part]
        return None


class AdjustedAnchors(Mapping):
    """Translate only the anchors looked up by the painter."""

    def __init__(self, anchors, overlay, *, span=False):
        self._anchors = anchors
        self._overlay = overlay
        self._span = span

    def __getitem__(self, key):
        anchor = self._anchors[key]
        if self._span:
            start, stop = anchor
            first = self._overlay.position(start)
            last = self._overlay.position(stop - 1)
            if first is not None and last is not None:
                return first, last + 1
        else:
            offset = self._overlay.position(anchor)
            if offset is not None:
                return offset
        raise KeyError(key)

    def __iter__(self):
        return (key for key in self._anchors if key in self)

    def __len__(self):
        return sum(1 for _ in self)

    def __bool__(self):
        return bool(self._anchors)


def grouped_frame(
    frame, groups, width, *, consolidate_tools: bool = False,
    expanded_auto_groups: frozenset[str] = frozenset(), work_times=None, replying=frozenset(),
    turn_calls=None, unfolded: str | None = None, speeds: TurnSpeeds | None = None,
):
    overlay = frame.group_overlay(
        groups, width, consolidate_tools=consolidate_tools,
        expanded_auto_groups=expanded_auto_groups, work_times=work_times, replying=replying,
        turn_calls=turn_calls, unfolded=unfolded, speeds=speeds,
    )
    return (
        overlay,
        AdjustedAnchors(frame.block_rows, overlay, span=True),
        AdjustedAnchors(frame.tool_rows, overlay),
        # A count with nothing under it is not a group the owner can open.
        {key: row for key, row in overlay.inserted.items() if not key.startswith(TURN_CALLS_PREFIX)},
    )
