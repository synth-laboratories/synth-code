#!/bin/sh
# Serve this with installer.py and releases.json from the same release directory.
set -eu

fail() {
    printf '{"error":{"code":"%s","service":"installer","stage":"bootstrap"}}\n' "$1" >&2
    exit 2
}

case "$(uname -s)/$(uname -m)" in
    Darwin/arm64 | Linux/x86_64) ;;
    *) fail unsupported_platform ;;
esac

yes=false
for argument in "$@"; do
    case "$argument" in
        --yes) yes=true ;;
        --no-modify-path | --version | --version=* | --channel | --channel=*) ;;
        -*) fail invalid_install_option ;;
    esac
done

work=$(mktemp -d) || fail bootstrap_directory_failed
trap 'rm -rf "$work"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
base=${SYNTH_CODE_RELEASES:-https://www.usesynth.ai/synth-code}
case "$base" in
    https://* | file:///*) ;;
    *) fail installer_source_invalid ;;
esac
curl -fsSL --proto '=https,file' --max-time 30 "$base/installer.py" -o "$work/installer.py" ||
    fail installer_download_failed

if ! command -v uv >/dev/null 2>&1; then
    if [ "$yes" = false ]; then
        printf 'Install uv to download Synth Code? [y/N] ' >&2
        IFS= read -r answer </dev/tty || fail uv_required
        case "$answer" in
            y | Y | yes | YES) ;;
            *) fail uv_required ;;
        esac
    fi
    curl -fsSL --proto '=https' --max-time 30 https://astral.sh/uv/install.sh -o "$work/uv.sh" ||
        fail uv_download_failed
    UV_NO_MODIFY_PATH=1 UV_INSTALL_DIR="$HOME/.local/bin" sh "$work/uv.sh" ||
        fail uv_install_failed
    export PATH="$HOME/.local/bin:$PATH"
fi

NETRC=/dev/null UV_KEYRING_PROVIDER=disabled uv --no-config run --no-project --python '>=3.11' --no-progress "$work/installer.py" "$@"
