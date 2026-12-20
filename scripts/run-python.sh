#!/bin/sh
set -e

# Resolve the independent SessionBoard Python interpreter without triggering
# macOS's /usr/bin/python3 developer-tools stub dialog.
WAIT_MODE=0
if [ "${1:-}" = "--wait" ]; then
    WAIT_MODE=1
    shift
fi

[ "$#" -gt 0 ] || exit 0

DATA_DIR="${BOARD_DATA_DIR:-${HOME:-}/.codex/session-board-ui}"
WAIT_SLEEP="${RUN_PYTHON_WAIT_SLEEP:-5}"
STUB_PY="${RUN_PYTHON_STUB_PATH:-/usr/bin/python3}"
CLT_PY="${RUN_PYTHON_CLT_CHECK:-/Library/Developer/CommandLineTools/usr/bin/python3}"
XCODE_PY="${RUN_PYTHON_XCODE_CHECK:-/Applications/Xcode.app/Contents/Developer/usr/bin/python3}"
CR="$(printf '\r')"

SLEEP_PID=""
if [ "$WAIT_MODE" -eq 1 ]; then
    trap 'if [ -n "$SLEEP_PID" ]; then kill "$SLEEP_PID" 2>/dev/null || true; fi; exit 0' TERM INT HUP
fi

is_usable_file() {
    [ -n "$1" ] && [ -f "$1" ] && [ ! -d "$1" ] && [ -x "$1" ]
}

RESOLVED=""
resolve_interpreter() {
    RESOLVED=""
    if [ -f "$DATA_DIR/service-disabled.json" ] && [ ! -d "$DATA_DIR/service-disabled.json" ]; then
        return 1
    fi

    INTERP_FILE="$DATA_DIR/runtime/interpreter"
    if [ -f "$INTERP_FILE" ] && [ ! -d "$INTERP_FILE" ]; then
        INTERP=""
        IFS= read -r INTERP < "$INTERP_FILE" || true
        INTERP="${INTERP%$CR}"
        case "$INTERP" in
            /*)
                if is_usable_file "$INTERP"; then
                    RESOLVED="$INTERP"
                    return 0
                fi
                ;;
        esac
    fi

    if [ -f "$DATA_DIR/service-owner.json" ] && [ ! -d "$DATA_DIR/service-owner.json" ]; then
        return 1
    fi

    PY="$(command -v python3 2>/dev/null || true)"
    if [ "$(uname -s 2>/dev/null || true)" = "Darwin" ] && [ "$PY" = "$STUB_PY" ] && [ ! -x "$CLT_PY" ] && [ ! -x "$XCODE_PY" ]; then
        return 1
    fi
    if is_usable_file "$PY"; then
        RESOLVED="$PY"
        return 0
    fi
    return 1
}

while :; do
    if resolve_interpreter && [ -n "$RESOLVED" ]; then
        exec "$RESOLVED" "$@"
    fi
    if [ "$WAIT_MODE" -ne 1 ]; then
        exit 0
    fi
    sleep "$WAIT_SLEEP" </dev/null &
    SLEEP_PID=$!
    wait "$SLEEP_PID" 2>/dev/null || true
    SLEEP_PID=""
done
