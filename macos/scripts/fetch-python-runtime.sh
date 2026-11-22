#!/usr/bin/env bash
# Fetch, merge (universal2 via lipo), trim, and pre-populate a relocatable
# CPython 3.12 runtime for Tatai.app (docs/design/macos-app.md section 3).
#
# Run on an online release/CI build machine and cache OUTPUT_DIR so subsequent
# builds can pass TATAI_BUNDLED_PYTHON_SRC=<OUTPUT_DIR> completely offline:
#
#   macos/scripts/fetch-python-runtime.sh
#   OUTPUT_DIR=/path/to/cache/python-3.12-universal2 macos/scripts/fetch-python-runtime.sh
#   PBS_BASE_URL=https://mirror.example.com/pbs PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple \
#       macos/scripts/fetch-python-runtime.sh
#   macos/scripts/fetch-python-runtime.sh --print-plan    # offline inspection
#
# Never invoked by `make test` or offline `make macos-build`.
set -euo pipefail

here=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
repo=$(CDPATH= cd -- "$here/.." && pwd)

PYTHON_VERSION="${PYTHON_VERSION:-3.12.9}"
PYTHON_MAJOR_MINOR="${PYTHON_VERSION%.*}"
PBS_TAG="${PBS_TAG:-20250317}"
PBS_BASE_URL="${PBS_BASE_URL:-https://github.com/astral-sh/python-build-standalone/releases/download/${PBS_TAG}}"
CACHE_DIR="${CACHE_DIR:-$here/.build/python-cache}"
OUTPUT_DIR="${OUTPUT_DIR:-$here/.build/python-runtime}"
REQUIREMENTS_FILE="${REQUIREMENTS_FILE:-$repo/requirements-app.txt}"
PIP_INDEX_URL="${PIP_INDEX_URL:-}"
PRINT_PLAN=0

usage() {
    cat <<EOF
Usage: $(basename "$0") [options]

Options:
  --output-dir DIR          Output directory for universal2 Python runtime (default: $OUTPUT_DIR)
  --cache-dir DIR           Download cache directory (default: $CACHE_DIR)
  --python-version VER      CPython 3.12.x version (default: $PYTHON_VERSION)
  --pbs-tag TAG             python-build-standalone release tag (default: $PBS_TAG)
  --requirements FILE       Requirements file for bundled wheels (default: $REQUIREMENTS_FILE)
  --print-plan              Print URLs, target directories, and trim list without downloading
  -h, --help                Show this help message
EOF
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --output-dir) OUTPUT_DIR="$2"; shift 2 ;;
        --cache-dir) CACHE_DIR="$2"; shift 2 ;;
        --python-version) PYTHON_VERSION="$2"; PYTHON_MAJOR_MINOR="${PYTHON_VERSION%.*}"; shift 2 ;;
        --pbs-tag) PBS_TAG="$2"; shift 2 ;;
        --requirements) REQUIREMENTS_FILE="$2"; shift 2 ;;
        --print-plan) PRINT_PLAN=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) echo "fetch-python-runtime: unknown argument: $1" >&2; exit 2 ;;
    esac
done

ARM_ARCHIVE="cpython-${PYTHON_VERSION}+${PBS_TAG}-aarch64-apple-darwin-install_only_stripped.tar.gz"
X64_ARCHIVE="cpython-${PYTHON_VERSION}+${PBS_TAG}-x86_64-apple-darwin-install_only_stripped.tar.gz"
ARM_URL="${PBS_BASE_URL}/${ARM_ARCHIVE}"
X64_URL="${PBS_BASE_URL}/${X64_ARCHIVE}"

TRIM_PATHS=(
    "lib/python${PYTHON_MAJOR_MINOR}/test"
    "lib/python${PYTHON_MAJOR_MINOR}/idlelib"
    "lib/python${PYTHON_MAJOR_MINOR}/tkinter"
    "lib/python${PYTHON_MAJOR_MINOR}/turtledemo"
    "lib/python${PYTHON_MAJOR_MINOR}/ensurepip"
    "lib/python${PYTHON_MAJOR_MINOR}/pydoc_data"
    "lib/python${PYTHON_MAJOR_MINOR}/unittest/test"
    "lib/python${PYTHON_MAJOR_MINOR}/config-${PYTHON_MAJOR_MINOR}-darwin"
)

if [ "$PRINT_PLAN" -eq 1 ]; then
    cat <<EOF
python_version=${PYTHON_VERSION}
pbs_tag=${PBS_TAG}
arm64_url=${ARM_URL}
x86_64_url=${X64_URL}
cache_dir=${CACHE_DIR}
output_dir=${OUTPUT_DIR}
requirements_file=${REQUIREMENTS_FILE}
trim_paths=${TRIM_PATHS[*]}
EOF
    exit 0
fi

for tool in curl tar lipo file python3; do
    command -v "$tool" >/dev/null 2>&1 || { echo "fetch-python-runtime: required tool missing: $tool" >&2; exit 1; }
done

mkdir -p "$CACHE_DIR/archives" "$CACHE_DIR/wheels"

download_archive() {
    local url="$1"
    local dest="$2"
    if [ -f "$dest" ]; then
        echo "fetch-python-runtime: reusing cached $dest"
        return
    fi
    echo "fetch-python-runtime: downloading $url"
    local tmp="${dest}.tmp.$$"
    curl -fsSL --retry 3 --retry-delay 2 "$url" -o "$tmp"
    mv "$tmp" "$dest"
    if curl -fsSL "${url}.sha256" -o "${dest}.sha256" 2>/dev/null; then
        expected=$(awk '{print $1}' "${dest}.sha256")
        actual=$(shasum -a 256 "$dest" | awk '{print $1}')
        if [ -n "$expected" ] && [ "$expected" != "$actual" ]; then
            rm -f "$dest" "${dest}.sha256"
            echo "fetch-python-runtime: SHA-256 mismatch for $dest" >&2
            exit 1
        fi
    fi
}

download_archive "$ARM_URL" "$CACHE_DIR/archives/$ARM_ARCHIVE"
download_archive "$X64_URL" "$CACHE_DIR/archives/$X64_ARCHIVE"

work=$(mktemp -d "${TMPDIR:-/tmp}/tatai-fetch-python.XXXXXX")
trap 'rm -rf "$work"' EXIT INT TERM

mkdir -p "$work/arm64" "$work/x86_64" "$work/universal" "$work/wheels"
tar -xzf "$CACHE_DIR/archives/$ARM_ARCHIVE" -C "$work/arm64"
tar -xzf "$CACHE_DIR/archives/$X64_ARCHIVE" -C "$work/x86_64"

arm_root="$work/arm64/python"
x64_root="$work/x86_64/python"
uni_root="$work/universal/python"
[ -d "$arm_root" ] && [ -d "$x64_root" ] || { echo "fetch-python-runtime: unexpected archive layout" >&2; exit 1; }

echo "fetch-python-runtime: merging arm64 and x86_64 into universal2 runtime"
cp -R "$arm_root" "$uni_root"

# Merge every Mach-O binary present in both architectures with lipo.
while IFS= read -r -d '' rel; do
    rel="${rel#./}"
    a_file="$arm_root/$rel"
    x_file="$x64_root/$rel"
    u_file="$uni_root/$rel"
    if [ -L "$a_file" ] || [ ! -f "$a_file" ] || [ ! -f "$x_file" ] || [ -L "$x_file" ]; then
        continue
    fi
    if file -b "$a_file" | grep -q 'Mach-O'; then
        if file -b "$x_file" | grep -q 'Mach-O'; then
            lipo -create "$a_file" "$x_file" -output "${u_file}.lipo"
            chmod --reference="$a_file" "${u_file}.lipo" 2>/dev/null || chmod "$(stat -f '%OLp' "$a_file")" "${u_file}.lipo"
            mv "${u_file}.lipo" "$u_file"
        fi
    fi
done < <(cd "$arm_root" && find . -type f -print0)

echo "fetch-python-runtime: trimming redundant stdlib modules"
for rel in "${TRIM_PATHS[@]}"; do
    rm -rf "$uni_root/$rel"
done
rm -rf "$uni_root/lib/python${PYTHON_MAJOR_MINOR}/lib-dynload"/_tkinter*.so \
       "$uni_root/lib"/libtcl* "$uni_root/lib"/libtk* "$uni_root/lib"/tcl* "$uni_root/lib"/tk* \
       "$uni_root/share" "$uni_root/include"
find "$uni_root" -type d -name '__pycache__' -exec rm -rf {} +

# Install pinned wheels from requirements-app.txt into site-packages without needing pip at runtime.
if [ -f "$REQUIREMENTS_FILE" ]; then
    site_packages="$uni_root/lib/python${PYTHON_MAJOR_MINOR}/site-packages"
    mkdir -p "$site_packages"
    pip_args=(--only-binary=:all: --python-version "${PYTHON_MAJOR_MINOR}" --implementation cp --abi "cp${PYTHON_MAJOR_MINOR/./}")
    if [ -n "$PIP_INDEX_URL" ]; then
        pip_args+=(--index-url "$PIP_INDEX_URL")
    fi
    if grep -q -- '--hash=' "$REQUIREMENTS_FILE"; then
        pip_args+=(--require-hashes)
    fi

    echo "fetch-python-runtime: downloading universal2/arch wheels for $REQUIREMENTS_FILE"
    # Prefer universal2 wheels; fall back to merging arm64 + x86_64 wheels when needed.
    if "$uni_root/bin/python3" -m pip download "${pip_args[@]}" --platform macosx_11_0_universal2 \
        -r "$REQUIREMENTS_FILE" -d "$work/wheels/universal" 2>/dev/null; then
        for whl in "$work/wheels/universal"/*.whl; do
            "$uni_root/bin/python3" -m zipfile -e "$whl" "$site_packages"
        done
    else
        mkdir -p "$work/wheels/arm64" "$work/wheels/x86_64" "$work/sp-arm64" "$work/sp-x86_64"
        "$uni_root/bin/python3" -m pip download "${pip_args[@]}" --platform macosx_11_0_arm64 \
            -r "$REQUIREMENTS_FILE" -d "$work/wheels/arm64"
        "$uni_root/bin/python3" -m pip download "${pip_args[@]}" --platform macosx_11_0_x86_64 \
            -r "$REQUIREMENTS_FILE" -d "$work/wheels/x86_64"
        for whl in "$work/wheels/arm64"/*.whl; do
            "$uni_root/bin/python3" -m zipfile -e "$whl" "$work/sp-arm64"
        done
        for whl in "$work/wheels/x86_64"/*.whl; do
            "$uni_root/bin/python3" -m zipfile -e "$whl" "$work/sp-x86_64"
        done
        cp -R "$work/sp-arm64"/. "$site_packages"/
        while IFS= read -r -d '' rel; do
            rel="${rel#./}"
            a_so="$work/sp-arm64/$rel"
            x_so="$work/sp-x86_64/$rel"
            u_so="$site_packages/$rel"
            if [ -f "$a_so" ] && [ -f "$x_so" ] && file -b "$a_so" | grep -q 'Mach-O'; then
                lipo -create "$a_so" "$x_so" -output "${u_so}.lipo"
                chmod 755 "${u_so}.lipo"
                mv "${u_so}.lipo" "$u_so"
            fi
        done < <(cd "$work/sp-arm64" && find . -type f -name '*.so' -print0)
    fi
    # Remove pip/wheel packaging tools from bundled runtime if present.
    rm -rf "$site_packages"/pip* "$site_packages"/setuptools* "$site_packages"/wheel*
fi

echo "fetch-python-runtime: smoke-testing universal2 Python runtime"
"$uni_root/bin/python3" -I -c "import ssl, sqlite3, cryptography, websockets; print('python-runtime-ok', cryptography.__version__, websockets.__version__)"

mkdir -p "$(dirname "$OUTPUT_DIR")"
rm -rf "$OUTPUT_DIR"
mv "$uni_root" "$OUTPUT_DIR"

PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$repo" "$OUTPUT_DIR/bin/python3" -B -c "
import sys
from pathlib import Path
from tatai.install.app_installer import python_runtime_manifest
sys.path.insert(1, str(Path('$repo') / 'scripts'))
import project_install as install
m = python_runtime_manifest('$OUTPUT_DIR', python_version='$PYTHON_VERSION')
install.atomic_json(Path('$OUTPUT_DIR') / 'runtime-manifest.json', m)
print('runtime-manifest:', m['python_hash'], m['architectures'])
"
echo "fetch-python-runtime: ready at $OUTPUT_DIR ($(du -sh "$OUTPUT_DIR" | awk '{print $1}'))"
