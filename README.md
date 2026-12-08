# Synth Code

Synth Code is a terminal coding agent for researchers. The Rust/Temper runtime
owns the agent's turns, tool calls, approvals, and journal. Inkling provides
inference through Synth.

## Install and run

On Apple Silicon with macOS 15 or later, or Linux x86-64 with glibc 2.39 or
later, install with uv and sign in to Synth:

```sh
uv tool install synth-code
synth-code login --device --with-inkling --ceiling-micros 50000
synth-code --workspace "$PWD"
```

The device flow opens a bounded Inkling session. The example limits inference
spend to $0.05. See the [install guide](docs/INSTALL.md) for account and platform
details.

The agent can read files, count bytes, and propose file creation or
replacement. You approve each write. Use `/exit` to detach, then run
`synth-code --workspace "$PWD" attach` to reopen the same workspace.

To let the agent use Linear or another MCP server, see [MCP servers](docs/MCP.md).

[Changelog](CHANGELOG.md) · [Security](SECURITY.md) · [Apache 2.0 license](LICENSE)
