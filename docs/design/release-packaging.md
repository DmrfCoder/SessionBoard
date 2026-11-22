# 发布打包、签名公证、DMG 与 Sparkle 自动更新流水线设计（M5-1）

> 依据：`docs/design/macos-app.md` 第 3.3、7、10 节；`docs/product-release-plan.md` 第 5.7、6 节；`docs/execution/decisions.md` D2、D5、D13。
>
> 交付物：`macos/entitlements/Tatai.entitlements`、`macos/scripts/sign-app.sh`、`macos/scripts/notarize-app.sh`、`macos/scripts/build-dmg.sh`、`macos/scripts/generate-appcast.py`、`tests/test_packaging_scripts.py`。

## 1. 目标与发布流水线总览

国内首发要求 macOS 用户**不开终端、不依赖海外网络（GitHub / PyPI）**即可下载、验证、安装并自动更新塔台（Tatai）。完整的正式发版流水线由六步串联：

```mermaid
flowchart LR
    A["1. 拉取并合并通用 Python<br/>fetch-python-runtime.sh"] --> B["2. 组装 .app 应用包<br/>build-app.sh"]
    B --> C["3. 由内向外签名<br/>sign-app.sh"]
    C --> D["4. 公证与装订 .app<br/>notarize-app.sh"]
    D --> E["5. 生成压缩 DMG + SHA-256<br/>build-dmg.sh"]
    E --> F["6. 生成 Sparkle appcast.xml<br/>generate-appcast.py"]
    F --> G["上传至国内 CDN / releases/"]
```

## 2. Hardened Runtime 最小权限策略（`macos/entitlements/Tatai.entitlements`）

- 默认授权文件为最小空字典（`<dict/>`），不开启任何宽泛例外：
  - **禁止** `com.apple.security.get-task-allow`（Apple 公证会直接驳回，脚本在签名前后双阶段拦截）；
  - **不开启** `com.apple.security.cs.disable-library-validation`：只要内置 CPython 3.12 及所有 `.so` / `.dylib` 使用同一支团队的 Developer ID 证书由内向外签名，macOS Library Validation 即可自然通过；
  - 预留注释说明 `com.apple.security.cs.allow-unsigned-executable-memory`：若后续在真机公证验证中发现内置 Python 的 `ctypes` / `cffi` 回调触发 Hardened Runtime 拦截，可向 `sign-app.sh` 传入 `--allow-unsigned-exec-memory`（或 `TATAI_ALLOW_UNSIGNED_EXEC_MEMORY=1`）在不改动仓库默认 plist 的前提下临时验证，确认确有需要后再正式写入。

## 3. 由内向外签名（`macos/scripts/sign-app.sh`）

遵循 Apple 公证要求，**严禁使用已废弃的 `codesign --deep`**：

1. **真实 Mach-O 探测**：遍历 `App.app/Contents/`（跳过 `_CodeSignature` 与所有符号链接），通过读取前 8 字节魔数（32/64 位 Mach-O 与 Universal FAT，排除 Java class 误判）精准识别每一个真实 Mach-O 文件，不误签普通 `.sh`/`.py` 文本脚本。
2. **严格由内向外排序**（路径深度降序）：
   - 第 1 层：所有 `.so`、`.dylib` 及 Framework 内共享库（不附加 `--entitlements`，启用 `--options runtime`）；
   - 第 2 层：所有内嵌可执行文件（如 `Contents/Resources/python/bin/python3*`，启用 `--options runtime --entitlements`）；
   - 第 3 层：嵌套子包（`.xpc`、`.appex`、`.framework`、嵌套 `.app`，最深优先）；
   - 第 4 层（最后）：外层 `.app` 主包（自动覆盖 `Contents/MacOS/<CFBundleExecutable>` 并生成完整 `_CodeSignature/CodeResources`）。
3. **双模式支持**：
   - `--ad-hoc`：使用 `-s - -o runtime`（不带 `--timestamp`），专供无 Developer ID 证书的开发机和离线 CI 验证 Hardened Runtime 标记与逐文件签名完整性；
   - 正式发布模式（默认）：读取 `--identity` 或 `CODESIGN_IDENTITY="Developer ID Application: ..."`，强制启用 `--options runtime --timestamp --entitlements`，拒绝 `-` 身份与 `get-task-allow`。
4. **严格复核**：签名完成后自动执行 `codesign --verify --strict --verbose=2 <App.app>` 及每个嵌套 Mach-O 二进制的逐项 `codesign --verify --strict`，并在正式模式复查签名后导出的授权表不含 `get-task-allow`。

## 4. 公证、装订与 Gatekeeper 验收（`macos/scripts/notarize-app.sh`）

封装标准 Apple 公证闭环，支持 `.app` 与 `.dmg` 两种产物：

1. 输入 `.app` 时，使用 `ditto -c -k --keepParent` 压缩为临时 `.zip`（保留符号链接、资源分叉与签名）；
2. 调用 `xcrun notarytool submit <artifact> <auth> --wait` 等待 Apple 审核；
   - 支持 **Keychain Profile**（`NOTARY_KEYCHAIN_PROFILE` / `--keychain-profile`，本机发布推荐）、**App Store Connect API Key**（`APPLE_API_KEY_PATH` + `APPLE_API_KEY_ID` + `APPLE_API_ISSUER_ID`，CI 推荐）及 Apple ID 凭据；
   - 缺少凭据时立即以中文提示完整配置命令，避免神秘报错；
3. 调用 `xcrun stapler staple <target>` 装订离线公证票据（无网环境下 Gatekeeper 也能离线验票）；
4. 调用 `spctl -a -vvv -t install <target>` 复核 Gatekeeper 评估结果；
5. 提供 `--dry-run` 预检模式：在离线环境完整核对目标包结构与签名并打印计划命令，不触发网络请求。

## 5. DMG 封装与 SHA-256 校验（`macos/scripts/build-dmg.sh`）

- 使用 `ditto`（而非 `cp -r`）将签名后的 `.app` 复制到临时 staging 目录，确保签名、权限和符号链接 100% 保留；
- 在 staging 目录内创建 `/Applications` 软链接，支持用户双击 DMG 后拖拽安装；
- 调用原生 `hdiutil create -volname <卷标> -srcfolder <staging> -ov -format UDZO -imagekey zlib-level=9` 产出高压缩比只读镜像；
- 若配置了正式 `CODESIGN_IDENTITY`（且未传 `--no-sign`），同时对 `.dmg` 本身签名；
- 自动产出标准 `shasum -a 256` 格式的 `<名称>.dmg.sha256`（仅含文件名，在发布目录可直接 `shasum -a 256 -c` 校验）。

## 6. 国内 CDN 与 Sparkle 2 自动更新源（`macos/scripts/generate-appcast.py`）

- 生成符合 Sparkle 2 规范的 RSS 2.0 `appcast.xml`：
  - 声明 `xmlns:sparkle="http://www.andymatuschak.org/xml-namespaces/sparkle"` 与 `xmlns:dc`；
  - 包含 `<sparkle:version>`（构建号）、`<sparkle:shortVersionString>`（语义化版本号）、`<sparkle:minimumSystemVersion>`（默认 `13.0`）、可选 `<sparkle:channel>`（如 `beta`）；
  - `<enclosure>` 指向国内 CDN HTTPS 地址（如 `https://dl.<domain>/releases/Tatai-1.0.0-universal.dmg`），精确写入字节大小 `length`、`sparkle:os="macos"` 与 EdDSA 签名 `sparkle:edSignature`（正式发布开启 `--require-ed-signature`）；
  - 中文更新日志逐行经 `html.escape()` 严格转义并由 `xml.etree.ElementTree` 编码，彻底杜绝 XML 注入与标签破坏；
- 同步输出机器可读的 `release-manifest.json`（含 `latest`、历史 `releases`、`sha256`、`size`、`url`、`ed_signature`、`min_macos`），供官网下载按钮、国内 CDN 同步脚本与 `--previous-manifest` 增量合并使用。

## 7. 正式发版命令参考（需主人提供 Developer ID 与 Sparkle EdDSA 密钥后执行）

```sh
# 1. 拉取并合成 universal2 Python 3.12 运行时（仅首次或依赖升级时）
macos/scripts/fetch-python-runtime.sh --out /tmp/tatai-python-universal

# 2. 组装通用 .app
ARCHS="arm64 x86_64" VERSION="1.0.0" \
  TATAI_BUNDLED_PYTHON_SRC=/tmp/tatai-python-universal \
  macos/scripts/build-app.sh --output-dir dist/

# 3. 由内向外正式签名
CODESIGN_IDENTITY="Developer ID Application: <Name> (<TEAMID>)" \
  macos/scripts/sign-app.sh --app dist/Tatai.app

# 4. 提交公证并装订 .app 票据
NOTARY_KEYCHAIN_PROFILE="tatai-notary" \
  macos/scripts/notarize-app.sh --app dist/Tatai.app

# 5. 生成压缩 DMG、签名并公证 DMG
CODESIGN_IDENTITY="Developer ID Application: <Name> (<TEAMID>)" \
  macos/scripts/build-dmg.sh --app dist/Tatai.app --output dist/Tatai-1.0.0-universal.dmg --volname "塔台"
NOTARY_KEYCHAIN_PROFILE="tatai-notary" \
  macos/scripts/notarize-app.sh --dmg dist/Tatai-1.0.0-universal.dmg

# 6. 用 Sparkle sign_update 生成 EdDSA 签名并产出 appcast.xml 与 release-manifest.json
ED_SIG=$(/path/to/Sparkle/bin/sign_update -p dist/Tatai-1.0.0-universal.dmg)
python3 macos/scripts/generate-appcast.py \
  --artifact dist/Tatai-1.0.0-universal.dmg \
  --version 1.0.0 \
  --build "$(git rev-list --count HEAD)" \
  --cdn-base "https://dl.<your-domain>/releases/" \
  --ed-signature "$ED_SIG" \
  --require-ed-signature \
  --notes-file CHANGELOG-1.0.0.md \
  --appcast-out dist/appcast.xml \
  --manifest-out dist/release-manifest.json
```

## 8. 离线自动化验证与待真机确认项

- **已通过自动化验证**（`tests/test_packaging_scripts.py`）：
  - `Tatai.entitlements` 合法性与最小权限断言；
  - 真实 `build-app.sh --use-local-python-shim` 产出 `.app` + 注入真实内嵌 Mach-O `.so` 与可执行文件 → `sign-app.sh --ad-hoc` 由内向外签名顺序、零 `--deep`、`codesign --verify --strict --verbose=2` 与 Hardened Runtime 标志校验；
  - `build-dmg.sh` 产出真实 UDZO 镜像、`hdiutil imageinfo` 镜像头核验与 `.dmg.sha256` 逐字节校验；
  - `generate-appcast.py` 产出 Sparkle 2 `appcast.xml` + `release-manifest.json`、XML 结构校验、中文特殊字符转义及多版本历史合并；
  - `notarize-app.sh` 缺凭据中文指引、`--dry-run` 预检及全流程命令顺序校验。
- **留待真机与证书到位后验证**：
  - 使用真实 `Developer ID Application` 证书公证含完整 `universal2` CPython 3.12 运行时的 `.app`；
  - 确认复制出 `.app` 到 `~/Library/Application Support/Tatai/runtime/python/<hash>/` 后的内嵌 Python 与 `cryptography`/`websockets` `.so` 在另一台开启 Gatekeeper 的 Mac 上是否需要 `--allow-unsigned-exec-memory`；
  - 接入 Sparkle 2 SwiftPM 依赖（`SPUStandardUpdaterController`）及 `Info.plist` 中的正式 `SUFeedURL` / `SUPublicEDKey`（待产品域名与 EdDSA 公钥定稿后写入 `macos/Sources/`）。
