# 审批票据核心与 Antigravity ACP 运行器（M2-3a）

> 依据：`docs/execution/decisions.md` D7、`docs/design/approval-feasibility.md`（下称「可行性文档」）6.2、6.3、4.1 节
>
> 代码：`tatai/core/approvals/`（票据核心）、`tatai/core/permissions.py`（七端权限模型，M2-2）、`tatai/web/handlers/permissions.py`（权限与票据接口，M2-2）、`tatai/hosts/antigravity/acp.py`（ACP 运行器）、`tools/acp_real_check.py`（真机验证脚本）
>
> 测试：`tests/test_approvals.py`、`tests/test_antigravity_acp.py`、`tests/test_permission_tiers.py`

> [!NOTE]
> M2-2 已完成第 11 节清单的全部后端接入（七端权限存储与 HTTP 接口、`Board` 挂载与票据 HTTP 接口、Claude `claude_stdio`、Codex `codex_app_server`、Antigravity `agy_acp`），接口契约与接入细节见 [`docs/design/permission-tiers.md`](permission-tiers.md)。M2-3 已完成看板审批卡前端与输入区权限档位组件（`web/src/approvals/`，同时接入本机 `bridge.js` 与中继外壳 `shell.js`），测试见 `tests/test_approval_cards_ui.cjs`。

本任务（M2-3a）交付了两块独立部件（票据核心与 ACP 运行器）；第 11 节记录给接入任务的原始清单。

## 1. 票据核心的结构

| 模块 | 内容 |
|---|---|
| `model.py` | 词表（端、答复通道、种类、决定、状态、决定来源）、票据记录 `Ticket`、宿主文本的清洗与截断 |
| `store.py` | 票据库 `ApprovalStore`：开票、查询、决定、过期、撤销、重启恢复、变更通知、元数据持久化 |
| `rules.py` | 会话内放行规则 `SessionRules`、规则的推导与匹配、看板侧 `auto_edit` 判定 |
| `policy.py` | 档位与远程上限策略 |

与宿主无关、与 HTTP 无关；只用标准库；所有状态变更都在一把锁内完成。

## 2. 票据模型

### 2.1 字段

| 字段 | 说明 | 来源与清洗 |
|---|---|---|
| `id` | `apr_` + 32 位十六进制，看板生成 | — |
| `session_id` / `turn_id` | 看板的根会话与回合 | 单行，≤128 |
| `endpoint` | 七个端之一（`claude_app`、`claude_cli`、`codex_app`、`codex_cli`、`antigravity_app`、`antigravity_cli`、`trae`） | 不认识的记为 `unknown` |
| `channel` | 答复通道：`claude_stdio` / `claude_defer` / `codex_app_server` / `agy_acp` / `agy_hook` | 不认识的记为 `unknown` |
| `host_ref` | 答复宿主时要原样带回的东西（JSON-RPC id、`toolCallId`、选项 id 等），核心不解释 | 只在内存；快照默认不含，`get(include_host_ref=True)` 和回调里的 `Resolution.ticket` 才带 |
| `kind` | `command` / `file_change` / `network` / `permission_grant` / `mcp` / `plan` / `question` / `other` | 不认识的记为 `other` |
| `tool` | 宿主的工具名 | 单行，≤120 |
| `title` | 卡片标题一行 | 单行，≤300；为空时依次取命令、第一个文件路径、工具名、「权限请求」 |
| `summary` | 模型写的说明 | ≤1000 |
| `detail.command` / `detail.cwd` / `detail.actions` | 命令详情 | 命令 ≤4000，cwd 单行 ≤1000，动作最多 50 条 |
| `detail.files` | `[{path, change, diff / new_text / old_text, move_path}]`，`change` ∈ add/update/delete/move | 最多 50 个文件（多出的数目记在 `files_truncated`），路径 ≤1000，内容 ≤20000 |
| `detail.raw` | 截断后的原始输入，供「查看详情」 | JSON 序列化后 ≤20000 |
| `risk` | `{reason, reason_type, flags}` | reason ≤1000，flags 最多 20 个 |
| `options` | 宿主这一次支持的决定 | 只保留五种已知决定，按固定顺序去重；不能为空 |
| `remember` | `allow_session` 时要记住的规则（第 5 节的规则格式） | 只在内存 |
| `created_at` / `expires_at` | 秒级时间戳；`expires_at = created_at + 有效期` | — |
| `resumable` | 看板重启后能否继续等（v1.0 只有 Claude `defer` 会是真，本任务不做） | — |
| `state` / `state_reason` | 状态与原因（第 3 节） | 原因单行 ≤1000 |
| `decision` | 生效的决定（过期时是代答的那个拒绝决定） | — |
| `message` | `deny_with_message` 的说明，或过期原因 | ≤2000 |
| `decided_by` | `{via, device_id, at}`，`via` ∈ `local` / `remote` / `feishu` / `system`（过期） | device_id 单行 ≤200 |
| `delivery` | 决定是否送达宿主：`sent` / `failed: <原因>` / `none`（没有宿主可答） | — |
| `updated_at` | 最后一次变更 | — |

**清洗规则**（`model.clean_text`）：去掉 ANSI 的 CSI、OSC（含超链接）、其他两字节转义和 C1 CSI；去掉制表符和换行之外的 C0/C1 控制字符、DEL；去掉双向文本的嵌入、覆盖和隔离字符（U+202A–202E、U+2066–2069、U+200E/200F、U+061C），防止卡片上的文字被视觉反转；`\r\n` 和 `\r` 统一成 `\n`；超长时截到上限并以 `…` 结尾。单行字段再把所有空白压成一个空格。非字符串按 JSON 序列化后再清洗。

### 2.2 决定集合

| 决定 | 状态 | 回调里给宿主的说明 |
|---|---|---|
| `allow_once` | `approved` | — |
| `allow_session` | `approved`，并把 `remember` 加入该会话的放行规则 | — |
| `deny` | `denied` | 默认「用户在看板上拒绝了这次操作」 |
| `deny_with_message` | `denied`，必须带非空说明 | 用户的说明（清洗后 ≤2000） |
| `deny_and_stop` | `denied` | 默认说明；运行器负责停止整轮 |

一张票据只接受它 `options` 里的决定，各宿主怎么填 `options` 见第 8 节。

## 3. 状态机

```
                 decide(allow_*)            ┌──────────┐
          ┌───────────────────────────────▶ │ approved │
          │      decide(deny*)              ├──────────┤
          ├───────────────────────────────▶ │  denied  │
┌─────────┤      到期（sweep 或迟到的 decide）├──────────┤
│ pending ├───────────────────────────────▶ │ expired  │   ← 以上三种会回调宿主
└─────────┤      supersede / close_turn      ├──────────┤
          ├───────────────────────────────▶ │superseded│
          │      cancel / 重启恢复            ├──────────┤
          └───────────────────────────────▶ │cancelled │   ← 这两种不回调宿主
                                            └──────────┘
```

- 只有 `pending` 能迁移，所有迁移都在 `ApprovalStore._lock` 内完成，终态不再变化。
- 同一张票据上并发的决定、撤销、过期只有一个生效；`decide` 的输家得到明确的结果码和赢家的快照。
- 回调（把决定送回宿主）、持久化、通知都在锁外进行，回调慢不会挡住别的票据。回调抛异常时票据状态不回滚，`delivery` 记为 `failed: …`，`decide` 仍返回成功但 `delivered=False`。

`decide` 的结果码：

| code | 含义 |
|---|---|
| `decided` | 生效 |
| `not_found` | 没有这张票据 |
| `already_decided` | 已被批准或拒绝（竞争中的输家也是这个） |
| `expired` | 已过期；若是这次调用发现它到期，会先按过期处理（回调宿主）再返回这个码 |
| `closed` | 已取消或已被取代 |
| `invalid_decision` | 不是五种决定之一 |
| `not_offered` | 这张票据不提供这个决定 |
| `forbidden` | 策略钩子不允许这个来源做这个决定（第 7 节） |
| `message_required` | `deny_with_message` 没带说明 |

## 4. 票据库接口（`ApprovalStore`）

```python
store = ApprovalStore(path, clock=time.time, default_ttl=3600, ttl_by_endpoint=None, policy=None,
                      retention_seconds=30*24*3600, max_records=500, session_rules=None, recover=True)

store.open(session_id=..., endpoint=..., channel=..., kind=..., options=[...], on_decide=callback,
           turn_id=None, tool='', title='', summary='', detail=None, risk=None, host_ref=None,
           remember=None, resumable=False, ttl=None) -> dict          # 票据快照
store.get(ticket_id, include_host_ref=False) -> dict | None
store.list(session_id=None, state=None, turn_id=None) -> [dict]     # 新的在前，state 可为多个
store.pending(session_id=None) -> [dict]
store.options_for(ticket_id, decided_by) -> [决定]                  # 卡片该显示的按钮
store.decide(ticket_id, decision, decided_by={'via': 'local'|'remote'|'feishu', 'device_id': ...},
             message=None) -> DecideResult(ok, code, ticket, delivered)
store.wait(ticket_id, timeout=None) -> dict                         # 阻塞到离开 pending
store.auto_resolve(request, tier=None, workspace_roots=(), board_auto_edit=False) -> dict | None
store.sweep(now=None) -> [过期的 id]                                # 由后台线程定期调用
store.start_sweeper(interval=5.0) / store.close()
store.supersede(ticket_id, reason='宿主已撤回这次请求') -> bool
store.cancel(ticket_id, reason) -> bool
store.close_turn(session_id, turn_id=None, state='superseded', reason=...) -> [id]
store.recover_after_restart() -> [id]                               # 构造时默认已执行
store.reattach(ticket_id, on_decide) -> bool                        # 给可跨重启的票据接回回调
store.subscribe(callback) -> unsubscribe
store.rules                                                          # SessionRules
```

回调 `on_decide(resolution)` 收到 `Resolution(ticket_id, decision, message, cause, decided_by, ticket)`：`cause` 为 `user` 或 `expired`；`ticket` 是带 `host_ref` 的完整快照。批准、拒绝、过期各回调一次；取消和被取代不回调（宿主已经不在，或者已经撤回了请求）。

**过期**：有效期默认 60 分钟，`ttl_by_endpoint` 可按端设置（非正数视为未设置），`open(ttl=…)` 可逐张覆盖。到期由 `sweep` 处理，`get` / `list` / `decide` 也会顺带处理。到期后状态为 `expired`，`decided_by.via = system`，按「拒绝」回调宿主，说明为「用户未在时限内处理」；票据不提供 `deny` 时改用 `deny_and_stop`。

**宿主撤销**：运行器发现宿主在看板答复前撤回了请求时调用 `supersede`（或一轮结束时 `close_turn`），状态为 `superseded`，原因默认「宿主已撤回这次请求」。

**看板重启**：构造时读回持久化的票据，其中仍为 `pending` 且 `resumable` 为假的，一律标为 `cancelled`，原因「看板重启，请重新发起」，并写回磁盘；`resumable` 为真的保持 `pending`、没有回调，等运行器 `reattach`（v1.0 不会出现）。

## 5. 持久化

- **位置**由调用方传入（建议 `<数据目录>/approvals.json`），`None` 表示只在内存。
- **格式**：一个 JSON 文档 `{"version": 1, "saved_at": …, "tickets": [元数据…]}`，每次变更后整体重写：先写同目录的临时文件（权限 0600，`fsync`），再 `os.replace` 原子替换；目录不存在时以 0700 创建。选整体重写而不是追加日志，是因为审批是人工节奏、条目少（上限 500），整体重写最简单，也不需要压缩和崩溃后的日志修复。
- **写什么**：`Ticket.META_FIELDS`，即除 `detail`、`host_ref`、`remember` 之外的全部字段（标题和摘要已截断、清洗）。命令全文、diff、原始输入只在内存里，重启后快照中的 `detail` 为空。
- **保留期与清理**：每次写盘前清理一次：终态票据超过 `retention_seconds`（默认 30 天，按 `updated_at`）或超出 `max_records`（默认 500 条，保留最新的）的，从内存和磁盘一起删除；`pending` 的永不清理。
- **故障**：文件损坏时改名为 `approvals.json.corrupt-<时间戳>` 留作排查，`load_error` 记原因，从空开始；写盘失败只记 `persist_error`，不影响内存中的票据和决定。

## 6. 会话内放行规则与 `auto_edit` 判定

两者回答同一个问题：「这个请求能否不问用户就批准」，并且都**保守**：信息不全或拿不准，一律开票。入口是 `store.auto_resolve(request, …)`，`request` 用票据的形状（`session_id`、`endpoint`、`kind`、`tool`、`detail`）。返回 `{'cause': 'session_rule', 'rule': …}`、`{'cause': 'auto_edit'}` 或 `None`（开票）。

### 6.1 路径的判定

`rules.resolve_path(path, base)`：非字符串、空串、含 NUL 的返回「无法判断」；`~` 开头的展开；相对路径拼到 `base`（请求的 `detail.cwd`）上，没有 `base` 时无法判断；最后 `os.path.realpath`（解析符号链接和 `..`；文件不存在时解析到已存在的最长前缀）。

`paths_inside(paths, roots, base)` 为真，当且仅当：至少有一个路径，每个路径都能解析，并且解析后**严格位于**某个解析后的根目录之内（根目录本身不算），且相对该根的任何一段都不是受保护目录（`.git`、`.hg`、`.svn`、`.claude`、`.codex`、`.gemini`、`.agents`、`.antigravity`）。

### 6.2 放行规则（`allow_session`）

票据的 `remember` 是规则列表，用户选 `allow_session` 后加入该会话的 `SessionRules`。规则只在内存里、按看板根会话存放，不持久化，看板重启即失效（`clear(session_id)` 可随会话结束清掉）。三种规则：

| 规则 | 匹配条件（全部满足） |
|---|---|
| `{"type": "command", "tool", "command", "cwd"}` | 请求 `kind == command`；工具名相同；命令文本去掉首尾空白后**完全相同**；请求的 cwd 存在且解析后与规则的 cwd 相同 |
| `{"type": "paths", "tool", "paths"}` | 请求 `kind == file_change`；工具名相同；请求涉及的每个路径（含移动目标）解析后都在记住的路径集合里 |
| `{"type": "edits_in_workspace", "tools", "roots"}` | 请求 `kind == file_change`；工具名在列表里；`paths_inside(请求路径, roots)` |

另外：规则记录了它来自哪个端，别的端的请求不匹配；不认识的规则类型永不匹配；每个会话最多 200 条。

规则从哪来：

- **Codex、Antigravity**：`rules.rule_for_request(request)`。命令请求要有命令文本和 cwd，得到 `command` 规则；文件改动要每个路径都能解析，得到 `paths` 规则；其余得到空列表（这时运行器不提供 `allow_session`，或提供但不留规则）。
- **Claude**：`rules.rules_from_claude_suggestions(permission_suggestions, cwd=…, roots=…)`。只认两种：`addRules`（`behavior: allow`）里 Bash 的、不含通配符的精确规则 → `command` 规则；`setMode acceptEdits` → `edits_in_workspace` 规则（工具为 Edit / Write / MultiEdit / NotebookEdit）。带通配符的（如 `npm test:*`）、非 Bash 的、拒绝规则、其他模式、`addDirectories` 都不转换：下一轮照常询问（本轮 CLI 进程内仍按 Claude 自己回传的 `updatedPermissions` 生效）。

### 6.3 `auto_edit`（看板侧，只给 Codex 用）

`rules.auto_edit_allows(request, workspace_roots)` 为真，当且仅当 `kind == file_change` 且 `paths_inside(请求涉及的全部路径, workspace_roots, base=detail.cwd)`。命令请求、其他种类、没有路径、相对路径但没有 cwd、解析符号链接或 `..` 后在工作区外、改动工作区根目录本身、受保护目录，都转人工。移动的源和目标都要在工作区内。`store.auto_resolve` 只在 `tier == 'auto_edit'` 且调用方传 `board_auto_edit=True` 时才用它；Claude 和 Antigravity 的 `auto_edit` 由宿主原生模式实现，不传。

## 7. 远程上限策略

`policy.allowed_decisions(tier, remote_cap, via, options)`：

- `via` 为 `local`（本机）或 `system`（过期）时不受限。
- `via` 为 `remote` 或 `feishu`（不认识的来源按远程处理）：没有设上限（`None`）时不受限；上限的级别低于该端档位时，只能做拒绝类决定（`deny`、`deny_with_message`、`deny_and_stop`）。
- 级别：`deny_only` < `ask` < `auto_edit` < `turbo`。不认识的上限按 `deny_only`（宁严勿松）；不认识的档位（含 `host`）按最宽的 `turbo`，所以任何上限都会约束它。

接到票据库：`ApprovalStore(policy=policy.make_store_policy(tier_for, remote_cap))`，`tier_for(ticket)` 返回该端当前档位，`remote_cap()` 返回当前上限，都由调用方从设置里读，决定时实时读取。策略函数抛异常时只允许拒绝。`store.options_for(id, decided_by)` 给卡片算该显示的按钮；`decide` 对不允许的决定返回 `forbidden`。策略在票据库的锁内执行，不能回调票据库。

注意：`None` 表示「没有设上限」，即远程与本机同权。这是按产品方案「远程上限（可选）」理解的；如果接入时决定远程默认只能拒绝（`claude-host-plan.md` D3 的旧做法），调用方传 `deny_only` 作为默认值即可，核心不用改。

## 8. 变更通知

`store.subscribe(callback)`，事件 `{'type': 'approval.created' | 'approval.updated', 'seq': 递增序号, 'ticket': 快照}`。新建发 `created`；批准、拒绝、过期、取消、被取代各发一次 `updated`（批准、拒绝、过期的通知在回调宿主之后发出，快照里已有 `delivery`）。失败的决定不发通知。快照不含 `host_ref`。订阅者在锁外按序调用，订阅者抛异常不影响别的订阅者；跨线程的事件可能交错到达，订阅者按 `seq` 或 `updated_at` 丢弃旧的即可。

## 9. Antigravity 的 ACP 运行器

### 9.1 接口

```python
runner = AcpTurnRunner(
    root_session_id=..., cwd=..., prompt=..., tier='ask' | 'auto_edit' | 'turbo',
    target_native_id=None,            # 有值则恢复这个会话
    resume_fallback_prompt=None,      # 恢复失败时新建会话并发这段提示词（交接内容由调用方拼好）
    model=None, effort=None, extra_dirs=(),
    agy_bin=None, command=None,       # 可执行文件由调用方给，或用 antigravity_launch.resolve_agy()
    env=None,                         # 默认 cli_turn_runner.clean_cli_env(root_session_id=...)
    turn_id=None, data_dir=None,
    store=None,                       # ask / auto_edit 必须给
    endpoint='antigravity_cli', ticket_ttl=None,
    on_change=None, on_session_id=None, on_complete=None,
    popen=None, trace=None, setup_timeout=120.0, cancel_grace=5.0, exit_grace=3.0,
).start()
runner.interrupt(); runner.bind_external_native_id(id); runner.pending_tickets()
build_acp_command(tier, agy_bin=None)   # [agy, 'acp'] (+ '--dangerously-skip-permissions')
```

### 9.2 流程与三档映射

`initialize`（声明不提供 fs 和 terminal 能力）→ `session/new`，或有 `target_native_id` 时 `session/resume`（agent 声明了 `resume`）、失败再试 `session/load`（声明了 `loadSession`）→ `session/set_mode` → `session/set_model`（有模型时）→ `session/set_config_option`（有思考深度且 agent 在 `configOptions` 里提供 `thought_level` 的该取值时）→ `session/prompt`，期间处理 `session/update` 与 `session/request_permission`，直到 `session/prompt` 返回 `{stopReason, usage}`。之后关闭标准输入，等进程自行退出（`exit_grace`），不退就终止进程组。

| 档位 | 进程参数 | 会话模式 | 模式被拒时 |
|---|---|---|---|
| `ask` | `agy acp` | `default` | 本轮失败（绝不以更宽的模式运行） |
| `auto_edit` | `agy acp` | `accept-edits` | 改用更严格的 `default`，记在 `mode_fallback` / `notes` |
| `turbo` | `agy acp --dangerously-skip-permissions` | `default` | 本轮失败 |

- 进程：独立进程组（`start_new_session=True`），工作目录和 `session/new` / `session/resume` 的 `cwd` 都先 `os.path.realpath`（可行性文档 A2：未解析的 `/var/...` 会让工作区内的文件被当成工作区外）；`extra_dirs` 同样解析后放进 `additionalDirectories`（agent 声明了该能力时；被拒为参数错误时去掉重试）。
- `session/update`：`agent_message_chunk` 累积正文；工具调用开始时若已有正文，则另起一段，`latest_text` 是最后一段非空正文（与 `CliTurnRunner` 取「最后一条助手消息」一致），`full_text` 是全部正文；`usage_update` → `context_usage`；`session_info_update` → `title`；`current_mode_update` → `session_mode`；`tool_call` / `tool_call_update` 记入 `tool_calls`。发送提示词之前收到的正文（`session/load` 的历史回放）忽略。
- 用量与模型：`session/prompt` 的 `usage` → `runner.usage`；`detected_model` 取设置的模型，否则取会话的 `currentModelId`。
- agent 发来的其他请求（`fs/*`、`terminal/*` 等）答 `-32601`；无法解析的行记入 `protocol_errors`（最多 20 条）后继续；没人等的响应忽略。

### 9.3 权限请求与决定对应

收到 `session/request_permission` 时：

1. 若已在停止中，答 `cancelled`。
2. 没有票据库（只允许 turbo）：选 `allow_once` 的选项（turbo 即免授权；从不选 `allow_always`），没有就答 `cancelled`。
3. `store.auto_resolve` 命中会话内放行规则：直接选 `allow_once`，记入 `auto_approvals`，不开票。
4. 否则开票：`channel = agy_acp`；`kind` 由 `toolCall.kind` 推断（`execute` → command，`edit` / `delete` / `move` → file_change，`fetch` → network，其余 other）；标题取命令行或第一个文件路径（`toolCall.title` 在路径情况下实测是难看的相对路径，见 A2）；摘要取 `rawInput.toolSummary`；文件取 `content[type=diff]` 与 `locations`；`host_ref = {rpc_id, tool_call_id, options: {kind: optionId}, acp_session_id}`；`remember = rule_for_request(…)`；`resumable = False`。

| 决定 | 是否提供 | 答复 |
|---|---|---|
| `allow_once` | 有 `allow_once` 选项时 | 选该选项 |
| `allow_session` | 有 `allow_always` 选项，或能推导出规则且有 `allow_once` 时 | 有 `allow_always` 就选它（宿主原生），否则选 `allow_once`，看板记规则 |
| `deny` | 有 `reject_once` 选项时 | 选该选项（不用 `reject_always`：那会让 agy 记住拒绝） |
| `deny_with_message` | 从不（ACP 没有说明字段） | — |
| `deny_and_stop` | 总是 | 发 `session/cancel`，再对所有未答的权限请求答 `{"outcome": "cancelled"}`（ACP 规定的顺序），其余票据标为已被取代 |
| 过期 | — | 同 `deny`；没有 `reject_once` 时同 `deny_and_stop` |

宿主撤销：票据还在等时收到同一 `toolCallId` 的 `tool_call_update`，状态为 `completed` 或 `failed`，票据标为 `superseded`。一轮结束时还开着的票据标为 `superseded`（「这一轮已结束」）；进程中途退出时标为 `cancelled`（「Antigravity 进程已退出，请重新发起」）。

### 9.4 停止与异常

- `interrupt()`：已发出提示词时发 `session/cancel` 并答复挂起的请求为 `cancelled`、票据标为已被取代，等 `cancel_grace` 秒让 `session/prompt` 以 `cancelled` 返回，超时就逐级发 SIGINT / SIGTERM / SIGKILL 给进程组；还没发提示词时直接终止进程组。结果都是 `on_change(status='failed', stopped=True, error='这条追问已在看板上停止，没有执行完')`；由 `deny_and_stop` 引起的停止，`error` 为「已在看板上拒绝这次操作并停止这一轮」。
- `stopReason`：`end_turn`、`max_tokens`、`max_turn_requests` 算完成；`refusal` →「模型拒绝了这次请求」；不是看板发起的 `cancelled` →「Antigravity 取消了这一轮」；其他取值算失败并写明。
- 进程中途退出：错误取标准错误输出的最后 600 字，没有就是「Antigravity ACP 进程异常退出（code N）」。
- JSON-RPC 错误：设置阶段任一请求出错（模型设置失败、恢复失败且无回退等）本轮失败并写明原因；思考深度设置失败只记在 `notes`。设置阶段每个请求最多等 `setup_timeout` 秒；`session/prompt` 不设超时（审批可能挂起很久，由票据过期兜底）。

### 9.5 与 `CliTurnRunner` 的对照

| 方面 | `CliTurnRunner`（`agy -p` / `claude -p`） | `AcpTurnRunner` | 接入时的适配 |
|---|---|---|---|
| 构造 | `CliTurnRunner(provider, root_session_id, cwd, command, env, target_native_id, turn_id, data_dir, on_change, on_session_id, on_complete, popen, clean_prompt, read_only)`，命令由 `build_antigravity_command` 预先拼好 | 关键字参数，命令内部由 `build_acp_command(tier)` 生成；提示词、模型、深度、附加目录、档位、票据库作为参数传入 | 启动路径里把 `build_antigravity_command(...)` + `CliTurnRunner(...)` 换成一个 `AcpTurnRunner(...)`；`mode='resume'` 对应传 `target_native_id`，`mode='new'` / `'handoff'` 对应不传 |
| `on_change` | `(root_session_id, status='running'/'completed'/'failed', error, turn_id, model, stopped)` | 完全相同的键和时机（启动时一次 running、进度节流 0.4 秒、结束一次） | 无需改 |
| `on_session_id` | 从流里第一次出现的会话 ID | `session/new` 的返回；恢复失败回退到新会话时会以新 ID 再调用一次 | 无需改；回退时调用方要把新 ID 当作续写子会话记录 |
| `on_complete(runner)` | 成功时、`on_change(completed)` 之前 | 相同 | 无需改 |
| 属性 | `native_session_id`、`session_ready`、`latest_text`、`detected_model`、`stream_error`、`completed`、`stop_requested`、`active_turn_id`、`process`、`provider` | 全部相同；另有 `usage`、`context_usage`、`stop_reason`、`title`、`full_text`、`resumed`、`resume_failed`、`resume_error`、`session_mode`、`mode_fallback`、`effort_applied`、`tickets`、`auto_approvals`、`protocol_errors`、`notes`、`returncode` | `_is_cli_runner` 之类的类型判断要认这个新类 |
| `interrupt()` | 立即逐级终止进程组 | 先 `session/cancel`，宽限后再终止进程组 | 无需改；返回值语义相同 |
| `bind_external_native_id` | 钩子先报会话 ID 时绑定 | 相同 | 无需改 |
| 只读轮次 `read_only` | Claude 用 `--disallowedTools` | 不支持（ACP 没有禁用工具的参数） | 复述轮次需另想办法，例如用 `plan` 模式（未验证） |
| `clean_prompt` | 保存原始提示词 | 无 | 需要时调用方自己保存 |
| 状态栏取样 | 完成后 `antigravity_statusline.trigger_background_sample(data_dir)` | 相同 | 无需改 |

### 9.6 未验证点的处理分支

| 可行性文档第 7 节的未验证点 | 运行器的处理 | 状态 |
|---|---|---|
| ACP 能否恢复 `agy -p` 或交互式命令行创建的会话 | 依次试 `session/resume`、`session/load`；都失败时，调用方给了 `resume_fallback_prompt` 就新建会话发交接提示词（`resume_failed=True`，新 ID 走 `on_session_id`），否则本轮失败并写明原因 | **未验证**（本机 `agy -p` 被资格检查拦下，无法造出这样的会话；不碰主人的真实会话）。ACP 自己创建的会话恢复已实测 |
| 是否会提供 `allow_always` | 提供时作为 `allow_session` 的原生答复；不提供时看板自记规则代答 | 实测仍只给 `allow_once` / `reject_once`；`allow_always` 分支只有假 agy 测试，**未验证** |
| `accept-edits` 下命令是否仍询问 | 照常开票 | **已实测**：仍询问（见第 10 节 `auto_edit_command`） |
| `auto`、`plan` 模式 | 不使用 | 未验证，不在三档内 |
| `session/set_config_option` 设置思考深度 | 提供 `thought_level` 且取值匹配时才设置，失败只记录 | **已实测**可用；`xhigh`、`max` 不在 agy 的取值里，按模型默认 |
| `additionalDirectories` 参数 | agent 声明能力时传，参数错误时去掉重试 | **未验证**（真机验证没有附加目录） |
| `session/cancel` 后再答 `cancelled` 是否无害 | 按 ACP 规定先取消再答复 | **已实测**无报错（`ask_stop`） |

## 10. 真机验证

`tools/acp_real_check.py`，只在 `TATAI_REAL_HOST_TESTS=1` 且清掉看板变量时运行，不进 `make test`。`tests/test_antigravity_acp.py` 里另有一个默认跳过的零调用契约用例（只发 `initialize`）。

2026-11-22 在本机（agy 1.5.14，模型 `gemini-3.8-flash-low`）`$TMPDIR` 下新建的空目录里跑了 5 轮，同一个会话：

| 步骤 | 档位 | 结果 |
|---|---|---|
| `ask_allow` | ask | `session/new` 建会话；`run_command` 开票（选项 allow_once / allow_session / deny / deny_and_stop），批准后输出 42，`end_turn`；`set_config_option thought_level=low` 成功 |
| `ask_stop` | ask | `session/resume`；开票后 `deny_and_stop`：发 `session/cancel` 并答 `cancelled`，工具调用 `failed`，`stopReason: cancelled`，本轮以「已拒绝并停止」结束，无协议错误 |
| `auto_edit_write` | auto_edit | `accept-edits` + 真实路径 cwd：写文件 0 张票据，`b.txt` 已创建 |
| `auto_edit_command` | auto_edit | `accept-edits` 下 `run_command` 仍开票；拒绝后本轮正常结束 |
| `turbo` | turbo | `--dangerously-skip-permissions`：0 张票据，输出 47 |

产生的会话：`c20a523c-ff32-45bf-8b93-2961bdb75c45`（看板插件钩子会把它报给生产看板，无法对单次 agy 调用禁用插件）。

## 11. 给接入任务的清单

### 11.1 Claude（流式控制协议，`claude_stdio`）

- `CliTurnRunner` 改为 `--input-format stream-json --permission-prompt-tool stdio`，stdin 用管道；各档的 `--permission-mode` 见可行性文档 2.5。
- `control_request` / `can_use_tool` → `store.open`：`kind` 由 `tool_name` 推断（Bash → command；Edit / Write / MultiEdit / NotebookEdit → file_change；WebFetch → network；`AskUserQuestion` 走问题卡，不开审批票据；`ExitPlanMode` → plan），`detail.files` 由 Write 的 `content`、Edit 的 `old_string` / `new_string` 构造，`risk = {reason: decision_reason, reason_type: decision_reason_type, flags: [blocked_path…]}`，`host_ref = {request_id, tool_use_id, input}`，`options` 为五种全部，`remember = rules_from_claude_suggestions(permission_suggestions, cwd, roots)`。
- 先 `store.auto_resolve`（不传 `board_auto_edit`）：命中就直接答 `allow`。
- 答复：`allow_once` → `{"behavior": "allow", "updatedInput": input}`；`allow_session` → 再加 `updatedPermissions`（把建议的 `destination` 改成 `session`，绝不写 `localSettings`）；`deny` / `deny_with_message` → `{"behavior": "deny", "message": resolution.message}`；`deny_and_stop` → 发 `interrupt` 控制请求。
- `control_cancel_request` → `store.supersede`。停止改发 `interrupt` 控制请求。
- 跨轮次：下一轮命中的规则还可以通过 `--settings` 的 `permissions.allow` 带给 CLI（`edits_in_workspace` 规则对应下一轮直接用 `acceptEdits`），也可以只靠 `auto_resolve` 代答。
- 保证看板插件的 `PermissionRequest` 钩子对看板回合永不给决定。

### 11.2 Codex（app-server，`codex_app_server`）

- `AppServerBridge` 去掉自动批准，按档位传 `approvalPolicy` / `sandbox`（可行性文档 3.5）；做 `untrusted` 是否可用的版本探测。
- `item/commandExecution/requestApproval` → `kind=command`，`detail = {command, cwd, actions: commandActions}`，`risk.flags` 放 `networkApprovalContext` 等；`item/fileChange/requestApproval` → `kind=file_change`，`detail.files` 取同 `itemId` 先到的 `item/started.changes`（看板要按 `itemId` 缓存）；`item/permissions/requestApproval` → `permission_grant`；旧版 `execCommandApproval` / `applyPatchApproval` 同理。`host_ref = {rpc_id, method, itemId, approvalId}`。
- `options`：`allow_once`、`deny`、`deny_and_stop` 总有；`availableDecisions` 有 `acceptForSession`，或能推导出规则时提供 `allow_session`；不提供 `deny_with_message`（或降级为 `deny`，说明放到下一轮）。
- 先 `store.auto_resolve(request, tier=档位, workspace_roots=[cwd 及可写根], board_auto_edit=True)`：会话规则或 `auto_edit` 命中就直接答 `accept`。
- 答复：`allow_once` → `accept`；`allow_session` → `acceptForSession`（不用 `acceptWithExecpolicyAmendment`，它会写持久规则）；`deny` → `decline`；`deny_and_stop` → `turn/interrupt`（或 `cancel`）。旧版方法要答 `ReviewDecision`（`approved` / `approved_for_session` / `denied` / `abort`）。
- `serverRequest/resolved` 先于看板答复到达 → `store.supersede`。`thread/status/changed` 的 `waitingOnApproval` 可作为界面提示。

### 11.3 Antigravity（ACP，`agy_acp`）

- `tatai/hosts/antigravity/turns.py` 里把 `build_antigravity_command` + `CliTurnRunner` 换成 `AcpTurnRunner`，传入档位、票据库、`target_native_id`（续写时）和 `resume_fallback_prompt`（用现有的交接拼接逻辑生成；恢复失败时新 ID 要作为续写子会话登记，左侧列表不能分裂）。
- `_is_cli_runner` 等类型判断加上新类；`read_only`（复述轮次）在 ACP 下没有等价物，需单独决定。
- 只读命令自动放行、`agy -p` 会话的恢复，在接入时补做真机验证。

### 11.4 HTTP 接口与事件（建议）

- `GET /api/approvals?session_id=&state=`：列表，每项带 `options_for(当前主体)` 算出的 `actions`。
- `GET /api/approvals/<id>`：单张票据（含 `detail`）。
- `POST /api/approvals/<id>/decide`，体 `{decision, message?}`：主体由 D8 的鉴权得出，换算成 `decided_by = {via: local/remote/feishu, device_id}`，结果码映射为 HTTP 状态（`decided` 200；`already_decided` / `expired` / `closed` 409；`forbidden` 403；`not_offered` / `invalid_decision` / `message_required` 400；`not_found` 404）。
- 事件流：订阅 `store.subscribe`，转发为 `approval.created` / `approval.updated`（带快照）；会话列表接口里给每个会话加 `pending_approvals` 计数。
- 看板启动时构造一次 `ApprovalStore(<数据目录>/approvals.json, policy=…)` 并 `start_sweeper()`；重启恢复在构造时完成，恢复出的 `cancelled` 票据要在会话上提示「看板重启，请重新发起」并提供一键「继续」。
- 远程中继的白名单要放行上述接口；飞书卡片回调走同一个 `decide`。

### 11.5 看板审批卡和飞书卡片需要的字段

- 标题行：`title`；副标题：`tool`、`kind`、端的名称（由 `endpoint` 映射）。
- 正文：`summary`；命令类显示 `detail.command` 与 `detail.cwd`；文件类显示 `detail.files`（路径、改动类型，可展开 `diff` / `new_text`）；`risk.reason` 有值时醒目显示。「查看详情」显示 `detail.raw`。飞书卡片只显示标题、摘要、命令或第一个路径，其余给看板链接。
- 按钮：只渲染 `options_for(当前主体)` 返回的决定；`deny_with_message` 需要输入框。
- 状态：`state`、`state_reason`、`decision`、`decided_by`（谁、何时、从哪）、`expires_at`（倒计时）；`delivery` 为 `failed` 时提示决定没有送达。
- 卡片同步：两处都订阅 `approval.updated`，任一处决定后另一处把按钮换成结果。所有显示的文字都已清洗，但卡片仍应按纯文本渲染（不当作 HTML 或 Markdown 解析）。

## 12. 6.3 节约定的对照

| 约定 | 实现 | 测试 |
|---|---|---|
| 超时：看板自设有效期，默认 60 分钟、按端可配，到期按「拒绝，用户未在时限内处理」答复 | `store.DEFAULT_TTL`、`ttl_for`、`sweep`、`_expire_locked`、`start_sweeper`；ACP `_answer` | `ExpiryTests`；`test_expiry_answers_the_agent_with_a_reject`、`test_without_a_reject_option_deny_is_not_offered_and_expiry_stops_the_turn` |
| 看板重启：挂起票据标为 `cancelled`，原因「看板重启，请重新发起」；只有 `defer` 能跨重启 | `recover_after_restart`、`resumable`、`reattach` | `test_restart_cancels_pending_tickets_and_keeps_the_history` |
| 停止：干净取消，宿主撤销挂起请求，票据标为 `superseded` | `supersede`、`close_turn`；ACP `interrupt` / `_cancel_turn` / `_on_tool` | `test_withdrawal_cancellation_and_turn_close_do_not_answer_the_host`、`test_interrupt_sends_session_cancel_and_supersedes_open_tickets`、`test_host_withdrawal_supersedes_the_ticket` |
| 远程上限：记录 `decided_by.via`，上限低于档位时远程只能拒绝 | `policy.allowed_decisions`、`make_store_policy`、`store._allowed`、`options_for` | `RemoteCapTests` |
| 看板插件钩子不对看板回合给出权限决定 | 不在本任务范围（插件代码未改）；ACP 回合的钩子行为与 M0-3 相同 | 接入任务负责 |

## 13. 看板审批卡前端实现（M2-3）

- **模块边界**：新增 ES 模块 `web/src/approvals/{constants,api,cards,permissions-ui,index}.js` 与样式 `web/src/styles/approvals.css`，同时在 `web/src/bridge.js` 和 `web/src/shell.js` 挂载至 `Tatai.approvals`，所有中文文案收入 `web/src/i18n/zh-CN.js`（`approvals.*` / `permissions.*` / `status.pendingApprovalsBadge`）。
- **严格 CSP 与纯文本安全**：全部审批卡与权限选择器均通过 `createElement` + `textContent` + CSS 类名构建，不使用 `innerHTML`、内联 `style` 属性或内联事件属性；所有后端请求统一经 `Tatai.net.request` 发送（本机直连与中继加密外壳一致）。
- **拉取与实时同步**：打开会话、`refreshOnce()` 检测到 `pending_approvals > 0` / `needs_approval` 变化 / SSE 推送运行中更新 / 会话刚结束时拉取 `GET /api/approvals?session_id=<sid>`；对列表项缺少内存 `detail` 的 `pending` 票据按需拉取 `GET /api/approvals/<id>` 并缓存。左侧会话行在 `pending_approvals > 0` 时展示独立「待审批（N）」徽章，与「待回答」问题卡区分。
- **卡片交互与状态收敛**：
  - 严格按后端返回的 `ticket.actions` 渲染按钮；`deny_with_message` 展开说明输入框并校验非空；`pending` 票据仅剩拒绝类按钮时显示远程上限提示。
  - 按 `expires_at` 每秒原地刷新倒计时（不重建 DOM、不打断输入），归零时自动刷新票据状态。
  - `POST /api/approvals/<id>/decide` 防重入锁定按钮；处理 `200`（含 `delivered === false` 未送达警告）、`409`（自动拉取最新票据并展开展示终态与 `decided_by.via`：本机 / 远程设备 / 飞书 / 系统超时）、`403`、`400`。
  - 已决/已过期/已取代票据折叠为紧凑已处理条（可展开回看）；看板重启作废的 `cancelled` 票据保持展开并醒目提示「看板重启导致该次待决审批已作废，请重新发送追问发起」。
