#!/bin/sh
# Assemble the menu bar app into an unsigned .app bundle (docs/design/macos-app.md 2.1).
#
#   macos/scripts/build-app.sh                                  # offline: real payload + plugins, placeholder python README
#   macos/scripts/build-app.sh --use-local-python-shim          # offline CI/test: real payload + plugins + relocatable local python shim
#   TATAI_BUNDLED_PYTHON_SRC=/path/to/python macos/scripts/build-app.sh  # full bundled universal2 runtime + precompiled .pyc
#   CONFIGURATION=debug OUTPUT_DIR=/some/dir VERSION=1.0.0 macos/scripts/build-app.sh
#   ARCHS="arm64 x86_64" macos/scripts/build-app.sh             # universal Swift binary
#
# Names and identifiers come from the executable itself (--print-identity, read
# from TataiKit/Identity.swift), so nothing here spells them out.
# Code signing and notarization happen in M5-1 (requires Developer ID).
set -eu

here=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
repo=$(CDPATH= cd -- "$here/.." && pwd)
configuration=${CONFIGURATION:-release}
output=${OUTPUT_DIR:-$here/.build/app}
version=${VERSION:-0.0.0}
python_src=${TATAI_BUNDLED_PYTHON_SRC:-}
use_local_shim=${TATAI_USE_LOCAL_PYTHON_SHIM:-0}
shim_python=${SHIM_PYTHON:-}
build_python=${BUILD_PYTHON:-/usr/bin/python3}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --use-local-python-shim) use_local_shim=1; shift ;;
        --python-src) python_src="$2"; shift 2 ;;
        --shim-python) shim_python="$2"; shift 2 ;;
        --output-dir) output="$2"; shift 2 ;;
        --version) version="$2"; shift 2 ;;
        --configuration) configuration="$2"; shift 2 ;;
        --archs) ARCHS="$2"; shift 2 ;;
        -h|--help)
            cat <<EOF
Usage: $(basename "$0") [--use-local-python-shim] [--shim-python PATH] [--python-src DIR] [--output-dir DIR] [--version VER] [--configuration debug|release] [--archs "arm64 x86_64"]
EOF
            exit 0
            ;;
        *) echo "build-app: unknown argument: $1" >&2; exit 2 ;;
    esac
done

build_number=${BUILD_NUMBER:-$(git -C "$repo" rev-list --count HEAD 2>/dev/null || echo 0)}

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
mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources"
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

# Assemble real payload (+ manifest.json), plugins, and optional bundled Python runtime.
if [ ! -x "$build_python" ]; then
    build_python=$(command -v python3)
fi

if [ -n "$python_src" ]; then
    PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$repo" "$build_python" -B -m tatai.install.cli assemble-bundle \
        --project-root "$repo" \
        --resources-dir "$app/Contents/Resources" \
        --app-version "$version" \
        --python-src "$python_src" \
        --compile-pyc > "$work/assemble.json"
elif [ "$use_local_shim" = "1" ]; then
    if [ -n "$shim_python" ]; then
        PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$repo" "$build_python" -B -m tatai.install.cli assemble-bundle \
            --project-root "$repo" \
            --resources-dir "$app/Contents/Resources" \
            --app-version "$version" \
            --use-local-python-shim \
            --shim-python "$shim_python" > "$work/assemble.json"
    else
        PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$repo" "$build_python" -B -m tatai.install.cli assemble-bundle \
            --project-root "$repo" \
            --resources-dir "$app/Contents/Resources" \
            --app-version "$version" \
            --use-local-python-shim > "$work/assemble.json"
    fi
else
    PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$repo" "$build_python" -B -m tatai.install.cli assemble-bundle \
        --project-root "$repo" \
        --resources-dir "$app/Contents/Resources" \
        --app-version "$version" > "$work/assemble.json"
    mkdir -p "$app/Contents/Resources/python"
    cat > "$app/Contents/Resources/python/README.txt" <<'EOF'
内置 Python 运行时未在本次离线构建中打包。

- 正式发版：先运行 macos/scripts/fetch-python-runtime.sh 拉取并裁剪 universal2 CPython 3.12，
  再通过 TATAI_BUNDLED_PYTHON_SRC=<目录> macos/scripts/build-app.sh 打包并预编译 .pyc。
- 离线 CI / 本地打包模式测试：运行 macos/scripts/build-app.sh --use-local-python-shim。
EOF
fi

echo "build-app: $app"
cat "$work/assemble.json"
find "$app" -maxdepth 4 | sed "s|^$output/||" | sort
