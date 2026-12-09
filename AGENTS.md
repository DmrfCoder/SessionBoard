# 独立会话看板

- 本项目独立于 LarkAI：不得跨项目 import、使用其源码软链接、调用其后台 API、读取其业务数据库或依赖其服务/插件生命周期。
- 看板只管理通用会话信息和操作，不承载问题档案、研发节点、人工确认或业务文档发布。
- 支持的宿主：Codex App、TRAE、Claude（桌面 App 的 Code 标签页与 Claude Code 命令行）、Antigravity（桌面端 Antigravity 2.0、Antigravity IDE 与 `agy` 命令行）。
- 桌面端原会话实时观测且零阻塞（不挂起 `Stop` 待命窗口）；Codex、Claude 与 Antigravity 在看板上的「新建会话」与「追问」主动执行，不再被动等待桌面端待命窗口：Codex（`codex app-server`）与 Claude（`claude -p`）默认采用本机官方 CLI / App Server 的 Turbo 免授权模式；Antigravity 支持双通道一键切换——默认 **App 原会话直连**（通过官方插件 Sidecar `session-board-antigravity/app_bridge` 调用 `agentapi` 直接在桌面端原会话执行，沿用桌面端账号与订阅额度），并保留 **Turbo CLI（`agy -p`）** 通道可在设置面板一键切换。CLI 续写产生的子会话在看板内无缝合并归入原会话（左侧列表绝不分裂重复条目），并在用户回到桌面端原会话发言时通过官方钩子（`PreInvocation` / `UserPromptSubmit`）自动回传看板期间完成的增量摘要；仅当模型主动调用结构化提问工具询问业务选择时才在看板渲染问题卡。TRAE 因无独立官方 CLI，保持原 IDE 桥接方式。看板打开的项目文件夹（个人目录下，含链接到外接盘的项目）以及 Tower 为其创建的 Worktree，会自动登记为 Claude 信任目录，不再要求用户勾选「我信任这个文件夹」；个人目录以外的位置仍不允许。
- **多 Agent 编队免审批**：编队的每个角色都必须能在无人值守下跑完，不得停下来等用户批准。可写角色在 Codex / Claude / Antigravity 命令行通道一律用 Turbo，不跟随看板的交互权限档位（`effective_tier()` 对编队 Worker 返回 Turbo）；只读角色由程序自动放行或拒绝，不弹审批；访客的「需主人批准」策略属于安全边界，保留不变。Codex 桌面通道接手 Tower 新建的对话时，只认 `~/.codex/config.toml` 顶层的 `approval_policy` 与 `sandbox_mode`，`thread/start` 里传的参数和 App 里选的「完全访问」都不生效；顶层不是 `never` 加 `danger-full-access` 时，该步自动改走 Codex 命令行。Tower 不得自行修改用户的 Codex 配置。
- **额度耗尽自动降级**：编队某一步因宿主订阅额度用完失败时（Claude 5 小时 / 每周额度、Codex 用量上限、Gemini 配额），不得直接终止编队，而是在同一步换宿主重跑：优先沿用编队里同职级、不同宿主的角色配置（如 `@3-1` 用 `@3-1-gemini`，即使它默认关闭），否则按 Claude → Gemini → Codex、Codex → Gemini → Claude、Gemini → Claude → Codex 的顺序降级；角色 ID、名字与职责提示词不变，并在台账写一条说明。按报错里的恢复时间记住该宿主已耗尽，恢复前后续步骤直接走备用宿主；所有宿主都耗尽时才失败。绑定用户原会话的工作流主控不降级。
- 所有运行数据归 `~/.codex/session-board-ui`（Claude 与 Antigravity 相关数据也在此）；安装、升级和卸载只能处理本项目拥有的服务、插件与插件市场（Claude 侧为 `session-board-claude@session-board-local`，Antigravity 侧为 `session-board-antigravity`），卸载默认保留用户数据。
- 网站验证优先使用当前宿主自带的内置浏览器，不干扰用户系统浏览器。

## 发布与部署规范（Tower 本机与云端）

- **升级前守卫**：覆盖安装或重启本机 `/Applications/Tower.app` 前，必须先确认无运行中的多 Agent 协同会话，避免中断在途任务。在交互式部署会话中若升级守卫检测到在途多 Agent 协同会话，须先用 `ask_question` 向用户确认处理方式（后台等待空闲自动安装 / 强制覆盖 / 暂缓）。
- **本机客户端打包**：必须使用 `tower` 标识集构建与由内向外签名（`macos/scripts/build-release-dmg.sh --output-dir dist --version <递增版本号> --profile tower --keep-app`），严禁使用默认旧标识集覆盖安装；不要加 `--ad-hoc`：脚本会自动选用本机钥匙串里的开发者证书（优先 Developer ID Application，其次 Apple Development），签名身份固定，覆盖安装后 macOS 隐私授权（如外接盘项目所需的「可移除宗卷」）得以保留。ad-hoc 签名每次构建身份都不同，macOS 会把新版本当成新应用重新弹窗授权，授权前 Tower 对该盘的访问会一直阻塞，仅在本机没有任何开发者证书时才使用；覆盖 `/Applications/Tower.app` 后须通过 `codesign --verify --deep --strict`、重启并核对工作区 / 安装包 / 运行态三方哈希一致。调用应用内置 Python 做安装后验证时必须加 `-B` 并设置 `PYTHONDONTWRITEBYTECODE=1`，防止 `.pyc` 污染运行时校验缓存。
- **只装本机时用 `--local`**：仅为本机安装打包时，加 `--local`（`macos/scripts/build-release-dmg.sh --output-dir dist --version <递增版本号> --profile tower --local`）：只构建本机架构，签名前把内置 Python 等全部二进制瘦身为本机架构，不生成 DMG，产物为 `dist/Tower.app`（约 64 MB，通用版约 92 MB）。需要分发给其他电脑时仍按上一条生成 universal DMG。
- **本机标准安装**：推荐使用 `make macos-install` 或 `macos/scripts/install-app.sh` 执行守卫、同卷暂存验签、替换、重启及失败回滚。需要等会话收尾时使用 `macos/scripts/install-app.sh --wait-idle --detach --log /tmp/tower-install.log`；仅挂起后台 `--wait-idle --detach` 而未完成本机替换重启时，不得按部署完成结单，须以 `TOWER_DEPLOY_DEFERRED` 标记待生效。
- **云端网页构建与发布（`https://jofun.net/tower/`）**：构建云端静态壳时**必须显式传入 `--base-path /tower`**（`node web/build.mjs --shell --base-path /tower --out build/shell-tower`），严禁直接使用不带前缀的 `make build-shell` 产物同步到 `/srv/tower/root/tower/`，否则会导致静态资源路径全量 404。
- **云端发布验收红线**：同步至 `root@47.113.223.247:/srv/tower/root/tower/` 后，除校验文件哈希一致外，必须在独立无头浏览器中完整加载 `https://jofun.net/tower/`，确认 `meta[name="board-base-path"]` 为 `/tower`、全部页面及 CSS/JS/图标子资源返回 HTTP 200（零 404 与 SRI 失败）、零控制台与页面异常，并实际打开截图确认界面正常渲染。
- **全量部署后自动提交**。全量部署验收通过后，确认主目录无其他活跃写入会话，并扫描疑似敏感凭据、未忽略的临时或审计产物以及异常超大的未跟踪文件。检查通过后，对主干工作区自动执行全量 `git add -A` 和本地 `git commit`，使主干最新提交与线上版本一一对应，并保持主干干净以便后续 Worktree 自动合回。开启「部署前同步并推送远端」且已配置远端上游时，自动推送新提交。任一提交前检查失败时跳过整次自动提交。
- **多机代码同步**。全局设置「部署前同步并推送远端」默认开启。主干部署前先拉取远端上游更新并合入本地主干，非强制推送后再部署同步后的提交。未配置远端或上游分支时跳过同步，拉取失败、合并冲突或推送失败时阻断部署。部署后产生的新提交也会非强制推送，使远端主干与线上版本对齐。关闭该设置时，部署相关提交仅保留在本地。
