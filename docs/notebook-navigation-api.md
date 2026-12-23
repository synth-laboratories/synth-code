# Local notebook navigation

Local notebook search, command-palette navigation, and terminal capture use the same owner-side service for the local CLI, attached Rex/TUI and desktop.

The local CLI uses the notebook folder as its workspace. The attached terminal uses the bound workspace and supplies its existing thread reference. `SYNTH_NOTEBOOK_STATE` must identify the same private owner directory for navigation to an attached code folder. Only an explicit folder open in the app can create that binding.

The following check uses the same command parser as the installed app and the attached slash command. It creates a separate project and obtains its revision and block ID from actual receipts.

```sh
set -eu
cd /path/to/synth-code
demo=$(mktemp -d)
export SYNTH_NOTEBOOK_STATE="$demo/profile"
mkdir -m 700 "$SYNTH_NOTEBOOK_STATE"
python3 -I -S -B scripts/notebook.py validate tests/fixtures/notebook_package/mixed-result
revision=$(python3 -I -S -B scripts/notebook.py init "$demo/notes" --title "Reading notes" | jq -er .revision)
capture=$(python3 -I -S -B scripts/notebook_navigation.py "$demo/notes" capture "Check the denominator" --thread-id review --revision "$revision" --capture-id first)
block=$(printf '%s\n' "$capture" | jq -er .anchor.block_id)
python3 -I -S -B scripts/notebook_navigation.py "$demo/notes" search denominator
python3 -I -S -B scripts/notebook_navigation.py "$demo/notes" open "$block" --text-only
python3 -I -S -B scripts/notebook_navigation.py "$demo/notes" --attached review "/notebook open $block --text-only"
```

In a bound Rex/TUI session, `/notebook search denominator` searches the active project. In the app's terminal adapter, `--beside` requests a desktop reference, while `--text-only` returns an excerpt without a pending navigation. The command palette groups local results, filters revoked grants, checks the selected file digest and distinguishes ordinary code and JSON from recognized comparisons.

The capture ID and exact base revision identify a delivery. A repeated request with identical inputs returns its original receipt even when the block has moved or been deleted. Changed inputs for the same capture ID are refused. The owner journal reserves a capture before saving the project and keeps its receipt outside the portable project. A crash between reservation and save can be retried against the same revision. If the outcome is uncertain after the project changes, the caller must inspect the retained state before retrying.

`synth_code.notebook_navigation.handle(project, owner, action, params, resources=())` returns dictionaries. Every request includes `project_id` from an explicitly opened notebook. The owner is a user-controlled private directory. Unknown projects are refused before lookup.

| Action | Parameters and result |
| --- | --- |
| search, palette | `query`, optional `limit` (1–100). Returns sorted `results` with kind, target ID, revision, project, title, excerpt and optional notebook anchor. |
| open | `target_id`, optional `revision`, `beside`, `desktop_available`. Returns the anchor, exact revision, excerpt, ancestor anchors and request ID. Live anchors follow moves. Historical lookups use the requested revision. Set desktop_available false to return the text without a pending desktop request. |
| pending_open | Reads the current project's pending desktop request. |
| ack_open | `request_id`. Acknowledges only the matching pending request. |
| capture | `revision`, `capture_id`, `thread_id`, `text`, optional `page_id` or `question_id`. Saves a block and returns its anchor and receipt. |
| preview | `target_id`, `revision`, `command` (Ask, Fork, Pin or Review), optional `selection` as two character offsets. Returns the selected scope and excerpt for review. |

The palette can receive caller-authorized `ExternalResult` records for threads, agents, experiments, figures, Lean declarations and manuscript sections. The caller re-evaluates authorization on each request. Only the selected project's records participate. The resource owner must validate the selected resource revision before opening it. Navigation and previews do not start inference, compute or uploads.

## Structured outliner paste and graph unlinked mentions

- **`outline/paste_blocks`:** Parses indented Markdown or Roam multi-line outlines (up to 256 KiB / 500 blocks, stripping control characters and refusing active HTML/script tags) into nested child blocks under revision fencing, with 1-step Undo and 1,000-block windowed outline performance.
- **`graph/unlinked` and `graph/link_mention`:** Discover case-insensitive word-boundary unlinked page mentions outside links and code spans (`page_id` or `title`, `limit` 1–50), and promote one exact-offset mention (`page_id`, `block_id`, `revision`, `start`, `end`) to `[[Page Title]]` under revision fencing.
- **`graph/view`, `graph/index`, and `graph/summary`:** Support `kinds`, `only_stale`, `only_open`, `only_orphans`, and `only_unbacked` filters, neighborhood focus (`focus_node_id`, `hop_depth` 1–3), and offline JSON summaries.
