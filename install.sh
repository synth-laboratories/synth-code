#!/bin/sh
# Serve this with releases.json and the files listed below from the same release directory.
# Everything is inside main, so a download that stops part way runs nothing.
set -eu
IFS=$(printf ' \t\n_')
IFS=${IFS%_}

# What this script runs, by SHA-256. scripts/pin_installer.py writes these lines.
FILES="
installer.py:cd16d0ac582ef07577f1627e8a9515819bae01d10c298abe3495379640bef5d2
install_errors.py:8b1bc95c627d98ee184318c11681ade0ac1006aa0389c5add3c738f91b372120
install_generation.py:214eab6849c205efebfe4a9709a0bfc78e70af35a7af096a52f06c84b967e581
release_check.py:f5ae7169498b1c854bb80e51c92ff48e4097a2daec34555d512209ed1c8a43fd
release_verifier.py:a82f897d3abce35328380b1dbc7549e85f7b559bee214a63034be58d25849f17
release_check.lock:81b1f5cc2add6c41c753f4aaf9227e7e68745096b010b4bd8ed84c3e7409566f
"
# The oldest glibc the Linux wheel runs on. scripts/pin_installer.py copies it from installer.py.
GLIBC_MIN=2.34
# uv, when this machine has none: one version, checked against its published SHA-256.
UV_VERSION=0.13.4
# The Python uv downloads when this machine has none of the accepted ones. Both are copied from release_check.py.
PYTHON_TESTED=3.14
PYTHON_ACCEPTED='cpython>=3.11,<3.15'

# json_escape TEXT: escape backslashes and double quotes for a JSON string literal.
json_escape() {
    s=$1
    out=
    while :; do
        case "$s" in
            *\\*)
                out="${out}${s%%\\*}\\\\"
                s=${s#*\\}
                ;;
            *)
                out="${out}${s}"
                break
                ;;
        esac
    done
    s=$out
    out=
    while :; do
        case "$s" in
            *\"*)
                out="${out}${s%%\"*}\\\""
                s=${s#*\"}
                ;;
            *)
                out="${out}${s}"
                break
                ;;
        esac
    done
    printf '%s' "$out"
}

# fail CODE DETAIL: a sentence for a person at a terminal, one JSON line for a program.
fail() {
    if [ -t 2 ]; then
        printf '\n%s Nothing was installed or changed.\n(%s)\n' "$2" "$1" >&2
    else
        code_escaped=$(json_escape "$1")
        detail_escaped=$(json_escape "$2")
        printf '{"error":{"code":"%s","service":"installer","stage":"bootstrap","detail":"%s Nothing was installed or changed."}}\n' "$code_escaped" "$detail_escaped" >&2
    fi
    exit 2
}

# download URL FILE SECONDS PROTOCOLS REDIRECTS
download() {
    host=${1#*://}
    host=${host%%/*}
    result=0
    curl -fsSL --proto "$4" --max-redirs "$5" --max-time "$3" -o "$2" "$1" || result=$?
    case "$result" in
        0) ;;
        22) fail site_refused "$host does not have ${1##*/} now. Try again later." ;;
        23) fail disk_full "The disk is full. Free 1 GB and try again." ;;
        37) fail release_file_missing "${1##*/} is not in the release folder." ;;
        47) fail release_redirect_refused "$host redirected the download. A sign-in page on this network can do that. Open a web page to sign in, then try again." ;;
        60) fail connection_untrusted "The connection to $host is not trusted. This computer's time is $(date '+%Y-%m-%d %H:%M'); if that is wrong, correct it. If it is right, use another network." ;;
        *) fail network_unavailable "Could not download from $host. Check the network connection and try again." ;;
    esac
}

sha256_of() {
    if command -v sha256sum >/dev/null 2>&1; then
        out=$(sha256sum "$1") || fail sha256_failed "Could not verify the SHA-256 checksum of ${1##*/}."
    elif command -v shasum >/dev/null 2>&1; then
        out=$(shasum -a 256 "$1") || fail sha256_failed "Could not verify the SHA-256 checksum of ${1##*/}."
    else
        fail sha256_tool_missing "Synth Code needs sha256sum or shasum to verify downloads. Install coreutils or perl and try again."
    fi
    printf '%s\n' "${out%% *}"
}

# Refuse an old or missing glibc before uv and Python are downloaded for nothing. A system
# without getconf goes on: installer.py asks the C library itself.
check_glibc() {
    command -v getconf >/dev/null 2>&1 || return 0
    libc=$(getconf GNU_LIBC_VERSION 2>/dev/null) || libc=
    case "$libc" in
        "glibc "[0-9]*.[0-9]*) ;;
        *) fail glibc_missing "Synth Code needs a Linux with glibc, such as Ubuntu 24.04. This one uses another C library." ;;
    esac
    found=${libc#glibc }
    minor=${found#*.}
    minor=${minor%%[!0-9]*}
    if [ "${found%%.*}" -lt "${GLIBC_MIN%%.*}" ] ||
        { [ "${found%%.*}" -eq "${GLIBC_MIN%%.*}" ] && [ "$minor" -lt "${GLIBC_MIN#*.}" ]; }; then
        fail glibc_too_old "Synth Code needs glibc $GLIBC_MIN or later, as in Ubuntu 22.04. This computer has $libc."
    fi
}

install_uv() {
    case "$system" in
        Darwin/arm64)
            uv_target=aarch64-apple-darwin
            uv_sha256=e0b1d4743ce64c55d9f0f4a444afa6b81125680070ee04e853fcd0f6c1ebf8f1
            ;;
        *)
            uv_target=x86_64-unknown-linux-gnu
            uv_sha256=2b428396f12572d4429cf210ca234dd599a33b3af0958a4d5ed569d63e3f344f
            ;;
    esac
    if [ "$yes" = false ]; then
        printf 'Install uv to download Synth Code? [y/N] ' >&2
        { IFS= read -r answer </dev/tty; } 2>/dev/null || answer=n
        case "$answer" in
            y | Y | yes | YES) ;;
            *) fail uv_required "Synth Code needs uv. Run this again and answer y, or install uv from https://docs.astral.sh/uv/ first." ;;
        esac
    fi
    download "https://github.com/astral-sh/uv/releases/download/$UV_VERSION/uv-$uv_target.tar.gz" "$work/uv.tar.gz" 120 '=https' 5
    actual=$(sha256_of "$work/uv.tar.gz")
    [ "$actual" = "$uv_sha256" ] ||
        fail uv_checksum_mismatch "The downloaded uv is not the expected file. A proxy on this network can change a download. Try again from another network."
    uv_failed="Could not put uv in $HOME/.local/bin. Check that the disk has room and that you can write there."
    { tar -xzf "$work/uv.tar.gz" -C "$work" && mkdir -p "$HOME/.local/bin"; } || fail uv_install_failed "$uv_failed"
    for tool in uvx uv; do
        # Renamed into place: a copy over a running program breaks it. Named by process: two installs may run at once.
        new="$HOME/.local/bin/.$tool.$$.new"
        { cp "$work/uv-$uv_target/$tool" "$new" && chmod 755 "$new" && mv -f "$new" "$HOME/.local/bin/$tool"; } ||
            fail uv_install_failed "$uv_failed"
    done
    export PATH="$HOME/.local/bin:$PATH"
}

main() {
    system="$(uname -s)/$(uname -m)"
    case "$system" in
        Darwin/arm64 | Linux/x86_64) ;;
        *) fail unsupported_platform "Synth Code runs on Apple silicon Macs and x86-64 Linux. This computer is $system." ;;
    esac
    [ "$system" != Linux/x86_64 ] || check_glibc
    yes=false
    for argument in "$@"; do
        case "$argument" in
            --yes) yes=true ;;
            --no-modify-path | --version | --version=* | --channel | --channel=*) ;;
            -*) fail invalid_install_option "The options are --yes, --no-modify-path, --version X.Y.Z and --channel nightly." ;;
        esac
    done
    base=${SYNTH_CODE_RELEASES:-https://www.usesynth.ai/synth-code}
    case "$base" in
        https://* | file:///*) ;;
        *) fail installer_source_invalid "SYNTH_CODE_RELEASES must be an https:// or file:// address." ;;
    esac
    [ -d "${HOME:-}" ] || fail home_missing "Synth Code installs into your home folder, but HOME does not name a folder on this computer."
    command -v curl >/dev/null 2>&1 || fail curl_missing "Synth Code needs curl to download. Install curl and try again."
    command -v sha256sum >/dev/null 2>&1 || command -v shasum >/dev/null 2>&1 ||
        fail sha256_tool_missing "Synth Code needs sha256sum or shasum to verify downloads. Install coreutils or perl and try again."

    new=
    work=$(mktemp -d) || fail bootstrap_directory_failed "Could not make a temporary folder. Check that the disk has room."
    trap 'rm -rf "$work"; [ -z "$new" ] || rm -f "$new"' EXIT
    trap 'exit 129' HUP
    trap 'exit 130' INT
    trap 'exit 143' TERM
    for entry in $FILES; do
        file=${entry%%:*}
        download "$base/$file" "$work/$file" 30 '=https,file' 0
        actual=$(sha256_of "$work/$file")
        [ "$actual" = "${entry#*:}" ] ||
            fail installer_checksum_mismatch "$file is not the file this install.sh was made for. A new release may be going up. Get install.sh again in a few minutes."
    done
    export SYNTH_CALLER_PATH="$PATH"
    command -v uv >/dev/null 2>&1 || install_uv
    python=$PYTHON_TESTED
    [ -z "$(uv --no-config python list --only-installed "$PYTHON_ACCEPTED" 2>/dev/null)" ] || python=$PYTHON_ACCEPTED
    # `uv run` takes a Python from the .venv of the folder this is started in, `uv venv` never does. So it is named by its path.
    export NETRC=/dev/null UV_KEYRING_PROVIDER=disabled
    uv --no-config venv --quiet --no-project --python "$python" --no-progress "$work/python"
    uv --no-config run --no-project --python "$work/python/bin/python" --no-progress "$work/installer.py" "$@"
}

# One unit to the shell: cut short, it is a syntax error and not a shorter command.
{ main "$@"; }
