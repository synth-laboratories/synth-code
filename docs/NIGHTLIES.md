# Synth Code nightlies

Nightlies pass the public build, source checks, and installed-wheel smoke tests. Stable releases also pass live research qualification.

Install a specific published nightly by version.

```sh
uv tool install synth-code==0.0.5.dev2026121100
```

The hosted installer accepts `--channel nightly`. A default installation follows the stable channel. A nightly installation can update to a newer nightly or stable release. Use `synth-code update --channel stable` to return to stable.
