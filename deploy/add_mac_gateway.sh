#!/bin/bash
# Add one more Mac's board at jofun.net/<path>/ next to the existing /condex/.
#
# Run on the jofun.net server as root, e.g. from the Mac:
#   ssh money-manager-production 'bash -s' < deploy/add_mac_gateway.sh
# Override defaults with env vars before `bash -s`, e.g. NAME=condex-mini.
#
# It only adds: a gateway unit cloned from the existing one (same personal
# token), an nginx snippet included next to the /condex/ location, and moves
# the board tunnel key's permitlisten to the new tunnel port. The existing
# /condex/ gateway and its Mac are untouched. Re-running is safe.
set -euo pipefail

ensure_sshd_keepalive() {
  local cfg="${SSHD_CONFIG:-/etc/ssh/sshd_config}"
  local dropin_dir="${SSHD_DROPIN_DIR:-/etc/ssh/sshd_config.d}"
  local sshd_bin="${SSHD_BIN:-/usr/sbin/sshd}"
  local ctl_bin="${SYSTEMCTL_BIN:-systemctl}"
  [ -d "$dropin_dir" ] || return 0
  grep -qE '^Include[[:space:]].*sshd_config\.d' "$cfg" 2>/dev/null || return 0
  local keepalive="$dropin_dir/session-board-keepalive.conf"
  local had_prev=0 prev=""
  if [ -f "$keepalive" ]; then
    had_prev=1
    prev=$(mktemp)
    cp -p "$keepalive" "$prev"
  fi
  cat > "$keepalive" <<'EOF'
# Reap half-open reverse tunnel sessions within ~45s when a Mac sleeps or changes networks,
# matching scripts/board_tunnel.sh (ServerAliveInterval=15, ServerAliveCountMax=3).
ClientAliveInterval 15
ClientAliveCountMax 3
EOF
  chmod 644 "$keepalive"
  if ! "$sshd_bin" -t 2>/dev/null; then
    if [ "$had_prev" = 1 ]; then mv -f "$prev" "$keepalive"; else rm -f "$keepalive"; fi
    echo "sshd -t failed for $keepalive; rolled back" >&2
    return 1
  fi
  [ -n "$prev" ] && rm -f "$prev"
  "$ctl_bin" reload ssh 2>/dev/null || "$ctl_bin" reload sshd 2>/dev/null || true
}

if [ "${1:-}" = "--source-only" ]; then
  return 0 2>/dev/null || exit 0
fi

NAME=${NAME:-condex-mini}
GW_PORT=${GW_PORT:-50553}
TUNNEL_PORT=${TUNNEL_PORT:-50552}
SOURCE_UNIT=${SOURCE_UNIT:-codex-board-jofun}
KEY_COMMENT=${KEY_COMMENT:-session-board-tunnel}
UNIT_NAME=codex-board-$NAME
UNIT=/etc/systemd/system/$UNIT_NAME.service
SNIPPET=/etc/nginx/snippets/$NAME.conf
STAMP=$(date +%Y%m%d-%H%M%S)
# Backups live outside /etc/nginx so nginx never loads them as config.
BACKUP=/root/session-board-backups/$NAME-$STAMP

[[ $NAME =~ ^[a-z0-9-]+$ ]] || { echo "invalid NAME"; exit 1; }
[ "$(id -u)" = 0 ] || { echo "run as root"; exit 1; }
src=$(systemctl show -p FragmentPath --value "$SOURCE_UNIT")
[ -f "$src" ] || { echo "existing gateway unit $SOURCE_UNIT not found"; exit 1; }

# 1. Gateway unit (same token hash file and gateway code as /condex/).
if ! systemctl is-active --quiet "$UNIT_NAME"; then
  if ss -ltn | grep -q "127.0.0.1:$GW_PORT "; then echo "port $GW_PORT already in use"; exit 1; fi
fi
tmp=$(mktemp)
sed -e "s#^Description=.*#Description=Codex board gateway under jofun.net/$NAME#" \
    -e "s#BOARD_GATEWAY_PORT=[0-9]*#BOARD_GATEWAY_PORT=$GW_PORT#" \
    -e "s#BOARD_TUNNEL_PORT=[0-9]*#BOARD_TUNNEL_PORT=$TUNNEL_PORT#" \
    -e "s#BOARD_BASE_PATH=[^[:space:]]*#BOARD_BASE_PATH=/$NAME#" "$src" > "$tmp"
for want in "BOARD_GATEWAY_PORT=$GW_PORT" "BOARD_TUNNEL_PORT=$TUNNEL_PORT" "BOARD_BASE_PATH=/$NAME"; do
  grep -q "$want" "$tmp" || { echo "could not derive $want from $src"; rm -f "$tmp"; exit 1; }
done
install -m 644 "$tmp" "$UNIT"; rm -f "$tmp"
systemctl daemon-reload
systemctl enable --now "$UNIT_NAME" >/dev/null
systemctl restart "$UNIT_NAME"
sleep 1
systemctl is-active --quiet "$UNIT_NAME" || { echo "gateway failed to start"; journalctl -u "$UNIT_NAME" -n 20 --no-pager; exit 1; }

# 2. nginx location, included wherever /condex/ is defined.
mkdir -p /etc/nginx/snippets
cat > "$SNIPPET" <<EOF
location = /$NAME {
    return 308 /$NAME/;
}

location ^~ /$NAME/ {
    proxy_pass http://127.0.0.1:$GW_PORT;
    proxy_http_version 1.1;
    proxy_set_header Host \$host;
    proxy_set_header X-Real-IP \$remote_addr;
    proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto \$scheme;
    proxy_connect_timeout 5s;
    proxy_read_timeout 65s;
    proxy_buffering off;
    client_max_body_size 8m;
}
EOF
mapfile -t files < <(grep -rlE 'location \^~ /condex/' /etc/nginx 2>/dev/null | grep -v "$SNIPPET" | xargs -r -n1 readlink -f | sort -u)
[ "${#files[@]}" -gt 0 ] || { echo "no nginx file defines /condex/"; exit 1; }
backups=()
for f in "${files[@]}"; do
  grep -qF "include $SNIPPET;" "$f" && continue
  mkdir -p "$BACKUP$(dirname "$f")"; cp -p "$f" "$BACKUP$f"; backups+=("$f")
  awk -v inc="include $SNIPPET;" '
    /location \^~ \/condex\// { match($0, /^[ \t]*/); print substr($0, 1, RLENGTH) inc }
    { print }' "$BACKUP$f" > "$f"
done
if ! nginx -t 2>/tmp/nginx-$NAME.log; then
  for f in "${backups[@]}"; do cp -p "$BACKUP$f" "$f"; done
  echo "nginx -t failed; restored previous config"; cat /tmp/nginx-$NAME.log; exit 1
fi
systemctl reload nginx

# 3. Let the board tunnel key listen on this Mac's tunnel port.
ak=/root/.ssh/authorized_keys
if grep -q " $KEY_COMMENT\$" "$ak"; then
  mkdir -p "$BACKUP"; cp -p "$ak" "$BACKUP/authorized_keys"
  sed -i -E "/ $KEY_COMMENT\$/ s/permitlisten=\"127\.0\.0\.1:[0-9]+\"/permitlisten=\"127.0.0.1:$TUNNEL_PORT\"/" "$ak"
  grep " $KEY_COMMENT\$" "$ak" | grep -q "permitlisten=\"127.0.0.1:$TUNNEL_PORT\"" || { echo "key restriction not updated"; exit 1; }
else
  echo "note: no authorized key with comment $KEY_COMMENT; add it before starting the tunnel"
fi

# 4. Reap half-open sshd reverse tunnel listeners quickly when a Mac sleeps or switches networks.
ensure_sshd_keepalive

code=$(curl -s -o /dev/null -w '%{http_code}' -H 'Host: jofun.net' "http://127.0.0.1/$NAME/" || true)
echo "OK: /$NAME/ -> gateway :$GW_PORT -> tunnel :$TUNNEL_PORT (nginx answered $code; 403 before login is expected)"
echo "tunnel port listener: $(ss -ltn | grep -c "127.0.0.1:$TUNNEL_PORT ") (0 until the Mac connects)"
