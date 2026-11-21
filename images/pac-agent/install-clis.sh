#!/usr/bin/env bash
# install-clis.sh DEST CLI... -- install the named agent CLIs (claude, codex, agy) into DEST,
# root-owned, mode 0755. Uses each vendor's published installer or release; fails if any
# requested CLI can't be installed.
set -euo pipefail
DEST=${1:?destination directory}; shift
install -d -m 0755 "$DEST"
work=$(mktemp -d); trap 'rm -rf "$work"' EXIT
export HOME="$work/home"; mkdir -p "$HOME/.local/bin"
arch=$(uname -m)
for cli in "$@"; do
  case "$cli" in
    claude)
      curl -fsSL --retry 3 https://claude.ai/install.sh | bash
      install -m 0755 "$(readlink -f "$HOME/.local/bin/claude")" "$DEST/claude" ;;
    codex)
      for bin in codex codex-code-mode-host; do
        tgz="$bin-$arch-unknown-linux-musl"
        curl -fsSL --retry 3 -o "$work/$bin.tgz" "https://github.com/openai/codex/releases/latest/download/$tgz.tar.gz"
        tar -C "$work" -xzf "$work/$bin.tgz"
        install -m 0755 "$work/$tgz" "$DEST/$bin"
      done ;;
    agy)
      curl -fsSL --retry 3 https://antigravity.google/cli/install.sh | bash -s -- --dir "$work/agy"
      install -m 0755 "$(readlink -f "$work/agy/agy")" "$DEST/agy" ;;
    *) echo "unknown CLI: $cli (claude, codex, agy)" >&2; exit 2 ;;
  esac
  echo "installed $cli"
done
