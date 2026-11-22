#!/bin/sh
# Assemble the menu bar app into an unsigned .app bundle (docs/design/macos-app.md 2.1).
#
#   macos/scripts/build-app.sh            release build into macos/.build/app/<AppName>.app
#   CONFIGURATION=debug macos/scripts/build-app.sh
#   OUTPUT_DIR=/some/dir VERSION=0.1.0 macos/scripts/build-app.sh
#   ARCHS="arm64 x86_64" macos/scripts/build-app.sh      universal binary
#
# Names and identifiers come from the executable itself (--print-identity, read
# from TataiKit/Identity.swift), so nothing here spells them out.
#
# Not done here, by design (later tasks):
#   - no code signing, no notarization (M5-1, needs a Developer ID)
#   - no Python runtime: Contents/Resources/python is a placeholder (M4-5)
#   - no service payload: Contents/Resources/payload is a placeholder (M4-5)
# The result builds and has the right shape; it cannot run the service yet.
set -eu

here=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
configuration=${CONFIGURATION:-release}
output=${OUTPUT_DIR:-$here/.build/app}
version=${VERSION:-0.0.0}
build_number=$(git -C "$here" rev-list --count HEAD 2>/dev/null || echo 0)

arch_flags=""
for arch in ${ARCHS:-}; do arch_flags="$arch_flags --arch $arch"; done
# shellcheck disable=SC2086 # word splitting of arch_flags is intended
swift build --package-path "$here" -c "$configuration" $arch_flags --product TataiMenuBar
# shellcheck disable=SC2086
binary="$(swift build --package-path "$here" -c "$configuration" $arch_flags --show-bin-path)/TataiMenuBar"
[ -x "$binary" ] || { echo "build-app: no executable at $binary" >&2; exit 1; }

work=$(mktemp -d "${TMPDIR:-/tmp}/tatai-build-app.XXXXXX")
trap 'rm -rf "$work"' EXIT INT TERM
"$binary" --print-identity > "$work/identity.json"
field() { plutil -extract "$1" raw -o - "$work/identity.json"; }
app_name=$(field appName)
display_name=$(field displayName)
bundle_id=$(field bundleIdentifier)
minimum_system=$(field minimumSystemVersion)
case "$app_name" in ''|*/*|.*) echo "build-app: unusable app name '$app_name'" >&2; exit 1 ;; esac

app="$output/$app_name.app"
rm -rf "$app"
mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources/python" "$app/Contents/Resources/payload"
cp "$binary" "$app/Contents/MacOS/$app_name"
chmod 755 "$app/Contents/MacOS/$app_name"
printf 'APPL????' > "$app/Contents/PkgInfo"

# Info.plist: start empty, then insert typed values (plutil escapes them).
plist="$app/Contents/Info.plist"
plutil -create xml1 "$plist"
set_string() { plutil -insert "$1" -string "$2" "$plist"; }
set_bool() { plutil -insert "$1" -bool "$2" "$plist"; }
set_string CFBundleDevelopmentRegion zh_CN
set_string CFBundleExecutable "$app_name"
set_string CFBundleIdentifier "$bundle_id"
set_string CFBundleInfoDictionaryVersion 6.0
set_string CFBundleName "$app_name"
set_string CFBundleDisplayName "$display_name"
set_string CFBundlePackageType APPL
set_string CFBundleShortVersionString "$version"
set_string CFBundleVersion "$build_number"
set_string CFBundleIconFile AppIcon
set_string LSMinimumSystemVersion "$minimum_system"
set_string LSApplicationCategoryType public.app-category.developer-tools
# A menu bar app: no Dock icon, no main menu.
set_bool LSUIElement YES
set_bool NSHighResolutionCapable YES
plutil -lint "$plist" >/dev/null

# Placeholder icon: rendered by the executable, converted with the system tools.
iconset="$work/AppIcon.iconset"
mkdir -p "$iconset"
if "$binary" --render-icon "$work/icon-1024.png"; then
    for size in 16 32 128 256 512; do
        sips -z $size $size "$work/icon-1024.png" --out "$iconset/icon_${size}x${size}.png" >/dev/null
        double=$((size * 2))
        sips -z $double $double "$work/icon-1024.png" --out "$iconset/icon_${size}x${size}@2x.png" >/dev/null
    done
    iconutil -c icns "$iconset" -o "$app/Contents/Resources/AppIcon.icns"
else
    echo "build-app: placeholder icon not rendered; the bundle has no icon" >&2
fi

cat > "$app/Contents/Resources/python/README.txt" <<'EOF'
内置 Python 运行时的位置（M4-5 填充，见 docs/design/macos-app.md 第 3 节）。

计划内容：python-build-standalone 的 install_only 发行版（bin/python3、lib/），
裁掉测试与 tkinter，site-packages 里预装 cryptography 与 websockets，
全部 Mach-O 在签名时逐个用 Developer ID 加 hardened runtime 签名。
当前骨架不内置运行时；打包模式下启动会报告找不到 scripts/server.py。
EOF
cat > "$app/Contents/Resources/payload/README.txt" <<'EOF'
后台服务代码的位置（M4-5 填充，见 docs/design/macos-app.md 第 2 节）。

计划内容：仓库的 scripts/、tatai/、assets/ 与 README.md，按 project_install.py
的清单复制并预编译 .pyc。应用首次启动时把它安装成数据目录下的不可变版本
runtime/releases/<内容哈希>/，后台服务从那里运行，钩子也只认那里。
EOF

echo "build-app: $app"
find "$app" | sed "s|^$output/||" | sort
