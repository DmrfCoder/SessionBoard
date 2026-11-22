# 塔台（Tatai）状态存储合并设计（M1-5）

> 状态：已实施　｜　范围：将分散在 `<DATA_DIR>` 中的 14 类运行时 JSON 状态文件统一迁入 `<DATA_DIR>/board-state.sqlite3`，配套 Schema 版本管理、幂等自动迁移、原始备份、一键无损回滚与临时附件容量清理。
>
> 代码位置：`tatai/storage/`、`scripts/storage_admin.py`；依据：`docs/product-release-plan.md` 第 5.6 节、`docs/execution/decisions.md` D1–D3、D10。

## 1. 设计目标与原则

1. **统一收口、不复制会话正文**：仅合并看板自持的运行时状态与展示元数据；各家宿主的原始会话记录（Codex rollout、Claude JSONL、Antigravity transcript）依然只读原文件，绝不复制到状态库中。
2. **纯标准库与 Python 3.9 兼容**：只使用标准库 `sqlite3` 与 POSIX 文件原语，不引入任何第三方依赖。
3. **原子性、并发安全与安全护栏**：
   - 数据库连接统一配置 `PRAGMA journal_mode=WAL`、`PRAGMA busy_timeout=5000`、`PRAGMA synchronous=NORMAL`、`PRAGMA foreign_keys=ON`。
   - 数据目录权限 `0700`，数据库文件及 `-wal` / `-shm` 权限 `0600`。
   - **拒绝符号链接**：对 `<DATA_DIR>`、数据库主文件与 sidecar、回滚目标文件以及待迁移旧 JSON 文件全部使用 `lstat` / `O_NOFOLLOW` 校验；数据库或其所在目录为符号链接时直接抛出 `UnsafeStoragePathError`，待迁移旧 JSON 为符号链接时拒绝读取和删除并记为 `unsafe_skipped`。
4. **严格版本保护**：同时维护 `schema_migrations` 表与 `PRAGMA user_version`（当前 `SCHEMA_VERSION = 1`）。一旦检测到目标库版本高于当前代码支持版本，在执行任何 WAL/DDL/DML 变更之前立即抛出 `UnsupportedSchemaVersionError`，绝不静默覆写或损坏新版数据。
5. **随时可无损回滚**：自动迁移前先把原始字节备份到 `<DATA_DIR>/json-backups/<timestamp>/`；日常读写后可通过 `scripts/storage_admin.py rollback` 将数据库中的**最新状态**原子导出回各旧 JSON 文件（`0600`），并将数据库留档为 `board-state.sqlite3.rolled-back.<ts>`，确保随时可退回旧版代码。

---

## 2. 数据库结构清单（`<DATA_DIR>/board-state.sqlite3`）

当前 schema 版本：`SCHEMA_VERSION = 1`（迁移名：`initial_board_state_consolidation`）。

### 2.1 元数据与迁移表

| 表名 | 主键 / 索引 | 字段说明 | 用途 |
|---|---|---|---|
| `schema_migrations` | `PK(version)` | `version INTEGER`, `name TEXT`, `applied_at REAL` | 记录已应用的 schema 版本（并与 `PRAGMA user_version` 同步校验） |
| `migrated_files` | `PK(filename)` | `filename TEXT`, `status TEXT`, `source_sha256 TEXT`, `source_mtime_ns INTEGER`, `backup_path TEXT`, `row_count INTEGER`, `error TEXT`, `migrated_at REAL` | 追踪各旧 JSON 文件的迁移状态（`migrated` / `corrupt_skipped` / `unsafe_skipped`）、原文 SHA-256 与备份路径，保证幂等与崩溃恢复 |

### 2.2 运行时业务表（11 张表覆盖 14 类旧 JSON）

| 表名 | 对应旧 JSON 文件 | 主键与索引 | 核心字段与说明 |
|---|---|---|---|
| `observed_sessions` | `observed-sessions.json` | `PK(session_id)`；索引 `(updated_at DESC)`、`(provider, status)` | `provider`, `native_session_id`, `title`, `cwd`, `project_name`, `status`, `status_pending`, `origin`, `endpoint`, `sub_origin`, `model`, `effort`, `turn_id`, `last_event`, `desktop_local_id`, `launch_id`, `created_by_board`, `app_unread`, `needs_input`, `idle_receive_capable`, `created_at`, `updated_at`, `last_activity_at`, `prompt_at`, `last_turn_tokens`, `last_turn_duration_ms`, `total_tokens`, `metadata_json`。写入前强制经 `sanitize_observed_metadata()` 清洗，**严禁落盘会话正文、提示词、工作流等私有字段**。 |
| `created_threads` | `created-threads.json` | `PK(session_id)` | `provider`, `title`, `cwd`, `updated_at`, `payload_json`（由看板创建的会话初始元数据） |
| `read_markers` | `read-markers.json` | `PK(session_id)` | `seen_at REAL`, `updated_at REAL`（单调递增：`MAX(old, new)`） |
| `archived_sessions` | `archived-sessions.json` | `PK(session_id)` | `archived_at REAL`, `updated_at REAL`（取消归档即删除该行） |
| `followup_requests` | `followup-requests.json` | `PK(request_key)`；索引 `(accepted_at DESC)` | `request_key`（`<session_id>:<request_id>`）, `session_id`, `request_id`, `accepted_at REAL`；超过 2000 条时在同一事务内自动裁剪保留最新 1000 条 |
| `runtime_kv` | `observation-boundary.json`（键 `observation_boundary`）、`antigravity-transport.json`（键 `antigravity_transport`） | `PK(key)` | `value_json TEXT`, `updated_at REAL`（轻量键值运行时状态） |
| `session_prefs` | `claude-prefs.json`（`provider='claude'`）、`antigravity-prefs.json`（`provider='antigravity'`） | `PK(provider, session_id)` | `standby_minutes`, `away`, `remote_allow`, `extra_json`（保留如 `standby_auto_by_away` 等扩展字段）, `updated_at` |
| `usage_snapshots` | `claude-plan-usage.json`（`provider='claude'`）、`antigravity-plan-usage.json`（`provider='antigravity'`） | `PK(provider)` | `sampled_at REAL`, `plan_tier TEXT`, `payload_json TEXT`, `updated_at REAL`；写入时按 `sampled_at` 单调更新，拒绝旧样本覆盖新样本 |
| `confirmation_settings` | `confirmation-settings.json` | `PK(session_id)` | `enabled INTEGER`, `updated_at REAL`（需求确认门禁开关） |
| `confirmation_pending` | `confirmation-pending.json` | `PK(session_id)` | `source`, `phase`, `prompt`, `turn_id`, `summary`, `payload_json`, `updated_at`（与 `confirmation_settings` 共享单事务 `BEGIN IMMEDIATE` 更新） |
| `feishu_state` | `feishu-state.json` | `PK(state_key)` | `value_json TEXT`, `updated_at REAL`（按顶层键存储 `version`, `started_at`, `last_final_keys`, `active_sessions`, `cards`, `awaiting_sent` 等） |

---

## 3. 独立文件保留清单（不迁入 `board-state.sqlite3`）

以下文件因启动顺序、POSIX Shell 钩子直读、安全隔离域、已有独立数据库或用户手工编辑等原因，**明确保留为独立文件**，迁移过程绝不修改或移动它们：

| 类别 | 文件 / 目录 | 保留原因 |
|---|---|---|
| 启动与生命周期 | `runtime-location.json`、`runtime/interpreter`、`service-disabled.json`、`service-owner.json` | 由 POSIX `/bin/sh` 钩子脚本（如 `scripts/run-python.sh`）、launchd 和菜单栏外壳在加载 Python 包之前直接读取，无法依赖 SQLite 或 `tatai` 包。 |
| 本机鉴权与令牌 | `token`、`connector-token`、`auth-settings.json` | 钩子脚本（`hook.py`、`trae_hook.py`）、中继连接器和本机鉴权模块需轻量直接读取 0600 纯文本令牌与独立鉴权配置（D8）。 |
| 旧远程隧道辅助文件 | `remote-personal-url`、`remote-access-token`、`remote-access.sha256` | 旧版隧道脚本与 `feishu_bridge.py` 直读的独立凭据/URL 文件，后续随 M3 中继和 M4-7 统一退场。 |
| 中继安全域 | `relay/`（`identity.key`、`devices.json` 等） | 由 `tatai/remote/storage.py` 管理的独立高敏密钥与设备注册表安全域（严格 0700/0600 校验与独立错误域，D6）。 |
| 宿主映射与队列库 | `session-hosts.sqlite3` | 既有 SQLite 数据库，承载 `session_hosts`、`trae_*`、`claude_requests`、`antigravity_requests`、`cli_continuations`、`followup_outbox` 等表；继续兼容共存，并由 `storage_admin.py status` 纳入统一健康检查。 |
| 用户手改配置 | `feishu-config.json` | 当前仍由用户手工编辑维护（直到 M4-4 设置页接管配置管理）。 |
| 宿主集成标记与探测缓存 | `claude-integration.json`、`antigravity-integration.json`、`trae-installations.json`、`trae-native-workspaces.json`、`claude-statusline.json`、`antigravity-statusline.json`、`*-models-cache.json`、`native-receipts/*.json` | 由安装器、独立状态栏安装命令、宿主适配器或伴生进程维护的集成清单与临时缓存。 |
| 外部状态栏实时缓存 | `claude-plan-usage.json`、`antigravity-plan-usage.json`（运行期增量） | 详见第 4.2 节：独立复制到 `<DATA_DIR>` 的状态栏脚本由宿主 CLI 高频触发且不带 `tatai` 包路径，允许其继续写入 JSON 缓存，由看板读取端实时摄取同步进 `usage_snapshots`。 |
| 临时文件、附件与日志 | `uploads/`、`uploads/.drafts/`、`handoffs/`、`inline-images/`、`host-icons/`、`*install-reports/`、`json-backups/`、`*.log` | 大体积二进制附件、Markdown 交接包与诊断日志不适合放进状态 SQLite，改由 `prune_ephemeral_files()` 按保留期与容量上限治理。 |

---

## 4. 自动迁移、外部状态栏协同与一键回滚

### 4.1 单事务幂等自动迁移与崩溃安全

入口：`tatai.storage.migrate_legacy_files(data_dir)` 与自动守护 `tatai.storage.ensure_migrated(data_dir)`。

1. **首次开启即自动迁移**：当 `<DATA_DIR>` 中尚未建立 `board-state.sqlite3` 或存在尚未迁移的旧 JSON 文件时，首次访问存储层（如 `Board.__init__`、各仓储写操作或 `scripts/storage_admin.py migrate`）会在进程内目录锁与 SQLite 单个 `BEGIN IMMEDIATE` 事务内扫描并导入全部存在的目标旧 JSON 文件。
2. **先备份、再提交、后清理**（崩溃安全顺序）：
   - 读取原始文件字节（`O_NOFOLLOW`），计算 `sha256` 与 `mtime_ns`。
   - 原子写入原始字节副本到 `<DATA_DIR>/json-backups/<UTC时间戳>/<filename>`（权限 `0600`，`fsync`）。
   - 在同一 SQLite 事务中写入对应业务表并在 `migrated_files` 记录 `status='migrated'`、`source_sha256` 与 `backup_path`。
   - `COMMIT` 成功后再确认备份文件存在，随后移除 `<DATA_DIR>` 中的散落原文件，使数据目录保持整洁。
   - **崩溃恢复**：若进程在 `COMMIT` 之后、移除原文件之前崩溃，下次启动检测到原文件 `sha256` 已存在于 `migrated_files` 中，直接跳过重复导入（不会覆盖新写入的 SQLite 数据）并补完原文件清理。
3. **损坏 JSON 容错**：遇到截断、非法 UTF-8、错误顶层结构或错误版本号的旧 JSON 文件时，不阻断其他合法文件的迁移与服务启动——原样保留损坏字节到 `json-backups/<ts>/`，在 `migrated_files` 记录 `status='corrupt_skipped'` 及错误摘要，并移走原损坏文件避免每次启动反复失败。
4. **只读空目录零副作用**：对不存在或完全空白的 `<DATA_DIR>`（既无 `board-state.sqlite3` 也无待迁移旧 JSON），只读操作（如 `get_antigravity_transport_mode`、`read_enabled`、`observed_sessions.read`、`storage_admin.py status`、`import_observed_sessions` 演练模式）不会创建目录或空数据库。

### 4.2 外部状态栏脚本零破坏协同

`claude_statusline.py` 与 `antigravity_statusline.py` 在安装后会被独立复制到 `<DATA_DIR>/claude-statusline.py` 与 `<DATA_DIR>/antigravity-statusline.py`，由宿主 CLI 以纯标准库独立进程高频调用，不携带仓库 `tatai` 包路径：

- **首次迁移 / 显式 `migrate`**：若 `<DATA_DIR>` 已存在历史 `claude-plan-usage.json` / `antigravity-plan-usage.json`，会被备份、导入 `usage_snapshots` 并归档原文件；看板 HTTP 接口 `/api/claude-usage-limits` 与 `/api/antigravity-usage-limits` 可直接从 `usage_snapshots` 读取历史配额。
- **运行期增量摄取**：后续外部状态栏脚本重新写出更新的 `*-plan-usage.json` 时：
  - `ensure_migrated()` 在 `board-state.sqlite3` 已存在后**忽略**外部状态栏缓存文件，不会反复创建无意义的 `json-backups/` 目录，也不会删除状态栏脚本依赖的节流缓存文件；
  - HTTP 路由通过 `storage.sync_usage_from_json()` 比较外部 JSON 与 SQLite 中的 `sampledAt`，仅当外部 JSON 更新时将其同步写入 `usage_snapshots`，并把最新结果合并返回给前端。
- **回滚**：`rollback` 会从 `usage_snapshots` 导出最新的 `claude-plan-usage.json` 与 `antigravity-plan-usage.json`。

### 4.3 一键无损回滚与管理 CLI（`scripts/storage_admin.py`）

`scripts/storage_admin.py` 支持 `--data-dir <dir>`（默认跟随 `BOARD_DATA_DIR` / `tatai.paths.DATA_DIR`）与四个子命令：

```sh
# 1. 只读健康检查：输出 schema 版本、各表行数、备份目录列表、数据库大小及 session-hosts.sqlite3 状态
python3 scripts/storage_admin.py --data-dir <dir> status

# 2. 显式幂等迁移（支持 --keep-originals 仅备份导入而不移走原文件）
python3 scripts/storage_admin.py --data-dir <dir> migrate

# 3. 一键回滚：将最新 SQLite 状态以 0600 原子写导出回各旧 JSON，执行 WAL checkpoint 后
#    把 board-state.sqlite3 改名留档为 board-state.sqlite3.rolled-back.<UTC时间戳>
python3 scripts/storage_admin.py --data-dir <dir> rollback

# 4. 清理过期/超配额的临时附件与交接包（支持 --dry-run 预览）
python3 scripts/storage_admin.py --data-dir <dir> prune --max-age-days 30 --max-total-bytes 536870912 --dry-run
```

---

## 5. 临时文件与容量清理（`prune_ephemeral_files`）

实现位置：`tatai/storage/cleanup.py:prune_ephemeral_files(data_dir, max_age_days=30, max_total_bytes=512*1024*1024, ...)`。

- **清理范围**：`uploads/<session_id>/*`、`uploads/.drafts/*`（默认 24 小时过期）、`handoffs/<session_id>.md`、`inline-images/*`，以及 `*install-reports/` 中超出最新 5 份且已过期的历史安装报告目录。
- **活跃会话保守保护**：自动从 `board-state.sqlite3` 读取保护集合——凡在 `observed_sessions` 中处于 `status='running'`，或 `last_activity_at` / `updated_at` 仍在 `max_age_days` 之内，或仍在 `confirmation_pending` 中的会话，其 `uploads/<sid>/` 与 `handoffs/<sid>.md` **绝不会被删除**（即使触发总容量上限清理）。
- **两阶段策略**：先按 `max_age_days` 删除已过期的非受保护文件；若剩余总字节仍超过 `max_total_bytes`，再对非受保护文件按 `mtime` 从旧到新逐个淘汰，直到总字节回落到预算以内；最后清理空子目录。全程跳过符号链接，并支持 `dry_run=True` 供设置页预览。

---

## 6. 动态路径解析与测试补丁兼容说明

遵循 `decisions.md` D3 / D10，**严禁在导入期把默认数据目录固化进全局路径变量**：

1. **动态目录解析**：`tatai.storage.resolve_data_dir(data_dir=None)` 每次调用时实时读取 `tatai.paths.DATA_DIR`。
2. **单文件补丁兼容（`resolve_patched_data_dir`）**：大量存量测试会使用多种组合打补丁，例如：
   - 仅 patch `paths.DATA_DIR`（如 `test_antigravity_app_sidecar.py`）
   - 仅 patch 单个文件路径常量而不 patch `paths.DATA_DIR`（如 `test_board_cache_archive.py` 仅 patch `paths.ARCHIVED_FILE`，`test_feishu_claude.py` / `test_standalone_board.py` 仅 patch `feishu_bridge.STATE_PATH`）
   - 将文件常量 patch 为非标准文件名（如 `archived.json`、`read.json`、`created.json`、`settings.json`、`pending.json`、`state.json`）

   各调用模块在导入时记录初始默认路径对象；运行时比较 `current_path != initial_path`：若被单文件 patch，则把数据库隔离到 `current_path.parent / 'board-state.sqlite3'` 并把该非标准文件名加入 `extra_sources` 参与透明迁移；否则动态跟随 `paths.DATA_DIR`（或 `DATA_DIR`）。
3. **自定义文件路径向后兼容**：直接以非标准文件名调用 `observed_sessions.read(custom_path)` / `observed_sessions.upsert(custom_path, ...)` 或 `Preferences(custom_path)` 时（例如 `custom-observed.json`），保持原有独立 JSON 文件行为，不强行建库。
4. **存量测试介质检查更新**：按方案 A 彻底停止向 `<DATA_DIR>` 双写散落 JSON 后，仅对 3 个直接检查旧 JSON 文件磁盘介质的存量测试（`tests/test_board_http.py`、`tests/test_board_cache_archive.py`、`tests/test_observed_sessions.py`）将其存储介质检查等价切换到 `board-state.sqlite3`，保留全部原有持久化、隐私字段零泄漏与幂等不无谓重写的语义断言强度。
