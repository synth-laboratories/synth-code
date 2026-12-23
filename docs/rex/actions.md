# Rex actions and keys

An action has one name in the Rex palette, on a key, in the command line and in MCP. `synth-code rex actions`
lists them. An action marked `person` runs only from the palette or a key.

```sh
synth-code rex actions
synth-code rex actions --describe synth_code_panel_open
synth-code rex preview synth_code_panel_open --args '{"panel": "comparison"}' --session SESSION --block BLOCK
synth-code rex run synth_code_keys --session SESSION --block BLOCK
```

`preview` shows each step and what this Rex server lacks for it. It changes nothing.

```sh
synth-code rex run synth_code_panel_close --args '{"name": "comparison"}' --session SESSION --block BLOCK  # refused: person_required
```

## Your own actions and keys

`~/.synth-code/rex/actions.toml` holds steps from the list above, with fixed or named arguments, and keys.

```toml actions
schema = "synth-code.rex-actions.v1"

[[actions]]
name = "evidence"
title = "Show the comparison"
steps = [{ action = "synth_code_panel_open", args = { panel = "comparison", place = "right" } }]

[[actions]]
name = "use_layout"
title = "Use a layout"
params = { layout = { title = "Layout", required = true } }
steps = [{ action = "synth_code_layout_apply", args = { name = { param = "layout" } } }]

[[keys]]
key = "alt+shift+e"
action = "evidence"
```

The file is data. It cannot hold Lua, a command, a credential, an environment reference or a permission. A key
that Rex already uses is kept unless the entry has `replace = true`.

A project offers actions in `.synth-code/rex-actions.toml`, never keys. They are off until you enable the exact
bytes of that file, and an edit turns them off again.

```sh
synth-code rex project
synth-code rex project disable
```

## Editor

[`synth_code_types.lua`](synth_code_types.lua) names every action and its arguments for lua-language-server. Add its
folder to `workspace.library` in the `.luarc.json` beside your Rex `init.lua`. Rex never loads it.

```lua
---@type synth_code.Binding
local evidence = { action = "synth_code_panel_open", args = { panel = "comparison" } }
rex.bind("alt+shift+c", evidence.action, evidence.args)
```
