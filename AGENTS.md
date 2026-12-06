# 独立会话看板

- 本项目独立于 LarkAI：不得跨项目 import、使用其源码软链接、调用其后台 API、读取其业务数据库或依赖其服务/插件生命周期。
- 看板只管理通用会话信息和操作，不承载问题档案、研发节点、人工确认或业务文档发布。
- 支持的宿主：Codex App、TRAE、Claude（桌面 App 的 Code 标签页与 Claude Code 命令行）、Antigravity（桌面端 Antigravity 2.0、Antigravity IDE 与 `agy` 命令行）。
- 桌面端原会话实时观测且零阻塞（不挂起 `Stop` 待命窗口）；Codex、Claude 与 Antigravity 在看板上的「新建会话」与「追问」主动执行，不再被动等待桌面端待命窗口：Codex（`codex app-server`）与 Claude（`claude -p`）默认采用本机官方 CLI / App Server 的 Turbo 免授权模式；Antigravity 支持双通道一键切换——默认 **App 原会话直连**（通过官方插件 Sidecar `session-board-antigravity/app_bridge` 调用 `agentapi` 直接在桌面端原会话执行，沿用桌面端账号与订阅额度），并保留 **Turbo CLI（`agy -p`）** 通道可在设置面板一键切换。CLI 续写产生的子会话在看板内无缝合并归入原会话（左侧列表绝不分裂重复条目），并在用户回到桌面端原会话发言时通过官方钩子（`PreInvocation` / `UserPromptSubmit`）自动回传看板期间完成的增量摘要；仅当模型主动调用结构化提问工具询问业务选择时才在看板渲染问题卡。TRAE 因无独立官方 CLI，保持原 IDE 桥接方式。看板打开的项目文件夹（个人目录下，含链接到外接盘的项目）以及 Tower 为其创建的 Worktree，会自动登记为 Claude 信任目录，不再要求用户勾选「我信任这个文件夹」；个人目录以外的位置仍不允许。
- 所有运行数据归 `~/.codex/session-board-ui`（Claude 与 Antigravity 相关数据也在此）；安装、升级和卸载只能处理本项目拥有的服务、插件与插件市场（Claude 侧为 `session-board-claude@session-board-local`，Antigravity 侧为 `session-board-antigravity`），卸载默认保留用户数据。
- 网站验证优先使用当前宿主自带的内置浏览器，不干扰用户系统浏览器。
- 前端单一源码位于兄弟工作树 `../Tatai/web/src/`；修改前端页面或交互时请在 `../Tatai/web/src/` 修改并运行 `make -C ../Tatai build`（会同时生成 `../Tatai/assets/dashboard.html` 与本仓库的 `assets/dashboard.html`），避免直接手改已构建的 `assets/dashboard.html`。
