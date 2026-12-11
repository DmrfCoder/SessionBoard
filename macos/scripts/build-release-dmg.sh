#!/bin/sh
# End-to-end standalone release builder for Tatai.app and Tatai-<version>-universal.dmg (M5-1b).
#
# Exports a clean temporary copy of the repository (NEVER mutating the active
# checkout), applies the formal `tatai` identity profile on that copy, prepares
# or reuses the universal2 CPython 3.12 runtime, builds the universal2 `.app`
# bundle with precompiled `.pyc`, signs strictly inside-out, and emits the
# compressed UDZO `.dmg` + `.dmg.sha256`.
#
# Usage:
#   macos/scripts/build-release-dmg.sh --output-dir dist --version 1.0.0
#   CODESIGN_IDENTITY="Developer ID Application: Example (TEAMID)" \
#       macos/scripts/build-release-dmg.sh --output-dir dist --version 1.0.0
#   macos/scripts/build-release-dmg.sh --use-local-python-shim --output-dir /tmp/out --version 1.0.0
set -eu

here=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
repo=$(CDPATH= cd -- "$here/.." && pwd)

output_dir="$repo/dist"
version="${VERSION:-1.0.0}"
profile="tower"
python_src="${TATAI_BUNDLED_PYTHON_SRC:-}"
python_cache_dir="${PYTHON_CACHE_DIR:-$here/.build/python-cache}"
python_runtime_dir="${PYTHON_RUNTIME_DIR:-$here/.build/python-runtime}"
refresh_python=0
use_local_shim=0
shim_python="${SHIM_PYTHON:-}"
archs="${ARCHS:-arm64 x86_64}"
configuration="${CONFIGURATION:-release}"
sign_identity="${CODESIGN_IDENTITY:-}"
force_adhoc=0
allow_unsigned_exec_memory="${TATAI_ALLOW_UNSIGNED_EXEC_MEMORY:-0}"
keep_app=0
local_only=0
build_python="${BUILD_PYTHON:-/usr/bin/python3}"

usage() {
    cat <<EOF
用法: $(basename "$0") [选项]

选项:
  --output-dir <dir>             输出目录（默认: $repo/dist）
  --version <ver>                发布版本号（默认: 1.0.0）
  --profile <tatai|legacy>       打包标识集（默认: tatai；仅作用于临时副本，不改动源码仓）
  --python-src <dir>             直接使用已准备好的可重定位 Python 运行时目录
  --python-cache-dir <dir>       Python 下载缓存目录（默认: macos/.build/python-cache）
  --python-runtime-dir <dir>     universal2 Python 运行时缓存目录（默认: macos/.build/python-runtime）
  --refresh-python               忽略已缓存的 Python 运行时，重新拉取合成
  --use-local-python-shim        离线演练模式：使用本地 Python shim 代替下载 CPython 3.12
  --shim-python <path>           配合 --use-local-python-shim 指定解释器路径
  --archs <"arm64 x86_64">       Swift 构建架构列表（默认: "arm64 x86_64"）
  --configuration <release|debug> Swift 构建配置（默认: release）
  --identity <name>              正式签名证书（默认读取 CODESIGN_IDENTITY；均未设置时自动选用本机
                                 钥匙串中的 Developer ID Application，其次 Apple Development 证书；
                                 都没有时才退回 ad-hoc）
  --ad-hoc                       强制使用临时签名（-s - -o runtime）。注意：ad-hoc 签名每次构建身份都不同，
                                 macOS 会把每个新版本当成新应用，「可移除宗卷」等隐私授权需重新允许
  --allow-unsigned-exec-memory   透传给 sign-app.sh（供 ctypes/cffi 验证）
  --keep-app                     同时将签名后的 .app 拷贝至输出目录
  --local                        只产出本机安装用的应用包：仅构建本机架构，签名前把内置 Python 等
                                 全部二进制瘦身为本机架构，不生成 DMG（隐含 --keep-app）
  -h, --help                     显示本帮助信息
EOF
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --output-dir)
            [ "$#" -ge 2 ] || { echo "build-release-dmg: --output-dir 缺少参数" >&2; exit 2; }
            output_dir="$2"; shift 2 ;;
        --version)
            [ "$#" -ge 2 ] || { echo "build-release-dmg: --version 缺少参数" >&2; exit 2; }
            version="$2"; shift 2 ;;
        --profile)
            [ "$#" -ge 2 ] || { echo "build-release-dmg: --profile 缺少参数" >&2; exit 2; }
            profile="$2"; shift 2 ;;
        --python-src)
            [ "$#" -ge 2 ] || { echo "build-release-dmg: --python-src 缺少参数" >&2; exit 2; }
            python_src="$2"; shift 2 ;;
        --python-cache-dir)
            [ "$#" -ge 2 ] || { echo "build-release-dmg: --python-cache-dir 缺少参数" >&2; exit 2; }
            python_cache_dir="$2"; shift 2 ;;
        --python-runtime-dir)
            [ "$#" -ge 2 ] || { echo "build-release-dmg: --python-runtime-dir 缺少参数" >&2; exit 2; }
            python_runtime_dir="$2"; shift 2 ;;
        --refresh-python)
            refresh_python=1; shift ;;
        --use-local-python-shim)
            use_local_shim=1; shift ;;
        --shim-python)
            [ "$#" -ge 2 ] || { echo "build-release-dmg: --shim-python 缺少参数" >&2; exit 2; }
            shim_python="$2"; shift 2 ;;
        --archs)
            [ "$#" -ge 2 ] || { echo "build-release-dmg: --archs 缺少参数" >&2; exit 2; }
            archs="$2"; shift 2 ;;
        --configuration)
            [ "$#" -ge 2 ] || { echo "build-release-dmg: --configuration 缺少参数" >&2; exit 2; }
            configuration="$2"; shift 2 ;;
        --identity)
            [ "$#" -ge 2 ] || { echo "build-release-dmg: --identity 缺少参数" >&2; exit 2; }
            sign_identity="$2"; shift 2 ;;
        --ad-hoc)
            force_adhoc=1; shift ;;
        --allow-unsigned-exec-memory)
            allow_unsigned_exec_memory=1; shift ;;
        --keep-app)
            keep_app=1; shift ;;
        --local)
            local_only=1; keep_app=1; shift ;;
        -h|--help)
            usage; exit 0 ;;
        *)
            echo "build-release-dmg: 未知参数: $1" >&2
            usage >&2
            exit 2 ;;
    esac
done

if [ "$local_only" = "1" ]; then
    archs="$(uname -m)"
fi

# A stable signing identity keeps macOS privacy grants (TCC, e.g. Removable Volumes for projects on an
# external drive) across reinstalls: ad-hoc builds get a new code identity every time, so every upgrade
# re-prompts and Tower blocks on the pending prompt. Prefer a local developer certificate when present.
if [ "$force_adhoc" = "0" ] && [ -z "$sign_identity" ]; then
    detected_identity=$(security find-identity -v -p codesigning 2>/dev/null \
        | sed -n 's/^ *[0-9][0-9]*) [0-9A-F]\{40\} "\(Developer ID Application: .*\)"$/\1/p' | head -n 1)
    if [ -z "$detected_identity" ]; then
        detected_identity=$(security find-identity -v -p codesigning 2>/dev/null \
            | sed -n 's/^ *[0-9][0-9]*) [0-9A-F]\{40\} "\(Apple Development: .*\)"$/\1/p' | head -n 1)
    fi
    if [ -n "$detected_identity" ]; then
        sign_identity="$detected_identity"
        echo "build-release-dmg: 自动选用本机签名证书：${sign_identity}（固定签名身份，升级后保留 macOS 隐私授权）"
    else
        echo "build-release-dmg: 本机未找到开发者签名证书，退回 ad-hoc 签名（每次升级需重新允许 macOS 隐私授权）" >&2
    fi
fi

case "$profile" in
    tower|tatai|legacy) ;;
    *) echo "build-release-dmg: 不支持的 profile（仅支持 tower、tatai 或 legacy）: $profile" >&2; exit 2 ;;
esac

if [ ! -x "$build_python" ]; then
    build_python=$(command -v python3)
fi

mkdir -p "$output_dir"
output_dir=$(CDPATH= cd -- "$output_dir" && pwd)

build_number="${BUILD_NUMBER:-$(git -C "$repo" rev-list --count HEAD 2>/dev/null || echo 1)}"

work=$(mktemp -d "${TMPDIR:-/tmp}/tatai-release-build.XXXXXX")
trap 'rm -rf "$work"' EXIT INT TERM

stage_repo="$work/repo-copy"
echo "build-release-dmg: [1/6] 导出干净源码副本 -> $stage_repo"
PYTHONDONTWRITEBYTECODE=1 "$build_python" -B - "$repo" "$stage_repo" <<'PY'
import fnmatch
import shutil
import sys
from pathlib import Path

src = Path(sys.argv[1]).resolve()
dst = Path(sys.argv[2]).resolve()

SKIP_DIR_NAMES = {
    '.git',
    '.venv',
    'node_modules',
    '.claude',
    '.build',
    '.swiftpm',
    'dist',
    'build',
    '__pycache__',
    '.pytest_cache',
    '.data',
    'artifacts',
}
SKIP_FILE_PATTERNS = ('*.pyc', '*.pyo', '*.log', '.DS_Store')


def ignore_entries(dirpath, names):
    ignored = set()
    current = Path(dirpath)
    for name in names:
        candidate = current / name
        if name in SKIP_DIR_NAMES:
            ignored.add(name)
            continue
        if any(fnmatch.fnmatch(name, pat) for pat in SKIP_FILE_PATTERNS):
            ignored.add(name)
            continue
        if candidate.is_symlink():
            ignored.add(name)
    return ignored


shutil.copytree(src, dst, symlinks=False, ignore=ignore_entries)
PY

echo "build-release-dmg: [2/6] 在临时副本切换标识集为 ${profile}（原仓库保持不动）"
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$repo" "$build_python" -B "$repo/scripts/rename_switch.py" \
    switch-identity --repo "$stage_repo" --profile "$profile" > "$work/switch-identity.json"
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$repo" "$build_python" -B "$repo/scripts/rename_switch.py" \
    inspect-identity --repo "$stage_repo" --expect "$profile" > "$work/inspect-identity.json"

effective_python_src=""
if [ "$use_local_shim" = "1" ]; then
    echo "build-release-dmg: [3/6] 离线模式：使用本地 Python shim"
elif [ -n "$python_src" ]; then
    effective_python_src=$(CDPATH= cd -- "$python_src" && pwd)
    [ -x "$effective_python_src/bin/python3" ] || {
        echo "build-release-dmg: --python-src 缺少可执行 bin/python3: $effective_python_src" >&2
        exit 1
    }
    echo "build-release-dmg: [3/6] 复用外部 Python 运行时: $effective_python_src"
else
    if [ "$refresh_python" = "0" ] && [ -x "$python_runtime_dir/bin/python3" ] && [ -f "$python_runtime_dir/runtime-manifest.json" ]; then
        echo "build-release-dmg: [3/6] 复用缓存的 universal2 Python 运行时: $python_runtime_dir"
    else
        echo "build-release-dmg: [3/6] 拉取并合成 universal2 CPython 3.12 运行时 -> $python_runtime_dir"
        bash "$repo/macos/scripts/fetch-python-runtime.sh" \
            --cache-dir "$python_cache_dir" \
            --output-dir "$python_runtime_dir"
    fi
    effective_python_src=$(CDPATH= cd -- "$python_runtime_dir" && pwd)
fi

app_out="$work/app-out"
echo "build-release-dmg: [4/6] 构建应用包（version=${version}, archs=${archs}, configuration=${configuration}）"
if [ "$use_local_shim" = "1" ]; then
    if [ -n "$shim_python" ]; then
        BUILD_PYTHON="$build_python" BUILD_NUMBER="$build_number" ARCHS="$archs" \
            /bin/sh "$stage_repo/macos/scripts/build-app.sh" \
            --use-local-python-shim \
            --shim-python "$shim_python" \
            --configuration "$configuration" \
            --output-dir "$app_out" \
            --version "$version"
    else
        BUILD_PYTHON="$build_python" BUILD_NUMBER="$build_number" ARCHS="$archs" \
            /bin/sh "$stage_repo/macos/scripts/build-app.sh" \
            --use-local-python-shim \
            --configuration "$configuration" \
            --output-dir "$app_out" \
            --version "$version"
    fi
else
    BUILD_PYTHON="$build_python" BUILD_NUMBER="$build_number" ARCHS="$archs" \
        /bin/sh "$stage_repo/macos/scripts/build-app.sh" \
        --python-src "$effective_python_src" \
        --configuration "$configuration" \
        --output-dir "$app_out" \
        --version "$version"
fi

app_bundle=""
for candidate in "$app_out"/*.app; do
    if [ -d "$candidate" ]; then
        if [ -n "$app_bundle" ]; then
            echo "build-release-dmg: 构建目录存在多个 .app 包: $app_out" >&2
            exit 1
        fi
        app_bundle="$candidate"
    fi
done
if [ -z "$app_bundle" ]; then
    echo "build-release-dmg: 未在 $app_out 找到生成的 .app 应用包" >&2
    exit 1
fi

if [ "$local_only" = "1" ]; then
    # Universal binaries (the bundled CPython above all) carry a slice this Mac never runs.
    echo "build-release-dmg: [4/6] 瘦身为本机架构 ${archs}"
    thin_app="$work/thin/$(basename "$app_bundle")"
    mkdir -p "$work/thin"
    ditto --arch "$archs" "$app_bundle" "$thin_app"
    rm -rf "$app_bundle"
    mv "$thin_app" "$app_bundle"
fi

use_formal_sign=0
if [ "$force_adhoc" = "0" ] && [ -n "$sign_identity" ] && [ "$sign_identity" != "-" ]; then
    use_formal_sign=1
fi

echo "build-release-dmg: [5/6] 由内向外签名与验签（app=$(basename "$app_bundle")）"
set -- /bin/sh "$stage_repo/macos/scripts/sign-app.sh" --app "$app_bundle"
if [ "$use_formal_sign" = "1" ]; then
    set -- "$@" --identity "$sign_identity"
else
    set -- "$@" --ad-hoc
fi
if [ "$allow_unsigned_exec_memory" = "1" ]; then
    set -- "$@" --allow-unsigned-exec-memory
fi
SIGN_PYTHON="$build_python" "$@"

if [ "$local_only" = "1" ]; then
    echo "build-release-dmg: [6/6] 本机安装模式，跳过 DMG"
elif [ "$use_formal_sign" = "1" ]; then
    echo "build-release-dmg: [6/6] 生成压缩 DMG 与 SHA-256 -> $output_dir"
    /bin/sh "$stage_repo/macos/scripts/build-dmg.sh" \
        --app "$app_bundle" \
        --output-dir "$output_dir" \
        --version "$version" \
        --sign-identity "$sign_identity"
else
    echo "build-release-dmg: [6/6] 生成压缩 DMG 与 SHA-256 -> $output_dir"
    /bin/sh "$stage_repo/macos/scripts/build-dmg.sh" \
        --app "$app_bundle" \
        --output-dir "$output_dir" \
        --version "$version" \
        --no-sign
fi

if [ "$keep_app" = "1" ]; then
    dest_app="$output_dir/$(basename "$app_bundle")"
    rm -rf "$dest_app"
    ditto "$app_bundle" "$dest_app"
    echo "build-release-dmg: 已保留签名应用包 -> $dest_app"
fi

if [ "$local_only" = "1" ]; then
    echo "build-release-dmg: 完成 -> $output_dir/$(basename "$app_bundle")"
    exit 0
fi
bundle_name=$(plutil -extract CFBundleName raw -o - "$app_bundle/Contents/Info.plist")
dmg_path="$output_dir/${bundle_name}-${version}-universal.dmg"
# Keep only the newest DMG_KEEP release images (and their checksums) so dist/ does not grow forever.
dmg_keep="${DMG_KEEP:-2}"
ls -t "$output_dir/${bundle_name}"-*-universal.dmg 2>/dev/null | tail -n +"$((dmg_keep + 1))" | while IFS= read -r old_dmg; do
    [ "$old_dmg" = "$dmg_path" ] && continue
    rm -f "$old_dmg" "${old_dmg}.sha256"
    echo "build-release-dmg: 清理旧安装包 $(basename "$old_dmg")"
done
echo "build-release-dmg: 完成 -> $dmg_path"
cat "${dmg_path}.sha256"
