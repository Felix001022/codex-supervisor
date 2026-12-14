#!/bin/sh
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
PLUGIN_DIR="$(dirname -- "$SCRIPT_DIR")"
HOME_DIR="${HOME:-$(cd ~ && pwd)}"
export CODEX_HOME="${CODEX_SUPERVISOR_HOME:-${CODEX_HOME:-$HOME_DIR/.config/codex-supervisor}}"

export PATH="${PATH:+$PATH:}/opt/homebrew/bin:/usr/local/bin:$HOME_DIR/.volta/bin:$HOME_DIR/.local/bin"
NODE_BIN=${CODEX_SUPERVISOR_NODE:-}
if [ -z "$NODE_BIN" ] || [ ! -f "$NODE_BIN" ] || [ ! -x "$NODE_BIN" ]; then
    NODE_BIN=$(command -v node || true)
fi
if [ -z "$NODE_BIN" ]; then
    NVM_DIR="$HOME_DIR/.nvm/versions/node"
    NVM_VERSION=$(
        for CANDIDATE in "$NVM_DIR"/*/bin/node; do
            if [ -f "$CANDIDATE" ] && [ -x "$CANDIDATE" ]; then
                VERSION=${CANDIDATE%/bin/node}
                VERSION=${VERSION##*/}
                printf '%s/%s\n' "${VERSION#v}" "$VERSION"
            fi
        done | LC_ALL=C sort -t . -k1,1n -k2,2n -k3,3n | tail -n 1
    )
    if [ -n "$NVM_VERSION" ]; then
        NODE_BIN="$NVM_DIR/${NVM_VERSION#*/}/bin/node"
    fi
fi
if [ -z "$NODE_BIN" ] && [ -x /Applications/Codex.app/Contents/Resources/node ]; then
    NODE_BIN=/Applications/Codex.app/Contents/Resources/node
fi
if [ -z "$NODE_BIN" ]; then
    printf '%s\n' 'Node.js not found. Install Node.js 18+ or set CODEX_SUPERVISOR_NODE.' >&2
    exit 127
fi
case "$NODE_BIN" in
    /*) ;;
    *) NODE_BIN="$(pwd)/$NODE_BIN" ;;
esac

cd "$HOME_DIR"
exec "$NODE_BIN" "$PLUGIN_DIR/mcp/router_mcp.mjs"
