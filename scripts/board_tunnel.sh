#!/bin/sh
# Called by the existing macOS LaunchAgent. Keep one reverse tunnel process.
target=${BOARD_TUNNEL_TARGET:-root@47.113.223.247}
data=${BOARD_DATA_DIR:-$HOME/.codex/session-board-ui}
key="$data/tunnel-ed25519"
# Each Mac forwards to its own server port (and gateway path); default 50542.
port=50542
if [ -f "$data/tunnel-remote-port" ]; then
  port=$(tr -d ' \n\r' < "$data/tunnel-remote-port")
  case "$port" in
    ''|*[!0-9]*) echo "invalid tunnel-remote-port" >&2; exit 64 ;;
  esac
  if [ "$port" -lt 1024 ] || [ "$port" -gt 65535 ]; then echo "invalid tunnel-remote-port" >&2; exit 64; fi
fi
set -- -N \
  -o BatchMode=yes \
  -o ExitOnForwardFailure=yes \
  -o ServerAliveInterval=15 \
  -o ServerAliveCountMax=3 \
  -o StrictHostKeyChecking=yes \
  -R "127.0.0.1:$port:127.0.0.1:50544"
if [ -f "$key" ]; then
  # Use only the board's dedicated, server-restricted forwarding key. Ignore
  # ~/.ssh/config so a broader maintenance identity is never offered.
  set -- -F /dev/null -i "$key" -o IdentitiesOnly=yes \
    -o UserKnownHostsFile="$HOME/.ssh/known_hosts" "$@"
fi
case "$target" in
  *@10.*) /usr/bin/kinit -q </dev/null >/dev/null 2>&1 || true ;;
esac
if [ -n "$BOARD_TUNNEL_DRY_RUN" ]; then
  printf '%s\n' "$@" "$target"
  exit 0
fi
exec /usr/bin/ssh "$@" "$target"
