# Rex panels

A panel shows a comparison, a waiting question, a search result or a table beside the session. It opens in a floating
layer, or in a split where the Rex server has no layers.

| Action | What it does |
| --- | --- |
| `synth_code_panel_open` | Opens a panel. `place` is `float`, `right`, `left`, `above` or `below` |
| `synth_code_result_open` | Opens the selected Local Index result: its source, its words and what became of the file |
| `synth_code_block_open` | Opens a table or chart that your panel script drives, the same one as in the terminal and the Mac app |
| `synth_code_panel_list` | Lists the panels and their state |
| `synth_code_panel_minimize`, `synth_code_panel_restore` | Hides a floating panel and shows it again; its program keeps running |
| `synth_code_panel_resize`, `synth_code_panel_order` | Moves, sizes, and puts a floating panel in front or behind |
| `synth_code_panel_detach`, `synth_code_panel_attach` | Takes a panel out of its window, and puts it back floating or beside the session. The program goes on |
| `synth_code_panel_pin` | Keeps a panel on its evidence, or lets it follow again |
| `synth_code_panel_close`, `synth_code_panel_reopen` | Closes a panel and undoes it. Palette or key only |

```sh
synth-code rex preview synth_code_panel_open --args '{"panel": "comparison", "place": "float"}' --session SESSION --block BLOCK
synth-code rex preview synth_code_panel_resize --args '{"name": "comparison", "x": 0.5, "y": 0, "width": 0.5, "height": 1}' --session SESSION --block BLOCK
synth-code rex preview synth_code_panel_open --args '{"panel": "shell"}' --session SESSION --block BLOCK  # refused: invalid_argument
```

A panel takes keys while it has the focus, and shows them. Page Up, Page Down, Home and End reach the lines that do not
fit. In a question, a number or Up and Down mark a choice and Enter answers. In a comparison, `k`, `r` and `t` keep,
reject or retest: write the reason and press Enter, or press Escape to leave it. A comparison with cases that lack a
score, a search result and a script panel add to the message in the open terminal of the session on Enter. Only you
send it.

## Pills

A pill is a panel made small: a name, a state and one number. In the Mac app, **Keep as pill** in a panel's layout menu
puts it in the row under the conversation's title, or over other apps. A click opens the panel. The terminal shows the
same pills as lines of text, beside the text pills that an agent sets with the `ui` tool.

Without a script a pill shows the panel's title, its state and the newest number. A handler in `panels.lua` can say
something else:

```lua
local theorems = synth.block("theorems")

theorems:on("data_changed", function()
  local open = 0
  for _, row in ipairs(theorems:rows() or {}) do
    if row.value ~= "proved" then open = open + 1 end
  end
  return { pill = { name = "Theorems", state = open > 0 and "running" or "done", value = open, unit = "open" } }
end)
```

| Field | Value |
| --- | --- |
| `name` | Text of 1 to 40 bytes. Required |
| `state` | `running`, `waiting`, `needs_you`, `done`, `failed` or `stale`. Required |
| `value`, `unit` | One number and its unit |
| `since` | A UTC time such as `2026-01-31T10:00:00Z`, in place of `value`. Shown as how long ago |

Another field or value is refused: `synth-code blocks check` names the reason, and the pill shows the default. A pill
whose data stopped is **Stale**, whatever the script said. What a script said ends with the next rows, unless it says it
again, and a script that you allow or change speaks with the next rows. A pill can only show and open. Where it stands is
the person's own choice.

A chart in the conversation, an automation, a comparison, a question, a search result and a script panel can be kept as
pills too. A script panel shows what its script says; the others have their own state and number.

## Keys and charts

A chart is drawn as bars beside its numbers. In a table or a chart, Up and Down choose a row, Page Up and Page Down go
one screen further, and Home and End go to the first and the last row. A line such as `↑ 3 more · ↓ 12 more` counts the
rows that do not fit. `/` filters: `held out` reads the label, `>= 0.4` and `0.4 .. 0.6` read the value, and
`Split: train` or `Time >= 3` read a named column. Enter applies the filter, an empty one shows every row, and Escape
leaves the line. `s` takes the next order and `r` turns it round. The filter, order and selection are the same ones in
the terminal and the Mac app.

Where Rex has blocks of other makers (1.1 previews), a table or chart opens as the block type `ai.usesynth.code.panel`
instead of a program in a terminal. It draws the same lines and takes the same keys. Other tools can call its methods
(`describe`, `filter`, `sort`, `select`, `clear_filter`, `clear_selection`, `reset_view`, `draft`, `drop_draft`,
`remember`, `pill`) and follow its events. A block shows a panel only when Synth Code opened that panel in it. The terminal pane
stays in use when Rex, or an app or a command line attached to the session, is too old to draw such a block. The Mac app
draws them from version 1.0.2.

When a client that is too old attaches later and stays, the terminal pane takes the block's place within a few seconds.
The filter, order and selection stay. A detached block changes when it is back in a window. The terminal pane then
stays until you close the panel and open it again.

```sh
synth-code rex preview synth_code_block_open --args '{"block": "runs", "place": "right"}' --session SESSION --block BLOCK
```
