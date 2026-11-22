# 改名切换（SessionBoard → 塔台 / Tatai）与数据迁移演练设计（M4-7）

> 依据：`docs/product-release-plan.md` 第 5.1 节；`docs/execution/decisions.md` D2、D11；`docs/design/macos-app.md` 第 4、8.4 节。
>
> 交付物：`tatai/install/rename_switch.py`、`scripts/rename_switch.py`、`tests/test_rename_migration_rehearsal.py`。

## 1. D2 / D11 切换铁律

在主人正式确认生产切换窗口之前：

1. **当前仓库里的 `tatai/identity.py` 与 `macos/Sources/TataiKit/Identity.swift` 保持旧值不动**，避免干扰主人日常运行在 `~/.codex/session-board-ui` 的生产看板；
2. 所有源码标识切换、用户数据目录迁移、旧 LaunchAgent 卸除与插件换名重装均封装在独立可演练、可无损回滚的工具中，先在 `$TMPDIR` 临时副本和临时 `HOME` 中 100% 验证通过；
3. `scripts/rename_switch.py switch-identity` 默认禁止修改自身所在仓库（必须先复制到临时目录演练，或在正式切换窗口显式追加 `--allow-current-repo`）。

## 2. 正式版标识对照表（`TATAI_TARGET_IDENTITY` vs `LEGACY_IDENTITY`）

| 标识项 | 开发期旧值（`legacy`） | 正式发布值（`tatai`） | 同步位置 |
|---|---|---|---|
| 产品名称 (`PRODUCT_NAME`) | `SessionBoard` | `塔台`（英文 `Tatai`） | `tatai/identity.py`、`Identity.swift` |
| 页面标题 (`PAGE_TITLE`) | `AI SessionBoard` | `塔台 · AI 会话看板` | `tatai/identity.py` |
| 服务名 (`SERVICE`) | `session-board` | `tatai` | `tatai/identity.py`、`Identity.swift` |
| Bundle ID / LaunchAgent 标签 | `net.jofun.tatai` / `com.codex.session-board-ui` | `net.jofun.tatai` | `tatai/identity.py`、`Identity.swift` |
| 默认数据目录 (`DATA_DIR`) | `~/.codex/session-board-ui` | `~/Library/Application Support/Tatai` | `identity.py`、`Identity.swift`、全部插件钩子客户端 |
| 环境变量前缀 | `BOARD_*` / `SESSION_BOARD_*` | `TATAI_*`（如 `TATAI_DATA_DIR`、`TATAI_PORT`） | `identity.py`、`Identity.swift`、插件脚本 |
| 本机鉴权 Cookie | `session_board_auth` | `tatai_auth` | `tatai/identity.py` |
| Codex 插件名 | `session-board@personal` | `tatai@personal` | `tatai/identity.py`、插件安装器 |
| Claude 插件与市场 | `session-board-claude@session-board-local` | `tatai-claude@tatai-local` | `tatai/identity.py`、插件安装器 |
| Antigravity 插件与 Sidecar | `session-board-antigravity` / `app_bridge` | `tatai-antigravity` / `app_bridge` | `tatai/identity.py`、Sidecar 配置 |
| TRAE 套接字前缀 | `session-board-trae-` | `tatai-trae-` | `tatai/identity.py` |

## 3. 源码标识原子切换（`apply_identity_profile`）

- 对指定 `repo_root` 精确改写：
  1. `tatai/identity.py` 中全部已定义的常量赋值行（保留注释、文档字符串与排版，确保切回 `legacy` 时**逐字节完全一致**）；
  2. `macos/Sources/TataiKit/Identity.swift` 中 `AppIdentity.current` 的全部字段；
  3. 当仓库副本中存在 `plugins/` 下各宿主钩子客户端（`hook_client.py`、`relay_launcher.py`、`claude_hook_client.py`、`antigravity_hook_client.py`、`bridge_client.py`、`run-python.sh`、`.mcp.json`）时，同步切换默认数据目录路径与环境变量名。
- 每次切换完成后自动运行 `verify_identity_alignment()`，镜像 `macos/Tests/TataiKitTests/IdentityTests.swift` 的逐项断言，确保 Python 与 Swift 两侧标识零漂移。

## 4. 用户数据目录原子迁移（`migrate_user_data_to_tatai`）

执行顺序严格遵循「先校验、零破坏、留清单、保旧盘」原则：

1. **前置校验（零副作用）**：
   - 拒绝符号链接目录、相同目录或互相嵌套目录；
   - 复用 `service_control._assert_idle` 检查 `native-receipts/` 无发送中记录；若传入 `activity_checker` 且有活跃回合，直接拒绝迁移。
2. **SQLite WAL 干净收敛与一致性校验**：
   - 对 `board-state.sqlite3` 与 `session-hosts.sqlite3`（及根目录其他 `*.sqlite3`）先执行 `PRAGMA wal_checkpoint(TRUNCATE)`，确保 WAL 中所有已提交事务完全写回主数据库单文件；
   - 通过 `O_NOFOLLOW` 读取并以 `0600` 原子写入新目录（不拷贝陈旧 `-wal`/`-shm`），最后在新库执行 `PRAGMA integrity_check` 断言结果为 `ok`。
3. **高敏目录与文件权限守护**：
   - 新目录本身及 `relay/`、`remote/`、`uploads/`、`handoffs/`、`runtime/`、`install-reports/` 统一设置为 `0700`；
   - `relay/`（`agent-identity.pem`、`devices.json`）与 `remote/`（`identity.json`、`devices.json`）、`permissions.json`、`approvals.json`、`feishu-settings.json`、`feishu-secret.json`、`remote-settings.json`、`token`、`connector-token` 严格以 **`0600`** 原子写入；
   - 因为中继长期身份密钥与已配对设备注册表无损迁入，**切换完成后手机端无需重新扫码即可自动重连**。
4. **绝对路径前缀重写**：
   - 自动将新目录中 `runtime-location.json`、`runtime/interpreter` 和 `trae-installations.json` 内的 `<old_data_dir>` 前缀重写为 `<new_data_dir>`，保证钩子脚本与服务立即指向新路径。
5. **旧 LaunchAgent 与宿主插件切换（可注入钩子）**：
   - 仅处理属于看板的自启项（`com.codex.session-board-ui` 与旧个人隧道 `com.codex.session-board-tunnel`），先完整备份到 `<report_dir>/legacy-launchagents/`（`0600`），再通过 `launchctl bootout` 卸除；
   - 通过可注入 `plugin_switcher` 回调完成旧 `session-board*` 插件卸除与新 `tatai*` 插件注册。
6. **旧目录完整保留与只读标记**：
   - **绝不删除** `~/.codex/session-board-ui` 中的任何用户数据；
   - 仅写入权限 `0400` 的只读迁移完成标记 `.migrated-to-tatai.json`，并在 `<new_data_dir>/install-reports/<ts>-rename-migration/manifest.json` 落盘完整文件哈希清单、路径重写记录与回滚凭据。

## 5. 一键无损回滚（`rollback_user_data_to_legacy`）

若正式切换后发现异常，按 `manifest.json` 逆序一键回滚：

1. 调用 `stop_new_service_fn` 停止新塔台服务；
2. 调用 `plugin_restorer` 卸除 `tatai*` 插件并恢复原 `session-board*` 插件；
3. 从 `legacy-launchagents/` 逐字节恢复旧 LaunchAgent plist（`0600`），并对原已加载的任务调用 `launchctl bootstrap`；
4. 移除旧目录中的 `.migrated-to-tatai.json` 只读标记；
5. 对旧目录中的 SQLite 数据库执行 `PRAGMA integrity_check` 复核完好，并输出 `rollback-report.json`。

## 6. 正式切换窗口操作步骤（待主人确认后执行）

```sh
# 1. 先在临时目录做一次完整预演（不触碰生产数据）
python3 scripts/rename_switch.py inspect-identity
python3 scripts/rename_switch.py migrate-data \
  --old-data-dir ~/.codex/session-board-ui \
  --new-data-dir ~/Library/Application\ Support/Tatai \
  --dry-run

# 2. 在正式切换分支上执行源码标识切换，并跑满 Python + Swift 测试
python3 scripts/rename_switch.py switch-identity --repo . --profile tatai --allow-current-repo
make test && make macos-test

# 3. 确认当前无活跃回合后执行数据目录迁移（保留旧目录）
python3 scripts/rename_switch.py migrate-data \
  --old-data-dir ~/.codex/session-board-ui \
  --new-data-dir ~/Library/Application\ Support/Tatai \
  --home ~ \
  --remove-legacy-launchagents

# 4. 如需随时回退：
python3 scripts/rename_switch.py rollback-data \
  --new-data-dir ~/Library/Application\ Support/Tatai \
  --home ~
```
