#!/bin/sh
# Run the menu bar app in development mode against this repository checkout
# (docs/design/macos-app.md section 9).
#
#   macos/scripts/run-dev.sh                       status item, until you quit it
#   macos/scripts/run-dev.sh --headless --exit-after 20
#                                                   no status item; quit after 20 s
#
# Defaults, each overridable with the variable named:
#   TATAI_DEV_PYTHON    /usr/bin/python3 (system Python)
#   TATAI_DEV_DATA_DIR  $TMPDIR/tatai-menubar-dev/data
#   TATAI_DEV_PORT      50650 (the app refuses 50542-50544)
#
# The service it supervises is a preview instance (D11): its own data directory
# and port, no LaunchAgent, no login item, no hook ever points at it.
set -eu

macos=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
repository=$(CDPATH= cd -- "$macos/.." && pwd)

# agent-rules.md section 3: variables a host or the production board injects
# would make the service connect to, or pose as, the production board.
exec env -u SESSION_BOARD_CLI_RUNNER -u SESSION_BOARD_ROOT_SESSION -u BOARD_DATA_DIR -u BOARD_PORT \
    -u PLUGIN_DATA -u CLAUDECODE -u CLAUDE_CODE_ENTRYPOINT -u CLAUDE_EFFORT \
    TATAI_DEV_REPO="$repository" \
    swift run --package-path "$macos" TataiMenuBar --dev "$@"
