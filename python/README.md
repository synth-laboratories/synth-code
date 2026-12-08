# Synth Code

Synth Code is a terminal coding agent. One core agent, Inkling, works in your workspace: it reads files and proposes changes, and every change waits for your approval. Inkling is served by Synth, and you sign in with your Synth account. Optional side agents (Manager, Advisor and Visualizer) are bundled and off by default, and the agent can use MCP servers such as Linear.

## Install

Synth Code needs Python 3.11 or later and [uv](https://docs.astral.sh/uv/). Wheels are published for macOS 15 or later on Apple Silicon and for Linux x86_64 with glibc 2.39 or later.

```sh
uv tool install synth-code
```

## Sign in

```sh
synth-code login --device --with-inkling --ceiling-micros 50000
```

Finish the sign-in in your browser. `--ceiling-micros` caps what Inkling may spend under this sign-in, in millionths of a dollar. Inside the app, `/login synth` does the same.

## Run

```sh
synth-code --workspace "$PWD"
```

Inkling works through four workspace tools: `read_file`, `count_bytes`, `create_file` and `replace_file`. It has no shell. When it proposes to create or replace a file, the turn pauses until you approve or deny the change. Approved changes are journaled, so reattaching shows the committed history without sending the turn again.

## More

- [Install](https://github.com/synth-laboratories/synth-code/blob/main/docs/INSTALL.md)
- [Security](https://github.com/synth-laboratories/synth-code/blob/main/SECURITY.md)
- [Data and network](https://github.com/synth-laboratories/synth-code/blob/main/docs/NETWORK.md)
- [Changelog](https://github.com/synth-laboratories/synth-code/blob/main/CHANGELOG.md)
