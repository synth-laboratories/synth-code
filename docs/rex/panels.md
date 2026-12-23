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

A search result and a script panel take keys while they have the focus, and show them. Enter adds to the message in the
open terminal of the session. Only you send it.

Where Rex has blocks of other makers (1.1 previews), a table or chart opens as the block type `ai.usesynth.code.panel`
instead of a program in a terminal. It draws the same lines and takes the same keys. Other tools can call its methods
(`describe`, `filter`, `sort`, `select`, `clear_filter`, `clear_selection`, `reset_view`, `draft`, `drop_draft`,
`remember`) and follow its events. A block shows a panel only when Synth Code opened that panel in it. The terminal pane
stays in use when Rex, or an app or a command line attached to the session, is too old to draw such a block. The Mac app
draws them from version 1.0.2.

When a client that is too old attaches later and stays, the terminal pane takes the block's place within a few seconds.
The filter, order and selection stay. A detached block changes when it is back in a window. The terminal pane then
stays until you close the panel and open it again.

```sh
synth-code rex preview synth_code_block_open --args '{"block": "runs", "place": "right"}' --session SESSION --block BLOCK
```
