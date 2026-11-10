# SessionBoard 接入 Claude 桌面 App：实施方案

> 状态：P1–P4 已完成并在本机安装验收（2026-11-10）；外网按每台 Mac 一个地址开通

## 1. 目标与边界

**目标**：在保留 Codex / TRAE 的前提下，新增 `provider='claude'`，让看板能观测 Claude 桌面 App（Code 标签页）和 Claude 命令行的会话，并对原会话做三类操作：追问、远程审批、远程回答提问。

**不变的边界**（沿用 AGENTS.md）：
- 原会话的执行权始终在 Claude 桌面 App / 命令行手里。看板只通过**官方钩子**影响原会话，不使用 `claude -p --resume`、Agent SDK 或其他执行器接管。
- 会话忙碌时等待，投递不确定时核对，不重复发送。
- 只安装和卸载本项目自己的插件，卸载默认保留数据。

**本期不做**：中断正在运行的轮次、从看板新建会话、切换模型或思考深度、订阅用量（5 小时 / 每周额度）。这四项 Claude 都没有可用的外部接口。新建会话可以在本机用 `claude://code/new?folder=…&q=…` 打开 App 界面，列为后续可选项。

## 2. 实验结论（方案依据）

| 能力 | 机制 | 命令行 | 桌面 App | 备注 |
|---|---|---|---|---|
| 观测 | 钩子：`SessionStart / UserPromptSubmit / PreToolUse / PostToolUse / Stop / SessionEnd` | ✅ | ✅ | 数据含 `session_id`（UUID）、`transcript_path`、`cwd`、`prompt_id`、`permission_mode`；`Stop` 含 `last_assistant_message`、`stop_hook_active` |
| 追问投递 | `Stop` 钩子返回 `{"decision":"block","reason":…}` | ✅ | ✅ | 界面显示为"Hook re-prompted Claude"；会话记录里是 `isMeta` 的 "Stop hook feedback" 用户消息；续写这一段沿用原轮次的 `prompt_id` |
| 远程审批 | `PermissionRequest` 钩子返回 `decision.behavior = allow / deny` | ✅ | ✅ | 桌面 App 处于"每次询问"模式时**不再弹出审批卡片** |
| 远程回答提问 | `PreToolUse` 拦截 `AskUserQuestion`，用 `updatedInput.answers` 填入答案 | -p 模式下没有这个工具 | ✅ | 不弹选择框，界面直接显示已作答的卡片 |
| 频道推送 | MCP 服务通过 `notifications/claude/channel` 推送 | 未测（被权限拦截） | ❌ | 桌面 App 把 `--channels` 列为 `never_sent`，从不传给会话；**本方案不采用** |
| 会话元数据 | `~/Library/Application Support/Claude/claude-code-sessions/*/*/local_*.json` | — | ✅ | `cliSessionId` 等于钩子里的 `session_id`，含标题、归档、`completedTurns`、权限模式。属于私有格式 |
| 用户级插件钩子（S4） | 本地插件市场安装，`scope: user` | ✅ | ✅ | 新建的桌面会话会加载插件；**已在运行的会话也会立即生效**，所以插件必须对无关会话零影响 |
| 待命挂起（S5） | `Stop` 钩子挂起，期间轮询队列 | — | ✅ | 挂起 20 秒后投递成功；挂起期间界面显示转圈加计时（"35s · 5 tokens"），看起来像仍在运行。点"停止"后，钩子进程收到 SIGTERM，这一轮干净结束；后续会话正常。挂起期间你直接在 App 输入新消息时，日志里也看到钩子先收到 SIGTERM（根据时间顺序推断，未单独验证） |
| 提问多选和自由文本（S7） | `updatedInput.answers` | — | ✅ | 多选用 `"红色, 蓝色"`（逗号分隔的字符串）；不在选项里的"熊猫"也被原样接受 |
| 各权限模式下的审批（S7） | `PermissionRequest` | — | ✅ | 只在 App **确实要询问**时触发：Accept edits 模式下 `Write` 和 `rm note.txt` 都没有触发；Plan 模式下 `ExitPlanMode`（计划审批）**会触发**，数据里带完整计划正文。随后还会发出 `Notification`（`notification_type: permission_prompt`） |
| 子代理与其他事件（S7） | 钩子数据字段 | — | ✅ | 子代理内的事件带 `agent_id`、`agent_type`；`SubagentStop` 带 `agent_transcript_path`；子代理完成后，App 会以 `UserPromptSubmit` 注入一条 `<task-notification>`（不是真人输入）；`UserPromptSubmit` 带 `session_title`（App 生成的标题） |

**关键限制**：`Stop` 钩子只在"一轮快结束"时触发。会话**空闲**后，看板没有任何官方途径能叫醒它。第 4.5 节专门处理这一点。

## 3. 总体架构

```
Claude 桌面 App / CLI（执行权在这里）
   │  钩子（插件 session-board-claude）
   ▼
claude_hook_client.py ──HTTP(loopback, X-Board-Token)──► server.py /internal/claude-hooks
   ▲   需要时长轮询等待看板决定                                 │
   │                                                       claude_hook_dispatch.py
   │                                                         ├─ 观测：更新会话状态
   │                                                         ├─ Stop：认领排队的追问 / 待命窗口
   │                                                         ├─ PermissionRequest：等待远程审批
   │                                                         └─ PreToolUse(AskUserQuestion)：等待远程作答
   │                                                       session_hosts.sqlite3（队列、待决事项）
   │                                                       claude_sessions.py（读 ~/.claude/projects/*.jsonl）
   ▼
dashboard.html ◄── 本机 / 远程网关（不变）
```

TRAE 已经在用"钩子认领排队追问、`Stop` 时返回 block"这套机制（`trae_hook_dispatch.py`、`session_hosts.claim`），Claude 主要是**复用并泛化**这条链路，而不是另起一套。

## 4. 模块设计

### 4.1 宿主身份

- `session_hosts.canonical('claude', native_uuid)` = `uuid5(NAMESPACE, 'claude:' + native_uuid)`。和 TRAE 一样，看板内部的 ID 与原生 ID 分开，避免和 Codex 的 UUID 混在一起。
- 首次收到某个 Claude 会话的钩子事件时调用 `register('claude', native_id, cwd)`。`owner()` 返回 `provider='claude'`。
- `trae_requests / trae_turns / trae_messages` 这几张表本来就以看板 session_id 为键，与平台无关，**直接复用**，本期不改表名（避免迁移）。新增 `host_pending` 表存待决的审批和提问（见 4.6）。

### 4.2 Claude 插件 `plugins/session-board-claude/`

```
.claude-plugin/plugin.json
hooks/hooks.json            # 见下
scripts/claude_hook_client.py
```

- 监听的事件：`SessionStart, UserPromptSubmit, PreToolUse, PostToolUse, PermissionRequest, Stop, SubagentStop, SessionEnd`。
- **超时分层**：
  - 纯观测类事件：5 秒，看板不在线时立即放行。
  - `Stop`、`PermissionRequest`、`PreToolUse` 中的 `AskUserQuestion`：超时按"待命 / 外出模式"的设置给，例如 900 秒。客户端自己控制等待时长，到点前一定返回空结果，让宿主走正常流程。
- `claude_hook_client.py` 的写法和现有的 `hook_client.py` 一致：
  - 通过 `runtime-location.json` 找到当前不可变的运行时版本，只连接本机 `127.0.0.1:50544`。
  - **任何异常都视为"看板不在"，返回空结果**，绝不阻断原会话。
  - 存在 `service-disabled.json` 时直接退出。

### 4.3 钩子分发 `scripts/claude_hook_dispatch.py`，入口 `/internal/claude-hooks`

- `normalize_claude(raw)`：
  - 校验 UUID，取出 `session_id / prompt_id / cwd / transcript_path / permission_mode`。
  - 带 `agent_id` 的子代理事件只做记录，不改变主会话的状态。
  - 以 `<task-notification>` 开头的 `UserPromptSubmit` 是 App 自动注入的，不当作用户输入，也不拿来做标题。
  - 标题优先用 `UserPromptSubmit` 里的 `session_title`，其次用桌面 App 元数据，最后用首条提示词。
  - `Notification` 且 `notification_type=permission_prompt` 时，会话状态标为"等待你处理"（needs_input）。
- **轮次标识**：Claude 没有 `turn_id`，改用 `turn_key = prompt_id + ':' + 序号`。每次 `Stop` 被 block 续写，序号加 1，用来把看板投递的那一段和原来那一轮区分开。
- 状态推进：
  - `UserPromptSubmit` → running。
  - `Stop`（没有被我们 block）→ completed，标记未读并触发飞书提醒。
  - `SessionEnd` → 关闭待命状态。
- 桌面 App 自己注入的工具调用（如 `mcp__ccd_*`）只作为观测记录，不展示为用户动作。

### 4.4 会话发现与记录解析 `scripts/claude_sessions.py`

- **发现**：扫描 `~/.claude/projects/*/*.jsonl`，按修改时间增量处理；钩子事件到达时立即登记。默认只收录"装好钩子之后有过活动"的会话，和 Codex 现有的观察边界一致。
- **解析**：
  - `type=user/assistant` 的 `message.content` 块：text、image（base64）、tool_use 摘要。
  - `isMeta` 的 "Stop hook feedback" 如果带看板标记 `【看板追问】`，渲染成"看板发起的用户消息"；其他 meta 消息隐藏。
  - 用量：assistant 消息里的 `message.usage` 和 `message.model`。
  - 跳过 `isSidechain` 子代理消息和 `api-request*` 等内部记录行。
- **元数据（可选，决策 D4）**：只读 `claude-code-sessions/**/local_*.json`，用 `cliSessionId` 关联，补充标题、`isArchived`、`completedTurns`。解析失败时静默降级为"首条提示词作为标题"。
- 图片读取复用 `inline_images.py` 现有的大小限制和格式白名单。

### 4.5 追问投递

**队列**：看板接收追问 → `session_hosts.enqueue()`，状态 queued。前端显示"已排队，等待原会话接收"。

**认领时机**（每个会话同时只有一条追问处于投递或执行中，沿用现有唯一索引）：

1. **会话运行中**：这一轮快结束时，`Stop` 钩子 `claim()` 拿到追问，返回 `block`，reason 为 `【看板追问】\n<正文>`；状态变为 delivered。
   - 下一次 `Stop`（`stop_hook_active=true`）表示续写的那一段执行完了 → completed，回写 `last_assistant_message`。
2. **待命窗口**（决策 D1）：`Stop` 时如果没有排队的追问，而这个会话开了"待命"，钩子就挂起等待，最长等 W 分钟。
   - 期间看板显示"待命中，可追问"；有追问到达，立即按第 1 条投递。
   - 等到超时就正常结束。
   - 代价：待命期间桌面 App 里这一轮显示"仍在运行"（转圈加计时）。
   - 你在 App 里点"停止"或直接输入新消息，钩子会收到 SIGTERM，待命立即结束（S5 实测）。钩子要处理这个信号：只有在**即将输出 block 的那一刻**才认领追问，收到 SIGTERM 时追问仍留在队列里，保证不会出现"已认领但没送达"的状态。
3. **会话已空闲**：钩子不会再触发。看板把这条追问标为"等待原会话下一次活动"，并给出两个选项：
   - 在本机打开 App 中的这个会话：`claude://code/continue?session=local_<id>`，S6 已验证可以跳转。`local_…` ID 来自桌面 App 元数据（D4）；只在本机浏览器访问看板时提供这个按钮，远程访问时不显示。
   - 提示改用官方 Remote Control。
   - **不自动叫醒、不另起执行器。**
   - 你在 App 里发出下一条消息时（`UserPromptSubmit`），用 `additionalContext` 把排队的追问一并带上，和 TRAE 的行为一致。是否开启见决策 D2。

**防重复**：沿用 `client_request_id` 去重和"投递不确定时不重发"。如果钩子返回之后宿主没有产生续写（下一次事件里看不到对应 `prompt_id` 的推进），标记为 uncertain，等你人工核对。

**确认需求开关**：看板发起的追问走 `Stop` 而不是 `UserPromptSubmit`，所以 `bind_board_turn` 改为在 `claim()` 时绑定 `turn_key`。复述那一段里 `PreToolUse` 拒绝调用工具的逻辑不变。

### 4.6 远程审批与远程作答（"外出模式"）

实测证明，钩子的放行会**完全绕过** App 自己的弹窗，所以必须由你**按会话主动开启**，默认关闭：

- **关闭时**：`PermissionRequest` 和 `AskUserQuestion` 钩子立即返回空结果，App 照常弹窗，没有任何延迟。
- **开启时**：
  - 钩子把请求写入 `host_pending`（工具名、输入摘要、`permission_suggestions`、提问内容），长轮询等待看板给出决定。
  - 等待超时（如 10 分钟）就返回空结果，交还给 App 弹窗。
  - 看板里只提供"放行一次 / 拒绝"，**不提供** `updatedPermissions`（即"始终允许"之类的持久规则），避免从远程永久改动你的权限设置。
  - 提问：看板展示问题和选项，你选好后通过 `updatedInput.answers` 回填。多选用逗号分隔的字符串，"其他"直接填自由文本（S7 实测）。
  - 计划审批：Plan 模式下 `ExitPlanMode` 也走 `PermissionRequest`，看板展示计划正文，可以批准或拒绝；批准按 D3 的规则，视为"远程放行"。
  - App 不需要询问时（例如 Accept edits 模式下的编辑），钩子根本不会触发，外出模式也不会多做什么。
- 每次远程决定都写审计日志（时间、来源是本机还是远程、会话、工具、决定）。

### 4.7 前端（`assets/dashboard.html`）

- 会话卡片加 Claude 标识。中断、新建、模型、思考深度这几个控件，对 Claude 会话隐藏或置灰并说明原因。
- 新增状态文案：已排队、待命中、等待原会话、投递不确定。
- 每个会话新增两个开关：**待命**（时长）和**外出模式**（远程审批和作答）。
- 新增待决事项面板：审批卡片、提问卡片，手机宽度可用。

### 4.8 安装、升级、卸载（`project_install.py` / `project_lifecycle.py`）

- 生成本地插件市场 `~/.codex/session-board-ui/claude-marketplace/`（或按决策 D5 选择的目录），然后执行 `claude plugin marketplace add` 和 `claude plugin install session-board-claude@session-board-local`。
- 安装报告记录插件版本，用于回滚。卸载只移除本项目的插件和市场，保留数据。
- **不修改** `~/.claude/settings.json` 里的其他配置。如果你的用户级设置里有同名钩子，安装时报告冲突并停止。
- 预检：`claude --version` 不低于 2.1.319；检测桌面 App 是否存在。

### 4.9 文档

- 更新 `AGENTS.md`、`README.md`、`MIGRATION.md`：
  - 新增 Claude 宿主及其边界。
  - 写明数据目录（决策 D5）。
  - 写明"禁止以 `claude -p --resume` 等方式接管原会话"。
  - "网站验证优先使用 Codex 内置浏览器"改为"宿主自带的内置浏览器"。

## 5. 状态机（Claude 追问）

```
queued ──Stop 认领──► delivered ──续写段 PreToolUse/输出──► started ──下次 Stop──► completed
   │                      └──宿主无推进/超时──► uncertain（人工核对，不重发）
   ├──会话空闲──► waiting_session ──下次 UserPromptSubmit / Stop──► delivered
   └──用户取消──► cancelled
```

## 6. 安全

- 钩子入口只接受本机请求，并校验 `X-Board-Token` 和 `Origin` 为空（沿用 `read_plugin_json`）。
- 远程网关现在是"个人链接里的 16 位令牌加 Cookie"，属于单一凭据。外出模式下，**远程审批相当于远程执行代码**，所以按决策 D3：
  - 远程默认只开放"拒绝"和"作答"。
  - "远程放行"开关只接受本机来源（`Origin` 为 `http://127.0.0.1:50544`）的请求才能打开；网关转发来的请求一律拒绝修改这个开关。
  - 一次性 PIN 留作后续增强。
- 钩子返回的内容只来自看板自己的队列和决定，绝不转发会话内容里的指令。

## 7. 分期与工时（单人估算）

| 阶段 | 内容 | 工时 |
|---|---|---|
| P0 补充实验 | S4–S7（见第 9 节） | 已完成 |
| P1 观测 | 插件、钩子分发、会话发现与解析、前端标识、单元测试 | 3–4 天 |
| P2 追问 | 队列认领、待命窗口、空闲处理、确认需求开关适配 | 3 天 |
| P3 外出模式 | 待决事项表、长轮询、审批与提问界面、审计日志 | 3 天 |
| P4 安装与文档 | 安装/升级/卸载/回滚、文档、AGENTS.md | 2 天 |
| P5 真机验收 | 桌面 App 和命令行逐项验收 | 1 天 |

合计约 **12–14 个工作日**。

**P1 完成情况（2026-11-10）**：
- 新增 `claude_hook_dispatch.py`（钩子规范化，仅观测）、`claude_sessions.py`（会话记录解析、图片、本轮用量、桌面元数据）、`claude_hook.py` 和插件 `plugins/session-board-claude/`。
- `server.py`：新增 `/internal/claude-hooks`；Claude 会话的消息和图片从原会话记录读取；只对 Codex 生效的后台任务（宿主核对、App Server 元数据）跳过 Claude 会话；追问、终止、审批、提问、上传对 Claude 会话返回 409 并说明原因。
- 前端：Claude 标识、"等待你处理"状态、本机访问时显示"在 Claude 中打开"。
- 测试：新增 17 个用例，全量 173 个 Python 用例和 3 个 Node 用例通过；另用临时端口的看板读入真实会话 `e1c1924a`，确认标题、用量、看板追问标记和深链接都正确。
- 还没做：插件安装（P4）。在那之前，真实的 Claude 会话不会自动上报到看板。（已在 P4 完成）

**P2 / P3 完成情况（2026-11-10）**：
- `claude_followups.py`：追问队列（sqlite，与 TRAE 同库独立表 `claude_requests`）、等待票据（待命、远程审批、远程作答）、每会话偏好（待命时长、外出模式、允许远程放行）。
- 投递：只有原会话自己的 Stop 钩子认领追问并返回 `block`；下一次 Stop 带 `stop_hook_active` 才记为完成，其他情况记为"投递不确定"，不重发。追问在"即将交给宿主"的那一刻才认领；钩子被"停止"或新输入终止时，子进程随之被杀，追问留在队列里。
- 钩子客户端只给 Stop、PermissionRequest、`AskUserQuestion` 的 PreToolUse 长时限（约 62 分钟），其余事件仍是 8 秒；插件升到 1.1.0。
- 外出模式与远程放行：沿用已部署网关允许的接口（followup / approval / questions / confirmation），服务器无需改动。"允许远程放行"只接受本机浏览器请求，依据是网关从不转发 `User-Agent`，由 `GatewayContractTests` 固定这一约定。
- "先确认需求"对 Claude 生效：复述那一段里工具调用被拒绝，确认后再排队执行原需求。
- 飞书提醒：文案按宿主区分（Claude / TRAE / Codex），链接直达该会话（`?task=`）。
- 验收：新增 17 个用例；本机用真实 `claude -p` 会话验证了运行中排队投递、待命期间远程追问立即送达（随后再次待命，关闭待命后会话立即结束）、外出模式下远程放行被拒而本机放行生效。每个阶段结束都可以单独交付：P1 完成后看板就能"只看"Claude 会话。

## 8. 测试与验收

- **单元测试**：用样例会话记录（脱敏后放到 `tests/fixtures/claude/`）测解析；用模拟钩子事件测状态机、去重、uncertain 判定、超时回退、外出模式开关。
- **隔离测试**：仿照 `test_trae_install_isolation.py`，确认安装和卸载不碰其他插件和用户设置。
- **真机验收清单**（桌面 App 和命令行各做一遍）：
  1. 运行中排队的追问在这一轮结束时投递，只投递一次。
  2. 待命窗口内的追问被投递；超时后会话正常结束。
  3. 空闲会话的追问不会自动发出，界面提示正确。
  4. 外出模式关闭时，App 照常弹窗，没有延迟。
  5. 外出模式开启时，远程放行、拒绝、作答都生效；超时后回退到 App 弹窗。
  6. 看板服务停止时，原会话完全不受影响。
  7. 卸载后钩子失效，数据保留。

## 9. 补充实验结果

| 编号 | 问题 | 结果 |
|---|---|---|
| S4 | 用户级插件里的钩子能否在桌面 App 会话中生效 | ✅ 生效，而且对已在运行的会话也立即生效 |
| S5 | 钩子挂起多久、点"停止"能否中断 | ✅ 挂起期间投递成功；点"停止"后钩子收到 SIGTERM，会话正常。挂起 150 秒的那次在第 42 秒被结束（看时间是你准备发下一条时，推测是新输入或点停止导致），900 秒那次在第 29 秒被"停止"结束。完整跑满长时间挂起没有单独测，实施时在 P2 补一个 15 分钟用例 |
| S6 | `claude://code/continue?session=local_<id>` 能否定位到指定会话 | 参数必须是桌面 App 自己的 `local_…` ID（不是 `cliSessionId`），由 App 的"入口"开关控制。✅ 本机执行 `open` 后，桌面 App 跳转到了指定会话 |
| S7 | 多选和自由文本作答、不同权限模式、子代理识别 | ✅ 详见第 2 节 |

## 10. 已定决策（2026-11-10 按推荐确认）

| # | 决策 | 结论 |
|---|---|---|
| D1 | 待命窗口 | 提供，按会话开启，默认 15 分钟，上限 60 分钟 |
| D2 | 空闲会话的追问，是否在你下次于 App 输入时自动附带 | 不附带，只提示（避免你在 App 里的输入被混入看板内容） |
| D3 | 远程放行的安全措施 | 远程默认只开放拒绝和作答。"远程放行"只能在**本机看板**上按会话开启（远程无法开启这个开关）；一次性 PIN 作为后续增强，本期不做 |
| D4 | 是否读取桌面 App 的私有元数据 | 读，失败时自动降级。S7 发现钩子自带 `session_title`，私有元数据退为补充（归档状态、`local_…` ID 用于深链接） |
| D5 | Claude 相关数据目录 | 沿用 `~/.codex/session-board-ui`，同时更新 AGENTS.md 的说明 |
| D6 | 钩子安装范围 | 用户级插件（对所有项目生效），可以按项目排除 |
| D7 | `spikes/claude-host/` 是否保留在仓库 | 保留作为证据，`log/` 和 `control.json` 不提交 |
