#!/usr/bin/env bash
set -euo pipefail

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

next_version="$(python3 -B - <<'PY'
import plistlib
from pathlib import Path

candidates = [
    Path('/Applications/Tower.app/Contents/Info.plist'),
    Path('dist/Tower.app/Contents/Info.plist'),
]
best = (1, 1, 0)
for path in candidates:
    if not path.is_file():
        continue
    try:
        data = plistlib.loads(path.read_bytes())
        raw = str(data.get('CFBundleShortVersionString') or '').strip()
        parts = tuple(int(x) for x in raw.split('.'))
        if len(parts) == 3 and parts > best:
            best = parts
    except Exception:
        pass
print(f'{best[0]}.{best[1]}.{best[2] + 1}')
PY
)"

echo "deploy: 构建本机 Tower 客户端 version=${next_version} commit=${current_commit}"
macos/scripts/build-release-dmg.sh \
    --output-dir dist \
    --version "$next_version" \
    --profile tower \
    --local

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
