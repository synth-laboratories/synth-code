# Private portfolio copies

`python -m synth_code.research_transfer` copies selected workflow facts into an owner-only notebook. It has no transcript discovery, login, agent dispatch, scheduling, publication or job control. A source record marked running describes the **source at capture time**. It creates no running process or resumable subscription session. The source remains authoritative. Treat the destination and all receipts as private.

## Owner workflow

Every command takes `--destination` (an absolute path), `--account-ref` and `--project-id` (opaque owner-selected labels). The labels identify a source cohort. They do not authenticate a provider account. Keep the destination outside shared folders and source repositories.

1. `init` creates a new private notebook at a previously unused path under an existing directory. The notebook title and imported pages carry a digest of the two labels. Keep the title unchanged.
2. `preview --file` reads one absolute path to a private UTF-8 JSON file. It reports the reviewed source and destination digests, new pages, existing matches, missing receipts, conflicts and the proposed revision. No notebook write occurs. Review the selected source alongside the summary. The receipt intentionally omits note contents.
3. `copy --file` also takes `--approval-digest` from the matching preview. The reviewed roster enters one revision-fenced notebook draft. After an interrupted write or lost response, repeat the same request with the same bytes, paths and digest. It either finishes the exact retained draft, returns the existing receipt or refuses a changed base. No automatic conflict resolution occurs.
4. `verify --file` reopens the destination and compares every selected page and shared job, including private notes, with the supplied file. Missing and changed pages fail verification. Unselected pages are preserved.

For an additive update, preview the expanded roster. A later capture time is allowed for unchanged rows. The first copy keeps its original capture time. A changed source record, edited local page or different shared job under the same ID blocks the whole batch. Preserve the original notebook and review the discrepancy. A separate destination can hold another snapshot.

## Input contract

Use a private regular file owned by the current user, mode 0600 or stricter, with a single link and no symlinks. Place it outside the destination. The maximum input is 4 MiB, subject to notebook limits. Unknown fields, duplicate JSON keys, credential-shaped values and workstation home paths are refused. Do not supply credentials or raw transcripts. The format preserves references as text and never dereferences them.

The top-level object contains exactly `schema` (`synth.research-transfer.v1`), `account_ref`, `project_id`, `captured_at` (UTC ending in Z), `workflows` (1–256 rows) and `jobs` (0–256 rows). See the synthetic generator (`tests/test_research_transfer.py`) for a complete example.

| Workflow fields | Meaning |
| --- | --- |
| `thread`, `owner`, `source_ref`, `revision`, `source_transcript_retained` | Canonical UUID, original owner, transcript reference, historical revision and explicit true retention declaration |
| `investigation`, `question`, `result`, `next_decision`, `worktree` | Nonempty text and a logical worktree reference |
| `pins`, `groups`, `holds`, `permissions`, `assumptions`, `notes`, `contrary_evidence`, `negative_results`, `decisions` | Ordered arrays of strings. Use empty arrays for absent entries |
| `state` | waiting, running, scheduled, blocked, queued, paused, finished, failed, idle or cancelled |
| `trigger_ref`, `receipt_ref` | Text or null. Missing execution references remain gaps |
| `jobs` | Unique IDs resolving to the selected job table |
| `evidence` | Records with `reference`, `revision`, `locator`, lowercase hexadecimal `sha256`, `relation`, `reason` and `author`. Relations are supporting, contrary, inconclusive, failed or withdrawn |

Job objects have `id`, `owner`, `request`, `budget`, `result` (nullable) and `state`. A reference never grants control over a budget or execution. Multiple workflows point to one notebook block for the same job. Duplicate jobs, duplicate threads, unresolved jobs and unused job records are refused.

Each workflow becomes a native question page. Private notes are separate child blocks. Source evidence remains an attributed report without an independently verified artifact or live evidence pin. `Destination.recover(thread)` reconstructs the typed record and the linked jobs from notebook blocks without the transfer file. Source hashes and recovery checks do not establish external custody, provider access, artifact correctness or installed adoption.
