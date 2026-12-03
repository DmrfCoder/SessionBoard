# 塔台中继协议 v1（tatai-relay v1）

> 状态：草案，待审查　｜　任务：M3-1；M3-2b 按中继实现的反馈修订（9.4、12、14、15、16.10、19）；M3-4 补齐 11.3 白名单与全链路联调核验　｜　日期：2026-11-22
>
> 本文是规范性文档：字段名、字节布局、标签字符串、上限取值都以本文为准。参考实现：`tatai/remote/`（Python，电脑端）与 `web/src/relay/`（浏览器 ES 模块）。共享测试向量：`tests/vectors/relay_v1.json`，两种实现都逐字节复现。
>
> 关键词：「必须」「不得」表示强制要求；「应当」表示除非有充分理由，否则照做；「可以」表示可选。

## 目录

1. 目标与非目标
2. 威胁模型
3. 角色与标识
4. 密码学构造
5. 配对
6. 会话握手
7. 记录层
8. 应用层多路复用
9. 外层信封与中继职责
10. 撤销
11. 远程主体与本机转发规则
12. 错误码
13. 版本协商与防降级
14. 各类上限的取值及理由
15. 隐私、日志与免费额度
16. 已知局限
17. 调研结论
18. 未决问题
19. 实现说明

---

## 1. 目标与非目标

**目标**

- 用户在任何网络下用手机浏览器打开中继域名，就能访问自己电脑上的看板；不装 App、不挂代理。
- **中继看不到内容**：所有接口请求、事件流、图片、上传都在端到端加密通道里传输，中继只看到路由所需的最少元数据（第 9、15 节）。
- **中继改不了内容**：任何篡改、重放、丢弃、重排都会被两端发现，连接随即失败（只能造成不可用，见第 2 节）。
- 设备配对一次即长期可用；电脑端可以逐个撤销设备，撤销立即生效。
- 每次连接都有前向保密：长期密钥将来泄露，也解不开过去录下的流量。
- 协议核心与网络、线程无关（纯状态机），可以被不同的 I/O 层驱动。
- 两端实现互通，可由第三方根据本文独立实现。

**非目标（v1 不做）**

- 防止中继拒绝服务、丢弃或拖慢流量（中继只被信任「可用性」，它本来就能断网）。
- 防流量分析：不填充长度、不掩盖时序；中继能看到每条消息的大小和时间。
- 防恶意中继下发篡改过的网页（第 16.1 节，已知局限）。
- 账号体系、多用户、设备间互相通信、电脑之间互联、局域网直连（D6）。
- 中继对设备做密码学认证（由 agent 在握手里认证设备，见第 9.4 节）。
- 保护已被攻破的终端：电脑被入侵、手机浏览器被植入恶意扩展，不在保护范围内。

## 2. 威胁模型

### 2.1 信任假设

| 对象 | 信任什么 | 不信任什么 |
|---|---|---|
| 中继（含运营方、被入侵的中继、云厂商） | 可用性：大体上会转发消息 | 机密性、完整性、身份声明、时序 |
| 外层 TLS（WSS） | 防路径上的第三方窃听与篡改；保护元数据 | 不作为内容安全的依据（中继本身是 TLS 端点） |
| 电脑端（agent）进程与本机数据目录 | 全部 | — |
| 已配对的浏览器（device） | 是主人自己的设备 | 设备可能丢失、被撤销；受远程上限约束（4.4 节，属于 M2/M3-3） |
| 浏览器下发的网页代码 | **必须**信任（见 16.1） | — |

### 2.2 对手能力与应对

| # | 对手与能力 | 应对 | 结论 |
|---|---|---|---|
| T1 | 中继被动读取所有转发字节 | 配对与握手之后的一切都在 AES-256-GCM 记录里；握手里设备身份（`device_pub`）也加密传输 | 防住 |
| T2 | 中继篡改任意字节 | 握手消息被签名与转录哈希覆盖；记录有 GCM 认证标签，标签失败即断开（`decrypt_failed`） | 防住（表现为断开） |
| T3 | 中继重放、丢弃、重排记录 | 每个方向独立的 64 位序号，必须严格等于下一个期望值；不同会话密钥不同，跨会话重放必然解密失败 | 防住（表现为断开） |
| T4 | 中继冒充电脑（自己生成密钥） | 设备只接受哈希等于二维码里 `agent_id` 的公钥（配对时）或已固定的公钥（之后每次握手），并验证签名 | 防住 |
| T5 | 中继冒充设备 | agent 只接受注册表里的设备公钥；握手要求设备签名转录并给出 finished MAC | 防住 |
| T6 | 中继在配对时做中间人 | 配对密钥（128 位）只在二维码片段里，中继看不到；配对会话密钥由 ECDH 结果与配对密钥共同派生，中继算不出 | 防住 |
| T7 | 中继看到 `pairing_id` 后抢先配对 | `pairing_id` 是配对密钥的单向派生值；没有密钥既读不了回复也完成不了认证；失败 3 次后配对作废 | 防住（最多让本次二维码作废） |
| T8 | 降级：剥离设备声明的高版本、篡改所选版本 | 版本列表和所选版本都在签名的转录里；设备另外检查「所选 = 双方共同最高」 | 防住 |
| T9 | 中继把发给 A 中继的挑战转给 agent 签名，冒充 agent 连到 B 中继 | 挑战签名绑定中继主机名（`relay_host`）与 `agent_id` | 防住 |
| T10 | 二维码被偷拍、被扫码 App 上传（配对密钥泄露） | 10 分钟有效、单次使用；新建二维码即作废旧的；**每次配对都必须由用户在电脑端（或已配对的设备上）确认**，电脑与手机各自显示由配对密钥材料和完整转录派生的 6 位校验码供比对（5.7、5.8）；被拒绝的尝试计入失败次数 | 防住，前提是用户只确认与自己手机校验码一致的请求。残余风险：用户不比对就点确认（界面须要求比对，见 16.9）；关闭确认选项则退回「部分防住」（5.8） |
| T11 | 电脑端长期密钥日后泄露 | 会话密钥只来自临时 ECDH，用完即弃 | 过去的会话不受影响；泄露后攻击者可冒充电脑，需重置身份并让设备重新配对 |
| T12 | 手机丢失 / 浏览器数据被拷走 | 设备私钥为 WebCrypto 不可导出密钥，脚本读不出私钥字节；电脑端撤销设备 | 部分：拿到已解锁浏览器的人在撤销前可以使用 |
| T13 | 被撤销的设备 | 撤销即删记录并断开现有会话；之后握手得到经过认证的拒绝（`device_not_recognized`） | 防住 |
| T14 | 恶意或被入侵的网页代码（来自中继域名） | 前端开源、可复现构建并公布哈希、支持自建中继（16.1） | **不设防** |
| T15 | 同源下的其他页面或 XSS | 网页外壳必须独占一个源，严格 CSP，不加载第三方脚本（16.2） | 依赖部署约束 |
| T16 | 中继或第三方让 agent 做大量 ECDH/签名（DoS） | 中继限流（9.4）；agent 侧每阶段 20 秒超时、配对并发上限 | 缓解，不保证 |
| T17 | 流量分析（大小、时序、连接时间） | — | **不设防**（非目标） |
| T18 | 伪造的明文 ALERT | 设备只把未认证的 ALERT 当作「连接失败」的提示，不据此改变本地状态；撤销等关键结论只来自加密的 CLOSE | 只能造成不可用 |
| T19 | 本机其他进程调用本机服务 | 不属本协议；由 D8 本机鉴权解决 | 范围外 |

## 3. 角色与标识

### 3.1 角色

- **agent**：电脑端连接器，内嵌在本机后台服务里（M3-3 实现 I/O），向中继建立一条出站 WSS 长连接（agent link），在上面多路复用所有设备的连接。持有长期身份密钥。
- **device**：一个浏览器（准确说是「一个浏览器存储分区 × 一台电脑」），从中继域名加载网页外壳，每台被配对的电脑各有一把设备密钥。每个页面/标签页与中继建一条 WSS（client link）。
- **relay**：中继，只做路由、限流和 agent 的签名挑战，看不到内容。
- **local service**：本机看板服务（现在的 `scripts/server.py`）。agent 把远程请求按第 11 节的规则转给它。

### 3.2 标识

| 名字 | 长度 | 定义 | 谁能看到 |
|---|---|---|---|
| `agent_pub` | 65 | agent 长期 ECDSA P-256 公钥，未压缩 SEC1 点 `0x04‖X‖Y` | 中继、设备 |
| `agent_id` | 32 | `SHA-256("tatai-relay-v1 agent-id" ‖ 0x00 ‖ agent_pub)`；自证明，不需注册 | 中继、设备、二维码 |
| `device_pub` | 65 | 设备 ECDSA P-256 公钥（每次配对新生成，私钥不可导出） | 仅 agent（加密传输） |
| `device_id` | 32 | `SHA-256("tatai-relay-v1 device-id" ‖ 0x00 ‖ device_pub)` | 仅 agent 与设备本身 |
| `pairing_secret` | 16 | 配对密钥，CSPRNG 生成 | 仅二维码片段 |
| `pairing_id` | 16 | `HKDF(pairing_secret, salt, "tatai-relay-v1 pairing-id", 16)`，见 4.4 | 中继可见，单向 |
| `conn_id` | u32 | 中继在一条 agent link 上分配给每个客户端连接的编号；单调递增、不复用 | 中继、agent |
| `stream_id` | u32 | 会话内请求流编号，由设备从 1 开始逐个递增分配 | 仅两端（加密） |

文本中的 `agent_id`（二维码、存储键）用无填充 base64url（43 个字符）。base64url 解码**必须**拒绝非规范写法（多余位非零、带填充、非法字符），保证每个值只有一种拼写。

**设备密钥按电脑分别生成。** 同一浏览器配对两台电脑会得到两个不相关的 `device_id`：电脑之间无法关联同一设备，撤销也互不影响。

## 4. 密码学构造

### 4.1 算法套件 v1（suite 1）

| 用途 | 算法 |
|---|---|
| 密钥协商 | ECDH P-256（输出共享点的 32 字节 x 坐标；WebCrypto `deriveBits(ECDH, 256)` 与 Python `exchange(ECDH())` 一致） |
| 签名 | ECDSA P-256 + SHA-256，签名编码为 64 字节 `r‖s`（IEEE P1363，即 WebCrypto 格式；Python 端与 DER 互转） |
| 密钥派生 | HKDF-SHA256（RFC 5869） |
| 认证加密 | AES-256-GCM，96 位 nonce，128 位标签 |
| 哈希 / MAC | SHA-256 / HMAC-SHA256 |

不使用 X25519 / Ed25519 / ChaCha20-Poly1305：WebCrypto 直到近几年才支持 X25519（Chrome 133、Safari 17）和 Ed25519（Chrome 137、Safari 17），ChaCha20-Poly1305 不在 WebCrypto 正式规范里；内核较旧的应用内置浏览器普遍没有（17.2 节）。协议版本号决定套件，v1 只有 suite 1；将来换套件即升版本（第 13 节）。

### 4.2 公钥编码与校验

- 线上所有公钥都是 65 字节未压缩点。实现**必须**先检查长度为 65 且首字节为 `0x04`，再交给密码库解析。理由：两个库都接受 33 字节压缩点（实测），而 Safari 的 WebCrypto 不支持压缩点；统一只收未压缩点，避免同一把密钥有两种编码。
- 点必须在曲线上。各库的做法（查证与实测结论）：
  - Python `cryptography` 50.0.2（OpenSSL 4.0.3）：`EllipticCurvePublicKey.from_encoded_point` 对曲线外的点抛 `ValueError("Invalid EC key")`，对压缩点则接受（实测）。Python 端依赖它做点校验。
  - WebCrypto 规范：ECDSA / ECDH 的 `raw` 导入按 SEC1 2.3.4 转换，规定「解码错误或无穷远点抛 `DataError`」，但 `raw` 分支**没有**像 spki / jwk 分支那样显式要求「不在曲线上则 `DataError`」。
  - Node v26 WebCrypto：`importKey('raw', …)` 对曲线外的点、全零坐标、单字节 `0x00`（无穷远点）都抛 `DataError`，对压缩点则接受（实测）。
  - 浏览器：未在真机上实测。
  - 因此 JS 端不依赖浏览器的导入校验，自己先检查曲线方程 `y² ≡ x³ − 3x + b (mod p)` 且 `x, y < p`（`isOnCurve()`，公钥不是秘密，无需常数时间），再交给 WebCrypto 导入。这是参数校验，不是新的密码原语。
  - 补充：设备一侧用于 ECDSA 验证的只有 `agent_pub`，它先经过「哈希等于 `agent_id`」的检查；临时 ECDH 密钥只用一次，即使出现无效曲线攻击也拿不到可重复利用的秘密。点校验是纵深防御。
- P-256 的余因子为 1，校验过的点不会产生小子群问题；共享秘密不会是无穷远点。
- ECDSA 验证前检查签名长度为 64 字节、`0 < r, s < n`；任何解析失败都视为验证失败，不抛出携带输入的异常。

### 4.3 常量与标签

所有标签都是 ASCII 字节串，任何两个用途不共用标签：

| 名字 | 字节 |
|---|---|
| `HKDF_SALT` | `tatai-relay-v1` |
| `LABEL_PREFIX` | `tatai-relay-v1 `（末尾有一个空格） |
| `AGENT_ID_LABEL` | `tatai-relay-v1 agent-id` |
| `DEVICE_ID_LABEL` | `tatai-relay-v1 device-id` |
| `PAIRING_ID_LABEL` | `tatai-relay-v1 pairing-id` |
| `PAIRING_CONTEXT` | `tatai-relay-v1 pairing` |
| `HANDSHAKE_CONTEXT` | `tatai-relay-v1 handshake` |
| `RELAY_AUTH_LABEL` | `tatai-relay-v1 relay-auth` |

### 4.4 派生函数

```
KDF(IKM, label, th, L) = HKDF-SHA256(IKM = IKM,
                                     salt = "tatai-relay-v1",
                                     info = LABEL_PREFIX ‖ ASCII(label) ‖ 0x00 ‖ th,
                                     L = L)
pairing_id = HKDF-SHA256(IKM = pairing_secret, salt = "tatai-relay-v1",
                         info = "tatai-relay-v1 pairing-id", L = 16)
```

- 采用「常量 salt + info 里放标签与转录哈希」的形式，相当于 TLS 1.3 的 `Derive-Secret`。每次调用都用 HKDF 完整的 Extract+Expand，因为 WebCrypto 不单独提供 Expand。
- 一个阶段（`phase` ∈ {`pair`, `hs`}）派生 6 个值：

| 名字 | label | 长度 |
|---|---|---|
| `a2d.key` | `<phase> a2d key` | 32 |
| `a2d.iv` | `<phase> a2d iv` | 12 |
| `d2a.key` | `<phase> d2a key` | 32 |
| `d2a.iv` | `<phase> d2a iv` | 12 |
| `finished_agent` | `<phase> agent finished` | 32 |
| `finished_device` | `<phase> device finished` | 32 |

- 会话流量密钥（traffic keys）：label 为 `app a2d key`、`app a2d iv`、`app d2a key`、`app d2a iv`。
- 配对校验码：label 为 `pair verification code`，长度 8，IKM 与配对阶段相同，th 为完整配对转录（5.7 节）。
- `a2d` 指 agent→device，`d2a` 指 device→agent。两个方向各有独立的密钥与 IV。

### 4.5 转录哈希

转录（transcript）是一串按顺序加入的字节串条目，第一个条目是上下文标签：

```
digest(entries) = SHA-256( ‖ over entries e:  u32be(len(e)) ‖ e )
```

每个条目带长度前缀，所以条目之间不会产生拼接歧义。实现可以每次重新计算（转录不超过 1 KB）。

### 4.6 签名与 finished

```
signature_message(purpose, th) = LABEL_PREFIX ‖ ASCII(purpose) ‖ 0x00 ‖ th
sig      = ECDSA-P256-SHA256(private_key, signature_message(purpose, th))
finished = HMAC-SHA256(finished_key, th)
```

`purpose` 取值：`pair agent-sig`、`pair device-sig`、`hs agent-sig`、`hs device-sig`。finished 的比较**必须**常数时间。

### 4.7 AEAD 与 nonce

```
nonce(iv, seq) = iv XOR (0x00000000 ‖ u64be(seq))      // 12 字节
ciphertext     = AES-256-GCM-Encrypt(key, nonce, plaintext, aad) = ct ‖ tag(16)
```

nonce 不重复的论证：每个 (key, 方向) 只由一方使用；同一把 key 下 `seq` 严格递增且不回绕（第 7 节上限）；配对与握手阶段的 key 只用于按消息类型固定的序号（配对 a2d：0、1、2；其余：0），每个序号至多一条消息；不同会话的 key 来自不同的临时 ECDH 与随机数，碰撞概率可忽略。

### 4.8 随机数、比较与密钥材料

- 随机数只来自系统 CSPRNG：Python `os.urandom`、浏览器 `crypto.getRandomValues`；临时密钥由 OpenSSL / WebCrypto 生成。测试向量通过可注入的随机源（`FixedRandomness`）实现确定性，生产代码路径里不存在固定随机数。
- 所有与密钥有关的比较（`agent_id` 对公钥哈希、`pairing_id`、finished、注册表里的公钥）都用常数时间比较（Python `hmac.compare_digest`，JS 逐字节异或累加）。长度不是秘密。
- 异常信息是固定字符串，不包含密钥、明文、对端数据；对象的 `repr` 不打印密钥。
- 浏览器端会话密钥以不可导出的 `CryptoKey` 导入后立即清零原始字节；设备长期私钥从生成起就是不可导出的。Python 无法可靠清零 `bytes`，属于已知局限（16.6）。
- 生产签名是随机化 ECDSA（与 WebCrypto 一致）。测试向量用 RFC 6979 确定性签名生成，以便重新生成时逐字节一致（19.2）。

## 5. 配对

### 5.1 二维码链接

```
https://<relay-host>/pair#v=1&a=<agent_id, base64url 43 字符>&s=<pairing_secret, base64url 22 字符>
```

- 参数全部在 URL 片段（`#` 之后），浏览器不会把它发给服务器。生成顺序固定为 `v`、`a`、`s`；解析时可接受任意顺序，**必须**拒绝重复键与缺失键，**应当**忽略未知键（为将来加字段）。
- `v` 是链接格式版本，v1 为 `1`；未知版本提示「请刷新页面」。
- 页面拿到参数后**应当**立刻用 `history.replaceState` 抹掉片段，避免它留在历史记录和书签同步里。
- 设备显示名由设备在配对前确定（默认取「机型 · 浏览器」，可编辑），规则：UTF-8 编码 1–96 字节，不含 C0/C1 控制字符，不含孤立代理项。

agent 侧的配对记录（`PairingOffer`）：`pairing_secret`、`pairing_id`、创建时间、`expires_at = created_at + 600 s`、是否已用、失败次数、进行中的尝试数。规则：

- 同一时间只有一个有效记录：新建或取消二维码即作废旧的，屏幕上的二维码就是唯一有效的那个。旧记录上仍在进行或等待确认的尝试一并结束（`pairing_invalid`）。
- 有效 = 未使用 且 失败次数 < 3 且 未过期。
- 同一记录最多 4 个并发进行中的尝试，「等待确认」也算在内；尝试无论以何种方式结束都归还名额。
- 失败次数在以下情况加一：PAIR_AUTH 验证失败；用户在电脑上拒绝了一个请求。超时未确认不计为失败（多半是用户走开了）。
- **确认**一次即作废（5.8 节）；过期、取消、失败 3 次也作废。
- 10 分钟有效期约束的是「新的尝试」：PAIR_HELLO 与 PAIR_AUTH 到达时记录必须有效。在有效期内通过验证、已进入等待确认的尝试，不因记录随后过期而失效，只受自己的确认时限（默认 120 秒）约束。理由：配对密钥的作用（认证首次公钥交换）在 PAIR_AUTH 验证通过时已经完成，之后决定配对与否的是用户的明确确认；若随记录一起作废，用户在第 9 分 50 秒扫码就只剩 10 秒确认。因此从生成二维码到最后一次可能的确认，最长约 10 分钟 + 120 秒。
- 已配对设备数达到上限（默认 5，可被中继在 `AGENT_READY` 里调低）时拒绝新配对（`device_limit`），确认时再查一次。

### 5.2 消息流程

```mermaid
sequenceDiagram
    participant U as 用户
    participant D as 浏览器(device)
    participant R as 中继
    participant A as 电脑(agent)
    A->>U: 显示二维码 https://relay/pair#v=1&a=agent_id&s=secret
    U->>D: 扫码打开（片段不发给服务器）
    D->>D: 生成不可导出的设备密钥、临时密钥
    D->>R: CLIENT_OPEN(agent_id)
    R->>A: CONN_OPEN(conn_id)
    R->>D: CLIENT_OPENED
    D->>A: PAIR_HELLO(versions, agent_id, pairing_id, eph_d, nonce_d)
    Note over A: 查找 pairing_id、检查有效期<br/>shared = ECDH(eph_a, eph_d)<br/>keys = KDF(shared ‖ secret, "pair", th)
    A->>D: PAIR_REPLY(version, versions, eph_a, nonce_a, Enc{agent_pub, sig_a, fin_a})
    Note over D: 解密成功 ⇒ 对方知道 secret<br/>检查 H(agent_pub) == 二维码里的 agent_id<br/>验证 sig_a、fin_a
    D->>A: PAIR_AUTH(Enc{device_pub, name, sig_d, fin_d})
    Note over D: 计算校验码 code_d
    Note over A: 解密成功 ⇒ 设备知道 secret<br/>验证 sig_d（持有私钥）、fin_d<br/>计算校验码 code_a（不登记、不作废记录）
    A->>D: PAIR_WAIT(Enc{timeout = 120})
    A->>R: CONN_READY(conn_id)（对端已认证，解除中继的握手计时）
    A->>U: 「允许『张三的 iPhone』连接吗？校验码 315 135」
    D->>U: 「请在电脑上确认，校验码 315 135」
    loop 等待期间每 20 秒
        D->>R: PING（信封层）
        R->>D: PONG
    end
    U->>A: 核对两边校验码一致后点「允许」
    Note over A: 再查一次设备数上限<br/>作废配对记录，登记设备<br/>同一记录上的其他尝试 → pairing_superseded
    A->>D: PAIR_DONE(Enc{status = 0, agent_name})
    Note over D: 保存 {agent_id, agent_pub, agent_name, 设备私钥句柄}
    D->>A: HELLO …（同一连接上直接进入第 6 节握手）
    Note over U,A: 拒绝 → PAIR_DONE(pairing_rejected)；120 秒未确认 → PAIR_DONE(pairing_unconfirmed)
```

### 5.3 字节布局

所有整数为大端。`versions` 编码为 `u8 n ‖ n 个 u8`，见第 13 节。

**PAIR_HELLO**（device→agent，无加密；示例长度 149）

| 偏移 | 长度 | 字段 |
|---|---|---|
| 0 | 1 | `0x01`（hello 帧格式代号，固定） |
| 1 | 1 | `0x01` 类型 PAIR_HELLO |
| 2 | 1+n | `versions`（设备支持的版本，严格降序） |
| 3+n | 32 | `agent_id`（来自二维码） |
| … | 16 | `pairing_id` |
| … | 65 | `eph_d`（设备临时 ECDH 公钥） |
| … | 32 | `nonce_d` |

**PAIR_REPLY**（agent→device；示例长度 278）

| 字段 | 长度 | 说明 |
|---|---|---|
| `version` | 1 | 所选版本（首字节） |
| 类型 | 1 | `0x02` |
| `versions` | 1+n | agent 支持的版本 |
| `eph_a` | 65 | agent 临时公钥 |
| `nonce_a` | 32 | |
| `ct` | 177 | `AES-GCM(pair.a2d.key, nonce(pair.a2d.iv, 0), agent_pub(65) ‖ sig_a(64) ‖ fin_a(32), aad = 本消息 ct 之前的全部字节)` |

**PAIR_AUTH**（device→agent）：`version ‖ 0x03 ‖ ct`，其中 `ct = AES-GCM(pair.d2a.key, nonce(pair.d2a.iv, 0), device_pub(65) ‖ u8 L ‖ name(L) ‖ sig_d(64) ‖ fin_d(32), aad = 前 2 字节)`。

**PAIR_WAIT**（agent→device，需要确认时才发；长度 20）：`version ‖ 0x05 ‖ ct`，其中 `ct = AES-GCM(pair.a2d.key, nonce(pair.a2d.iv, 1), u16 timeout_seconds, aad = 前 2 字节)`。`timeout_seconds` 取 1–3600，是 agent 等待用户确认的时限。它告诉设备：电脑已验证了你，正在等用户确认。

**PAIR_DONE**（agent→device）：`version ‖ 0x04 ‖ ct`，其中 `ct = AES-GCM(pair.a2d.key, nonce(pair.a2d.iv, 2), u16 status ‖ u8 L ‖ agent_name(L), aad = 前 2 字节)`。`status = 0` 表示成功，否则为错误码：`pairing_rejected`、`pairing_unconfirmed`、`pairing_superseded`、`pairing_invalid`、`device_limit` 等（第 12 节）。

pairing 密钥下的 AES-GCM 序号按消息类型固定：a2d 方向 PAIR_REPLY = 0、PAIR_WAIT = 1、PAIR_DONE = 2（不发 PAIR_WAIT 时 1 不使用）；d2a 方向 PAIR_AUTH = 0。每个序号至多使用一次。

设备在发出 PAIR_AUTH 后，下一条消息必须是 PAIR_WAIT 或 PAIR_DONE；收到 PAIR_WAIT 后，下一条必须是 PAIR_DONE。设备无法、也不需要判断 agent 是否开启了确认，两种顺序都接受。

### 5.4 转录与密钥（逐步）

```
T  = [ PAIRING_CONTEXT ]
T += PAIR_HELLO（完整字节）
T += PAIR_REPLY 的前缀（ct 之前）
th_keys = digest(T)
shared  = ECDH(eph_priv, peer_eph_pub)                    // 32 字节
keys    = 4.4 节的 6 个值，IKM = shared ‖ pairing_secret，phase = "pair"，th = th_keys
T += agent_pub          → th_agent_sig      ;  sig_a = Sign(agent_priv, signature_message("pair agent-sig", th_agent_sig))
T += sig_a              → th_agent_finished ;  fin_a = HMAC(keys.finished_agent, th_agent_finished)
T += fin_a
T += device_pub
T += name（UTF-8 字节，不含长度前缀）→ th_device_sig ; sig_d = Sign(device_priv, signature_message("pair device-sig", th_device_sig))
T += sig_d              → th_device_finished ; fin_d = HMAC(keys.finished_device, th_device_finished)
T += fin_d              → th_complete        ; 完整的配对转录，用于 5.7 节的校验码
```

### 5.5 双向认证的依据

- **设备确认拿到的是这台电脑的公钥**：`SHA-256(AGENT_ID_LABEL ‖ 0x00 ‖ agent_pub)` 必须等于二维码里的 `agent_id`（常数时间比较）；`sig_a` 证明对方持有该公钥的私钥；PAIR_REPLY 能用含 `pairing_secret` 的密钥解开，证明对方是展示二维码的那台电脑而不是只拿到 `agent_id` 的中继。
- **电脑确认对方持有二维码**：PAIR_AUTH 能用含 `pairing_secret` 的密钥解开、`fin_d` 正确；`sig_d` 证明设备持有 `device_pub` 的私钥，`name` 被签名覆盖。
- 中继能看到 `pairing_id`，但离线穷举 128 位配对密钥不可行。

### 5.6 agent 侧检查顺序

1. 解析 PAIR_HELLO；`pairing_id` 常数时间比较、记录有效、进行中尝试 < 4，否则 ALERT `pairing_invalid`（不区分不存在/过期/已用，前端统一提示「二维码已失效，请在电脑上刷新」）。
2. 已配对设备数达到上限 → ALERT `device_limit`。
3. 选版本（无共同版本 → `unsupported_version`），`agent_id` 必须是自己（否则 `pairing_invalid`）。
4. 收到 PAIR_AUTH：解密、解析公钥、验签、验 finished；任一失败 → ALERT（解密与验证失败为 `pairing_failed`），失败次数 +1。连接无论以何种方式结束（失败、超时、被中继断开），都归还它占用的并发尝试名额。
5. 从这里起设备已经通过认证，之后的任何拒绝都用加密的 PAIR_DONE(status) 而不是明文 ALERT，设备可以相信其中的原因。再次检查记录仍有效（期间可能过期或被别的尝试用掉）→ 否则 PAIR_DONE(`pairing_invalid`)。
6. 设备数上限复查 → 否则 PAIR_DONE(`device_limit`)。
7. 计算校验码（5.7），发 PAIR_WAIT(timeout)，向中继发 CONN_READY，进入「等待确认」，向应用层发出确认请求（5.8）。**此时不登记设备、不作废配对记录。**
8. 用户确认 → 见 5.8；连接随后进入 `paired` 阶段，等待同一连接上的 HELLO（20 秒）。

### 5.7 校验码

电脑和手机各自独立算出同一个 6 位数字，各自显示，由用户比对。

```
code_bytes = KDF(IKM = shared ‖ pairing_secret, label = "pair verification code", th = th_complete, L = 8)
code       = u64be(code_bytes) mod 1 000 000
display    = 六位补零后分成两组，中间一个空格，例如 code = 42917 → "042 917"
```

- `IKM` 与派生配对密钥的相同，`th_complete` 是 5.4 节加入 `fin_d` 之后的完整转录哈希；标签 `pair verification code` 不与任何现有标签重复。设备在算出 `fin_d` 后即可算出校验码，agent 在验证完 `fin_d` 后算出。
- **不同尝试互不相关**：每次尝试的临时密钥与随机数都不同，`shared` 与 `th_complete` 随之不同；HKDF 的输出在密码学意义上与其他尝试无关。
- **中继算不出**：`IKM` 含 ECDH 共享秘密与配对密钥，中继两者都没有。即使配对密钥泄露，第三方也算不出另一台设备那次尝试的校验码（缺那次的 ECDH 私钥）。
- **转录不同则校验码不同**：`th_complete` 覆盖双方看到的每一条配对消息、双方公钥、设备名、签名与 finished。实际上转录不一致时解密或 finished 校验会先失败，校验码是又一道独立的比对。
- **取模偏差**：`2^64 mod 10^6 = 551616`，所以 0–551615 这些值比其余值多出现一次，即每个值的概率为 `⌊2^64/10^6⌋` 或 `⌊2^64/10^6⌋+1` 除以 `2^64`，相对偏差约 `10^6 / 2^64 ≈ 5.4 × 10^-14`（小于 `2^-44`），可以忽略，无需拒绝采样。
- 校验码只用于人工比对，不参与任何密钥派生，也不在网络上传输。
- 测试向量见 `relay_v1.json` 的 `pairing.verification_code` 与 `verification_code_formatting`。

### 5.8 电脑端确认

**为什么需要**：配对密钥只证明「对方看到过这张二维码」。二维码可能被偷拍，扫码 App 也可能把完整链接（含 `#` 之后的部分）上传到自家服务器（未验证），在 10 分钟内抢先扫码的人就能配对。确认步骤让配对必须经过用户在电脑上的明确同意，校验码让用户分辨出哪个请求来自自己手里的手机（设备名可以被冒充，校验码不能）。

**状态**：PAIR_AUTH 验证通过后，连接进入「等待确认」。agent 向应用层给出确认请求事件，至少包含：

| 字段 | 说明 |
|---|---|
| `attempt_id` | 本次尝试的标识（16 个十六进制字符，随机） |
| `device_name` | 设备自报的显示名（未经核实，只作参考） |
| `device_id` | 若确认，将登记的设备标识 |
| `verification_code` | 6 位校验码（整数；显示形式见 5.7） |
| `expires_at` | 等待截止时间（默认验证通过后 120 秒，可配置为 1–3600 秒） |

应用层随后调用确认或拒绝。界面应当把所有等待中的请求都列出来（设备名加校验码），并提示「只确认与手机上显示的校验码一致的那一个」。

**结局**：

| 事件 | agent 的动作 | 设备收到 |
|---|---|---|
| 用户确认 | 再查设备数上限；作废配对记录；登记 `{device_id, device_pub, name, paired_at}`；同一记录上其余的尝试（无论在等确认还是尚未完成认证）全部结束 | PAIR_DONE(`ok`)；其余尝试收到 PAIR_DONE(`pairing_superseded`)，未认证的收到 ALERT(`pairing_superseded`) |
| 用户拒绝 | 失败次数 +1，结束该尝试；配对记录仍然有效，真正的设备可以继续用同一二维码 | PAIR_DONE(`pairing_rejected`) |
| 超过 `expires_at` 未确认 | 结束该尝试（不计失败） | PAIR_DONE(`pairing_unconfirmed`)，手机提示「未在电脑上确认」 |
| 新建或取消二维码 | 结束该记录上的所有尝试 | PAIR_DONE(`pairing_invalid`) |
| 确认时设备数已满 | 结束该尝试 | PAIR_DONE(`device_limit`) |
| 设备断开（CONN_CLOSED）或发来 ALERT | 结束该尝试，确认请求随之撤下 | — |
| 等待期间设备发来其他消息 | 结束该尝试（不计失败） | PAIR_DONE(`unexpected_message`) |

除了确认成功（连接继续用于握手）和设备自己断开之外，每个结局之后 agent 都向中继发 CONN_CLOSE。凡是没有确认成功的结局，agent 都向应用层给出「请求已结束」事件（附原因码），让界面撤下对应的请求。

**谁可以确认**：协议核心不关心，只提供确认与拒绝两个调用。本机服务可以把它们暴露给本机浏览器，也可以暴露给已配对的远程设备（第 11 节）。

**关闭确认（不推荐）**：核心保留 `require_confirmation = false` 选项，仅供测试和将来没有界面的场景使用，默认必须开启。关闭后 PAIR_AUTH 验证通过即登记设备并直接发 PAIR_DONE（不发 PAIR_WAIT、不在此时发 CONN_READY）。安全后果：任何在 10 分钟内拿到二维码链接的人都能悄无声息地成为受信任设备，得到与主人相同的远程控制能力，直到被发现并撤销——也就是 T10 退回到没有确认步骤时的状态。

## 6. 会话握手

每次连接（包括刚配对完的同一连接）都做一次握手。结构是 SIGMA-I / TLS 1.3 双向认证的简化版：临时 ECDH 提供前向保密，双方用长期密钥签名转录，用 finished MAC 证明持有握手密钥；设备身份加密传输（对主动攻击者也保密，因为设备在发出身份之前已验证过 agent 的签名）。

### 6.1 消息流程

```mermaid
sequenceDiagram
    participant D as 浏览器(device)
    participant R as 中继
    participant A as 电脑(agent)
    D->>R: CLIENT_OPEN(agent_id)
    R->>A: CONN_OPEN(conn_id)
    R->>D: CLIENT_OPENED
    D->>A: HELLO(versions, agent_id, eph_d, nonce_d)
    Note over A: 选版本；shared = ECDH；hs keys = KDF(shared, "hs", th)
    A->>D: HELLO_REPLY(version, versions, eph_a, nonce_a, Enc_hs{sig_a, fin_a})
    Note over D: 用已固定的 agent_pub 验 sig_a、fin_a；检查无降级
    D->>A: AUTH(Enc_hs{device_pub, sig_d, fin_d})
    Note over A: 验 sig_d、fin_d；traffic keys = KDF(shared, "app", th_final)<br/>查注册表：device_id 已知且公钥一致？
    alt 设备已登记
        A->>D: RECORD#0 ACCEPT(max_streams, heartbeat, agent_time, agent_name)
        A->>R: CONN_READY(conn_id)
        D->>A: RECORD#0 REQUEST …（之后多路复用）
    else 未知或已撤销
        A->>D: RECORD#0 CLOSE(device_not_recognized)（经过认证的拒绝）
        A->>R: CONN_CLOSE(conn_id, device_not_recognized)
    end
```

### 6.2 字节布局

**HELLO**（device→agent；示例长度 133）：`0x01 ‖ 0x10 ‖ versions ‖ agent_id(32) ‖ eph_d(65) ‖ nonce_d(32)`。

**HELLO_REPLY**（agent→device；示例长度 213）：`version ‖ 0x11 ‖ versions ‖ eph_a(65) ‖ nonce_a(32) ‖ ct(112)`，其中 `ct = AES-GCM(hs.a2d.key, nonce(hs.a2d.iv, 0), sig_a(64) ‖ fin_a(32), aad = ct 之前的全部字节)`。

**AUTH**（device→agent；长度 179）：`version ‖ 0x12 ‖ ct(177)`，其中 `ct = AES-GCM(hs.d2a.key, nonce(hs.d2a.iv, 0), device_pub(65) ‖ sig_d(64) ‖ fin_d(32), aad = 前 2 字节)`。

### 6.3 转录与密钥（逐步）

```
T  = [ HANDSHAKE_CONTEXT ]
T += HELLO（完整字节）
T += HELLO_REPLY 前缀（ct 之前）
th_keys = digest(T)
shared  = ECDH(...)
hs keys = 4.4 节的 6 个值，IKM = shared，phase = "hs"，th = th_keys
T += agent_pub        → th_agent_sig       ; sig_a = Sign(agent_priv, signature_message("hs agent-sig", ·))
T += sig_a            → th_agent_finished  ; fin_a = HMAC(hs.finished_agent, ·)
T += fin_a
T += device_pub       → th_device_sig      ; sig_d = Sign(device_priv, signature_message("hs device-sig", ·))
T += sig_d            → th_device_finished ; fin_d = HMAC(hs.finished_device, ·)
T += fin_d            → th_final
traffic keys = KDF(shared, "app a2d key"/"app a2d iv"/"app d2a key"/"app d2a iv", th_final)
```

转录绑定了：协议上下文、双方声明与选定的版本、`agent_id`（在 HELLO 里）、`agent_pub`、`device_pub`（因而 `device_id`）、双方临时公钥与随机数、双方签名与 finished。任何一方看到的任何字节不同，后续的解密、验签或 finished 必然失败（「握手转录不一致」统一报 `handshake_failed`）。

### 6.4 显式密钥确认

- `fin_a` 证明 agent 推出了与设备相同的握手密钥；`fin_d` 反之。
- agent 发出的第一条记录（seq 0）必须是 ACCEPT 或 CLOSE，用流量密钥加密，证明 agent 推出了相同的流量密钥；设备在收到 ACCEPT 之前不得发送请求。
- 设备收到的第一条记录若不是 ACCEPT/CLOSE → `unexpected_message`。

### 6.5 检查顺序

设备（收到 HELLO_REPLY）：解析 → 版本检查（第 13 节）→ ECDH（校验点）→ 解密（失败 `handshake_failed`）→ 用**已固定**的 `agent_pub` 验签 → 验 finished → 签名、发 AUTH。

agent（收到 HELLO）：解析 → 选版本（`unsupported_version`）→ `agent_id` 必须是自己（`handshake_failed`）→ ECDH（`bad_key`）。收到 AUTH：解密（`handshake_failed`）→ 解析 `device_pub`（`bad_key`）→ 验签、验 finished（`handshake_failed`）→ 推流量密钥 → 查注册表（未知或公钥不一致：加密 CLOSE `device_not_recognized`）→ 发 ACCEPT 与 CONN_READY，更新设备 `last_seen`。

对未知设备也先验完签名与 finished 再拒绝：拒绝本身是加密且经过认证的，中继无法伪造「设备已被移除」来诱导用户。

## 7. 记录层

### 7.1 格式

**RECORD**（双向）：

| 偏移 | 长度 | 字段 |
|---|---|---|
| 0 | 1 | `version`（协商结果） |
| 1 | 1 | `0x20` |
| 2 | 8 | `seq`，u64 大端 |
| 10 | N+16 | `AES-GCM(traffic.<dir>.key, nonce(traffic.<dir>.iv, seq), plaintext(N), aad = 前 10 字节)` |

`plaintext` 是一个多路复用帧（第 8 节），`N ≤ 16384`。

### 7.2 接收规则

1. 长度检查：整条 ≤ 16448，`N ≤ 16384`，否则 `message_too_large`。
2. 首字节等于会话版本，类型为 `0x20`。
3. `seq` 必须**等于**本方向下一个期望值（从 0 开始），且小于上限；否则 `replay_or_reorder`。重放、丢失、乱序都落在这里。
4. 解密失败 → `decrypt_failed`。只有解密成功后期望值才加一。

任何一条违规都是致命错误：本端用自己的发送密钥发出 CLOSE(错误码)，丢弃会话，agent 同时通知中继关闭连接。传输是有序可靠的 WebSocket，正常情况下不会出现乱序，出现即说明被篡改。

### 7.3 每会话上限与换钥

- 每个方向最多 `2^24`（16,777,216）条记录。发送方在即将使用最后一个序号（`2^24 − 1`）时，**必须**改发 CLOSE(`rekey`) 并结束会话；接收方拒绝 `seq ≥ 2^24`。
- agent 在会话存在满 24 小时后发 CLOSE(`rekey`)。
- v1 不做会话内换钥；「换钥」就是设备自动重连、重新握手。设备收到 `rekey` 应当立即重连并重开事件流，用户无感。
- 取值理由：记录明文最大 16 KiB，`2^24` 条 ≈ 2^38 字节、2^34 个 AES 块，GCM 的认证加密安全余量约 2^-60，优于 TLS 1.3 为 AES-GCM 设定的余量（RFC 8446 §5.5）。实际一个会话远远到不了这个数，24 小时上限会先触发。

## 8. 应用层多路复用

### 8.1 帧格式

每条记录的明文是一个帧：`u8 type ‖ u32 stream_id ‖ body`。

| type | 名字 | 方向 | stream_id | body |
|---|---|---|---|---|
| `0x01` | ACCEPT | a→d，仅第一条 | 0 | `u16 max_streams ‖ u16 heartbeat_s ‖ u64 agent_time_ms ‖ u8 L ‖ agent_name(L)` |
| `0x02` | CLOSE | 双向 | 0 | `u16 code` |
| `0x03` | PING | 双向 | 0 | 8 字节任意值 |
| `0x04` | PONG | 双向 | 0 | 原样回送 PING 的 8 字节 |
| `0x05` | WINDOW | 双向 | 0 = 连接级，否则流级 | `u32 increment`（1 … 2^31−1） |
| `0x10` | REQUEST | d→a | ≥ 1 | `u8 method ‖ u32 body_length ‖ u16 P ‖ path(P) ‖ headers` |
| `0x11` | RESPONSE | a→d | ≥ 1 | `u16 status ‖ u8 flags ‖ headers` |
| `0x12` | DATA | 双向 | ≥ 1 | `u8 flags ‖ data`（data 到记录末尾，最多 16378 字节） |
| `0x13` | CANCEL | 双向 | ≥ 1 | `u16 code` |

- `flags`：bit0 = `END_STREAM`，其余位必须为 0。
- `method`：`GET=1`、`HEAD=2`、`POST=3`、`PUT=4`，其他值非法。
- `path`：ASCII `0x21–0x7E`，以 `/` 开头，不含 `#`，1–2048 字节，包含查询串。
- `headers`：`u8 count ‖ count × (u8 nlen ‖ name ‖ u16 vlen ‖ value)`。最多 8 个；名字小写 `[a-z0-9-]{1,32}`；值为可打印 ASCII（`0x20–0x7E`），≤ 512 字节；不得重名。
  - 请求头白名单：`accept`、`content-type`、`last-event-id`。
  - 响应头白名单：`cache-control`、`content-length`、`content-type`、`retry-after`。
  - 白名单在编解码层强制：编码端拒绝编码其他头，解码端遇到其他头即 `protocol_error`。Cookie、Authorization、Origin、User-Agent、各种令牌头因此不可能经由协议到达电脑端。
- `status`：100–599。ACCEPT 里 `max_streams` 1–256、`heartbeat_s` 5–300。
- 未知帧类型 → `protocol_error`（v1 严格；新增帧类型需升版本）。

### 8.2 流的生命周期

- 只有设备能开流。`stream_id` 从 1 开始，严格递增；agent 收到不大于已见最大值的 REQUEST → `protocol_error`。
- **请求**：REQUEST 声明 `body_length`（0 … 8 MiB）。`body_length = 0` 表示无请求体，请求方向随即结束；否则其后恰好 `body_length` 字节的 DATA，最后一帧带 END_STREAM，且只有最后一帧带。多了、少了或 END 位置不对 → `protocol_error`。声明长度让 agent 能提前拒绝超限上传，也能以流式方式带 `Content-Length` 转给本机服务。
- **响应**：RESPONSE（带 END_STREAM 表示无响应体）之后是若干 DATA，最后一帧带 END_STREAM。事件流（`content-type: text/event-stream`）可以长期不结束。
- 两个方向都结束后流即关闭。
- **取消**：任一方发 CANCEL(code) 后立刻忘记该流。对端此后到达的该流帧被静默丢弃（DATA 的字节仍计入连接窗口并立即归还）。对从未开过的流发帧 → `protocol_error`。
- 并发流上限：agent 在 ACCEPT 里宣布 `max_streams`（默认 32）。设备不得超过；超过的 REQUEST 被 agent 回 CANCEL(`refused_stream`)，不会到达应用。
- `body_length > 8 MiB` 的 REQUEST 被 agent 回 CANCEL(`message_too_large`)。
- 设备对非事件流的响应体累计超过 32 MiB 时发 CANCEL(`message_too_large`)。

### 8.3 流量控制（背压）

信用制，与 HTTP/2 相同的思路，只对 DATA 的数据字节计数：

- 每个流初始窗口 256 KiB，连接级初始窗口 1 MiB，双向对称，v1 固定不协商。
- 发送方只能在「流窗口」和「连接窗口」都有余量时发 DATA；超出的数据留在发送方的待发缓冲里。
- 接收方在应用**消费**数据后（agent：写给本机服务之后；浏览器：页面读走之后）累计归还额度：某流累计消费 ≥ 128 KiB 时发 WINDOW(stream, n)；连接累计消费 ≥ 512 KiB 时发 WINDOW(0, n)。
- 接收方收到超过窗口的数据 → `flow_control_error`（致命）。窗口累加超过 2^31−1 → `flow_control_error`。
- 内存上界：每会话入站缓冲 ≤ 1 MiB；出站待发缓冲 ≤ 16 MiB（再多则 `send_data` 报 `BufferFull`），I/O 层应当用 `pending_bytes()` 对数据源做背压（例如本机响应流待发超过 64 KiB 就暂停读取）。
- 发送调度：每轮每个有数据的流发一块，轮转，避免一个 8 MiB 上传饿死事件流。

### 8.4 心跳与超时

- 一方 20 秒没有发出任何记录时发 PING；对端回 PONG。agent 在 ACCEPT 里宣布心跳间隔。
- 60 秒没有收到任何记录 → 本端以 `timeout` 关闭。
- 浏览器的 WebSocket API 不能发 WS 层 ping，所以端到端心跳也承担「保持中继连接活跃」的作用。此外中继在链路安静 30 秒时会发信封层 PING，设备直接回信封层 PONG；这一层与端到端心跳互不影响，也不计入 60 秒的端到端空闲判断（9.4）。

### 8.5 承载看板的 HTTP 语义

| 看板用法 | 在协议里 |
|---|---|
| `fetch` GET/POST/PUT JSON | REQUEST(+DATA) → RESPONSE + DATA |
| 图片上传（≤ 8 MiB，`content-type: image/*`） | REQUEST(body_length) + 多个 DATA，受流窗口节流 |
| `<img src>` 看板图片 | 由浏览器端传输层（M3-4）改为 GET 请求，拿到字节后生成 `blob:` URL |
| `EventSource('/api/events')` | GET + `accept: text/event-stream`；响应体逐块到达、不缓冲；本机服务 300 秒后结束流，连接器发 END_STREAM，浏览器端重开新流（同一会话内） |
| `AbortController` | CANCEL(`cancelled`) |
| 超时 | 由浏览器端决定后发 CANCEL |

## 9. 外层信封与中继职责

### 9.1 总体

中继提供两种 WSS 端点，所有消息都是二进制 WebSocket 帧，每帧一个信封：

```
u8 env_version (=1) ‖ u8 type ‖ body
```

- `wss://<relay-host>/v1/agent`：agent link，一台电脑一条。
- `wss://<relay-host>/v1/client`：client link，浏览器每个连接一条。URL 里**不放** `agent_id`，它在第一条消息里，避免出现在前置代理的访问日志中。

中继只解析信封；`DATA` / `CLIENT_DATA` 的 payload 对它是不透明字节，中继**不得**解析、记录或依据其内容做决定。

### 9.2 信封类型（逐字节）

| type | 名字 | 链路与方向 | body |
|---|---|---|---|
| `0x01` | CHALLENGE | agent link，r→a | `nonce(32)` |
| `0x02` | AGENT_AUTH | a→r | `agent_pub(65) ‖ signature(64)` |
| `0x03` | AGENT_READY | r→a | `agent_id(32) ‖ u16 max_clients ‖ u16 max_devices ‖ u32 max_envelope ‖ u32 daily_quota_mib` |
| `0x10` | CONN_OPEN | r→a | `u32 conn_id` |
| `0x11` | CONN_READY | a→r | `u32 conn_id` |
| `0x12` | CONN_CLOSE | a→r | `u32 conn_id ‖ u16 code` |
| `0x13` | CONN_CLOSED | r→a | `u32 conn_id ‖ u16 code` |
| `0x20` | DATA | agent link，双向 | `u32 conn_id ‖ payload` |
| `0x30` | PING | 两种链路，双向 | 8 字节 |
| `0x31` | PONG | 两种链路，双向 | 回送 8 字节 |
| `0x3F` | ERROR | r→a 或 r→c，随后关闭 | `u16 code` |
| `0x40` | CLIENT_OPEN | client link，c→r，第一条 | `agent_id(32)` |
| `0x41` | CLIENT_OPENED | r→c | 空 |
| `0x42` | CLIENT_DATA | client link，双向 | `payload` |

`AGENT_READY` 里的 0 表示「中继不限制该项」。

CONN_CLOSE 与 CONN_CLOSED 不成对：agent 发 CONN_CLOSE 后中继不回 CONN_CLOSED；CONN_CLOSED 只表示「客户端一侧结束了，或中继关闭了它」（9.4）。ERROR 与关闭码里的 `code` 都取自第 12 节的注册表。

### 9.3 agent link

```mermaid
sequenceDiagram
    participant A as 电脑(agent)
    participant R as 中继
    A->>R: WSS /v1/agent（TLS 校验中继证书）
    R->>A: CHALLENGE(nonce)
    A->>R: AGENT_AUTH(agent_pub, Sign(agent_priv, "tatai-relay-v1 relay-auth" ‖ 0x00 ‖ u8 len ‖ relay_host ‖ nonce ‖ agent_id))
    Note over R: agent_id = H(agent_pub)；验签；无需注册库
    R->>A: AGENT_READY(agent_id, 限额)
```

- 签名消息：`RELAY_AUTH_LABEL ‖ 0x00 ‖ u8 len(host) ‖ host ‖ nonce(32) ‖ agent_id(32)`。`host` 是 agent 拨号时使用的中继主机名（小写，可带 `:port`），即 TLS 校验过的那个名字。中继只接受与自己主机名一致的签名（防 T9）。
- agent 收到的 `AGENT_READY.agent_id` 必须等于自己的 `agent_id`。

### 9.4 中继职责

本节的「关闭」都指：中继先发 ERROR(code)（另有说明的除外），再以 WebSocket 关闭码 `4000 + code` 关闭（第 12 节）。超限分两类，处理方式不同：

- **连接数类与额度类**（每 IP 新建连接、每 IP 未就绪、每 agent 未就绪、每 agent 并发客户端、每 IP 的 agent 认证尝试、顶替频率与冷却、每日流量）：回错误码并关闭（或拒绝）对应的连接。
- **速率类**（每个 agent 的带宽、每条 client link 的消息速率）：**背压**，中继暂停读取超限的链路，不关闭连接、不丢消息（「对客户端」第 6 条）。

**对 agent：**

1. 连接建立后立即发 CHALLENGE（每次新随机数）；10 秒内没收到 AGENT_AUTH 即关闭（`timeout`）。同一来源 IP 每分钟最多 10 次 agent 连接（认证尝试），超出的连接在发 CHALLENGE 之前就被拒绝（`rate_limited`）。
2. 验证：`agent_pub` 是合法点、`agent_id = H(agent_pub)`、签名有效；通过后这条连接就代表该 `agent_id`，中继回 AGENT_READY。错误码：
   - 第一条消息不是 AGENT_AUTH → `unexpected_message`；
   - AGENT_AUTH 长度不对（例如带了 33 字节的压缩点，信封总长不等于 2 + 65 + 64）属于信封解析失败 → `protocol_error`；
   - 能解析，但公钥不是合法的未压缩点、签名无效、或签名绑定的不是本中继的主机名 → `agent_auth_failed`。
3. **同一 `agent_id` 重复连接：后连者胜。** 新连接认证通过后，旧连接收到 ERROR(`replaced`) 并关闭；旧连接上的每个客户端连接也收到 ERROR(`replaced`) 并关闭（不是 `agent_offline`：电脑此刻在线，设备应立即重连，见第 12 节的文案）。这些客户端连接随旧链路一起消失，中继不在新链路上为它们补发 CONN_CLOSED；新链路上的 `conn_id` 重新从 1 开始编号（`conn_id` 只在一条 agent link 内唯一，3.2）。理由：网络切换时旧连接往往还没被判定死亡，先连者胜会把合法 agent 锁在外面；攻击者没有私钥无法利用这一点。
   - **顶替频率与冷却**：同一 `agent_id` 在任意 60 秒内已被顶替 6 次后，下一次新连接得到 ERROR(`rate_limited`)，并且该 `agent_id` 进入 60 秒冷却。冷却期内该 `agent_id` 的**新连接**一律回 `rate_limited`，**当前在线的连接保留不动**（它仍然可用）。两台机器误用同一身份时会出现这种情况，agent 应提示用户。
4. **CONN_CLOSE**（agent 结束一个客户端连接，例如撤销）：中继先把此前已从 agent 收到、尚未投递给该客户端的 DATA 按原顺序发完，再以 `4000 + code` 关闭该客户端的 WebSocket。这一步不发 ERROR 信封（关闭原因在关闭码里），**中继不回 CONN_CLOSED**（agent 发出 CONN_CLOSE 时已经忘记了这个连接）。之后到达的同一 `conn_id` 的 DATA 丢弃；未知 `conn_id` 的 CONN_CLOSE 忽略。冲刷有时间上限（实现可配置，例如 2 秒），客户端一直不读就直接关闭。理由：撤销时 agent 在 CONN_CLOSE 之前发出的加密 CLOSE(`revoked`) 记录必须能送达，设备才能得到经过认证的撤销原因（第 10 节）。即使中继不执行关闭，agent 也已丢弃会话，后续数据不会被处理。
5. **CONN_READY 幂等**：同一连接的重复 CONN_READY 与未知 `conn_id` 的 CONN_READY 都静默忽略。
6. agent 发来的单条 DATA payload 超过 16448 字节：只关闭对应的客户端连接（`message_too_large`），并向 agent 发 CONN_CLOSED(`message_too_large`)，不关闭 agent link。未知或已关闭 `conn_id` 的 DATA 静默丢弃（与客户端断开赛跑时会出现；agent 也无法借此寻址别的 agent 的客户端）。

**对客户端（v1 不对设备做密码学认证）：**

1. 第一条消息必须是 CLIENT_OPEN，5 秒内未收到即关闭（`timeout`）；第一条是别的信封 → `unexpected_message`。目标 agent 不在线 → ERROR(`agent_offline`)。同一来源 IP 每分钟最多新建 30 条 client link，超出的在连接建立时即被拒绝（`rate_limited`）。「每 IP 新建连接」只对 client link 计数；agent link 只受「对 agent」第 1 条的认证尝试次数约束。
2. 转发前分配 `conn_id`（同一 agent link 内单调递增、不复用；编号用尽时回 `too_many_clients`），先向 agent 发 CONN_OPEN，再回 CLIENT_OPENED。
3. **未完成握手的连接**：从 CLIENT_OPEN 起 30 秒内没收到 agent 的 CONN_READY 即关闭（客户端收到 ERROR(`timeout`)，agent 收到 CONN_CLOSED(`timeout`)）。同时处于未就绪状态的连接：每个 agent ≤ 4，超出回 `too_many_clients`；每个来源 IP ≤ 8，超出回 `rate_limited`。CONN_READY 的含义是「对端已通过 agent 的认证」，agent 在两种情况下发送：会话握手成功；或配对的 PAIR_AUTH 验证通过、进入等待确认（5.8）。每条连接 agent 只发一次，但中继必须按幂等处理（「对 agent」第 5 条）。就绪之后中继**不对「多久之内必须有数据」做任何假设**，只按第 9 条的空闲规则管理这条连接：配对等待确认默认 120 秒、最长 3600 秒，期间这条连接上可能只有设备的信封层 PING 与中继回的 PONG，它不会被 30 秒的未就绪超时切断。
4. 每个 agent 的并发客户端连接上限（默认 8，可配置；未就绪的也算在内）；超出回 ERROR(`too_many_clients`)。
5. 消息大小：任一信封 ≤ 16512 字节；client link 上 CLIENT_DATA 的 payload ≤ 16448 字节；超出即关闭（`message_too_large`），并向 agent 发 CONN_CLOSED。
6. **速率（背压，不关闭）**：每个 agent 的带宽（两个方向合计的令牌桶）与每条 client link 的消息速率（令牌桶）超限时，中继在处理完当前消息后**暂停读取发来这条消息的链路**，直到令牌桶重新允许，靠 TCP 背压让发送方慢下来；不回错误、不关闭连接，也不丢弃或重排消息。理由：一次 8 MiB 图片上传是数百条记录（每条明文最多 16 KiB），快速网络上一秒内就会超过 200 条，按「超限即关闭」会打断正常上传；端到端流控（8.3）本来就让发送方等对方归还额度，暂停读取与它效果一致。中继对每条链路的发送队列设上限：发往客户端的队列溢出说明对方不读数据，中继以 `flow_control_error` 关闭该客户端（并向 agent 发 CONN_CLOSED），不影响同一 agent 的其他连接；发往 agent 的队列偏高时，中继可以暂停读取该 agent 的所有客户端，回落后继续，超过硬上限（agent 长期不读）时以 `flow_control_error` 关闭 agent link。
7. **每日额度**（口径见 15.3）：转发某条消息会超出该 agent 当天的额度时，这条消息不转发；该 agent 的所有客户端连接收到 ERROR(`quota_exceeded`) 并关闭，agent 对每一条收到 CONN_CLOSED(`quota_exceeded`)；当天之后的 CLIENT_OPEN 一律回 ERROR(`quota_exceeded`)。**agent link 保持连接**，不因额度断开，避免它反复重连。
8. 客户端断开时向 agent 发 CONN_CLOSED，码取自客户端的关闭码：1000 → `ok`，4000–4999 → 减去 4000，其他（含异常断开）→ `shutdown`。agent link 断开时关闭其所有客户端连接（ERROR(`agent_offline`)；被顶替时为 `replaced`，中继停机时为 `shutdown`）。
9. **空闲**：中继对每条链路分别计时，从某一端（agent 或设备）90 秒没有收到任何消息（含 PING、PONG），即以 `timeout` 关闭那一端的链路；关闭的是 client link 时向 agent 发 CONN_CLOSED(`timeout`)，关闭的是 agent link 时其客户端收到 `agent_offline`。
10. **PING / PONG**：中继在两种链路上收到信封层 PING 都必须回 PONG（payload 原样）；agent 与设备收到中继发来的信封层 PING 也必须回 PONG。信封层 PING / PONG 不转发给另一侧。唯一的例外是每条链路的第一条消息：它必须是 AGENT_AUTH / CLIENT_OPEN（「对 agent」第 2 条、本节第 1 条），所以端点在认证或打开之前不发 PING（核心实现在 AGENT_READY 之前、CLIENT_OPEN 之前都不会发）。

**所有链路的其他规则：**

- 畸形信封（解析失败）：回解析给出的错误码（`protocol_error`、`unsupported_version` 或 `message_too_large`）并关闭；文本帧 → `protocol_error`；能解析但在这条链路或这个阶段不该出现的信封 → `unexpected_message`。
- 中继停机：向所有链路发 ERROR(`shutdown`) 后关闭。

**保活（谁发、多久一次）：**

| 链路与阶段 | 由谁发 PING | 何时发 | 谁回 PONG |
|---|---|---|---|
| client link，会话建立后 | 设备与 agent（端到端记录，8.4） | 任一方 20 秒没发出记录 | 对端（加密的 PONG 记录） |
| client link，会话建立前（配对、**等待确认**、配对完成到握手之间、握手） | 设备（信封层） | 设备 20 秒没发过任何消息 | 中继 |
| agent link（认证完成后） | agent（信封层） | agent 30 秒没发过任何消息 | 中继 |
| 两种链路的任何阶段（agent link 认证后、client link 回过 CLIENT_OPENED 后） | 中继（信封层） | 中继在这条链路上 30 秒没收到任何消息；之后每 30 秒至多一次 | agent 或设备 |

- 端点自己的保活保证每 ≤ 20 秒（client link）或 ≤ 30 秒（agent link）就有一条消息到达中继，远小于 90 秒，留出两次丢失的余量。等待确认期间 agent 不需要在这条 client link 上发任何东西。
- 中继的主动 PING 是兜底：没有客户端的 agent link 上没有端到端心跳；后台标签页的计时器可能被浏览器节流到很久才触发一次，而收到消息时回 PONG 不依赖计时器。所以只要对端还活着，中继在安静 30 秒时发出的 PING 换回的 PONG 就会让链路在 90 秒内有消息。
- 等待确认期间设备断网，中继在 90 秒内判定空闲并发 CONN_CLOSED，agent 撤下确认请求。

**agent 侧对应的自我保护**：除「等待确认」外的每个阶段（新连接、配对、配对完成、握手）20 秒超时；等待确认按 5.8 节的确认时限；单条 payload 超过 16448 字节只结束该连接（不拖垮整条 agent link）；未知 `conn_id` 的 DATA 与 CONN_CLOSED 静默丢弃（与自己刚发出的 CONN_CLOSE 赛跑时会出现）。会话中设备发来加密 CLOSE 时，agent 丢弃会话但**不发** CONN_CLOSE（设备随即关闭自己的链路，中继随后发来的 CONN_CLOSED 因 `conn_id` 已未知而被忽略）；其他由 agent 结束的连接都发 CONN_CLOSE。

### 9.5 ALERT

**ALERT**（端到端、明文、不认证）：`version ‖ 0x7F ‖ u16 code`。在对端通过认证之前由 agent 发出（如 `pairing_invalid`、`unsupported_version`、`handshake_failed`、`timeout`），设备也可以发给 agent 以便电脑端记录原因（例如设备发现转录不一致，可能有中间人；或用户在手机上取消了等待）。接收方只把它当作失败提示。对端通过认证之后一律用加密消息说明原因：配对中是 PAIR_DONE(status)，会话中是 CLOSE。

## 10. 撤销

```mermaid
sequenceDiagram
    participant U as 用户
    participant A as 电脑(agent)
    participant R as 中继
    participant D as 被撤销的浏览器
    U->>A: 设置页 → 移除设备
    A->>A: 删除注册表记录
    A->>D: RECORD CLOSE(revoked)（每个现存会话）
    A->>R: CONN_CLOSE(conn_id, revoked)
    R->>D: 先投递此前已收到的 DATA（含 CLOSE(revoked) 记录）
    R--xD: 关闭 WebSocket (4034)，不回 CONN_CLOSED
    D->>A: 重连 HELLO … AUTH
    A->>D: RECORD#0 CLOSE(device_not_recognized)
    Note over D: 提示「该设备已被电脑移除，请重新扫码配对」
```

- 撤销 = 从注册表删除记录。之后以该 `device_id` 的握手全部得到经过认证的 `device_not_recognized`。
- 现有会话：agent 立即发加密 CLOSE(`revoked`)、丢弃会话状态并发 CONN_CLOSE；中继按 9.4「对 agent」第 4 条先把这条 CLOSE 记录投递给设备再关闭连接，设备因此得到经过认证的撤销原因。即使中继不配合，后续记录也不会再被处理。
- 撤销是否有效完全由 agent 判断，不依赖中继，也不需要通知中继「这台设备被撤销了」（中继本来就不知道设备身份）。
- 设备侧：收到 `revoked` / `device_not_recognized` 后应当删除本地配对记录（不可导出私钥句柄随之失效）并引导重新扫码。

## 11. 远程主体与本机转发规则

本节只规定规则，转发实现属于 M3-3。规则同样适用于「连接器与本机服务在同一进程、直接调用处理函数」的实现方式。

### 11.1 主体与身份标注

- 每个请求都来自一个已认证会话，因而来自唯一的 `device_id`。连接器**必须**以此为远程主体，不得接受请求内容里任何自称身份的字段。
- 向本机服务转发 HTTP 时，连接器设置以下请求头（这些头不在协议请求头白名单里，设备无从伪造）：
  - `X-Tatai-Principal: remote-device`
  - `X-Tatai-Device-Id: <device_id 的 base64url>`
  - `X-Tatai-Connector-Token: <连接器内部令牌>`：本机服务启动时生成、存在数据目录里 0600 权限的文件中（与现有 `X-Board-Token` 机制同类，D8）。
- 本机服务只在令牌常数时间比较通过时承认前两个头；令牌不符或缺失而带了前两个头，一律拒绝（403）。远程主体受「远程上限」约束（产品方案 4.4）。
- 设备显示名可变，不随请求转发；需要时本机服务按 `device_id` 查注册表。
- 在 D8 落地之前的过渡期：连接器**不得**发送 `User-Agent`（现有 `from_local_browser()` 靠它判断本机，缺失即视为远程，是安全的方向）；写操作带 `Origin: http://127.0.0.1:<端口>` 以通过现有的来源检查；`Host` 设为本机地址。

### 11.2 转发的请求头与响应头

- 请求：只转发协议白名单里的 `accept`、`content-type`、`last-event-id`，加上 11.1 的头和 `Content-Length`（来自 `body_length`）。
- 响应：只回传 `content-type`、`content-length`、`cache-control`、`retry-after`。`Set-Cookie`、`Location` 等一律丢弃。

### 11.3 路径与方法白名单

`<uuid>` 指 `[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}`；`<attempt_id>` 指 `[0-9a-f]{16}`；`<ticket_id>` 指 `apr_[0-9a-f]{32}`。路径按原样做完整正则匹配，不做解码与规范化；路径部分（`?` 之前）只允许 `[A-Za-z0-9._~/-]`，出现 `//`、`/./`、`/../`、`%`、`\` 一律拒绝。查询串只允许下表列出的参数，其他路由带查询串即 400。不在表中的一律 403，不转发。

| 方法 | 路径 | 查询参数 | 请求体 | 说明 |
|---|---|---|---|---|
| GET | `/api/summary` | — | — | 轻量状态摘要（含计数、宿主与远程状态） |
| GET | `/api/sessions` | — | — | 会话列表 |
| GET | `/api/events` | — | — | 事件流，不缓冲，逐块转发 |
| GET | `/api/models` | — | — | |
| GET | `/api/projects` | `host=claude\|antigravity` | — | |
| GET | `/api/folders` | `path=<编码后的绝对路径>` | — | 列出个人目录下的文件夹名；受开关 `remote.allow_folder_browse` 约束，**默认允许**（11.5） |
| GET | `/api/usage-limits` | — | — | |
| GET | `/api/aiden-usage-limits` | `refresh=1` | — | 可选强制刷新 Aiden 本地网关 gemini-4-neon 24h 额度 |
| GET | `/api/quota-usage` | `host=codex/claude/antigravity`, `window=5h/24h/7d`, `model`（可打印字符，至多 150 字符）, `refresh=0/1` | — | 本机可统计用量与会话排名 |
| GET | `/api/claude-usage-limits` | `refresh=1` | — | 可选强制刷新 Claude 额度 |
| GET | `/api/antigravity-usage-limits` | `refresh=1` | — | |
| GET | `/api/antigravity-transport` | — | — | |
| GET | `/api/antigravity-launch/<uuid>` | — | — | 新建 Antigravity 会话时轮询 |
| GET | `/api/host-icons/(codex\|claude\|antigravity).png` | — | — | |
| GET | `/api/permissions` | — | — | 只读权限档位与远程上限 |
| GET | `/api/approvals` | `session_id=<uuid>`、`state=<状态列表>` | — | 审批票据列表（`state` 为 `pending\|approved\|denied\|expired\|cancelled\|superseded`，支持 `,` 或 `%2C`/`%2c` 分隔多状态） |
| GET | `/api/approvals/<ticket_id>` | — | — | 单张审批票据详情 |
| GET | `/api/remote/pairing/requests` | — | — | 已配对设备查看待确认的新设备配对请求（11.6） |
| GET | `/api/sessions/<uuid>/messages` | `since=<非负整数>` | — | |
| GET | `/api/sessions/<uuid>/images/<n>/<n>` | — | — | `n` 为十进制整数 |
| GET | `/api/sessions/<uuid>/uploads/[A-Za-z0-9_-]{24}.(jpg\|png\|webp\|gif)` | — | — | |
| GET | `/api/sessions/<uuid>/file` | `path=<编码后的文件引用>`、`base=<编码后的绝对路径>` | — | 会话内文件只读预览（严禁 NUL 字节，本机 `file_preview.py` 强制目录白名单与敏感路径黑名单） |
| GET | `/api/sessions/<uuid>/file-raw` | `path=<编码后的文件引用>`、`base=<编码后的绝对路径>`、`download=1\|true\|yes` | — | 会话内文件原始字节与下载（同上安全边界） |
| GET | `/api/sessions/<uuid>/followup`、`/questions`、`/confirmation` | — | — | |
| POST | `/api/threads` | — | JSON ≤ 256 KiB | 新建会话 |
| POST | `/api/antigravity-transport` | — | JSON ≤ 1 KiB | 修改全局设置；受开关 `remote.allow_global_settings` 约束，**默认不允许**（11.5） |
| POST | `/api/approvals/<ticket_id>/decide` | — | JSON ≤ 8 KiB | 审批票据决定（受「远程上限」策略约束） |
| POST | `/api/remote/pairing/requests/<attempt_id>/confirm`、`/reject` | — | JSON ≤ 1 KiB | 已配对设备确认或拒绝单条待确认配对请求（11.6、16.9） |
| POST | `/api/sessions/<uuid>/followup` | — | JSON ≤ 256 KiB | |
| POST | `/api/sessions/<uuid>/questions` | — | JSON ≤ 32 KiB | |
| POST | `/api/sessions/<uuid>/approval` | — | JSON ≤ 1 KiB | 本机服务自己限 256 B |
| POST | `/api/sessions/<uuid>/interrupt`、`/confirmation/resolve`、`/read`、`/archive`、`/pin`、`/title` | — | JSON ≤ 1 KiB | 会话停止、需求确认、已读、归档、置顶/取消置顶、自定义会话标题 |
| POST | `/api/sessions/<uuid>/uploads`、`/api/drafts/<uuid>/uploads` | — | `image/jpeg\|png\|webp\|gif\|heic\|heif` ≤ 8 MiB | |
| PUT | `/api/permissions` | — | JSON ≤ 16 KiB | 修改全局权限档位与远程上限；受开关 `remote.allow_global_settings` 约束，**默认不允许**（11.5），本机服务端另有 `allow_remote_settings` 门控且始终禁止远程改写该开关 |
| PUT | `/api/sessions/<uuid>/confirmation` | — | JSON ≤ 1 KiB | |
| PUT | `/api/sessions/<uuid>/permission` | — | JSON ≤ 1 KiB | 会话级临时权限档位覆盖 |

JSON 请求的 `content-type` 必须是 `application/json`（可带参数），图片上传必须是表中的图片类型，否则 415；超限 413（连接器在收到 REQUEST 时即可按 `body_length` 判断，不必收完）。

**明确不转发**：`/`、`/tasks/*`、`/assets/*`（网页外壳由中继域名下发）、`/health`、`/auth/bootstrap`、`/api/hosts`（暴露本机 CLI/App 安装路径且默认触发子进程探测；远程页改由 `/api/summary`、`/api/sessions` 与 `/api/permissions` 读取只读能力）、`/api/hook`、`/internal/*`、`/api/claude-launch/*`、`/api/feishu/*`（飞书机器人凭据与配置仅本机管理）、除 11.6 配对确认 3 条路由外的全部 `/api/remote/*`（`GET /api/remote/status`、`GET /api/remote/devices`、设置、创建/作废二维码、设备改名/撤销、重置身份、立即重连均仅允许本机主体，远程轻量连接摘要走 `GET /api/summary`）、所有 HEAD 请求，以及上表以外的任何方法与路径。

### 11.4 与现有网关和服务端的核对结果

以 `scripts/remote_gateway.py` 为起点，对照 `scripts/server.py` 的 `do_GET` / `do_POST` / `do_PUT` 与 `assets/dashboard.html` 的实际调用：

- **没有遗漏**：看板前端用到的每个接口都在 11.3 表中（由 `tests/test_relay_connector.py` 与 `tests/test_remote_e2e.py` 的静态对账测试持续核验）。
- **网关过宽之处**（新规则已收紧）：
  1. 网关放行所有 GET/HEAD（只挡了 `/api/hook`）。其中 `/health` 暴露进程号、运行时路径和各宿主状态；`/api/claude-launch/<uuid>` 返回 Claude 启动终端的屏幕内容，前端并不调用。两者都不应远程可达。`/`、`/tasks/*`、`/assets/vendor/*` 在隧道模式下需要，在中继模式下由中继域名提供，也不再转发。
  2. 网关的 `TASK_WRITE` 对 POST 和 PUT 一视同仁（例如允许 `PUT …/followup`、`POST …/confirmation`），服务端会 404，但白名单应当精确到方法。
  3. 网关对所有 JSON 写接口统一 256 KiB；服务端各接口实际上限更小，新规则按接口取值。
  4. 网关转发任意查询串；新规则只允许列出的参数。
- 现有逻辑里依赖「本机/远程」区分的地方：`resume_command`（终端恢复命令）、`/api/folders` 与确认设置里的 `local` 字段。它们目前靠 `User-Agent` 判断（`from_local_browser()`），D8 之后应改为按主体判断。

### 11.5 远程能力开关（已决，已由 M3-3 落地）

连接器按两个设置决定是否转发下面这两类请求，开关关闭时直接回 403，不转给本机服务：

| 开关 | 默认 | 管辖的接口 | 理由 |
|---|---|---|---|
| `remote.allow_folder_browse` | 开 | `GET /api/folders` | 在手机上新建会话、选择文件夹必需；只列个人目录下的文件夹名，不读文件 |
| `remote.allow_global_settings` | 关 | `POST /api/antigravity-transport`、`PUT /api/permissions`，以及今后新增的、会修改全局设置的接口 | 远程设备默认只能操作会话，不能改变整台电脑的行为；需要时由主人在本机打开 |

今后新增的远程接口，凡是修改全局设置的，都**必须**归入 `remote.allow_global_settings`，不得默认放行。两个开关都只能由本机主体修改，远程设备不能改它们。

### 11.6 配对确认接口

配对确认与拒绝（5.8 节）在本机服务上已由 M3-3 落地，对应 3 条路由：`GET /api/remote/pairing/requests`、`POST /api/remote/pairing/requests/<attempt_id>/confirm`、`POST /api/remote/pairing/requests/<attempt_id>/reject`。规则：

- 可以由本机主体（本机浏览器或本机受信任工具）调用，也可以由一台已配对的远程设备调用（例如人不在电脑旁、用已配对的手机批准平板）。远程调用走 11.3 的白名单，且服务端在 `remote_path_allowed` 与处理器两层仅放行这 3 条路径；创建配对二维码、修改远程设置、管理/撤销其他设备与重置本机身份仍严格限于本机主体。
- 接口必须返回并展示每个等待中请求的设备名与 6 位校验码，让确认者比对；只确认 `attempt_id` 指定的那一个，不提供批量「全部确认」接口（16.9）。
- 远程设备不得确认它自己发起的配对（它此时还不是已配对设备，本来也无法建立会话）。

### 11.7 其他转发规则

- 普通请求：等待本机服务响应头最多 30 秒，超时回 504；响应体按 8.3 节背压读取，不整体缓冲。
- 事件流：不缓冲、逐块转发；本机流 60 秒无数据视为断开。
- 远程请求的日志不得记录路径与查询串（沿用网关「不写请求行」的做法），最多记录方法、状态码、字节数和 `device_id`。

## 12. 错误码

一个注册表同时用于 ALERT、CLOSE、CANCEL、PAIR_DONE.status、信封 ERROR / CONN_CLOSE / CONN_CLOSED，WebSocket 关闭码取 `4000 + code`。

- **取值范围**：WebSocket 的私有关闭码止于 4999，所以注册表里的码**不得**超过 999。字段本身是 u16，对端可能发来更大的值（例如 agent 的 CONN_CLOSE 里）：需要把这样的码变成关闭码时，一律映射为 `protocol_error`（关闭码 4010）。

| 码 | 名字 | 典型场景 | 谁发 |
|---|---|---|---|
| 0 | `ok` | 正常结束、PAIR_DONE 成功 | 任意 |
| 1 | `shutdown` | 正常关闭 | 任意 |
| 2 | `rekey` | 记录数或会话时长到上限，请重连 | 任意 |
| 3 | `replaced` | 同一 agent 的新连接顶替了旧连接；旧 agent link 与其上的每个客户端连接都收到它 | 中继 |
| 10 | `protocol_error` | 格式错误、违反状态机（含长度不对的 AGENT_AUTH、文本帧）；超出 0–999 的码换算关闭码时也用它 | 任意 |
| 11 | `unsupported_version` | 无共同版本、降级检查失败、未知信封版本 | 任意 |
| 12 | `unexpected_message` | 阶段不对的消息 | 任意 |
| 13 | `message_too_large` | 超出大小上限 | 任意 |
| 14 | `decrypt_failed` | 记录认证标签不对（被篡改） | 任意 |
| 15 | `replay_or_reorder` | 记录序号不是期望值 | 任意 |
| 16 | `handshake_failed` | 握手解密、验签、finished 失败，转录不一致 | 任意 |
| 17 | `bad_key` | 公钥编码不对或不在曲线上 | 任意 |
| 18 | `flow_control_error` | 超出窗口、窗口溢出 | 任意 |
| 19 | `timeout` | 阶段超时、心跳超时 | 任意 |
| 30 | `pairing_invalid` | 配对记录不存在、过期或已用 | agent |
| 31 | `pairing_failed` | 配对认证失败 | 任意 |
| 32 | `device_limit` | 已配对设备数达上限 | agent |
| 33 | `device_not_recognized` | 未登记或已撤销的设备（经过认证） | agent |
| 34 | `revoked` | 会话因撤销而关闭 | agent |
| 35 | `pairing_rejected` | 用户在电脑上拒绝了这次配对（PAIR_DONE） | agent |
| 36 | `pairing_unconfirmed` | 确认时限内无人确认（PAIR_DONE） | agent |
| 37 | `pairing_superseded` | 同一二维码上的另一个请求已被确认（PAIR_DONE；未认证的尝试为 ALERT） | agent |
| 40 | `agent_offline` | 目标电脑不在线 | 中继 |
| 41 | `agent_auth_failed` | 挑战签名无效 | 中继 / agent |
| 42 | `rate_limited` | 连接数类限流：每 IP 新建 client link、每 IP 未就绪连接、每 IP 的 agent 认证尝试、同一 `agent_id` 的顶替频率与冷却（速率类超限是背压，不回错误码，9.4） | 中继 |
| 43 | `too_many_clients` | 每个 agent 的并发客户端上限、每个 agent 的未就绪连接上限、`conn_id` 用尽 | 中继 |
| 44 | `quota_exceeded` | 当天流量额度用尽（关闭该 agent 的客户端并拒绝新的；agent link 保留） | 中继 |
| 50 | `cancelled` | 用户取消请求 | 任意（CANCEL） |
| 51 | `refused_stream` | 超出并发流上限 | agent（CANCEL） |
| 53 | `internal_error` | 实现内部错误 | 任意 |

前端文案建议：`pairing_invalid` →「二维码已失效，请在电脑上刷新」；`pairing_rejected` →「电脑端拒绝了这次配对」；`pairing_unconfirmed` →「未在电脑上确认，请重新扫码」；`pairing_superseded` →「这个二维码已被另一台设备使用，请在电脑上刷新」；`device_not_recognized` / `revoked` →「该设备已被电脑移除，请重新扫码配对」；`agent_offline` →「电脑不在线」；`replaced` → 不提示，立即重连（电脑刚换了一条连接，此刻在线）；`quota_exceeded` →「今日中继流量额度已用完」；`rate_limited` / `too_many_clients` →「连接太多，请稍后再试」；`decrypt_failed` / `replay_or_reorder` / `handshake_failed` →「连接异常，已断开（可能被篡改）」并自动重试。

## 13. 版本协商与防降级

- 两层版本：信封版本 `env_version`（中继解析的那一层，v1 = 1）与端到端协议版本（决定套件和内层格式，v1 = 1）。两者独立演进。
- 版本列表编码：`u8 n ‖ n 个 u8`，1 ≤ n ≤ 8，取值 1–255，**严格降序**（唯一编码）；否则 `protocol_error`。
- HELLO / PAIR_HELLO 的首字节固定为 `0x01`（hello 帧格式代号，与所选版本无关），保证任何版本的 agent 都能解析第一条消息。之后的每条消息首字节都是所选版本。
- agent 选择 `max(设备列表 ∩ agent 列表)`，在回复里同时给出所选版本（首字节）和自己的完整列表；没有交集 → ALERT `unsupported_version`。
- 设备检查：所选版本在双方列表里，且等于双方列表交集的最大值；否则 `unsupported_version`（防止 agent 端被骗或出错而选低）。
- 防降级的根据：双方的版本列表、所选版本都在转录里，被 agent 签名、被双方 finished 覆盖。中继删掉设备声明的高版本，agent 会在被修改的转录上签名，设备用原始转录验签必然失败（实测为解密失败，报 `handshake_failed`）。
- 将来换套件：定义 v2（新的标签前缀 `tatai-relay-v2`、新的算法），双方并行支持一段时间；`agent_id` 与 `device_id` 是套件相关的（由 P-256 公钥派生），换签名算法时需要重新配对或做一次带旧密钥签名的身份迁移，留待 v2 设计。

## 14. 各类上限的取值及理由

| 项目 | 取值 | 理由 |
|---|---|---|
| 配对密钥 | 128 位 | 决策 D6；中继离线穷举不可行 |
| 配对有效期 | 600 秒 | 决策 D6；够用户走完扫码、改名 |
| 配对失败作废 | 3 次（验证失败或被用户拒绝） | 正常用户不会失败；也限制中继或拿到二维码的人反复试探、反复弹出确认请求 |
| 每个配对记录并发尝试 | 4（含等待确认） | 允许网络抖动重试和同时扫码；限制资源消耗和电脑上同时出现的确认请求数 |
| 等待确认时限 | 默认 120 秒，可配置 1–3600 秒 | 够用户走到电脑前比对校验码；超过则按未确认处理（`pairing_unconfirmed`） |
| 校验码 | 6 位十进制 | 人眼比对一次的负担与猜中概率（10^-6）的折中；配合 4 个并发尝试和 3 次拒绝上限 |
| 每阶段超时（agent） | 20 秒（等待确认除外） | 一次握手两个往返，国内网络远小于此 |
| 未就绪连接超时（中继） | 30 秒 | 覆盖从打开连接到 PAIR_AUTH 验证通过（或握手完成）；页面应在用户点「配对」后才打开连接 |
| 信封层保活 | 设备 20 秒（会话前），agent 30 秒 | 远小于中继 90 秒空闲超时（9.4） |
| 中继主动 PING | 链路安静 30 秒，之后每 30 秒至多一次 | 兜底没有端到端心跳的 agent link 和计时器被节流的后台页面（9.4） |
| 中继空闲超时 | 90 秒（从某一端最后一条消息算起） | 端点保活 20 / 30 秒、中继 PING 30 秒，丢失两次仍不会误判 |
| 配对等待确认期间的 client link | 可能只有信封层 PING/PONG，默认 120 秒、最长 3600 秒 | 中继只按空闲超时管理就绪连接（9.4） |
| 显示名 | 1–96 字节 UTF-8 | 32 个汉字；限制注册表与日志中的数据量 |
| 信封上限 | 16512 字节 | 记录上限 + 64 字节余量 |
| 端到端消息上限 | 16448 字节 | 记录头 10 + 明文 16384 + 标签 16，加余量 |
| 记录明文上限 | 16384 字节 | 与 TLS 记录一致；块小利于多路交织，事件流不被大上传拖慢 |
| 单帧数据 | 16378 字节 | 16384 − 6 字节 DATA 帧头 |
| 每方向记录数 | 2^24 | 见 7.3，GCM 安全余量 |
| 会话最长 | 24 小时 | 限制流量密钥在内存中的时间窗；重连代价小 |
| 心跳 / 空闲超时 | 20 秒 / 60 秒 | 比常见 NAT 与负载均衡的空闲回收（60–120 秒）更短 |
| 并发流 | 32 | 一个事件流 + 并行的列表、消息、图片请求；浏览器 HTTP/1.1 每主机只有 6 个连接 |
| 流窗口 / 连接窗口 | 256 KiB / 1 MiB | 国内 4G 往返 50 ms、10 Mbit/s 时带宽时延积约 64 KiB，留足余量；每会话入站内存 ≤ 1 MiB |
| 出站待发缓冲 | 16 MiB | 容得下一张 8 MiB 图片再加余量；超出即背压 |
| 请求体 | 8 MiB | 与本机服务图片上限一致（`MAX_IMAGE_BYTES`） |
| 非事件流响应体 | 32 MiB | 长会话的消息 JSON 可达数 MB；事件流不限总量 |
| 路径 / 请求头 | 2048 字节；8 个，每个值 512 字节 | 现有接口最长路径约 100 字节；只有 3–4 个白名单头 |
| 设备数（每台电脑） | 默认 5 | 免费额度，见 15.3 |
| 并发客户端连接（每台电脑） | 默认 8 | 一台手机常有 1–2 个标签页；见 15.3 |
| 带宽 / 消息速率超限 | 背压（暂停读取），不关闭 | 8 MiB 上传是数百条记录，按「超限即关闭」会打断正常使用（9.4） |

## 15. 隐私、日志与免费额度

### 15.1 中继允许记录的元数据

**允许**（用于运维、计费、滥用处置）：

- agent link：连接/断开时间、`agent_id` 的日志标签（见下）、来源 IP、认证结果、断开原因码、收发字节数与消息数。
- client link：连接/断开时间、目标 `agent_id` 的日志标签、`conn_id`、来源 IP、是否在时限内就绪、断开原因码、收发字节数与消息数。
- 限流与额度事件：时间、对象（`agent_id` 的日志标签或 IP）、触发的规则。

**`agent_id` 只以截断的哈希标签进入日志**，完整的 `agent_id`（任何编码）不得写入日志。标签算法：

```
log_tag = hex( SHA-256( "tatai-relay log tag" ‖ 0x00 ‖ agent_id ) ) 的前 12 个字符   // 48 位，小写十六进制
```

`agent_id` 是 32 字节原始值（不是 base64url 文本）；标签串 `tatai-relay log tag` 只用于日志，与第 4.3 节的协议标签不冲突。48 位足以在日志里跟踪同一台电脑，又不能反推出 `agent_id`。运维需要找某台电脑的日志时，用它的 `agent_id` 现算标签（中继提供计算命令）。

**不允许**：任何 payload 内容或其片段、payload 内的任何字段（包括内层消息类型字节、`pairing_id`、握手公钥）、路径、请求头、User-Agent、Cookie。中继**不得**向客户端设置 Cookie，也不得在网页外壳中加入第三方统计脚本。

### 15.2 保留期

- 连接元数据保留 30 天后删除；聚合后的流量计数（按 agent 按日）保留 13 个月用于额度与计费。
- **需要合规确认**：《网络安全法》第二十一条要求网络运营者「留存相关的网络日志不少于六个月」。若中继适用该条，连接元数据的保留期须改为 180 天。是否适用、需留存哪些字段，需要专业意见（产品方案第 8 节已列为待咨询事项）。
- 前置 Web 服务器（nginx 等）的访问日志：client/agent 端点 URL 不含标识，但仍应关闭或只保留状态码与字节数。

### 15.3 免费额度（中继可配置）

| 项目 | 默认值 | 在哪里强制 |
|---|---|---|
| 每台电脑的设备数 | 5 | agent（中继在 AGENT_READY 里告知；中继看不到设备身份，无法自己强制。agent 是开源的，这是「君子协定」，见 16.5） |
| 每台电脑的并发客户端连接 | 8 | 中继；超出回 `too_many_clients` |
| 每台电脑每日流量 | 1024 MiB（双向合计） | 中继；AGENT_READY 告知；用尽时见 9.4「对客户端」第 7 条 |
| 每台电脑的持续速率 / 突发 | 2 MiB/s / 8 MiB（双向合计） | 中继（令牌桶）；超限背压，不关闭 |
| 每条 client link 的消息速率 | 200 条/秒（突发 200） | 中继（令牌桶）；超限背压，不关闭 |
| 每个 IP 的新建 client link | 30 次/分钟；未就绪并发 8 | 中继；只对 client link 计；超出回 `rate_limited` |
| 每个 IP 的 agent 认证尝试 | 10 次/分钟 | 中继；超出回 `rate_limited` |

**每日流量的口径**：

- 只计中继**转发**的 payload 字节，即 DATA / CLIENT_DATA 信封里 payload 的长度；不计信封头、PING / PONG、控制信封，也不计 TLS 与 WebSocket 开销。
- 每条转发只计一次（从客户端收、发给 agent 的那一条不会在两端各计一次），两个方向合计。
- 按 `agent_id` 记账，agent 重连、被顶替都不清零。
- 「一天」按 UTC+8 切分（北京时间 0 点重置），偏移可配置。
- 用尽后的行为见 9.4「对客户端」第 7 条：关闭该 agent 的客户端、拒绝新的，agent link 保留。

**按 IP 的默认值要在部署时复核**：国内移动网络普遍使用运营商级 NAT，大量用户共用少数出口地址，「每 IP 新建 30 次/分钟、未就绪 8、agent 认证 10 次/分钟」在这种环境下可能偏紧。v1 不改默认值，但它们是部署时必须复核的配置项：上线前按真实流量评估是否调高；同时确认前置代理正确传递了来源地址，否则所有用户都会被算成代理自己的地址。

## 16. 已知局限

### 16.1 网页外壳由中继下发（不设防）

浏览器端的加密代码本身由中继域名下发。恶意或被入侵的中继可以下发篡改过的前端，直接读取明文、用不可导出的设备私钥代为签名（不可导出只防止私钥被拷走，不防止当场使用）、或把配对链接里的密钥发走。本协议对此**不设防**。缓解手段：

- 前端代码开源（D6：协议文档与两端客户端实现在本仓库公开）。
- 可复现构建并公布每个版本的产物哈希；提供一个可选的校验页/书签工具，让懂行的用户比对正在运行的脚本哈希。
- 支持自建中继：用户可把电脑端指向自己的中继域名，网页也由自己下发。
- 中继不得在网页外壳中引入任何第三方脚本；严格 CSP（不允许 `'unsafe-inline'` 与 `'unsafe-eval'`），外壳的构建方式须与之配合，见 16.10。

### 16.2 同源隔离

IndexedDB 按源隔离。网页外壳**必须**独占一个源（例如 `app.<产品域名>`），该源下不放官网、文档、营销页或任何用户可控内容。

### 16.3 流量分析

中继能看到消息大小、时间和连接时长，可以推测「正在上传图片」「事件流活跃」等。v1 不填充。

### 16.4 元数据

中继知道某个 IP 在什么时候连接了哪台电脑、连了多久、传了多少字节；知道一台电脑大致有几个并发连接。看不到是哪台设备。

### 16.5 额度依赖 agent 配合

设备数上限由 agent 自己执行，修改过的 agent 可以绕过；中继能强制的只有连接数与流量。

### 16.6 Python 端密钥清零

Python 的 `bytes` 不可变，无法可靠清零；会话结束后密钥依赖垃圾回收。电脑端被入侵本就不在保护范围内。

### 16.7 ECDSA 签名可延展

`(r, n−s)` 也是有效签名。本协议中签名都在加密层内或只用于一次性挑战，不依赖签名唯一性。

### 16.8 未认证的 ALERT 与断开

中继可以伪造 ALERT 或直接断开，只能造成不可用（已在信任模型内）。

### 16.9 配对确认依赖用户比对

确认步骤的保护力取决于用户是否真的比对了校验码。界面应当：把校验码放大显示在确认按钮旁；同时有多个请求时逐个列出并要求选择其一；不提供「全部允许」；不在通知（如飞书卡片）里提供不看校验码就能点的「允许」按钮。用户不比对就确认，T10 的风险会回到「拿到二维码的人可能被放行」。设备显示名由设备自报，不能作为判断依据。

### 16.10 网页外壳的构建与 CSP（要求已定，实现属于 M3-4 / M3-5）

**现状**：本机看板页面 `assets/dashboard.html` 是单个自包含文件，脚本与样式全部内联。这对本机 `127.0.0.1` 上的看板没有问题，但与 16.1、16.2 要求的严格 CSP 不兼容：`script-src 'self'` 会拦下所有内联脚本，而放开 `'unsafe-inline'` 又会让任何注入的脚本照样执行（T15）。

**要求**：由中继域名下发的网页外壳**必须**满足以下两种做法之一，并且两种做法都不得使用 `'unsafe-inline'`、`'unsafe-eval'`：

1. **脚本外置**：把脚本（以及样式）构建成与页面同源的独立文件，CSP 用 `script-src 'self'`、`style-src 'self'`；页面里不留内联脚本、内联事件处理属性（`onclick=` 等）和 `javascript:` 链接。
2. **基于哈希的 CSP**：保留内联，但 CSP 逐一列出每段内联脚本（与样式）的 `'sha256-…'` 哈希；哈希由构建过程生成，与公布的产物哈希一同发布（16.1 的可复现构建）。内联事件处理属性同样不允许（它们需要 `'unsafe-hashes'`，本规范不采用）。

两种做法共同的要求：`default-src 'none'` 起步按需放开；`connect-src` 只到本源（`'self'` 与本源的 `wss://` 端点）；`frame-ancestors 'none'`；`object-src 'none'`、`base-uri 'none'`；不加载任何第三方源。静态外壳没有逐次生成 nonce 的服务端，所以不采用基于 nonce 的 CSP。

具体选哪种、构建产物如何拆分、CSP 头由谁下发（中继前置的 Web 服务器），留给后续任务 M3-4 / M3-5 决定；本节只规定要求。本机看板继续使用单文件产物，不受本节约束。

## 17. 调研结论

> 只引用公开资料；查不到确切依据的标为「未验证」。浏览器结论都没有在真机上测过，须在 M3-4 / M3-5 的真机矩阵里逐项确认。

### 17.1 浏览器存储的持久性

- **iOS / macOS Safari 7 天清理**：自 Safari 13.1 / iOS 13.4（2020 年）起，ITP 在「使用 Safari 的 7 天里用户没有与该站点交互」后删除该站点全部脚本可写存储：IndexedDB、LocalStorage、SessionStorage、Service Worker 注册与缓存、Media keys（WebKit 官方博客「Full Third-Party Cookie Blocking and More」）。计数按「使用 Safari 的天数」而非自然日。
- **添加到主屏幕的网页应用**：不属于 Safari，有自己的使用天数计数，随实际使用重置；WebKit 表示不预期这类应用的第一方数据被删除（同一来源）。
- **Safari 17（iOS 17 / macOS Sonoma）**：支持 `navigator.storage.persist()`，「依据是否作为主屏幕网页应用打开等启发式」决定是否授予；处于持久模式的源可能被排除在驱逐之外（WebKit 博客「Updates to Storage Policy」）。**持久模式是否也豁免 ITP 的 7 天清理，未验证。**
- **WKWebView（应用内置浏览器）**：iOS 14 起所有 WKWebView 应用默认开启 ITP（WebKit 博客「App-Bound Domains」）。**7 天上限是否作用于第三方 App 的 WKWebView，公开资料说法矛盾，未验证。**
- **锁定模式**：iOS 17 起 Safari 在锁定模式下禁用 IndexedDB（WebKit Bug 266363，仍为开放状态）。锁定模式下无法持久保存设备密钥，每次打开都需重新配对。
- **CryptoKey 存入 IndexedDB**：规范允许结构化克隆 CryptoKey（不允许 CryptoKeyPair）。WebKit 早期（Safari 9/10）有无法存储的缺陷，后已修复；2026 年的 WebKit Bug 312279 报告 Safari 26.4 上不可导出的 **X25519** 密钥经 IndexedDB 存取后变成 null，AES-GCM 正常，**P-256 未提及，未验证**。另有旧缺陷：记录里含 CryptoKey 时按索引查询异常，实现因此只按主键存取。
- **应用内置浏览器的隔离（推断，未验证）**：iOS 上每个 App 的 WKWebView 网站数据存放在该 App 自己的沙盒里，飞书、微信、Safari 三者的 IndexedDB 互不相通；Android 上 WebView 数据目录同样按 App 隔离。微信 Android 端使用自研的 XWeb 内核（基于 Chromium），较老的 X5 内核与精简版内置浏览器被一些资料列为可能缺少 `crypto.subtle` 的环境；飞书 Android 端使用的内核未查到资料。

**对产品说明与恢复流程的影响**：

1. 「配对按浏览器计」应准确表述为「按浏览器的存储计」：Safari、飞书内置浏览器、微信内置浏览器、Chrome 各自要扫码一次；隐私/无痕模式关闭即失效。
2. iOS Safari 超过约一周不打开就可能丢失配对，需要重新扫码。引导用户「添加到主屏幕」，并调用 `navigator.storage.persist()`（实现提供 `requestPersistentStorage()`）。
3. 恢复流程只有一个：重新扫码配对。电脑端设备列表显示「最后在线时间」，长期不在线的旧记录可一键清理（建议 M3-3 提供；丢失密钥的旧设备记录会留在电脑端，直到被清理）。
4. 在微信里扫码会用微信内置浏览器完成配对；应提示用户用哪个浏览器扫码，就在哪个浏览器里使用。

### 17.2 WebCrypto 支持基线

依据 MDN browser-compat-data（`api/SubtleCrypto.json`）：

| 能力 | Chrome / Android WebView | Safari / iOS | Firefox |
|---|---|---|---|
| `crypto.subtle`（无前缀） | 37 | 11 | 34 |
| `deriveBits` / `deriveKey` | 41 | 11 | 34 |
| `sign` / `verify` / `encrypt` / `importKey` / `generateKey` | 37 | 7（前缀）/ 11 | 34 |
| ECDH、ECDSA（importKey） | 37 | 7 / 11 | 34 |
| HKDF | 41 | 11 | BCD 记为 119（我们只用 `deriveBits`，Firefox 具体起始版本未核实） |
| 压缩点导入 | ≤ 80 | 不支持 | 146 |
| X25519 | 133 | 17 | 130 |
| 仅限安全上下文 | 60 起 | 15 起 | 75 起 |

结论：

- 本协议用到的全部能力在 Chrome 41+、Safari 11+ 都有；而 X25519 直到 2023–2025 年才进主流浏览器，旧内核的应用内置浏览器普遍没有，选 P-256 是对的（D6）。
- **非安全上下文不可用**：在 `http://` 页面（包括局域网地址）上 `crypto.subtle` 是 `undefined`，这也是 v1 不做局域网直连的原因之一。中继页面必须是 HTTPS。`http://127.0.0.1` 与 `http://localhost` 属于安全上下文。
- 实现启动时检查 `crypto.subtle` 与 `getRandomValues`（`cryptoAvailable()`），缺失时给出明确提示（`CryptoUnavailableError`），而不是在中途失败。
- Node v26 实测：上述算法全部可用，私钥可生成为不可导出、可结构化克隆。

### 17.3 两个密码库的点校验

见 4.2 节：Python 与 Node 实测会拒绝曲线外的点；WebCrypto 规范的 raw 导入分支没有显式要求曲线校验，浏览器未实测，所以 JS 端自行检查曲线方程。

## 18. 未决问题

### 18.1 已决

- **配对时要求电脑端确认**：已采纳（D6），默认开启，见 5.7、5.8。
- **agent 身份密钥的存放**：v1 存在数据目录里权限 0600 的 PKCS#8 文件中（实现已支持导入导出）；钥匙串留到以后（D6）。
- **`/api/folders` 与全局设置接口的远程可达性**：由 `remote.allow_folder_browse`（默认开）与 `remote.allow_global_settings`（默认关）两个开关决定（11.5，D6）。
- **网页外壳**：如实保留 16.1 的已知局限；外壳独占一个源（16.2）；哈希公布放到发布阶段。
- **中继实现反馈（M3-2b）**：速率类超限改为背压；中继主动 PING；CONN_CLOSE 先投递后关闭、不回 CONN_CLOSED；`replaced` / 未就绪超限 / 畸形 AGENT_AUTH 的错误码；关闭码范围；额度口径；日志标签；按 IP 默认值待部署复核；外壳与 CSP 的要求（9.4、12、14、15、16.10）。

### 18.2 仍未决

1. **日志保留期的合规要求**（15.2）。
2. **确认请求的推送**：确认请求是否也推到飞书（便于人不在电脑前时用已配对的手机批准），以及卡片上如何强制先看校验码（16.9）。属于 M3-3 / M4-4。
3. **多标签页**：每个标签页各自握手、各占一个并发连接。是否用 SharedWorker 让同一浏览器共用一条连接（Safari 16+ 才支持 SharedWorker，且应用内置浏览器支持情况不明）。
4. **是否允许同一设备同时有多个会话**：目前允许（多个标签页）；撤销时全部关闭。
5. **agent 长期不在线的设备记录是否自动过期**（例如 90 天未连接自动删除），以收敛 iOS 7 天清理产生的孤儿记录。
6. **事件流在 `rekey` 时的衔接**：设备重连后需要重新拉一次列表（现有前端在 EventSource 重连后已会刷新，M3-4 需确认）。
7. **将来的套件迁移与 `agent_id` 连续性**（第 13 节末）。
8. **网页外壳的具体构建方式与 CSP 下发**（16.10）：脚本外置还是基于哈希，属于 M3-4 / M3-5。
9. **按 IP 的默认限额是否需要为运营商级 NAT 调高**（15.3）：部署前按真实流量复核。

## 19. 实现说明

### 19.1 代码位置

| 内容 | Python（`tatai/remote/`） | JS（`web/src/relay/`） |
|---|---|---|
| 常量、错误码 | `constants.py`、`errors.py` | `constants.js`、`errors.js` |
| 字节工具、base64url、名字规则 | `wire.py` | `bytes.js` |
| 延迟导入 `cryptography` | `backend.py` | — |
| 公钥解析与 ECDSA 验签 | `sig.py`（`crypto.py` 重新导出） | `crypto.js` |
| 密码原语 | `crypto.py`、`keys.py` | `crypto.js`（只用 `globalThis.crypto.subtle`） |
| `agent_id` / `device_id` 派生 | `ids.py`（`schedule.py` 重新导出） | `schedule.js` |
| 转录、密钥派生、版本 | `schedule.py` | `schedule.js` |
| 配对 / 握手消息 | `messages.py`、`pairing.py`、`handshake.py` | `messages.js`、`pairing.js`、`handshake.js` |
| 记录层与多路复用 | `session.py`、`mux.py` | `session.js`、`mux.js` |
| 外层信封、中继挑战 | `envelope.py` | `envelope.js` |
| agent 多连接核心（注册表、撤销、事件） | `agent.py` | — |
| 设备驱动（配对、连接、请求） | — | `client.js` |
| 密钥存储接口 | — | `keystore.js`（内存实现、IndexedDB 实现） |
| 连接器 I/O 层（M3-3a，见 19.4） | `storage.py`、`identity_store.py`、`device_store.py`、`routes.py`、`forward.py`、`link.py`、`service.py` | — |
| 浏览器端 I/O 层（M3-4a）：WebSocket、重连与状态 | — | `web/src/remote/link.js`、`connection.js` |
| 浏览器端 I/O 层：看板的传输层（请求、上传、事件流、图片） | — | `web/src/net/relay.js` 及 `response.js`、`events.js`、`sse.js`、`streams.js`、`images.js` |
| 浏览器端 I/O 层：配对页、说明页、状态条、外壳入口 | — | `web/src/remote/pairing.js`、`pages.js`、`status.js`、`status-bar.js`、`web/src/shell.js` |

**浏览器端 I/O 层**（M3-4a，说明见 `web/README.md` 的「中继传输」与 `docs/design/relay-web-shell.md`）不在 `web/src/relay/` 里：协议核心保持与网络无关，I/O 层负责把它接到浏览器上——

- `link.js` 打开 `wss://<下发外壳的主机>/v1/client`，把每条二进制消息交给 `RelayClient.receive()`，关闭码按 `4000 + code` 换回错误码交给 `linkClosed()`；文本帧按 `protocol_error` 结束。
- `connection.js` 的 `RelayConnection` 每次连接新建一个 WebSocket 和一个 `RelayClient`，约每秒调用一次 `tick()`；按第 12 节的错误码区分「中继不可达」「电脑不在线」「需要换钥重连」（`rekey`、`replaced` 立即重连）、「连接太多」「额度用完」「可能被篡改」，退避重试；只有**经过认证**的 `revoked` / `device_not_recognized` 才删除本地配对记录并停止（T18：未认证的 ALERT 不改变本地状态）。
- 传输层在一个会话上同时开的流不超过 ACCEPT 里的 `max_streams`；非事件流的响应体在响应头到达后立即在后台读完并归还额度。
- 事件流在会话重建后自动在新会话上重开（18.2 第 6 条：看板旧代码在事件流 `error` 之后会自己刷新一次列表，换钥不丢更新）。

`RelayClient.request()` 在 M3-4a 增加了两项（线上字节不变）：`signal`（AbortSignal，响应头之前也能取消，发 CANCEL(`cancelled`)）；`Blob` 请求体按 256 KiB 分片读取，该流待发字节达到 1 MiB 时暂停读取，等对端归还额度（8.3 节「I/O 层应当用 pending_bytes() 对数据源做背压」）。

两边都实现了配对与握手的双方角色（JS 的 agent 角色只用于测试向量和单元测试）。所有状态机都是「喂入字节、吐出字节与事件」，不碰网络、线程和时钟（时间作为参数传入）。`import tatai.remote` 不需要 `cryptography`；缺失时 `crypto_available()` 为假，需要密码学的调用抛出带中文说明的 `CryptoUnavailable`。

**中继复用的子集**：中继服务端（独立的私有仓库）以逐字节的供应商副本复用 `envelope.py` 及其相对导入闭包，即 `__init__.py`、`backend.py`、`constants.py`、`errors.py`、`ids.py`、`sig.py`、`wire.py` 与 `envelope.py` 本身。这几个模块**不得**导入 `crypto.py`、`schedule.py` 或其他更大的模块，`__init__.py` 也不得在导入时加载 `crypto.py`，以免副本随之变大；`tests/test_relay_protocol.py` 检查这个闭包。`crypto.py` 重新导出 `available`、`require`、`P256_ORDER`、`parse_public_key`、`ecdsa_verify`，`schedule.py` 重新导出 `agent_id_for`、`device_id_for`，现有调用方不受影响。

**应用层如何接入配对确认（5.8）：**

- 电脑端（`AgentConnector`）：
  - 构造参数 `require_confirmation`（默认 `True`）、`confirmation_timeout`（默认 120 秒，1–3600）。
  - 事件 `PairingConfirmationRequested(attempt_id, conn_id, device_id, device_name, verification_code, expires_at)`，另有属性 `display_code`（如 `"315 135"`）。收到后在界面上列出。
  - 用户决定后调用 `confirm_pairing(attempt_id, now)` 或 `reject_pairing(attempt_id)`。确认成功返回 `True`，随后产生 `PairingCompleted`；请求已不存在或已无法成功时返回 `False`（后一种情况请求会带着原因结束）。
  - 事件 `PairingConfirmationEnded(attempt_id, conn_id, code)`：请求因拒绝、超时、被顶替、二维码更换或设备离开而结束，界面撤下它。
  - `pending_pairings()` 返回当前所有等待中的请求。
  - `tick(now)` 需要约每秒调用一次，它负责确认超时和 agent link 的保活。
- 浏览器端（`RelayClient`）：
  - `pair(link, name, { onConfirmationRequired })`：收到 PAIR_WAIT 时回调 `{ code, display, timeoutSeconds }`，页面显示校验码，提示用户去电脑上核对并确认。
  - `pair()` 在 PAIR_DONE 成功后才返回配对记录；被拒绝、超时、被顶替时抛出 `RelayProtocolError`，`code` 为对应错误码，`authenticated = true`。
  - 等待期间页面应约每秒调用一次 `tick()`，以发送信封层保活。

### 19.2 测试向量

- `tests/vectors/relay_v1.json`：由固定的密钥（从固定标签哈希得到的标量）、随机数和输入生成，包含标识、配对链接、配对与握手的每条消息（含 PAIR_WAIT）和每个中间值（ECDH 结果、各转录哈希、各阶段密钥、签名、finished、完整转录 `th_complete`、校验码的 KDF 输出与数值和显示形式）、流量密钥、一段脚本化会话的全部记录（明文与密文）、额外的帧、全部信封类型、中继挑战签名、ALERT、校验码显示格式的样例。
- 重新生成：`.venv/bin/python tests/vectors/regenerate_relay_v1.py`；只检查是否最新：加 `--check`。
- ECDSA 签名在生成时使用 RFC 6979 确定性签名，所以文件可逐字节重新生成；WebCrypto 的签名是随机化的，JS 测试对每个签名先验证「它对我复现出来的消息有效」，再用它继续，这样签名之前的每个字节都得到了验证。
- 第三方实现可以按同样方式使用这份向量。

### 19.3 测试

运行方式一律走统一入口：`make test`，或 `make test-py T=tests.test_relay_protocol`、`make test-js T=tests/test_relay_protocol.mjs`。

- `tests/test_relay_protocol.py`（unittest；缺 `cryptography` 时整体跳过）：向量逐字节重生成、配对与握手的正反用例、配对确认（确认、拒绝、超时、等待期间配对记录过期、并发尝试中确认其一、更换二维码与设备离开、确认时设备数已满、等待期间的异常消息、关闭确认选项、校验码派生、agent link 保活）、记录层与多路复用、流量控制（含 8 MiB 上传）、中继链路（含设备主动关闭时不发 CONN_CLOSE、任何阶段都回中继的 PING）、缺依赖时可导入、中继复用的模块闭包；并调用 Node 运行下面的 JS 测试。
- `tests/test_relay_connector.py`（unittest；缺 `cryptography` 或 `websockets` 时整体跳过）：19.4 的连接器 I/O 层，见 `docs/design/relay-connector.md` 第 8 节。
- `tests/test_net_relay.mjs`（M3-4a）：浏览器端 I/O 层与传输层经假中继对 Python agent 核心：Response 与 EventSource 的兼容成员、请求头白名单、取消、并发流上限、8 MiB 流式上传与流量控制、事件流的解析与重开、图片、换钥、电脑离线、中继不可达、撤销、`device_not_recognized`、密钥丢失，以及配对的各种结局（拒绝后同一二维码重试、二维码已用、设备数已满、两台设备同扫一码、更换二维码、超时未确认、手机端取消、电脑不在线、中继不可达）。`tests/test_relay_shell.mjs` 测外壳各逻辑层，`tests/test_web_shell.mjs` 测外壳构建与 CSP。
- `tests/test_relay_protocol.mjs`（`node --test`）：JS 复现全部向量（含 PAIR_WAIT 与校验码）、JS 单元测试（含 client link 上回中继的 PING、ERROR(`replaced`)），以及互通测试：JS 设备经过只转发字节的假中继与 Python agent（`tests/relay_interop_agent.py`，标准输入输出管道）完成配对（两边校验码一致、等待期间发信封层保活、在电脑端确认）→ 握手 → 带请求体的请求/响应（含 8 MiB 上传）→ 事件流 → 取消 → 篡改与重放 → 撤销后握手失败 → 二维码不可重复使用 → 电脑端拒绝时手机得到经过认证的 `pairing_rejected`。
- `tests/test_remote_e2e.py` 与 `tests/test_relay_shell_e2e.mjs`（M3-4 全链路端到端联调与白名单静态对账）：启动真实本机 `Board` + `Handler`（开启 `auth.enforce=True`、`ApprovalStore`、`PermissionSettings`、`RelayService` 关闭旧转发头）与严格 CSP 同源静态外壳/WS 网关（常规 `make test` 用内建环回中继，设置 `TATAI_RELAY_REPO` 时额外对接真实 `TataiRelay` 进程），并在 Node 22+ 真实 WebCrypto（不可导出 P-256 密钥）+ 真实 WebSocket + 内存 IndexedDB 中直接执行 `make build-shell` 产出的 `assets/shell-<哈希>.js`，验证严格 CSP/SRI/`SHA256SUMS`、URL 片段抹除、SAS 校验码、前向保密加密与零明文抓包、会话/消息/SSE/图片/上传/追问/置顶/文件预览、远程审批与 `remote_cap`、已配对设备远端确认新配对、T18 防伪造撤销与真实撤销闭环、电脑离线/上线自愈，以及源码↔路由↔白名单↔规范 11.3 的静态对账。

### 19.4 连接器 I/O 层（M3-3a）

协议核心之外、把 `AgentConnector` 接到网络、磁盘和本机服务的一层，全部在 `tatai/remote/` 下，设计说明见 `docs/design/relay-connector.md`。

| 模块 | 内容 |
|---|---|
| `storage.py` | 数据目录下 `relay/` 子目录（0700）与 0600 文件的原子读写、权限与所有者检查 |
| `identity_store.py` | 电脑端身份密钥 `relay/agent-identity.pem`（PKCS#8，0600）：首次启用时生成，加载时校验，重置 |
| `device_store.py` | 已配对设备注册表 `relay/devices.json`（带格式版本号，原子写）；实现 `AgentConnector` 用的注册表接口 |
| `routes.py` | 第 11.3 节白名单（数据表 `ROUTES`）与 11.5 节两个能力开关的判定 `check_request()` |
| `forward.py` | 按第 11 节把请求流转成对本机服务的 HTTP 请求（`http.client`），含流式上传、事件流、背压、超时与错误映射 |
| `link.py` | 到中继 `/v1/agent` 的 WSS 链路（`websockets`，延迟导入）、重连退避、链路状态 |
| `service.py` | 入口对象 `RelayService` 与配置 `RelayConfig`，以及配对、设备管理的线程安全调用 |

用法（接入任务在本机服务启动时执行）：

```python
from tatai.remote.service import RelayConfig, RelayService
service = RelayService(RelayConfig(data_dir=DATA_DIR, enabled=True, relay_url='wss://relay.example.cn',
                                   local_port=PORT, connector_token=TOKEN))
service.start()      # 运行期问题不抛异常，看 service.status()
service.create_pairing_link(); service.pending_pairings(); service.confirm_pairing(attempt_id)
service.list_devices(); service.rename_device(device_id, name); service.revoke_device(device_id)
service.stop()       # 关闭时调用
```

- 线程模型：`AgentConnector` 只在链路线程（一个 asyncio 事件循环）上被访问；`RelayService` 的公开方法可从任何线程调用，内部投递到链路线程执行并等待结果。每个被转发的请求由一个工作线程做阻塞的 HTTP 交换，结果再投递回链路线程。
- 依赖：`cryptography` 或 `websockets` 缺失时 `start()` 返回 `False`、状态为 `unavailable` 并带中文提示，其他功能不受影响（D5）。
- 本层没有改动任何线上字节格式，也没有修改协议核心模块。
