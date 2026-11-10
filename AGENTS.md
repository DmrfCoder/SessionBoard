# 独立会话看板

- 本项目独立于 LarkAI：不得跨项目 import、使用其源码软链接、调用其后台 API、读取其业务数据库或依赖其服务/插件生命周期。
- 看板只管理通用会话信息和操作，不承载问题档案、研发节点、人工确认或业务文档发布。
- 支持的宿主：Codex App、TRAE、Claude（桌面 App 的 Code 标签页与 Claude Code 命令行）。
- 原会话始终由宿主（Codex App / TRAE / Claude）持有执行权；忙碌、离线或投递不确定时等待或核对，不启动其他执行器接管。Claude 会话只能通过官方钩子影响，禁止用 `claude -p --resume`、Agent SDK 等方式另起进程续写原会话。
- 所有运行数据归 `~/.codex/session-board-ui`（Claude 相关数据也在此）；安装、升级和卸载只能处理本项目拥有的服务、插件与插件市场（Claude 侧为 `session-board-claude@session-board-local`），卸载默认保留用户数据。
- 网站验证优先使用当前宿主自带的内置浏览器，不干扰用户系统浏览器。
