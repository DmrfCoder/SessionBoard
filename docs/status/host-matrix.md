# 七个端的现状核查（M0-2）

> 任务 M0-2　｜　核查日期 2026-11-21　｜　代码基线 `tatai-v1` @ `6530457`（与生产看板运行的版本一致，见 `docs/execution/README.md`）
>
> 本次没有发起任何模型调用，也没有新建任何会话。生产数据只读、只取聚合数字。

## 0. 怎么读这份文档

### 0.1 状态图例

✅ 有自动化测试，且有生产数据佐证　🟢 有测试或有生产佐证其一　🟡 只有代码路径，未见验证　❌ 缺失或确认有缺陷　➖ 不适用（注明原因）

### 0.2 评定规则

1. **一格里有多条路径时取最弱的一条。** 例如「停止」同时包括看板自己发起的回合和用户在原端发起的回合；Antigravity 的追问同时包括默认的「App 原会话直连」通道和可切换的「Turbo CLI」通道。分节里逐条给出各自的情况。
2. **「看板新建会话」按“新会话归属这个端、能在这个端里继续”评定。** 每个宿主下单独说明看板新建出来的会话属于哪个端。
3. **「结构化提问卡」按看板发起的回合评定。** README 的设计是桌面端原生回合零阻塞、不接管；原生回合能否在看板作答，在分节里注明。
4. **只把当前代码路径产生的数据算作生产佐证。** `session-hosts.sqlite3` 的 `claude_requests` 表里有 298 条 Claude 追问（11-10～11-20），它们来自已经退役的“Stop 钩子投递”架构：当前代码只读取、取消这张表，不再新增记录（另有一个改写状态的 `move`，所在函数 `hand_off_stale_claude_followups` 已没有调用方）。这些数据不算当前路径的佐证。
5. **生产数据归不到具体的端时不给 ✅。** 看板没有把会话来源存下来（缺口 G2）。Claude 可以用 `desktop_local_id` 区分 App 会话；Codex 和 Antigravity 只能按宿主合计。所以这两家的格子即便宿主级有生产数据，也只给 🟢。例外：路径本身只属于一个端时（Antigravity 的 App 直连通道只能在桌面端执行），按路径归因，并在格子里注明。
6. **“落地”的含义。** 看板发件箱（`board_outbox`）的 `landed` 表示看板已在宿主转录里找到这条追问，即追问确实送进了原会话（`followup_outbox.reconcile`）；它不单独证明模型给出了回复。追问失败时状态会记为 `failed`，下文说“无失败记录”指没有这种状态。

### 0.3 证据来源

- **代码**：`scripts/` 下的实现，写成 `文件:函数`；`server.py` 里 `Handler` 类的方法写成 `Handler.方法名`。
- **测试**：在本 worktree 用清理过的环境跑了全量测试。Python 共 405 个，失败 2 个，就是 `agent-rules.md` 列出的两个已知问题，与本表无关；前端 14 个脚本全部通过。下文引用的用例都在通过之列。
- **生产数据（只读）**：`~/.codex/session-board-ui/` 下的 `observed-sessions.json`、`followup-requests.json`、`created-threads.json`、`session-hosts.sqlite3`（`mode=ro` 打开）、各 `*.log`、`*-install-reports/`、`*-integration.json`，以及 `GET /api/sessions`。时间窗 2026-11-10 至 2026-11-21，明细见附录 A。
- **命令行契约**：只跑了各宿主的 `--version` 和 `--help`。另外用 `codex app-server generate-json-schema --experimental` 在临时 `CODEX_HOME` 里离线导出协议 Schema，用来核对 App Server 的方法名。钩子事件名用 `strings` 在宿主二进制里核对（只读文件，不执行）。

## 1. 结论摘要

| 端 | 1 观测 | 2 看板追问 | 3 看板新建 | 4 停止 | 5 模型/深度 | 6 提问卡 | 7 回传原端 | 8 审批 |
|---|---|---|---|---|---|---|---|---|
| Codex App | 🟢 | 🟢 | 🟢 | 🟡 | 🟡 | 🟢 | 🟢 | ❌ |
| Codex 命令行 | 🟢 | 🟢 | 🟢 | 🟡 | 🟡 | 🟢 | 🟡 | ❌ |
| Claude App | ✅ | 🟢 | ❌ | 🟢 | 🟢 | 🟢 | 🟢 | ❌ |
| Claude Code 命令行 | ✅ | 🟢 | ✅ | 🟢 | ✅ | 🟢 | 🟢 | ❌ |
| Antigravity App | ✅¹ | 🟢 | 🟢 | 🟢 | 🟢² | 🟢 | 🟢 | ❌ |
| Antigravity 命令行 | 🟢 | ❌ | 🟢 | 🟢 | ❌ | 🟢³ | 🟡 | ❌ |
| TRAE | 🟢 | 🟢 | ➖ | ➖ | ➖ | ➖ | ➖ | ➖ |

1. 按通道归因：生产中经 App 直连通道的 3 次追问都已落地，并被看板从转录里读回。
2. 只在 Turbo CLI 通道可用。默认的 App 直连通道沿用桌面端设置，看板不能切换。
3. 只在 Turbo CLI 通道下成立。默认通道下这类会话的追问会被投给桌面端（G1）。

要点：

- **观测是最扎实的一列。** Claude 两端和 Antigravity App 有生产佐证。Codex 两端和 Antigravity 命令行的路径都有测试，只是生产数据拆不开来源。
- **当前架构的追问在生产中跑得很少。** 生产里 13 次当前架构的追问全部落地、无失败记录，但只覆盖三条路径：看板新建的 Claude 会话原地续写、Antigravity App 直连、Codex 原地续写。Claude 分叉、Codex 分叉、Antigravity CLI 通道一次都没发生过，`cli_child_map` 表是空的（G8）。
- **确认的缺陷集中在 Antigravity 命令行端。** 默认通道会把命令行会话的追问投给桌面端，并禁用模型选择（G1）。
- **审批整列为 ❌。** 三家看板发起的回合都硬编码为免授权；现有的审批接口是没有入口的残留代码（G6）。
- **TRAE 整行只有测试。** 本机没有安装 TRAE，生产中 0 个会话。

### 1.1 v1.0 缺口修复进展摘要（截至 M2-4）

在 M0-2 基线之后，v1.0 各阶段已陆续闭合矩阵中的全部后端缺口与大部分体验缺口（前端设置/草稿提示与健康面板由并行的 `M4-1/2/3` 同步对接，图形界面项 H1–H14 与未安装宿主保持诚实标注）：

| 端 | 1 观测 | 2 看板追问 | 3 看板新建 | 4 停止 | 5 模型/深度 | 6 提问卡 | 7 回传原端 | 8 审批 | v1.0 主要补齐 |
|---|---|---|---|---|---|---|---|---|---|
| Codex App | 🟢 | 🟢 | 🟢 | 🟢 | 🟢 | 🟢 | 🟢 | 🟢 | M1-4 来源持久化（G2）、M2-2/M2-3 三档审批（G6）、M4-6 工具步骤（G11）、M2-4 停止/模型新建/提问卡到期与自定义回答/钩子暂存（G4/G5/G13/G16） |
| Codex 命令行 | 🟢 | 🟢 | 🟢 | 🟢 | 🟢 | 🟢 | 🟡 | 🟢 | 同上；对终端原生回合点停止返回友好中文 409 提示（G4）；终端并发续写待真机 R3（G9） |
| Claude App | ✅ | 🟢 | ❌（边界明确） | 🟢 | 🟢 | 🟢 | 🟢 | 🟢 | M1-4 来源持久化（G2）、M2-2/M2-3 `stdio` 审批（G6）、M4-6 工具步骤（G11）、M2-4 `<synthetic>` 过滤加固与钩子暂存（G10/G13）；新建归属命令行端（G7） |
| Claude Code 命令行 | ✅ | 🟢 | ✅ | 🟢 | ✅ | 🟢 | 🟢 | 🟢 | 同上；明确终端/App 来源追问走 `--fork-session`、仅看板新建原地 `--resume`（G14） |
| Antigravity App | ✅¹ | 🟢 | 🟢 | 🟢 | 🟢² | 🟢 | 🟢 | ➖（`host`） | M1-4 按来源路由（G1/G2/G3）、M2-4 App 新建支持 `--model=`（G12）与钩子暂存（G13）；App 直连权限由桌面端接管（D7） |
| Antigravity 命令行 | 🟢 | 🟢 | 🟢 | 🟢 | 🟢 | 🟢 | 🟡 | 🟢 | M1-4 按来源走 CLI/ACP 通道修复默认投错桌面端（G1/G3）、M2-2/M2-3 `agy acp` 三档审批（G6）、M2-4 钩子暂存（G13）；终端并发续写待真机 R2（G9） |
| TRAE | 🟢 | 🟢 | ➖ | ➖ | ➖ | ➖ | ➖ | ➖ | M2-4 接入钩子断联本地暂存重放（G13）；如实界定能力边界（G15）；本机未安装 TRAE |

> **受控离线契约复核（M2-4，2026-11-22）**：已使用 `tools/host_matrix_real_check.py --offline-contracts`（清理继承环境变量、在 `$TMPDIR` 内运行，**0 次模型调用、0 个新建会话**）复核本机宿主二进制契约：
> - **Codex** `0.167.0-alpha.3.2`（`supported`，范围 `>= 0.160.0, < 1.0.0`）：`app-server --help`、`resume --help`、`plugin add --help` 通过；离线导出 470 个 JSON Schema 文件，15 个依赖 RPC 方法与 `ToolRequestUserInputParams` 中的 `autoResolutionMs`、`isOther` 字段全部存在。
> - **Claude Code** `2.1.330`（`supported`，范围 `>= 2.1.325, < 3.0.0`）：14 个 CLI 参数（含 `--permission-prompt-tool`、`--input-format`、`--fork-session`）与 `plugin` 子命令全部存在。
> - **Antigravity CLI (`agy`)** `1.5.14`（`supported`，范围 `>= 1.5.0, < 2.0.0`）：8 个 CLI 参数、`acp --help`、`plugin` 子命令与 `agentapi send-message` / `agentapi new-conversation --model=` 全部存在。
> - **TRAE**：本机未安装（`not_installed`），保持仅自动化测试覆盖。

## 2. 分端核查

### 2.1 Codex App（ChatGPT 桌面端里的 Codex）

**来源识别。** Codex 的 App 会话和命令行会话不分两套处理路径：两者共用 `~/.codex/sessions` 下的 rollout 文件，也共用同一个 App Server。来源只在读转录时临时判断。`server.py:_read_codex_file_items` 读 `session_meta.originator`：值为 `Codex Desktop` 记为 App，其他非空值（`codex_cli_rs`、`codex_exec`、看板自己的 App Server 客户端名）记为命令行；没有 originator 时，`source == 'vscode'` 记为 App。这个判断只用来给每条回复打“App / CLI”标记，不进会话列表，也不影响追问路由。

**看板新建的会话。** `Handler.handle_create_thread` 用 App 自带的 `codex app-server`，在指定的 Codex 项目下调用 `thread/start`（实验接口，带 `projectId`），并在同一个进程里跑第一轮。新会话的 originator 是看板的客户端名，所以它的回复被标为 CLI。它归属一个 Codex 项目，按理会出现在 App 侧栏，但未验证（H1）。

| 能力 | 状态 | 代码路径 | 测试 | 生产佐证 | 注意 |
|---|---|---|---|---|---|
| 1 观测 | 🟢 | 列表与状态：`server.py:watch_rollouts` 每 2 秒扫 rollout，`task_started` / `task_complete` / `turn_aborted` 驱动运行与完成，`turn_context` / `token_count` 提供模型、深度和 token。钩子：Codex 插件经 `board_hook_dispatch.dispatch` 到 `Handler.handle_board_hook`，再由 `record_plugin_activity` 处理 `UserPromptSubmit` / `Interrupt`。标题：`refresh_display_metadata`（App Server `thread/read` 加 `.codex-global-state.json`）。消息与图片：`_read_codex_transcript`、`read_transcript_image`。账户额度：`Board.available_usage_limits`（`account/rateLimits/read`）。 | `test_reply_source.test_codex_desktop_inplace_bridge_legacy_delegation_fork_and_cli_session`；`test_observed_sessions` 的 `test_hook_only_observation_survives_restart_and_remains_visible_without_rollout`、`test_running_restore_waits_for_real_host_read_and_never_assumes_completion`、`test_newer_host_turn_cannot_be_completed_by_a_stale_status_read`、`test_suggestion_hook_does_not_create_a_task`；`test_board_http.test_read_surfaces_and_removed_business_routes`；`test_cross_device_sync.test_codex_image_only_followup_and_auto_landing` | 共 20 个 Codex 会话：看板新建 4 个，其余 16 个分不出 App 还是命令行。模型、深度、单轮 token 各有 17/20 个。Codex App 里的插件中继在线（`relay_connected: true`）。`metadata.log` 记录了 7 次刷新标题时 App Server 超时。 | 工具过程只显示模型的过程性文字（commentary），不显示命令和工具输出（G11）。只收录本次开机以来有活动的会话。 |
| 2 看板追问 | 🟢 | `Handler.handle_followup` → `launch_cli_followup_spec`（codex 分支）→ `app_server_bridge.AppServerBridge.run`。先对原会话 `thread/resume`，原地续写。App 正占着写入、报 active writer 时自动改为 `thread/fork`，由 `on_fork` 调 `cli_continuations.bind_child` 绑定到原会话。去重：`/api/sessions` 过滤 `all_child_ids()`，`Board.record_rollout_event` 丢弃子会话事件。时间线由 `cli_continuations.splice_segments` 拼接。原会话正在运行时先排队（`waiting_session`），回合结束后由 `dispatch_ready_cli_followups` 接力。 | `test_cli_turn_runner.test_app_server_bridge_turbo_auto_fork_approval_auto_accept_and_question_roundtrip`（resume 冲突后改 fork）；`test_cli_continuations.test_codex_fork_unread_preserved_and_confirmation_keeps_images`、`test_bind_child_upgrades_hook_placeholder_in_place_without_duplicate`；`test_board_http.test_image_followup_questions_read_markers_and_new_task`；`test_cross_device_sync.test_codex_image_only_followup_and_auto_landing` | 当前架构共 2 次追问，均已落地：同一个会话、原地续写，续写记录里的已同步计数正常推进。分叉 0 次。`followup-requests.json` 累计 15 次、涉及 7 个会话（含旧架构）。来源分不开。 | 分叉路径没有生产记录。原地续写写的是 App 正在显示的同一个会话，App 界面能否立刻看到看板这一轮，需要手动确认（H2、H3）。 |
| 3 看板新建 | 🟢 | `Handler.handle_create_thread`；`codex_project_for`（`project/list`、`project/create`）；`AppServerBridge(start_params=…)`。纯聊天使用看板目录下的「纯聊天」项目。 | `test_bridge_create` 的 3 个用例；`test_board_http.test_image_followup_questions_read_markers_and_new_task`；`test_chat_tasks.test_codex_chat_uses_a_chat_project_on_the_board_folder`、`test_codex_without_chat_still_requires_a_project` | `created-threads.json` 里有 4 个看板新建的 Codex 会话，之后都有看板追问。 | 新建时不能选模型和深度：接口不读这两项，前端也不发（G5）。是否出现在 App 侧栏未验证（H1）。 |
| 4 停止 | 🟡 | 看板发起的回合：`Handler.handle_interrupt` → `AppServerBridge.interrupt`（`turn/interrupt`）。App 原生回合：`app_controls.interrupt_app_turn` 经 `~/.codex/ipc/ipc.sock` 找到会话所属的 App 客户端，发送带 `expectedTurnId` 的 `thread-follower-interrupt-turn`，防止停错回合。 | 原生回合：`test_app_interrupt` 全部 9 个用例，如 `test_stop_targets_app_owner_and_exact_turn_with_guarded_protocol`、`test_http_old_page_or_stale_turn_cannot_stop_new_work`。看板发起回合的 `turn/interrupt` 没有测试。 | 无记录。 | 按“取最弱”评为 🟡（G4）。 |
| 5 模型/深度 | 🟡 | `Board.available_models`（App Server `model/list`，缓存 5 分钟）→ `Handler.handle_followup` 校验模型与深度 → `AppServerBridge` 在 `thread/resume` / `thread/fork` 里带 `model`，在 `turn/start` 里带 `model` 和 `effort`。 | 没有断言 model/effort 送达的用例。`test_model_runtime.test_new_model_and_effort_reach_native_relay_unchanged` 测的是已经不用的 `AppNativeBridge`；`test_board_http` 只测了 `/api/models` 能返回。 | 当前架构的 2 次 Codex 追问都没有选模型。 | 模型列表是动态读取的，不是写死的（G5）。 |
| 6 提问卡 | 🟢 | 看板发起的回合：`AppServerBridge._handle_user_input_request`（处理 `item/tool/requestUserInput`）→ `/api/sessions/<id>/questions` → `Handler.handle_question_answer` → `answer_question`。App 原生回合：`app_questions.QuestionService`，经 IPC 调用 `thread-follower-submit-user-input` / `thread-follower-steer-turn`。 | `test_cli_turn_runner.test_app_server_bridge_turbo_auto_fork_approval_auto_accept_and_question_roundtrip`；`test_app_questions` 全部 9 个用例 | 无提问记录。 | Codex 是唯一能在看板回答**原生回合**提问的宿主。新版协议的提问请求多了 `autoResolutionMs` 和 `isOther`，看板没有处理（G16）。 |
| 7 回传原端 | 🟢 | 只有分叉时才需要回传：`_on_codex_complete` 调 `cli_continuations.record_completed_cli_turn` 记下看板这一轮；用户回到原会话发言时，Codex 插件的 `UserPromptSubmit` 钩子经 `board_hook_dispatch.dispatch` 调 `consume_unsynced_for_app`，以 `additionalContext` 注入（插件声明上限 16000 字）。原地续写时看板这一轮本来就在原会话里，`advance_synced_app_count` 只推进计数。 | `test_cli_continuations.test_codex_return_to_app_hook_injects_cli_delta_once_and_ignores_cli_runner` | 分叉 0 次，所以注入也是 0 次。 | 见 H3。 |
| 8 审批 | ❌ | `AppServerBridge` 对 `item/commandExecution/requestApproval`、`item/fileChange/requestApproval`、`execCommandApproval`、`applyPatchApproval` 一律回 `accept`（只有复述轮次回 `deny`）；`thread/start`、`thread/resume`、`thread/fork` 和 `turn/start` 固定 `approvalPolicy: never` 与完全访问。`Handler.handle_approval` 的 `needs_approval` 分支没有任何代码会进入，`approval_reply` 队列也无人读取。 | 上面那个用例断言了自动 `accept`。 | — | 见 G6。App 原生回合的审批由 App 自己处理，看板不显示。 |

### 2.2 Codex 命令行

**来源识别。** 同 2.1。终端里的 `codex` 和 `codex exec` 产生的 rollout 同样在 `~/.codex/sessions`，走同一套观测和追问路径。区别在于终端 TUI 应当不是 App IPC 的客户端（推断）。所以凡是依赖 App IPC 的能力，对终端会话都不起作用：停止原生回合、回答原生提问、看板重启后核对运行状态（`reconcile_observed_status`）。

**看板新建的会话。** 同 2.1。列表接口会给出 `codex resume <id>` 形式的 `resume_command`，可以在终端继续，未验证。

| 能力 | 状态 | 代码路径 | 测试 | 生产佐证 | 注意 |
|---|---|---|---|---|---|
| 1 观测 | 🟢 | 同 2.1。 | 同 2.1；`test_reply_source.test_codex_desktop_inplace_bridge_legacy_delegation_fork_and_cli_session` 覆盖了 `originator='codex_cli_rs'` 记为命令行。 | 分不出来源。 | 本机其他工具跑的 `codex exec` 也会被收录。看板重启后仍显示“运行中”的命令行会话，只能等下一条 rollout 事件来纠正，因为 `reconcile_observed_status` 只问 App。 |
| 2 看板追问 | 🟢 | 同 2.1。 | 同 2.1（用例与来源无关）。 | 分不出来源。 | 终端 TUI 仍开着同一会话时，App Server 会不会报 active writer（从而改为分叉）不确定。如果原地续写，终端进程内存里的历史不含看板这一轮（G9，真机实验 R3）。 |
| 3 看板新建 | 🟢 | 同 2.1。 | 同 2.1。 | 同 2.1。 | 在终端 `codex resume` 继续未验证。 |
| 4 停止 | 🟡 | 看板发起的回合同 2.1。终端原生回合同样走 `interrupt_app_turn`：App IPC 找不到终端会话所属的客户端，预计返回 503。 | 看板发起的回合没有测试；终端原生回合没有测试。 | 无。 | 见 G4、R6。 |
| 5 模型/深度 | 🟡 | 同 2.1。 | 同 2.1。 | 无。 | 见 G5。 |
| 6 提问卡 | 🟢 | 看板发起的回合同 2.1。 | 同 2.1。 | 无。 | 终端原生回合的提问不能在看板作答，原因同上（App IPC）。 |
| 7 回传原端 | 🟡 | 分叉时同 2.1。原地续写时不记录待回传摘要。 | `test_cli_continuations.test_codex_return_to_app_hook_injects_cli_delta_once_and_ignores_cli_runner`（与来源无关）。 | 无。 | 终端版 Codex 会不会加载同一个插件钩子，未验证。原地续写后，仍开着的终端进程能否看到看板这一轮，也未验证（G9、R3）。 |
| 8 审批 | ❌ | 同 2.1。 | — | — | 见 G6。 |

### 2.3 Claude App（桌面端 Code 标签页）

**来源识别。** 会话级只有 `desktop_local_id` 一个依据。`claude_sessions.desktop_metadata` 读取 `~/Library/Application Support/Claude/claude-code-sessions/*/*/local_*.json` 里 `cliSessionId` 与 `sessionId` 的对应关系，`server.py:apply_claude_metadata` 每 20 秒把它写进会话，顺带写入 App 里的标题。消息级用转录里的 `entrypoint` 给回复打标记（`read_claude_transcript`）：`claude-desktop` 记为 App，`cli` / `sdk-cli` 记为命令行。`created_by_board` 为真、又没有 `desktop_local_id` 的会话，视为看板新建。追问路由（`launch_cli_followup_spec` 的 claude 分支）只区分“看板新建”和“其他”，不区分 App 和命令行。

**看板新建的会话。** `Handler.handle_create_claude_session` 起的是一个非交互会话：`claude -p --session-id <新 ID> --name …`，`entrypoint` 为 `sdk-cli`。它属于命令行端。代码里没有在 Claude App 中建会话的路径（G7）。

| 能力 | 状态 | 代码路径 | 测试 | 生产佐证 | 注意 |
|---|---|---|---|---|---|
| 1 观测 | ✅ | 会话只靠官方钩子建立：`claude_hook.py` → `/internal/claude-hooks` → `claude_hook_dispatch.normalize` → `Handler.record_claude_activity`。用户发言时建会话；`UserPromptSubmit` / `PreToolUse` / `PostToolUse` / `PermissionRequest` 记为运行中；`Stop` / `StopFailure` / `SessionEnd` 记为完成；`Notification`（`permission_prompt`）和 `PermissionRequest` 记为等待输入；子代理忽略。消息与图片：`read_claude_transcript` 读 `~/.claude/projects/*/<id>.jsonl`。模型、深度、单轮 token：`claude_sessions.turn_stats`。额度：`/api/claude-usage-limits`，取 App 的 `plan-usage-history.json` 和看板装的状态栏脚本两者中较新的一份。 | `test_claude_http` 的 `test_lifecycle_from_prompt_to_completion`、`test_session_end_closes_a_running_turn_without_unread`、`test_messages_and_images_come_from_the_hosts_transcript`、`test_desktop_metadata_supplies_title_and_local_id`、`test_foreign_transcript_path_is_ignored`；`test_claude_sessions` 全部 20 个用例；`test_reply_source.test_claude_entrypoints_incremental_tailing_fork_and_fallbacks`；`test_claude_statusline` 的 10 个用例 | 带 `desktop_local_id` 的会话 20 个。Claude 合计 81 个会话，其中有模型的 79 个、有深度的 75 个、有单轮 token 的 79 个。 | 工具过程只显示文字块，不显示工具调用（G11）。有 5 个会话的模型字段是 `<synthetic>`（G10）。 |
| 2 看板追问 | 🟢 | `Handler._handle_cli_host_followup` → `launch_cli_followup_spec`（claude 分支）。首次追问用 `cli_turn_runner.build_claude_command(mode='fork')`，即 `claude -p --permission-mode bypassPermissions --output-format stream-json --verbose --resume <App 会话> --fork-session --session-id <新 ID>`，并调用 `bind_child`。之后 App 侧没有新轮次时用 `--resume <子会话>`；有新轮次时重新分叉，并把还没回传的看板轮次包进交接块。子会话的钩子带 `SESSION_BOARD_CLI_RUNNER` / `SESSION_BOARD_ROOT_SESSION`，由 `resolve_board_session` 并回原会话、从列表移除；`read_claude_transcript` 负责拼接时间线。原会话运行中时先排队，等 Stop 钩子到来后由 `dispatch_ready_cli_followups` 接力。 | `test_claude_followups.test_zero_standby_on_stop_and_proactive_cli_fork_and_return_to_app_sync`（断言 fork 模式和 model/effort）、`test_busy_followup_queues_cancels_and_auto_relays_on_stop`；`test_cli_turn_runner.test_build_claude_and_antigravity_commands_support_modes_flags_and_dash_prompts`、`test_streaming_ndjson_runner_binds_session_id_and_completes_cleanly` | 当前架构下，App 来源的会话 0 次追问（`cli_child_map` 为空）。旧架构在 11-10～11-20 对 App 来源会话投递过 123 次，不算佐证。 | Claude App 自己的界面不会显示看板的轮次（它们在分叉出来的子会话里），只能靠回传（H6）。 |
| 3 看板新建 | ❌ | 见上：只能新建命令行会话。 | —（新建本身的测试见 2.4） | 2 个看板新建的 Claude 会话都没有 `desktop_local_id`，即都不是 App 会话。 | 见 G7、H7。 |
| 4 停止 | 🟢 | 看板发起的回合：`Handler.handle_claude_stop` → `CliTurnRunner.interrupt`，对进程组依次发 SIGINT、SIGTERM、SIGKILL。App 原生回合：登记到 `claude_stops`，下一次 `PreToolUse` / `PostToolUse` 钩子返回 `continue: false`（见 `Handler.claude_decide`、`claude_stop_output`）。 | `test_claude_followups.test_stop_ends_desktop_turn_at_next_tool_hook_and_kills_cli_runner_immediately`、`test_stop_is_refused_when_nothing_runs_or_turn_changed`；`test_claude_http.test_interrupt_requests_a_hook_stop_for_claude_sessions`；`test_cli_turn_runner.test_interrupt_terminates_running_cli_process_group_immediately` | 当前架构无记录。 | 原生回合要等到下一次工具调用才会停；纯文字生成的回合停不下来（H8）。 |
| 5 模型/深度 | 🟢 | `build_claude_command` 传 `--model` / `--effort`，由 `cli_turn_runner.validate_model_effort` 校验；不选时 `sticky_model_effort` 沿用会话上次的值。模型列表写死在前端 `CLAUDE_MODELS`（fable / opus / sonnet / haiku 别名）。 | `test_sticky_model_effort` 的 5 个用例；`test_claude_followups.test_zero_standby_on_stop_and_proactive_cli_fork_and_return_to_app_sync`（断言 opus / xhigh 传入）；`test_cli_continuations.test_codex_fork_unread_preserved_and_confirmation_keeps_images`（确认后执行的那一轮保留 model/effort） | App 来源的会话 0 次。命令行行有生产佐证，见 2.4。 | 列表写死，宿主出新模型时要改前端。 |
| 6 提问卡 | 🟢 | 看板发起的回合里，`PreToolUse` 遇到 `AskUserQuestion` 时由 `Handler.claude_decide` 开一张 `question` 票据 → 看板 `/questions` → `Handler.handle_claude_answer`；钩子进程轮询 `/internal/claude-hooks/wait`，拿到答案后由 `claude_followups.answer_output` 写入 `updatedInput.answers`。App 原生回合的提问不接管（零阻塞设计）。 | `test_claude_followups.test_desktop_ignores_approvals_and_questions_while_cli_runner_routes_questions_to_root`、`test_question_replay_and_timeout_in_cli_runner`；`test_claude_hook_wait` 的 3 个用例 | 当前架构无记录。旧的“外出模式”在 11-10～11-19 远程回答过 1 次 AskUserQuestion（旧路径）。 | `claude -p` 非交互模式下 AskUserQuestion 是否可用、钩子写的 `updatedInput.answers` 会不会被采纳，都没有真机验证（R1）。当前路径不再提示模型“用 AskUserQuestion 确认”：`BOARD_QUESTION_GUIDANCE` 只在旧的投递路径里使用。 |
| 7 回传原端 | 🟢 | `_on_claude_complete` 调 `record_completed_cli_turn`。用户回到 App 发言时，`UserPromptSubmit` 钩子经 `Handler.claude_decide` 调 `consume_unsynced_for_app`，以 `additionalContext` 注入。宿主自动注入的提示不触发。 | `test_claude_followups.test_zero_standby_on_stop_and_proactive_cli_fork_and_return_to_app_sync`（只注入一次，不重复） | 0 次。 | 见 H6。 |
| 8 审批 | ❌ | 看板发起的回合固定 `--permission-mode bypassPermissions`（复述轮次另加 `--disallowedTools`）。`Handler.handle_claude_approval` 和 `Handler.handle_claude_wait` 的 permission 分支还在，但 `Handler.claude_decide` 已经不会创建 permission 票据。App 原生回合的 `PermissionRequest` 只把会话标成“等待输入”。 | — | `claude-remote-decisions.log` 有 14 次远程审批记录（11-10～11-19，旧架构）。 | 见 G6。 |

### 2.4 Claude Code 命令行

**来源识别。** 没有 `desktop_local_id`、也不是看板新建的 Claude 会话，就算命令行会话。这里面也包括 Agent SDK 和其他自动化脚本跑的 `claude -p`，看板目前不加区分（G2）。追问路径和 App 相同，都是分叉；并不是产品方案表里写的 `claude -p --resume`（G14）。

**看板新建的会话。** 属于这个端，见 2.3。

| 能力 | 状态 | 代码路径 | 测试 | 生产佐证 | 注意 |
|---|---|---|---|---|---|
| 1 观测 | ✅ | 同 2.3。 | 同 2.3。 | 59 个：81 个 Claude 会话减去 App 的 20 个和看板新建的 2 个。 | 其中混有自动化会话。 |
| 2 看板追问 | 🟢 | 终端来源的会话：同 2.3 的分叉路径。看板新建的会话（`created_by_board` 且无 `desktop_local_id`）：`--resume <原 ID>` 原地续写。 | 同 2.3（与来源无关）。 | 当前架构 8 次追问全部落地，都在同一个看板新建的会话上。终端来源的会话 0 次（旧架构 175 次）。按“取最弱”评为 🟢。 | 终端里 `claude` 仍开着原会话时，分叉不会与它冲突；用户在那个终端继续时，靠回传拿到看板期间的进展。 |
| 3 看板新建 | ✅ | `Handler.handle_create_claude_session`。项目必须已被 Claude 信任；没被信任的文件夹，只有用户勾选“我信任这个文件夹”才会调用 `claude_launch.ensure_trusted_folder` 写入信任。纯聊天使用看板目录。 | `test_chat_tasks.test_claude_chat_uses_the_board_folder_and_ensures_trust`、`test_claude_chat_in_an_already_trusted_folder_needs_no_trust_write`；`test_claude_launch` 中 `/api/threads`（host=claude）的多组用例；`test_folder_projects`；`test_prompt_limits` | 2 个看板新建的会话，其中 1 个后续 8 次追问全部落地。 | — |
| 4 停止 | 🟢 | 同 2.3。终端原生回合同样靠钩子，在下一次工具调用时停。 | 同 2.3。 | 无。 | — |
| 5 模型/深度 | ✅ | 同 2.3。 | 同 2.3。 | 那 8 次追问里，有 2 次选了模型或深度，均已落地。 | — |
| 6 提问卡 | 🟢 | 同 2.3。 | 同 2.3。 | 无。 | 见 R1。 |
| 7 回传原端 | 🟢 | 同 2.3：终端里的 Claude Code 同样加载插件的 `UserPromptSubmit` 钩子。看板新建的会话是原地续写，不需要回传。 | 同 2.3。 | 0 次。 | — |
| 8 审批 | ❌ | 同 2.3。 | — | — | 见 G6。 |

### 2.5 Antigravity App（2.0 桌面端与 IDE）

**来源识别。** 没有会话级的来源字段。`antigravity_sessions` 扫描 `~/.gemini/` 下的 `antigravity`、`antigravity-ide`、`antigravity-cli` 三个目录，路径里含 `antigravity-cli` 的算命令行。这个判断只用在两处：给回复打标记（`read_antigravity_transcript`），以及 CLI 通道下 `launch_cli_followup_spec` 里的 `is_cli_root`。默认通道下，追问路由完全不看来源（G1）。

**两条通道。** 由数据目录里的 `antigravity-transport.json` 全局切换；生产中这个文件不存在，即默认的 `app`。

- **App 原会话直连（默认）**：看板 → `AntigravitySidecarQueue` → Antigravity 里的 Sidecar（`plugins/session-board-antigravity/sidecars/app_bridge`）长轮询取任务 → `antigravity_app_sidecar.execute_job` 执行 `agentapi send-message <会话 ID> <内容>`，或 `agentapi new-conversation -- <内容>`。
- **Turbo CLI**：`agy --dangerously-skip-permissions --output-format stream-json [--conversation <ID>] --add-dir … [--model …] [--effort …] --settings … --prompt=<内容>`。

**看板新建的会话。** App 通道新建的属于 App 端（`_bind_antigravity_app_launch`，会话被标 `created_by_board`）；CLI 通道新建的属于命令行端。

**IDE。** 本机没有安装 Antigravity IDE。代码和测试把 `antigravity-ide` 目录当作 App 处理，所以 IDE 会话在默认通道下同样会被投给 2.0 桌面端的 agentapi，能否成功未验证（并入 G1，H13）。

| 能力 | 状态 | 代码路径 | 测试 | 生产佐证 | 注意 |
|---|---|---|---|---|---|
| 1 观测 | ✅¹ | 发现：`sync_antigravity_sessions` 每 5 秒运行一次；`desktop_summaries` 只读打开 `conversation_summaries.db`，取标题、目录、运行状态并识别子代理；`discover_sessions` 扫描 brain 目录下的转录。钩子：`antigravity_hook.py` → `/internal/antigravity-hooks` → `antigravity_hook_dispatch.normalize` → `Handler.record_antigravity_activity`。消息、工具摘要、图片：`read_antigravity_transcript`，优先读 `transcript_full.jsonl`；`PLANNER_RESPONSE` 里的工具调用压成一行摘要，`ERROR_MESSAGE` 显示为系统重试。模型来自钩子的 `modelName`。单轮 token：`turn_stats`。额度：`/api/antigravity-usage-limits`，由 `antigravity_statusline` 采样。 | `test_antigravity_sessions` 全部 5 个用例；`test_antigravity_http.test_sync_antigravity_sessions_discovers_existing_conversations_and_hides_children`、`test_hook_before_stdout_and_subagent_hooks_do_not_duplicate_cli_segment`；`test_reply_source.test_antigravity_app_ide_cli_dir_and_continuation`；`test_antigravity_statusline` 的 3 个用例；`test_antigravity_ui.cjs` | 共 10 个 Antigravity 会话（来源未拆分），有模型的 9 个、有单轮 token 的 10 个、有深度的 0 个。Sidecar 已配置并在线，插件已启用。经 App 直连通道的 3 次追问都已落地，并被看板从转录里读回，说明 App 会话的观测在生产中有效。 | 深度看不到，转录里没有这个字段（G12）。和 Codex、Claude 不同，代码上不受“本次开机以来”的时间窗限制：`sync_antigravity_sessions` 会把发现的全部人类会话加入列表。 |
| 2 看板追问 | 🟢 | **App 通道**：`Handler._handle_cli_host_followup`（`use_app_sidecar`）→ `AntigravitySidecarQueue.enqueue('send_message')` → Sidecar 执行 `agentapi send-message`。Sidecar 没连上时用 `wake_antigravity_app` 在后台唤起 App；15 秒内没被领取，`expire_stale_sidecar_jobs` 判为失败。完成与否靠 `Stop` 钩子和 `sync_antigravity_sessions` 的空闲检测判断。**CLI 通道**：首次追问 `mode='handoff'`，`cli_continuations.build_antigravity_handoff` 从 `transcript_full.jsonl` 生成交接包（放在数据目录的 `handoffs/` 下），新开一个 agy 会话，并经 `on_session_id` 调 `bind_child`；之后用 `--conversation <子会话>` 续写，App 侧有新轮次时由 `record_delta_segment` 带上增量。 | App 通道：`test_antigravity_app_sidecar.test_app_mode_followup_idle_busy_cancel_timeout_retry_and_outbox_reconcile`、`test_sidecar_worker_with_exe_and_path_forms_hyphen_prompt_and_error_log`、`test_blocking_agentapi_keeps_polling_preinvocation_promotes_running_stop_not_overwritten_and_clean_bubble_and_restart_uploads`。CLI 通道：`test_antigravity_http.test_zero_standby_stop_and_proactive_cli_followup_with_return_to_app_injection`、`test_busy_desktop_followup_queues_supports_cancel_and_auto_relays_on_stop`；`test_cross_device_sync.test_mobile_failed_followup_syncs_to_desktop_and_retry_replaces_and_auto_lands`。 | App 通道 3 次，涉及 2 个会话，全部落地。CLI 通道 0 次：没有任何 Antigravity 的续写映射。 | CLI 通道没有生产数据，按“取最弱”评为 🟢；单看 App 通道是 ✅（H9）。 |
| 3 看板新建 | 🟢 | `Handler.handle_create_antigravity_session`。App 通道：`enqueue('new_conversation')`，最多等 12 秒拿回会话 ID；或者由新会话的第一个钩子按 `<session-board-request>` 关联（`lookup_launch_request` → `_bind_antigravity_app_launch`）。Sidecar 不在线时返回 503，并提示去 Automations 面板启用。 | `test_antigravity_app_sidecar.test_new_session_returns_503_when_sidecar_unconnected`、`test_app_mode_confirmation_gate_and_ask_question_and_hook_launch_correlation`；`test_antigravity_sidecar_ui.cjs` | 无：目前没有看板新建的 Antigravity 会话。 | App 通道新建时不能选模型，但 `agentapi new-conversation` 支持 `--model=`（G12）。App 通道新建的会话被标为 `created_by_board`，切到 CLI 通道后再追问会走错路径（G3）。见 H11。 |
| 4 停止 | 🟢 | `Handler.handle_antigravity_stop`。CLI 通道的回合：`CliTurnRunner.interrupt`。App 通道里还没被 Sidecar 领取的追问：`cancel_unclaimed`。正在 App 里跑的回合（含 App 通道发出的追问）：登记到 `antigravity_stops`，由钩子执行——`PreToolUse` 拒绝工具调用，`PreInvocation` / `PostInvocation` 返回 `terminate`，`Stop` 放行（见 `Handler.antigravity_decide`）。 | `test_antigravity_app_sidecar.test_app_mode_stop_and_missed_stop_sync_fallback`；`test_antigravity_http.test_confirmation_gate_running_stop_and_board_launch`；`test_cli_turn_runner.test_interrupt_terminates_running_cli_process_group_immediately` | 无。 | 见 H10。 |
| 5 模型/深度 | 🟢² | CLI 通道传 `--model` / `--effort`；`sticky_model_effort` 只沿用深度。模型列表写死在前端 `AGY_MODELS`。App 通道把 model/effort 强制置空，前端禁用选择器并提示“沿用桌面端模型”。 | `test_antigravity_http.test_zero_standby_stop_and_proactive_cli_followup_with_return_to_app_injection`（断言模型和深度传入）；`test_sticky_model_effort.test_antigravity_only_reuses_effort`；`test_cross_device_sync.test_mobile_failed_followup_syncs_to_desktop_and_retry_replaces_and_auto_lands` | 0 次。 | 宿主有 `agy models` 子命令，可以用来替代写死的列表。 |
| 6 提问卡 | 🟢 | 看板发起的回合（CLI 通道的 `cli_runner`，或 App 通道追问进行中的 `app_sidecar_active`）里，`PreToolUse` 遇到 `ask_question` 时开票据 → `Handler.handle_antigravity_answer` → `antigravity_followups.answer_question_output`。App 原生回合只打上 `desktop_awaiting_question` 标记，列表显示“等待输入”，不接管。 | `test_antigravity_app_sidecar.test_app_mode_confirmation_gate_and_ask_question_and_hook_launch_correlation`；`test_antigravity_http.test_child_cli_question_routes_to_root_session_while_desktop_passes_through` | 无。 | App 通道下，钩子会把 App 里的这一轮挂起最长 62 分钟等看板作答，这期间 App 界面是什么样子未验证（H10）。 |
| 7 回传原端 | 🟢 | App 通道就在原会话里执行，不需要回传。CLI 通道：`_on_agy_complete` 调 `record_completed_cli_turn`；用户回到 App 发言时，`PreInvocation` 钩子返回 `injectSteps`（见 `Handler.antigravity_decide`）。 | `test_antigravity_http.test_zero_standby_stop_and_proactive_cli_followup_with_return_to_app_injection` | 0 次。 | — |
| 8 审批 | ❌ | CLI 通道固定 `--dangerously-skip-permissions`。`Handler.handle_antigravity_approval` 还在，但 `Handler.antigravity_decide` 不会创建 permission 票据。App 通道里的权限请求由 App 自己处理。 | — | — | 见 G6。 |

### 2.6 Antigravity 命令行（`agy`）

**来源识别。** 会话位于 `~/.gemini/antigravity-cli/brain/…`。钩子由同一个插件提供：插件经 `agy plugin install` 安装，最近一次安装报告显示 `hooks: 1 installed`。

**看板新建的会话。** 只有 CLI 通道下新建的会话属于这个端。

| 能力 | 状态 | 代码路径 | 测试 | 生产佐证 | 注意 |
|---|---|---|---|---|---|
| 1 观测 | 🟢 | 同 2.5 的发现与钩子。 | `test_reply_source.test_antigravity_app_ide_cli_dir_and_continuation`（命令行目录的回复标为 CLI）；`test_antigravity_sessions.test_discover_sessions_combines_summaries_db_and_brain_and_excludes_subagents`（含 `antigravity-cli` 的摘要库） | 分不出来源。 | 命令行会话在摘要库里的状态为空串时，运行与完成只靠钩子判断，`sync_antigravity_sessions` 的空闲纠正对它不起作用。 |
| 2 看板追问 | ❌ | **默认 App 通道**：和 App 会话一样，投给桌面端执行 `agentapi send-message <命令行会话 ID>`，代码不看来源（G1）。**CLI 通道**：`is_cli_root` 成立（路径含 `antigravity-cli`，或 `created_by_board`）且没有续写映射时，用 `mode='resume'`，即 `agy --conversation <原 ID>` 原地续写，不分叉、不登记子会话。 | 只有命令拼装：`test_cli_turn_runner.test_build_claude_and_antigravity_commands_support_modes_flags_and_dash_prompts` 断言了 `--conversation`。没有任何用例走“命令行来源会话 → resume”的路由。 | 分不出来源；也没有任何 Antigravity 的续写映射。 | 默认设置下的实际结果需要手动确认（H12）。 |
| 3 看板新建 | 🟢 | CLI 通道下 `Handler.handle_create_antigravity_session` 的 `agy` 分支：`CliTurnRunner` 从 stream-json 输出，或从首个带 `SESSION_BOARD_AGY_LAUNCH_ID` 的钩子拿到会话 ID，然后 `_bind_new_agy`。 | `test_antigravity_http.test_confirmation_gate_running_stop_and_board_launch`（纯聊天、带图新建） | 无。 | 默认通道下新建出来的是 App 会话。 |
| 4 停止 | 🟢 | CLI 通道的回合：`CliTurnRunner.interrupt`。终端里的原生回合：靠 2.5 里同一组钩子。 | 同 2.5（与来源无关）。 | 无。 | agy 命令行是否执行钩子返回的 `terminate`，未真机验证（R5）。 |
| 5 模型/深度 | ❌ | 默认通道对所有 Antigravity 会话禁用模型和深度选择（G1）；切到 CLI 通道后同 2.5。 | 同 2.5。 | 无。 | 切到 CLI 通道后为 🟢。 |
| 6 提问卡 | 🟢³ | CLI 通道 `cli_runner` 路径，同 2.5。 | 同 2.5。 | 无。 | 默认通道受 G1 影响。 |
| 7 回传原端 | 🟡 | 原地续写同一个会话，所以不记录待回传摘要。 | 无。 | 无。 | 用户回到仍开着的 agy 终端继续时，那个进程能否读到看板这一轮，未验证（G9、R2）。 |
| 8 审批 | ❌ | 同 2.5。 | — | — | 见 G6。 |

### 2.7 TRAE

**来源识别。** TRAE 只有 IDE，没有官方命令行。会话完全由钩子建立：`trae_hook.py` → `/internal/trae-hooks` → `session_hosts.normalize_trae`（只接原对话，`agent_type` 限 `solo_agent` / `chat` / `builder`）→ `trae_hook_dispatch.dispatch`。消息存在看板自己的 `trae_messages` 表里（`session_hosts.transcript`），只有钩子安装之后的用户发言和最终回答。

本机没有安装 TRAE：生产中 TRAE 会话为 0，TRAE 相关的表全为空，原生通道 `native_relays` 也为空。

| 能力 | 状态 | 代码路径 | 测试 | 生产佐证 | 注意 |
|---|---|---|---|---|---|
| 1 观测 | 🟢 | 见上。 | `test_trae_http.test_local_authentication_precedes_native_registration`、`test_real_native_ids_are_adapted_and_platform_metadata_reaches_board`；`test_reply_source.test_trae_assistant_messages_report_app_reply_source` | 无。 | 没有工具过程、图片、用量和模型（G15）。 |
| 2 看板追问 | 🟢 | `Handler.handle_followup` 的 trae 分支 → `TraeNativeBridge` → `session_hosts.enqueue`。投递有两条路：原生扩展（`trae_native_transport` 后台线程，由 `trae_native_extension` 接收 `send`），或者由原对话下一次 `UserPromptSubmit` / `Stop` 钩子领取（`session_hosts.claim`：Stop 时返回 `block` 并附原因，UserPromptSubmit 时返回 `additionalContext`）。 | `test_cross_device_sync.test_trae_followup_outbox_sync_and_dismiss`；`test_trae_native_relay.cjs` | 无。 | 会话正在运行时直接返回 409，不排队。不会产生子会话，也就没有合并问题。 |
| 3 看板新建 | ➖ | 没有官方命令行；`Handler.handle_create_thread` 只认 claude、antigravity 和 codex。 | — | — | 产品方案中也是“—”。 |
| 4 停止 | ➖ | 设计上在 TRAE 原对话里停止：`Handler.handle_interrupt` 返回 409 并给出提示。 | — | — | — |
| 5 模型/深度 | ➖ | 沿用原对话的设置；带模型或深度的追问返回 400。 | — | — | — |
| 6 提问卡 | ➖ | 没有可以桥接的结构化提问工具，代码里也没有这条路径。 | — | — | — |
| 7 回传原端 | ➖ | 追问本来就在原对话里执行。 | — | — | — |
| 8 审批 | ➖ | 产品方案不提供。`trae_approvals` 表只用来把命令授权绑定到原对话自己提出的命令上，不是看板审批卡。 | — | — | — |

## 3. 命令行与钩子契约

### 3.1 命令行参数、子命令与协议

| 宿主 · 版本 | 调用位置 | 代码依赖 | 当前版本是否存在 | 核对方式 |
|---|---|---|---|---|
| Claude Code 命令行 2.1.330 | `cli_turn_runner.build_claude_command` | `-p`、`--permission-mode bypassPermissions`、`--output-format stream-json`、`--verbose`、`--session-id`、`--name`、`--resume`、`--fork-session`、`--disallowedTools`、`--model`、`--effort`（low/medium/high/xhigh/max）、`--settings`、`--` | 全部存在 | `claude --help` |
| 同上 | `build_claude_command` 传入的 `--settings` 键 | `disabledMcpjsonServers`、`permissions.allow`、`permissions.blockReadsExemptPaths`、`statusLine` | 未核对（`--help` 不列出键名；`-p` 模式下设置校验失败会被静默忽略） | — |
| 同上 | `claude_integration` | `--version`；`plugin marketplace list --json`；`plugin marketplace add` / `update` / `remove`；`plugin list --json`；`plugin install <id> --scope user`；`plugin uninstall` | 全部存在 | `claude plugin … --help` |
| 同上 | `cli_turn_runner` 的 `_extract_*` 函数 | stream-json 字段：`session_id`、`type`（assistant / result）、`message.content[].text`、`result`、`is_error` | 未核对（需要真机输出） | — |
| Codex 0.167.0-alpha.3.2（ChatGPT App 内置；PATH 上的 `codex` 指向同一个可执行文件） | `app_server_bridge` | `codex app-server --listen stdio://` | 存在 | `codex app-server --help` |
| 同上 | `app_server_bridge`、`server.py`、`project_install` | App Server 方法：`initialize`、`initialized`、`thread/start`、`thread/resume`、`thread/fork`、`turn/start`、`turn/interrupt`、`model/list`、`account/rateLimits/read`、`thread/read`、`project/read`、`project/list`、`project/create`、`config/read`、`config/batchWrite`、`hooks/list` | 全部存在 | 导出的协议 Schema |
| 同上 | 同上 | 参数：`excludeTurns`、`approvalPolicy`、`sandbox`、`sandboxPolicy`（`dangerFullAccess` / `readOnly`）、`projectId`、`idempotencyKey`、`cwd`、`model`、`effort` | 全部存在 | 导出的协议 Schema |
| 同上 | `AppServerBridge.handle_message` | 服务端请求：`item/commandExecution/requestApproval`、`item/fileChange/requestApproval`、`execCommandApproval`、`applyPatchApproval`、`item/tool/requestUserInput`；通知：`item/agentMessage/delta`、`item/completed`、`turn/started`、`turn/completed`；审批答复值 `accept` | 全部存在。审批答复另有 `acceptForSession`、`decline`、`cancel`、`deny` | 导出的协议 Schema |
| 同上 | `AppServerBridge._handle_user_input_request` | 提问字段：`id`、`question`、`header`、`options`、`isSecret`、`isMultiSelect`、`autoResolutionMs`、`isOther` | `autoResolutionMs` 与 `isOther` 均存在于 `ToolRequestUserInputParams.json`（M2-4 已接入自动到期清理与自由文本作答）；`isMultiSelect` 不在 Schema 里，无害 | 导出的协议 Schema + `host_matrix_real_check.py` |
| 同上 | `project_install` | `codex plugin add <id> --json`、`codex plugin remove <id> --json` | 存在 | `codex plugin add|remove --help` |
| 同上 | `terminal_resume_command` | `codex resume <id>` | 存在 | `codex resume --help` |
| 同上 | `app_questions`、`app_controls` | App 内部 IPC（`~/.codex/ipc/ipc.sock`）：`thread-owner-discovery`、`thread-follower-interrupt-turn`（v4）、`thread-follower-submit-user-input`、`thread-follower-steer-turn`、`thread-stream-following-changed` | 无法离线核对（App 内部协议，没有公开文档，测试里只有假实现） | — |
| 同上 | `_read_codex_file_items` | rollout `session_meta.originator` 的取值 `Codex Desktop` / `codex_cli_rs` / `codex_exec` | ChatGPT App 资源里有 `Codex Desktop` 字符串，codex 二进制里有 `codex_cli_rs` 和 `codex_exec` | 字符串检查 |
| agy 1.5.14 | `cli_turn_runner.build_antigravity_command` / `tatai/hosts/antigravity/acp.py` | `--dangerously-skip-permissions`、`--output-format stream-json`、`--conversation`、`--add-dir`、`--model`、`--effort`、`--settings`、`--prompt=`（遗留回退）；`agy acp`（默认） | 全部存在 | `agy --help`、`agy acp --help` |
| 同上 | `antigravity_statusline.sample_now` | `agy --settings <json>`（打开一个空 TUI 采样额度） | 参数存在 | `agy --help` |
| 同上 | `antigravity_integration` | `plugin list --json`、`plugin validate <path> --json`、`plugin install <path>`、`plugin uninstall <name>` | 全部存在 | `agy plugin --help` |
| 同上（Sidecar 使用 App 提供的 agentapi） | `antigravity_app_sidecar.execute_job`、`resolve_agentapi` | `agentapi send-message <id> <content>`、`agentapi new-conversation [--model=<id>] -- <prompt>`；环境变量 `ANTIGRAVITY_AGENTAPI_EXE` | 全部存在（M2-4 已核对 `agy agentapi new-conversation --help` 确认 `--model=<flash_lite\|flash\|pro\|model_id>` 并接入 G12）。App 的 `language_server` 和 `agy` 二进制里都有 `ANTIGRAVITY_AGENTAPI_EXE` | `agy agentapi new-conversation --help`、`host_matrix_real_check.py` |
| Antigravity App 2.34.0 | `sidecars/app_bridge/sidecar.json`、`_antigravity_sidecar_configured` | Sidecar 约定：`command`、`args`、`restart_policy`、`display_name`；`~/.gemini/config/config.json` 的 `sidecars` 键 | 生产中 `sidecar_configured` 和 `sidecar_connected` 都为 true，间接说明可用 | 生产 `GET /api/sessions` |
| TRAE（未安装） | `trae_native_install` | TRAE 自带命令行的 `--list-extensions --show-versions`、`--install-extension`、`--uninstall-extension` | 无法核对 | — |

### 3.2 钩子事件

| 插件 | 插件声明（hooks.json） | 代码处理 | 当前宿主版本是否支持 | 一致 |
|---|---|---|---|---|
| Codex：`plugins/session-board/hooks/hooks.json` | `SessionStart`、`UserPromptSubmit`（`additionalContextLimit` 16000）、`PreToolUse`（`*`）、`Stop`、`Interrupt` | `scripts/hook.py` 和 `board_hook_dispatch` 的 `EVENTS` 都是这五个；`Handler.handle_board_hook` 只用 `UserPromptSubmit` 和 `Interrupt` 更新状态 | codex 二进制的事件枚举包含这五个（另有 `PreModelRequest`、`PostModelRequest`、`PermissionRequest`、`PostToolUse`、`PreCompact`、`PostCompact`、`SessionEnd`、`SubagentStart`、`SubagentStop`），也识别 `additionalContextLimit` 和 `PLUGIN_ROOT` | ✓ |
| Claude：`plugins/session-board-claude/hooks/hooks.json` | `SessionStart`、`UserPromptSubmit`、`Notification`、`SubagentStop`、`SessionEnd`、`Stop`、`StopFailure`、`PostToolUse`（`*`）、`PreToolUse`（`*`，超时 3780 秒）、`PermissionRequest`（`*`） | `claude_hook_dispatch.EVENTS` 是同样的十个 | claude 二进制里有全部事件名，以及 `CLAUDE_PLUGIN_ROOT`、`hookSpecificOutput`、`additionalContext`、`session_title`、`prompt_id`、`entrypoint` | ✓（客户端的 `--rewake` 异步模式没在 hooks.json 里注册，属于遗留代码） |
| Antigravity：`plugins/session-board-antigravity/hooks.json` | `SessionStart`、`PreInvocation`、`PostInvocation`、`PostToolUse`（`*`）、`PreToolUse`（`*`，超时 3780 秒）、`Stop`；事件名由 `--event` 参数传入 | `antigravity_hook_dispatch.EVENTS` 是同样的六个；`antigravity_hook_client` 对每个事件都输出合法的 ProtoJSON | agy 二进制里有 `PreInvocation`、`PostInvocation`、`PreToolUse`、`PostToolUse`、`SessionStart`、`stop_hook`，以及代码读取的全部字段名（`hookEventName`、`conversationId`、`transcriptPath`、`toolCall`、`terminationReason`、`fullyIdle`、`invocationNum`、`executionNum`、`stepIdx`、`lastUserInput`、`modelName`、`workspacePaths`、`injectSteps`、`TERMINAL_CUSTOM_HOOK`、`USER_CANCELED`）。生产佐证：会话最后事件里有 `Stop` 8 次、`PreInvocation` 1 次 | ✓ |
| TRAE：`trae_integration` 写入用户设置 | `SessionStart`、`UserPromptSubmit`、`PreToolUse`（`*`）、`Stop` | `session_hosts.normalize_trae` 接受这四个，另外还接受 `PostToolUse` 和 `Notification` | 未安装，无法核对 | ✓（代码内部一致） |
| 遗留：仓库根目录的 `hooks/hooks.json` | 与 Codex 插件相同的五个事件，直接调用 `scripts/hook.py`，超时 4 秒 | 安装器不打包它：`project_install.PLUGIN_NAMES` 只有 `plugins/session-board` | — | 已在 M2-4 删除（G14） |

## 4. 缺口与缺陷清单

严重程度：**高**＝违背产品承诺、会静默失败或有安全影响；**中**＝能力不完整，或核心路径没有验证；**低**＝显示问题、遗留代码、文档不一致。

| 编号 | 所属端 · 能力 | 现象与依据 | 严重程度 | 建议的修复方向 | v1.0 修复进展 |
|---|---|---|---|---|---|
| G1 | Antigravity 命令行（以及 IDE）· 追问、模型/深度、提问卡 | 通道是全局开关。默认的 App 通道下，`Handler._handle_cli_host_followup` 对**所有** Antigravity 会话都用 Sidecar 执行 `agentapi send-message`，不看会话来源；命令行会话（`antigravity-cli` 目录）因此被投给桌面端。同时 model/effort 被强制置空，前端禁用选择器。产品方案承诺命令行端用 `agy --conversation`，默认设置下做不到。CLI 通道下的 resume 路由也没有测试。依据：`server.py` 的 `_handle_cli_host_followup`、`dispatch_antigravity_sidecar_followup`、`launch_cli_followup_spec`。 | 高 | 按会话来源路由：命令行和 IDE 会话走 `agy --conversation`，App 会话走 Sidecar。可以先用 `agentapi get-conversation-metadata` 判断桌面端认不认识这个会话。通道改成按端配置，与 D7 的按端权限一致。补上“命令行来源 → resume”的测试。 | **已修复（M1-4 / `ede2553`）**：`tatai/hosts/origins.py` 与 `tatai/hosts/antigravity/state.py:effective_antigravity_transport` 按 `origin`/`endpoint` 分流（命令行/IDE 走 CLI/ACP 通道，App 走 Sidecar）；覆盖测试 `tests/test_session_origins.py`、`tests/test_host_adapters.py`。 |
| G2 | 全部端 · 观测、权限 | 会话来源（App / 命令行 / 看板新建）没有持久化，`/api/sessions` 也不返回。Codex 的来源只在读转录时临时算出 `file_source`，Antigravity 的来源只体现在路径里，Claude 只有 `desktop_local_id`，Claude 的 `entrypoint`（`cli` / `sdk-cli` / `claude-desktop`）只用于回复标记。后果：D7 要求的“按来源判定端”没有数据可依；健康面板和统计做不到按端；本次的生产数据拆不开 Codex 和 Antigravity；SDK 和自动化脚本跑的 `claude -p` 会被当作用户的命令行会话。 | 高 | 在宿主适配层算出 `origin`（宿主＋app / cli / sdk / board），写入 observed-sessions 并在列表接口返回；作为 M1-4 `capabilities()` 和 M2-2 按端权限的输入。 | **已修复（M1-4 / `ede2553`）**：`tatai/hosts/origins.py` 统一计算并持久化 `origin`/`endpoint`/`sub_origin`（经 `board-state.sqlite3` 保存并在 `/api/sessions` 返回）；覆盖测试 `tests/test_session_origins.py`。 |
| G3 | Antigravity App · 新建之后切换通道 | App 通道新建的会话被标 `created_by_board`（`_bind_antigravity_app_launch`）。`launch_cli_followup_spec` 把 `created_by_board` 当成“命令行根会话”（`is_cli_root`），所以切到 CLI 通道后再追问，会执行 `agy --conversation <桌面端会话 ID>`。 | 中 | 改用 G2 的来源字段判断，不再用 `created_by_board`。 | **已修复（M1-4 / `ede2553`）**：路由改由 `origin`/`endpoint` 决定，不再用 `created_by_board` 推断命令行根会话；覆盖测试 `tests/test_session_origins.py`。 |
| G4 | Codex App、Codex 命令行 · 停止 | 看板发起回合的 `AppServerBridge.interrupt`（`turn/interrupt`）没有任何测试。终端原生回合的停止也走 App IPC（`thread-follower-interrupt-turn`），App 不拥有终端会话时预计返回 503。 | 中 | 补测试；对终端原生回合明确提示“请在终端里停止”，或者另找可行的通道（R6）。 | **已修复（M2-4）**：`scripts/app_server_bridge.py` 补齐 `turn/interrupt` 超时收敛与进程清理；`tatai/web/handlers/followups.py:handle_interrupt` 对 Codex `origin=='cli'` 及 IPC 无桌面端接管的原生回合返回友好中文 409 提示（指引在终端按 `Ctrl+C`）；覆盖测试 `tests/test_host_gaps.py:G4CodexStopTests`。真机 R4/R6 待受控实机核验。 |
| G5 | Codex 两端 · 模型/深度、新建 | 当前路径（`AppServerBridge` 在 `turn/start` 里带 model/effort）没有测试断言；`test_model_runtime` 覆盖的是已经不用的 `AppNativeBridge`。看板新建 Codex 会话时不接受模型和深度：`Handler.handle_create_thread` 不读，前端也不发。生产中 0 次带模型的 Codex 追问。 | 中 | 补测试；新建会话也支持选模型和深度。 | **后端已修复（M2-4），前端对接中（M4-1/2/3）**：`tatai/web/handlers/codex.py:handle_create_thread` 支持可选 `model`/`effort` 校验、透传给 `AppServerBridge`（`thread/start` + `turn/start`）并持久化到会话元数据；补齐 `thread/start`、`thread/resume`、`thread/fork`、`turn/start` 传参断言；覆盖测试 `tests/test_host_gaps.py:G5CodexModelEffortTests`。 |
| G6 | 全部端 · 审批 | 三家看板发起的回合都硬编码免授权：Codex 是 `approvalPolicy: never` 加自动 `accept`，Claude 是 `bypassPermissions`，Antigravity 是 `--dangerously-skip-permissions`。`Handler.handle_claude_approval`、`Handler.handle_antigravity_approval` 和 Codex 的 `needs_approval` 都是没有入口的残留路径，不会产生 permission 票据。旧架构在 11-10～11-19 有 14 次远程审批，当前代码已经没有这个能力。 | 高 | 交给 M0-3 和 M2-3。可以利用的线索：claude 有 `--permission-mode`（acceptEdits / auto / manual / dontAsk / plan）和 `-p` 模式下的 `--permission-prompts host|none`；agy 有 `--mode accept-edits|auto|plan`；Codex 有 App Server 的 `approvalPolicy`、`item/*/requestApproval`（含 `acceptForSession`）和钩子 `PermissionRequest`。 | **已修复（M2-2 / `337b3a5` + M2-3 / `9acdc07` + M4-4 / `d8cbec0`）**：落地 `ask`/`auto_edit`/`turbo` 三档权限与统一审批票据（Codex App Server、Claude `stdio`、Antigravity `agy acp`），支持看板与飞书卡片双向审批；覆盖测试 `tests/test_approvals.py`、`tests/test_permission_tiers.py`、`tests/test_antigravity_acp.py`、`tests/test_approval_cards_ui.cjs`。 |
| G7 | Claude App · 新建 | 看板只能新建 `claude -p` 命令行会话（`entrypoint` 为 `sdk-cli`），没有在 Claude App 里建会话的路径；产品矩阵对 Claude App 却承诺了 ✓。 | 中 | 在产品里如实说明“看板新建的 Claude 会话属于命令行端”，或者调研从 App 侧打开它。遗留代码 `claude_app_wake.app_link` 有 `claude://code/continue?session=` 形式的深链接，可以作为线索。先做 H7。 | **产品边界明确化（M4-1/2/3 前端同步提示）**：新建 Claude 会话固定标记 `origin='board'`、`endpoint='claude_cli'`，前端新建面板明确说明其运行于 Claude Code 命令行端；桌面端可见性仍列于手动清单 H7。 |
| G8 | 全部端 · 生产佐证 | 当前架构的多条核心路径在生产中从未发生过：Claude 分叉续写（`cli_child_map` 为空，App 和终端来源的会话都没有当前路径的追问）、Codex 分叉（0 次）、Antigravity CLI 通道（0 次）、所有提问卡（0 次）、TRAE（本机未安装，0 个会话）。298 条 Claude 追问来自已经退役的 Stop 钩子投递架构（`claude_followups` 队列，当前代码不再写入）。 | 中 | 在 M2-4 之前把本表的 🟢 格子做一次真机验收（第 5 节）；M5-2 建回放样本和定期真机冒烟。 | **受控脚本已交付（M2-4）+ 回放库推进中（M5-2）**：新增 `tools/host_matrix_real_check.py`（受 `TATAI_REAL_HOST_TESTS=1` 门控）并已完成四家宿主 `--offline-contracts` 离线复核；涉及桌面图形界面的 H1–H14 仍需主人手工核验。 |
| G9 | Codex 命令行、Antigravity 命令行 · 追问、回传 | 原会话还在终端里开着时，看板直接续写同一个会话（Codex 用 `thread/resume`，agy 用 `--conversation`）。终端进程内存里的历史不含看板这一轮；回到终端继续时上下文里有没有它、会不会写冲突，都未验证。这两种情况也不会记录待回传摘要，摘要只在分叉时记录。 | 中 | 先做真机实验 R2、R3；必要时对命令行来源也改为“分叉＋回传”。 | **待真机实验 R2/R3 确认**：为避免污染主人正在使用的终端/桌面会话，M2-4 仅完成离线契约核对，保留 R2/R3 供主人或显式真机窗口验证。 |
| G10 | Claude 两端 · 观测 | `claude_sessions.turn_stats` 把宿主合成消息的模型名 `<synthetic>` 当成会话模型。生产中有 5 个 Claude 会话的模型是 `<synthetic>`。 | 低 | 忽略 `<synthetic>`，保留上一个真实的模型名。 | **已修复（M0-5 + M2-4 加固）**：`scripts/observed_sessions.py:clean_model_name` 与 `scripts/claude_sessions.py:turn_stats` 过滤 `<synthetic>` 及空白/占位名并保留上次真实模型；`tatai/hosts/claude/metadata.py:apply_claude_metadata` 清理历史残留假模型名；覆盖测试 `tests/test_claude_sessions.py`、`tests/test_host_gaps.py:G10ClaudeSyntheticModelTests`。 |
| G11 | Codex 两端、Claude 两端 · 观测（工具过程） | Codex 只渲染 message 类条目，不含 function_call 和工具输出；Claude 只取 text 块，不含 tool_use 和 tool_result。只有 Antigravity 有工具调用摘要。 | 低 | 并入 M4-6 的“统一工具调用展示”。 | **已修复（M4-6 / `4b36815`）**：三家宿主统一解析 `tool_steps` 并在前端折叠展示；覆盖测试 `tests/test_tool_steps_and_pins.py`。 |
| G12 | Antigravity 两端 · 观测、新建 | 转录里没有深度字段，生产中 10 个会话的深度全空。App 通道新建会话时不能选模型，而 `agentapi new-conversation --model=` 支持。 | 低 | 显示“深度未知”；App 通道新建时支持选模型。 | **后端已修复（M2-4），前端对接中（M4-1/2/3）**：`tatai/web/handlers/antigravity.py`、`tatai/hosts/antigravity/sidecar.py`、`tatai/hosts/antigravity/app.py` 与 `scripts/antigravity_app_sidecar.py` 在 App Sidecar 新建会话时校验并向 `agentapi new-conversation` 传递 `--model=<model>`（离线 `--help` 已确认，未传时 100% 兼容）；覆盖测试 `tests/test_host_gaps.py:G12AntigravityAppNewSessionModelTests`。 |
| G13 | 全部端 · 观测可靠性 | `service-control.log` 在 11-11～11-21 记录了 119 次钩子客户端 `ensure_server` 失败：lsof 超时 37 次、启动中 30 次、等待超时 20 次、运行时版本不符而拒绝替换 17 次、LaunchAgent 校验失败 7 次、ps / launchctl 超时 7 次、多进程监听 1 次。这些时刻的钩子事件会被丢弃（钩子按设计 fail-open）。另有 `metadata.log` 7 次 Codex App Server 超时、`companion.log` 1 次模型刷新超时。 | 中 | 健康面板显示最近的钩子失败；钩子事件在本地暂存，看板恢复后重放。 | **已修复（M2-4 暂存重放 + M4-2 健康面板）**：新增 `tatai/core/hook_spool.py`（`<DATA_DIR>/hook-spool/*.json`，`0700`/`0600`、`O_NOFOLLOW` 防符号链接、256 KiB / 500 条 / 24h 上限，仅暂存纯观测非阻塞事件），接入四家钩子脚本离线写入与 `tatai/core/events.py:watch_board_events` 周期按序重放（跳过早于活跃状态的过期事件）；覆盖测试 `tests/test_host_gaps.py:G13HookSpoolTests`。 |
| G14 | 文档与遗留代码 | 产品方案把 Claude 命令行的追问写成 `claude -p --resume`，实际上对终端来源的会话一律分叉，只有看板新建的会话才原地 `--resume`。README 写的是 `agy -p`，实际用的是 `--prompt=`（`--print` 的别名，效果相同）。遗留路径：`claude_followups` 队列投递、`hand_off_stale_claude_followups`（用 screen 启动）、`wake_claude_app_sessions`、`AppNativeBridge`、Claude 钩子的 `--rewake` 监听、`antigravity_launch.launch`、仓库根目录的 `hooks/hooks.json`。 | 低 | M1 拆分时清理遗留代码；同步修正产品方案第 3 节和 README。 | **已清理无调用死代码并校正说明（M2-4）**：删除仓库根 `hooks/hooks.json`、`tatai/hosts/claude/legacy.py:CLAUDE_UNSUPPORTED`、`scripts/antigravity_launch.py:{launch,clean_environment}` 与 `scripts/claude_hook_dispatch.py:dispatch`；保留仍有存量测试直接引用的兼容符号（`wake_claude_app_sessions`、`hand_off_stale_claude_followups`、`AppNativeBridge`、`--rewake`）；实际架构为 Claude 终端/App 追问统一分叉（`--fork-session`）、仅看板新建原地 `--resume`，Antigravity CLI 默认 `agy acp`（遗留回退 `agy --prompt=`）；覆盖测试 `tests/test_host_gaps.py:G14LegacyCleanupTests`。 |
| G15 | TRAE · 观测 | 只记录钩子安装之后的用户发言和最终回答（`last_assistant_message`），没有工具过程、图片、用量和模型；本机没有安装 TRAE。 | 低 | 在产品里如实展示 TRAE 的能力边界；找一台装了 TRAE 的机器做 H14。 | **产品边界明确化（M4-1/2/3 前端同步提示）**：如实展示 TRAE 观测与停止/模型切换边界；本机未安装 TRAE，待装机环境做 H14。 |
| G16 | Codex 两端 · 提问卡 | 新版 `item/tool/requestUserInput` 带有 `autoResolutionMs`（到时自动结束）和 `isOther`（允许自由填写），看板没有处理：看板按最长 3600 秒等待，问题已被自动结束时，问题卡可能还挂着。 | 低 | 按 `autoResolutionMs` 设置截止时间；支持“其他”选项。 | **后端已修复（M2-4），前端对接中（M4-1/2/3）**：`scripts/app_server_bridge.py:_handle_user_input_request` 读取 `autoResolutionMs` 设置 `expires_at` 并在到期未答时自动清理挂起问题卡，同时透传题目/选项级 `isOther`；`answer_question` 与 `tatai/web/handlers/followups.py:handle_question_answer` 支持自由文本及结构化 `{"other": ...}` 作答，且已过期问题返回 409 不误走 App IPC；覆盖测试 `tests/test_host_gaps.py:G16CodexQuestionCardTests`。 |

## 5. 需要主人手动验证的清单

以下 14 条只能通过图形界面确认。请用生产看板做，每条用一句话的提示词即可。“预期”是根据代码推断的结果；实际结果和预期不同时，请记下来。

| 编号 | 端 | 步骤 | 预期 |
|---|---|---|---|
| H1 | Codex App | 在看板点「新建」，选 Codex 和一个已有的 Codex 项目，发“回复 OK”。完成后打开 ChatGPT 桌面端的 Codex 侧栏。 | 该项目下出现这条会话，内容包含看板发的那句和回复；在 App 里再发一句能正常接上。 |
| H2 | Codex App | 在 App 里开一个会话聊一句，然后切到别的会话，不要停留在它上面。在看板对它追问“回复 A”。完成后回 App 打开它，再发“上一轮你回复了什么”。 | App 里能看到看板那一轮；回答是 A。 |
| H3 | Codex App | 让一个会话停留在 App 前台。在看板对它追问“记住暗号 B”。完成后在 App 里发“暗号是什么”。 | 看板左侧仍然只有一条；App 回答 B（经钩子注入）。App 里不显示看板那一轮属于正常。 |
| H4 | Codex App | 在 App 里让它执行一个长命令（例如 `sleep 60`），在看板上对该会话点「停止」。 | App 中该回合显示已中断；看板提示“本轮任务已中断”，状态变为已完成。 |
| H5 | Codex App | 在 App 里让模型用结构化提问问你“选 A 还是 B”，然后在看板上作答。 | 看板出现问题卡；作答后 App 里的问题消失，任务继续执行。 |
| H6 | Claude App | 在 Claude App 的 Code 标签页开一个会话说一句。在看板追问“记住暗号 C”。完成后回到 App 发“暗号是什么”。 | 看板的同一条会话里出现带 CLI 标记的看板轮次，左侧没有第二条；App 回答 C。 |
| H7 | Claude App | 在看板新建一个 Claude 会话（选已信任的项目），完成后打开 Claude App 的 Code 标签页。 | App 里看不到这个会话。如果能看到、并且可以继续，请记下来，这会改变 G7 的结论。 |
| H8 | Claude App | 在 Claude App 里让它做一个会连续调用多个工具的任务，中途在看板点「停止」。 | 在下一次工具调用时停下，App 显示被钩子终止的提示；看板状态变为已完成。 |
| H9 | Antigravity App | 确认 Antigravity 左侧 Automations 面板已启用「SessionBoard App Bridge」。在 App 里开一个会话说一句，然后在看板追问“回复 D”。 | App 的原会话里出现这条追问并执行；看板显示回复；左侧只有一条。 |
| H10 | Antigravity App | 在看板追问“先用提问工具问我选 A 还是 B，再继续”，在看板作答。再追问一个长任务，然后在看板点「停止」。 | 看板出现问题卡，作答后 App 继续执行。请记下 App 里是否同时弹出了原生的提问界面。停止后 App 中这一轮终止。 |
| H11 | Antigravity App | 保持默认的「App 原会话直连」通道，在看板新建 Antigravity 会话，发“回复 E”。 | Antigravity App 侧栏出现新会话；看板绑定到同一个会话，并显示回复。 |
| H12 | Antigravity 命令行 | 在任意临时目录的终端里运行 `agy`，说一句后退出。在看板找到这个会话，保持默认通道，追问“回复 F”。然后把通道切到 Turbo CLI，再追问一次。 | 第一次预计会失败，或者投到了别处：请记下看板的提示，以及 Antigravity App 里有没有冒出新会话。第二次预计在原命令行会话里接上，并且用 `agy --conversation <id>` 能看到。 |
| H13 | Antigravity IDE | 只在装了 IDE 时做：在 IDE 里开一个会话说一句，确认它出现在看板上；保持默认通道追问“回复 G”。 | 会话能被观测到；追问的结果请记下（这一项与 G1 相关）。 |
| H14 | TRAE | 在装了 TRAE 的机器上启用 TRAE 集成，在 TRAE 原对话里发一句，然后在看板追问“回复 H”。 | 看板出现该对话；追问在 TRAE 原对话中执行，看板显示回复。 |

**需要真机实验、但不需要图形界面的项目**（不计入上面 14 条，可以由后续任务的代理在临时目录里做，受 `agent-rules.md` 第 4 节约束）：

- R1：`claude -p --resume X --fork-session --session-id Y` 在 2.1.330 上能否正常分叉；`-p` 模式下 AskUserQuestion 是否可用，`PreToolUse` 返回的 `updatedInput.answers` 是否被采纳。
- R2：`agy --conversation <命令行会话> --prompt=…` 能否原地续写；终端里的 agy 进程仍开着时，回到它继续能否看到看板那一轮。
- R3：终端 TUI 正打开某个 Codex 会话时，对它 `thread/resume` 会不会报 active writer；如果不报，TUI 里能否看到看板那一轮。
- R4：对看板发起的 Codex 回合调用 `turn/interrupt` 能否停下（G4）。
- R5：agy 命令行是否执行插件钩子返回的 `terminate` 和 `injectSteps`。
- R6：Codex 终端原生回合能否经 App IPC 停止和答题。

## 6. 已验证版本的起点

本表的结论基于以下版本。宿主升级后，第 3 节的契约需要重新核对。

| 组件 | 版本 | 来源 |
|---|---|---|
| ChatGPT 桌面端（Codex App） | 26.1103.60933 | `Info.plist` |
| Codex 命令行 / App Server | codex-cli 0.167.0-alpha.3.2（App 内置；PATH 上的 `codex` 指向同一个可执行文件） | `codex --version` |
| Claude 桌面端 | 6.28899.2（内置 Claude Code 目录：2.1.325、2.1.328） | `Info.plist`；`~/Library/Application Support/Claude/claude-code/` 的目录名 |
| Claude Code 命令行 | 2.1.330 | `claude --version` |
| Antigravity 桌面端（2.0） | 2.34.0 | `Info.plist` |
| Antigravity 命令行 | agy 1.5.14 | `agy --version` |
| Antigravity IDE | 未安装 | — |
| TRAE | 未安装 | — |
| 看板插件 | Codex `session-board` 1.0.0；Claude `session-board-claude@session-board-local` 1.3.0；Antigravity `session-board-antigravity` 1.1.0 | `plugins/*/` 下的清单；`*-integration.json` |
| 看板代码 | `tatai-v1` @ `6530457`（等同 tag `tatai-baseline-1` 加上执行计划文档） | `git log` |

## 附录 A　生产数据统计（只读，聚合）

时间窗：2026-11-10 至 2026-11-21。只统计数量与类型，不含会话内容。

**观测**

- `observed-sessions.json`：111 个会话，其中 Codex 20、Claude 81、Antigravity 10、TRAE 0。`GET /api/sessions` 同样是 111 个，按宿主原生 ID 没有重复条目。
  - Claude：带 `desktop_local_id` 的（App）20 个，看板新建 2 个，其余 59 个（命令行或自动化，看板未细分）。
  - Codex：看板新建 4 个，其余 16 个（App / 命令行未拆分）。
  - Antigravity：10 个，看板新建 0 个（App / IDE / 命令行未拆分）。
  - 字段覆盖：模型 Codex 17、Claude 79（其中 5 个是 `<synthetic>`）、Antigravity 9；深度 Codex 17、Claude 75、Antigravity 0；单轮 token Codex 17、Claude 79、Antigravity 10。
- `session_hosts` 注册数：Claude 93、Antigravity 57。多出来的部分包括被排除的子代理会话和续写子会话。
- 宿主状态（`GET /api/sessions`）：Claude 为 `cli+hooks` / `hooks_observed`；Antigravity 为 `app+hooks`，`sidecar_configured`、`sidecar_connected`、`plugin_enabled` 都为 true；TRAE 为 `not_connected`；`relay_connected` 为 true（Codex App 里的插件中继在线）。

**追问**

- `followup-requests.json`：共 326 次被接受的追问。Claude 306 次（App 来源 123、其他来源 175、看板新建 8），Codex 15 次（7 个会话），Antigravity 5 次（4 个会话）。11-20 及以前的 Claude 追问走的是旧架构。
- `board_outbox`（当前架构，只有 11-21 的数据）：13 条，状态全部为已投递，且全部落地（在宿主转录中找到），`failed` 0 条。按宿主：Claude 8 条（1 个看板新建会话，其中 2 条选了模型或深度），Antigravity 3 条（2 个会话，App 通道），Codex 2 条（1 个会话）。
- `cli_continuations`：1 行，是 Codex 的原地续写（已同步计数推进，没有子会话）。`cli_child_map`：0 行。
- 旧架构 `claude_requests`（11-10～11-20）：298 条，涉及 38 个会话。completed 282、uncertain 6、moved 6、canceled 4。错误类型：“未观察到续写：原会话直接开始了新的一轮”3 次，“原会话已结束”2 次，“已在看板上停止本轮任务”1 次。旧 `antigravity_requests`：1 条，completed。
- TRAE 相关的表（`trae_turns`、`trae_requests`、`trae_messages`、`trae_approvals`、`trae_channel_probes`）全为空。

**审批与提问（旧架构）**

- `claude-remote-decisions.log`（11-10～11-19）：14 次。同意 Read 9 次、拒绝 Read 2 次、同意 Bash 2 次、同意 AskUserQuestion 1 次；远程 13 次、本机 1 次。

**日志**

- `service-control.log`（11-11～11-21）：119 条 `ensure_server` 失败，分类见 G13。
- `metadata.log`：7 条，都是“等待 Codex App Server 响应超时”。
- `companion.log`：1 条，Codex 模型列表刷新超时。
- `server.log`：8576 行，大部分是飞书通知的网络错误（不在本任务范围）和系统 malloc 提示。55 个异常栈里，除 1 个外都是客户端提前断开（BrokenPipe / ConnectionReset），涉及 `do_GET`、`handle_claude_wait`、`handle_claude_hook`、`handle_antigravity_hook`。那 1 个是 11-13 旧版本新建 Codex 会话时的 TypeError，当前代码已经修复。

**安装报告**

- `claude-install-reports`：57 次，成功 56 次，最近一次是 11-21，插件版本 1.3.0。
- `antigravity-install-reports`：16 次，全部成功，最近一次是 11-21，插件版本 1.1.0。
- `install-reports`：111 次，成功 107 次。

## 附录 B　本次运行过的命令（摘要）

- 宿主：`claude --version`、`claude --help`、`claude plugin [install|list|marketplace [list]] --help`；`codex --version`（App 内置的和 PATH 上的各一次）、`codex --help`、`codex app-server --help`、`codex app-server generate-json-schema --help`、`codex plugin [add|remove] --help`、`codex resume --help`；`CODEX_HOME=<临时目录> codex app-server generate-json-schema --experimental --out <临时目录>`；`agy --version`、`agy --help`、`agy plugin --help`、`agy agentapi --help`。全部先清除了 `agent-rules.md` 第 3 节列出的环境变量。
- 二进制字符串检查：对 codex、claude、agy 和 Antigravity App 内置的可执行文件运行 `strings` / `grep -c`，只读，不执行。
- 测试：`python3 -m unittest discover -s tests -p "test_*.py"`（405 个，2 个已知失败）；`node tests/*.cjs`（14 个全部通过）。
- 生产数据：用只读脚本读取第 0.3 节列出的文件（SQLite 以 `mode=ro` 打开），以及一次 `GET /api/sessions`。没有读取 `token`、`tunnel-ed25519`、`feishu-config*.json`、`remote-personal-url`。
