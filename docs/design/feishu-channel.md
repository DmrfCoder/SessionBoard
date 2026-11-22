# 飞书直连通道设计（M4-4）

状态：已完成（`M4-4a` 底层协议与通道 + `M4-4` 看板运行时接入、配置/密钥存储、审批与问题双向同步及 `/api/feishu/*` 管理接口；前端设置页将在后续任务接入 `/api/feishu/*`）。依据：`decisions.md` D5、D7、D9；`approval-feasibility.md` 6.2；`permission-tiers.md`；`product-release-plan.md` 5.8。

目标：普通用户不装 `lark-cli`，在飞书开放平台建一个企业自建应用（机器人），把 App ID 和 App Secret 填进设置页，看板就能直接发卡片、更新卡片，并通过飞书的**长连接**收到卡片按钮点击。长连接不需要公网地址，也不经过我们的中继。

调研时间 2026-11。所有依据都来自飞书开放平台公开文档（`open.feishu.cn/document/...`，页面地址后加 `.md` 可取到原文）和官方 SDK 的公开源码（`github.com/larksuite/oapi-sdk-python` 分支 `v2_main`、`github.com/larksuite/oapi-sdk-go` 分支 `v3_main`）。调研过程没有读取本机任何飞书凭据，没有调用 `lark-cli`，也没有向真实飞书接口发送带凭据的请求；凡是只能用真实应用确认的，都在第 9 节列为「未验证」。

---

## 1. 调研结论

### 1.1 `tenant_access_token`：接口、有效期与刷新

| 项 | 结论 | 依据 |
|---|---|---|
| 接口（默认使用） | `POST https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal`，JSON 体 `{"app_id", "app_secret"}`，响应 `{code, msg, tenant_access_token, expire}` | 文档「自建应用获取 tenant_access_token」（`server-docs/authentication-management/access-token/tenant_access_token_internal`，页面标注为历史版本） |
| 有效期 | 最长 2 小时（示例 `expire: 7200`）；剩余不足 30 分钟时再调用会返回**新**令牌，新旧同时有效；剩余 ≥ 30 分钟时返回原令牌 | 同上 |
| 新版接口 | `POST https://accounts.feishu.cn/oauth/v3/token`，OAuth 2.0 client credentials（`grant_type=client_credentials`、`client_id`、`client_secret`，推荐表单编码），响应 `access_token` / `expires_in` / `token_type`；令牌为 JWT，长度显著增加（建议预留 4 KB）；频控 1000 次/分、50 次/秒；错误码 20002（secret 无效）、20009、20048、20069（应用未启用）、20050（服务端错误，可重试）等 | 文档「自建应用获取 tenant_access_token」新版（`uAjLw4CM/ukTMukTMukTM/authentication-management/access-token/tenant_access_token`） |
| 官方 SDK 的做法 | 用 App Secret 时仍走 `/open-apis/auth/v3/tenant_access_token/internal`（`get_self_tenant_token`），缓存到「过期前 10 分钟」；OAuth 接口只在 client assertion 模式下使用，缓存到过期前 180 秒 | `lark_oapi/core/token/manager.py`、`lark_oapi/core/const.py`（`OAUTH_TOKEN_URI = "/oauth/v3/token"`） |

决定：默认 `token_api = "internal"`（与官方 SDK 一致，令牌格式稳定）；配置里保留 `oauth` 选项，便于将来平台下线旧接口时切换。缓存策略见第 4 节。

### 1.2 发送与更新消息

| 项 | 结论 | 依据 |
|---|---|---|
| 发送 | `POST /open-apis/im/v1/messages?receive_id_type=…`，体 `{receive_id, msg_type, content, uuid}`；`content` 是 **JSON 序列化后的字符串**；文本 `msg_type=text`、`content={"text": …}`；卡片 `msg_type=interactive`、`content` 为卡片 JSON | 文档「发送消息」（`server-docs/im-v1/message/create`） |
| `receive_id_type` | `open_id`（推荐用于个人，`ou_` 前缀）、`union_id`、`user_id`（需要「获取用户 user ID」权限）、`email`（用户真实邮箱）、`chat_id`（群，机器人必须在群内且能发言） | 同上 |
| 去重 | `uuid` 最长 50 字符，相同 uuid 1 小时内至多成功发送一条 | 同上 |
| 大小 | 文本请求体 ≤ 150 KB；卡片、富文本 ≤ 30 KB | 同上 |
| 权限 | 应用身份发消息需开通任一：`im:message`、`im:message:send_as_bot`、`im:message:send`（历史版本） | 同上 |
| 频控 | 接口 1000 次/分、50 次/秒；向同一用户 5 QPS、同一群（群内所有机器人共享）5 QPS | 同上 |
| 常见错误码 | 230002 机器人不在群；230006 未启用机器人能力；230013 用户不在可用范围；230020 触发频控；230025 超长；230027 缺权限；230034 receive_id 无效；230049 消息正在发送；230053 用户屏蔽机器人；230099 卡片内容错误（子码 200621 JSON 错、200861 用了 2.0 不支持的组件、11310 含 "card action is lock"） | 同上 |
| 更新卡片 | `PATCH /open-apis/im/v1/messages/:message_id`，体 `{"content": "<卡片 JSON 字符串>"}`；调用身份须与发送身份一致；更新前后卡片的 `config.update_multi` 都必须为 `true`；仅 14 天内的消息；**单条消息更新 5 QPS**；权限 `im:message` / `im:message:send_as_bot` / `im:message:update` 任一；错误码 230011（已撤回）、230031（超过 14 天）、230110（已删除） | 文档「更新已发送的消息卡片」（`server-docs/im-v1/message-card/patch`） |
| 限流响应 | HTTP 429（部分旧接口为 400），`code: 99991400`，响应头 `x-ogw-ratelimit-reset` 给出建议等待秒数；建议等待该秒数后重试 | 文档「频控策略」（`ukTMukTMukTM/uUzN04SN3QjL1cDN`）、「通用错误码」 |
| 令牌失效 | 99991663（令牌无效/过期）、99991661（缺令牌）、99991665（tenant token 非法）、99991671（格式错误）→ 重新获取令牌 | 文档「通用错误码」（`ukTMukTMukTM/ugjM14COyUjL4ITN`） |

### 1.3 交互卡片：结构、按钮回调、回调响应与时限

| 项 | 结论 | 依据 |
|---|---|---|
| 用哪套结构 | **卡片 JSON 2.0**（显式 `"schema": "2.0"`，组件放在 `body.elements`）。当前组件文档、回调响应示例、更新卡片文档都以 2.0 为主；2.0 需要飞书客户端 7.20+（更老的客户端只显示标题和升级提示）；2.0 只支持共享卡片（`update_multi` 只能为 `true`）；**传入不支持的属性会报错**（1.0 是忽略）；不再支持 `note` 和 `action` 模块（按钮直接放、或放在分栏里）；单卡最多 200 个元素；可交互与可更新期统一为 14 天（1.0 为交互 30 天、更新 14 天）；交互前是 2.0 的卡片，回调响应里也必须给 2.0（错误码 200830） | 文档「卡片 JSON 2.0 结构」（`feishu-cards/card-json-v2-structure`）、「卡片 JSON 2.0 版本更新说明」（`feishu-cards/card-json-v2-breaking-changes-release-notes`）、「卡片回传交互回调」错误码表 |
| 按钮 | 2.0 按钮 `{"tag": "button", "type", "text", "behaviors": [{"type": "callback", "value": {…}}, {"type": "open_url", "default_url": …}], "confirm": {title, text}}`；`value` 是开发者自定义回传数据，**官方 SDK 只支持 object 类型**；类型有 `default`/`primary`/`danger`/`primary_filled`/`danger_filled` 等 | 文档「按钮」（`feishu-cards/card-json-v2-components/interactive-components/button`） |
| 回调 | 新版回调类型 `card.action.trigger`（`schema: "2.0"`）；`header` 含 `event_id`（唯一标识）、`token`（Verification Token）、`event_type`、`app_id`、`tenant_key`；`event.operator.open_id`；`event.action.value`（按钮的 `value`）；`event.context.open_message_id` / `open_chat_id`；`event.token` 是延时更新卡片用的凭证（30 分钟、最多 2 次） | 文档「卡片回传交互回调」（`feishu-cards/card-callback-communication`）；SDK `lark_oapi/event/callback/model/p2_card_action_trigger.py` |
| 回调响应 | `{"toast": {"type": "info"/"success"/"error"/"warning", "content", "i18n"}, "card": {"type": "raw", "data": <卡片 JSON>}}`；两项都可省略；用 `card` 可**在响应里直接更新卡片**；不得用 3xx | 同上；「处理卡片回调」（`feishu-cards/handle-card-callbacks`） |
| 时限 | 必须在 **3 秒内**响应（超时客户端提示错误，错误码 200341）；延后更新可在 30 分钟内用 `event.token` 调延时更新接口，或者直接用 PATCH 更新 | 同上 |
| 旧版回调 | `card.action.trigger_v1`（旧版结构）**不支持**长连接，只能走公网 Webhook | 文档「使用长连接接收回调」使用限制 |

决定：全部卡片用 2.0；用户数据（标题、摘要、命令、路径、选项文字）一律放进 `plain_text`，不进 `markdown`，避免 `<at id=all>`、链接注入；按钮 `value` 只放 `{"tt": 1, "k": "q"|"a", "id": <请求或票据 ID>, "c": <选项 ID 或决定>}`。

### 1.4 长连接协议

| 项 | 结论 | 依据 |
|---|---|---|
| 适用范围 | **仅企业自建应用**（商店应用不支持）；每个应用最多 **50 个连接**（每初始化一个 client 算一个）；**集群模式**：同一应用多个客户端时，每条消息只随机推给其中一个；收到后需 3 秒内处理完且不抛异常，否则**超时重推** | 文档「使用长连接接收回调」（`uAjLw4CM/ukTMukTMukTM/event-subscription-guide/callback-subscription/configure-callback-request-address`）、「使用长连接接收事件」（`server-docs/event-subscription-guide/event-subscription-configure-/request-url-configuration-case`） |
| 支持的类型 | 回调：`card.action.trigger`（新版卡片回传交互）、`url.preview.get`（链接预览）等；事件订阅也可选长连接（如 `im.message.receive_v1`） | 同上（示例代码同时注册这两个回调） |
| 获取地址 | `POST {open}/callback/ws/endpoint`，JSON 体 `{"AppID", "AppSecret"}`，请求头 `locale: zh`；响应 `{code, msg, data: {URL, ClientConfig}}`；`URL` 是 `wss://` 地址，查询串含 `device_id`（连接 ID）和 `service_id`（ping 帧要带）；`ClientConfig` 含 `PingInterval`、`ReconnectCount`、`ReconnectInterval`、`ReconnectNonce`（秒）；`code`：0 成功，1 系统繁忙、1000040343 内部错误（可重试），其他（如 1000040344 缺凭据）视为客户端错误不重试 | SDK `lark_oapi/ws/client.py::_get_conn_url`、`lark_oapi/ws/const.py`、`lark_oapi/ws/model.py`；Go SDK `ws/model.go`、`ws/const.go` |
| 帧格式 | 二进制 WebSocket 消息，每条是一个 protobuf（proto2）`pbbp2.Frame`：`SeqID uint64 =1`、`LogID uint64 =2`、`service int32 =3`、`method int32 =4`（0 控制帧、1 数据帧）、`repeated Header headers =5`（`Header{key string =1; value string =2}`）、`payload_encoding string =6`、`payload_type string =7`、`payload bytes =8`、`LogIDNew string =9`；前四个和 Header 两个字段为 required | SDK `lark_oapi/ws/pb/pbbp2_pb2.py`（序列化描述符）、Go SDK `ws/pbbp2.pb.go` |
| 头部 | `type`（`event`/`card`/`ping`/`pong`）、`message_id`、`sum`（分片数，未分片为 1）、`seq`（分片序号，从 0）、`trace_id`、`timestamp`、`instance_id`；响应时加 `biz_rt`（处理耗时毫秒） | Go SDK `ws/const.go` |
| 心跳 | 连上后立即发 ping，之后每 `PingInterval` 秒一次；ping 是控制帧（`method=0`、头 `type=ping`、`service=service_id`）；服务端回 pong，pong 的 payload 若非空是新的 `ClientConfig` JSON，需应用；Go SDK 把读超时设为 `2 × PingInterval + 5 秒`，超时即判定连接失效并重连 | SDK `_ping_loop`、`_handle_control_frame`；Go SDK `ws/client_session.go`（`pongWait`） |
| 分片 | `sum > 1` 时按 `message_id` 缓存各片，`seq` 定位，集齐后按序拼接；未集齐的缓存 5 秒后丢弃 | SDK `_combine`；Go SDK `combine`（`5*time.Second`） |
| 数据与确认 | 只处理 `type=event` 的数据帧（`card` 类型两个 SDK 都直接忽略）；`payload` 是事件/回调 JSON（schema 2.0）；处理后**把收到的帧原样回写**（同 `SeqID`/`LogID`/`service`/`method`/headers，并追加 `biz_rt`），`payload` 换成 `{"code": 200, "data": base64(处理函数返回值的 JSON)}`；处理函数出错时 `code` 为 500；返回值为空时不带 `data`（Go SDK 带 `"headers": null`） | SDK `_handle_data_frame`；Go SDK `ws/client_message.go::writeEventResponse` |
| 重连 | 默认 `ReconnectCount=-1`（无限）、`ReconnectInterval=120`、`ReconnectNonce=30`、`PingInterval=120`（服务端握手时下发，会覆盖）；断线后第一次在 `[0, ReconnectNonce)` 秒随机等待后重连，之后每 `ReconnectInterval` 秒一次；重连前重新请求连接地址 | SDK `_reconnect`；Go SDK `ws/client_lifecycle.go::reconnectAfterFailure` |
| 握手失败 | 响应头 `Handshake-Status`、`Handshake-Msg`、`Handshake-Autherrcode`；状态 514 且 autherrcode 1000040350（超过连接数上限）或状态 403 为客户端错误，**不再重连**；其他为服务端错误，可重连 | SDK `_parse_ws_conn_exception`；Go SDK `ws/client_transport.go::parseHandshakeError`、`isRetryableConnectionError` |
| 代理 | Python SDK 在 websockets 15+ 上显式 `proxy=None`（直连，不走环境代理） | SDK `_ws_connect_kwargs` |

### 1.5 用户配置步骤（设置页引导可直接使用）

1. 打开开发者后台（飞书 `https://open.feishu.cn/app`，Lark `https://open.larksuite.com/app`），点「创建企业自建应用」，名称填「塔台」（或任意），上传图标。长连接只支持企业自建应用。
2. 进入应用 →「添加应用能力」→ 添加「机器人」。（依据：「如何启用机器人能力」）
3. 「权限管理」→ 开通「以应用的身份发消息」`im:message:send_as_bot`（或「获取与发送单聊、群组消息」`im:message`）。更新卡片用同一权限即可。用 `user_id` 作接收者时还需「获取用户 user ID」；其他情况不需要通讯录权限。
4. 「凭证与基础信息」→ 复制 **App ID** 和 **App Secret**，填进塔台设置页，选择「飞书」或「Lark」。塔台立即获取一次令牌验证凭据，并建立长连接。
5. 「事件与回调」→「回调配置」→ 订阅方式选「**使用长连接接收回调**」→ 保存。**保存时塔台必须正连着**（后台会检查有客户端在线，否则保存失败），所以这一步放在第 4 步之后，设置页应显示「已连接」再提示用户去保存。
6. 同一页「添加回调」→ 选「卡片回传交互」`card.action.trigger`（新版）。不要添加旧版 `card.action.trigger_v1`：旧版不支持长连接，同时添加两个会收到两次。
7. 「版本管理与发布」→「创建版本」→ 可用范围至少包含你自己（发到群时包含群成员）→ 提交发布。企业管理员可能需要审核；未发布时发消息会报 230013 或 20069。
8. 选接收者：
   - 发给自己：推荐 `open_id`（`ou_` 开头，同一用户在不同应用里不同）。获取方式：API 调试台「发送消息」接口里把 `user_id_type` 设为 `open_id` 后「快速复制 open_id」（依据：「如何获取指定用户的 Open ID」）；或者先用**邮箱**（`receive_id_type=email`）发一张「确认是我」卡片，点击后从回调的 `operator.open_id` 取得并保存（见第 8 节建议）。
   - 发到群：把机器人拉进群，接收者类型用 `chat_id`（`oc_` 开头）。chat_id 的获取方式见第 9 节（未验证）。
9. 设置页点「发送测试卡片」，在飞书里点卡片上的按钮，看到「已处理」即完成。

### 1.6 飞书与 Lark 的域名

| 用途 | 飞书（feishu.cn） | Lark（larksuite.com） | 依据 |
|---|---|---|---|
| 开放平台接口、长连接地址获取 | `https://open.feishu.cn` | `https://open.larksuite.com` | SDK `lark_oapi/core/const.py`（`FEISHU_DOMAIN`、`LARK_DOMAIN`）；长连接用 `domain + /callback/ws/endpoint` |
| OAuth（新版令牌接口） | `https://accounts.feishu.cn` | `https://accounts.larksuite.com` | 同上（`FEISHU_OAUTH_DOMAIN`、`LARK_OAUTH_DOMAIN`） |
| 开发者后台 | `https://open.feishu.cn/app` | `https://open.larksuite.com/app` | 文档链接 |

接口路径两边相同。配置项 `domain` 取 `feishu` 或 `lark`；另有 `open_base` / `accounts_base` 覆盖（只允许 https，或回环地址上的 http，供测试和私有化部署）。长连接的 `wss://` 地址由平台下发，不需要配置。

---

## 2. 模块设计

```
tatai/integrations/
  __init__.py
  channel.py            通知通道抽象接口（与飞书无关）
  feishu/
    __init__.py         对外导出
    config.py           FeishuConfig / Recipient / Secret：数据结构与校验
    settings.py         0600 O_NOFOLLOW 配置持久化、SecretStore（钥匙串 + 0600 文件回退）、操作者鉴权与通知过滤
    errors.py           错误类型与 scrub()（去掉凭据）
    transport.py        HTTP 传输（urllib，可注入）
    api.py              FeishuApiClient：令牌缓存、发文本、发卡片、更新卡片
    frame.py            pbbp2.Frame 的最小 protobuf 编解码（标准库）
    longconn.py         LongConnectionClient：连接地址、心跳、分片、分发与应答、重连
    cards.py            卡片 JSON 2.0 构造（纯函数）
    channel.py          FeishuChannel：NotificationChannel 的飞书实现
    service.py          FeishuService：Board 生命周期接入、审批/问题双向同步、完成/出错通知与深链生成
tatai/web/handlers/
  feishu.py             /api/feishu/* 本机专用管理与引导接口
```

依赖：除 `websockets`（只在 `longconn.WebsocketsConnector` 里延迟导入）外只用标准库。缺 `websockets` 时：导入、发送、更新都正常；`websockets_available()` 为假，`FeishuChannel.status().actions` 为假并给出中文原因，`listen()` / `LongConnectionClient.start()` 抛 `FeishuUnavailable`。

可注入点：`FeishuApiClient(transport=, clock=, sleep=, rng=)`；`LongConnectionClient(connector=, transport=, clock=, rng=)`；`FeishuChannel(api=, longconn_factory=)`。连接器接口只有 `connect(url, timeout) -> conn`，`conn` 有 `send(bytes)`、`recv(timeout) -> bytes|None`（超时返回 None，断开抛 `ConnectionLost`）、`close()`。

线程模型：长连接一个守护线程读帧、按时发 ping；数据帧交给分发线程池（4 个），处理函数在另一个线程池（4 个）里执行并受时限约束，回写帧用锁串行。API 客户端线程安全（令牌一把锁，节流一把锁）。

### 2.1 卡片

| 函数 | 输入 | 形态 |
|---|---|---|
| `completion_card(data, superseded=False)` | `title`、`host`（或 `endpoint` 推断）、`project`、`summary`、`url`，可选 `failed`、`duration`、`note` | 绿色（出错红色）；「打开会话」按钮（`open_url`）；`superseded=True` 为灰色「已有新结果」折叠形态 |
| `question_card(data)` | `request_id`、`question`、`options[{id, label}]`（最多 6 个）、`title`、`host`、`project`、`url`、`state`、`answer`、`answered_via` | 橙色，每个选项一个回调按钮；`state != pending` 为灰色「已回答：「…」（来自飞书）」/「已取消」/「已过期」，无回调按钮 |
| `approval_card(ticket, url=None, host=None)` | 6.2 节票据：`id`、`endpoint`、`kind`、`tool`、`title`、`summary`、`detail.command`/`cwd`/`files`、`risk.reason`、`options`、`expires_at`、`state`、`decision`、`decided_by` | 橙色；按 `options` 里有的决定出按钮，顺序固定为批准 / 本会话都允许（带二次确认）/ 拒绝 / 拒绝并停止本轮；文件只列路径和改动类型（最多 8 个），不放 diff；`host_ref`、`remember`、`detail.raw` 不渲染；`state != pending` 为「已批准（仅这一次）」等已处理形态 |
| `text_card(text, title)` | 文本 | 蓝色 |
| `action_value(kind, ref_id, choice)` / `parse_action(value)` | — | 按钮 `value` 的生成与严格解析（版本、字段集合、ID 字符集、审批决定必须在卡片可用集合内） |

`deny_with_message`（拒绝并附说明）需要用户输入文字，v1.0 的卡片不出这个按钮，只提示「需要附说明再拒绝时，请到看板处理」。以后可用 2.0 的表单容器加输入框实现。

所有文本按固定长度截断（标题 120、摘要 600–800、命令 600 字符等），单卡 JSON 远低于 30 KB；测试用 10 万字符输入验证。

### 2.2 通知通道的抽象接口

`tatai/integrations/channel.py`：

- `Notice(kind, data)`：`kind` 为 `completion` / `question` / `approval` / `text`；`data` 是普通数据（审批放 `data["ticket"]`）。
- `Delivery(channel, message_id)`：可持久化，用于之后更新。
- `Action(channel, event_id, kind, ref_id, choice, operator, conversation, delivery)`：一次点击，只含不透明 ID。
- `ActionReply(toast, level, notice)`：对点击的答复；`notice` 非空时卡片原地变成它的渲染结果。
- `ChannelStatus(available, actions, reason, detail)`：给设置页和健康面板。
- `NotificationChannel`：`status()`、`deliver(notice, idempotency_key)`、`update(delivery, notice)`、`listen(on_action)`、`close()`。

加企业微信、钉钉只需新增一个子类，核心代码只认这几个类型。

---

## 3. 错误处理、重试与限流

错误类型（`errors.py`）：

| 类型 | 何时 | 可重试 |
|---|---|---|
| `FeishuConfigError(field)` | 配置缺失或格式不对，`field` 指出哪一项 | 否 |
| `FeishuTransportError` | 没拿到可用的 HTTP 响应（DNS、连接、TLS、超时、非 JSON 的 2xx） | 是 |
| `FeishuAuthError` | 获取令牌被拒（凭据错、应用未启用 / 未发布） | 否 |
| `FeishuRateLimited(retry_after)` | HTTP 429 或 `99991400` / `230020` | 是 |
| `FeishuApiError(code, http_status, log_id)` | 其他非零 `code` 或 HTTP 错误；5xx、`230049`、`20050`、`1` 可重试 | 视情况 |
| `FeishuConnectionError(fatal)` | 长连接建立失败；`fatal` 时不再重连 | `not fatal` |
| `FeishuUnavailable` | 缺 `websockets` | 否 |
| `FrameError` | 帧无法解码 | — |

重试规则（`FeishuApiClient`）：

- 最多 4 次尝试；指数退避 0.5 s 起、上限 8 s，乘 `[0.5, 1)` 的随机抖动。
- 限流优先采用响应头 `x-ogw-ratelimit-reset`（或 `Retry-After`）给的秒数；超过 30 s（`max_rate_wait`）不在调用里干等，直接抛 `FeishuRateLimited`，由调用方排队。
- 令牌失效码（99991661/99991663/99991665/99991671）：丢弃缓存、立即重新获取并重试**一次**，不计退避。
- 发送消息每次调用生成一个 `uuid`（调用方给了幂等键就用它，过长或含特殊字符时取其 SHA-256 前 32 位），所有重试共用，平台保证 1 小时内只发出一条——网络抖动下重试不会重复发卡。
- 其他 4xx（230002、230013 等）立即失败，错误信息带平台 `code`、`log_id`，便于用户排查。
- 本地预检：卡片 > 30 KB、文本 > 150 KB、`message_id` 字符集不对时不发请求直接报错。

主动节流：同一接收者（`receive_id_type` + `receive_id`）的发送间隔 ≥ 0.2 s（5 QPS），同一 `message_id` 的更新间隔 ≥ 0.2 s（5 QPS），超出时在调用线程里短暂等待。应用级 50 次/秒对看板的用量不构成约束，未做全局节流。

---

## 4. 令牌缓存与安全

- 令牌只在内存里（`Secret` 包装），不落盘；按平台返回的有效期缓存，提前 `min(600 s, (有效期 − 60 s) / 2)` 刷新——2 小时令牌就是提前 10 分钟（与官方 SDK 一致，且在平台「剩余 30 分钟内换新」的窗口里），异常短的有效期也不会被当成立即过期。
- `Secret` 的 `repr` / `str` 都是 `Secret('***')`，不可 pickle；`FeishuConfig` 的 `repr` 不含 Secret；`public_dict()` 只给 `app_secret_set` 布尔值。
- 错误信息、日志一律经过 `scrub()`：去掉登记过的 App Secret 与令牌原文，以及形如 `Bearer …`、`t-…`、`eyJ…` 的串；长连接地址（含平台下发的访问参数）不写日志，只记 `conn_id`。
- 日志器 `tatai.integrations.feishu` 默认挂 `NullHandler`，由看板决定输出到哪。

App Secret 的存放建议（留给接入任务决定）：

1. 首选 macOS 钥匙串（服务名 `tatai.feishu`，账户为 App ID），通过系统自带的 `security` 命令读写；
2. 退而求其次写数据目录下权限 0600 的文件（与现有 `feishu-config.json` 同目录、同权限），App ID、接收者等非敏感项可与之分开存；
3. 设置页对 App Secret 只写不读：接口永不把它返回给浏览器，页面只显示「已设置」；远程设备（中继）不能读取或修改它，或者至少要求本机确认；
4. 备份、导出、诊断包都要排除它。

---

## 5. 长连接：断线重连、去重与时限内应答

**状态机**：`idle → connecting → connected →（断线）reconnecting → connected …`，致命错误进 `failed`，`stop()` 后为 `stopped`；`status()` 返回状态、最近错误（已清洗）、`conn_id`、连接次数、心跳间隔，供健康面板。

**断线判定**：对端关闭、发送失败，或连续 `2 × PingInterval + 5 秒` 没收到任何帧（照 Go SDK）。

**重连**：每次都重新请求连接地址。第 1 次在 `[0, ReconnectNonce)` 秒随机等待（照 SDK，避免大量客户端同时重连）；之后按 5 s、10 s、20 s … 指数增长，**不超过**服务端下发的 `ReconnectInterval`（默认 120 s），乘 0.75–1 抖动；`ReconnectCount ≥ 0` 时超过次数进入 `failed`。连接地址接口返回「繁忙 / 内部错误」、HTTP 错误、网络错误都会重连；返回其他错误码（凭据错、应用类型不对）或握手被 403 / 超出连接数拒绝时直接 `failed`，不浪费重连。

**分片**：按 `message_id` 收集，`sum` 上限 256、`seq` 越界丢弃、累计超过 8 MiB 丢弃，未集齐 5 秒后清理。

**去重**：按回调 `header.event_id` 记录最近 2048 条。重复到达（平台超时重推）时**不再调用处理函数**，直接回写第一次的结果；第一次还在处理中时回一个空的 200。处理函数抛异常（回 500）的事件不记入，平台重推时允许再试一次。另外丢弃 `header.app_id` 不是本应用的事件。

**3 秒内应答**：处理函数在独立线程池里执行，最多等 `handler_deadline`（默认 2.5 s，留出往返时间）。超时就先回 `{"toast": {"type": "info", "content": "已收到，正在处理"}}`，处理函数继续跑完但结果丢弃——调用方应在处理完后用 `update()`（PATCH）把卡片改成已处理形态。处理函数应当只做内存里的决定（审批票据决定、问题答案入队），慢的工作放到别处。

**卡片更新的两条路**：点击当下优先用回调响应里的 `card` 原地更新（不占 PATCH 频控，且 2.0 卡片在交互进行中调 PATCH 可能遇到 "card action is lock"）；在看板或别的设备上做出决定后，用 `update()` 把飞书卡片同步成已处理形态。

---

## 6. 与现有 `feishu_bridge.py` 的功能对照

| `feishu_bridge.py` 现有功能 | 新模块 | 说明 |
|---|---|---|
| 用 `lark-cli --profile` 的机器人凭据发消息（`im +messages-send --chat-id`） | `FeishuApiClient.send_card` / `send_text` | 已覆盖，接收者从固定 `chat_id` 扩展为 5 种类型 |
| `--idempotency-key` 防重复 | 平台 `uuid` 去重 | 已覆盖；同一幂等键可沿用旧算法（`sha256(sid:key)[:32]`） |
| 卡片发送失败重试 3 次，之后降级为纯文本 | 内置重试与退避；`send_text` | 重试已覆盖；「卡片失败改发文本」的降级策略留给接入层 |
| `lark-cli api PATCH /open-apis/im/v1/messages/{id}` 更新卡片 | `update_card` | 已覆盖 |
| 完成卡片（状态、应用、耗时、Token、结构化摘要、等你决定、打开会话） | `completion_card` | 主体已覆盖（2.0 结构，摘要为纯文本）；耗时可经 `duration` 传入；Token 数、Markdown 摘要转换（`structured_summary`）、`next_step` 提示的取舍留给接入层 |
| 等待卡片（`awaiting_card`：提问 / 审批，只给打开链接和剩余时间） | `question_card` / `approval_card` | 升级为卡片内直接回答与审批 |
| 10 分钟内同会话再次完成时把旧卡折叠（`superseded_card`） | `completion_card(superseded=True)` | 卡片形态已覆盖；「何时折叠」的状态（`feishu-state.json` 的 `cards`）留给接入层 |
| 卡片里的「下一步」选项按钮，`value` 含 `sid`、`key`、`label` | `question_card` 按钮只含 `request_id` 和选项 ID | 需要接入层为这类选项生成请求 ID 并保存映射；旧卡片的 `{"sb": "reply"}` 值新模块不认 |
| `lark-cli event consume card.action.trigger` 接收点击 | `LongConnectionClient` | 已覆盖，另含心跳、重连、3 秒内应答 |
| 只认本群 `chat_id`、`event_id` 去重、过期卡片（stale）忽略 | `Action.conversation` / `operator`；`event_id` 去重 | 去重已覆盖；「谁可以点」「卡片是否过期」的判断留给接入层 |
| 点击后改发追问（`/api/sessions/{sid}/followup`）并把卡片改成「已选择」 | `ActionReply(notice=…)` 回调内更新 | 机制已覆盖；调看板接口留给接入层 |
| 扫描看板 `/api/sessions`、首次启动 seed、`feishu-state.json`、锁文件、信号处理 | — | 全部留给接入任务 |
| 远程个人链接（`remote-personal-url`）拼会话链接 | 卡片只收 `url` | 链接由接入层生成（v1.0 走中继域名） |

---

## 7. 测试

`tests/test_feishu_channel.py`（72 个用例）：

- 回环 HTTP 假平台（`127.0.0.1` 上的 `ThreadingHTTPServer`）：令牌获取与缓存、提前刷新、短有效期、OAuth 接口、凭据错误、令牌失效重取一次；发卡 / 发文本 / 更新卡片的请求格式；5xx 退避且共用 `uuid`、429 按 `x-ogw-ratelimit-reset` 等待、等待过长抛错、230020 重试、重试次数上限、4xx 不重试、非 JSON 响应、无人监听端口的网络错误、超大卡片本地拒绝、错误信息不含凭据、同一接收者 5 QPS 节流。
- 帧编解码：手算字节向量、全字段往返（含负数 int32、最大 uint64、空值头、二进制载荷）、跳过未知字段、11 种畸形输入、编码时的范围校验。
- 卡片：结构断言（2.0、`update_multi`、只用允许的组件、< 30 KB）、按钮 `value` 只含 ID、只渲染票据 `options` 里有的决定、不泄露 `host_ref` / `remember` / diff、用户文本不进 `markdown`、已处理形态、超长输入、`parse_action` 的严格解析。
- 通道：`deliver` / `update` 的渲染与路由、点击 → `Action` → `ActionReply` → 回调响应、外来按钮值与处理函数异常、缺少 `websockets` 时的状态与报错（用 `sys.modules` 屏蔽模拟）。
- 长连接（注入的假连接）：连接地址请求、立即与周期心跳、pong 更新配置、回调应答帧的字段与载荷、乱序分片重组、残缺 / 越界 / 超量分片丢弃、重复事件只处理一次、慢处理函数在时限内得到兜底答复、异常回 500 且重推可再试、其他事件与外来应用、非 event 类型与垃圾帧、对端关闭后重连、静默超时重连、繁忙重试与凭据错误不重连、握手 403 / 超连接数为致命而其他可重试、`ReconnectCount` 上限、退避时间表、`stop()`。
- 真实 WebSocket（`websockets.sync.server` 监听回环端口，缺 `websockets` 时跳过）：心跳、分片回调、应答、对端关闭后自动重连并再次应答；真实服务端拒绝握手时的状态码与头部解析。

`tools/feishu_manual_check.py`：给主人用自己的应用验证的脚本（不由测试运行）：从环境变量读 App ID / Secret / 接收者，获取令牌、建立长连接、发一张假票据的审批卡片、等一次点击并在回调里把卡片改成已处理形态；`--update-api` 再验证 PATCH，`--no-card` 只连接（用于在后台保存长连接方式）。

---

## 8. 看板接入实现（M4-4）

### 8.1 配置与凭据存储（`tatai/integrations/feishu/settings.py`）

- 配置文件：`<DATA_DIR>/feishu-settings.json`（`O_NOFOLLOW` + 临时文件 `fsync` + `os.replace`，严格 `0600`，拒绝符号链接与过宽权限）。
- 默认 `enabled: false`：未启用或未配置凭据时绝不建立长连接，避免开发实例抢走生产机器人的集群回调。
- 关键配置字段：
  - `enabled`、`domain`（`feishu` / `lark`）、可选 `open_base` / `accounts_base`（仅允许 `https://` 或回环 `http://`）、`token_api`、`app_id`；
  - `recipient`：`{"type": "open_id" | "email" | "chat_id" | "user_id" | "union_id", "id": "..."}` 或 `null`；
  - `allowed_operators`：`open_id`（`ou_` 开头）白名单；`recipient.type == "open_id"` 且白名单为空时默认自动允许该接收者本人；发往 `chat_id` 群聊且白名单为空时一律拒绝所有卡片审批/答题点击并提示在设置页配置成员 `open_id`；
  - 通知分类与过滤：`categories`（`completion` / `approval` / `question` / `error`，默认全开）、`endpoints`（`null` 表示全部 7 端，或端标识子集）、`projects`（`null` 表示全部项目，或项目名/路径白名单）。
- App Secret 只写不读（`SecretStore`）：
  - 默认 `KeychainSecretStore` 优先调用 macOS `/usr/bin/security add-generic-password -U -s tatai.feishu -a <app_id> -w ...` / `find-generic-password`（3 秒超时），成功写入钥匙串后自动清理旧回退文件；钥匙串不可用、超时或非 macOS 环境自动回退到 `<DATA_DIR>/feishu-secret.json`（`0600`、`O_NOFOLLOW`）；单测通过 `board.set_feishu_runtime_options(secret_store=...)` 注入文件或内存实现，绝不触碰本机钥匙串。
  - `GET /api/feishu/settings` 永不返回 `app_secret`，仅返回 `app_secret_set: bool`；`PUT /api/feishu/settings` 传非空 `app_secret` 时更新，不传 / `null` / 空串时保留，显式传 `clear_app_secret: true` 时删除；所有日志和错误响应均经过 `errors.scrub()` 脱敏。

### 8.2 运行时服务与双向同步（`tatai/integrations/feishu/service.py`、`tatai/core/board.py`、`tatai/web/app.py`）

- 生命周期：`Board` 挂载 `FeishuService`，`tatai/web/app.py:serve()` 启动 `board.start_feishu()` 并在退出与 `Board.server_close()` 停止。新飞书直连 `enabled == true` 且存在 `app_id` 时，`tatai/web/app.py` 中旧 `feishu_bridge.py` 轮询与 `CardReplies` 自动让位并停止；未启用新通道但存在旧 `feishu-config.json` 时保持原有桥接兼容。
- 会话直达深链：若 `board.relay_settings()` 已启用且有合法 `relay_url`，生成 `https://<relay-host>/?task=<session_id>`；否则回退为 `http://127.0.0.1:<port>/?task=<session_id>`。
- 审批票据双向同步：
  - 订阅 `board.approvals.subscribe(...)`：`approval.created` 通过分类/端/项目过滤后经单工作线程串行投递 `Notice('approval', ...)`（幂等键 `apr:<ticket_id>`），将 `Delivery` 记录存入 `storage` 的 `feishu_state`（`direct_v1.approvals`）。
  - 飞书长连接点击 `approval` 按钮：核对 `is_operator_allowed` → 调用 `board.approvals.decide(tid, choice, decided_by={'via': 'feishu', 'device_id': operator})`（自动应用 `remote_cap` 远程上限）→ 在 2.5 秒内返回 `ActionReply` 原地更新卡片；`forbidden` 返回「受远程权限上限限制，请在电脑端批准」`error` toast 且保留卡片待决状态；`already_decided` / `expired` / `closed` 返回 `warning` toast + 最新已处理形态消除旧按钮；同一操作由回调响应原地更新时跳过冗余 `PATCH`。
  - 本机看板、远程设备、超时过期（`sweep`）或撤销/取消触发的 `approval.updated`，以及服务重启恢复时已终结的历史待决票据，由后台线程异步调用 `channel.update()`（`PATCH`）同步飞书卡片。
- 待答问题卡与完成/出错通知：
  - 首次启用时 `seed_existing()` 记录所有既有已完成会话，不重发历史旧通知；正常完成受 `categories.completion` 控制，带 `last_error` 的失败完成受 `categories.error` 控制；10 分钟内同会话再次完成时将上一张卡片 `PATCH` 折叠为 `superseded=True`。
  - 自动发现 Claude（`claude_waits`）、Antigravity（`antigravity_waits`）与 Codex（`bridge.pending_questions()`）待答结构化问题并发送 `question_card`；飞书点选后校验操作者权限并直接回填对应宿主答题通道，原地更新卡片为「已回答」；若用户在看板先通过 `POST /api/sessions/<sid>/questions` 作答，立即唤醒扫描并通过 `PATCH` 将飞书卡片同步为已回答形态。
- 「确认是我」邮箱绑定辅助：接收者类型为 `email`（或传入 `mode: "bind"`）时，`POST /api/feishu/test-card` 发送带「确认是我」按钮的卡片；点击回调捕获 `operator.open_id` 记入 `detected_open_id`，设置页可传 `adopt_detected_open_id: true` 一键切换接收者为 `open_id` 并加入 `allowed_operators`。

### 8.3 给前端设置页与健康面板的 HTTP 契约（`tatai/web/handlers/feishu.py`）

全部 `/api/feishu/*` 接口均要求本机主体（`from_local_browser() == True`，远程设备一律返回 `403`）；写接口额外校验 `Origin`。

| 接口 | 用途 | 关键响应字段 |
|---|---|---|
| `GET /api/feishu/status` | 通道状态、长连接状态与分步引导 | `enabled`、`configured`、`credentials_set`、`recipient_set`、`available`、`actions`、`websockets_available`、`connection_state`（`idle`/`connecting`/`connected`/`reconnecting`/`stopped`/`failed`）、`last_error`、`reason`、`detected_open_id`、`last_test_card`、`setup_steps` |
| `GET /api/feishu/settings` | 读取脱敏配置（不含 `app_secret`） | `enabled`、`domain`、`open_base`、`accounts_base`、`token_api`、`app_id`、`app_secret_set`、`recipient`、`allowed_operators`、`categories`、`endpoints`、`projects`、`available_endpoints` |
| `PUT /api/feishu/settings` | 更新配置并热重载/重连，推进 `event_seq` | 支持部分更新；`app_secret` 只写不读，`clear_app_secret: true` 清除，`adopt_detected_open_id: true` 采纳捕获的 `open_id`；返回 `{ok, settings, status}` |
| `POST /api/feishu/test-token` | 验证临时或已保存凭据有效性（`tenant_token(force=True)`），已保存启用时拉起长连接 | 返回 `{ok, expires_in, status}`（不含令牌或密钥） |
| `POST /api/feishu/test-card` | 发送交互测试卡 / 邮箱绑定「确认是我」卡 | 可选 `{recipient, mode, auto_bind}`；返回 `{ok, request_id, message_id, mode, recipient, status}` |
| `POST /api/feishu/reconnect` | 手动触发长连接重连 | 返回 `{ok, status}` |
| `GET /api/summary`（新增 `feishu` 字段） | 菜单栏与健康面板轻量只读摘要（无 I/O、无钥匙串调用） | `feishu: {enabled, configured, state, available, actions, last_error}` |

### 8.4 新增集成测试（`tests/test_feishu_integration_http.py`）

18 个用例覆盖：配置文件 `0600` / `O_NOFOLLOW` / 拒绝符号链接与宽权限、`FileSecretStore` 与注入假执行器的 `KeychainSecretStore`（含超时回退）、操作者鉴权与通知分类/端/项目过滤、中继/本机深链生成、`/api/feishu/settings` 只写不读零泄露与远程 `403`、`/api/feishu/test-token` / `test-card` / 邮箱绑定捕获 `open_id` / 一键采纳 / `reconnect`、第 4–5 步未设接收者先建长连接、缺 `websockets` 降级仅保留发送、审批票据完整闭环（飞书批准、`remote_cap='deny_only'` 拦截批准允许拒绝、群聊无白名单与陌生人拦截、本机批准/取消/过期自动 `PATCH` 飞书卡片）、三家宿主问题卡双向同步、初始 seed 不重发旧会话与 10 分钟内二次完成折叠旧卡。

---

## 9. 未验证的点（需要用真实应用确认）

1. 卡片回调经长连接到达时，数据帧的 `type` 头是 `event`、`payload` 是新版 `card.action.trigger` 的 JSON（两个官方 SDK 只处理 `event` 类型、忽略 `card` 类型，据此推断，未实际抓包）。
2. 回调应答载荷 `{"code": 200, "data": base64(JSON)}` 中省略 `headers` 字段可被服务端接受（Python SDK 的序列化行为未逐字确认，Go SDK 发送 `"headers": null`）。
3. 长连接模式下，回调应答里的 `card` 能像 Webhook 一样原地更新卡片、`toast` 能正常弹出。
4. 服务端实际下发的 `ClientConfig` 数值（心跳间隔、重连次数与间隔）；本实现以 SDK 默认值为初值，以服务端下发为准。
5. 卡片回调在处理超时后是否重推、重推时 `event_id` 是否不变（文档只对事件明确写了「超时重推」）。
6. 重连间隔短于服务端 `ReconnectInterval`（从 5 秒指数增长）是否会被限制；官方 SDK 是固定按该间隔重试。
7. Lark（larksuite.com）的长连接接口 `https://open.larksuite.com/callback/ws/endpoint` 与飞书行为一致（SDK 用同一路径拼接域名，未在 Lark 租户实测）。
8. 新版 OAuth 令牌接口（JWT 令牌）用于 `im/v1` 接口、以及在 Lark 上可用；默认没有使用它。
9. 卡片 2.0 的实际渲染与校验：本实现用到的属性（`div` 内 `plain_text` 的 `text_color` / `text_size: notation`、`column_set` 的 `flex_mode: flow` 与 `column` 的 `width: auto`、按钮的 `behaviors` / `confirm` / `primary_filled`、`config.summary`、`header.subtitle`）都取自官方文档，但 2.0 对未知属性会报错，必须用真实发送确认一次；测试只能断言结构。
10. `receive_id_type=email` 除机器人可用范围外是否还需要其他权限；文档未列出。
11. 群 `chat_id` 最省事的获取方式（群设置里是否可直接看到，或需要订阅「机器人进群」事件 `im.chat.member.bot.added_v1` 自动取得）。
12. 长连接下的事件 `payload` 是否可能带 `payload_encoding`（如压缩）；两个 SDK 都不处理该字段，本实现同样按原文解析。
13. App ID 的格式（本实现只校验字符集与长度，不强制 `cli_` 前缀）与 App Secret 的字符集（校验为 8–256 个可见 ASCII 字符）。
14. 企业管理员是否需要审核应用发布，以及飞书个人版 / 小团队租户能否创建企业自建应用并使用长连接。
15. 长连接每个应用 50 个连接的上限在看板场景下不会触及，但「超出上限」的握手响应头（`Handshake-Autherrcode: 1000040350`）只来自 SDK 源码。
