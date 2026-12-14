#!/bin/sh
set -eu

HOME_DIR="${HOME:-$(cd ~ && pwd)}"
export CODEX_HOME="${CODEX_SUPERVISOR_HOME:-${CODEX_HOME:-$HOME_DIR/.config/codex-supervisor}}"
mkdir -p "$CODEX_HOME" && chmod 700 "$CODEX_HOME" 2>/dev/null || true

if [ -z "${OPENAI_API_KEY:-}" ] && [ -f "$CODEX_HOME/openai.env" ]; then
    OPENAI_API_KEY=$(sed -n '
        /^[[:space:]]*OPENAI_API_KEY=/ {
            s/^[[:space:]]*OPENAI_API_KEY=[[:space:]]*//
            s/[[:space:]]*$//
            p
            q
        }
    ' "$CODEX_HOME/openai.env")
    case "$OPENAI_API_KEY" in
        \"*\"|\'*\')
            OPENAI_API_KEY=${OPENAI_API_KEY#?}
            OPENAI_API_KEY=${OPENAI_API_KEY%?}
            ;;
    esac
    if [ -n "$OPENAI_API_KEY" ]; then
        export OPENAI_API_KEY
    fi
fi

export PATH="${PATH:+$PATH:}/opt/homebrew/bin:/usr/local/bin:$HOME_DIR/.local/bin:$HOME_DIR/.npm-global/bin:$HOME_DIR/.volta/bin"
CODEX_BIN=${CODEX_SUPERVISOR_BIN:-}
if [ -z "$CODEX_BIN" ] || [ ! -f "$CODEX_BIN" ] || [ ! -x "$CODEX_BIN" ]; then
    CODEX_BIN=$(command -v codex || true)
fi
if [ -z "$CODEX_BIN" ] && [ -x /Applications/Codex.app/Contents/Resources/codex ]; then
    CODEX_BIN=/Applications/Codex.app/Contents/Resources/codex
fi
if [ -z "$CODEX_BIN" ]; then
    printf '%s\n' 'Codex CLI not found. Install via npm i -g @openai/codex or Codex.app, or set CODEX_SUPERVISOR_BIN.' >&2
    exit 127
fi
case "$CODEX_BIN" in
    /*) ;;
    *) CODEX_BIN="$(pwd)/$CODEX_BIN" ;;
esac

cd "$HOME_DIR"
exec "$CODEX_BIN" mcp-server -c approval_policy="never"
