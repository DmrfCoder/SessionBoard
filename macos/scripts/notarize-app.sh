#!/bin/sh
# Apple notarization, stapling, and Gatekeeper verification script for Tatai (M5-1).
#
# Pipeline:
#   1. (.app input) ditto -c -k --keepParent <App.app> <temp.zip>
#   2. xcrun notarytool submit <artifact> <auth> --wait
#   3. xcrun stapler staple <App.app or .dmg>
#   4. spctl -a -vvv -t install <App.app or .dmg>
#
# Credentials (choose one method):
#   A. Keychain profile (recommended for local release machines):
#        --keychain-profile <name>  or  NOTARY_KEYCHAIN_PROFILE=<name>
#        (created via: xcrun notarytool store-credentials <name> --apple-id ... --team-id ... --password ...)
#   B. App Store Connect API Key (recommended for CI):
#        --key <AuthKey_XXXX.p8> --key-id <KEYID> --issuer <ISSUER_UUID>
#        or APPLE_API_KEY_PATH + APPLE_API_KEY_ID + APPLE_API_ISSUER_ID
#   C. Apple ID + Team ID + App-Specific Password:
#        APPLE_ID + APPLE_TEAM_ID + APPLE_APP_PASSWORD
#
# Offline preflight mode:
#   --dry-run validates local bundle structure and signature, prints the exact
#   commands to be executed, and reports credential status without contacting Apple.
set -eu

target_path=""
keychain_profile="${NOTARY_KEYCHAIN_PROFILE:-}"
keychain_path="${NOTARY_KEYCHAIN:-}"
api_key_path="${APPLE_API_KEY_PATH:-}"
api_key_id="${APPLE_API_KEY_ID:-}"
api_issuer_id="${APPLE_API_ISSUER_ID:-}"
apple_id="${APPLE_ID:-}"
team_id="${APPLE_TEAM_ID:-}"
app_password="${APPLE_APP_PASSWORD:-}"
dry_run=0
skip_codesign_check=0

usage() {
    cat <<EOF
用法: $(basename "$0") --app <App.app> | --dmg <Installer.dmg> [选项]

选项:
  --app <path>                   待公证的 .app 包路径（自动 ditto 打包为 zip 提交并装订票据）
  --dmg <path>                   待公证的 .dmg 安装镜像路径（直接提交并装订票据）
  --keychain-profile <name>      notarytool 钥匙串配置名（环境变量 NOTARY_KEYCHAIN_PROFILE）
  --keychain <path>              可选的钥匙串文件路径（环境变量 NOTARY_KEYCHAIN）
  --key <path>                   App Store Connect API Key (.p8) 路径（环境变量 APPLE_API_KEY_PATH）
  --key-id <id>                  API Key ID（环境变量 APPLE_API_KEY_ID）
  --issuer <uuid>                API Issuer UUID（环境变量 APPLE_API_ISSUER_ID）
  --dry-run                      预检模式：检查目标包与凭据状态并打印计划执行的命令，不联网提交
  --skip-codesign-check          跳过提交前的本地 codesign --verify 检查
  -h, --help                     显示本帮助信息
EOF
}

print_credential_guide() {
    cat >&2 <<'EOF'
notarize-app: 缺少 Apple 公证（notarytool）认证凭据，请任选以下一种方式配置后重试：

方式一（本机推荐：Keychain Profile）
  1. 首次录入一次凭据：
       xcrun notarytool store-credentials "tatai-notary" \
         --apple-id "<your@apple.id>" \
         --team-id "<TEAMID>" \
         --password "<app-specific-password>"
  2. 提交公证：
       NOTARY_KEYCHAIN_PROFILE="tatai-notary" macos/scripts/notarize-app.sh --app <App.app>

方式二（CI 推荐：App Store Connect API Key）
  APPLE_API_KEY_PATH="/path/to/AuthKey_XXXXXXXXXX.p8" \
  APPLE_API_KEY_ID="XXXXXXXXXX" \
  APPLE_API_ISSUER_ID="00000000-0000-0000-0000-000000000000" \
    macos/scripts/notarize-app.sh --app <App.app>

方式三（Apple ID 环境变量）
  APPLE_ID="<your@apple.id>" APPLE_TEAM_ID="<TEAMID>" APPLE_APP_PASSWORD="<app-specific-password>" \
    macos/scripts/notarize-app.sh --app <App.app>

若仅需离线核对打包与命令顺序，可追加 --dry-run 执行预检。
EOF
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --app|--dmg)
            [ "$#" -ge 2 ] || { echo "notarize-app: $1 缺少路径参数" >&2; exit 2; }
            target_path="$2"; shift 2 ;;
        --keychain-profile)
            [ "$#" -ge 2 ] || { echo "notarize-app: --keychain-profile 缺少参数" >&2; exit 2; }
            keychain_profile="$2"; shift 2 ;;
        --keychain)
            [ "$#" -ge 2 ] || { echo "notarize-app: --keychain 缺少参数" >&2; exit 2; }
            keychain_path="$2"; shift 2 ;;
        --key)
            [ "$#" -ge 2 ] || { echo "notarize-app: --key 缺少参数" >&2; exit 2; }
            api_key_path="$2"; shift 2 ;;
        --key-id)
            [ "$#" -ge 2 ] || { echo "notarize-app: --key-id 缺少参数" >&2; exit 2; }
            api_key_id="$2"; shift 2 ;;
        --issuer)
            [ "$#" -ge 2 ] || { echo "notarize-app: --issuer 缺少参数" >&2; exit 2; }
            api_issuer_id="$2"; shift 2 ;;
        --dry-run)
            dry_run=1; shift ;;
        --skip-codesign-check)
            skip_codesign_check=1; shift ;;
        -h|--help)
            usage; exit 0 ;;
        -*)
            echo "notarize-app: 未知参数: $1" >&2; exit 2 ;;
        *)
            if [ -z "$target_path" ]; then
                target_path="$1"; shift
            else
                echo "notarize-app: 多余的位置参数: $1" >&2; exit 2
            fi
            ;;
    esac
done

if [ -z "$target_path" ]; then
    echo "notarize-app: 请通过 --app 或 --dmg 指定待公证产物。" >&2
    usage >&2
    exit 2
fi

target_kind=""
case "$target_path" in
    *.app)
        if [ ! -d "$target_path" ] || [ ! -f "$target_path/Contents/Info.plist" ]; then
            echo "notarize-app: 无效的 .app 应用包: $target_path" >&2
            exit 1
        fi
        target_path=$(CDPATH= cd -- "$target_path" && pwd)
        target_kind="app"
        ;;
    *.dmg)
        if [ ! -f "$target_path" ]; then
            echo "notarize-app: 找不到 .dmg 文件: $target_path" >&2
            exit 1
        fi
        target_dir=$(CDPATH= cd -- "$(dirname -- "$target_path")" && pwd)
        target_path="$target_dir/$(basename -- "$target_path")"
        target_kind="dmg"
        ;;
    *)
        echo "notarize-app: 仅支持 .app 包或 .dmg 镜像，收到: $target_path" >&2
        exit 2
        ;;
esac

if [ "$skip_codesign_check" = "0" ] && [ "$target_kind" = "app" ]; then
    codesign --verify --strict "$target_path"
fi

auth_mode="none"
if [ -n "$keychain_profile" ]; then
    auth_mode="keychain-profile"
elif [ -n "$api_key_path" ] || [ -n "$api_key_id" ] || [ -n "$api_issuer_id" ]; then
    if [ -z "$api_key_path" ] || [ -z "$api_key_id" ] || [ -z "$api_issuer_id" ]; then
        echo "notarize-app: API Key 模式需同时提供 APPLE_API_KEY_PATH、APPLE_API_KEY_ID 和 APPLE_API_ISSUER_ID。" >&2
        print_credential_guide
        exit 2
    fi
    if [ ! -f "$api_key_path" ]; then
        echo "notarize-app: API Key 文件不存在: $api_key_path" >&2
        exit 1
    fi
    auth_mode="api-key"
elif [ -n "$apple_id" ] || [ -n "$team_id" ] || [ -n "$app_password" ]; then
    if [ -z "$apple_id" ] || [ -z "$team_id" ] || [ -z "$app_password" ]; then
        echo "notarize-app: Apple ID 模式需同时提供 APPLE_ID、APPLE_TEAM_ID 和 APPLE_APP_PASSWORD。" >&2
        print_credential_guide
        exit 2
    fi
    auth_mode="apple-id"
fi

if [ "$auth_mode" = "none" ] && [ "$dry_run" = "0" ]; then
    print_credential_guide
    exit 2
fi

work=$(mktemp -d "${TMPDIR:-/tmp}/tatai-notarize.XXXXXX")
trap 'rm -rf "$work"' EXIT INT TERM

if [ "$target_kind" = "app" ]; then
    submit_artifact="$work/$(basename "$target_path" .app).zip"
else
    submit_artifact="$target_path"
fi

if [ "$dry_run" = "1" ]; then
    echo "notarize-app: [dry-run] 目标产物: $target_path (类型=$target_kind)"
    echo "notarize-app: [dry-run] 认证方式: $auth_mode"
    if [ "$auth_mode" = "none" ]; then
        echo "notarize-app: [dry-run] 提示：尚未配置 Apple 公证凭据（正式公证需设置 NOTARY_KEYCHAIN_PROFILE 或 APPLE_API_KEY_*）。"
    fi
    if [ "$target_kind" = "app" ]; then
        echo "[dry-run] ditto -c -k --keepParent \"$target_path\" \"$submit_artifact\""
    fi
    case "$auth_mode" in
        keychain-profile)
            echo "[dry-run] xcrun notarytool submit \"$submit_artifact\" --keychain-profile \"$keychain_profile\" --wait" ;;
        api-key)
            echo "[dry-run] xcrun notarytool submit \"$submit_artifact\" --key \"$api_key_path\" --key-id \"$api_key_id\" --issuer \"$api_issuer_id\" --wait" ;;
        apple-id)
            echo "[dry-run] xcrun notarytool submit \"$submit_artifact\" --apple-id \"$apple_id\" --team-id \"$team_id\" --password \"<redacted>\" --wait" ;;
        none)
            echo "[dry-run] xcrun notarytool submit \"$submit_artifact\" --keychain-profile <PROFILE> --wait" ;;
    esac
    echo "[dry-run] xcrun stapler staple \"$target_path\""
    echo "[dry-run] spctl -a -vvv -t install \"$target_path\""
    exit 0
fi

if [ "$target_kind" = "app" ]; then
    echo "notarize-app: 正在使用 ditto 压缩应用包以供提交..."
    ditto -c -k --keepParent "$target_path" "$submit_artifact"
fi

echo "notarize-app: 正在向 Apple 公证服务提交（等待审核完成）..."
case "$auth_mode" in
    keychain-profile)
        if [ -n "$keychain_path" ]; then
            xcrun notarytool submit "$submit_artifact" --keychain-profile "$keychain_profile" --keychain "$keychain_path" --wait
        else
            xcrun notarytool submit "$submit_artifact" --keychain-profile "$keychain_profile" --wait
        fi
        ;;
    api-key)
        xcrun notarytool submit "$submit_artifact" --key "$api_key_path" --key-id "$api_key_id" --issuer "$api_issuer_id" --wait
        ;;
    apple-id)
        xcrun notarytool submit "$submit_artifact" --apple-id "$apple_id" --team-id "$team_id" --password "$app_password" --wait
        ;;
esac

echo "notarize-app: 正在装订（staple）离线公证票据..."
xcrun stapler staple "$target_path"

echo "notarize-app: 正在执行 Gatekeeper 验收（spctl -a -vvv -t install）..."
spctl -a -vvv -t install "$target_path"

echo "notarize-app: 公证、票据装订与 Gatekeeper 验收全部通过: $target_path"
