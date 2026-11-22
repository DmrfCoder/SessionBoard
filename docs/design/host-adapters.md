# 宿主适配层、会话来源与路由修复设计（M1-4）

> 依据：`docs/product-release-plan.md` 第 3 节、5.2 节；`docs/execution/decisions.md` D3、D7、D12、D13；`docs/status/host-matrix.md` G1、G2、G3 与第 6 节；`docs/design/backend-split-plan.md` 第 3.1、3.2 节（C1）
>
> 代码：`tatai/hosts/origins.py`、`tatai/hosts/adapter.py`、`tatai/hosts/registry.py`、`tatai/hosts/{codex,claude,antigravity,trae}/adapter.py`、`tatai/hosts/antigravity/watch.py`、`tatai/core/watchers.py`
>
> 测试：`tests/test_session_origins.py`、`tests/test_host_adapters.py`

## 1. 模块布局与分层边界

遵循 `docs/design/backend-split-plan.md` 第 3.1 节的分层规则（以及 `tatai/hosts/__init__.py` 约束），全部实现只依赖 Python 3.9 标准库：

```
tatai/hosts/
  origins.py              会话来源（origin / endpoint / sub_origin）与有效通道推导（纯逻辑，仅依赖标准库与 approvals.model.ENDPOINTS）
  adapter.py              HostAdapter 统一基类、SemVer / VersionRange、无登录 shell 路径探测、安装报告读取与模型缓存工具
  registry.py             HostRegistry：聚合四家适配器，提供按宿主/按端查询与 /api/hosts 只读快照（各单宿主子包绝不反向导入）
  codex/adapter.py        CodexAdapter（codex_app、codex_cli）
  claude/adapter.py       ClaudeAdapter（claude_app、claude_cli）
  antigravity/
    adapter.py            AntigravityAdapter（antigravity_app、antigravity_cli）
    watch.py              从 watchers.py 拆出的纯宿主同步逻辑（解开循环 C1）
  trae/
    __init__.py
    adapter.py            TraeAdapter（trae）
```

**循环 `C1` 解法**：
- 拆分前，`tatai/core/watchers.py:sync_antigravity_sessions` 同时做了 Antigravity 会话发现/状态同步和起线程调用 `tatai.core.dispatch.dispatch_ready_cli_followups`，导致宿主同步逻辑无法迁入 `tatai/hosts/antigravity/`。
- 拆分后，`tatai/hosts/antigravity/watch.py:sync_antigravity_sessions(board, gemini_home=None)` 只负责纯宿主状态同步与 `origin`/`endpoint` 归类，返回 `(changed, dispatch_queued)`（`dispatch_queued` 为状态刚从 `running` 转为 `completed` 且存在排队追问的会话 ID 列表），且直接使用 `confirmation_gate.finish_board_restatement` 而不导入 `tatai.core.dispatch`。
- `tatai/core/watchers.py:sync_antigravity_sessions` 退化为薄协调层：调用宿主 `watch` 并在 `dispatch_queued` 非空时启动 `dispatch_ready_cli_followups` 线程。
- `tests/test_host_adapters.py:HostLayeringImportTests` 用 AST 静态检查 `tatai/hosts/` 下全部 `.py` 文件，确保零违规导入跨宿主 core、web、`server` 或其他宿主子包。

## 2. 会话来源与七端归属（D12）

### 2.1 词表

- `ENDPOINTS`：直接复用 `tatai.core.approvals.model.ENDPOINTS`（单一事实源）：
  `('claude_app', 'claude_cli', 'codex_app', 'codex_cli', 'antigravity_app', 'antigravity_cli', 'trae')`
- `ORIGINS`：`('app', 'cli', 'sdk', 'board')`
- `SUB_ORIGINS`：`('ide',)`（可选细分标记，目前仅用于标识 `~/.gemini/antigravity-ide/` 下的 Antigravity IDE 会话）

### 2.2 四家宿主的推导规则

| 宿主 | 判定优先级与条件 | `origin` | `endpoint` | `sub_origin` | 说明 |
|---|---|---|---|---|---|
| **Codex** | `created_by_board` 为真，或 `originator` 为看板客户端名（`codex-session-board` / `session-board` / `tatai`） | `board` | `codex_cli` | `None` | 看板新建会话由 `codex app-server` 发起，按 `host-matrix.md` 2.1 统一归 `codex_cli`，权限按七端之一取值 |
| | `session_meta.originator == 'Codex Desktop'`，或无 `originator` 且 `source == 'vscode'` | `app` | `codex_app` | `None` | ChatGPT / Codex 桌面端会话 |
| | `session_meta.originator == 'codex_exec'`，或无 `originator` 且 `source == 'exec'` | `sdk` | `codex_cli` | `None` | 非交互自动化 / SDK 跑出的 `codex exec` |
| | 其他非空 `originator`（如 `codex_cli_rs`）或 `source == 'cli'` | `cli` | `codex_cli` | `None` | 终端交互 CLI 会话 |
| | 无 rollout 元数据且非看板新建（例如纯钩子或旧记录） | 保留已有合法值；缺省回退 `app` | `codex_app` | `None` | `watch_rollouts` 或读转录读到 `session_meta` 后自动覆盖修正 |
| **Claude** | 存在 `desktop_local_id` | `app` | `claude_app` | `None` | 最高优先级；`apply_claude_metadata` 刷新到 `desktop_local_id` 时立即升级 |
| | 首轮非 sidechain 的 `entrypoint == 'claude-desktop'` | `app` | `claude_app` | `None` | 优先取钩子或转录文件首轮 `entrypoint`，后续终端续写不覆盖首轮归属 |
| | `created_by_board` 为真且无 `desktop_local_id` | `board` | `claude_cli` | `None` | 看板通过 `claude -p` 新建，虽然转录 `entrypoint` 为 `sdk-cli`，仍归 `board` |
| | 非看板新建且 `entrypoint == 'sdk-cli'` | `sdk` | `claude_cli` | `None` | 外部 Agent SDK / 脚本调用的 `claude -p` |
| | 其他（如 `entrypoint == 'cli'` 或缺省） | `cli` | `claude_cli` | `None` | 终端 Claude Code 会话 |
| **Antigravity** | 转录路径或摘要目录位于 `antigravity-cli` 下 | 看板新建为 `board`，否则 `cli` | `antigravity_cli` | `None` | `agy` 命令行会话 |
| | 经桌面 Sidecar 新建（`_bind_antigravity_app_launch`，`launch_transport == 'app_sidecar'`） | `board` | `antigravity_app` | `None` | 归属桌面端，绝不被当成 CLI 根会话（G3） |
| | 经 CLI 通道新建（`handle_create_antigravity_session` 的 `agy` 分支，`launch_transport == 'cli'`） | `board` | `antigravity_cli` | `None` | 可原地 `--conversation` 续写 |
| | 转录路径或摘要目录位于 `antigravity-ide` 下 | 看板新建为 `board`，否则 `app` | `antigravity_app` | `ide` | 保留 `sub_origin='ide'` 供 G1 路由识别 |
| | 转录路径或摘要目录位于 `antigravity` 下 | 看板新建为 `board`，否则 `app` | `antigravity_app` | `None` | Antigravity 2.0 桌面端原生会话 |
| | 旧持久化记录含 `created_by_board=True` 但无路径线索 | `board` | `antigravity_app` | `None` | 保守归 `antigravity_app`，避免切 CLI 时触发 G3 报错 |
| **TRAE** | 固定 | `app` | `trae` | `None` | TRAE 仅有 IDE 原对话 |

### 2.3 持久化与 `/api/sessions`

- `scripts/observed_sessions.py:metadata()` 在白名单校验阶段计算并写入 `origin`、`endpoint` 及可选的 `sub_origin`（仅当其合法且非空时落盘）；对非法或跨宿主冲突的旧/外部字段自动按宿主规则回填清洗，保持纯内存计算、不扫磁盘。
- `GET /api/sessions` 对每个会话稳定返回：
  - `origin`：`app` / `cli` / `sdk` / `board`
  - `endpoint`：七端枚举之一
  - `sub_origin`：存在时返回（如 `'ide'`）
  - `effective_transport`：当前实际执行的看板追问通道（Antigravity 为 `'app'` 或 `'cli'`，Codex 为 `'app_server'`，Claude 为 `'cli'`，TRAE 为 `'native_bridge'`）。

## 3. G1 与 G3 修复说明

### 3.1 G1：Antigravity 按会话来源路由

通过 `tatai/hosts/origins.py:antigravity_transport_for_origin` 与 `tatai/hosts/antigravity/state.py:effective_antigravity_transport` 统一计算单条会话的有效通道：

1. **`endpoint == 'antigravity_cli'`**：无论全局开关 `antigravity-transport.json` 是默认的 `app` 还是 `cli`，有效通道一律为 `'cli'`：
   - `FollowupHandlers._handle_cli_host_followup` 绝不把追问排进 `AntigravitySidecarQueue`；
   - 不在后端清空用户选择的 `model` 与 `effort`，照常校验并透传给 `agy`；
   - 空闲追问、运行中排队接力与需求确认两阶段（`handle_confirmation_resolve`）全部走 `launch_antigravity_followup` 的 `mode='resume'`（`agy --conversation <native_session_id>`），不产生多余子会话；
   - `tatai/core/dispatch.py:dispatch_ready_cli_followups` 另做兜底校验：即便排队期间才识别出 `antigravity_cli`，也会自动转为 CLI 派发（取 `raw_prompt` 去掉 Sidecar 信封）。
2. **`sub_origin == 'ide'`（`antigravity-ide` 目录）**：Desktop 2.0 的 Sidecar `agentapi` 不拥有 IDE 会话，因此默认 `app` 模式下也路由到 `'cli'`，允许选择 `model`/`effort`；由于其 `endpoint == 'antigravity_app'`（非 `antigravity_cli`），在 `turns.py` 中走 `mode='handoff'` 分叉续写并合并，不误调 `agy --conversation <ide_id>`。
3. **常规 Antigravity 2.0 App 会话**（`endpoint == 'antigravity_app'` 且无 `sub_origin='ide'`）：继续完全遵循全局通道开关（默认 `'app'` 走 Sidecar，切 `'cli'` 走 `handoff`）。

### 3.2 G3：不再把 `created_by_board` 当成 CLI 根会话

- 修复前：`tatai/hosts/antigravity/turns.py` 用 `task.get('created_by_board') or 'antigravity-cli' in root_path.parts` 判断 `is_cli_root`，导致 App 通道新建的会话（带 `created_by_board=True`）切到 CLI 通道追问时错误地调用 `agy --conversation <桌面会话 ID>`。
- 修复后：`is_cli_root = (resolve_session_origin(task, transcript_path=root_path)['endpoint'] == 'antigravity_cli')`：
  - App Sidecar 新建会话：`origin='board', endpoint='antigravity_app'` → `is_cli_root = False` → 切到 CLI 通道时正确走 `mode='handoff'` 并通过 `cli_continuations.bind_child` 无缝合并；
  - CLI 通道新建会话：`origin='board', endpoint='antigravity_cli'` → `is_cli_root = True` → 原地 `mode='resume'` 续写。

## 4. 宿主适配层统一接口

### 4.1 抽象基类（`tatai/hosts/adapter.py`）

`HostAdapter` 定义四家宿主的统一契约（与 `product-release-plan.md` 5.2 对齐）：

- `detect(*, refresh=False, runner=None, home=None, path=None, applications_dirs=None, system_bin_dirs=None, data_dir=None) -> dict`：探测 CLI 与桌面 `.app` 安装状态、版本与验证区间，带线程安全 TTL 缓存（默认 60s）与显式刷新；支持完整依赖注入，单元测试零真实命令调用。
- `resolve_cli(*, refresh=False, ...) -> Optional[str]`：仅探测并返回 CLI 绝对路径，供运行器与菜单栏服务使用（不启动 `--version` 子进程）。
- `hook_status(*, data_dir=None, home=None, board=None) -> dict`：只读检查插件注册、钩子文件、Sidecar/中继连接与最近安装报告。
- `capabilities(*, board=None, data_dir=None) -> dict[str, dict]`：按端返回能力声明（含 D7 权限档位、功能支持布尔值与模型/深度列表）。
- `classify_origin(task, **hints) -> dict`：委托 `origins.py` 计算本宿主会话来源。
- `terminal_resume_command(task, active_id=None) -> Optional[str]`：生成 shell 安全的终端恢复命令（`tatai/core/dispatch.py:terminal_resume_command` 已统一委托给适配器）。
- `list_sessions(board)` / `read_messages(board, session_id)`：只读列举本宿主根会话与读取本宿主转录。
- `install_hooks` / `uninstall_hooks` / `start_turn` / `interrupt`：预留统一签名，由 M2-2（权限驱动回合）与 M4-1（设置页安装管理）接入实现。

### 4.2 绝对路径探测优先级（D13，不执行登录 shell）

按以下顺序查找第一个可执行常规文件（自动跳过目录与无 `+x` 权限的文件，按规范目录去重）：

1. 显式环境变量覆盖（如 Codex 的 `CODEX_ELECTRON_RESOURCES_PATH/codex-cli/bin/codex`）
2. 进程继承的 `PATH`
3. 固定系统目录：`/opt/homebrew/bin`、`/usr/local/bin`
4. 固定用户目录：
   - `~/.local/bin`
   - `~/.volta/bin`
   - `~/.asdf/shims`
   - `~/.nvm/versions/node/*/bin`（按 SemVer 语义化版本**降序**排列，确保 `v22.14.0` 优先于 `v22.5.1`）
5. macOS `.app` 包内置二进制（依次检查 `/Applications` 与 `~/Applications`）：
   - Codex：`ChatGPT.app/Contents/Resources/codex-cli/bin/codex`、`Codex.app/Contents/Resources/codex-cli/bin/codex`
   - Claude：`Claude.app/Contents/Resources/claude` 以及 `~/Library/Application Support/Claude/claude-code/<最新 SemVer>/claude`
   - Antigravity：`Antigravity.app/Contents/Resources/app/bin/agy`、`.../Resources/bin/agy`、`.../MacOS/agy`
   - TRAE：`Trae.app/Contents/Resources/app/bin/trae`、`Trae CN.app/Contents/Resources/app/bin/trae-cn`

桌面 `.app` 版本直接用标准库 `plistlib.load` 只读解析 `Contents/Info.plist`（同时支持 XML 与二进制 plist），取 `CFBundleShortVersionString`（回退 `CFBundleVersion`），不调用 `defaults` 等外部命令。

### 4.3 已验证版本范围与状态判定

依据 `docs/status/host-matrix.md` 第 6 节的已验证版本基线：

| 端 | 组件 | 已验证版本 | 已验证范围 | 说明 |
|---|---|---|---|---|
| `codex_cli` | `codex` CLI / App Server | `0.167.0-alpha.3.2` | `>= 0.160.0, < 1.0.0` | SemVer 比较支持预发布段；`< 1.0.0` 排除 `1.0.0-alpha.*` |
| `codex_app` | ChatGPT / Codex 桌面端 | `26.1103.60933` | `>= 26.0.0, < 27.0.0` | 读取 `Info.plist` |
| `claude_cli` | Claude Code CLI | `2.1.330`（桌面内置 `2.1.325`/`2.1.328`） | `>= 2.1.325, < 3.0.0` | |
| `claude_app` | Claude 桌面端 | `6.28899.2` | `>= 6.0.0, < 7.0.0` | 读取 `Info.plist` |
| `antigravity_cli` | `agy` CLI | `1.5.14` | `>= 1.5.0, < 2.0.0` | |
| `antigravity_app` | Antigravity 桌面端 (2.0) | `2.34.0` | `>= 2.34.0, < 3.0.0` | 读取 `Info.plist` |
| `trae` | TRAE / TRAE CN | 未验证（本机未安装） | 无（`None`） | 未安装为 `not_installed`，已安装提示 `unverified` |

状态枚举（`supported_status`）：
- `not_installed`：未检测到对应组件。
- `supported`：已安装且版本在已验证范围内。
- `unverified`：已安装但版本超出范围、无法解析或尚无已验证基线，附中文提示「当前版本 X 未经验证，可能不稳定（已验证范围：…）」或「当前版本未知，未经验证，可能不稳定」。命令执行失败/超时时优雅降级为 `unverified` 并记录 `error`，绝不导致接口 500。

### 4.4 七端能力矩阵（`capabilities()`）

权限档位严格遵循 `decisions.md` D7（默认值绝不预选 `turbo`）：

| 端 | `permission_tiers` | 默认档位 | 审批 | 追问 | 新建 | 停止 | 切模型 | 切深度 | 提问卡 | 原会话直连 | 模型来源策略 |
|---|---|---|---|---|---|---|---|---|---|---|---|
| `codex_app` | `ask`, `auto_edit`, `turbo` | `ask` | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | — | `board.models` → `codex-models-cache.json` → 内置表 |
| `codex_cli` | `ask`, `auto_edit`, `turbo` | `ask` | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | — | 同上 |
| `claude_app` | `ask`, `auto_edit`, `turbo` | `ask` | ✓ | ✓ | — | ✓ | ✓ | ✓ | ✓ | — | `board.claude_models` → `claude-models-cache.json` → 内置表 |
| `claude_cli` | `ask`, `auto_edit`, `turbo` | `ask` | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | — | 同上 |
| `antigravity_app` | `host` | `host` | — | ✓ | ✓ | ✓ | — | — | ✓ | ✓ | 沿用桌面端设置（`none`） |
| `antigravity_cli` | `ask`, `auto_edit`, `turbo` | `ask` | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | — | `board.antigravity_models` → `antigravity-models-cache.json` → 内置表 |
| `trae` | `host` | `host` | — | ✓ | — | — | — | — | — | ✓ | 沿用原对话设置（`none`） |

## 5. 只读接口 `GET /api/hosts`

- 路径：`GET /api/hosts`
- 查询参数：
  - `refresh=1`：跳过探测缓存，重新执行 CLI/App 探测；
  - `probe=0` / `probe=1`：显式跳过或开启外部 CLI/App 探测；`probe=0` 直接返回已缓存的探测结果（或 `probed=False` 占位）+ 实时 `hooks` 与 `capabilities`。
- 测试环境优雅降级：未注入自定义 `board.host_registry` 且未显式传 `?probe=1` 时，若处于隔离测试守卫环境（`TATAI_TEST_GUARD_LOG`）或设置了 `TATAI_HOST_PROBE=0`，`GET /api/hosts` 自动降级为不拉起真实宿主命令（返回 `probed=False` 探测占位与完整 `hooks`/`capabilities`），避免测试触发守卫告警；常规单测可在 `board.host_registry` 挂载带自定义 `runner`/`home`/`path`/`applications_dirs`/`system_bin_dirs` 的 `HostRegistry` 实例，或对 `tatai.hosts.registry.get_registry` 打补丁。
- 返回结构（HTTP 200）：
  ```json
  {
    "schema": 1,
    "hosts": {
      "codex": { "host": "codex", "display_name": "Codex", "endpoints": ["codex_app", "codex_cli"], "detection": {}, "hooks": {}, "capabilities": {} },
      "claude": {},
      "antigravity": {},
      "trae": {}
    },
    "endpoints": {
      "claude_app": { "endpoint": "claude_app", "host": "claude", "detection": {}, "hooks": {}, "capabilities": {} },
      "claude_cli": {},
      "codex_app": {},
      "codex_cli": {},
      "antigravity_app": {},
      "antigravity_cli": {},
      "trae": {}
    }
  }
  ```
- 接口返回四家宿主与七个端的一致结构，与 `tatai.core.approvals.model.ENDPOINTS` 顺序严格一致。

## 6. 给后续任务的接入说明

- **M2-2（按端权限配置与回合接入）**：
  1. 会话所属端直接读 `session['endpoint']`（或调用 `tatai.hosts.origins.resolve_session_origin`），不再自行猜测 `created_by_board`；
  2. 每个端可选的权限档位与默认值直接读 `host_registry.for_endpoint(ep).capabilities(board=board, data_dir=paths.DATA_DIR)[ep]['permission_tiers']`；
  3. 可以在各适配器补全 `start_turn(..., permission_mode=...)` 与 `interrupt(...)`，并通过 `adapter.resolve_cli()` 获取绝对路径（特别是 `agy acp` / `claude -p` / `codex app-server`）。
- **M4-1（设置页）与 M4-3（首次引导）**：
  - 直接消费 `GET /api/hosts` 的 `endpoints[ep].capabilities` 渲染七端权限表与能力边界说明，消费 `hosts[h].detection` 与 `hosts[h].hooks` 展示安装与接入状态。
- **M4-2（健康面板）**：
  - 直接展示 `GET /api/hosts` 返回的四家宿主与七端明细：CLI/App 绝对路径、当前版本、已验证范围、`supported_status` 与中文告警 `status_message`、插件版本、`sidecar_configured`/`sidecar_connected`/`relay_connected` 与 `last_install` 安装报告摘要；点「重新检查」调用 `GET /api/hosts?refresh=1`。

## 7. 未验证项与已知边界

- **TRAE 与 Antigravity IDE**：按 `docs/status/host-matrix.md` 第 6 节，本机未安装 TRAE 与 Antigravity IDE，两者的真实目录与版本行为尚未在真机实测（TRAE 的 `version_ranges['trae']` 暂留 `None`，已安装即标记 `unverified`；Antigravity IDE 路由在单测中验证，真机待 H13/H14 补测）。
- **现有 `scripts/*_launch.py` 与 `app_server_bridge.py`**：本任务未改动平铺运行脚本里的 `resolve_*` 函数，避免影响并行的安装与生命周期任务；后续 M2-2 / M4-5 可统一切换到 `adapter.resolve_cli()`。
- **远程白名单**：`GET /api/hosts` 暂未加入 `tatai/remote/routes.py` 的中继白名单，留待 M3-3 / M4-1 按远程权限开关决定是否开放。
