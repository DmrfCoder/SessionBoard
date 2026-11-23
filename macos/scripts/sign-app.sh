#!/bin/sh
# Inside-out code signing for the Tatai macOS .app bundle (M5-1).
#
# Follows Apple notarization rules strictly:
# - Discovers every Mach-O binary (.so, .dylib, embedded Python binaries, helpers)
#   and nested bundle (.xpc, .appex, .framework, nested .app) inside Contents/
#   and signs them strictly inside-out (deepest path first), signing the outer
#   .app bundle last.
# - NEVER uses the deprecated `codesign --deep` flag.
# - Supports two modes:
#     1. --ad-hoc: local/offline CI signing with `-s - -o runtime` (no timestamp)
#        for verifying Hardened Runtime and inside-out bundle integrity without
#        a Developer ID certificate.
#     2. Formal release mode (default): reads `--identity` or `CODESIGN_IDENTITY`
#        (e.g. "Developer ID Application: ..."), enables `--options runtime
#        --timestamp --entitlements`, verifies no `get-task-allow` entitlement is
#        present before or after signing, and validates with `codesign --verify --strict`.
#
# Usage:
#   macos/scripts/sign-app.sh --app path/to/Tatai.app --ad-hoc
#   CODESIGN_IDENTITY="Developer ID Application: Example (TEAMID)" \
#       macos/scripts/sign-app.sh --app path/to/Tatai.app
set -eu

here=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
default_entitlements="$here/entitlements/Tatai.entitlements"

app_path=""
mode="release"
identity="${CODESIGN_IDENTITY:-}"
entitlements="${ENTITLEMENTS:-$default_entitlements}"
allow_unsigned_exec_memory="${TATAI_ALLOW_UNSIGNED_EXEC_MEMORY:-0}"
dry_run=0
verbose=0

usage() {
    cat <<EOF
用法: $(basename "$0") --app <App.app> [选项]

选项:
  --app <path>                   待签名的 .app 包路径（也可作为首个位置参数传入）
  --ad-hoc                       临时签名模式（-s - -o runtime，无时间戳，供离线 CI / 无证书本机实测）
  --identity <name>              正式签名证书身份（默认读取环境变量 CODESIGN_IDENTITY）
  --entitlements <plist>         Hardened Runtime 授权文件（默认: macos/entitlements/Tatai.entitlements）
  --allow-unsigned-exec-memory   临时开启 com.apple.security.cs.allow-unsigned-executable-memory（供 Python ctypes 实测）
  --dry-run                      仅输出由内向外的签名计划与命令，不修改 .app 包
  --verbose                      输出更详细的签名日志
  -h, --help                     显示本帮助信息
EOF
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --app)
            [ "$#" -ge 2 ] || { echo "sign-app: --app 缺少路径参数" >&2; exit 2; }
            app_path="$2"; shift 2 ;;
        --ad-hoc)
            mode="ad-hoc"; shift ;;
        --identity)
            [ "$#" -ge 2 ] || { echo "sign-app: --identity 缺少证书名称" >&2; exit 2; }
            identity="$2"; shift 2 ;;
        --entitlements)
            [ "$#" -ge 2 ] || { echo "sign-app: --entitlements 缺少 plist 路径" >&2; exit 2; }
            entitlements="$2"; shift 2 ;;
        --allow-unsigned-exec-memory)
            allow_unsigned_exec_memory=1; shift ;;
        --dry-run)
            dry_run=1; shift ;;
        --verbose)
            verbose=1; shift ;;
        -h|--help)
            usage; exit 0 ;;
        -*)
            echo "sign-app: 未知参数: $1" >&2; exit 2 ;;
        *)
            if [ -z "$app_path" ]; then
                app_path="$1"; shift
            else
                echo "sign-app: 多余的位置参数: $1" >&2; exit 2
            fi
            ;;
    esac
done

if [ -z "$app_path" ]; then
    echo "sign-app: 请通过 --app 指定待签名的 .app 路径。" >&2
    usage >&2
    exit 2
fi

if [ ! -d "$app_path" ] || [ ! -f "$app_path/Contents/Info.plist" ]; then
    echo "sign-app: 无效的 macOS 应用包（缺少 Contents/Info.plist）: $app_path" >&2
    exit 1
fi

app_path=$(CDPATH= cd -- "$app_path" && pwd)

if [ ! -f "$entitlements" ]; then
    echo "sign-app: 找不到授权文件: $entitlements" >&2
    exit 1
fi

plutil -lint "$entitlements" >/dev/null

if [ "$mode" = "ad-hoc" ]; then
    identity="-"
else
    if [ -z "$identity" ]; then
        cat >&2 <<'EOF'
sign-app: 正式发布签名模式未配置签名证书。

请设置环境变量 CODESIGN_IDENTITY 或传入 --identity，例如：
  CODESIGN_IDENTITY="Developer ID Application: Your Name (TEAMID)" \
    macos/scripts/sign-app.sh --app macos/.build/app/Tatai.app

若仅需在无 Developer ID 证书的本机或离线 CI 中演练由内向外签名与 Hardened Runtime，
请显式追加 --ad-hoc 参数。
EOF
        exit 2
    fi
    if [ "$identity" = "-" ]; then
        echo "sign-app: 正式发布模式不允许使用 ad-hoc 身份 '-'，如需临时签名请使用 --ad-hoc。" >&2
        exit 2
    fi
fi

work=$(mktemp -d "${TMPDIR:-/tmp}/tatai-sign-app.XXXXXX")
trap 'rm -rf "$work"' EXIT INT TERM

python_bin="${SIGN_PYTHON:-/usr/bin/python3}"
if [ ! -x "$python_bin" ]; then
    python_bin=$(command -v python3)
fi

effective_entitlements="$entitlements"
if [ "$allow_unsigned_exec_memory" = "1" ] || [ "$mode" = "ad-hoc" ]; then
    effective_entitlements="$work/Tatai.effective.entitlements"
    PYTHONDONTWRITEBYTECODE=1 "$python_bin" - "$entitlements" "$effective_entitlements" "$allow_unsigned_exec_memory" "$mode" <<'PY'
import plistlib
import sys
from pathlib import Path

src = Path(sys.argv[1])
dst = Path(sys.argv[2])
allow_exec = sys.argv[3] == '1'
mode = sys.argv[4]
data = plistlib.loads(src.read_bytes())
if not isinstance(data, dict):
    raise SystemExit('entitlements root must be a dict')
if allow_exec:
    data['com.apple.security.cs.allow-unsigned-executable-memory'] = True
if mode == 'ad-hoc':
    # Ad-hoc signatures have no Team ID, so AMFI Library Validation under Hardened
    # Runtime rejects loading co-bundled libpython3.12.dylib / .so extensions unless
    # disabled for ad-hoc builds. Developer ID release builds share a real Team ID
    # and NEVER add this entitlement.
    data['com.apple.security.cs.disable-library-validation'] = True
with dst.open('wb') as f:
    plistlib.dump(data, f, fmt=plistlib.FMT_XML, sort_keys=True)
PY
    plutil -lint "$effective_entitlements" >/dev/null
fi

# Reject get-task-allow in release mode before touching the bundle (using plistlib so dots in key names are literal).
if [ "$mode" = "release" ]; then
    if ! PYTHONDONTWRITEBYTECODE=1 "$python_bin" - "$effective_entitlements" <<'PY'
import plistlib
import sys
from pathlib import Path

data = plistlib.loads(Path(sys.argv[1]).read_bytes())
if isinstance(data, dict) and data.get('com.apple.security.get-task-allow'):
    sys.exit(1)
PY
    then
        echo "sign-app: 拒绝签名：正式发布授权文件中包含 com.apple.security.get-task-allow=true，Apple 公证将直接驳回。" >&2
        exit 1
    fi
fi

# Resolve main bundle executable path so it is signed cleanly by the outer .app step.
bundle_exec_name=$(plutil -extract CFBundleExecutable raw -o - "$app_path/Contents/Info.plist")
main_exec="$app_path/Contents/MacOS/$bundle_exec_name"
if [ ! -f "$main_exec" ]; then
    echo "sign-app: 找不到 Info.plist 声明的主可执行文件: $main_exec" >&2
    exit 1
fi

# Discover Mach-O binaries and nested bundles strictly inside-out using Python stdlib
# (checks actual Mach-O magic headers so scripts/text files with .so or +x are skipped,
# and symlinks are never re-signed as duplicates).

PYTHONDONTWRITEBYTECODE=1 "$python_bin" - "$app_path" "$main_exec" "$work/plan.tsv" <<'PY'
import os
import struct
import sys
from pathlib import Path

app_root = Path(sys.argv[1]).resolve()
main_exec = Path(sys.argv[2]).resolve()
out_path = Path(sys.argv[3])

MACHO_MAGICS = {
    b'\xfe\xed\xfa\xce',  # MH_MAGIC
    b'\xce\xfa\xed\xfe',  # MH_CIGAM
    b'\xfe\xed\xfa\xcf',  # MH_MAGIC_64
    b'\xcf\xfa\xed\xfe',  # MH_CIGAM_64
    b'\xca\xfe\xba\xbe',  # FAT_MAGIC (universal binary)
    b'\xbe\xba\xfe\xca',  # FAT_CIGAM
    b'\xca\xfe\xba\xbf',  # FAT_MAGIC_64
    b'\xbf\xba\xfe\xca',  # FAT_CIGAM_64
}

BUNDLE_SUFFIXES = ('.framework', '.xpc', '.appex', '.app', '.bundle', '.plugin')
LIB_SUFFIXES = ('.dylib', '.so')


def is_macho(path: Path) -> bool:
    try:
        with path.open('rb') as f:
            head = f.read(8)
    except OSError:
        return False
    if len(head) < 4:
        return False
    magic = head[:4]
    if magic not in MACHO_MAGICS:
        return False
    # Disambiguate Java class files (0xCAFEBABE followed by class version >= 45)
    # from Mach-O universal fat headers (nfat_arch is small, typically 1..20).
    if magic == b'\xca\xfe\xba\xbe' and len(head) >= 8:
        nfat_arch = struct.unpack('>I', head[4:8])[0]
        if nfat_arch == 0 or nfat_arch > 64:
            return False
    return True


def is_library(path: Path) -> bool:
    name = path.name.lower()
    if any(name.endswith(ext) for ext in LIB_SUFFIXES):
        return True
    if '.dylib.' in name:
        return True
    # Framework shared library inside Contents/Frameworks/Foo.framework/Versions/A/Foo
    parts = path.parts
    for idx, part in enumerate(parts):
        if part.endswith('.framework') and idx + 1 < len(parts):
            fw_name = part[:-len('.framework')]
            if path.name == fw_name:
                return True
    return False


nested_bundles = []
macho_libs = []
macho_execs = []

contents = app_root / 'Contents'
for dirpath, dirnames, filenames in os.walk(str(contents), followlinks=False):
    current = Path(dirpath)
    # Never descend into existing _CodeSignature metadata
    dirnames[:] = [d for d in sorted(dirnames) if d != '_CodeSignature']
    for d in list(dirnames):
        candidate = current / d
        if candidate.is_symlink():
            dirnames.remove(d)
            continue
        if any(d.endswith(sfx) for sfx in BUNDLE_SUFFIXES):
            nested_bundles.append(candidate)
    for name in sorted(filenames):
        candidate = current / name
        if candidate.is_symlink() or not candidate.is_file():
            continue
        resolved = candidate.resolve()
        if resolved == main_exec:
            continue
        if not is_macho(candidate):
            continue
        if is_library(candidate):
            macho_libs.append(candidate)
        else:
            macho_execs.append(candidate)


def depth_key(p: Path):
    rel = p.relative_to(app_root)
    return (-len(rel.parts), rel.as_posix())


macho_libs.sort(key=depth_key)
macho_execs.sort(key=depth_key)
nested_bundles.sort(key=depth_key)

lines = []
for p in macho_libs:
    lines.append('lib\t' + str(p))
for p in macho_execs:
    lines.append('exec\t' + str(p))
for p in nested_bundles:
    lines.append('bundle\t' + str(p))
lines.append('app\t' + str(app_root))

out_path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
PY

run_codesign() {
    kind="$1"
    target="$2"

    set -- codesign --force --options runtime --sign "$identity"
    if [ "$mode" = "release" ]; then
        set -- "$@" --timestamp
    fi
    if [ "$kind" = "exec" ] || [ "$kind" = "app" ]; then
        set -- "$@" --entitlements "$effective_entitlements"
    fi
    if [ "$verbose" = "1" ]; then
        set -- "$@" --verbose
    fi
    set -- "$@" "$target"

    if [ "$dry_run" = "1" ]; then
        printf '[dry-run][%s] ' "$kind"
        for arg in "$@"; do
            printf '%s ' "$arg"
        done
        printf '\n'
    else
        "$@"
    fi
}

refresh_python_manifest() {
    py_dir="$app_path/Contents/Resources/python"
    manifest_file="$py_dir/runtime-manifest.json"
    payload_dir="$app_path/Contents/Resources/payload"
    [ -f "$manifest_file" ] && [ -f "$payload_dir/tatai/install/app_installer.py" ] || return 0
    PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$payload_dir" "$python_bin" -B - "$py_dir" "$manifest_file" "$payload_dir" <<'PY'
import json
import os
import sys
from pathlib import Path

py_dir = Path(sys.argv[1])
manifest_file = Path(sys.argv[2])
payload_dir = Path(sys.argv[3])
scripts_dir = str(payload_dir / 'scripts')
if scripts_dir not in sys.path:
    sys.path.insert(1, scripts_dir)

import project_install as install
from tatai.install.app_installer import python_runtime_manifest

old = json.loads(manifest_file.read_text(encoding='utf-8'))
updated = python_runtime_manifest(
    py_dir,
    interpreter=old.get('interpreter') or 'bin/python3',
    python_version=old.get('python_version'),
)
install.atomic_json(manifest_file, updated)
os.chmod(manifest_file, 0o644)
PY
}

lib_count=0
exec_count=0
bundle_count=0

while IFS="$(printf '\t')" read -r kind target; do
    [ -n "$kind" ] || continue
    case "$kind" in
        lib) lib_count=$((lib_count + 1)) ;;
        exec) exec_count=$((exec_count + 1)) ;;
        bundle) bundle_count=$((bundle_count + 1)) ;;
        app)
            if [ "$dry_run" = "0" ] && [ $((lib_count + exec_count)) -gt 0 ]; then
                refresh_python_manifest
            fi
            ;;
    esac
    run_codesign "$kind" "$target"
done < "$work/plan.tsv"

if [ "$dry_run" = "1" ]; then
    echo "sign-app: [dry-run] 完成计划生成（mode=${mode}, libs=${lib_count}, execs=${exec_count}, nested_bundles=${bundle_count}, app=1）"
    exit 0
fi

# Strict verification of the outer bundle AND every nested Mach-O binary.
codesign --verify --strict --verbose=2 "$app_path"

while IFS="$(printf '\t')" read -r kind target; do
    [ -n "$kind" ] || continue
    if [ "$kind" = "lib" ] || [ "$kind" = "exec" ] || [ "$kind" = "bundle" ]; then
        codesign --verify --strict "$target"
    fi
done < "$work/plan.tsv"

# Final guard in release mode: confirm signed binary carries no get-task-allow.
if [ "$mode" = "release" ]; then
    signed_ent="$work/signed-entitlements.plist"
    if codesign -d --entitlements :- "$app_path" > "$signed_ent" 2>/dev/null; then
        if grep -q "com.apple.security.get-task-allow" "$signed_ent"; then
            echo "sign-app: 签名后校验失败：应用包授权中仍存在 get-task-allow。" >&2
            exit 1
        fi
    fi
fi

echo "sign-app: 签名与严格校验通过（mode=${mode}, libs=${lib_count}, execs=${exec_count}, nested_bundles=${bundle_count}, target=${app_path}）"
