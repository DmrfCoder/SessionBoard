# SessionBoard

独立的 Codex / TRAE / Claude / Antigravity 会话看板。代码、运行时、插件、数据和发布均不依赖 LarkAI。

## 运行与安装

- 本地地址：`http://127.0.0.1:50544/`。
- 数据：`~/.codex/session-board-ui/`，保留图片、未读、确认设置、请求记录、续写映射（`cli_continuations`）、TRAE 历史、Claude 与 Antigravity 集成登记。
- 自启项：`com.codex.session-board-ui`。
- 完整安装/升级：`python3 scripts/project_lifecycle.py install`；恢复此前登记的 TRAE、Claude 与 Antigravity 集成。仅更新后台与 Codex 插件可使用 `python3 scripts/project_install.py --apply`。
  - `--no-codex-plugin`：只装后台服务和运行时，不改 Codex 配置（例如只用 Claude 或 Antigravity 的机器）。之后的 `install` 沿用上次的选择；`--codex-plugin` 可重新加上。
  - `--claude`：安装时同时启用 Claude 插件。
  - `--antigravity`：安装时同时启用 Antigravity 插件。
- Claude 插件单独管理：
  - 启用 / 升级：`python3 scripts/project_lifecycle.py claude-enable`
  - 停用：`python3 scripts/project_lifecycle.py claude-disable`（之后的 `install` 不再恢复它）
  - 状态：`python3 scripts/project_lifecycle.py claude-status`
- Antigravity 插件单独管理：
  - 启用 / 升级：`python3 scripts/project_lifecycle.py antigravity-enable`
  - 停用：`python3 scripts/project_lifecycle.py antigravity-disable`（之后的 `install` 不再恢复它）
  - 状态：`python3 scripts/project_lifecycle.py antigravity-status`
- 重启：`python3 scripts/project_lifecycle.py restart`。
- 卸载：`python3 scripts/project_lifecycle.py uninstall`；保留用户数据，Claude 与 Antigravity 选择也保留，重新 `install` 时恢复。
- 重新安装沿用原数据，独立回滚使用安装报告中前一不可变运行时。

### 外网访问（每台 Mac 一个地址）

- 每台 Mac 通过 SSH 反向隧道把本机看板（50544）转发到 jofun.net 服务器上自己的端口，服务器上的网关按路径区分：原 Mac 为 `/condex/`（隧道端口 50542），Mac mini 为 `/condex-mini/`（隧道端口 50552、网关 50553）。
- 本机配置都在数据目录：`remote-personal-url`（本机个人链接；存在时安装程序会创建隧道自启项 `com.codex.session-board-tunnel`）、`tunnel-remote-port`（服务器端口，默认 50542）、`tunnel-ed25519`（隧道专用密钥；服务器 `authorized_keys` 中限制为只能监听本机端口、不能登录 shell）。
- 新增一台 Mac：在服务器上执行 `deploy/add_mac_gateway.sh`（可用 `NAME`、`GW_PORT`、`TUNNEL_PORT` 指定路径和端口），再在该 Mac 写好上述三个文件后执行 `install`。
- 查看本机个人链接：`cat ~/.codex/session-board-ui/remote-personal-url`。

## 三宿主统一工作流（App 实时观测 + Turbo CLI 主动续写 + 同会话合并）

Codex（ChatGPT）、Claude 与 Antigravity 采用统一的主动执行架构（TRAE 为纯 GUI IDE，保持原对话钩子桥接）：

- **桌面端零阻塞实时观测**：读取各宿主原生会话记录文件展示对话、工具过程、图片附件与剩余配额；桌面端回合结束立即释放（不挂起 `Stop` 待命窗口，不拦截本机权限弹窗）。
- **看板追问与新建默认 Turbo 免授权主动执行**：
  - **Codex (`codex app-server`)**：默认传入 `approvalPolicy: "never"` 与 `sandbox: "danger-full-access"`；优先直连 `thread/resume` 原会话，若桌面端正打开该会话锁写则自动毫秒级回退为 `thread/fork`，无需依赖伴随进程在线。
  - **Claude (`claude -p`)**：默认传入 `--permission-mode bypassPermissions --output-format stream-json --verbose`；首次追问桌面会话使用 `--resume <app_id> --fork-session --session-id <cli_id>` 无损克隆上下文，后续连续追问直接 `--resume <cli_id>`。
  - **Antigravity（双通道：`App 原会话直连` 默认 / `Turbo CLI` 可一键切换）**：
    - **App 原会话直连（默认）**：通过官方插件 Sidecar（`session-board-antigravity/app_bridge`）调用 Antigravity 内置 `agentapi`（`send-message` / `new-conversation`），直接在桌面端原会话中执行追问与新建任务，沿用桌面端账号与订阅额度；首次使用需在 Antigravity 桌面端左侧 Automations 面板启用「SessionBoard App Bridge」。
    - **Turbo CLI（`agy -p`，设置面板一键切换）**：传入 `--dangerously-skip-permissions --output-format stream-json`；首次追问桌面会话自动从 `transcript_full.jsonl` 提取结构化交接包（`~/.codex/session-board-ui/handoffs/`）启动续写，后续连续追问直接 `--conversation <cli_id>`，并支持按轮选择模型与思考深度。
- **单一会话合并展示**：续写产生的 `cli_id` 由 `cli_continuations` 绑定到原会话并从左侧列表去重隐藏，前端在同一个会话时间线中无缝拼接桌面轮次与看板 CLI 轮次（带 `CLI` 标记），右上角支持一键复制终端续接命令（`codex resume` / `claude --resume` / `agy --conversation`）。
- **双向无缝上下文回传**：当回到电脑在原桌面 App 输入下一句话时，官方钩子（Antigravity `PreInvocation` `injectSteps`、Claude `UserPromptSubmit` `additionalContext`、Codex `UserPromptSubmit` `additionalContext`）自动把看板期间 CLI 完成的操作与结论摘要一次性注入原会话；若回电脑聊了几轮后再次回到看板追问，也会自动同步桌面端新增轮次。
- **结构化业务提问卡、模型切换与秒级停止**：仅当模型主动调用 `ask_question` / `AskUserQuestion` / `request_user_input` 询问业务决策时才在看板弹出点选卡片；三大宿主的追问均支持按需切换下一轮模型与思考深度；看板发起的运行轮次点「停止」直接终止对应后台 CLI 子进程，秒级停下（若桌面端原会话正在运行时发追问，则自动在本轮 `Stop` 结束瞬间接力执行）。

## 边界

仅展示会话、消息、图片、用量，并管理通用会话新建与续写。它不读取问题档案或工作流数据库，不拥有章节、评审、业务产物或发布器。

“先确认需求”仅约束本看板发起的网页请求（首轮以只读模式复述方案，确认后再以 Turbo 模式执行），不接管原会话中的其他业务工作流。

迁移工具 `scripts/migrate_data.py` 只复制看板所属数据及 TRAE 观测历史；不复制业务请求队列、档案/工作流数据库、原服务 token 或原会话投递回执。
