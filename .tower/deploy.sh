#!/usr/bin/env bash
set -euo pipefail

# 清理调用方继承的 AI 宿主会话环境变量（如可能达 ~1 MB 的 ANTIGRAVITY_* 等），
# 避免挤占 macOS 主线程栈空间导致 Node.js 启动期触发 SIGSEGV，并防止污染重启后的 Tower.app。
# 使用进程内参数前缀展开，避免在超大环境变量下 fork 子 shell，并对齐仓库全部 AI 宿主会话变量家族。
for _deploy_env_name in \
    "${!ANTIGRAVITY_@}" \
    "${!CLAUDE_CODE_@}" \
    "${!CLAUDE_AGENT_SDK_@}" \
    "${!CODEX_@}" \
    CLAUDECODE CLAUDE_PID CLAUDE_EFFORT; do
    [ -n "$_deploy_env_name" ] && unset "$_deploy_env_name" || true
done
unset _deploy_env_name

export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
export PYTHONDONTWRITEBYTECODE=1

repo_root="${TOWER_DEPLOY_REPO_ROOT:-$(cd -- "$(dirname -- "$0")/.." && pwd)}"
cd "$repo_root"

if [ -n "$(git status --porcelain)" ]; then
    echo "deploy: 主仓工作区不干净，中止部署" >&2
    exit 1
fi

current_branch="$(git rev-parse --abbrev-ref HEAD)"
if [ -n "${TOWER_DEPLOY_BRANCH:-}" ] && [ "$current_branch" != "$TOWER_DEPLOY_BRANCH" ]; then
    echo "deploy: 当前分支 ${current_branch} 与目标分支 ${TOWER_DEPLOY_BRANCH} 不一致" >&2
    exit 1
fi

current_commit="$(git rev-parse HEAD)"
if [ -n "${TOWER_DEPLOY_COMMIT:-}" ] && [ "$current_commit" != "$TOWER_DEPLOY_COMMIT" ]; then
    echo "deploy: 当前提交 ${current_commit} 与目标提交 ${TOWER_DEPLOY_COMMIT} 不一致" >&2
    exit 1
fi

PYTHON_BIN=''
for candidate in .venv/bin/python /opt/homebrew/bin/python3 python3.14 python3.13 python3.12 python3.11 python3; do
    if "$candidate" -B -c 'import sys; sys.exit(sys.version_info < (3, 11))' >/dev/null 2>&1; then
        PYTHON_BIN="$candidate"
        break
    fi
done
if [ -z "$PYTHON_BIN" ]; then
    echo "deploy: 需要 Python 3.11 或更高版本" >&2
    exit 1
fi
rebuilt_dashboard=0
cleanup_rebuilt_dashboard() {
    local status=$?
    if [ "$status" -ne 0 ] && [ "$rebuilt_dashboard" = 1 ]; then
        git checkout -- assets/dashboard.html >/dev/null 2>&1 || true
    fi
    exit "$status"
}
trap cleanup_rebuilt_dashboard EXIT
if ! make build-check; then
    echo "deploy: assets/dashboard.html 与 web/src 不一致，自动重新构建"
    rebuilt_dashboard=1
    make build
    make build-check
fi

cloud_url='https://jofun.net/tower/'
ota_url="${cloud_url}releases/latest.json"
release_notes="$(git log -1 --pretty=%s)"
release_values="$("$PYTHON_BIN" -B - "$ota_url" <<'PY'
import json
from http.client import HTTPException
import plistlib
from pathlib import Path
import re
import sys
from urllib.request import Request, urlopen

def version(value):
    if isinstance(value, str) and re.fullmatch(r'[0-9]{1,8}\.[0-9]{1,8}\.[0-9]{1,8}', value):
        return tuple(map(int, value.split('.')))
    return (0, 0, 0)

def build(manifest):
    value = manifest.get('build')
    return value if type(value) is int and value > 0 else 0

def read_manifest(data):
    payload = json.loads(data)
    return payload if isinstance(payload, dict) else {}

online = {}
try:
    request = Request(sys.argv[1], headers={'Cache-Control': 'no-cache'})
    with urlopen(request, timeout=10) as response:
        if response.status == 200:
            online = read_manifest(response.read(256 * 1024 + 1))
except (OSError, ValueError, HTTPException):
    print('deploy: 未读取到线上 OTA 元数据，按本地版本计算', file=sys.stderr)

local = {}
try:
    local = read_manifest(Path('build/runtime-release/latest.json').read_bytes())
except (OSError, ValueError):
    pass

versions = [(1, 1, 0), version(online.get('version'))]
for bundle in (Path('/Applications/Tower.app'), Path('dist/Tower.app')):
    try:
        with (bundle / 'Contents/Info.plist').open('rb') as source:
            info = plistlib.load(source)
            if isinstance(info, dict):
                versions.append(version(info.get('CFBundleShortVersionString')))
    except (OSError, ValueError, plistlib.InvalidFileException):
        pass

major, minor, patch = max(versions)
next_patch = patch + 1
next_build = max(build(online), build(local), 1000 + next_patch) + 1
min_shell = online.get('min_shell_version')
if version(min_shell) == (0, 0, 0):
    min_shell = '1.1.39'
print(f'{major}.{minor}.{next_patch} {next_build} {min_shell}')
PY
)"
read -r next_version next_build_number min_shell_version <<< "$release_values"

echo "deploy: 构建本机 Tower 客户端 version=${next_version} commit=${current_commit}"
macos/scripts/build-release-dmg.sh \
    --output-dir dist \
    --version "$next_version" \
    --profile tower \
    --local

cloud_host='root@47.113.223.247'
cloud_root='/srv/tower/root/tower'
shell_dir='build/shell-tower'
ssh_options=(-o BatchMode=yes -o ConnectTimeout=15 -o ConnectionAttempts=1 -o ServerAliveInterval=15 -o ServerAliveCountMax=3)
verify_args=(--base-url "$cloud_url" --timeout 60)

sync_nginx_snippet() {
    local local_file="$1" remote_target="$2"
    local local_nginx_hash remote_nginx_hash
    local_nginx_hash="$(shasum -a 256 "$local_file" | cut -d ' ' -f 1)"
    remote_nginx_hash="$(ssh "${ssh_options[@]}" "$cloud_host" \
        "if [ -f '$remote_target' ]; then sha256sum '$remote_target'; fi")"
    if [ "$local_nginx_hash" != "${remote_nginx_hash%% *}" ]; then
        echo "deploy: 同步并校验云端 Nginx 配置"
        ssh "${ssh_options[@]}" "$cloud_host" '
            set -eu
            target='"'"$remote_target"'"'
            staging=$(mktemp -d "${target}.XXXXXX")
            cleanup() { rm -rf "$staging"; }
            trap cleanup EXIT
            cat > "$staging/new"
            chmod 0644 "$staging/new"
            if [ -f "$target" ]; then cp -p "$target" "$staging/previous"; fi
            mv -f "$staging/new" "$target"
            if nginx -t && systemctl reload nginx; then exit 0; fi
            if [ -f "$staging/previous" ]; then
                mv -f "$staging/previous" "$target"
            else
                rm -f "$target"
            fi
            exit 1
        ' < "$local_file"
    fi
}

# Only called by the main-workspace deployment coordinator, never by a worker.
deploy_cloud_relay() {
    if [ "${TOWER_DEPLOY_SKIP_CLOUD:-0}" = 1 ] || [ "${TOWER_DEPLOY_SKIP_RELAY:-0}" = 1 ]; then
        return 0
    fi
    local stamp staging
    stamp="$(date -u +%Y%m%dT%H%M%S).$$"
    staging="/opt/tower-relay/.staging-tatai.${stamp}"
    ssh "${ssh_options[@]}" "$cloud_host" "mkdir -p '$staging'"
    if ! rsync -az --delete --exclude '__pycache__/' --exclude '*.pyc' --timeout=60 \
        -e "ssh ${ssh_options[*]}" tatai/ "$cloud_host:$staging/"; then
        ssh "${ssh_options[@]}" "$cloud_host" "rm -rf '$staging'" || true
        return 1
    fi
    ssh "${ssh_options[@]}" "$cloud_host" "bash -s -- '$stamp'" <<'RELAY_REMOTE'
set -euo pipefail
export PYTHONDONTWRITEBYTECODE=1
cd /opt/tower-relay
stamp="$1"
staging=".staging-tatai.${stamp}"
backup=".backup-tatai.${stamp}"
preflight=".preflight-tatai.${stamp}"
replaced=0
had_previous=0
committed=0
rollback() {
    local status=$?
    trap - EXIT HUP INT TERM
    if [ "$committed" != 1 ] && [ "$replaced" = 1 ]; then
        rm -rf tatai
        if [ "$had_previous" = 1 ]; then mv "$backup" tatai; fi
        systemctl restart tower-relay.service || true
    elif [ "$committed" != 1 ] && [ "$had_previous" = 1 ] && [ ! -e tatai ]; then
        mv "$backup" tatai
        systemctl restart tower-relay.service || true
    fi
    rm -rf "$staging" "$preflight"
    exit "$status"
}
trap rollback EXIT
trap 'exit 1' HUP INT TERM
# Import from a separate package root, so the existing runtime cannot mask failures.
mkdir "$preflight"
ln -s "../$staging" "$preflight/tatai"
(cd "$preflight" && /usr/bin/python3 -B - <<'RELAY_PREFLIGHT'
import ast
from pathlib import Path
import sys
if sys.version_info < (3, 10):
    raise RuntimeError('Tower relay requires Python 3.10+')
for source in Path('tatai').rglob('*.py'):
    ast.parse(source.read_text(encoding='utf-8'), filename=str(source), feature_version=(3, 10))
import tatai.remote.relay_server
import tatai.remote.broker_store
RELAY_PREFLIGHT
)
if [ -e tatai ]; then mv tatai "$backup"; had_previous=1; fi
mv "$staging" tatai
replaced=1
systemctl restart tower-relay.service
/usr/bin/python3 -B - <<'RELAY_HEALTH'
import json
import time
from urllib.request import urlopen
from urllib.error import URLError
from http.client import HTTPException
deadline = time.monotonic() + 15
while time.monotonic() < deadline:
    try:
        with urlopen('http://127.0.0.1:50560/healthz', timeout=max(0.1, min(1, deadline-time.monotonic()))) as response:
            payload = json.loads(response.read(65536))
            if response.status == 200 and payload.get('ok') is True and payload.get('broker_v1') is True:
                break
    except (OSError, ValueError, URLError, HTTPException):
        pass
    time.sleep(min(0.2, max(0, deadline-time.monotonic())))
else:
    raise SystemExit('Tower relay Broker v1 health check failed')
RELAY_HEALTH
committed=1
rm -rf "$backup"
RELAY_REMOTE
}

if [ "${TOWER_DEPLOY_SKIP_CLOUD:-0}" != 1 ]; then
    deploy_cloud_relay
    echo "deploy: 构建 /tower 云端网页"
    rm -rf build/shell-tower
    node web/build.mjs --shell --base-path /tower --out "$shell_dir"

    sync_nginx_snippet deploy/tower-security-headers.conf /etc/nginx/snippets/tower-security-headers.conf
    sync_nginx_snippet deploy/jofun-tower.conf /etc/nginx/snippets/jofun-tower.conf

    echo "deploy: 同步云端网页并保留 releases"
    rsync -az --delete --exclude '/releases/' --chmod=F0644,D0755 --timeout=60 -e "ssh ${ssh_options[*]}" \
        "$shell_dir/" "$cloud_host:$cloud_root/"
    verify_args+=(--shell-dir "$shell_dir")
else
    echo "deploy: 已显式跳过云端网页发布"
    verify_args+=(--ota-only)
fi

if [ "${TOWER_DEPLOY_SKIP_OTA:-0}" != 1 ]; then
    echo "deploy: 签名并发布全设备 OTA build=${next_build_number}"
    "$PYTHON_BIN" -B scripts/publish_runtime_update.py \
        --build --version "$next_version" --build-number "$next_build_number" \
        --min-shell-version "$min_shell_version" --dmg-url "${cloud_url}releases/Tower-latest.dmg" \
        --notes="$release_notes" --publish-remote "$cloud_host:$cloud_root/releases"
    verify_args+=(--verify-ota-url "$ota_url" --verify-ota-version "$next_version"
        --verify-ota-build "$next_build_number")
else
    echo "deploy: 已显式跳过全设备 OTA 发布"
fi

# The installer records its own successful receipt and restarts Tower. Every
# publishing step and live acceptance check must pass before reaching it.
if [ "${TOWER_DEPLOY_SKIP_CLOUD:-0}" != 1 ] || [ "${TOWER_DEPLOY_SKIP_OTA:-0}" != 1 ]; then
    "$PYTHON_BIN" -B scripts/verify_cloud_deploy.py "${verify_args[@]}"
fi

echo "deploy: 执行标准升级安装与运行态健康核验"
macos/scripts/install-app.sh \
    --source dist/Tower.app \
    --profile tower

echo "deploy: 核验已安装客户端签名与版本号"
codesign --verify --deep --strict /Applications/Tower.app
installed_version="$(plutil -extract CFBundleShortVersionString raw -o - /Applications/Tower.app/Contents/Info.plist)"
if [ "$installed_version" != "$next_version" ]; then
    echo "deploy: 已安装版本号 ${installed_version} 与预期 ${next_version} 不一致" >&2
    exit 1
fi

echo "deploy: 本机主干部署与健康核验通过（version=${installed_version}）"
