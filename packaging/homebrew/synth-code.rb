# typed: false
# frozen_string_literal: true

class SynthCode < Formula
  desc "Synth Code CLI and daemon runtime"
  homepage "https://www.usesynth.ai/synth-code"
  version "{{VERSION}}"
  url "{{CLI_WHEEL_URL}}", using: :nounzip
  sha256 "{{CLI_WHEEL_SHA256}}"
  license "Apache-2.0"

  depends_on arch: :arm64
  depends_on macos: :sequoia
  depends_on "uv"

  ENTRYPOINTS = %w[
    synth-code
    synth-code-daemon
    synth-econ
    synth-portal
    synth-trajectory
  ].freeze

  def install
    wheel = cached_download.basename.to_s
    libexec.install cached_download => wheel

    helper = libexec/"synth-code-exec"
    helper.write <<~SH
      #!/bin/sh
      set -eu
      if [ "$#" -lt 1 ]; then
        printf 'synth-code-exec: entrypoint name required\\n' >&2
        exit 2
      fi
      ENTRYPOINT="$1"
      shift
      case "$ENTRYPOINT" in
        #{ENTRYPOINTS.join("|")}) ;;
        *)
          printf 'synth-code-exec: unsupported entrypoint: %s\\n' "$ENTRYPOINT" >&2
          exit 2
          ;;
      esac
      TOOL_HOME="${XDG_DATA_HOME:-$HOME/.local/share}/synth-code/homebrew/#{version}"
      VENV="$TOOL_HOME/venv"
      WHEEL="#{libexec}/#{wheel}"
      if [ ! -x "$VENV/bin/synth-code" ] || [ ! -x "$VENV/bin/$ENTRYPOINT" ]; then
        if [ ! -f "$WHEEL" ]; then
          printf 'synth-code: wheel missing: %s\\n' "$WHEEL" >&2
          exit 2
        fi
        if ! PATH="#{Formula["uv"].opt_bin}${PATH:+:$PATH}" command -v uv >/dev/null 2>&1; then
          printf 'synth-code: uv is required to bootstrap runtime\\n' >&2
          exit 2
        fi
        mkdir -p "$TOOL_HOME"
        STAGE="$TOOL_HOME/venv.tmp.$$"
        trap 'rm -rf "$STAGE"' EXIT
        trap 'exit 130' INT
        trap 'exit 143' TERM
        rm -rf "$STAGE"
        PATH="#{Formula["uv"].opt_bin}${PATH:+:$PATH}" NETRC=/dev/null UV_KEYRING_PROVIDER=disabled uv --no-config venv --quiet --python '>=3.11' --no-progress "$STAGE"
        PATH="#{Formula["uv"].opt_bin}${PATH:+:$PATH}" NETRC=/dev/null UV_KEYRING_PROVIDER=disabled uv --no-config pip install --quiet --no-progress --python "$STAGE/bin/python" "$WHEEL"
        if [ ! -x "$STAGE/bin/synth-code" ]; then
          printf 'synth-code: staged venv missing entrypoint: synth-code\\n' >&2
          exit 2
        fi
        for ep in #{ENTRYPOINTS.reject { |e| e == "synth-code" }.join(" ")}; do
          if [ ! -x "$STAGE/bin/$ep" ]; then
            printf 'synth-code: staged venv missing entrypoint: %s\\n' "$ep" >&2
            exit 2
          fi
        done
        if [ ! -e "$VENV" ]; then
          if ! mv "$STAGE" "$VENV"; then
            if [ ! -x "$VENV/bin/synth-code" ] || [ ! -x "$VENV/bin/$ENTRYPOINT" ]; then
              printf 'synth-code: failed to install runtime venv at %s\\n' "$VENV" >&2
              exit 2
            fi
          fi
          rm -rf "$VENV/venv.tmp.$$"
        fi
        rm -rf "$STAGE"
        trap - EXIT INT TERM
      fi
      if [ ! -x "$VENV/bin/$ENTRYPOINT" ]; then
        printf 'synth-code: runtime entrypoint missing: %s\\n' "$VENV/bin/$ENTRYPOINT" >&2
        exit 2
      fi
      exec "$VENV/bin/$ENTRYPOINT" "$@"
    SH
    chmod 0755, helper

    ENTRYPOINTS.each do |entrypoint|
      wrapper = bin/entrypoint
      wrapper.write <<~SH
        #!/bin/sh
        exec "#{helper}" "#{entrypoint}" "$@"
      SH
      chmod 0755, wrapper
    end
  end

  test do
    ENTRYPOINTS.each do |entrypoint|
      assert_predicate bin/entrypoint, :executable?
    end
    assert_match version.to_s, shell_output("#{bin}/synth-code --version")
  end
end
