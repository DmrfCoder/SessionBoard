# 各端审批接入的技术验证（M0-3）

> 日期：2026-11-21　｜　任务：M0-3　｜　依据：`docs/execution/decisions.md` D7、`docs/product-release-plan.md` 4.4 节
>
> 验证环境：Claude Code 2.1.330（模型 `claude-haiku-5-5`）、Codex CLI / app-server 0.167.0-alpha.3.2（模型 `gpt-6-luna`，effort `low`）、Antigravity CLI `agy` 1.5.14（模型 `gemini-3.8-flash-low`）、macOS。
>
> 本文所说「看板回合」指看板发起的回合（追问、新建）。按 D7，桌面 App 自己发起的回合仍由 App 自己的权限设置管，不在本文三档范围内。

## 结论表

「可行」= 有官方机制，已在本机实测关键路径；「可行但有限制」= 能做，但语义、可靠性或验证程度有明确缺口；「不可行」= 没有可用的官方途径。

| 端 | `ask`（每次询问） | `auto_edit`（自动放行编辑） | `turbo`（完全免授权） |
|---|---|---|---|
| Codex App | 可行但有限制：`approvalPolicy: untrusted` 让命令和补丁都发审批请求，看板经 app-server 答复，挂起 15 分钟后答复仍有效（实测）；但该取值在官方文档里已标为「退役」，随时可能被移除；拒绝时不能附说明 | 可行但有限制：Codex 没有「只放行编辑」的原生档，需看板对工作区内的 `fileChange` 请求自动答 `accept`、命令转人工；模型用 shell 写文件时会被当成命令来问 | 可行：`never` + `danger-full-access`（现状） |
| Codex 命令行 | 同 Codex App（两者都由看板自己的 app-server 进程跑回合，机制相同） | 同 Codex App | 可行：同上 |
| Claude App | 可行：`--permission-mode default` + 流式控制协议（`--permission-prompt-tool stdio`），`can_use_tool` 挂起 15 分钟后答复仍有效，可附拒绝说明（实测） | 可行：`--permission-mode acceptEdits` 的原生语义正好对应（实测） | 可行：`bypassPermissions`（现状） |
| Claude Code 命令行 | 可行：同 Claude App（续写方式不同，但都是看板拉起 `claude -p`，实测分叉续写下协议照常工作） | 可行：同上 | 可行：同上 |
| Antigravity App（原会话直连） | 可行但有限制：回合在桌面 App 的原会话里执行，App 自己的审批弹窗外部无法观测和答复；唯一的外接点是 `PreToolUse` 钩子在 App 里挂起等看板决定，本任务未在 App 上实测 | 可行但有限制：同左，由钩子按工具类型决定放行编辑、命令挂起等人 | 可行但有限制：要么沿用 App 自身权限设置（现状），要么由钩子对所有调用返回 `auto_approve`（未实测） |
| Antigravity 命令行（`agy`） | 可行：改用 `agy acp`，权限请求以 ACP 标准的 `session/request_permission` 发给看板，挂起 15 分钟、拒绝、取消均实测通过；现用的 `agy -p` 无法外接（需要确认的操作被软拒绝）。拒绝时不能附说明，也没有「本会话不再询问」选项 | 可行：ACP 的 `accept-edits` 会话模式，工作区内写文件不再询问（实测）；cwd 必须传真实路径，符号链接路径下写文件仍会询问（实测） | 可行：`agy acp --dangerously-skip-permissions`（实测不再询问），或保留现在的 `agy -p --dangerously-skip-permissions` |
| TRAE | 不可行：TRAE 没有官方命令行，看板不发起执行，追问在 IDE 原对话里跑，审批由 IDE 自己的界面处理，看板没有截获和答复的接口 | 不可行：同左 | 不可行：同左（档位由 TRAE 自己的设置决定） |

三家共有的限制：看板进程重启时，正在挂起的审批都会失效（宿主把它当作拒绝或中断，操作不会执行），只能在原会话上重新发起一轮；只有 Claude 的 `PreToolUse` `defer` 能真正跨重启保留。

一句话总结：Claude 两端三档都能做，接入成本最低；Codex 两端三档都能做，但 `ask` 依赖一个官方已标为退役的取值，`auto_edit` 要看板自己实现；Antigravity 命令行要从 `agy -p` 换成 `agy acp` 才能做 `ask` / `auto_edit`；Antigravity App 原会话直连只能靠钩子，验证不足；TRAE 不提供档位。

## 1. 看板里现有的审批代码（现状）

读代码得到的结论，没有改动：

- **Claude**：`plugins/session-board-claude/hooks/hooks.json` 注册了 `PermissionRequest`（`timeout: 10`），客户端 `claude_hook_client.py` 的等待预算是 8 秒（只有 `AskUserQuestion` 的 `PreToolUse` 有 62 分钟）。`server.py` 的 `claude_decide` 对 `PermissionRequest` 不开票据，直接返回空结果，交还宿主处理。`claude_waits` 里 `'permission'` 类票据现在没有任何代码会打开，`handle_claude_approval`、`claude_unanswered_output('permission')` 等是旧「外出模式」（`docs/claude-host-plan.md` 4.6 节）留下的死路径。单元测试 `test_desktop_ignores_approvals_and_questions_while_cli_runner_routes_questions_to_root` 固定了「桌面会话不再接审批」的行为。README 也写明「不拦截本机权限弹窗」。
- **看板拉起的 Claude 回合**：`cli_turn_runner.build_claude_command` 固定 `--permission-mode bypassPermissions`，`CliTurnRunner` 用 `stdin=DEVNULL` 和文本输入启动，没有权限宿主。官方文档说 `-p` 下只有存在权限宿主时才提供 `AskUserQuestion`（本任务只看到有 stdio 宿主时它出现在工具列表里，没有核对无宿主时的列表），所以看板现有的「CLI 回合问题卡」（`PreToolUse` 钩子拦截 `AskUserQuestion`）在现有回合里可能根本不会触发，建议 M0-2 核对。
- **Codex**：`app_server_bridge.AppServerBridge` 在 `thread/start`、`thread/resume`、`thread/fork`、`turn/start` 上固定 `approvalPolicy: "never"` + `danger-full-access`，收到四种审批方法一律自动答 `{"decision": "accept"}`（只读复述轮次答 `"deny"`）。`server.py` 的 `handle_approval` 等待 `status == 'needs_approval'`，但没有任何代码设置这个状态；前端的审批卡（`#approval`）因此不会出现。`AppNativeBridge` 在 `server.py` 里只剩一处 `isinstance` 判断，已不再实例化：Codex 的 App 来源和命令行来源会话都由看板自己的 app-server 进程续写（`thread/resume`，遇到 active writer 冲突时 `thread/fork`）。
- **Antigravity**：`antigravity_decide` 对 `PreToolUse` 默认返回 `{"decision": "allow"}`，看板上传目录的读取返回 `{"decision": "auto_approve"}`，CLI 回合的 `ask_question` 开问题票据挂起（客户端预算 62 分钟）。`antigravity_waits` 的 `'permission'` 票据同样没有代码打开，`handle_antigravity_approval` 是死路径。`cli_turn_runner.build_antigravity_command` 固定 `--dangerously-skip-permissions`。App 原会话直连通道（`antigravity_app_sidecar.py`）只调用 `agentapi send-message` / `new-conversation`，拿不到任何审批信息。

## 2. Claude（App 与命令行）

看板对 Claude 会话的续写都是拉起 `claude -p`：命令行来源和看板新建的会话 `--resume`，App 来源的会话 `--resume <原会话> --fork-session --session-id <新ID>`（见 `launch_cli_followup_spec`）。下面的机制对两种续写方式都适用，C3 实测了分叉续写。

### 2.1 机制

把权限请求交给外部程序的途径有四种，其中 a、c、d 在 `-p` 下实测生效，b 只有文档依据：

| 途径 | 怎么接 | `-p` 下是否生效 | 适合看板吗 |
|---|---|---|---|
| a. 流式控制协议（Agent SDK `canUseTool` 的底层） | `--input-format stream-json --output-format stream-json --verbose --permission-prompt-tool stdio`，CLI 在 stdout 发 `control_request`（`subtype: can_use_tool`），等 stdin 上的 `control_response` | 是（C1–C5 实测） | **推荐**。看板本来就在解析 stream-json，只是要把 stdin 从 `DEVNULL` 改成管道 |
| b. `--permission-prompt-tool <MCP 工具>` | 指向一个 MCP 工具，由它返回决定 | 是（官方文档；本任务未实测） | 不如 a：要多维护一个 MCP 服务，等待期间是一个挂起的 MCP 调用 |
| c. `PermissionRequest` 钩子 | 钩子挂起，返回 `decision.behavior` | 是（C6 实测：纯 `-p`、没有权限宿主时挂起约 98 秒后放行，命令照常执行） | 可作备选，上限取决于钩子 `timeout`（默认 600 秒，可配置） |
| d. `PreToolUse` 钩子 | `permissionDecision`：`allow` / `deny` / `ask` / `defer` | 是；`defer` 只在 `-p` 下有效（C7、C8 实测） | `defer` 是唯一能跨进程退出、跨看板重启保留挂起审批的办法，见 2.6 |

`--permission-mode` 的取值以 `claude --help` 为准：`acceptEdits`、`auto`、`bypassPermissions`、`manual`、`dontAsk`、`plan`。`manual` 是 `default` 的别名（官方文档：「CLI accepts `manual` as an alias for `default`」）。v2.1.302 起 `-p` 不指定模式时就是 `default`，需要审批的调用在没有权限宿主时被拒绝。各取值在 `-p` 下：

| 取值 | 行为 |
|---|---|
| `default` / `manual` | 不按模式自动放行；需要审批的调用交给权限宿主（a/b），没有宿主就拒绝 |
| `acceptEdits` | 工作目录（含 `--add-dir`）内的 Edit / Write / NotebookEdit，以及 `mkdir`、`touch`、`rm`、`rmdir`、`mv`、`cp`、`sed` 自动放行；工作区外、受保护路径（`.git`、`.claude` 等）、关键路径删除、其他命令仍走审批 |
| `plan` | 只规划；编辑一律交给宿主，部分命令交给自动模式分类器 |
| `dontAsk` | 凡是需要询问的一律拒绝，不调用宿主 |
| `auto` | 模型分类器代为批准或拒绝；只对部分模型可用 |
| `bypassPermissions` | 全部放行，但「任何模式都不自动放行的操作」（显式 ask 规则、`AskUserQuestion`、关键路径删除等）仍交给宿主 |

另有 `--permission-prompts host|none`：`none` 表示即使有宿主也不问、直接拒绝。

### 2.2 信息量

`can_use_tool` 请求的实测样例（C1，去掉无关字段）：

```json
{"type": "control_request", "request_id": "61c82bc1-fe73-47c7-969f-f5da7c9916af",
 "request": {"subtype": "can_use_tool", "tool_name": "Bash", "display_name": "Bash",
   "input": {"command": "python3 -c \"print(42)\"", "description": "Run python3 to print 42"},
   "description": "Run python3 to print 42",
   "permission_suggestions": [{"type": "addRules", "behavior": "allow", "destination": "localSettings",
                               "rules": [{"toolName": "Bash", "ruleContent": "python3 -c \"print(42)\""}]}],
   "decision_reason": "This command requires approval", "decision_reason_type": "other",
   "tool_use_id": "toolu_01NZ55S9Gxj5bZNQfkRUgomn"}}
```

写文件的请求（C3）：`tool_name: "Write"`，`input` 里是 `file_path` 和完整 `content`（Edit 是 `old_string` / `new_string`），`permission_suggestions` 是 `[{"type": "setMode", "mode": "acceptEdits", "destination": "session"}]`。

足够做判断：命令全文、模型写的说明、文件路径和改动内容都有。风险说明有 `decision_reason` / `decision_reason_type`（二进制内嵌的 schema 里还有 `blocked_path`、`title`、`classifier_approvable`、`agent_id` 等可选字段，按情况出现）。`decision_reason` 可能带 ANSI 转义，展示前要清洗（schema 注释原话）。

`PermissionRequest` 钩子收到的负载（C6）：`session_id`、`transcript_path`、`cwd`、`prompt_id`、`permission_mode`、`tool_name`、`tool_input`、`permission_suggestions`，没有 `tool_use_id`。

### 2.3 等待

- 流式控制协议：C1 挂起 900 秒后答复 `allow`，命令照常执行并得出最终回答。期间 CLI 没有发任何 `keep_alive` 帧，也没有超时。官方文档：「The callback can stay pending indefinitely. Execution remains paused until your callback returns.」等待期间进程存活、几乎不占 CPU，模型没有在生成（上一次 API 请求已经结束于 `tool_use`），不计费；恢复后的下一次请求会因提示缓存过期多付一点缓存写入。
- `PermissionRequest` 钩子：受钩子 `timeout` 限制（默认 600 秒，可在钩子配置里调大）。看板插件现在给它配的是 10 秒。
- `PreToolUse` 的 `defer`：没有超时（文档：「There is no timeout or retry limit」），会话在磁盘上保留到 `cleanupPeriodDays`（默认 30 天）。

### 2.4 答复

`control_response` 的格式（实测）：

```json
{"type": "control_response",
 "response": {"subtype": "success", "request_id": "<同请求>",
   "response": {"behavior": "allow", "updatedInput": {"command": "python3 -c \"print(42)\""}}}}
```

| 用户的决定 | 答复体 | 实测 |
|---|---|---|
| 批准 | `{"behavior": "allow", "updatedInput": <原 input>}` | C1 |
| 拒绝 | `{"behavior": "deny", "message": "..."}` | C2 |
| 拒绝并附说明 | 同上，`message` 就是给模型看的说明 | C2：模型读到说明后结束本轮并在回复里解释 |
| 拒绝并停止 | `{"behavior": "deny", "message": "...", "interrupt": true}` | schema 有，未实测；也可改发 `interrupt` 控制请求（C4） |
| 本会话内同类不再询问 | `allow` 加 `"updatedPermissions": <请求里的 permission_suggestions，destination 改成 "session">` | C3：写文件的建议是 `setMode acceptEdits`，回传后整个进程切到 `acceptEdits`，第二个文件不再询问；命令的建议是 `addRules Bash(<命令>)` |

拒绝后回合继续：CLI 把拒绝写成工具结果交给模型，模型自行决定下一步（C2 里它停下来解释原因）。`result` 消息的 `permission_denials` 列出被拒绝的调用。

注意「本会话」的范围：`destination: "session"` 只在这个 CLI 进程里有效，而看板每一轮都新起一个 `claude -p`。要让「本会话不再询问」跨轮次生效，看板需要自己保存这些规则，下一轮通过 `--settings '{"permissions":{"allow":[...]}}'` 或 `--allowedTools` 带上（写文件那条建议对应的是下一轮直接用 `acceptEdits`）。请求里建议的 `destination` 默认是 `localSettings`（会写进项目的 `.claude/settings.local.json`），看板应改写成 `session`，不替用户改设置文件。

### 2.5 三档映射

| 档位 | 参数 |
|---|---|
| `ask` | `--permission-mode default` + `--input-format stream-json` + `--permission-prompt-tool stdio` |
| `auto_edit` | `--permission-mode acceptEdits` + 同上。语义边界：工作目录和 `--add-dir` 内的文件编辑与 `mkdir/touch/rm/rmdir/mv/cp/sed` 自动通过；其余命令、工作区外路径、受保护路径、关键路径删除仍询问。C2 里模型把建文件和跑命令合成了一条 `printf 'hi' > a.txt && ... && python3 ...`，因为含 python3 整条都被询问，这是预期行为 |
| `turbo` | `--permission-mode bypassPermissions`（现状）。建议同样带上 stdio 宿主：`AskUserQuestion` 和关键路径删除在这个模式下仍会发 `can_use_tool`，有宿主才能把它们变成看板上的问题卡和审批卡，否则被拒绝 |

### 2.6 中断与恢复

- **用户点「停止」**：看板发 `{"type": "control_request", "request_id": "...", "request": {"subtype": "interrupt"}}`。C4 实测：CLI 立即对挂起的请求发 `control_cancel_request`，回 `{"still_queued": []}`，写入一条「用户拒绝」的工具结果和 `[Request interrupted by user for tool use]`，输出 `result`（`subtype: error_during_execution`、`stop_reason: tool_use`），进程继续等待下一条输入。这比现在 `CliTurnRunner.interrupt` 逐级发 SIGINT / SIGTERM / SIGKILL 干净，会话可以照常续写。
- **看板进程重启**：C5 实测：看板一侧的进程直接退出后，claude 子进程不会被一起杀掉（`CliTurnRunner` 用了 `start_new_session=True`，现状也是这样）。0.6 秒后挂起的请求以 `Tool permission request failed: AbortError: Tool permission stream closed before response received` 失败，按拒绝处理；模型重试了一次（立即以 `Stream closed` 失败），约 5 秒后给出「没能运行」的说明，进程随即退出。命令没有执行，但这次审批无法恢复，看板重启后只能在原会话上发起新一轮，让模型重新申请。这次回合里模型在没人看着的情况下多发了两次 API 请求。
- **能跨重启的办法**：`PreToolUse` 钩子返回 `defer`。C7 实测：`claude -p` 正常退出（rc 0），`result` 里 `stop_reason` / `terminal_reason` 为 `tool_deferred`，`deferred_tool_use` 给出 `{id, name, input}`；C8 写入决定后用 `claude -p --resume <会话ID>`（不带提示词、stdin 为空）恢复，同一个 `tool_use_id` 重新触发 `PreToolUse`，钩子返回 `allow`，命令执行并得出最终回答。限制（官方文档）：一次只能挂一个工具调用（并行多个时 `defer` 被忽略）；恢复时必须重新传 `--permission-mode`；恢复时如果带了提示词，挂起的调用就不执行了。在这个方案下，挂起期间根本没有进程，「停止」就是看板关闭票据；用户之后再追问时带着提示词恢复，挂起的调用自然作废；「拒绝」则是让钩子在恢复时返回 `deny`。

### 2.7 来源差异

App 来源（分叉续写）和命令行来源（直接续写）在协议层没有差别：C3 用 `--resume <源> --fork-session --session-id <新>` 加 stdio 宿主，权限请求、规则回传都正常。差别只在桌面 App 自己发起的回合：那些回合由 App 的权限设置和 App 界面处理，按 D7 不在三档范围内；现有插件的 `PermissionRequest` 钩子 10 秒内放手，不影响 App。

另外，看板拉起的回合里看板插件仍然加载（生产环境没有禁用它）。插件的 `PermissionRequest` 钩子会和 stdio 宿主同时运行，文档规定「谁先给出决定用谁的」；插件钩子对 CLI 回合不给决定，所以不冲突。接入时要保证插件钩子对看板回合永远不返回决定。

### 2.8 结论

三档都能提供。推荐方案：`CliTurnRunner` 改用流式输入和 stdio 权限宿主，`can_use_tool` 映射成审批票据；「停止」改发 `interrupt` 控制请求；「本会话不再询问」由看板保存规则、下一轮带上。工作量约 3–4 天（含测试）。跨看板重启保留挂起审批（`defer` 方案）作为第二阶段，约 2 天。

## 3. Codex（App 与命令行）

看板对两种来源都用自己拉起的 `codex app-server --listen stdio://` 续写，审批请求只发给拉起它的这个连接，桌面 App 看不到。

### 3.1 机制

权威定义来自 `codex app-server generate-json-schema --experimental` 和 `generate-ts --experimental` 的导出。服务端发给客户端、需要答复的请求有：

| 方法 | 用途 |
|---|---|
| `item/commandExecution/requestApproval` | 执行命令（含沙箱提权、联网）前请求批准 |
| `item/fileChange/requestApproval` | 应用补丁前请求批准 |
| `item/permissions/requestApproval` | 模型申请额外权限（文件系统 / 网络）配置档 |
| `item/tool/requestUserInput` | 结构化提问（看板已接） |
| `mcpServer/elicitation/request` | MCP 服务向用户索取输入 |
| `execCommandApproval` / `applyPatchApproval` | 旧版（v1）审批，答复用 `ReviewDecision`（`approved` / `approved_for_session` / `denied` / `abort` 等） |

是否发请求由线程和回合上的 `approvalPolicy` 与沙箱共同决定，两者在 `thread/start`、`thread/resume`、`thread/fork`、`turn/start` 上都能传，`turn/start` 上的值对本轮及之后生效：

- `approvalPolicy`（`AskForApproval`）：`untrusted` | `on-request` | `{"granular": {sandbox_approval, rules, skill_approval, request_permissions, mcp_elicitations}}` | `never`。
- `sandbox`：`read-only` | `workspace-write` | `danger-full-access`；回合上的 `sandboxPolicy` 是对应的对象形式。另有 `permissions`（命名的权限配置档，`permissionProfile/list` 返回 `:read-only`、`:workspace`、`:danger-full-access`）。
- `approvalsReviewer`：`user`（默认）| `auto_review` | `guardian_subagent`。

零调用探测（`thread/start` 加 `ephemeral: true`）确认 4 种策略 × 3 种沙箱的 12 个组合这个版本都接受。实测各组合的行为：

| 组合 | 实测行为 |
|---|---|
| `untrusted` + `read-only` | 连 `python3 -c "print(42)"` 这种沙箱内能跑的命令也问（X2） |
| `untrusted` + `workspace-write` | 工作区内的 `apply_patch` 也问（X3），`ls && cat a.txt` 这种只读命令也问（X8） |
| `on-request` + `read-only` | `pwd && ls -la` 直接跑；模型用 shell 写文件时申请提权并附上自己写的理由（X1） |
| `on-request` + `workspace-write` | 工作区内改文件、沙箱内跑命令全部不问（X7）；官方文档：只有改工作区外的文件或需要联网的命令才问 |
| `never` + `danger-full-access` | 现状，什么都不问 |

注意：官方文档（learn.chatgpt.com 的 agent-approvals-security）称 Codex 和 ChatGPT Work「不再支持」`approval_policy = "untrusted"`，`config.toml` 里写它甚至会导致无法启动；保留严格命令审批的替代写法是项目级 `trust_level = "untrusted"`。0.167 的 app-server 在协议参数里仍接受并执行 `untrusted`，但它随时可能被移除，这是 Codex `ask` 档最大的风险。

### 3.2 信息量

命令审批（X2，去掉无关字段）：

```json
{"id": 0, "method": "item/commandExecution/requestApproval",
 "params": {"kind": "command", "threadId": "01a201c0-cfcc-…", "turnId": "01a201c0-d0ae-…",
   "itemId": "exec-77a66f9f-…", "startedAtMs": 1795325750648, "environmentId": "local",
   "command": "/bin/zsh -lc 'python3 -c \"print(42)\"'", "cwd": "/…/codex-x2",
   "commandActions": [{"type": "unknown", "command": "python3 -c \"print(42)\""}],
   "proposedExecpolicyAmendment": ["python3", "-c", "print(42)"],
   "availableDecisions": ["accept", {"acceptWithExecpolicyAmendment": {"execpolicy_amendment": ["python3", "-c", "print(42)"]}}, "cancel"]}}
```

X1 的提权请求还带 `"reason": "允许我在当前目录创建 a.txt 并写入 hi 吗？"`（模型自己写的）。X8 里 `commandActions` 被解析成 `[{"type": "listFiles", "command": "ls"}, {"type": "read", "command": "cat a.txt", "path": "…/a.txt"}]`，看板可以据此判断是否纯只读。联网请求会带 `networkApprovalContext`（`host`、`protocol`），schema 有，未实测。

补丁审批（X3）本身**不带改动内容**：

```json
{"id": 0, "method": "item/fileChange/requestApproval",
 "params": {"threadId": "…", "turnId": "…", "itemId": "exec-505ebe88-…", "startedAtMs": 1795325779224,
            "reason": null, "grantRoot": null}}
```

改动在同一 `itemId` 先发出的通知里：`item/started` → `{"type": "fileChange", "changes": [{"path": "…/b.txt", "kind": {"type": "add"}, "diff": "hi\n"}], "status": "inProgress"}`。看板要按 `itemId` 把两者关联起来。

信息量足够：命令全文、工作目录、解析后的动作、路径与 diff、模型理由都有。

### 3.3 等待

X5 实测：审批请求挂起 900 秒后答 `accept`，命令照常执行（输出 42），回合正常完成，期间没有超时。等待期间服务端发了 `thread/status/changed`：`{"type": "active", "activeFlags": ["waitingOnApproval"]}`，答复后变回 `activeFlags: []`，这个状态可以直接用来在看板上显示「等待审批」。schema 的 `ReviewDecision` 里有 `timed_out`，自动审核（`approvalsReviewer: auto_review`）有超时，但用户审批的超时在文档和 schema 注释里都没有提到。等待期间回合状态是 `inProgress`，app-server 进程存活、不调用模型。

### 3.4 答复

答复就是 JSON-RPC 结果：`{"id": <请求 id>, "result": {"decision": ...}}`。

| 用户的决定 | 答复 | 实测 |
|---|---|---|
| 批准 | `"accept"` | X1、X5 |
| 拒绝 | `"decline"`：条目状态变为 `declined`，模型收到「被拒绝」后自行决定，X2 / X8 里它直接结束本轮 | X2、X8 |
| 拒绝并附说明 | 没有对应字段。可选做法：拒绝后在同一回合用 `turn/steer` 补一条说明（schema 有该方法，未实测），或在下一轮追问里说明 | — |
| 拒绝并停止 | `"cancel"`（schema 有，未实测）或 `turn/interrupt`（X4） | X4 |
| 本会话内同类不再询问 | `"acceptForSession"`：X3 里同一命令第二次直接运行。另有 `acceptWithExecpolicyAmendment`，但它会写入持久的执行策略规则，看板不应使用 | X3 |
| 额外权限 | `item/permissions/requestApproval` 答 `{"permissions": <授予的子集>, "scope": "turn" | "session"}` | 未实测 |

`availableDecisions` 每次可能不同（X1、X2、X8 都只列了 `accept`、`acceptWithExecpolicyAmendment`、`cancel`），但 `decline`、`acceptForSession` 不在列表里时服务端照样接受。看板的审批卡应以 `availableDecisions` 为准，同时允许「拒绝」。

`acceptForSession` 的「会话」是 app-server 进程里的这个线程。看板每轮新起一个 app-server，所以跨轮次也要看板自己记住：下一轮收到同类请求时由看板代答 `accept`。

### 3.5 三档映射

| 档位 | 参数 |
|---|---|
| `ask` | `approvalPolicy: "untrusted"` + `sandbox: "workspace-write"`（回合上 `sandboxPolicy: {"type": "workspaceWrite", "writableRoots": [cwd], …}`）。看板可以把 `commandActions` 全是 `read` / `listFiles` / `search` 的请求自动放行，减少打扰 |
| `auto_edit` | 同 `ask` 的参数，看板对 `item/fileChange/requestApproval` 中改动路径全在工作区内的请求自动答 `accept`，命令照常转人工。语义边界：只有走 `apply_patch` 的编辑自动通过；模型用 shell 写文件（X1 里就这样做）会被当作命令来问 |
| `turbo` | `approvalPolicy: "never"` + `sandbox: "danger-full-access"`（现状） |

备选：Codex 原生的「Auto」档 `on-request` + `workspace-write`（编辑和沙箱内命令都自动，只在越出沙箱时询问）。它比 D7 定义的 `auto_edit` 宽，如果产品上愿意，可以作为一个单独的「沙箱自动」档；不建议直接当作 `auto_edit`。

### 3.6 中断与恢复

- **用户点「停止」**：`turn/interrupt`（X4）。立即返回 `{}`，随后 `turn/completed`（`status: "interrupted"`）和 `serverRequest/resolved`（撤销挂起的审批请求）。看板现有的 `AppServerBridge.interrupt` 已经这么做。
- **看板进程重启**：X6 实测：看板一侧退出后，app-server 因 stdin 关闭随即退出，回合记为 `interrupted`，挂起的命令没有执行；重新 `thread/resume` 不会补发审批请求（只发了 token 用量、MCP 状态等通知）。挂起的审批不能恢复，只能在线程上发起新一轮，让模型重新申请。
- `serverRequest/resolved` 在任何一方结束请求时都会发（X1–X4 都看到），看板可以用它来关闭票据。

### 3.7 来源差异

没有差别：两种来源的看板回合都是看板自己的 app-server 进程在跑。App 正占用线程时看板分叉（`thread/fork`），现有代码在 `thread/fork` 上同样传策略，分叉线程上的审批行为未实测。X3 验证了在 `thread/resume` 时改变策略立即生效。看板的 Codex 插件钩子在看板回合里也会运行（X5 日志里有 `hook/started`），但它的 `PreToolUse` 只在需求复述轮次拒绝工具（`board_hook_dispatch.py`），不参与审批，不会和看板的答复竞争。

### 3.8 结论

三档都能提供，`ask` 有协议退役风险，`auto_edit` 由看板实现。推荐方案：`AppServerBridge` 去掉自动批准，按端的档位传策略；四种审批方法加 `item/permissions/requestApproval` 映射成票据，`fileChange` 按 `itemId` 合并 `item/started` 里的 diff；`auto_edit` 和只读命令的自动放行放在看板侧；跨轮次的「本会话不再询问」由看板记住。工作量约 3 天。同时要做一个版本探测：如果将来 app-server 拒绝 `untrusted`，Codex 的 `ask` 档自动降为不可选，并在健康面板说明。

## 4. Antigravity（App 原会话直连与命令行）

### 4.1 命令行通道（`agy`）

**机制。** `agy --help` 里和权限相关的只有 `--dangerously-skip-permissions`、`--mode <accept-edits|auto|plan>`、`--sandbox`、`--settings`（单次会话的设置，不保存）。没有类似 Claude `--permission-prompt-tool` 的参数，也没有在 stream-json 里外接审批的协议。二进制内嵌的更新日志写明了 `-p` 的行为：

- 1.1.3：「headless (`-p`) runs … now soft-denies such tools and prints a stderr notice naming the allow-rule needed」，即不带跳过参数时，需要确认的操作被拒绝，不会外接。
- 1.1.12：修复了 `--mode` 在 `-p` 下被忽略的问题（`accept-edits`、`plan` 生效）。
- 1.5.7：没有保存模式时，包括 `-p` 在内默认进入 Auto 模式（自动放行编辑和安全命令，不可逆操作询问；在 `-p` 下询问即拒绝）。

本机当前网络下 `agy -p` 一律被资格检查拦下（「Your current account is not eligible for Antigravity, because it is not currently available in your location」），所以上面几条无法实测，标为未验证。

**外接途径一：`agy acp`（推荐）。** 1.5.0 起 `agy acp` 以 stdio 上的 JSON-RPC 提供 Agent Client Protocol 服务：支持 `default`、`accept-edits`、`auto`、`plan` 四种会话模式，`session/resume` 恢复已有会话，每个会话单独的模型和思考深度。需要确认的操作以 ACP 标准的 `session/request_permission`（agent 发给客户端的请求）交给看板。资格检查不影响 ACP，本机实测可跑真实回合（A1–A8）。`initialize` 返回的能力：`loadSession`、`sessionCapabilities: {resume, close, load, list, additionalDirectories}`；`session/new` 返回的模式说明：

- `default`：「Ask before edits and commands, per your permission settings.」
- `accept-edits`：「Approve file edits in the workspace without asking.」
- `auto`：「Approve edits and safe commands; ask before irreversible actions.」
- `plan`：「Plan carefully before executing a task.」

**外接途径二：`PreToolUse` 钩子。** 内嵌的钩子文档给出的决定取值是 `allow` / `deny` / `ask` / `force_ask`，另有 `reason`、`permissionOverrides`（临时授权，如 `command(npm test)`）、`overwrite`（改参数）。看板插件现在给 `PreToolUse` 配了 3780 秒超时，客户端对 `ask_question` 之外的工具只给 8 秒。看板代码还用了文档没列的 `auto_approve`（读上传目录时）；1.5.x 的更新日志提到「修复 `PreToolUse` 钩子返回 `auto_approve` 绕过管理员审核」，说明 `auto_approve` 就是「批准」。而文档说 `allow` 是「自动允许」，但 A1 里看板插件的钩子确实在该会话上运行（生产看板记下了本轮的提示词和模型），对 `run_command` 默认返回 `allow`，ACP 仍然发出了权限请求，即实际行为上 `allow` 只是「不反对」。这个出入需要在实现前单独确认。钩子路径的问题是：钩子对每个工具调用都触发，看板要自己判断哪些需要问；而且要拿钩子挂住整个回合。

**信息量（A1，去掉无关字段）：**

```json
{"jsonrpc": "2.0", "id": "1", "method": "session/request_permission",
 "params": {"sessionId": "0df07c27-7f23-4619-b00b-992f15de560d",
   "toolCall": {"toolCallId": "call_4261558333168914059", "name": "run_command", "kind": "execute",
     "title": "python3 -c \"print(42)\"", "status": "pending",
     "rawInput": {"CommandLine": "python3 -c \"print(42)\"", "IsDaemon": false, "WaitMsBeforeAsync": 5000,
                  "toolSummary": "Run python print command"}},
   "options": [{"optionId": "allow", "name": "Allow", "kind": "allow_once"},
               {"optionId": "deny", "name": "Deny", "kind": "reject_once"}]}}
```

写文件（A2）：`name: "write_file"`、`kind: "edit"`、`locations: [{path}]`、`content: [{"type": "diff", "path": "…/a.txt", "newText": "hi"}]`（新文件没有 `oldText`）。命令全文、模型写的摘要、文件路径和新内容都有，够做判断；没有单独的风险说明字段。

**等待。** A3 实测：权限请求挂起 900 秒后选择允许，命令照常执行（输出 45），回合以 `end_turn` 结束，没有超时。ACP 规范没有规定超时。等待期间 `agy acp` 进程存活，工具调用处于 `status: "pending"`。

**答复。** `{"jsonrpc": "2.0", "id": "1", "result": {"outcome": {"outcome": "selected", "optionId": "allow"}}}`（`id` 原样带回，agent 发的是字符串）；取消时 `{"outcome": {"outcome": "cancelled"}}`。

| 用户的决定 | 答复 | 实测 |
|---|---|---|
| 批准 | 选 `kind: allow_once` 的选项 | A1 |
| 拒绝 | 选 `kind: reject_once` 的选项。A2：被拒的 `write_file` 和同批的 `run_command` 都以 `failed` 结束，模型没再输出文字，回合以 `end_turn` 结束 | A2 |
| 拒绝并附说明 | ACP 没有字段；只能在下一轮提示词里说明 | — |
| 拒绝并停止 | `session/cancel` 通知（A4） | A4 |
| 本会话内同类不再询问 | 实测的请求只给了 `allow_once` 和 `reject_once`，没有 `allow_always`；需要看板自己记住并代答。更新日志说交互界面里批准过的模式会在会话内记住，ACP 下是否同样记住未验证 | — |

**三档映射（ACP）。** `ask` = 会话模式 `default`；`auto_edit` = `accept-edits`；`turbo` = `agy acp --dangerously-skip-permissions`（ACP 子命令的帮助里有这个参数），或保留现在的 `agy -p --dangerously-skip-permissions`。`accept-edits` 的语义边界：工作区内的文件编辑自动通过，命令询问。A2 里 cwd 传的是 `$TMPDIR` 的未解析路径 `/var/folders/…`，Antigravity 把它规范化成 `/private/var/…` 后认为文件在工作区外，于是写文件仍然询问。看板传给 ACP 的 cwd 和 `--add-dir` 必须先 `realpath`。A7 用真实路径（`pwd -P`）作 cwd 恢复同一会话后，`accept-edits` 下 `write_file` 不再请求权限、直接完成。命令在 `accept-edits` 下仍询问是按模式说明推断的，本任务没有单独测。A8：`agy acp --dangerously-skip-permissions` 下 `run_command` 不请求权限、直接执行。

**中断与恢复。** 「停止」发 `session/cancel`（A4）：挂起的工具调用立即变为 `failed`，`session/prompt` 以 `stopReason: "cancelled"` 返回，客户端不必再答那个权限请求。看板进程重启：A5 实测，看板一侧退出后 `agy acp` 进程成为孤儿进程，几秒内自行退出；A6 再 `session/resume` 同一会话（不发提示词，不调用模型），agent 只发了命令列表和标题更新，没有补发权限请求；会话记录停在模型发出的 `run_command` 调用上，没有工具结果，命令从未执行。挂起的审批不能恢复，只能发起新一轮。

**来源差异。** 命令行来源（含看板新建的）会话现在用 `agy -p --conversation <id>` 续写；换成 ACP 后用 `session/resume`（或 `session/load`）恢复同一会话。A1–A8 都是对同一个会话反复 `session/resume`，工作正常。对一个由 `agy -p` 或交互式 CLI 创建的会话做 `session/resume`，本任务没有测试（不想碰主人的真实会话），这是换 ACP 之前必须补的一项。App 来源的会话在 CLI 通道下走「交接」（新开一个 CLI 会话、带上原会话摘要），换 ACP 不影响这一点。

### 4.2 App 原会话直连通道

**机制。** 追问由官方插件 Sidecar（`plugins/session-board-antigravity/sidecars/app_bridge`）调用桌面 App 的 `agentapi send-message <会话ID> <提示词>` 投递，回合在 App 的原会话里执行，权限由 App 自己的界面处理。`language_server` 二进制里内嵌的 Sidecar 文档列出的 `agentapi` 子命令只有 `new-conversation`、`send-message`、`get-conversation-metadata` 等，没有查询或答复待审批事项的命令。Sidecar 配置里的 `agent_permissions.allows_user_interactions`（「Whether the sidecar supports interactive user prompts (e.g. ask_permission). Defaults to false.」）描述的是 Sidecar 生成的会话能否弹出交互，不是让 Sidecar 代为答复。App 内部有 gRPC 方法 `HandleCascadeUserInteraction`，属于私有接口，不考虑。

所以「从外部观测到 App 正在等审批并远程答复」没有官方途径。唯一的外接点是钩子：App 原会话的 `PreToolUse` 钩子在 App 弹审批之前触发，看板插件已经装好、超时配了 3780 秒。看板可以只对自己发起的回合（`fstate.transport == 'app_sidecar'` 且在执行中）挂起钩子，等用户在看板上决定后返回 `auto_approve` 或 `deny`，或返回 `ask` 把决定交还 App 界面。

**这条路的限制（都未实测）：**

- 钩子挂起期间 App 里这一轮显示为运行中；用户如果同时坐在电脑前，只能在看板上答复。
- `auto_approve` 能否绕过 App 的审批弹窗、`allow` 与它的区别，只有代码和更新日志的间接证据。
- 钩子对每个工具调用都触发，「哪些要问」完全由看板判断，和 App 自己设置的权限规则可能不一致。
- 看板回合与用户在 App 里同时发起的回合要可靠区分，否则会误挂住用户自己的回合（违反 README「不拦截本机权限弹窗」）。

**等待、答复、中断。** 等待上限是钩子超时（3780 秒），客户端超时或看板不在线时客户端输出 `{"decision":"allow"}` 放行给 App 自己处理（见 `antigravity_hook_client.py`）。答复只有放行、拒绝（可带 `reason`）、交还 App 三种；没有「本会话不再询问」（可用 `permissionOverrides` 做本次临时授权，未实测）。「停止」现有做法是让下一个 `PreToolUse` 返回拒绝、`PreInvocation` / `PostInvocation` 返回 `terminationBehavior: terminate`。看板重启时钩子客户端轮询失败，宽限期后放行给 App。

**结论。** 能做但验证不足，标为「可行但有限制」。建议 v1.0 对 Antigravity App 端：设置页这一行显示「沿用 App 设置」并说明原因（看板回合在 App 里执行，审批弹在 App 上）；三档用钩子实现作为后续选项，前提是先在真实 App 上补做第 7 节列出的实验。这与 D7「做不到的档位不提供」一致；`capabilities()` 可以多一个「沿用宿主设置」的取值，TRAE 也用它。

## 5. TRAE

TRAE 没有官方命令行。看板对 TRAE 的追问由 `trae_native_bridge` 登记，等 TRAE 原对话的 `Stop` / `PreToolUse` 等钩子认领后注入原对话（`trae_hook_dispatch.dispatch` 返回 `block` 或 `additionalContext`），执行和审批都在 IDE 里，看板不发起执行。看板对 TRAE 的钩子只做观测和投递，不参与权限决定；TRAE 的 `PreToolUse` 钩子是否支持权限决定字段，本任务按要求没有实验。

结论：三档都不提供，TRAE 端的档位由 TRAE 自己的设置决定，设置页这一行只显示说明、不可选。这与 `product-release-plan.md` 第 3 节矩阵里 TRAE「审批卡」一列为「—」一致。

## 6. 推荐方案

### 6.1 各端接入方式与工作量

| 端 | 接入方式 | 可选档位 | 工作量 |
|---|---|---|---|
| Claude App / 命令行 | `CliTurnRunner` 改为 `--input-format stream-json` + `--permission-prompt-tool stdio`，stdin 用管道；`can_use_tool` → 票据；停止改发 `interrupt` 控制请求；`AskUserQuestion` 也走 `can_use_tool`，现有钩子拦截可退役 | `ask`、`auto_edit`、`turbo` | 3–4 天；`defer` 跨重启另 2 天 |
| Codex App / 命令行 | `AppServerBridge` 按档位传 `approvalPolicy` / `sandbox`；审批请求 → 票据；看板侧实现 `auto_edit` 与只读命令自动放行；版本探测 `untrusted` 是否可用 | `ask`、`auto_edit`、`turbo` | 约 3 天 |
| Antigravity 命令行 | 新增 ACP 运行器替代 `agy -p`：`session/new` / `session/resume`、`session/set_mode`、`session/set_model`、`session/prompt`，解析 `session/update` 得到正文与用量，`session/request_permission` → 票据，停止发 `session/cancel` | `ask`、`auto_edit`、`turbo` | 4–5 天（含 `agy -p` 会话能否 `session/resume` 的验证和回退） |
| Antigravity App | 默认沿用 App 自己的权限设置；可选用 `PreToolUse` 钩子挂起实现三档 | v1.0 建议显示为「沿用 App 设置」（三档之外的状态，如实说明看板管不了），钩子方案在真机验证后再开放三档 | 钩子方案 2–3 天 + 真机验证 |
| TRAE | 不接 | 无 | 0 |

统一部分（票据存储、看板审批卡、飞书卡片、远程上限）属于 M2-3 / M4-4，不计在上表。

### 6.2 统一审批票据字段建议（D7）

一张票据对应宿主发来的一个待决请求。建议字段：

| 字段 | 说明 | Claude | Codex | Antigravity（ACP） |
|---|---|---|---|---|
| `id` | 看板生成，全局唯一 | — | — | — |
| `session_id` / `turn_id` | 看板的根会话和回合 | — | — | — |
| `endpoint` | 七个端之一，例如 `claude_cli` | — | — | — |
| `channel` | 答复走哪条通道：`claude_stdio` / `claude_defer` / `codex_app_server` / `agy_acp` / `agy_hook` | | | |
| `host_ref` | 答复时要原样带回的东西 | `request_id`、`tool_use_id` | JSON-RPC `id`、`itemId`、`approvalId`、`method` | JSON-RPC `id`、`toolCallId`、各选项的 `optionId` |
| `kind` | `command` / `file_change` / `network` / `permission_grant` / `mcp` / `plan` / `question` / `other` | 由 `tool_name` 推断 | 由方法名推断 | 由 `toolCall.kind` 推断 |
| `tool` | 宿主的工具名 | `tool_name` | `commandExecution` / `fileChange` | `toolCall.name` |
| `title` | 卡片标题一行：命令行或文件路径 | `input.command` / `input.file_path` | `command` / 第一个改动路径 | `toolCall.title` |
| `summary` | 模型写的说明 | `description` | `reason` | `rawInput.toolSummary` |
| `detail.command` / `detail.cwd` / `detail.actions` | 命令详情 | `input.command` | `command`、`cwd`、`commandActions` | `rawInput.CommandLine`（`Cwd` 若有；实测没有，默认是会话 cwd） |
| `detail.files` | `[{path, change: add/update/delete, diff 或 new_text}]` | Write 的 `content`、Edit 的 `old_string`/`new_string` | 同 `itemId` 的 `item/started.changes` | `toolCall.content[type=diff]` |
| `detail.raw` | 截断后的原始输入，供「查看详情」 | `input` | `params` | `toolCall.rawInput` |
| `risk` | `{reason, reason_type, flags}`，展示前清洗 | `decision_reason`、`decision_reason_type`、`blocked_path` | `networkApprovalContext`、`additionalPermissions` | 无 |
| `options` | 该宿主这一次支持的决定，取自下表 | 固定五种 | 以 `availableDecisions` 为准，另加 `deny` | 以 `options[].kind` 为准 |
| `remember` | 「本会话不再询问」要保存的规则 | `permission_suggestions`（改为 session） | `acceptForSession` 的命令或路径 | 看板自定义 |
| `created_at` / `expires_at` | `expires_at` 由看板策略决定；三家宿主都没有观测到超时 | | | |
| `resumable` | 看板重启后能否继续等 | 仅 `defer` 通道为真 | 否 | 否 |
| `state` | `pending` / `approved` / `denied` / `cancelled` / `expired` / `superseded`（宿主在看板答复前撤销了请求） | 收到 `control_cancel_request` | 未答复就收到 `serverRequest/resolved` | 未答复就收到该工具调用的 `tool_call_update`（`failed`）或 `session/prompt` 返回 |
| `decided_by` | `{via: local/remote/feishu, device_id, at}`，配合远程上限和审计 | | | |

统一的决定集合及各宿主的表达：

| 决定 | Claude（stdio） | Codex | Antigravity（ACP） |
|---|---|---|---|
| `allow_once` | `allow` + 原 `updatedInput` | `accept` | `allow_once` 的选项 |
| `allow_session` | `allow` + `updatedPermissions`（session），看板另存规则 | `acceptForSession`，看板另存 | `allow_always`（若提供），否则看板自记并代答 |
| `deny` | `deny` + 默认说明 | `decline` | `reject_once` 的选项 |
| `deny_with_message` | `deny` + 用户的说明 | 不支持（降级为 `deny`，说明放进下一轮） | 不支持（同左） |
| `deny_and_stop` | `interrupt` 控制请求（或 `deny` + `interrupt: true`） | `turn/interrupt`（或 `cancel`） | `session/cancel` |

审批卡和飞书卡片只渲染 `options` 里有的按钮；不支持的决定不显示。

### 6.3 跨宿主一致的行为约定

- **超时**：三家宿主都没有观测到审批超时。看板应设自己的票据有效期（例如按端可配，默认 60 分钟），到期按「拒绝并说明：用户未在时限内处理」答复，避免回合无限挂起。
- **看板重启**：Claude stdio、Codex、ACP 三条通道的挂起审批都不能恢复，进程或回合会自行结束且不执行该操作。看板重启后把这些票据标为 `cancelled`（原因「看板重启，请重新发起」），并在会话上提示一键「继续」（新起一轮）。只有 Claude 的 `defer` 能真正跨重启。
- **停止**：三家都有干净的取消方式（`interrupt`、`turn/interrupt`、`session/cancel`），取消后宿主会撤销挂起的请求，票据标为 `superseded`。
- **远程上限**：票据里记录 `decided_by.via`，远程上限低于 `ask` 时远程设备只能拒绝，沿用 `claude-host-plan.md` D3 的做法。
- **看板插件钩子**：三家的看板插件钩子在看板回合里都会运行，接入时要保证它们对看板回合不给出权限决定，避免和看板自己的答复竞争。

## 7. 未能验证的点

- Claude：`--permission-prompt-tool <MCP 工具>`（途径 b）；`deny` + `interrupt: true`；`auto`、`dontAsk`、`plan`、`--permission-prompts none` 在 `-p` 下的行为（只有文档依据）；`defer` 在子代理和并行工具调用下的表现。
- Codex：`cancel` 决定的效果；`--disable hooks` 只用零调用的 `hooks/list` 验证过，没有在真实回合里确认钩子不再上报；`item/permissions/requestApproval` 与联网审批（`networkApprovalContext`）；`turn/steer` 能否在拒绝后补充说明；项目级 `trust_level = "untrusted"` 通过 `thread/start` 的 `config` 参数传入能否替代退役的 `untrusted`；`untrusted` 在后续版本是否会被拒绝。
- Antigravity 命令行：`agy -p` 不带跳过参数时的软拒绝行为、`-p` 下 `--mode` 的效果（本机网络下 `-p` 被资格检查拦下）；ACP 对 `agy -p` / 交互式 CLI 创建的会话做 `session/resume`；ACP 下是否会提供 `allow_always`；`accept-edits` 下命令是否仍询问（只有模式说明）；`auto`、`plan` 模式在 ACP 下的行为。A1–A8 都在同一个会话里进行，上下文在累积，没有在全新会话上重复验证。
- Antigravity App：钩子挂起、`auto_approve` / `allow` / `ask` 在桌面 App 里的实际效果，全部未实测。`allow` 的语义与内嵌文档不一致，需要单独确认。
- TRAE：未做实验（按任务要求）。

## 8. 范围外的发现

只记录，不在本任务里修改：

1. `server.py` 的 Codex `handle_approval` 等待从不会出现的 `needs_approval` 状态；Claude、Antigravity 的 `'permission'` 票据从不打开；前端审批卡因此不可达。M2-3 接入时可以复用前端卡片，但后端这几条死路径应清理。
2. `app_server_bridge.handle_message` 对旧版 `execCommandApproval` / `applyPatchApproval` 也答 `{"decision": "accept"}`，而这两个方法的 schema 要求 `ReviewDecision`（`approved` 等）。在 `approvalPolicy: never` 下它们不会被发出，所以目前无害。
3. 本机当前网络下 `agy -p` 一律资格检查失败，`agy acp` 正常。看板的 Antigravity「Turbo CLI」通道此刻可能对主人不可用，建议 M0-2 核查。
4. Codex 的 `-c 'plugins."session-board@personal".enabled=false'` 不能阻止该插件的钩子加载（`hooks/list` 仍列出），`--disable hooks` 可以。
5. macOS 上 `/var` → `/private/var` 这类符号链接路径会让 Antigravity 把工作区内文件判为工作区外。看板传给 `agy` 的 cwd、`--add-dir`（包括上传目录）应先 `realpath`。
6. 看板拉起的 `claude -p` 回合没有权限宿主，按官方文档 `AskUserQuestion` 在这种回合里不提供，看板的「CLI 回合问题卡」可能从未生效（见第 1 节）。接入 stdio 宿主后这个问题自然消失。

## 附录 A：实验记录

公共前提：每次调用都在 `$TMPDIR/m03/` 下新建的空目录里进行；用包装脚本清环境变量（`agent-rules.md` 第 3 节的 `$CLEAN`，另去掉全部 `CLAUDE_CODE_*` 和 `CLAUDE_PID`）。「模型调用」按一次 CLI 回合（一句话提示词）计；一轮内模型通常发 2–3 次 API 请求。

### 零调用探测

| 编号 | 命令（摘要） | 目的 | 关键输出 |
|---|---|---|---|
| P1 | `claude -p --input-format stream-json --output-format stream-json --verbose --permission-prompt-tool stdio --no-session-persistence`，只发 `initialize`、`get_hooks_listing` | 看初始化应答和加载的钩子 | 看板插件的 10 个钩子都在；**`SessionStart` 钩子在启动时触发了一次**，事件报给了生产看板（见附录 B） |
| P2 | 同上加 `--settings '{"enabledPlugins":{"session-board-claude@session-board-local":false}}'` | 验证单次禁用插件 | `hooks: []`，`SessionStart` 不再触发；后续 Claude 实验都用这个写法 |
| P3 | `codex app-server generate-json-schema --experimental`、`generate-ts --experimental` | 拿审批协议的权威定义 | 见第 3 节 |
| P4 | `codex_approval_spike.py --probe`（`model/list`、`permissionProfile/list`、12 次 `thread/start ephemeral`） | 选模型、看策略组合 | 12 个组合都接受；最便宜的是 `gpt-6-luna`（「Fast and affordable」） |
| P5 | `probe_codex_hooks.py`：三种启动方式下 `hooks/list` | 找单次禁用钩子的写法 | 默认和 `-c plugins…enabled=false` 都列出看板钩子；`--disable hooks` 为空 |
| P6 | `agy -p "/hooks" --output-format json`（两次） | 看钩子清单 | 资格检查失败，未进入回合 |
| P7 | `agy acp`：`initialize`；再 `initialize` + `session/new` | 看 ACP 能力和会话模式 | 见 4.1；`session/new` 产生会话 `0df07c27-…`，被看板插件报给了生产看板 |

### Claude（8 次模型调用）

| 编号 | 命令（摘要） | 目的 | 关键输出 |
|---|---|---|---|
| C1 | `claude_stdio_permission.py --mode default --decide allow --delay 900`，提示「运行命令 python3 -c "print(42)"」 | 长时间挂起 | `can_use_tool`（Bash）在 900.4 秒后答 `allow` 仍生效，输出 42，`success`；期间 0 个 `keep_alive` |
| C2 | `--mode acceptEdits --decide deny --message '…'`，提示「创建 a.txt 并运行 python3 命令」 | `acceptEdits` 边界、拒绝并附说明 | 模型合成一条复合 Bash 命令，被询问；拒绝后模型结束本轮并解释；`permission_denials` 列出该调用 |
| C3 | `--resume <C2> --fork-session --session-id <新> --mode default --decide always`，提示「用文件写入工具创建 b.txt、c.txt」 | 分叉续写、本会话不再询问 | 首个 Write 的建议为 `setMode acceptEdits (session)`，回传后 `system/status` 变为 `acceptEdits`，第二个文件不再询问 |
| C4 | `--decide never --interrupt-after 20` | 挂起时停止 | `control_cancel_request` → `interrupt` 应答 `{"still_queued": []}` → 拒绝结果 + `[Request interrupted by user for tool use]` → `result` `error_during_execution` |
| C5 | `--decide never --crash-after 15` | 看板进程崩溃 | claude 进程未被一起杀掉；0.6 秒后审批以「stream closed」失败，模型重试一次后约 5 秒给出说明并退出；命令未执行 |
| C6 | `claude -p`（文本输入、无宿主）+ `PermissionRequest` 钩子 `hook_gate.py permission-wait`，约 98 秒后写入 `allow` | 钩子路径能否挂起等待 | 命令执行，输出 42 |
| C7 | `claude -p` + `PreToolUse` 钩子 `hook_gate.py pretool-defer` | `defer` 挂账 | rc 0，`stop_reason: tool_deferred`，`deferred_tool_use` 为该 Bash 调用 |
| C8 | 写入 `allow` 后 `claude -p --resume <C7> …`，不带提示词、stdin 为 `/dev/null` | `defer` 恢复 | 同一 `tool_use_id` 重新触发 `PreToolUse` → `allow` → 输出 42，`end_turn` |

### Codex（8 次模型调用）

| 编号 | 命令（摘要） | 目的 | 关键输出 |
|---|---|---|---|
| X1 | `--approval on-request --sandbox read-only --decide accept`，提示「创建文件 a.txt」，持久线程 | 只读沙箱下的写入 | `pwd && ls -la` 直接运行；`printf hi > a.txt` 发 `commandExecution/requestApproval`，带模型写的 `reason`；accept 后文件创建 |
| X2 | `--approval untrusted --sandbox read-only --decide decline --ephemeral`，提示运行 python3 | `untrusted` 是否问、拒绝 | 沙箱内能跑的命令也问；decline 后条目 `declined`，模型「命令未能运行：执行请求被拒绝了」 |
| X3 | `--resume <X1> --approval untrusted --sandbox workspace-write --decide acceptForSession`，提示「用补丁工具创建 b.txt，运行两次 python3」 | 续接改策略、补丁审批、会话内记住 | 续接时新策略生效；补丁也问（请求不带 diff，diff 在 `item/started`）；第二次同一命令不再问 |
| X4 | `--approval untrusted --sandbox read-only --decide never --interrupt-after 20 --ephemeral` | 挂起时停止 | `turn/interrupt` → `{}`，`turn/completed status: interrupted`，`serverRequest/resolved` |
| X5 | `--approval untrusted --sandbox read-only --decide accept --delay 900 --ephemeral` | 长时间挂起 | 900 秒后 `accept` 仍生效，输出 42；等待期间 `thread/status/changed` 带 `waitingOnApproval`；日志里还能看到看板插件的 `PreToolUse` 钩子以 `hook/started` / `hook/completed` 通知出现 |
| X6 | `--approval untrusted --sandbox read-only --decide never --crash-after 15`，持久线程；再 `--inspect`（零调用） | 看板进程崩溃 | app-server 随之退出；最后一轮 `interrupted`，只有用户消息；`thread/resume` 不补发审批 |
| X7 | `--approval on-request --sandbox workspace-write --decide accept --ephemeral`，提示「用补丁工具创建 a.txt，运行 python3」 | `auto_edit` 候选组合 | 0 个审批请求，补丁与命令都自动 |
| X8 | `--approval untrusted --sandbox workspace-write --decide decline --ephemeral`，提示「ls 列目录、cat 看文件」 | 只读命令是否问 | 问；`commandActions` 为 `listFiles`、`read` |

### Antigravity（ACP，7 次模型调用）

`agy -p` 因资格检查失败无法使用（P6），以下全部通过 `agy acp`，并且都 `session/resume` 同一个会话 `0df07c27-…`（P7 创建），以免在生产看板上新增条目。

| 编号 | 命令（摘要） | 目的 | 关键输出 |
|---|---|---|---|
| A1 | `agy_acp_permission.py --resume 0df07c27-… --mode default --decide allow_once`，提示运行 python3 | 外接审批是否可行 | `session/request_permission`，选项 `allow`(allow_once) / `deny`(reject_once)；允许后执行，`end_turn`；看板插件钩子同时在运行，默认的 `allow` 没有绕过审批 |
| A2 | `--mode accept-edits --decide reject_once`，提示「创建 a.txt，运行 python3」 | `accept-edits` 边界、拒绝 | 因符号链接路径写文件仍被询问；拒绝后写文件和同批命令都 `failed`，无文字回复，`end_turn` |
| A3 | `--mode default --decide allow_once --delay 900` | 长时间挂起 | 900 秒后允许仍生效，输出 45，`end_turn` |
| A4 | `--mode default --decide never --cancel-after 20` | 挂起时停止 | `session/cancel` 后工具调用 `failed`，`stopReason: cancelled` |
| A5 | `--mode default --decide never --crash-after 15` | 看板进程崩溃 | `agy acp` 成为孤儿进程，几秒内自行退出 |
| A6 | `--resume 0df07c27-… --inspect`（不调用模型） | 崩溃后能否恢复挂起的审批 | 恢复后只收到命令列表和标题更新，没有补发权限请求；会话记录停在未执行的 `run_command` 调用 |
| A7 | `--cwd "$(pwd -P)" --mode accept-edits --decide reject_once`，提示「创建 b.txt，不要运行命令」 | 真实路径下的 `accept-edits` | 0 个权限请求，`write_file` 直接完成 |
| A8 | `--skip-permissions --cwd "$(pwd -P)" --mode default`，提示运行 python3 | ACP 下的 turbo | 0 个权限请求，命令直接执行，输出 47 |

## 附录 B：实验产生的会话 ID

被生产看板收录的（插件钩子上报，无法在本任务内删除；看板上的会话 ID 在括号里）：

- Antigravity：`0df07c27-7f23-4619-b00b-992f15de560d`（看板 `206f7138-3ed4-53e2-92b8-023d1a36b992`，标题「Run Python Command Print」，P7 和 A1–A8 都在这个会话里）
- Codex：`01a201c0-798a-7942-8ac8-bf91f40164b9`（X1、X3）、`01a201c0-cfcc-74b2-bbc4-b530dcfd64c0`（X2）、`01a201c1-bdbe-72b0-9418-d7d08b90baa0`（X4）、`01a201c2-51c3-7b53-ae0a-26ef620d50bc`（X5）、`01a201c3-2ced-7363-aacc-ac67d97e4347`（X6）、`01a201c4-04d3-7e81-af2e-b5bb632a2680`（X7）、`01a201c4-7205-7ad2-9770-805175efea3c`（X8）。看板上的会话 ID 与线程 ID 相同。原因：这些实验用的 `-c 'plugins."session-board@personal".enabled=false'` 不能阻止插件钩子（P5），连 `ephemeral` 线程也被钩子上报了
- Claude：P1 的 `SessionStart` 事件报给了看板（`--no-session-persistence`，没有会话记录文件，看板列表里没有出现），会话 ID 未记录

未被看板收录的（Claude 实验用 `--settings` 禁用了插件）：

- `5b1d80c7-ba25-41b7-84f5-6110be158a26`（C1）、`812349d1-e634-4157-a932-dcd49f4c4975`（C2）、`21a4ec06-7941-4962-b7ac-374e0b1cd515`（C3，分叉自 C2）、`1f39ef35-e241-4aa3-8690-b718ff70d2e9`（C4）、`7cff971a-46dd-4228-8246-3f7ff604a247`（C5）、`458865ce-dc74-47f8-bc65-da809b9dc512`（C6）、`8e7310cb-475d-491d-8e2b-ed6f5613dcd0`（C7、C8）
