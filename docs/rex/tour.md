# From a key to a hook

Load the module, and put the `evidence` action and its key from [Actions and keys](actions.md) in
`~/.synth-code/rex/actions.toml`.

```sh
synth-code rex enable
synth-code rex preview evidence --session SESSION --block BLOCK
synth-code rex run synth_code_keys --session SESSION --block BLOCK
```

`alt+shift+e` now opens the comparison in that pane. Next, let a finished job do the same.

```sh
synth-code rex hooks add evidence_on_job job_status evidence
synth-code rex hooks try evidence_on_job --session SESSION --block BLOCK
synth-code rex hooks on evidence_on_job
synth-code rex hooks runs evidence_on_job
```

To stop:

```sh
synth-code rex hooks off
synth-code rex disable
```
