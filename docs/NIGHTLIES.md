# Synth Code nightlies

Nightlies are development versions of the coming release. They are numbered `dev1`, `dev2` and so on, and a new release starts again at `dev1`.

Nightlies pass the public build, source checks, and installed-wheel smoke tests. Stable releases also pass live research qualification.

Install a specific published nightly by version.

```sh
uv tool install synth-code==0.0.8.dev1
```

For 0.0.8, install development versions from PyPI by their number, as above. The hosted installer and `synth-code update` follow the stable releases; `synth-code update --channel stable` returns to them.
