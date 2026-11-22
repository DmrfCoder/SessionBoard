# 塔台设置页、健康面板与首次引导设计说明（M4-1 / M4-2 / M4-3）

本文档记录塔台（Tatai）v1.0 本机管理接口 `/api/admin/*`、六大设置标签页（`M4-1`）、健康面板与一键修复（`M4-2`）、首次运行六步引导向导（`M4-3`），以及严格 CSP 远程外壳下的优雅降级与宿主能力矩阵前端收尾（G5 / G7 / G12 / G15 / G16）。

---

## 1. 安全边界与 `/api/admin/*` 本机管理接口

实现文件：`tatai/web/handlers/admin.py`，路由挂载于 `tatai/web/routes.py`、`tatai/web/handler.py`，鉴权规则同步登记于 `tatai/web/auth.py` 与 `tests/test_remote_e2e.py`。

### 1.1 鉴权与静态白名单对账
- **严禁远程访问**：`tatai/web/auth.py` 的 `remote_path_allowed()` 与 `AdminHandlers._require_local_admin()` 双层拦截，所有 `/api/admin/*` 请求仅允许 `from_local_browser() == True` 的本机主体访问，远程设备一律返回 `403`。
- **写操作 CSRF 校验**：所有 `POST` / `PUT` 接口必须通过 `self.valid_write_origin()` 校验且要求 `Content-Type: application/json`。
- **静态白名单对账**：`tests/test_remote_e2e.py` 的 `_LOCAL_ONLY_API_PREFIXES` 包含 `'/api/admin/'`，全部 9 条路由在 `_SERVER_ROUTE_SAMPLES` 登记为 `False`，确保 `RemoteWhitelistAuditTest` 持续对账。
- **App Translocation 保护**：当环境变量 `TATAI_ALLOW_HOOK_REGISTRATION == '0'` 时，`POST /api/admin/hosts/<host>/install` 与 `/repair` 返回 `409`，提示「请先将应用移入“应用程序”文件夹后再安装宿主插件」。

### 1.2 路由清单

| 方法 | 路径 | 职责 |
|---|---|---|
| `GET` | `/api/admin/health` | 聚合四家宿主与七端探测（支持 `?probe=1&refresh=1`）、`<DATA_DIR>/service-control.log` 失败分类统计、`<DATA_DIR>/hook-spool/` 待重放事件数 `spool_pending`、`remote_status()`、`feishu_status()`、App Translocation 状态与运行时摘要 |
| `POST` | `/api/admin/hosts/<host>/install` | 校验宿主 ∈ `{codex, claude, antigravity, trae}`，执行插件/钩子安装，清缓存并推进 `event_seq` |
| `POST` | `/api/admin/hosts/<host>/uninstall` | 卸载本项目管理的宿主插件/钩子（保留用户数据） |
| `POST` | `/api/admin/hosts/<host>/repair` | 重装宿主插件/钩子并刷新状态（Antigravity 同步刷新 Sidecar 状态） |
| `GET` | `/api/admin/storage` | 返回 `storage_status()` + `uploads` / `drafts` / `handoffs` / `inline_images` / `backups` / `install_reports` / `logs` 体积统计（使用 `lstat` 不跟随符号链接） |
| `POST` | `/api/admin/storage/prune` | 调用 `storage.prune_ephemeral_files()`，支持 `{"dry_run": true\|false, "max_age_days": 30}` |
| `POST` | `/api/admin/storage/clear` | 需显式传 `{"confirm": "CLEAR"}`；清空状态库会话表、审批记录与缓存目录，保留本机鉴权令牌（可选 `include_credentials: true` 一并重置远程配对与飞书凭据） |
| `GET` | `/api/admin/app-prefs` | 读取 `runtime_kv['app_prefs']`（`onboarding_completed` / `onboarding_dismissed` / `auto_open_at_login`） |
| `PUT` | `/api/admin/app-prefs` | 校验并持久化 `app_prefs` 布尔偏好；`GET /api/summary` 通过只读 `read_app_prefs_readonly()` 无阻塞附带 `app_prefs` 供菜单栏读取 |

---

## 2. 设置页六大标签（`web/src/settings/`，M4-1）

入口位于侧栏品牌区下方 `.console-nav` 的「设置」按钮（有待确认手机配对请求时显示红点计数）。全部模块仅使用 `document.createElement` + `textContent` + 外部样式表 `web/src/styles/console.css`，严格满足 CSP（零内联 `style=`、零 `on*=`、零 `eval`、全部网络请求经 `Tatai.net.request`）。

1. **宿主接入（`hosts-tab.js`）**：四家宿主探测结果、CLI/App 版本与已验证区间、一键安装 / 修复重装 / 卸载、App Translocation 告警、Antigravity 默认执行通道切换（App 原会话直连 vs Turbo CLI）。
2. **权限默认值（`permissions-tab.js`）**：七端权限配置表；当 `configured === false` 时严格按 `recommended_tiers` 预填（`ask` / `host`），绝不预选 `turbo`；提供「全部设为每次询问 / 自动放行编辑」、Turbo 风险提示、`remote_cap`、按端超时分钟数、`allow_remote_settings` 开关。
3. **远程访问与设备（`remote-tab.js` + `qr.js`）**：中继启用开关与地址配置、连接状态与重连、内置零依赖纯前端 ISO/IEC 18004 QR 矩阵编码器（`web/src/settings/qr.js`，Byte 模式 / ECC M / Version 1–12）离线绘制 `<svg>` 二维码及倒计时/取消、大字 6 位 SAS 待确认配对卡片（支持实时 SSE 刷新与轮询）、已配对设备列表（重命名/撤销）、两步确认重置本机加密身份密钥。
4. **通知与集成（`feishu-tab.js`）**：分步接入引导卡片（`feishu-channel.md` §1.5）、域名（飞书/Lark）+ App ID + 只写 App Secret（显示「已设置」徽章，绝不回显）、点击「验证凭据并连接」后校验令牌并保存启用长连接并提示前往飞书后台保存「使用长连接接收回调」及添加 `card.action.trigger`、接收者与 `allowed_operators` + 一键采用 `detected_open_id`、发送测试卡片、四类通知开关与按端/按项目过滤。
5. **数据与存储（`storage-tab.js`）**：数据库路径/体积/表行数统计、各缓存目录占用、「预览可清理空间」（`dry_run: true`）与「立即清理过期附件」、输入 `CLEAR` 二次确认的「清除全部数据」（可选同时重置凭据）。
6. **关于与更新（`about-tab.js`）**：版本号、运行时内容哈希、数据目录、「登录时自动打开」开关、「重新运行首次引导」按钮、`Apache-2.0` 协议与端到端加密安全说明。

### 远程外壳优雅降级
在 `web/src/shell.js`（`isRelay: true`）模式下：
- 顶部展示明确横幅：「当前为远程连接，宿主插件、飞书密钥与数据清理请在电脑端设置；以下为当前会话与权限信息」。
- 不发起任何 `/api/admin/*` 或 `/api/feishu/*` 请求，绝不白屏或报错。
- 「权限默认值」根据 `allow_remote_settings` 自动切换只读/可编辑（且永不从远程修改 `allow_remote_settings`）；「远程访问与设备」继续支持已配对设备确认/拒绝待处理的 6 位 SAS 配对请求（D6 / 协议 11.6）。

---

## 3. 健康面板与一键修复（`web/src/health/index.js`，M4-2）

- 侧栏「健康状态」按钮带状态圆点（绿/黄/红）与待关注数量徽章；后台轻检使用 `probe=0`，点击打开面板或「重新检测」时触发 `probe=1&refresh=1` 实时探测。
- 逐行展示 Codex / Claude / Antigravity / TRAE 四家宿主的版本、已验证区间徽章（超出区间时以黄色告警醒目提示「未验证的版本，可能不稳定」）、钩子/插件/Sidecar 状态，以及远程中继与飞书通道健康行。
- 聚合展示 `<DATA_DIR>/service-control.log` 24 小时内失败次数、错误分类标签与近期摘要，以及 `<DATA_DIR>/hook-spool/` 待重放事件数。
- 为异常宿主、远程中继、飞书通道提供「一键修复 / 重装钩子」「一键安装插件」「重新连接」按钮。

---

## 4. 首次运行六步引导向导（`web/src/onboarding/index.js`，M4-3）

- **自动弹出条件**：仅在本机直连模式（`!isRelay`）且同时满足 `permissions.configured === false`、`!app_prefs.onboarding_completed`、`!app_prefs.onboarding_dismissed` 时自动打开，绝不阻塞老用户、远程用户或自动化测试。
- **随时可延后/重开**：右上角「稍后配置」写入 `onboarding_dismissed: true`；之后随时可从「设置 → 关于与更新 → 重新运行首次引导」再次进入。
- **六步流程**：
  1. 欢迎与隐私说明（本地目录透明清单、零明文上传、macOS 文稿/桌面/下载授权原因说明）；
  2. 自动探测四家宿主与版本（已发现 / 未安装 / 未验证版本）；
  3. 勾选宿主一键安装插件与钩子（已安装宿主支持单独卸载）；
  4. 按端选择权限档位（默认 `recommended_tiers`，绝不预选 `turbo`，支持批量设置与 Turbo 风险提示）；
  5. 手机扫码配对（本地 SVG 二维码 + SAS 确认）与飞书凭据快速接入（均可跳过）；
  6. 「登录时自动打开」开关（默认勾选）→ 保存完成进入看板（空列表提供「＋ 新建第一个会话」引导按钮）。

---

## 5. 严格 CSP PDF 预览与宿主矩阵前端收尾

- **远程外壳 PDF 预览（`web/src/legacy/file-preview.js`）**：检测到中继外壳模式（`Tatai.shell` / `Tatai.relay?.mode === 'relay'` / `Tatai.net.isRelay`）时，不再插入违反严格 CSP `default-src 'none'` 的 `<iframe>`，改为渲染文件信息卡，提供经端到端加密通道生成 `blob:` URL 的「在新标签页打开 PDF ↗」与「下载 PDF」按钮。
- **G5（`draft-composer.js` / `draft.js` / `settings-bindings.js`）**：Codex 新建会话草稿在模型目录就绪时开放模型与思考深度选择器，并在 `POST /api/threads` 提交 `model` 与 `effort`。
- **G7（`new-task.js` / `draft.js`）**：新建 Claude 会话弹窗与草稿页明确提示「看板新建的 Claude 会话运行于 Claude Code 命令行端，可在看板或终端继续」。
- **G12（`settings.js` / `draft-composer.js` / `draft.js`）**：Antigravity 会话缺少 `effort` 字段时显示「深度未知」而非「自动」；Antigravity App 直连新建草稿解锁初始模型选择器（保持思考深度禁用）并在 `POST /api/threads` 提交 `model`。
- **G15（`composer.js`）**：TRAE 会话输入区清晰展示能力边界「在 TRAE 原对话中执行追问；停止与模型切换请在 TRAE 内操作」。
- **G16（`questions.js`）**：问题卡支持 `isOther: true` 选项，选中时自动聚焦并高亮自定义输入框、提交前校验非空并提交自定义文本，同时在存在 `autoResolutionMs` / `deadline_at` 时展示超时提示。
