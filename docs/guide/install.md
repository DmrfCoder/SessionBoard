# 安装、迁移与卸载指南

本指南介绍如何在 macOS 上安装 **塔台（Tatai）**、配置登录自启、从早期命令行脚本安装平滑迁移，以及如何干净卸载。

> 相关文档：[七端宿主接入说明](hosts.md) · [权限档位说明](permissions.md) · [故障排查](troubleshooting.md)

---

## 1. 系统要求

- **操作系统**：macOS 13.0（Ventura）及以上版本。
- **芯片架构**：提供 `universal2` 通用安装包，同时原生支持 Apple Silicon（M 系列）与 Intel Mac。
- **零额外依赖**：正式安装包内置独立、可重定位的 Python 3.12 运行时与全部必要依赖（`cryptography`、`websockets`），**不需要**安装 Xcode Command Line Tools、Homebrew 或手动 `pip install`，安装全程无需访问 GitHub 或 PyPI。

---

## 2. 首次安装（5 分钟完成）

1. **下载安装包**  
   从国内 CDN 下载 `Tatai-<版本>-universal.dmg`（可同时下载 `.dmg.sha256` 校验文件）：
   ```sh
   shasum -a 256 -c Tatai-1.0.0-universal.dmg.sha256
   ```
2. **拖入「应用程序」文件夹**  
   双击 `.dmg` 打开镜像窗口，将 **塔台** 图标拖动到右侧的 **Applications（应用程序）** 文件夹中。
   > **为什么必须移到「应用程序」？**  
   > macOS Gatekeeper 会对直接从「下载」目录打开的未移动应用启用 **App Translocation**（映射到每次重启都会变化的随机只读路径）。塔台在启动时会自动检测当前位置：若发现仍在随机路径或「下载」目录中，会弹出明确提示并提供移至「应用程序」指引；在移入之前不会登记宿主钩子，避免写入失效路径。
3. **打开应用与首次引导**  
   从「应用程序」或聚焦搜索启动塔台：
   - 顶部菜单栏会出现塔台状态图标（不在 Dock 占位置）；
   - 应用将包内的服务代码与内置 Python 运行时**复制到本机数据目录的不可变版本目录**中（这样日后移动、更新或替换应用包时，宿主钩子与运行中的后台服务都不会断链）；
   - 随后自动启动后台服务，并用你的默认浏览器打开一次性安全引导链接（`http://127.0.0.1:<端口>/auth/bootstrap?ticket=...`）。
4. **按引导完成初始配置**  
   - 核对数据读取范围与插件清单；
   - 选择要接入的宿主（Codex / Claude / Antigravity / TRAE）；
   - 为每个宿主端选择权限档位（详见 [权限档位说明](permissions.md)）；
   - 可选：扫码配对手机、绑定飞书机器人。

### 在测试机打开未公证（Ad-hoc 签名）测试包的方法

正式渠道发布的安装包会经过 Apple Developer ID 签名与公证，双击即可直接打开。在正式公证证书启用前，如果你拿到的是 **Ad-hoc 临时签名测试包**（例如跨机拷贝的 `Tatai-1.0.0-universal.dmg`），macOS Gatekeeper 在首次打开时可能会提示「无法验证开发者」或「已损坏」：

1. 先双击 `.dmg`，将 **塔台（Tatai.app）** 拖入 `/Applications`（应用程序）文件夹；
2. 打开「终端」，执行一次清除隔离属性命令：
   ```sh
   xattr -dr com.apple.quarantine /Applications/Tatai.app
   ```
3. 之后即可像普通应用一样从「应用程序」或聚焦搜索启动塔台（无需再重复执行该命令）。

---

## 3. 登录时自动打开与日常控制

- **开机自启**：可在首次引导最后一步，或随时在菜单栏点击 **「登录时自动打开」** 开启。塔台使用 macOS 原生 `SMAppService.mainApp` 注册登录项，不往 `~/Library/LaunchAgents` 写散落配置文件；你也可以随时在「系统设置 → 通用 → 登录项」中查看或关闭。
- **暂停与恢复**：点击菜单栏 **「暂停」** 会优雅停止后台服务并持久化暂停标记，此时各宿主钩子会自动快速放行（零阻塞），重启应用后也会维持暂停状态，直到你点击 **「恢复」**。
- **退出保护**：点击 **「退出」** 前，塔台会检查是否有正在执行中的看板回合或待发追问；若有活跃回合，会弹窗询问「等待结束」或「仍然退出」，防止意外打断长任务。
- **自动更新**：通过内置 Sparkle 2 从国内 CDN 拉取经 Developer ID 公证与 EdDSA 签名的更新包；更新安装会等待所有活跃回合结束后再切换，若新版启动异常，会自动回滚到上一份不可变运行时并在菜单栏提示。

---

## 4. 数据存放位置

- 正式版数据目录：`~/Library/Application Support/Tatai/`（权限 `0700`；密钥与配置文件均为 `0600`）。
- 早期开发 / 脚本安装版数据目录：`~/.codex/session-board-ui/`。
- **不复制会话正文**：塔台只保存看板自身的状态库（`board-state.sqlite3`、`session-hosts.sqlite3`）、中继密钥与设备表、权限配置、飞书配置与上传附件；各家宿主的聊天记录仍直接只读原文件。
- **磁盘空间自动治理**：上传图片、交接包与历史安装报告默认按保留期（30 天）与总容量上限（512 MB）自动清理，且始终保护活跃会话中的附件不被误删。

---

## 5. 从早期命令行脚本安装迁移

如果你此前使用仓库中的 `scripts/project_lifecycle.py install`（launchd 常驻）运行过旧版 SessionBoard：

1. **避免双实例冲突**：新版菜单栏应用检测到旧自启项 `~/Library/LaunchAgents/com.codex.session-board-ui.plist` 时，不会抢占端口，而是提示进入迁移流程。
2. **数据无损迁移（手机免重新扫码）**：  
   在确保当前没有正在执行的回合后，可使用内置迁移工具（详见 [改名与迁移设计](../design/rename-migration.md)）：
   ```sh
   # 先预演（不写任何文件）
   python3 scripts/rename_switch.py migrate-data \
     --old-data-dir ~/.codex/session-board-ui \
     --new-data-dir "$HOME/Library/Application Support/Tatai" \
     --dry-run

   # 正式迁移（自动收敛 SQLite WAL、保留 0600 密钥与已配对设备、保留旧目录不删除）
   python3 scripts/rename_switch.py migrate-data \
     --old-data-dir ~/.codex/session-board-ui \
     --new-data-dir "$HOME/Library/Application Support/Tatai" \
     --home "$HOME" \
     --remove-legacy-launchagents
   ```
3. **随时一键回滚**：迁移不会删除旧目录，如遇任何不适应，可执行：
   ```sh
   python3 scripts/rename_switch.py rollback-data \
     --new-data-dir "$HOME/Library/Application Support/Tatai" \
     --home "$HOME"
   ```

---

## 6. 干净卸载

塔台只管理属于自己的插件、自启项与数据目录，绝不改动宿主的账号或聊天记录。

1. **先在设置页停用宿主接入**：打开设置页 → 宿主接入 → 关闭已启用的 Codex / Claude / Antigravity / TRAE 插件与钩子（也可通过命令行 `python3 scripts/project_lifecycle.py uninstall` 卸载旧脚本版）。
2. **退出并移除应用**：在菜单栏点击 **「退出」**，再将「应用程序」中的 **塔台** 移至废纸篓。
3. **保留或清除用户数据**：
   - 默认卸载**保留**你的数据目录（方便日后重装直接恢复设备配对与配置）；
   - 如需彻底删除所有本地状态、已配对设备与缓存，可在设置页点击「清除全部数据」，或手动删除 `~/Library/Application Support/Tatai/`（旧版为 `~/.codex/session-board-ui/`）。
   - 如果配置过飞书通知且将 App Secret 存入了钥匙串，可在「钥匙串访问」中删除服务名为 `tatai.feishu` 的条目。
