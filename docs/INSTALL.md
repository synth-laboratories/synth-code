# Install

**Build** `0.0.9`

Official releases and docs live at [www.usesynth.ai/synth-code](https://www.usesynth.ai/synth-code).

## Platforms

Synth Code ships wheels for two platforms:

- Apple Silicon (arm64) on macOS 15 or later.
- Linux x86_64 with glibc 2.34 or later (for example Ubuntu 22.04, Debian 12, AlmaLinux 9 or later). Ubuntu 20.04 and Debian 11 ship older glibc and are not supported.

You need Python 3.11 or later and [uv](https://docs.astral.sh/uv/).

### Commands on Linux

Approved commands, scripts and local MCP servers run inside [Bubblewrap](https://github.com/containers/bubblewrap) on Linux. Synth Code does not include it, and refuses to run them without it.

```sh
sudo apt-get install bubblewrap   # Fedora: sudo dnf install bubblewrap
synth-code readiness              # the row "Command sandbox"
```

- `script_sandbox_bwrap_missing`: `/usr/bin/bwrap` is not there.
- `script_sandbox_bwrap_unusable`: the system does not let Bubblewrap make a sandbox. Containers usually forbid it. Ubuntu 24.04 also needs a profile from the package `apparmor-profiles`:

```sh
sudo apt-get install apparmor-profiles
sudo ln -s /usr/share/apparmor/extra-profiles/bwrap-userns-restrict /etc/apparmor.d/
sudo apparmor_parser -r /etc/apparmor.d/bwrap-userns-restrict
```

`synth-code serve-mcp --confined` needs the same Bubblewrap for its reviewers. Without it, `--confined` is refused with `advisor_sandbox_platform_unsupported` and nothing starts. It never runs them outside the sandbox.

Docker's usual settings forbid Bubblewrap. A container that should use it needs both of these options. The first one lifts Docker's own system call filter from everything in the container:

```sh
docker run --security-opt seccomp=unconfined --security-opt systempaths=unconfined ...
```

## What is included

Synth Code runs a core agent alongside default-on side agents (**Manager**, **Advisor**, and **Visualizer**). Inkling runs through your Synth account (`/login synth`) and GPT runs through your ChatGPT sign-in (`/login codex`); side agents default to Inkling through your Synth plan, and you can switch routes with `/providers set synth|codex core|side|both` or toggle side agents off with `synth-code side-agents off`. Every workspace write, paid launch, and MCP server write tool waits for your approval.

Public releases include bundled plugin packs (`core`, `glyph`, `subagents`, `harbor`, `hillclimb`, `containers`, `jobs`, `econ`, `pressure`, `tanha`, `tracepress`, `dspy`, and `gepa-ai`), Glyph visual views (targeting `synth-glyph` 0.0.6), Rex Lua pane controls, memory and research records, saved Temper review workflows, local resource review (pause and dispute), hosted artifact sharing, and MCP support (see [MCP servers](MCP.md) and [Customize](CUSTOMIZE.md)).

`synth-code desktop install` builds the macOS Desktop companion from the Python package. The local speech model is separate. Use the matching companion version to share a session with the terminal. Keyboard input works with microphone access denied. Local dictation processes audio on the Mac. Sending a transcript to Manager sends the text to Inkling 2 Mini through Synth.

For DSPy and gepa-ai workflows, Core can propose confined Python jobs using `script_launch`. Approval binds the script and input bytes by SHA-256. The job waits for your approval, and Core can read the results with `script_result`.

Hosted Synth Index, hosted cloud swarms (`swarm-start`/`swarm-file`/`swarm-result`), and MCP approval grants are outside the public edition. See the [changelog](../CHANGELOG.md). For the optional Rex integration and research lab, see [Rex Lua setup](CUSTOMIZE.md#rex-lua-setup).

## Install

### Install with uv

```sh
uv tool install synth-code
```

This installs the `synth-code` CLI and the `synth-code-daemon` background runtime launcher into your `uv` tool bin directory.

Synth sign-in is part of the base install. The `synth` extra (`synth-code[synth]`) remains an empty compatibility alias and is not needed.

### Install with the hosted bootstrap script

```sh
curl -fsSL https://www.usesynth.ai/synth-code/install.sh | sh
```

To check the script first, compare our site's copy with the one on GitHub. It runs only if they match:

```sh
curl -fsSLO https://www.usesynth.ai/synth-code/install.sh
curl -fsSL https://raw.githubusercontent.com/synth-laboratories/synth-code/main/install.sh | cmp - install.sh &&
  sh install.sh
```

If they differ, a release may be going up: try again in an hour, or put the release's tag, such as `synth-code-v0.0.9`, in place of `main`. The script lists the SHA-256 of every installer file it fetches and refuses any other.

Installing and updating need no sign-in.

The installer and `synth-code update` use a release only when all of this holds:

- PyPI's attestation shows that the wheel was published by `publish.yml` in `synth-laboratories/synth-code`, from `main`, in the `pypi` environment. Nightlies need `nightly.yml`, the `nightly` branch and `pypi-nightly`.
- Every dependency matches a checksum in the list inside that wheel.
- The release is not older than the installed one, or you named it with `--version`.

Otherwise they stop with the reason and leave the installed version as it was. The same holds when an install is interrupted, the disk fills up or the network fails: run the same command again. No option skips the check. `uv tool install` checks neither the attestation nor the list.

### Update from v0.0.6 or earlier

Run `synth-code update`, or the install command again. The older updater does not check who published v0.0.9. The install command does. If `synth-code update` stops with `install_io_failed`, or v0.0.6 does not start at all (it does not on Python 3.11), use the install command. Your sessions stay.

### Check a release by hand

To rely on neither our site nor the installer, check a wheel with tools you already trust, from another machine if you like. You need `uv` and the wheel's name.

```sh
VERSION=0.0.9
WHEEL=synth_code-$VERSION-py3-none-macosx_15_0_arm64.whl   # Linux: manylinux_2_34_x86_64
uvx --from pypi-attestations==0.0.30 pypi-attestations verify pypi \
  --repository https://github.com/synth-laboratories/synth-code "pypi:$WHEEL"
```

`OK` means that a workflow of that repository published the wheel. The command does not check which workflow or environment. To see both, open `https://pypi.org/integrity/synth-code/VERSION/WHEEL/provenance` with your version and wheel name, and look for `"workflow":"publish.yml"` and `"environment":"pypi"`. The same page on PyPI, under **Download files**, shows the wheel's SHA-256.

After that check, `uv tool install synth-code==0.0.9` installs from PyPI without our site.

### Install the macOS Desktop app (macOS 15+ Apple Silicon)

Install the matching native `Synth Code.app` companion from the installed package. It builds locally with Apple's Swift toolchain (`xcode-select --install` if you do not already have Xcode Command Line Tools); there is no app to download:

```sh
synth-code desktop install
synth-code desktop open
synth-code desktop doctor
```

Update or remove the local desktop companion at any time with `synth-code desktop update` and `synth-code desktop uninstall`.

### Research notebook in the macOS app

`synth-code desktop install` builds the research notebook into the app. It needs Python 3.11 or later, which the CLI already uses.

- Lean checks need your own Lean 4 installation.
- Paper builds need TeX Live or MacTeX.
- A copy of a built paper that is safe to hand off needs nothing more. The app carries the PDF library it uses.

The app keeps notebooks in `~/.local/share/synth-code/notebook/library`, or under `$XDG_DATA_HOME` if you set it. `synth-code desktop uninstall` leaves that folder in place.

Licences for the third-party code in the package and the app are in `THIRD_PARTY_NOTICES.txt`, in the `synth_code` package folder and in the app under `Contents/Resources/Notebook`.

### PATH for Rex and external hosts

External hosts such as Rex and MCP clients often start commands without loading an interactive shell profile. Check where `uv` places `synth-code` and `synth-code-daemon`, and add that directory to your `PATH`:

```sh
uv tool dir --bin
uv tool update-shell
```

If your host still cannot resolve `synth-code`, add `export PATH="$(uv tool dir --bin):$PATH"` to your login profile (`~/.zprofile`, `~/.zshrc`, or `~/.profile`) and open a new terminal.

The macOS command-line runtime uses an ad hoc signature and is not notarized.

## Sign in

```sh
synth-code login
```

This opens your browser to finish the sign-in and sets up Inkling. On a machine without a browser, run `synth-code login --device`: it prints a device code and a URL to open elsewhere. You can also authenticate ChatGPT inside the app with `/login codex` (never an API key).

- `synth-code account` shows your account, plan and balance.
- `synth-code logout` signs out.

Inside Synth Code, `/login synth` signs in through your browser and falls back to a device code; `/login synth device` forces the device code. `/login status` shows what is signed in.

See [SECURITY.md](../SECURITY.md) and [Data and network](NETWORK.md) for what the sign-in allows and what is sent.

## Run

```sh
synth-code --workspace "$PWD"
```

When Inkling wants to create or replace a file, the turn pauses and shows the proposed change. Approve it and the file is written; deny it and the file is left untouched and Inkling is told the change was denied. Approved changes are journaled, so detaching and reattaching (`synth-code --workspace "$PWD" attach`) shows the committed history without sending the turn again.

## Privacy

<!-- model-privacy:begin (generated from python/synth_code/model_privacy.py) -->

**Inkling 2 Mini**. Shoal keeps Free-plan prompts and outputs temporarily in memory. Served by Synth or Prime Intellect via OpenRouter. Shoal requests zero retention and no data collection on OpenRouter. OpenRouter's policy and exceptions apply. [OpenRouter retention policy](https://openrouter.ai/docs/guides/features/zdr) (read 2026-12-11).

Shoal may retain usage metadata. Synth Code saves run history locally.

<!-- model-privacy:end -->

## Usage and billing

Each Inkling turn records a usage receipt: the model, the Synth receipt id for each step, and the accounting fields as Synth reported them. A field Synth did not report is shown as unreported, not as zero. Synth enforces the included allowance on the server.

## Upgrade

For an unpinned `uv` installation:

```sh
uv tool upgrade synth-code
```

For an installation managed by the hosted bootstrap installer:

```sh
synth-code update
synth-code update --rollback   # restore the previous release if needed
```

If you use the macOS Desktop companion, run `synth-code desktop update` after upgrading to rebuild `Synth Code.app` from the new package.

If you use Rex, run `synth-code rex enable` after upgrading to refresh `~/.config/rex/synth_code.lua`.

## Uninstall

If you installed the macOS Desktop companion, remove it first with `synth-code desktop uninstall`.

After `uv tool install`:

```sh
synth-code runtimes stop --all
uv tool uninstall synth-code
```

After the hosted bootstrap script:

```sh
synth-code runtimes stop --all
rm "$(uv tool dir --bin)/synth-code" "$(uv tool dir --bin)/synth-code-daemon"
rm -rf "${XDG_DATA_HOME:-$HOME/.local/share}/synth-code/install"
```

Upgrade and uninstall leave these in place:

- Run history: one directory per workspace under `~/.local/state/synth-code/` (or `$XDG_STATE_HOME/synth-code/`).
- Synth credentials: `~/.config/synth/credentials.json`.
- Optional Rex module: run `synth-code rex uninstall` first. It removes `~/.config/rex/synth_code.lua` and its line in `init.lua`.

Delete them yourself if you want them gone.

## Convert v0.01 history

Save a v0.01 run as a read-only HTML transcript:

```sh
synth-code convert-v0.01-history STORE DEST
```

`STORE` is the v0.01 store directory. `DEST` is where the transcript is written.
