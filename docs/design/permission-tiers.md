# 按七端权限档位、审批接口与三家执行器接入设计（M2-2）

> 依据：`docs/execution/decisions.md`（D7、D8、D12）、`docs/design/approval-feasibility.md`、`docs/design/approvals.md`（第 11 节）、`docs/design/host-adapters.md`、`docs/design/local-auth.md`
>
> 核心代码：`tatai/core/permissions.py`、`tatai/web/handlers/permissions.py`、`tatai/core/board.py`、`tatai/web/routes.py`、`tatai/web/summary.py`、`scripts/cli_turn_runner.py`、`scripts/app_server_bridge.py`、`tatai/hosts/{claude,codex,antigravity}/turns.py`、`tatai/hosts/antigravity/acp.py`
>
> 测试：`tests/test_permission_tiers.py`

## 1. 七端权限配置模型与存储（`tatai/core/permissions.py`）

### 1.1 词表与能力读取

- 端词表严格复用 `tatai.core.approvals.model.ENDPOINTS`（7 端）：
  `claude_app`、`claude_cli`、`codex_app`、`codex_cli`、`antigravity_app`、`antigravity_cli`、`trae`。
- 档位与上限词表严格复用 `tatai.core.approvals.policy`：
  - 档位：`ask`、`auto_edit`、`turbo`、`host`（只读沿用宿主设置）；
  - 远程上限：`None`（不限制）、`deny_only`、`ask`、`auto_edit`、`turbo`。
- 每个端允许的档位集合统一从 `tatai.hosts.registry.get_registry().endpoint_capabilities(ep)['permission_tiers']` 读取：
  - `claude_app`、`claude_cli`、`codex_app`、`codex_cli`、`antigravity_cli`：可选 `['ask', 'auto_edit', 'turbo']`；
  - `antigravity_app`、`trae`：固定只读 `['host']`。

### 1.2 持久化与过渡期平滑兼容

- 配置文件：`DATA_DIR/permissions.json`，通过 `O_NOFOLLOW` + 临时文件 `fsync` + `os.replace` 以 **`0600`** 权限原子落盘。
- 字段结构：
  ```json
  {
    "version": 1,
    "configured": true,
    "tiers": {
      "claude_app": "ask",
      "claude_cli": "auto_edit",
      "codex_app": "ask",
      "codex_cli": "auto_edit",
      "antigravity_app": "host",
      "antigravity_cli": "ask",
      "trae": "host"
    },
    "remote_cap": "ask",
    "ttl_by_endpoint": {"claude_cli": 900},
    "allow_remote_settings": false,
    "session_overrides": {"<session_uuid>": "ask"}
  }
  ```
- **未配置文件时的平滑兼容规则**：当 `permissions.json` 尚不存在（旧安装过渡期或存量测试环境）时：
  - `configured` 为 `false`；
  - 运行时 `tiers` 对五个可控端回退为 `turbo`（对 `antigravity_app` 和 `trae` 为 `host`），确保既有工作流与存量测试零破损；
  - 接口同时返回 `recommended_tiers`（五个可控端为 `ask`，两个固定端为 `host`），首次引导（M4-3）与设置页（M4-1）读取该字段渲染默认选项，**绝不替用户预选 `turbo`**。
- **有效档位计算 `effective_tier(board, session_id)`**：
  1. 通过 `resolve_session_origin(task, transcript_path=..., rollout_path=...)` 取得会话所属 `endpoint`；
  2. 若该端只支持 `host`，恒返回 `host`；
  3. 否则优先返回 `session_overrides[session_id]`，未覆盖时返回 `tiers[endpoint]`。

## 2. 给前端（M2-3 审批卡 / M4-1 设置页 / M4-3 引导）的 HTTP 契约

### 2.1 `GET /api/permissions`

返回当前权限配置、各端能力约束和中文选项说明（HTTP `200`）：

```json
{
  "configured": false,
  "tiers": {"claude_app": "turbo", "...": "..."},
  "recommended_tiers": {"claude_app": "ask", "antigravity_app": "host", "...": "..."},
  "remote_cap": null,
  "default_ttl": 3600,
  "ttl_by_endpoint": {},
  "allow_remote_settings": false,
  "local": true,
  "endpoints": {
    "claude_cli": {
      "endpoint": "claude_cli",
      "host": "claude",
      "display_name": "Claude Code 命令行",
      "tier": "turbo",
      "allowed_tiers": ["ask", "auto_edit", "turbo"],
      "default_tier": "ask",
      "readonly": false,
      "ttl": 3600.0,
      "notes": "..."
    }
  },
  "tier_options": [
    {"id": "ask", "label": "每次询问", "description": "..."},
    {"id": "auto_edit", "label": "自动放行编辑", "description": "..."},
    {"id": "turbo", "label": "完全免授权", "description": "..."},
    {"id": "host", "label": "沿用宿主设置", "description": "..."}
  ],
  "remote_cap_options": [
    {"id": null, "label": "不限制", "description": "..."},
    {"id": "deny_only", "label": "仅允许拒绝", "description": "..."},
    {"id": "ask", "label": "最高「每次询问」", "description": "..."},
    {"id": "auto_edit", "label": "最高「自动放行编辑」", "description": "..."},
    {"id": "turbo", "label": "最高「完全免授权」", "description": "..."}
  ]
}
```

### 2.2 `PUT /api/permissions`

- **鉴权**：仅允许本机主体（`self.from_local_browser()` 为真），或在显式开启 `allow_remote_settings: true` 时允许远程设备修改（默认远程返回 **`403`**）；远程设备在任何情况下都不能修改 `allow_remote_settings` 本身（`403`）。
- **请求体**（均可选，但至少提供一个合法字段）：
  `{"tiers"?: {ep: tier}, "remote_cap"?: cap | null, "ttl_by_endpoint"?: {ep: seconds | null}, "configured"?: bool, "allow_remote_settings"?: bool}`
- **校验**：任一端所选档位不在其 `allowed_tiers` 中（例如把 `trae` 或 `antigravity_app` 设为非 `host`，或把可控端设为 `host`）、未知端、无效上限或非正过期秒数，一律返回 **`400`**。传入 `tiers` 且未显式传 `configured` 时自动将 `configured` 置为 `true`。
- **响应**：`200` `{"ok": true, ...同 GET /api/permissions}`，同时推进 `board.event_seq` 唤醒 `/api/events`。

### 2.3 `PUT /api/sessions/<uuid>/permission`

- **请求体**：`{"tier": "ask" | "auto_edit" | "turbo" | null}`（`null` 清除该会话的临时覆盖，恢复沿用所属端配置）。
- **校验与权限**：
  - 会话不存在 → **`404`**；
  - 所属端为固定 `host` 端（`antigravity_app` / `trae`）且 `tier` 非 `null`，或档位不在该端可选集合 → **`400`**；
  - 远程请求将档位设为高于 `remote_cap`（或清除严格覆盖后回落到高于 `remote_cap` 的端默认档位）→ **`403`**（`error: "remote_cap_exceeded"`）。
- **响应**：`200` `{"ok": true, "session_id": "...", "endpoint": "...", "permission_tier": "...", "permission_override": "..." | null}`。

### 2.4 `GET /api/sessions` 新增字段与 `GET /api/summary`

- `GET /api/sessions` 中每个会话条目新增：
  - `permission_tier`：当前生效档位（`ask` / `auto_edit` / `turbo` / `host`）；
  - `permission_override`：该会话的临时覆盖档位（无覆盖或固定 `host` 端为 `null`）；
  - `pending_approvals`：该会话当前 `pending` 状态的审批票据数量；当 `pending_approvals > 0` 时 `needs_approval` 同时为 `true`。
- `GET /api/summary` 的 `needs_action_count` 将存在 `pending` 审批票据的未归档会话计入。

### 2.5 审批票据接口

- **`GET /api/approvals`**（支持 `?session_id=<uuid>&state=pending`，`state` 支持逗号分隔或重复参数）：
  - 返回 `200` `{"approvals": [<票据快照 + actions>], "count": N}`；
  - 每项根据当前请求主体 `self.current_principal()`（`via: "local" | "remote"` + `device_id`）调用 `store.options_for(ticket_id, decided_by)` 附加 `actions` 数组，前端只渲染 `actions` 中包含的按钮。
- **`GET /api/approvals/<ticket_id>`**：
  - 返回单张票据完整快照（含内存中的 `detail` 与当前主体的 `actions`）；不存在返回 `404`。
- **`POST /api/approvals/<ticket_id>/decide`**：
  - 请求体：`{"decision": "allow_once" | "allow_session" | "deny" | "deny_with_message" | "deny_and_stop", "message"?: "..."}`。
  - 由 `self.current_principal()` 构造 `decided_by = {"via": "local" | "remote", "device_id": ...}` 后调用 `board.approvals.decide(...)`。
  - **状态码映射**：
    | `code` | HTTP 状态码 | 说明 |
    |---|---|---|
    | `decided` | `200` | 生效，返回 `{"ok": true, "code": "decided", "delivered": bool, "ticket": {...}}` |
    | `already_decided` / `expired` / `closed` | `409` | 已被处理、已过期或已撤销/取消 |
    | `forbidden` | `403` | 受 `remote_cap` 限制不允许当前主体执行该决定 |
    | `not_offered` / `invalid_decision` / `message_required` | `400` | 决定非法、本票据未提供或缺少说明 |
    | `not_found` | `404` | 票据不存在 |
- **生命周期与事件**：`Board.__init__` 构造 `self.permissions` 与 `self.approvals` 并订阅票据事件立即推进 `board.event_seq`；`tatai/web/app.py:serve()` 启动 `board.approvals.start_sweeper()` 并在退出/`server_close()` 时调用 `close()`。

## 3. 三家执行器接入细节

### 3.1 Claude（流式控制协议 `claude_stdio`）

- **命令与兼容**：`build_claude_command` 接收 `permission_tier`、`stdio_control`、`allowed_rules`：
  - 档位映射：`ask` → `--permission-mode default`、`auto_edit` → `--permission-mode acceptEdits`、`turbo` → `--permission-mode bypassPermissions`。
  - 启用 `stdio_control`（`ask`/`auto_edit` 恒开，`turbo` 在用户完成权限配置 `permissions.configured == True` 或显式传 `stdio_control=True` 时开启；未配置且 `turbo` 的旧测试路径保持原 argv `-- <prompt>` 形态）时，附加 `--input-format stream-json --output-format stream-json --verbose --permission-prompt-tool stdio`，通过 `stdin` 管道发送首条 `{"type": "user", "message": ...}`，并在收到 `type == "result"` 时关闭 `stdin` 使 CLI 正常退出。
- **`can_use_tool` 路由**：
  - `AskUserQuestion`：在后台线程中通过 `claude_waits` 打开 `'question'` 票据并持续刷新心跳，由既有 `/api/sessions/<sid>/questions` 承接；用户作答后写回 `{"behavior": "allow", "updatedInput": {..., "answers": answers}}`，超时或取消回 `deny`（不重复开审批票据）。当 `stdio_control` 活跃时，`PreToolUse` 钩子自动让出 `AskUserQuestion` 避免重复弹窗。
  - 其余工具：先走 `approval_store.auto_resolve(...)`（含跨轮次 `SessionRules`），未命中则以 `channel='claude_stdio'` 开票（提供全部 5 种决定）；答复映射：
    - `allow_once` → `allow` + 原 `updatedInput`；
    - `allow_session` → `allow` + `updatedPermissions`（**强制把所有建议的 `destination` 改写为 `'session'`**，绝不写 `localSettings`），同时跨轮次通过 `SessionRules` 与下一轮 `--settings` 的 `permissions.allow` 生效；
    - `deny` / `deny_with_message` → `deny` + `message`；
    - `deny_and_stop` → 发送 `{"type": "control_request", "request": {"subtype": "interrupt"}}` 并撤销其余未决票据。
- **`control_cancel_request` 与 `interrupt()`**：收到宿主取消帧立即 `supersede`；`interrupt()` 在 `stdio_control` 下先撤销票据并发送 `interrupt` 控制请求，宽限期后再兜底进程组信号。
- **钩子防竞争**：`ClaudeHandlers.claude_decide` 对 `PermissionRequest` 明确恒返回空结果，不与 stdio 宿主竞争。

### 3.2 Codex（`codex_app_server`）

- **策略与沙箱映射**：
  - `turbo`：`approvalPolicy: "never"` + `sandbox: "danger-full-access"`；
  - `ask` / `auto_edit`：`approvalPolicy: "untrusted"` + `sandbox: "workspace-write"`（回合 `sandboxPolicy` 带 `writableRoots: [cwd]`）。
  - **版本降级**：若 `thread/start`、`thread/resume`、`thread/fork` 或 `turn/start` 因宿主新版本移除 `untrusted` 报错，自动降级为 `approvalPolicy: "on-request"` + `sandbox: "read-only"`（`readOnly`）并记录 `degrade_notice` 重试。
- **diff 关联与五种审批方法**：
  - 按 `itemId` 缓存先到达的 `item/started`（`type == "fileChange"` 的 `changes`），收到 `item/fileChange/requestApproval` 时合并到票据 `detail.files`。
  - 统一处理 `item/commandExecution/requestApproval`、`item/fileChange/requestApproval`、`item/permissions/requestApproval` 及旧版 `execCommandApproval` / `applyPatchApproval`。
  - 先调用 `approval_store.auto_resolve(..., tier=permission_tier, workspace_roots=roots, board_auto_edit=True)`：`auto_edit` 下工作区内受允许路径的 `fileChange` 自动答 `accept`，命令和工作区外/受保护目录改动开票。
  - 答复映射：`allow_once` → `accept`（旧版 `approved`）；`allow_session` → `availableDecisions` 含 `acceptForSession` 时答 `acceptForSession`，否则答 `accept` 并由 `SessionRules` 跨轮次记住（绝不使用会改写持久配置的 `acceptWithExecpolicyAmendment`）；`deny` → `decline`（旧版 `denied`，若 `availableDecisions` 显式列出且不含 `decline` 则回 `cancel`）；`deny_and_stop` → 答 `cancel`（旧版 `abort`）并触发 `turn/interrupt`。
- **撤销与收尾**：处理 `serverRequest/resolved`（`supersede`）与 `thread/status/changed`（`waitingOnApproval`）；回合完成、中断或退出时调用 `approval_store.close_turn(...)`。

### 3.3 Antigravity（ACP 运行器 `agy_acp`）

- `tatai/core/followup_state.py:_is_cli_runner` 同时识别 `CliTurnRunner` 与 `AcpTurnRunner`。
- `tatai/hosts/antigravity/turns.py` 与 `tatai/web/handlers/antigravity.py`（CLI 新建会话）默认使用 `AcpTurnRunner`，传入 `antigravity_cli` 有效档位、`board.approvals`、TTL、`target_native_id` 及由现有交接逻辑生成的 `resume_fallback_prompt`：
  - 当恢复旧会话失败并回退新建 ACP 会话时，`on_session_id` 检测 `runner.resume_failed` 并调用 `cli_continuations.bind_child` 将新会话 ID 绑定为根会话子续写，确保左侧会话列表绝不分裂；
  - `AcpTurnRunner` 支持 `read_only=True`（需求确认复述轮次）：强制以 `ask` / `default` 模式运行（绝不带 `--dangerously-skip-permissions`）并在 `_on_permission` 直接拒绝工具调用，不开审批票据；
  - 仅当存量单元测试显式对 `cli_turn_runner.CliTurnRunner` 或 `cli_turn_runner.build_antigravity_command` 打补丁时回落到旧 `CliTurnRunner` 路径，保持存量测试 100% 兼容。

## 4. 输入区权限档位组件与按会话覆盖（M2-3）

- **核心模块**：`web/src/approvals/permissions-ui.js`、`web/src/approvals/index.js`、`web/src/styles/approvals.css`、`web/src/legacy/approvals-bindings.js`；测试见 `tests/test_approval_cards_ui.cjs`。
- **常驻档位胶囊**：位于输入区工具栏（模型/思考深度选择器旁），依据会话的 `permission_tier` 与 `permission_override` 显示：
  - `ask`（「每次询问」）、`auto_edit`（「自动放行编辑」）、`turbo`（「完全免授权 (Turbo)」，采用醒目琥珀/橙红警示色 `.tier-turbo`）；已临时覆盖时附加「本会话」徽标。
  - `host`（「沿用宿主设置」，用于 `antigravity_app` 与 `trae`）：只读胶囊，不展示切换下拉，附悬浮与点击可展开的只读说明「该端由桌面应用或 IDE 自身控制权限」。
- **按会话覆盖与 Turbo 风险确认**：
  - 点击可控端胶囊弹出轻量单选面板，支持切换 `ask` / `auto_edit` / `turbo`，已覆盖时提供「恢复默认端配置」（`PUT /api/sessions/<uuid>/permission` 传 `{"tier": null}`）。
  - 本浏览器首次主动从非 `turbo` 切至 `turbo` 时，在面板内给出风险确认（「模型将直接执行命令与修改文件而不再询问确认」），用户点击确认后才发送请求并将确认状态记入 `localStorage`（不可用时退回内存）。
  - 当接口返回 `403`（`error: "remote_cap_exceeded"`）时，在面板内展示友好中文提示，引导在电脑端操作或调整远程上限。
- **新建会话草稿态**：启动时及进入草稿态时经 `Tatai.net` 读取 `GET /api/permissions`，按当前所选宿主/通道映射目标端（`codex_cli` / `claude_cli` / `antigravity_app` / `antigravity_cli`），在胶囊与草稿说明区展示对应端的默认权限档位说明。
