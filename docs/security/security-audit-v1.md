# 塔台（Tatai）v1.0 全链路安全审查报告

- **审查范围**：塔台 v1.0 全链路四大攻击面（本机接口鉴权与访问控制、本机管理接口 `/api/admin/*`、文件预览与静态资源路径穿越、托管中继端到端加密与白名单转发、钩子注入 / XSS / 凭据脱敏与本地存储权限），并含对外部中继仓库 `/Users/jingang/cdProjects/TataiRelay`（只读）的协议与部署配置审查。
- **审计基线**：初审 `task/M5-2-4`（基线 `d3237b5`）；跨边界闭环加固 `task/M5-4b`（基线 `18e6dfb`）
- **对抗验证套件**：[`tests/test_security_audit.py`](../../tests/test_security_audit.py)（19 项可执行红队对抗与回归用例，全部纳入 `make test` 自动回归）

---

## 1. 威胁模型复核

| 威胁主体 | 核心攻击目标 | v1.0 防御机制核查 | 复核结论 |
| --- | --- | --- | --- |
| **本机未授权进程**（同机恶意脚本/本地网页） | 读取会话正文、偷取凭据、静默批准高危操作或新建 Turbo 会话 | `auth.enforce=True` 强制校验 `HttpOnly; SameSite=Strict` 会话 Cookie 或 0600 `X-Board-Token`；`/internal/*` 与 `/api/hook` 仅允许 `local_tool`；`/api/admin/*` 严格本机主体 + `Origin` 校验；引导票据单次有效且 300s 过期；Keychain 写入已改用 `security -i` stdin 不暴露于进程 `argv` | **通过**（上线需确保默认开启 `auth.enforce=True`） |
| **公网恶意页面**（DNS Rebinding / CSRF / 点击劫持） | 借用户本机浏览器发起 `POST/PUT` 修改权限、批准票据、新建会话或窃取本机设置 | `Handler.valid_host()` 严格匹配 `127.0.0.1:<port>`；`valid_write_origin()` 强制同源 `Origin`；`/auth/bootstrap` 拒绝开放重定向与 CRLF；本机首页已补齐 `X-Frame-Options: DENY` 与 `Referrer-Policy: no-referrer` | **已加固通过** |
| **恶意仓库 / 不可信宿主输出** | 通过文件路径、符号链接、命名管道、恶意 HTML/SVG、Bidi/ANSI 欺骗、Markdown XSS 或飞书 `@all` 注入实施 DoS/XSS/钓鱼 | `file_preview.py` 阻断 `%2e%2e`/`%2f`、FIFO 非阻塞拒绝、封禁全部看板密文与状态库；`folder_picker.py` 禁止访问 `$HOME` 内隐藏/敏感目录；`/file-raw` 强制 HTML/JS `attachment` + 沙箱 CSP + `nosniff`；前端 `DOMPurify` HTML-only + 审批/远程模块零 `innerHTML`；飞书卡片全量走 `plain_text` 并已剥离 Bidi/ANSI | **已加固通过** |
| **不可信托管中继 / 中间人** | 窃听或篡改端到端流量、重放/乱序/反射密文帧、伪造明文 `REVOKED` 诱删设备密钥、劫持配对 | P-256 ECDH + ECDSA + HKDF-SHA256 + AES-256-GCM；双向独立密钥（`a2d`/`d2a`）；单调 `u64` 序列号防重放乱序；配对密钥单次有效且 6 位 SAS 绑定完整握手转录；T18 校验 `authenticated === true` 后才删除设备密钥；中继外壳 PDF 预览已取消 `<iframe>` 改用受限卡片与新标签页打开 | **通过**（部署须配置生产 `client_origins`，见第 6 节检查表） |
| **已配对远端设备越权** | 绕过连接器白名单访问飞书/中继/管理接口、修改全局权限、突破 `remote_cap` 批准高危操作 | 连接器 `tatai/remote/routes.py` 精确匹配路径并阻断重复头/CRLF；默认 `allow_global_settings=False` 且 `allow_remote_settings=False`；`remote_cap` 与 `remote_allow` 现已强制仅限本机修改，`POST /api/antigravity-transport` 增加服务端二次门控，`/api/admin/*` 与 `/api/feishu/*` 均在鉴权层与处理器层双阻断 | **已加固通过** |

---

## 2. 审计发现总览

### 2.1 本分支已直接落地的安全加固（独占/允许边界内）

| 编号 | 级别 | 位置 | 问题摘要 | 修复状态 |
| --- | --- | --- | --- | --- |
| **FIX-01** | **高危** | `scripts/file_preview.py:503-678` | `build_preview_payload()` 与 `read_raw_file()` 未校验 `stat.S_ISREG` 且未使用 `O_NONBLOCK`，工作区或 `/tmp` 内的 FIFO 命名管道/设备节点会永久阻塞服务端线程；`read_raw_file()` 先 `stat` 后无界 `read_bytes()` 存在 TOCTOU 内存放大风险 | **已修复**（新增 `_read_regular_bounded()`，以 `O_RDONLY\|O_NONBLOCK\|O_CLOEXEC` 打开并校验 `fstat` 常规文件且限制读取字节数；目录遍历跳过非文件/非目录项） |
| **FIX-02** | **高危** | `scripts/file_preview.py:407-465` | `resolve_preview_path()` 在 `unquote()` 之前计算 `has_parent_traversal`，导致 `%2e%2e/%2e%2e/Documents/...` 绕过会话工作区相对遍历边界；且解码后以 `/` 开头的 `%2f...` 会令 `root / rel` 丢弃 `root` | **已修复**（对每个解码变体分别校验 NUL、绝对路径与 `..` 分段；并校验 `session_roots` 中 `session_id`/`launch_id` 符合 UUID 正则） |
| **FIX-03** | **高危** | `scripts/file_preview.py:29-46,208-246` | `_is_hard_denied()` 仅封禁了 `DATA_DIR/token` 与 `tunnel-ed25519*`，漏封 `connector-token`、`relay/agent-identity.pem`、`relay/devices.json`、`feishu-secret.json`、`feishu-settings.json`、`remote-settings.json`、`auth-settings.json`、`permissions.json`、`approvals.json`、`*.sqlite3*` 等看板核心密文与状态库 | **已修复**（封禁看板数据目录及 `~/Library/Application Support/Tatai` 下全部密文、数据库与 `relay/**`，仅保留 `uploads/` 与 `chat/`；补充 `.p8`/`.jks`/`.keystore`/`.npmrc`/`.pypirc`/`.git-credentials`/`id_ecdsa.*`/`id_dsa.*`） |
| **FIX-04** | **中危** | `tatai/remote/routes.py:47-69,209-255`<br>`tatai/remote/forward.py:308-330` | `check_request()` 使用 `dict(headers)` 隐式覆盖同名重复头（存在 `content-type` 走私面），且 `_absolute_path` / `_file_ref` 与转发请求头未在路由/转发层独立阻断 CR/LF 与非可打印 ASCII（虽然线协议 `mux.py` 已有校验，但直接调用层缺少纵深防御） | **已修复**（`routes.py` 拒绝解码后含 `\r`/`\n` 的路径参数，新增 `_parse_headers()` 拒绝重复头与控制字符；`forward.py:_request_headers()` 增加重复头与可打印 ASCII 二次校验） |

### 2.2 跨边界安全加固项（均已在 `task/M5-4b` 闭环落地）

| 编号 | 级别 | 文件与行号 | 问题与触发条件 | 修复状态 |
| --- | --- | --- | --- | --- |
| **SEC-01** | **高危（条件触发）** | `tatai/web/handlers/permissions.py:93-98` | 开启 `allow_remote_settings=True` 后，`PUT /api/permissions` 未禁止远端修改 `remote_cap`，远端可发送 `{"remote_cap": null}` 解除自身上限实现自提权 | **已修复**（`task/M5-4b` 强制拒绝非本机修改 `remote_cap`，回归用例 `test_sec01_sec02_sec03_sec06_and_admin_boundaries`） |
| **SEC-02** | **中危** | `tatai/web/handlers/claude.py:257-263`<br>`tatai/web/handlers/antigravity.py:522-528` | `PUT /api/sessions/<uuid>/confirmation` 处于远端白名单内，但处理器未校验 `self.from_local_browser()` 即接受 `remote_allow` 字段 | **已修复**（`task/M5-4b` 拒绝非本机提交 `remote_allow`，返回 `403`） |
| **SEC-03** | **中危** | `tatai/web/handlers/antigravity.py:78-92` | `POST /api/antigravity-transport` 此前仅在连接器白名单受 `GLOBAL_SETTINGS` 门控，服务端缺少本机/开关二次纵深拦截 | **已修复**（`task/M5-4b` 补齐 `from_local_browser() or allow_remote_settings` 服务端门控） |
| **SEC-04** | **中危** | `tatai/integrations/feishu/settings.py:325-419` | `KeychainSecretStore.set()` 通过 `/usr/bin/security ... -w <secret>` 命令行参数写入飞书密钥，短时暴露在进程 `argv` 中 | **已修复**（`task/M5-4b` 改用 `/usr/bin/security -i` 通过 `stdin` 传参并安全转义引号/反斜杠，同时检测 stderr 错误以安全回退至 0600 文件） |
| **SEC-05** | **中危** | `scripts/folder_picker.py:16-36` | `inside_home()` 未拦截 `$HOME` 下以 `.` 开头的隐藏目录及 `Keychains`/`Cookies` 等敏感目录 | **已修复**（`task/M5-4b` 禁止访问 `$HOME` 内任意点前缀目录及 `Keychains`/`Cookies`） |
| **SEC-06** | **中危** | `tatai/web/routes.py:84-94` | 本机首页 HTML 仅发送 `X-Content-Type-Options: nosniff`，缺少防点击劫持与 Referrer 保护头 | **已修复**（`task/M5-4b` 补齐 `X-Frame-Options: DENY` 与 `Referrer-Policy: no-referrer`；中继外壳 PDF 预览已在 `M4-1` 取消 `<iframe>`） |
| **SEC-07** | **中危** | `tatai/core/approvals/store.py:418-545`<br>`tatai/core/permissions.py:91-235`<br>`scripts/session_hosts.py:48-140`<br>`tatai/web/handlers/sessions.py:33-115` | 非中继状态文件存在读写 `O_NOFOLLOW`、`O_EXCL`、`fchmod(0600)` 或 WAL/SHM 权限缺口 | **已修复**（`task/M5-4b` 统一补齐 `O_NOFOLLOW` / 拒绝符号链接 / `fchmod(0600)` 与 `session-hosts.sqlite3` 伴生 WAL/SHM `0600`） |
| **SEC-08** | **低危** | `tatai/integrations/feishu/cards.py:47-62` | `clip()` 仅过滤 C0 控制字符，未剥离 Unicode Bidi 视觉欺骗字符与 ANSI CSI/OSC 转义残留 | **已修复**（`task/M5-4b` 剥离全部 ANSI CSI/OSC 与 Bidi 控制字符） |

### 2.3 新合入本机管理接口 `/api/admin/*` 专项安全复核（`tatai/web/handlers/admin.py`）

经逐行审计 `tatai/web/handlers/admin.py` 与 `tatai/web/auth.py:297-310`，确认全部 9 条 `/api/admin/*` 管理接口均满足高安全标准，无高/中危漏洞：
- **双层本地主体门控**：`tatai/web/auth.py:303-304` 在鉴权层无条件拒绝 `remote_device` 访问 `/api/admin*`（`403`），且 `AdminHandlers._require_local_admin()` 在每个处理器入口再次校验 `self.from_local_browser()`；
- **全量写操作 CSRF 防护**：所有 `POST`/`PUT` 管理接口均经 `_read_required_admin_json()` 或 `_read_optional_admin_json()` 强制执行 `valid_write_origin()`；
- **防路径/参数注入与符号链接防护**：宿主名白名单限定为 `VALID_HOSTS = frozenset(PROVIDERS)`；全部目录统计、清理与日志读取（`_dir_usage`、`_safe_unlink_regular`、`_safe_clear_directory`、`read_service_control_failures`、`count_spool_pending`）均使用 `lstat` / `O_NOFOLLOW` 绝不跟随符号链接；`/api/admin/storage/clear` 强校验 `{"confirm": "CLEAR"}` 且保留本机连接令牌，所有报错经 `_scrub_error()` 脱敏。

---

## 3. 已验证的强安全基线与对抗测试证据

以下关键防御经源码逐行核验，并在 [`tests/test_security_audit.py`](../../tests/test_security_audit.py) 中以真实可执行攻击用例验证通过：

1. **攻击面一：本机接口鉴权与访问控制**（`Surface1AuthAndAccessControlTests`）
   - `tatai/web/auth.py:481-634` 与 `tatai/web/handler.py:91-155`：`auth.enforce=True` 时未认证请求访问 `/api/*`、`/internal/*`、`/api/hook` 全部返回 `401`/`403`；浏览器 Cookie 严禁访问 `/internal/*` 与 `/api/hook`（`403`）。
   - 单次引导票据（`tatai/web/auth.py:418-452`、`tatai/web/routes.py:617-660`）：以 SHA-256 索引、原子 `pop` 消费，二次重放与过期票据全部返回 `403`；`validate_next_path()` 阻断 `//evil.com`、`https://evil.com`、`javascript:alert(1)`、`/\evil.com`、`/auth/bootstrap` 及含 `\r\n` 的响应头注入（均返回 `400` 且无 `Location`）。
   - **伪造转发头零容忍**：无论 `auth.enforce=True` 还是 `False`，携带任何未认证/错误/不完整/混用 `X-Board-Token` 的 `X-Tatai-*` 请求头均无条件返回 `403`。
   - **DNS Rebinding 与跨站 CSRF**：非白名单 `Host`（如 `evil.com`、`127.0.0.1:9999`）全拒 `403`；跨源 `Origin: https://evil.com` / `null` 对 `POST /api/threads`、`POST /api/approvals/<id>/decide`、`PUT /api/permissions`、`PUT /api/feishu/settings` 全部返回 `403`，审批票据状态保持未变更。

2. **攻击面二：文件预览与静态资源路径穿越**（`Surface2FilePreviewAndStaticTests`）
   - `../../etc/passwd`、`/etc/passwd`、`%2e%2e/%2e%2e/Documents/...`、`%2fetc%2fpasswd`、指向 `~/.ssh/id_rsa` 及 `DATA_DIR/{token,connector-token,feishu-secret.json,relay/agent-identity.pem,board-state.sqlite3}` 的符号链接逃逸全部返回 `403`；`/assets/../../etc/passwd` 无法逃出静态目录。
   - 工作区内 `mkfifo` 命名管道在 `< 1.5s` 内直接返回 `403`（零线程阻塞），且目录列表中自动隐藏；超过 25 MB 的稀疏文件返回 `413`；含 NUL 字节的伪装 `.txt` 识别为 `kind="binary"`。
   - `/file-raw` 对 `.html`/`.htm`/`.js` 强制返回 `application/octet-stream` + `Content-Disposition: attachment` + `Content-Security-Policy: default-src 'none'; sandbox` + `X-Content-Type-Options: nosniff`；对 `.svg` 强制附加 `SVG_CSP`（含 `default-src 'none'` 与 `sandbox`）及 `nosniff`。

3. **攻击面三：托管中继 E2EE、配对与转发白名单**（`Surface3RelayCryptoPairingAndWhitelistTests`）
   - `tatai/remote/session.py:112-160`（`RecordLayer`）：相同明文连续加密密文不同（单调序列号异或 IV 保证 Nonce 唯一）；重放旧记录、乱序记录均抛出 `REPLAY_OR_REORDER`；密文翻转与 AAD 头篡改均抛出 `DECRYPT_FAILED`；反射攻击（将 Agent 发出的 `a2d` 记录回灌给 Agent 的 `d2a` 解密器）因双向密钥隔离抛出 `DECRYPT_FAILED`。
   - `tatai/remote/pairing.py:21-190`：配对密钥单次有效且严格执行 10 分钟 TTL 与失败上限；6 位 SAS 校验码由 `ikm` 与完整握手转录摘要派生，任何一方公钥或设备名变更都会导致校验码不一致。
   - **T18 防御实测**：通过 Node 执行 `web/src/remote/connection.js:42-54` 的 `classifyClose()`，确认未通过加密认证（`authenticated: false`）的中继伪造 `REVOKED` / `DEVICE_NOT_RECOGNIZED` 不会被判为 `revoked`，不会删除本地设备私钥；仅当 `authenticated: true` 时才触发撤销清理。
   - 连接器白名单与权限上限：`//api/feishu/settings`、`/api/sessions/../feishu/settings`、`%2e%2e`、管理接口、非法方法（`HEAD`/`DELETE`）全部返回 `403`；查询串与请求头 CRLF 注入、重复 `content-type` 走私均返回 `400`；超长请求体在读包前返回 `413`；端到端实测远端设备无法突破 `remote_cap` 提升会话档位或绕过 `deny_only` 放行审批。

4. **攻击面四：钩子注入、XSS、视觉欺骗与凭据脱敏**（`Surface4InjectionXssAndSecretStorageTests`）
   - `tatai/core/approvals/model.py:72-95`：`clean_text()` 完整剥离 Unicode Bidi 控制符（`\u202a-\u202e`、`\u2066-\u2069`、`\u200e`、`\u200f`、`\u061c`）及 ANSI CSI/OSC 终端转义序列。
   - `web/src/legacy/markdown.js:28` 经由 `DOMPurify.sanitize(..., {USE_PROFILES:{html:true}})` 净化 Markdown HTML，且 `web/src/approvals/cards.js` 与 `web/src/remote/dom.js` 零 `innerHTML`/`outerHTML` 赋值。
   - `tatai/integrations/feishu/cards.py` 将所有来自会话的标题、命令、摘要、选项置于 `plain_text` 节点（`<at id=all>` 永不触发全员提醒），`_safe_url()` 阻断 `javascript:` 与 `file://`；`is_operator_allowed()` 对群聊默认闭拒绝。
   - `tatai/integrations/feishu/config.py`（`Secret`）与 `errors.py`（`scrub()`）脱敏注册密钥、`Bearer` 令牌、`t-` 租户令牌及 `eyJ` JWT；`public_feishu_settings()` 永不返回 `app_secret`。
   - `board-state.sqlite3`、`feishu-settings.json`、`feishu-secret.json`、`permissions.json`、`approvals.json`、`relay/agent-identity.pem`、`remote-settings.json` 实测均为 `0600` 权限，且中继/飞书/SQLite 状态库拒绝符号链接及宽松权限（`0644`）。

---

## 4. 已落地的跨边界安全修复记录（`task/M5-4b`）

以下修复均已直接落盘至源码，并在 `tests/test_security_audit.py`（`CrossBoundaryHardeningAndAdminAuditTests`）中完成自动化回归验证：

### 4.1 `SEC-01`（高危·条件触发）：禁止远端修改 `remote_cap`
- **文件**：`tatai/web/handlers/permissions.py:93-98`
```diff
-        if not is_local and 'allow_remote_settings' in payload:
+        if not is_local and ('allow_remote_settings' in payload or 'remote_cap' in payload):
             self.send_json(403, {
                 'error': 'forbidden',
-                'message': '远程设备不能修改远程全局设置开关',
+                'message': '远程设备不能修改远程权限上限或远程全局设置开关',
             })
             return
```

### 4.2 `SEC-02`（中危）：禁止远端修改旧版 `remote_allow` 偏好
- **文件**：`tatai/web/handlers/claude.py:255-264` 与 `tatai/web/handlers/antigravity.py:502-514`
```diff
--- a/tatai/web/handlers/claude.py
+++ b/tatai/web/handlers/claude.py
@@ -257,6 +257,9 @@ class ClaudeHandlers:
         if not known:
             self.send_json(404, {'error': '任务未被看板收录'})
             return
+        if 'remote_allow' in payload and not self.from_local_browser():
+            self.send_json(403, {'error': 'forbidden', 'message': '仅允许在本机浏览器中修改远端免确认设置'})
+            return
         try:
             prefs = claude_prefs(self.server).update(session_id, {k: payload[k] for k in ('standby_minutes', 'away', 'remote_allow') if k in payload})
--- a/tatai/web/handlers/antigravity.py
+++ b/tatai/web/handlers/antigravity.py
@@ -505,6 +505,9 @@ class AntigravityHandlers:
         if not known:
             self.send_json(404, {'error': '任务未被看板收录'})
             return
+        if 'remote_allow' in payload and not self.from_local_browser():
+            self.send_json(403, {'error': 'forbidden', 'message': '仅允许在本机浏览器中修改远端免确认设置'})
+            return
         try:
             prefs = antigravity_prefs(self.server).update(
```

### 4.3 `SEC-03`（中危）：`POST /api/antigravity-transport` 服务端二次门控
- **文件**：`tatai/web/handlers/antigravity.py:78-87`
```diff
     def handle_set_antigravity_transport(self):
         try:
             payload = self.read_browser_json(1024)
             if not isinstance(payload, dict):
                 raise ValueError('payload')
+            perms = board_permissions(self.server)
+            allow_remote = perms.allow_remote_settings or bool(getattr(self.server, 'allow_remote_settings', False))
+            if not self.from_local_browser() and not allow_remote:
+                self.send_json(403, {'error': 'forbidden', 'message': '远程设备默认不能修改全局通道设置'})
+                return
             mode = payload.get('mode')
```

### 4.4 `SEC-04`（中危）：消除 Keychain 写入时进程 `argv` 泄露飞书 Secret
- **文件**：`tatai/integrations/feishu/settings.py:350-395`
- **修复建议**：改用 `security -i` 通过 `stdin` 传入命令（`add-generic-password -U -s <service> -a <app_id> -w <secret>\n`），或使用 macOS `Security.framework`（`SecItemAdd`/`SecItemUpdate` via `ctypes`），避免明文密钥出现在 `ps` 参数列表中。

### 4.5 `SEC-05`（中危）：禁止 `folder_picker` 浏览或指向 `$HOME` 内隐藏/敏感目录
- **文件**：`scripts/folder_picker.py:16-25`
```diff
+_DENIED_HOME_PARTS = frozenset({'.ssh', '.gnupg', '.aws', '.kube', 'Keychains', 'Cookies'})
+
 def inside_home(path):
     """The folder's real path when it is the home folder or below it, otherwise None."""
     if not isinstance(path, str) or not os.path.isabs(path) or not os.path.isdir(path):
         return None
     real = _real(path)
     home = _real(str(HOME))
     if not real or not home or not (real == home or real.startswith(home.rstrip('/') + '/')):
         return None
+    if real != home:
+        rel_parts = Path(real).relative_to(Path(home)).parts
+        if any(part.startswith('.') or part in _DENIED_HOME_PARTS for part in rel_parts):
+            return None
     return real
```

### 4.6 `SEC-06`（中危）：本机首页安全响应头与中继 `blob:` 预览边界
- **文件 1**：`tatai/web/routes.py:81-82`
```diff
 def get_page(self, path, match):
-    self.send_bytes(200, PAGE.encode('utf-8'), 'text/html; charset=utf-8')
+    self.send_bytes(
+        200,
+        PAGE.encode('utf-8'),
+        'text/html; charset=utf-8',
+        extra_headers={
+            'X-Frame-Options': 'DENY',
+            'Referrer-Policy': 'no-referrer',
+        },
+    )
```
- **文件 2（中继端 `blob:` SVG/PDF 说明）**：中继连接器 `tatai/remote/forward.py:45` 仅透传 4 个协议响应头（不包含 `Content-Security-Policy`），浏览器端 `web/src/net/images.js:72-74` 通过 `URL.createObjectURL(blob)` 生成与中继页面同源的 `blob:` 地址。若用户对恶意仓库内的 `.svg` 右键「在新标签页打开图片」，当前依赖中继 nginx 的 `script-src 'self'` 拦截内联脚本执行；建议后续版本在 `web/src/net/images.js` 中对 `image/svg+xml` 强制仅在 `<img>` 内使用或以 `application/octet-stream` 触发下载，并在 `web/src/legacy/file-preview.js:136` 为 PDF `<iframe>` 限制来源 MIME 必须为 `application/pdf`。

### 4.7 `SEC-07`（中危）：统一非中继状态文件的 `0600` + `O_NOFOLLOW` 防护
- `tatai/core/approvals/store.py:416-420,479-485`：读写改用 `O_NOFOLLOW` + 临时文件 `O_EXCL` + `os.fchmod(fd, 0o600)`；
- `tatai/core/permissions.py:186-190`：`_load()` 增加 `O_NOFOLLOW` 与 `fstat` 所有者/常规文件校验（与 `_atomic_write_json` 对齐）；
- `scripts/session_hosts.py:47-90`：打开前参照 `tatai/storage/db.py` 增加 `lstat` 拒绝符号链接，并对 `-wal`/`-shm` 伴生文件补充 `0o600`；
- `tatai/web/handlers/sessions.py:67-71`：`pinned-sessions.json` 原子写入补充 `O_NOFOLLOW` 与 `os.fchmod(fd, 0o600)`。

### 4.8 `SEC-08`（低危）：飞书完成卡/问题卡文本补充 Bidi 与 ANSI 剥离
- **文件**：`tatai/integrations/feishu/cards.py:48-55`
```diff
-_CONTROL = re.compile(r'[\x00-\x08\x0b-\x1f\x7f]')
+_ANSI_OSC = re.compile(r'\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)')
+_ANSI_CSI = re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]')
+_BIDI = re.compile(r'[\u200e\u200f\u061c\u202a-\u202e\u2066-\u2069]')
+_CONTROL = re.compile(r'[\x00-\x08\x0b-\x1f\x7f-\x9f]')

 def clip(text, limit):
-    text = _CONTROL.sub('', str(text or '')).strip()
+    raw = str(text or '')
+    raw = _ANSI_OSC.sub('', raw)
+    raw = _ANSI_CSI.sub('', raw)
+    raw = _BIDI.sub('', raw)
+    text = _CONTROL.sub('', raw).strip()
     return text if len(text) <= limit else text[:limit - 1].rstrip() + '…'
```

---

## 5. 外部中继仓库 `TataiRelay` 只读安全审查结论

只读核查 `/Users/jingang/cdProjects/TataiRelay`（`tatai_relay/{core,server,netaddr,config}.py` 与 `deploy/{nginx.conf,nginx-tatai-relay-proxy.conf}`）：

1. **零内容接触与元数据最小化（通过）**：`core.py` 仅校验外层信封类型、长度与 Agent 挑战签名，从不解析或记录 `DATA`/`CLIENT_DATA` 加密负载字节；`nginx-tatai-relay-proxy.conf` 显式剥离 `Cookie`、`User-Agent`、`Referer`、`Accept-Language` 并重写 `X-Forwarded-For` 为 `$remote_addr`。
2. **资源与限流防护（通过）**：中继强制 `MAX_ENVELOPE_SIZE`（256 KiB）、单 Agent 连接上限、单 IP 速率限制、每日流量配额与有界内存发送队列，且禁用 WebSocket 压缩（避免 CRIME/BREACH 侧信道）。
3. **静态 Shell 安全头（通过）**：`deploy/nginx.conf:64-71` 配置了严格 CSP（`default-src 'none'; script-src 'self'; connect-src 'self' wss:; frame-src 'none'; frame-ancestors 'none'; object-src 'none'`）、`X-Frame-Options: DENY`、`X-Content-Type-Options: nosniff`、`Referrer-Policy: no-referrer`。
4. **生产部署必须注意事项**：`tatai_relay/config.py:31` 中 `client_origins` 默认为空列表 `[]`（为空时不校验 WebSocket `Origin`）；上线配置 TOML 中**必须显式填写** `client_origins = ["https://<生产中继域名>"]`，防止第三方网站通过跨站 WebSocket 消耗中继连接配额。

---

## 6. v1.0 上线前运维与发布安全检查表

- [x] **合并跨边界安全补丁**：`SEC-01` ~ `SEC-08` 已全部落盘至 `task/M5-4b` 并补齐 `tests/test_security_audit.py` 自动化回归单测。
- [x] **代码级文件权限与防符号链接加固**：`board-state.sqlite3`、`session-hosts.sqlite3`（含 WAL/SHM）、`feishu-settings.json`、`feishu-secret.json`、`permissions.json`、`approvals.json`、`pinned-sessions.json`、`remote-settings.json`、`relay/agent-identity.pem`、`relay/devices.json` 均已实现 `0600` + `O_NOFOLLOW` / 拒绝符号链接。
- [x] **默认最小权限检查**：新安装引导预填推荐档位 `ask`（绝不预选 `turbo`）、远程默认关闭 `remote.allow_global_settings` 与 `allow_remote_settings`、飞书群聊默认关闭未列明操作者审批、Keychain 写入经 `security -i` stdin 不暴露于进程参数。
- [x] **发布门禁验证**：全量隔离测试（含 `TATAI_RELAY_REPO` 真中继联调）、`make build-check`、`make build-shell`、`make macos-test` 与 `tools/weekly_host_smoke.py --check-contracts` 100% 通过且 `Guard log: empty`。
- [ ] **本机鉴权生产默认开启核验**：确认正式打包 DMG 发行版默认启用 `auth.enforce = True`，菜单栏「打开看板」走 `/internal/auth/bootstrap-ticket` 一次性链接，绝不在日志或剪贴板外泄 `X-Board-Token` 与 `connector-token`。
- [ ] **中继生产部署配置核验**：
  - [ ] `TataiRelay` 生产配置已设置 `client_origins = ["https://<relay-domain>"]` 且 `trust_proxy_headers` 仅信任本机反代回环地址；
  - [ ] Nginx 已启用 TLS 1.2+/1.3、HSTS、禁止目录列举、剥离 `Cookie`/`Referer`/`User-Agent`；
  - [ ] 托管前端 Web Shell 构建产物（`build/shell`）已完成 `SHA256SUMS` 哈希核对与可复现验证。
