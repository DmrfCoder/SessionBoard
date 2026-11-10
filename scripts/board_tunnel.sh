#!/bin/sh
# Called by the existing macOS LaunchAgent. Keep one reverse tunnel process.
target=${BOARD_TUNNEL_TARGET:-root@47.113.223.247}
case "$target" in
  *@10.*) /usr/bin/kinit -q </dev/null >/dev/null 2>&1 || true ;;
esac
exec /usr/bin/ssh -N \
  -o BatchMode=yes \
  -o ExitOnForwardFailure=yes \
  -o ServerAliveInterval=15 \
  -o ServerAliveCountMax=3 \
  -o StrictHostKeyChecking=yes \
  -R 127.0.0.1:50542:127.0.0.1:50544 \
  "$target"
