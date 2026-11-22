#!/bin/sh
# Build a compressed macOS .dmg installer with an /Applications drop symlink
# and emit a companion .dmg.sha256 checksum file (M5-1).
#
# Uses native macOS `ditto` (preserving code signatures and symlinks) and
# `hdiutil create -format UDZO`.
#
# Usage:
#   macos/scripts/build-dmg.sh --app path/to/Tatai.app --output path/to/Tatai-1.0.0-universal.dmg
#   macos/scripts/build-dmg.sh --app path/to/Tatai.app --output-dir dist/ --version 1.0.0
set -eu

app_path=""
output_dmg=""
output_dir=""
version=""
volname=""
sign_identity="${CODESIGN_IDENTITY:-}"
no_sign=0

usage() {
    cat <<EOF
用法: $(basename "$0") --app <App.app> [选项]

选项:
  --app <path>              源 .app 应用包路径（也可作为首个位置参数传入）
  --output <path>           输出 .dmg 完整路径（与 --output-dir 二选一）
  --output-dir <dir>        输出目录（自动命名为 <AppName>-<version>-universal.dmg）
  --version <ver>           版本号（默认从 Info.plist 的 CFBundleShortVersionString 读取）
  --volname <name>          磁盘映像卷标名称（默认从 Info.plist 的 CFBundleDisplayName 读取）
  --sign-identity <name>    可选：用指定 Developer ID 证书对 .dmg 签名（默认读 CODESIGN_IDENTITY）
  --no-sign                 即使设置了 CODESIGN_IDENTITY 也不对 .dmg 签名
  -h, --help                显示本帮助信息
EOF
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --app)
            [ "$#" -ge 2 ] || { echo "build-dmg: --app 缺少路径参数" >&2; exit 2; }
            app_path="$2"; shift 2 ;;
        --output)
            [ "$#" -ge 2 ] || { echo "build-dmg: --output 缺少路径参数" >&2; exit 2; }
            output_dmg="$2"; shift 2 ;;
        --output-dir)
            [ "$#" -ge 2 ] || { echo "build-dmg: --output-dir 缺少路径参数" >&2; exit 2; }
            output_dir="$2"; shift 2 ;;
        --version)
            [ "$#" -ge 2 ] || { echo "build-dmg: --version 缺少参数" >&2; exit 2; }
            version="$2"; shift 2 ;;
        --volname)
            [ "$#" -ge 2 ] || { echo "build-dmg: --volname 缺少参数" >&2; exit 2; }
            volname="$2"; shift 2 ;;
        --sign-identity)
            [ "$#" -ge 2 ] || { echo "build-dmg: --sign-identity 缺少参数" >&2; exit 2; }
            sign_identity="$2"; shift 2 ;;
        --no-sign)
            no_sign=1; shift ;;
        -h|--help)
            usage; exit 0 ;;
        -*)
            echo "build-dmg: 未知参数: $1" >&2; exit 2 ;;
        *)
            if [ -z "$app_path" ]; then
                app_path="$1"; shift
            else
                echo "build-dmg: 多余的位置参数: $1" >&2; exit 2
            fi
            ;;
    esac
done

if [ -z "$app_path" ]; then
    echo "build-dmg: 请通过 --app 指定源 .app 应用包路径。" >&2
    usage >&2
    exit 2
fi

if [ ! -d "$app_path" ] || [ ! -f "$app_path/Contents/Info.plist" ]; then
    echo "build-dmg: 无效的 .app 应用包（缺少 Contents/Info.plist）: $app_path" >&2
    exit 1
fi

app_path=$(CDPATH= cd -- "$app_path" && pwd)
plist="$app_path/Contents/Info.plist"
app_basename=$(basename "$app_path")
bundle_name=$(plutil -extract CFBundleName raw -o - "$plist" 2>/dev/null || basename "$app_path" .app)
display_name=$(plutil -extract CFBundleDisplayName raw -o - "$plist" 2>/dev/null || echo "$bundle_name")
plist_version=$(plutil -extract CFBundleShortVersionString raw -o - "$plist" 2>/dev/null || echo "0.0.0")

if [ -z "$version" ]; then
    version="$plist_version"
fi
if [ -z "$volname" ]; then
    volname="$display_name"
fi

if [ -z "$output_dmg" ]; then
    if [ -z "$output_dir" ]; then
        output_dir=$(dirname "$app_path")
    fi
    mkdir -p "$output_dir"
    output_dir=$(CDPATH= cd -- "$output_dir" && pwd)
    output_dmg="$output_dir/${bundle_name}-${version}-universal.dmg"
else
    out_parent=$(dirname "$output_dmg")
    mkdir -p "$out_parent"
    out_parent=$(CDPATH= cd -- "$out_parent" && pwd)
    output_dmg="$out_parent/$(basename "$output_dmg")"
fi

work=$(mktemp -d "${TMPDIR:-/tmp}/tatai-build-dmg.XXXXXX")
trap 'rm -rf "$work"' EXIT INT TERM

staging="$work/staging"
mkdir -p "$staging"

# Use ditto to preserve bundle structure, resource forks, symlinks, and code signatures.
ditto "$app_path" "$staging/$app_basename"
ln -s /Applications "$staging/Applications"

rm -f "$output_dmg" "$output_dmg.sha256"

hdiutil create \
    -volname "$volname" \
    -srcfolder "$staging" \
    -ov \
    -format UDZO \
    -imagekey zlib-level=9 \
    "$output_dmg" >/dev/null

if [ "$no_sign" = "0" ] && [ -n "$sign_identity" ] && [ "$sign_identity" != "-" ]; then
    codesign --force --timestamp --sign "$sign_identity" "$output_dmg"
    codesign --verify --verbose=2 "$output_dmg"
fi

dmg_name=$(basename "$output_dmg")
sha256_hex=$(shasum -a 256 "$output_dmg" | awk '{print $1}')
printf '%s  %s\n' "$sha256_hex" "$dmg_name" > "$output_dmg.sha256"

size_bytes=$(wc -c < "$output_dmg" | tr -d ' ')
echo "build-dmg: 已生成 $output_dmg (${size_bytes} bytes)"
echo "build-dmg: SHA-256 = $sha256_hex (已写入 $output_dmg.sha256)"
