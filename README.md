# SessionBoard

独立的 Codex / TRAE 会话看板。代码、运行时、插件、数据和发布均不依赖 LarkAI。

## 运行与安装

- 本地地址：`http://127.0.0.1:50544/`。
- 数据：`~/.codex/session-board-ui/`，保留图片、未读、确认设置、请求记录与 TRAE 历史。
- 自启项：`com.codex.session-board-ui`。
- 完整安装/升级：`python3 scripts/project_lifecycle.py install`；恢复此前登记的 TRAE 集成。仅更新后台与 Codex 插件可使用 `python3 scripts/project_install.py --apply`。
- 重启：`python3 scripts/project_lifecycle.py restart`。
- 卸载：`python3 scripts/project_lifecycle.py uninstall`；保留用户数据。
- 重新安装沿用原数据，独立回滚使用安装报告中前一不可变运行时。

## 边界

仅展示会话、消息、图片、用量，并向原会话提交操作。它不读取问题档案或工作流数据库，不拥有章节、评审、业务产物或发布器。原会话执行仍由 Codex App / TRAE 持有。

“先确认需求”仅约束本看板发起的网页请求，不接管原会话中的其他业务工作流。

迁移工具 `scripts/migrate_data.py` 只复制看板所属数据及 TRAE 观测历史；不复制业务请求队列、档案/工作流数据库、原服务token或原会话投递回执。
