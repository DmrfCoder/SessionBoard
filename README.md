# SessionBoard

独立的 Codex / TRAE / Claude 会话看板。代码、运行时、插件、数据和发布均不依赖 LarkAI。

## 运行与安装

- 本地地址：`http://127.0.0.1:50544/`。
- 数据：`~/.codex/session-board-ui/`，保留图片、未读、确认设置、请求记录、TRAE 历史与 Claude 集成登记。
- 自启项：`com.codex.session-board-ui`。
- 完整安装/升级：`python3 scripts/project_lifecycle.py install`；恢复此前登记的 TRAE 与 Claude 集成。仅更新后台与 Codex 插件可使用 `python3 scripts/project_install.py --apply`。
  - `--no-codex-plugin`：只装后台服务和运行时，不改 Codex 配置（例如只用 Claude 的机器）。之后的 `install` 沿用上次的选择；`--codex-plugin` 可重新加上。
  - `--claude`：安装时同时启用 Claude 插件。
- Claude 插件单独管理：
  - 启用 / 升级：`python3 scripts/project_lifecycle.py claude-enable`
  - 停用：`python3 scripts/project_lifecycle.py claude-disable`（之后的 `install` 不再恢复它）
  - 状态：`python3 scripts/project_lifecycle.py claude-status`
- 重启：`python3 scripts/project_lifecycle.py restart`。
- 卸载：`python3 scripts/project_lifecycle.py uninstall`；保留用户数据，Claude 选择也保留，重新 `install` 时恢复。
- 重新安装沿用原数据，独立回滚使用安装报告中前一不可变运行时。

### 外网访问（每台 Mac 一个地址）

- 每台 Mac 通过 SSH 反向隧道把本机看板（50544）转发到 jofun.net 服务器上自己的端口，服务器上的网关按路径区分：原 Mac 为 `/condex/`（隧道端口 50542），Mac mini 为 `/condex-mini/`（隧道端口 50552、网关 50553）。
- 本机配置都在数据目录：`remote-personal-url`（本机个人链接；存在时安装程序会创建隧道自启项 `com.codex.session-board-tunnel`）、`tunnel-remote-port`（服务器端口，默认 50542）、`tunnel-ed25519`（隧道专用密钥；服务器 `authorized_keys` 中限制为只能监听本机端口、不能登录 shell）。
- 新增一台 Mac：在服务器上执行 `deploy/add_mac_gateway.sh`（可用 `NAME`、`GW_PORT`、`TUNNEL_PORT` 指定路径和端口），再在该 Mac 写好上述三个文件后执行 `install`。
- 查看本机个人链接：`cat ~/.codex/session-board-ui/remote-personal-url`。

### Claude 接入方式

插件 `session-board-claude` 通过本项目自己的本地插件市场 `session-board-local`（目录 `~/.codex/session-board-ui/claude-marketplace`）以用户级安装，对所有 Claude 会话生效，包括已在运行的会话。钩子只连接本机看板；看板不在线或出错时静默放行，原会话不受影响。

看板对 Claude 会话提供（方案与进度见 `docs/claude-host-plan.md`）：

- **追问**：发送后先排队，由原会话自己的 Stop 钩子在当前一轮结束时接收并继续执行（会话记录中显示为"看板追问"）。下一次 Stop 证明续写已执行才算完成；无法证明时标为"投递不确定"，绝不重发。未送达前可以取消排队。会话空闲时追问等到该会话下一轮结束才送达，不会混入你在 App 里的输入。
- **待命**（每个会话单独设置，关 / 5 / 15 / 30 / 60 分钟）：一轮结束后会话保持"执行中"，这段时间内的追问立即送达。在 App 里点"停止"或直接输入，待命立即结束。
- **外出模式**（每个会话单独设置）：Claude 的工具审批（含 Plan 模式的计划审批）和 `AskUserQuestion` 提问在看板等待处理，10 分钟无人处理则回到 App 自己的弹窗。远程只能拒绝和作答；"允许远程放行"只能在本机浏览器打开（经外网网关的请求不带 `User-Agent`，看板据此区分），每次决定记录在 `claude-remote-decisions.log`。
- **不支持**：从看板终止 Claude 的当前轮次（请在 App 中点"停止"）、切换模型或思考深度。

## 边界

仅展示会话、消息、图片、用量，并向原会话提交操作。它不读取问题档案或工作流数据库，不拥有章节、评审、业务产物或发布器。原会话执行仍由 Codex App / TRAE / Claude 持有。

“先确认需求”仅约束本看板发起的网页请求，不接管原会话中的其他业务工作流。

迁移工具 `scripts/migrate_data.py` 只复制看板所属数据及 TRAE 观测历史；不复制业务请求队列、档案/工作流数据库、原服务token或原会话投递回执。
