# Rex layouts

A layout is where the panels of a session go. Save the one you have, then apply it by name.

```sh
synth-code rex recipes
synth-code rex preview synth_code_layout_apply --args '{"name": "review"}' --session SESSION --block BLOCK
```

`rex recipes save`, `preview`, `apply`, `disable`, `enable` and `delete` take a layout name; `rex recipes restore` puts
the panels back. Applying reuses open panels, opens the missing ones and leaves the focus alone. Restoring closes only
the panes the layout made.

A layout also keeps the selected comparison and each pinned one, as references: applying it later shows them again. If
you have chosen other evidence, yours stays (`keep_own`). Deleted or changed evidence is `unavailable`, and its panel
does not open.

Give a layout a key in `~/.synth-code/rex/actions.toml`; `rex recipes` shows it.

```toml
schema = "synth-code.rex-actions.v1"

[[keys]]
key = "ctrl+shift+r"
action = "synth_code_layout_apply"
args = {name = "review"}
```

`~/.synth-code/rex/layouts/review.json` holds one layout:

```json layout
{
  "schema": "synth-code.rex-layout.v1",
  "enabled": true,
  "panels": [
    {"name": "comparison", "panel": "comparison", "at": {"place": "right", "share": 0.4}}
  ]
}
```
