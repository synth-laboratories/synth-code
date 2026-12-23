# The Rex module

`synth-code rex enable` installs `synth_code.lua` and `synth_code_blocks.lua`, loads the first from Rex's `init.lua` and
reloads Rex. Nothing loads by
itself, and no file of a project is run.

```sh
synth-code rex enable
synth-code rex reload
synth-code rex safe
synth-code rex safe off
synth-code rex doctor
synth-code rex disable
synth-code rex uninstall
```

Safe mode keeps Synth Code's own actions and leaves out your actions, keys and hooks. `disable` gives `init.lua` its old
bytes back. `uninstall` also removes both files.

Actions run in Rex sessions on this computer. In a session on another computer they refuse and nothing runs.
