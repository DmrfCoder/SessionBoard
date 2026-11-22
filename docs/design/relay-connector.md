# 电脑端中继连接器 I/O 层（M3-3a）

> 任务：M3-3a　｜　日期：2026-11-22　｜　规范：`docs/design/relay-protocol.md`（第 5、6、9、10、11、12、14、19 节）

协议核心 `tatai/remote/agent.py` 的 `AgentConnector` 是纯状态机：喂入中继发来的信封，吐出要发的信封和事件。本层把它接到真实世界：磁盘上的身份密钥与设备注册表、到中继的 WSS 长连接、把远程请求转给本机服务的 HTTP 客户端，以及给本机服务的 HTTP 接口直接调用的配对与设备管理函数。

本层**没有**接入 `scripts/server.py`（见第 9 节的交接要点），也没有改动协议核心的任何模块或线上字节格式。

## 1. 模块划分

| 模块 | 职责 | 依赖 |
|---|---|---|
| `storage.py` | `<数据目录>/relay/` 目录（0700）与其中 0600 文件的安全读、原子写；错误为 `StorageError` | 标准库 |
| `identity_store.py` | `IdentityStore`：身份密钥文件的生成、加载、重置 | `cryptography`（用到时才导入） |
| `device_store.py` | `PersistentDeviceRegistry`：已配对设备的持久化，实现 `AgentConnector` 需要的 `get/add/remove/count`，另有 `list/rename/touch/flush/clear` | 标准库 |
| `routes.py` | 白名单数据 `ROUTES` 与判定函数 `check_request()`，两个能力开关的名字与默认值 | 标准库 |
| `forward.py` | `LocalForwarder`：把 `RemoteRequest` 等事件变成对本机服务的 HTTP 交换 | 标准库（`http.client`） |
| `link.py` | `RelayLink`（链路线程、拨号、收发、`tick()`、重连）、`RelayEndpoint`（地址规则）、`ReconnectPolicy`、`LinkStatus` | `websockets`（延迟导入） |
| `service.py` | `RelayConfig`、`RelayService`：组装以上各部分，提供应用层调用 | — |

导入 `tatai.remote` 及以上任何模块都不需要 `cryptography` 或 `websockets`；`RelayService.start()` 在依赖缺失时返回 `False`，状态为 `unavailable`，`message` 是中文提示（D5）。规范 19.1 规定的「中继复用的模块闭包」不受影响：新模块没有被 `envelope.py` 的闭包导入。

## 2. 线程模型

```
 本机服务的请求线程（多个）            链路线程（一个 asyncio 事件循环）                 转发工作线程（每个请求一个）
 ───────────────────────            ───────────────────────────────────             ─────────────────────────
 service.confirm_pairing(id) ──call──▶ connector.confirm_pairing()  ◀── WSS 收发、tick()
          ◀────────── 结果 ─────────── flush → 发送队列 → 写协程                         http.client ↔ 本机服务
                                      forwarder.on_request() ──启动──▶ 工作线程
                                      connector.respond()/send_body()/ack() ◀──post── 工作线程
```

- **链路线程**是唯一访问 `AgentConnector`、转发器的交换表、在线会话表的线程。它从 `start()` 起一直运行到 `stop()`，不论中继是否连得上（中继离线时确认超时等计时器照样运行）。所以协议核心不需要加锁。
- **其他线程**通过 `RelayLink.call(fn)`（投递到事件循环、等待结果，默认 10 秒超时）或 `RelayLink.post(fn)`（投递、不等待）访问；两者执行完 `fn` 后都会把核心产生的信封冲刷到发送队列。`RelayService` 的每个公开方法都走 `call()`，因此可以从本机服务的任意请求线程直接调用；在链路线程上调用（例如在 `listener` 回调里）也可以，此时直接执行。
- **转发工作线程**：每个通过白名单的请求一个，做阻塞的 HTTP 交换；它从不直接碰连接器，只把小闭包 `post()` 回链路线程。投递按顺序执行，所以同一个流上 RESPONSE 一定在 DATA 之前、DATA 按序、END_STREAM 最后。数量上限是「每会话并发流 32 × 并发客户端连接 8」。
- **注册表**自带锁（`RLock`），`status()` 读的是带锁的快照，二者都不阻塞在事件循环上。
- **写信封**：一个写协程按顺序发送队列里的信封，读循环不被慢速发送阻塞；队列的大小受端到端流量控制约束（每会话最多一个连接窗口，1 MiB）。
- `listener(kind, data)` 在链路线程上被调用，不得阻塞；事件有 `pairing_requested`、`pairing_ended`、`device_paired`、`device_online`、`device_offline`。

## 3. 持久化

### 3.1 位置与权限

调用方传入数据目录 `data_dir`（模块里不写死路径，也不读环境变量）。所有文件放在 `<data_dir>/relay/`：

| 文件 | 内容 |
|---|---|
| `agent-identity.pem` | 电脑端长期身份私钥，未加密的 PKCS#8 PEM（D6、规范 18.1） |
| `devices.json` | 已配对设备注册表 |

每次加载都检查：目录属于当前用户且不可被组或其他人写（新建时为 0700）；文件是普通文件（符号链接一律拒绝，用 `O_NOFOLLOW` 打开）、属于当前用户、没有任何组或其他人的权限位（0600）。不满足就抛 `StorageError`，信息是固定的中文说明加文件路径（例如「中继数据文件权限过宽（应为 600），已拒绝使用；请执行 chmod 600（…/relay/agent-identity.pem）」），从不包含文件内容。`RelayService.start()` 把它变成状态 `error`、`reason = storage`。

写入一律是：在同一目录新建 0600 临时文件（`O_EXCL`）→ 写入 → `fsync` → `os.replace` 覆盖 → `fsync` 目录。崩溃时文件要么是旧内容、要么是新内容。

### 3.2 身份密钥

- 首次启用（`start()` 时文件不存在）生成并保存；之后每次启动加载同一把密钥，`agent_id` 不变。
- 文件损坏（不是合法的 P-256 PKCS#8）→ `StorageError`，不会被悄悄换成新密钥（那会让所有设备失效）。
- `RelayService.reset_identity()`：生成新密钥覆盖旧文件、清空设备注册表、断开现有链路并以新身份重新拨号，返回新的 `agent_id`。所有已配对设备随之失效，必须重新扫码，所以调用方要先让用户确认。

### 3.3 设备注册表

```json
{"format": 1,
 "devices": [{"device_id": "<base64url，32 字节>", "public_key": "<base64url，65 字节>",
              "name": "张三的 iPhone", "paired_at": 1763800000.0, "last_seen": 1763800300.0}]}
```

- 选 JSON 而不是 SQLite：记录极少（默认上限 5 台），只有一个写入方（链路线程），整文件原子替换比数据库简单、好审查，必要时可以手工查看。
- 时间是墙上时钟（Unix 秒），由注册表自己打戳。`AgentConnector` 内部用单调时钟作为 `now`，它传进 `add()` 的 `paired_at` 和写进 `get()` 返回对象的 `last_seen` 都不落盘（`get()` 返回副本）。
- 写盘时机：配对成功（`add`）、撤销（`remove`）、改名（`rename`）、清空（`clear`）立即写；`last_seen` 在每次会话建立和每个请求时更新内存，但最多每 `last_seen_interval`（默认 300 秒）写一次盘，`stop()` 时 `flush()` 写入剩余的。
- 写盘失败不会让连接器出错：改动留在内存，`last_error` 记录原因（`status()['registry_error']`），下一次写盘重试。
- 加载时：格式版本未知（例如将来的 `format: 2`）或文件无法解析 → `StorageError`，**不覆盖**原文件，避免旧版本毁掉新版本的数据；每条记录的 `device_id` 必须等于其公钥的哈希、公钥必须是 65 字节未压缩点、名字必须合法，否则整个文件被拒绝。注册表决定「谁是受信任的设备」，所以和密钥文件一样要求 0600。

## 4. 中继链路与重连

### 4.1 地址

`relay_url` 写成 `wss://relay.example.cn`（也接受 `…/v1/agent`）：

- 拨号地址：`wss://<主机[:端口]>/v1/agent`。只允许 `wss://`；`ws://` 只在调用方显式设置 `allow_insecure_loopback=True` 且主机是回环地址时允许（测试用）。不允许用户名密码、查询串、片段和其他路径。
- 签名绑定的主机名（规范 9.3）：小写主机名，URL 里写了端口就带上 `:端口`。它必须与中继配置的 `relay_hosts` 之一完全一致。
- 二维码链接的源：`https://<同一主机[:端口]>`（网页外壳与中继同域，见中继仓库 README）。

### 4.2 TLS 与代理

- 证书必须校验：默认用系统信任库的 `ssl.create_default_context()`（校验证书链与主机名）。调用方可以传入自己的 `ssl_context`（测试用自建 CA），但它必须是 `CERT_REQUIRED` 且检查主机名，否则配置被拒绝。证书校验失败时链路状态为 `offline`、`reason = tls`，不会退回不加密或不校验。
- 默认不走系统代理（`use_system_proxy=False`）：`websockets` 默认会读取系统代理设置，国内常见的代理软件会把到国内中继的连接绕出去；需要时可以打开。
- 发给中继的 `User-Agent` 是固定的 `tatai-agent`，不带版本号。`websockets` 自己的日志（调试级别含帧内容与请求头）被单独的记录器固定在 WARNING 以上。

### 4.3 一次连接的过程

拨号（`open_timeout` 15 秒）→ `link_opened()` → 收 CHALLENGE，核心签名回 AGENT_AUTH → 收 AGENT_READY（`ready_timeout` 15 秒内必须到达）→ 状态 `online`。之后：

- 每条收到的二进制消息交给 `connector.receive()`，产生的事件分发给转发器与注册表，然后冲刷发送队列；
- 每 `tick_interval`（0.5 秒）调用一次 `tick()`：配对确认超时、会话心跳、agent 链路每 30 秒的信封层 PING；
- 链路存活判断：中继会回应我们每 30 秒一次的 PING，所以 `idle_timeout`（75 秒）内一条消息都没收到即判定链路已死，关闭并重连；
- 收到文本帧、ERROR 信封、关闭码 4000+code、或核心报告 `LinkFailed`，都结束本次连接；之后 `link_closed()` 让核心丢弃所有客户端连接，转发器随之中止全部交换。

### 4.4 退避策略（`ReconnectPolicy`）

| 失败类型 | 触发 | 下次拨号前等待 |
|---|---|---|
| 普通（`network`） | 网络错误、拨号超时、`shutdown`、`timeout`、其他关闭码 | `initial × 2^(n−1)`，上限 `maximum`（默认 1 秒起，最长 60 秒）；抖动：乘以 `[1 − jitter, 1]` 之间的随机数（默认 jitter 0.5） |
| 证书（`tls`） | 证书校验失败 | 同普通，单独计数并单独提示 |
| 被顶替（`replaced`） | 中继发来 `replaced` | `replaced_initial × 2^(n−1)`，上限 `replaced_maximum`（默认 60 秒起，最长 15 分钟）；抖动只会延长（乘以 `[1, 1 + jitter]`） |
| 被限流（`rate_limited`） | 中继发来 `rate_limited` | `rate_limited_initial × 2^(n−1)`，上限 `rate_limited_maximum`（默认 60 秒起——即中继的顶替冷却时长——最长 10 分钟）；抖动只会延长 |
| 无法自愈（`fatal`） | `agent_auth_failed`、`unsupported_version`、`protocol_error`、`unexpected_message` | 固定 `fatal_delay`（默认 5 分钟），抖动只会延长 |

- `n` 是同一类型连续失败的次数。一次连接在线满 `stable_after`（60 秒）后，普通与证书类的计数清零；被顶替和被限流的计数要在线满 `10 × stable_after` 才清零，否则两台共用身份的电脑轮流顶替时会互相把对方的计数清掉。
- **被顶替**说明另一个进程（通常是复制了数据目录的另一台电脑）正在用同一身份连接。本机不立刻抢回来（那样两台电脑会互相顶替并触发中继的冷却），状态提示「另一台电脑正在使用同一身份连接中继……请只在一台电脑上启用远程访问，或在本机重置身份后重新配对设备」。
- `RelayService.reconnect_now()` 跳过当前的等待立即重拨（给界面上的「立即重试」用）。
- 退避参数是 `RelayConfig.reconnect`，测试里用很小的值。

### 4.5 状态（`RelayService.status()`）

| 字段 | 含义 |
|---|---|
| `state` | `disabled`（未启用）、`unavailable`（缺依赖）、`error`（无法启动：配置或密钥文件问题）、`connecting`、`online`、`offline`、`stopped` |
| `reason`、`message` | 当前状态的原因（错误码名或 `network`/`tls`/`config`/`storage`/`dependency`）与中文说明 |
| `last_error` | 最近一次错误 `{reason, message, at}`，恢复在线后保留 |
| `since`、`online_since`、`retry_at`、`retry_in` | 进入当前状态的时间、本次在线起始时间、下次重拨时间与剩余秒数 |
| `connects`、`failures` | 成功建立的连接数、失败次数 |
| `relay_limits` | 中继在 AGENT_READY 里告知的限额 |
| `quota_exceeded_at` | 最近一次收到 `quota_exceeded`（今日流量用尽，客户端被断开）的时间 |
| `agent_id`、`relay_url`、`devices`、`sessions`、`registry_error`、`capabilities`、`enabled` | 身份、地址、已配对设备数、在线会话数、注册表写盘错误、两个能力开关 |

## 5. 转发到本机服务

### 5.1 白名单

`routes.py` 的 `ROUTES` 就是规范 11.3 节的表，一行一条 `Route(method, pattern, params, body, max_body, capability)`。判定顺序与结果见模块文档：方法、路径形状、(方法, 路径) 不在表中 → 403；能力开关关闭 → 403；查询串不合规 → 400；不该有请求体却有 → 400；类型不对 → 415；`body_length` 超限 → 413（收到 REQUEST 时按声明长度判断，不等请求体）。被拒绝的请求不会到达本机服务，连接器直接回带中文 `error` 字段的 JSON；设备随后仍发来的请求体字节被立即确认并丢弃。

**维护方法**（新增或修改远程接口时）：

1. 先改规范 11.3 节的表（修改全局设置的接口必须归入 `remote.allow_global_settings`，11.5）。
2. 改 `routes.py` 的 `ROUTES`。
3. 改 `tests/test_relay_connector.py`：`WhitelistTest.test_route_table_is_exactly_the_specification` 里逐字列出了整张表，表变了它一定失败，用来保证改动是有意的；再为新行加一个 `test_row_…` 用例，覆盖允许的方法、其他方法被拒、查询串、请求体类型与上限。

### 5.2 请求头

转给本机服务的请求头只有：

- `Host: <本机地址>:<端口>`（HTTP/1.1 必需，始终是本机地址）；
- 设备发来的 `Accept`、`Content-Type`、`Last-Event-ID`（协议层白名单本来就只允许这三个）；
- 有请求体时的 `Content-Length`（来自 `body_length`）；
- 身份标注（11.1）：`X-Tatai-Principal: remote-device`、`X-Tatai-Device-Id: <device_id 的 base64url>`、`X-Tatai-Connector-Token: <内部令牌>`（调用方传入）；
- 过渡期规则（`legacy_forwarding_headers=True`，默认开）：写操作（POST、PUT）带 `Origin: http://<本机地址>:<端口>`，以通过现有服务的来源检查。关掉后不再发 `Origin`。

任何情况下都**不发** `User-Agent`：现有服务的 `from_local_browser()` 把没有 `User-Agent` 的请求当作远程，这是安全的方向；发了反而会被当成本机浏览器。也不发 `Accept-Encoding`，响应不会被压缩。

回传给设备的响应头只有 `content-type`、`content-length`（事件流不带）、`cache-control`、`retry-after`；`Set-Cookie`、`Location` 等一律丢弃。值不是可打印 ASCII 或超过 512 字节的也丢弃。

### 5.3 流式与流量控制

- **上传**：设备的 DATA 进入该请求的队列；工作线程把每块写进本机套接字之后才 `ack()`，这时窗口额度才还给设备。因此每个请求排队的请求体最多一个流窗口（256 KiB），8 MiB 上传不会被整体缓冲（测试里断言了这一点）。
- **响应**：工作线程每次最多读一块（16378 字节，正好一条记录），交给连接器后等到该流的待发字节低于 64 KiB（规范 8.3 建议的水位）才继续读。
- **事件流**（`text/event-stream`）：不缓冲、逐块转发、总量不限；本机流正常结束时发 END_STREAM，设备在同一会话里重开新流。设备发 CANCEL 时，链路线程立即关闭到本机服务的套接字，工作线程随之退出。
- 设备断开、会话结束、链路断开时，相关的交换全部中止。

### 5.4 超时与错误映射（11.7）

| 情况 | 结果 |
|---|---|
| 连不上本机服务 | 502 |
| 请求发出后 30 秒内没有响应头（`header`） | 504 |
| 已回响应头后，响应体 60 秒没有数据（`body_idle`） | CANCEL(`timeout`) |
| 事件流 60 秒没有数据（`stream_idle`） | CANCEL(`timeout`) |
| 设备声明了请求体但 60 秒不再发送（`upload_idle`） | CANCEL(`timeout`) |
| 已回响应头后本机连接出错 | CANCEL(`internal_error`) |
| 非事件流的响应体超过 32 MiB | CANCEL(`message_too_large`) |

超时取值在 `RelayConfig.forward_timeouts`（`ForwardTimeouts`）。

### 5.5 日志

远程请求的日志只有方法、状态码、收发字节数、耗时和设备标签（`device_id` 的 base64url 前 8 个字符），被拒绝的请求另有一个固定的原因标签（如 `not_allowed`、`query`）。路径、查询串、请求和响应内容、设备名、令牌都不进日志（测试逐项检查）。`RelayConfig` 的 `repr` 不显示令牌，密钥对象的 `repr` 不显示私钥，异常信息不含文件内容。

## 6. 配对与设备管理的调用

全部是 `RelayService` 的方法，线程安全；服务未运行时抛 `RelayUnavailable`（信息来自当前状态）。设备 ID 用 base64url 字符串（也接受 32 字节的 `bytes`）。

| 方法 | 返回 / 说明 |
|---|---|
| `create_pairing_link()` | 二维码链接字符串 `https://<中继>/pair#v=1&a=…&s=…`；旧二维码随即失效。链接含一次性配对密钥，只用于显示二维码，不得写日志 |
| `current_pairing()` | `{'expires_in': 秒}`，没有可用二维码时为 `None` |
| `cancel_pairing()` | 作废当前二维码，等待中的请求以 `pairing_invalid` 结束 |
| `pending_pairings()` | `[{attempt_id, device_name, device_id, verification_code: "315 135", expires_in}]`，按截止时间排序 |
| `confirm_pairing(attempt_id)` / `reject_pairing(attempt_id)` | `True` 表示成功；请求已不存在或已无法成功时 `False` |
| `list_devices()` | `[{device_id, name, paired_at, last_seen, online}]` |
| `rename_device(device_id, name)` | 未知设备 `False`；名字不合法（1–96 字节 UTF-8、无控制字符）抛 `ValueError` |
| `revoke_device(device_id)` | 立即从注册表删除并落盘，现有会话收到加密的 CLOSE(`revoked`) 后被断开（中继以关闭码 4034 关闭设备的连接） |
| `reset_identity()` | 见 3.2 |
| `set_capabilities(allow_folder_browse=…, allow_global_settings=…)` | 运行中修改两个能力开关，下一个请求起生效 |
| `reconnect_now()`、`status()`、`start()`、`stop()` | 见第 4 节 |

## 7. 配置（`RelayConfig`）

| 项 | 默认 | 说明 |
|---|---|---|
| `data_dir` | 必填 | 数据目录，文件放在其下的 `relay/` |
| `enabled` | `False` | 未启用时 `start()` 什么都不做，状态 `disabled` |
| `relay_url` | 必填 | `wss://…` |
| `local_host` / `local_port` | `127.0.0.1` / 必填 | 本机服务地址 |
| `connector_token` | 必填（≥ 16 字符） | 内部令牌，不显示在 `repr` 里 |
| `allow_folder_browse` | `True` | `remote.allow_folder_browse` |
| `allow_global_settings` | `False` | `remote.allow_global_settings` |
| `confirmation_timeout` | 120 | 配对等待确认的秒数（1–3600） |
| `agent_name` | `我的电脑` | 配对完成和每次会话时告诉手机的电脑名（1–96 字节） |
| `legacy_forwarding_headers` | `True` | 11.1 过渡期规则（写操作带本机 `Origin`）；D8 落地后关掉 |
| `allow_insecure_loopback` | `False` | 仅测试：允许回环地址上的 `ws://` |
| `use_system_proxy` | `False` | 是否走系统代理 |
| `forward_timeouts`、`reconnect`、`ssl_context`、`last_seen_interval` | 见上文 | 主要给测试调小 |

## 8. 测试

`tests/test_relay_connector.py`（unittest；缺 `cryptography` 或 `websockets` 时整体跳过）：

- 中继用测试内的假实现 `FakeRelay`：回环地址上的 `websockets` 服务，实现规范第 9 节必要的部分（发 CHALLENGE 并用 `verify_relay_auth` 验签、AGENT_READY、CONN_OPEN / DATA / CONN_CLOSE 路由、后连者胜与 `replaced`、按需回 `rate_limited` 等错误）。
- 设备一侧用 `tatai/remote/` 自带的设备端实现（`DevicePairing`、`DeviceHandshake`、`SecureSession`），经真实的 WebSocket 连到假中继。
- 本机服务用回环地址上的 `http.server` 假实现，记录每个请求的头、请求体摘要和读取次数。
- 覆盖：身份密钥的生成、加载、权限 / 所有者 / 符号链接 / 损坏检查与重置；注册表的持久化、重启后恢复、未知版本与损坏文件、`last_seen` 节流；白名单逐行与「明确不转发」各项；配置与地址规则；完整流程（配对含确认与校验码比对 → 握手 → GET、带请求体的 POST、8 MiB 上传与 2 MiB 下载、事件流与取消）；拒绝的请求不到达本机服务；两个能力开关；身份标注头与过渡期规则（含关掉之后）；504 与 502；日志里没有路径、查询串、内容和令牌；撤销后立即断开且持久化；重启后设备照常可用；重置身份；断线重连与退避；被顶替（含两台电脑共用身份）、被限流、无法自愈的错误码；立即重试；TLS 证书校验（自签证书被拒、自建 CA 通过）；并发调用应用层接口；在回调里回调服务。
- **真实中继**（`RealRelayTest`）：设置 `TATAI_RELAY_REPO` 指向私有中继仓库的检出时，以子进程运行 `python -m tatai_relay`（优先用该仓库的 `.venv/bin/python`，可用 `TATAI_RELAY_PYTHON` 指定），中继主机名配为 `127.0.0.1:<端口>`，走完整流程：配对与确认 → 握手 → POST → 8 MiB 上传 → 事件流与取消 → 白名单拒绝 → 撤销（设备收到经过认证的 `revoked`，连接被以 4034 关闭），并检查中继日志里没有内容、路径和令牌。统一测试入口会清掉环境变量，所以要用入口的 `--env` 手动运行：

  ```sh
  .venv/bin/python tests/harness/isolate.py py tests.test_relay_connector.RealRelayTest \
      --env TATAI_RELAY_REPO=/path/to/TataiRelay
  ```

  测试守卫只允许进程读本检出和临时目录；中继子进程需要读它自己的检出，所以测试只给这个子进程的 `TATAI_TEST_ALLOW` 追加了 `TATAI_RELAY_REPO` 指向的目录（只读、显式选择加入）。中继把所有 `TATAI_RELAY_*` 环境变量当作自己的配置并拒绝未知项，所以子进程的环境里去掉了这些变量。未设置时这组测试跳过并给出说明。

## 9. 接入本机服务时要做的事（交给 M3-3）

1. **启动与关闭**：本机服务启动、读完设置后创建 `RelayService(RelayConfig(...))` 并调用 `start()`（不阻塞，运行期问题只反映在状态里）；关闭时调用 `stop()`（会写入节流中的 `last_seen`）。设置里关闭远程访问时调用 `stop()`，重新打开时用新配置重建再 `start()`。
2. **内部令牌**：本机服务启动时生成，存在数据目录里 0600 的文件中（与现有 `X-Board-Token` 同类，D8），传给 `connector_token`；服务端只在令牌常数时间比较通过时承认 `X-Tatai-Principal` 与 `X-Tatai-Device-Id`，否则带了这两个头就 403（规范 11.1）。
3. **设置项**：`remote.enabled`、`remote.relay_url`、`remote.allow_folder_browse`（默认开）、`remote.allow_global_settings`（默认关）、`remote.confirmation_timeout`、电脑显示名。两个能力开关只能由本机主体修改，修改后调用 `set_capabilities()`。
4. **需要新增的 HTTP 接口**（本机主体；其中配对确认类按规范 11.6 也可以给已配对的远程设备，届时要把路径加进 11.3 的表、`ROUTES` 和测试）：
   - `GET /api/remote/status` → `status()`（健康面板）；
   - `POST /api/remote/pairing` → `create_pairing_link()`（前端把链接画成二维码），`DELETE`/`POST …/cancel` → `cancel_pairing()`；`GET /api/remote/pairing` → `current_pairing()`；
   - `GET /api/remote/pairing/requests` → `pending_pairings()`；`POST …/requests/<attempt_id>/confirm`、`…/reject`；界面必须并排显示设备名与校验码，并提示「只确认与手机上显示的校验码一致的那一个」，不提供「全部允许」（规范 16.9）；
   - `GET /api/remote/devices`、`POST /api/remote/devices/<id>/rename`、`POST /api/remote/devices/<id>/revoke`；
   - `POST /api/remote/identity/reset`（二次确认）、`POST /api/remote/reconnect`；
   - 路径名只是建议。确认请求的实时提示可以用 `listener` 把 `pairing_requested` / `pairing_ended` 推到现有的 `/api/events` 事件流。
5. **健康面板要读的状态**：`state`、`message`（中文，可直接显示）、`last_error`、`retry_in`、`online_since`、`devices`、`sessions`、`registry_error`、`quota_exceeded_at`、`relay_limits`。`state = offline` 且 `reason = replaced` 时要醒目提示「另一台电脑在用同一身份」；`reason = tls` 时提示证书问题。
6. **D8 落地后**：本机服务按主体判断「本机还是远程」，然后把 `legacy_forwarding_headers` 关掉（不再发 `Origin`）。

## 10. 实现中发现的问题（供规范修订时参考）

1. 规范 11.3 表里 `/api/claude-usage-limits` 没有查询参数，但前端 `web/src/legacy/usage.js` 会请求 `/api/claude-usage-limits?refresh=1`（服务端也支持），按规范远程强制刷新会得到 400。本层严格按规范实现，建议在表里给这一行加上 `refresh=1`。
2. 规范 11.3 没有规定路径形状不合法（`//`、`%` 等）时的状态码，本层用 403（等同「不在表中」）。
3. 规范 11.1 的过渡期规则里「`Host` 设为本机地址」与「不发 `User-Agent`」在关掉过渡期规则之后也应保持（HTTP/1.1 必须有 `Host`；发 `User-Agent` 在现有服务上是不安全的方向），所以开关只控制 `Origin`。
4. 规范没有规定本机服务提前回应（例如只看 `Content-Length` 就回 413）时剩余请求体如何处理；本层继续接收并立即确认、丢弃，不取消流，以免设备在读到响应之前收到 CANCEL。
5. 规范没有规定 agent 侧怎样判定链路已死；本层用「75 秒没收到任何消息」，依据是 agent 每 30 秒一次的信封层 PING 一定会得到中继的 PONG。
6. 协议核心的两处接口细节（没有修改核心，在本层规避）：
   - `confirm_pairing()`、`revoke_device()`、`create_pairing()` 等调用产生的事件要等下一次 `tick()` / `receive()` 才返回；本层在每次调用之后立刻调用一次 `tick()` 取出事件。建议核心提供 `take_events()`。
   - `SecureSession.ack()` 对已被取消（额度已归还）的流只检查连接级未确认字节，晚到的确认会重复归还连接窗口；本层只在交换仍然有效时才确认。建议核心按流记录并忽略这种确认。
   - `AgentConnector` 用调用方传入的 `now` 填 `DeviceRecord.paired_at` / `last_seen`；I/O 层用单调时钟驱动计时器，所以持久化注册表自己打墙上时钟的戳。建议核心把「计时用的时钟」与「记录用的时间」分开。
