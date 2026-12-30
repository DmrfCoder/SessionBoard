# 本机接口鉴权设计（M2-1，决策 D8）

> 状态：已实现　｜　任务：M2-1　｜　依据：`docs/execution/decisions.md`（D2、D6、D8）、`docs/design/relay-protocol.md`（11.1、11.3）、`docs/design/relay-connector.md`（5.2、9.2、9.6）、`docs/design/macos-app.md`（5.3）
>
> 核心模块：`tatai/web/auth.py`、`tatai/web/handler.py`、`tatai/web/routes.py`、`tatai/core/board.py`、`tatai/web/app.py`、`scripts/open_board_url.py`。

## 1. 背景与目标

本机看板服务仅监听 `127.0.0.1:<port>`，但同一台 Mac 上运行的其他本地进程（以及未隔离端口的本机工具）仍然能够连到回环端口；此前服务仅依赖 `Host` 与写操作的 `Origin` 头，并以「是否带 `User-Agent`」推断本机或远程。

本设计落地决策 D8，达成四个目标：

1. **所有业务接口与内部接口按主体鉴权**：明确区分本机浏览器、本机受信任工具/钩子、以及经中继连接器转发的远程设备三类主体。
2. **彻底摆脱对 `User-Agent` 的依赖**：`from_local_browser()` 由已识别主体的 `is_local` 决定，并向后续任务（M2-3 审批审计、M3-3 中继接入）提供 `handler.current_principal()`。
3. **打通中继连接器无过渡头转发**：与 `tatai/remote/forward.py` 的三个 `X-Tatai-*` 身份标注头精确衔接，并在 `legacy_forwarding_headers=False`（不再发送 `Origin` 和 `User-Agent`）时完整放行远程读写与图片上传。
4. **平滑上线**：通过 `auth.enforce` 开关兼容主人现有的 SSH 隧道安装与存量测试，同时确保防伪造硬性规则在开关关闭时同样生效。

## 2. 三类主体模型（`Principal`）

`tatai/web/auth.py` 定义不可变数据类：

```python
Principal(kind, is_local, via, device_id=None, authenticated=True)
```

| 主体类别 | `kind` | `is_local` | `via` | `device_id` | `authenticated` | 认证依据 |
|---|---|---|---|---|---|---|
| 本机浏览器 | `browser` | `True` | `local` | `None` | `True` | `Max-Age=2592000; HttpOnly; SameSite=Strict; Path=/` 会话 Cookie（持久化密钥 HMAC-SHA256 与过期时间校验） |
| 钩子与本机工具 | `local_tool` | `True` | `local` | `None` | `True` | `X-Board-Token` 与 `board.token`（`DATA_DIR/token`，0600）常数时间比较通过，且**无** `Origin` 头 |
| 远程设备 | `remote_device` | `False` | `remote` | 43 字符规范 base64url | `True` | `X-Tatai-Connector-Token` 与 `board.connector_token`（`DATA_DIR/connector-token`，0600）常数时间比较通过，且 `X-Tatai-Principal: remote-device`、`X-Tatai-Device-Id` 合法 |
| 过渡期匿名请求（仅 `auth.enforce=False`） | `legacy` | `bool(User-Agent)` | `local` / `remote` | `None` | `False` | 仅在无凭据且无 `X-Tatai-*` 头时回退 |
| 未认证（`auth.enforce=True`） | `unauthenticated` | `False` | `remote` | `None` | `False` | 拒绝访问受保护接口 |

`BaseHandler.current_principal()` 返回当前请求的 `Principal` 实例（带 `.to_dict()` 辅助方法）；`BaseHandler.from_local_browser()` 直接返回 `self.current_principal().is_local`：

- 一旦识别出已认证主体（`browser`、`local_tool`、`remote_device`）或开启了 `auth.enforce=True`，判定结果**完全不读取 `User-Agent`**。
- 仅在 `auth.enforce=False` 且请求未带有效凭据时，才会按旧规则以 `User-Agent` 区分本机与旧隧道网关。

## 3. 本机浏览器：一次性引导链接与 Cookie 流程

### 3.1 会话密钥与 Cookie

- `Board` 启动时加载 `DATA_DIR/session-secret` 中的至少 32 字节十六进制密钥；首次启动生成 32 字节随机密钥，以 `0600` 临时文件原子替换落盘。读取拒绝符号链接、非普通文件和异主文件；缺失、权限过宽或内容损坏时轮换修复。密钥不写入日志、不出现在 `repr` 中，并加入文件预览硬封禁清单。
- 服务重启或升级复用同一密钥，未过期 Cookie 仍可访问页面和接口；主动轮换密钥会立即使旧 Cookie 失效。孤立的 `AuthManager()` 未传密钥与数据目录时仍仅使用内存随机密钥，不读写磁盘。
- Cookie 名定义在 `tatai/identity.py`：`COOKIE_SESSION = 'session_board_auth'`（按 D2 暂沿用旧命名，待 M4-7 统一更名）。
- Cookie 值为 `v1.<exp_unix>.<nonce>.<hmac_sha256_hex>`，HMAC 覆盖版本、过期时间与随机 nonce；服务端严格校验格式、以 `hmac.compare_digest` 常数时间验签，并要求 `exp > 当前 Unix 时间`。不接受旧的无过期格式。Cookie 解析逐段切分所有 `Cookie` 头，兼容同主机其他开发服务的非规范 Cookie。
- 默认有效期 30 天，`Set-Cookie` 固定携带：`Max-Age=2592000; HttpOnly; SameSite=Strict; Path=/`。有效浏览器 Cookie 剩余有效期不超过 15 天时，`GET /`（含查询参数）与 `GET /tasks/<uuid>` 自动下发新 Cookie 滑动续期；窗口外、`HEAD` 和 API 请求不续期。页面继续返回 `Cache-Control: no-store`。
  - 因本机服务跑在 `http://127.0.0.1:<port>`，不设 `Secure` 属性。
  - `SameSite=Strict` 防止任意外部网页通过表单、图片或跨站跳转携带本机 Cookie；用户从菜单栏或命令行打开一次性引导链接后，`/auth/bootstrap` 返回同源 `302 Found` 跳转到 `/`，浏览器会在同源跟随跳转及后续全部 `fetch`/`EventSource` 请求中正常发送该 Cookie。

### 3.2 一次性票据签发与换取

```mermaid
sequenceDiagram
    participant T as 菜单栏应用 / open_board_url.py
    participant S as 本机服务 (127.0.0.1)
    participant B as 本机浏览器
    T->>S: POST /internal/auth/bootstrap-ticket (X-Board-Token, 无 Origin)
    S-->>T: 200 {"ok": true, "url": "http://127.0.0.1:<port>/auth/bootstrap?ticket=...", "expires_in": 300}
    T->>B: 用默认浏览器打开或打印一次性 URL
    B->>S: GET /auth/bootstrap?ticket=...[&next=/...]
    Note over S: 先校验 next 合法性<br/>再原子校验并消费作废票据
    S-->>B: 302 Found (Location: <safe_next>, Set-Cookie: session_board_auth=...; HttpOnly; SameSite=Strict; Path=/, Cache-Control: no-store, Referrer-Policy: no-referrer)
    B->>S: GET <safe_next> (自动携带 Cookie)
    S-->>B: 200 看板页面
```

核心接口与安全约束：

1. **`board.auth.issue_bootstrap_ticket(ttl=300, next_path='/')`**：
   - 生成 32 字节随机 URL-safe 票据，内存中按 `SHA-256(ticket)` 索引保存 `(expires_at, next_path)`，不以明文表存储。
   - 默认有效期 300 秒（可配置 `0 < ttl <= 3600`），**单次使用**（消费时在锁内 `pop` 立即作废），同时限制未消费票据总数上限（默认 64 条，超限时先清理过期再淘汰最旧条），防止内存膨胀。
2. **`POST /internal/auth/bootstrap-ticket`**：
   - 仅限 `local_tool` 主体（有效 `X-Board-Token` 且无 `Origin` 头），其他主体或错令牌一律返回 `403`。
   - 支持空请求体或 JSON `{"next": "/...", "ttl": 300}`，返回 `{"ok": true, "url": "http://127.0.0.1:<port>/auth/bootstrap?ticket=...", "expires_in": 300}`。
3. **`GET /auth/bootstrap?ticket=<token>[&next=/...]`**：
   - 票据有效：原子消费并作废，返回 `302 Found` + `Set-Cookie` + `Location` + `Cache-Control: no-store` + `Referrer-Policy: no-referrer`。
   - 票据无效、已过期或二次使用：返回 `403` 中文提示页，指引从菜单栏「打开看板」或命令行重新获取，**不**种 Cookie、**不**跳转。
4. **防开放重定向（`validate_next_path`）**：
   - 在 `issue_bootstrap_ticket`、`POST /internal/auth/bootstrap-ticket` 和 `GET /auth/bootstrap` 三处统一校验 `next` / `next_path`：
     - 必须以单个 `/` 开头，禁止 `//...`（协议相对 URL）、禁止反斜杠 `\`（防 `/\evil.com` 规范化绕过）；
     - 仅允许可打印无空白 ASCII（`0x21–0x7E`），防 CRLF 头注入与非 ASCII 编码异常；
     - `urlsplit()` 必须无 `scheme` 且无 `netloc`，路径不得为 `/auth/bootstrap`。
   - `GET /auth/bootstrap` 遇到非法或重复的 `next` 参数时**在消费票据之前**直接返回 `400`，绝不跳转、绝不种 Cookie。
5. **命令行辅助脚本 `scripts/open_board_url.py`**：
   - 读取 `DATA_DIR/token`（拒绝符号链接），直连 `127.0.0.1:<port>`（不走系统代理）调用 `POST /internal/auth/bootstrap-ticket`，仅向标准输出打印一次性 URL，**不**自动调用 `open` 或启动浏览器。

## 4. 与 `tatai/remote/forward.py` 的精确衔接

### 4.1 内部令牌文件 `DATA_DIR/connector-token`

- `Board` 初始化时调用 `load_or_create_connector_token(paths.DATA_DIR)`：
  - 若 `DATA_DIR/connector-token` 已存在：使用 `O_NOFOLLOW` 打开，校验其为当前用户拥有的普通文件、权限无组/其他位（`0600`）、内容为至少 64 位十六进制字符（≥ 32 字节 hex）；校验通过则复用。
  - 若文件不存在、内容损坏或权限过宽（且归属当前用户）：生成新的 `secrets.token_hex(32)`（32 字节 / 64 位十六进制），以 `0600` 临时文件 `fsync` + `os.replace` 原子写入。
  - 若文件为符号链接或属于其他用户：直接抛 `PermissionError` 拒绝使用。
- 令牌挂在 `board.connector_token` 上，`tatai/web/app.py:serve()` 亦确保启动时 `token` 与 `connector-token` 均以 `0600` 原子落盘。M3-3 接入 `RelayService` 时直接传入 `connector_token=board.connector_token`。

### 4.2 请求头与硬性防伪造规则（规范 11.1）

与 `tatai/remote/forward.py:LocalForwarder._request_headers` 发送的三个头完全一致：

| 请求头 | 要求值 |
|---|---|
| `X-Tatai-Principal` | 必须唯一且精确等于 `remote-device` |
| `X-Tatai-Device-Id` | 必须唯一且为规范无填充 base64url（43 字符，严格解码为 32 字节且重编码逐字相等） |
| `X-Tatai-Connector-Token` | 必须唯一且与 `board.connector_token` 通过 `hmac.compare_digest` 常数时间比较相等 |

**硬性安全规则（无论 `auth.enforce` 开启或关闭都无条件执行）**：

1. 请求中只要出现**任意**以 `X-Tatai-` 开头的头（大小写不敏感），即强制走远程设备鉴权通道：
   - 出现这三个头以外的未知 `X-Tatai-*` 头、任一头缺失或重复、混带 `X-Board-Token`、`connector_token` 缺失或不匹配、`X-Tatai-Principal` 不等于 `remote-device`、或 `device_id` 非规范 32 字节 base64url——一律立即返回 **`403`**，绝不回退为匿名或本机主体。
2. 已认证的 `remote_device` 主体在服务端再次受路径白名单兜底约束（对齐规范 11.3）：
   - 仅允许 `/api/*`（且明确禁止 `/api/hook` 与 `/api/claude-launch/*`）；
   - 访问 `/internal/*`、`/api/hook`、`/auth/*`、`/health`、`/`、`/tasks/*`、`/assets/*`、`/api/claude-launch/*` 一律返回 **`403`**。

### 4.3 关闭 `legacy_forwarding_headers` 后的 `Origin` 行为

`BaseHandler.valid_write_origin()` 统一管理所有写接口（`read_browser_json` 与图片上传 `SessionHandlers.handle_image_upload`）的来源校验：

| 主体 | 无 `Origin` 头 | `Origin == http://127.0.0.1:<port>` | 其他 `Origin` |
|---|---|---|---|
| `browser`（已认证 Cookie） | 拒绝（403） | 允许 | 拒绝（403） |
| `legacy`（过渡期匿名） | 拒绝（403） | 允许 | 拒绝（403） |
| `remote_device`（有效 `X-Tatai-*`） | **允许**（对应 `legacy_forwarding_headers=False`） | 允许（兼容 `legacy_forwarding_headers=True`） | 拒绝（403） |
| `local_tool`（有效 `X-Board-Token` 且无 `Origin`） | 允许 | —（带 `Origin` 不识别为 `local_tool`） | — |

说明：
- Content-Type 与请求体长度上限检查对所有主体保持不变。
- `Host` 头校验（`valid_host()`）对所有请求始终生效。
- M3-3 接入中继后，可直接把 `RelayConfig.legacy_forwarding_headers` 设为 `False`：连接器不再伪造 `Origin`、也始终不发 `User-Agent`，而远程 GET、POST JSON、PUT 设置、8 MiB 图片上传和 SSE 事件流均正常通过，且服务端 `from_local_browser()` 恒为 `False`。

## 5. `auth.enforce` 上线开关与访问矩阵

### 5.1 配置读取与切换

读取优先级（从高到低）：

1. 环境变量 `BOARD_AUTH_ENFORCE`（定义在 `tatai/identity.py:ENV_AUTH_ENFORCE`）：`1/true/yes/on` 为开，`0/false/no/off` 为关；未设置或为空则回落到配置文件。
2. 配置文件 `DATA_DIR/auth-settings.json` 中的布尔字段 `enforce`（如 `{"enforce": true}`）；读取时拒绝符号链接和组/其他可写文件。
3. 默认值：`False`（兼容主人当前 SSH 隧道安装和存量未带 Cookie 的 HTTP 测试）。

切换方式：

- 代码调用 `tatai.web.auth.set_auth_enforce(True, data_dir=...)`：以 `0600` 权限原子写入 `DATA_DIR/auth-settings.json`（后续 M4-3 首次引导 / M4-5 新安装默认开启）。
- 启动时临时覆盖：设置 `BOARD_AUTH_ENFORCE=1` 或 `0`。
- 测试/内存覆盖：可直接设置 `board.auth.enforce = True / False / None`（设为 `None` 恢复按环境与配置文件动态读取）。

### 5.2 各路径访问策略矩阵

（前提：所有请求先过 `Host` 校验，再过 `X-Tatai-*` 硬性防伪造与远程路径限制。）

| 路径 | `auth.enforce=False`（过渡期） | `auth.enforce=True`（强制鉴权） |
|---|---|---|
| `GET /health` | 本机任意可访问；`remote_device` 返回 `403` | 本机无 Cookie 探活仍放行（保障 `service_control` 与菜单栏守护）；`remote_device` 返回 `403` |
| `GET /auth/bootstrap` | 凭有效一次性票据换 Cookie 并 `302`；无效/复用 `403`；非法 `next` 返回 `400`；`remote_device` 返回 `403` | 同左 |
| `GET /assets/*`（公开第三方静态脚本 `marked`/`DOMPurify`） | 本机可访问；`remote_device` 返回 `403` | 仅含公开第三方静态脚本、无任何业务数据，本机放行；`remote_device` 返回 `403` |
| `GET /`、`GET /tasks/<uuid>` | 本机可访问；`remote_device` 返回 `403` | 仅放行已持有效浏览器 Cookie 的 `browser` 主体；否则返回 **`401`** 中文引导页，不暴露看板页面；`remote_device` 返回 `403` |
| `/api/*`（除 `/api/hook`） | 已认证主体按真实身份识别；无凭据时回退为 `legacy` | 必须为已认证主体（`browser`、`local_tool` 或 `remote_device`），否则返回 **`401`** JSON `{"error": "authentication_required", "message": "..."}` |
| `POST /api/hook` | 仅 `local_tool`（常数时间 `X-Board-Token` 且无 `Origin`），否则 `403` | 未认证返回 `401`；非 `local_tool` 返回 `403`；仅 `local_tool` 放行 |
| `/internal/*`（含 `/internal/auth/bootstrap-ticket` 及各钩子接口） | 已知 `/internal/*` 路由均强制 `local_tool`，否则 `403`；`remote_device` 一律 `403` | 整个 `/internal/*` 前缀统一要求 `local_tool`，否则返回 **`403`** |

## 6. 后续任务衔接点

- **M2-3（权限审批）**：直接调用 `self.current_principal()` 读取 `kind`、`is_local`、`via`、`device_id`，填入审批票据的 `decided_by` 审计字段。
- **M3-3（中继接入）**：启动 `RelayService` 时传入 `connector_token=board.connector_token` 并可将 `legacy_forwarding_headers=False` 关闭。
- **M4-3 / M4-5（首次引导与菜单栏应用）**：新安装调用 `set_auth_enforce(True)`；菜单栏「打开看板」动作携带 `X-Board-Token` 调用 `POST /internal/auth/bootstrap-ticket` 取得一次性 URL 后交由系统默认浏览器打开。
- **M4-7（统一更名）**：将 `tatai/identity.py` 中的 `COOKIE_SESSION` 和 `ENV_AUTH_ENFORCE` 随其他标识一起切换。
