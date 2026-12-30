# Synth Code nightlies

Nightlies are development versions of the coming release. They are numbered `dev1`, `dev2` and so on, and a new release starts again at `dev1`.

Nightlies pass the public build, source checks, and installed-wheel smoke tests. Stable releases also pass live research qualification.

For example, once the first 0.0.9 nightly is published, you can install that specific build.

```sh
uv tool install synth-code==0.0.9.dev1
```

Use the version number listed on PyPI. The hosted installer and `synth-code update` follow stable releases. Run `synth-code update --channel stable` to return to them.
