# Who wrote each part of a notebook line

A notebook line records, for each part of its text, whether a person wrote it, an agent wrote it, or that this is
not recorded. The rule is in `python/synth_code/notebook_authorship.py` and nowhere else.

## Where the record lives, and why

The record is in two places.

1. **In the line, in the project file.** The block's metadata has the key `authorship`: the kind of each run of the
   text, and for agent text an opaque reference. Nothing else.
2. **In the private owner store** (`notebook-threads.sqlite3`, table `text_source`), under that reference: which agent,
   which conversation and message, when the owner accepted it, how much text it was, and what the line held before.

The reasons:

- A revision, undo, redo, restore, move, or a copy of the project folder brings the line and its record back together.
  A record beside the notebook would have to be kept in step with every one of them, and would be wrong after the first
  step it missed.
- Names, run identities and conversations are private. A project folder is shared, put in Git and synced, so they are
  not in it.
- An older app keeps a metadata key it does not know, so opening a notebook there loses no line. Tried with 0.0.7:
  open, move, indent and fold keep the record; a line that is edited or split there reads as not recorded; undo there
  brings the line and its record back. 0.0.7 refuses three things and writes nothing: to join or merge a line that has a
  record into another one, to take back a proposal accepted by a newer app, and to accept one that waits for a line with
  a record. A newer app still does all three. The other way round, a proposal made or accepted in 0.0.7 on a line with
  a record is accepted and taken back here: the two sides are compared without the record.
- No format version changes. A line of which nothing is recorded has no key at all, but for one
  whose record was withheld (see the known gaps).

Rejected: a file of its own in the project (out of step after an outside edit, and one more file to merge); the owner
store alone (undo, restore and a second copy of the folder lose it); marks in the text (they would be sent to agents).

## The record

```json
{"authorship": {"digest": "3f1c0a9e5b7d2468",
                "runs": [[4, "human"], [7, "agent", "0123456789abcdef0123456789abcdef"], [11, "human"]]}}
```

- Lengths count **UTF-16 code units**, as `NSString`, `NSRange` and JavaScript do. The runs cover the text exactly and
  equal neighbours are joined.
- `digest` is the first 16 hexadecimal digits of the SHA-256 of the text. When the text was changed outside the app, by
  a tool, a merge or an older app, the digest does not fit, and the **whole line** is not recorded.
- A missing, damaged or oversized record is read as not recorded. It never stops a notebook from opening.

## The rule

`after_edit(before, new_text, writer)`: words the edit did not touch keep their writer, and what is new has the writer
of the edit. A word is the unit; in scripts written without spaces it is one sign.

- **An unchanged symbol keeps its writer like a word**: `≤`, `=`, `+`, `$`, an emoji (the Unicode categories S). From
  `a ≤ b` to `c ≤ d` the `≤` is still of whoever wrote it.
- **Spaces and punctuation** (the categories P) between two changed words go with the change. Beside an unchanged word
  they stay as they were.
- The shortest edit decides: as many words as can stay in order keep their writer, and a word that was moved goes to
  whoever moved it. The work is bounded. A line changed so much that this costs too much is first cut at lines, then at
  words that occur once in both texts, and each part is compared by itself. Fewer words may then keep their writer than
  could. In a line that had to be cut, a new word that also stood in the old text and found no partner there is not
  recorded, because it may have been left as it was. Only words that never stood there count for whoever made the
  change.
- When a line is split together with unsaved words, each side is compared by itself. A word that is cut in two keeps its
  writer; when a part of it is also a word of the old line, both parts are not recorded.

**What the app says it typed or copied is taken as said; only the rest is compared.** The named parts are taken out of
the new text first, and are put back with their own writers.

- With `typed` the app says that it names everything new. The rest is then what stays of the old line, in its order, and
  each sign of it keeps the writer it had there. When a sign can be from places with different writers, it is not
  recorded. So a word of which a part was deleted keeps its writer.
- When the rest has something all the same that the old line did not have, only the words that stood in the old line, in
  its order, keep a writer, and only when every place they can be from has that one. All else is not recorded, and never
  a person's.
- With `copied` alone the words of the rest are compared as above, and what is new is the owner's.
- The place of each named part ends a word, unless the old line had the word that stands around it.
- The same text is no edit, unless a part of it is named: the same word can be typed again by somebody else.

**The app's page records by sign, not by word.** What a key, composed text or a plain paste puts in is the person's, and
every other sign of the line keeps its writer: "strict" of an agent with "er" typed after it is agent, then human.
Plain text that is pasted over other words is the person's as a whole, also where it repeats them. A command of the app
and a correction by the system are compared, inside the range they write in. Words that the cut keys of the Mac put
back, and two signs that change places, keep their writers. A change the app did not see is not recorded.

The writer comes from the path of the write, never from what a request or an agent says:

| Path | Writer of the changed text |
| --- | --- |
| The owner's editor: type, append, capture, paste, plot question, link to a new page | human |
| Text the app names in `typed` | human |
| Other new text in a request with `typed` | not recorded |
| Text copied from a conversation, named in `copied` | the agent, by reference |
| Text copied from a line of this notebook, named in `copied` | as that line has it in the named revision |
| Text the app names as from elsewhere, and a drop with no source | not recorded |
| An accepted proposal of an agent, whole or by hunk | the agent the review record names |
| An answer the owner promotes, for the change that makes the line | the agent, and the owner's changes are human |
| Any other proposal made in the app | not recorded |
| Split, join, move, indent, template, link rename, restore | nobody: each part keeps its writer |
| Undo of an accepted proposal | the line as it was recorded before it was accepted |
| Import (Roam, `.ipynb`, handoff), write-up text, titles of views and widgets, any other program | not recorded |

Text that is not recorded is never shown or counted as a person's.

A plain paste from the clipboard is the owner's text, unless the app knows better and says so.

## Lines from before this record

They are filled **lazily and only from proof**. An accepted review record proves a line if it names the line, and its
text after the change is the line's text now; earlier records are followed back from there. If two records fit, neither
proves anything. The parts it does not cover stay not recorded, and the time of acceptance is not known.

- Opening a page writes nothing. The app asks for the proven lines with the action `authors`.
- The record of such a line is written with its next change.

A one-time pass was rejected: it would write a new revision of every notebook only because it was opened.

## Limits

In `limits.toml`:

- `notebook_authorship_max_runs`: runs of one line, 1,024. Over it, the shortest stretch of neighbouring runs that
  brings the line under the limit becomes one run that is not recorded. It never becomes human. So many runs take about
  30 KB of metadata, half of what a line may have.
- `notebook_authorship_max_work`: steps to compare one edit.
- `notebook_authorship_max_copies`: copied ranges in one request, 4,096. More are refused.
- Typed ranges have no limit of their own. More than the runs of one line are of no use: the record does not keep them.

**The record gives way, never the words.** When a line's metadata has no room for the record, the record has fewer runs,
and with no room at all the line has none. When the notebook file is full, only as many records give way as are
needed: the largest loses half of its runs first, then the one that is the largest now. Records are dropped only when
none has more than three runs, the largest first, so lines of a person alone keep theirs longest.

**When the owner store is locked, read-only or damaged**, typed and copied words are saved. Words from a conversation
then count as the agent's without a reference: `{"length": 6, "by": "agent"}`. Which agent is not known later either. To
accept or take back a proposal needs the store and is refused by name, with nothing written.

## Known gaps

- When an old line is edited while the owner store is locked, what a review record proved about it is lost: the edit
  writes a record without it.
- In a notebook from before this record, where an accepted change was undone by a step in 0.0.7 and the same words were
  typed again by hand, those words are shown as the agent's.
- When who wrote a line changed between a step and its undo or redo, though its words are the same, the line that comes
  back is not recorded. Its old record could name a person for words of an agent. The line then has a record with the
  one run `not_recorded`, so that a redo of the step does not bring the old record either. A step that made a line is
  not taken back at all once the same words have another writer: with the line gone, nothing could tell the redo.
- A proposal taken back after the same words were written again by somebody else: the words that are left keep the
  writer they have now, and what the proposal had removed is not recorded.
- The revision of the notebook also covers the record. An agent sees the revision, so it can see that something of the
  notebook changed when only a record did, but not what or where.

## What others can see

**Agents, connected runs, handoffs, exports, papers, index anchors:** nothing. They get neither kind, reference nor
count. Reviews compare lines without the record, so an agent's digests, refusals and "changed since approval" are the
same whoever wrote the line. No agent tool takes a record, and one in an agent's text is only text.
`tests/test_notebook_authorship_outside.py` compares every such reply for a line with a record and without one.

**Somebody who has the project folder itself** can see, for each line and in each stored revision, which parts are a
person's, an agent's or not recorded, and which parts came from the same accepted change, by its reference. The
reference is random and says nothing alone. They can not see agent names, conversations or times from this record. Older
metadata of the notebook, `review_provenance` and `promotion`, can name an author or a source; that is not new.

Whoever can write the project file can also write a false record. It is a record for the owner, not a signature.

## For the Mac app

Each block of a page reply may have two more fields. Without `author` the line is **not recorded**.

```json
{"id": "b1", "text": "The strict bound holds.", "author": "mixed",
 "authors": [{"length": 4, "by": "human"},
             {"length": 7, "by": "agent", "reference": "0123456789abcdef0123456789abcdef"},
             {"length": 12, "by": "human"}]}
```

`author` is `human`, `agent` or `mixed`. `authors` comes with `agent` and `mixed` only. `by` can be
`not_recorded`, and an `agent` can come without a `reference`.

The action `authors` with a `pageID` answers as `page` does, and has

```json
{"authorship": {
  "lines": [{"blockID": "b7", "authors": [{"length": 9, "by": "not_recorded"},
                                          {"length": 5, "by": "agent", "reference": "..."}]}],
  "sources": [{"reference": "...", "kind": "proposal", "agent": "Codex · draft", "conversation": "...",
               "message": "...", "accepted": "2026-12-23T10:12:00+00:00", "units": 7}]}}
```

`lines` are old lines that a review record proves. `kind` is `proposal`, `answer` or `message`. `conversation`,
`message` and `accepted` are null when they are not known. Text copied from a conversation had no review: for the kind
`message`, `accepted` is when the owner put it on the page.

A request that writes text may name what was copied into it: `append`, `edit`, `capture`, `capture-at`, `paste`,
`split`, `join`, `merge`, `link-new-page`.
`copied` is a string of JSON, as every field of a request. Offsets are UTF-16 units in `text`; for
`split` in `text` and `suffix` together. Ranges are in order and do not overlap.

```json
[{"start": 12, "length": 6, "text": "theirs",
  "from": {"kind": "conversation", "conversation": "c-1", "message": "m-1", "agent": "Codex · draft"}},
 {"start": 20, "length": 8,
  "from": {"kind": "notebook", "project": "...", "revision": "...", "block": "b1", "start": 6, "length": 8}},
 {"start": 30, "length": 5, "from": {"kind": "elsewhere"}}]
```

`text` is what was copied, if the owner has changed it before the request; then the changes are the owner's. A request
sends a range once, with the change that brings the text in. A range that does not fit is refused with
`invalid_copied_text`.

The same requests may name **what the person typed since the saved text**, in `typed`: a string of JSON, a list of
`[start, length]`, for example `"[[0,5],[9,3]]"`. The offsets count as for `copied`; for `split`, over `text` and
`suffix` together. Ranges are in order and do not overlap each other or a range of `copied`. With `typed`, also when it
is `"[]"`, the app says that it names everything that is new. Without it, new text that is not in `copied` is the
owner's, as before. An `edit` with the same text counts when `typed` or `copied` names a range. Neighbouring ranges are
best joined; a list is never refused for its length. A range that does not fit is refused with `invalid_typed_text`,
and nothing is written.

## For the paper check

`notebook_authorship_wire.accepted_text(project, owner, snapshot)` gives every range of agent text: page, line, ranges,
source, and `is_unedited`: the owner accepted it, and no unit of it was changed or removed since, in any line it was
split or moved to. `source.accepted` is the time. A copy of the text counts as more of it, so after a copy a change of
one of the two can be missed.

The paper audit lists such text under `notices` when the paper still has the words. It is information, not an issue. A
line that only an old review record proves is not listed, because the time of its acceptance is not known.

Text that TeX does not print is not listed: text after a `%`, in a `comment` environment, or between `\iffalse` and its
`\else` or `\fi`. If the check cannot tell for certain that text is left out, it stays listed.
