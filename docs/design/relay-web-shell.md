# 中继网页外壳（relay web shell）

> 状态：M3-4 自动化全链路联调已完成（含真实连接器、真实 `TataiRelay` 与严格 CSP 外壳矩阵），物理真机浏览器核对待主人手工执行　｜　日期：2026-11-22
>
> 相关：协议规范 `docs/design/relay-protocol.md`（第 5、9、12、16、17、19 节），决策 D4、D6，前端说明 `web/README.md`。

## 1. 是什么

手机浏览器打开中继域名（例如 `https://app.<产品域名>/`）时拿到的页面。它就是本机看板的那一套页面（同一份骨架、样式和旧脚本），区别只有两处：

1. 对后端的所有访问走**中继传输**：经 `wss://<同一主机>/v1/client` 与电脑建立端到端加密会话，请求、事件流、图片、上传全部在加密帧里（规范第 6–8 节）；中继只看到字节数。
2. 多了中继需要的设备端界面：配对页（`/pair#…`）、「需要先配对」等说明页、连接状态条、切换电脑。

本机服务下发的 `assets/dashboard.html` 不受影响，仍是单文件、只含直连传输。

## 2. 组成

`make build-shell` 输出到 `build/shell/`（不入库，也绝不放进安装器会打包的 `assets/`）：

| 文件 | 内容 |
|---|---|
| `index.html` | 页面骨架（与本机页面同一份 `web/src/index.html`），去掉静态网页图标，样式与脚本全部改为带 `integrity` 的外链 |
| `assets/board-<哈希>.css` | 本机页面的全部样式 + 外壳自己的 `web/src/remote/shell.css` |
| `assets/vendor/marked-<哈希>.js`、`assets/vendor/purify-<哈希>.js` | 第三方 Markdown 渲染与 HTML 净化，与 `assets/vendor/` 下入库的文件逐字节相同 |
| `assets/shell-<哈希>.js` | 模块包（入口 `web/src/shell.js`）：协议核心、中继传输、配对页、状态条，建立 `Tatai` 桥接对象 |
| `assets/board-<哈希>.js` | 旧脚本（与本机页面内联的那段逐字节相同） |
| `licenses/*` | 第三方许可证 |
| `csp.txt` | 应随每个响应下发的 `Content-Security-Policy` 头（`<relay-host>` 需替换，见 3.3） |
| `SHA256SUMS` | 每个应部署文件的 SHA-256，`sha256sum -c` 格式 |
| `files.json` | 同上并附字节数与 CSP，供发布时公布 |

`<哈希>` 是文件内容 SHA-256 的前 16 位十六进制，配合中继前置 nginx 对 `/assets/` 的长缓存（`expires 1y`）；`index.html` 自己不缓存（`expires -1`），所以发布新版本只需替换文件。

加载顺序（都是普通的阻塞外链脚本，按文档顺序执行）：`marked` → `DOMPurify` → 模块包 → 旧脚本。模块包同步建立 `Tatai.net`（中继传输），旧脚本随即开始请求；请求在连接就绪前等待（最多 15 秒），所以旧代码不需要知道自己跑在哪种传输上。

**运行模式在构建时决定**：外壳的模块入口是 `shell.js`，本机页面的是 `bridge.js`。本机页面的模块包里没有任何中继代码（测试检查），因此本机服务下发的页面不可能走中继；外壳也没有直连代码可切换。不靠域名、页面标记或查询参数判断。

**路由**（nginx 对未知路径一律回 `index.html`）：

- `/pair#v=1&a=…&s=…`：配对页。模块包加载时立刻读出片段并 `history.replaceState` 抹掉（在旧脚本运行之前；测试检查）。
- 其他路径（`/`、`/tasks/<id>`、`/?task=…`）：看板。没有配对记录时显示说明页。

## 3. CSP

### 3.1 外壳要求的头

```
default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' blob: data:;
connect-src 'self' wss://<relay-host>; manifest-src 'self'; object-src 'none'; base-uri 'none';
form-action 'none'; frame-ancestors 'none'
```

（实际是一行，见 `csp.txt`。）逐条理由：

| 指令 | 理由 |
|---|---|
| `default-src 'none'` | 规范 16.10：从全部禁止起步 |
| `script-src 'self'`、`style-src 'self'` | 所有脚本和样式都是同源文件；不允许 `'unsafe-inline'`、`'unsafe-eval'`、nonce 或哈希（静态外壳无法逐次生成 nonce；我们选了「脚本外置」，不需要哈希） |
| `img-src 'self' blob: data:` | 看板图片经加密通道取到字节后以 `blob:` 地址显示（含网页图标）；回复 Markdown 里可能有 `data:` 图片。第三方图片一律不加载（外壳根本不请求，见 `web/README.md`「中继传输」） |
| `connect-src 'self' wss://<relay-host>` | 只连本源的 `/v1/client`。显式写出 `wss://` 主机，是因为较旧的 Safari 不认为 `'self'` 包含 `wss:`（CSP 3 之前的行为） |
| `manifest-src 'self'` | 预留给将来的「添加到主屏幕」清单 |
| `object-src 'none'`、`base-uri 'none'`、`form-action 'none'`、`frame-ancestors 'none'` | 规范 16.10 的共同要求；`object-src` 虽已由 `default-src` 覆盖，规范要求显式写出 |

`frame-ancestors` 在 `<meta>` 里无效，所以 CSP 必须由 Web 服务器以响应头下发；外壳本身不带 `<meta http-equiv>` 形式的 CSP（避免与头不一致时互相收紧导致连接失败）。

### 3.2 与中继仓库 `deploy/nginx.conf` 的核对

私有中继仓库的示例配置（只读核对，未修改）写的是：

```
default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' blob: data:; font-src 'self';
connect-src 'self' wss://relay.example.cn; manifest-src 'self'; worker-src 'self'; base-uri 'none';
form-action 'none'; frame-ancestors 'none'; upgrade-insecure-requests
```

| 差异 | 影响 | 建议 |
|---|---|---|
| nginx 多了 `font-src 'self'` | 外壳不用网页字体，多余但无害 | 可删，收得更紧 |
| nginx 多了 `worker-src 'self'` | 外壳目前没有 Worker / Service Worker，多余但无害 | 将来做离线或 SharedWorker（规范 18.2 第 3 条）时再保留 |
| nginx 多了 `upgrade-insecure-requests` | 外壳全部是同源 HTTPS 地址，无影响 | 保留 |
| nginx **缺少** `object-src 'none'` | 实际已由 `default-src 'none'` 兜住，但与规范 16.10 的字面要求不一致 | 补上 |
| `connect-src` 主机 | 示例写死 `relay.example.cn` | 部署时与外壳实际主机一致 |

其他安全头（HSTS、`X-Content-Type-Options`、`Referrer-Policy: no-referrer`、`COOP`、`CORP`、`Permissions-Policy`）外壳都兼容。nginx 的 `location /assets/` 长缓存与哈希文件名匹配；`/licenses/` 走 `location /`（不缓存），无妨。

### 3.3 部署

1. `make build-shell`，把 `index.html`、`assets/`、`licenses/` 复制到 nginx 的 `root`（示例为 `/srv/tatai/web`）。`csp.txt`、`SHA256SUMS`、`files.json` 是发布元数据，可以一并放上去公开，但不是页面运行所需。
2. 把 `csp.txt` 里的 `<relay-host>` 换成实际主机名，作为 `add_header Content-Security-Policy "…" always;`。
3. 部署后用 `sha256sum -c SHA256SUMS`（在 web 根目录）核对。

### 3.4 旧代码中与严格 CSP 冲突或相关的写法

逐一查过 `web/src/index.html`、`web/src/legacy/`、两个第三方脚本：

| 位置 | 写法 | 是否冲突 | 处理 |
|---|---|---|---|
| `index.html` | 内联 `<style>`（全部样式） | 冲突 | 外壳构建改为外链样式表；本机页面不变 |
| `index.html` | 两段内联 `<script>`（模块包、旧脚本） | 冲突 | 外壳构建改为外链文件；本机页面不变 |
| `index.html` | `<link rel="icon" href="api/host-icons/claude.png">` | 不是 CSP 冲突，但绕过传输层（会让浏览器向中继的 Web 服务器请求看板路径） | 外壳构建去掉它，连上电脑后由 `shell.js` 经加密通道取图标、以 `blob:` 地址设置；本机页面不变 |
| `legacy/markdown.js` | 先把净化后的 HTML（含原样的 `<img src>`）插入页面，再改写 `src` | 不是 CSP 冲突，但插入瞬间浏览器就会直接请求原地址 | **已改**：DOMPurify 钩子先把 `src` 暂存到 `data-tatai-src`，再由 `Tatai.net.image()` 赋值；本机页面最终的 `src` 与原来相同、赋值仍在同一次调用里 |
| `legacy/markdown.js` | 模型回复里的 HTML 可能带 `style="…"`，DOMPurify 默认保留 | 冲突（外壳里这些内联样式被 CSP 忽略，控制台有违规报告） | **未改**：改了会改变本机页面的渲染。影响仅限回复里罕见的手写样式。如需消除，可在外壳里给 DOMPurify 加 `FORBID_ATTR: ['style']`（需要旧代码区分模式，留给后续） |
| `legacy/markdown.js` | 回复里的 `https://` 图片 | 外壳的 `img-src` 不允许第三方 | 外壳的传输层不请求它们（显示为加载失败），也避免向第三方泄露 IP；本机页面不变 |
| `legacy/file-preview.js`（L136–150） | PDF 预览弹窗用 `<iframe src="blob:…">` 内嵌展示 | **冲突**（外壳 CSP `default-src 'none'` 未声明 `frame-src`，浏览器会拦截内嵌 `<iframe>`） | M3-4 按文件边界未改动 `web/src/`；同弹窗的「在新标签页打开 PDF ↗」与下载按钮均走 `blob:` 链接不受影响。后续如需支持弹窗内嵌 PDF，可评估放开 `frame-src blob:` 或在外壳中降级为新标签页打开 |
| `legacy/dom.js` | `area.style.cssText='…'` | 不冲突（CSSOM 赋值不受 `style-src` 限制） | 无需改 |
| `legacy/prompt-size.js`、`legacy/viewport.js` | `el.style.height=…`、`style.setProperty()` | 不冲突（CSSOM） | 无需改 |
| `legacy/host-icons.js`、`task-row.js`、`task-list.js` | `innerHTML='<svg …>'` | 不冲突（无 `style=`、无事件属性） | 无需改；测试检查以后也不出现 |
| 全部旧脚本、模块包、`marked`、`DOMPurify` | `eval`、`new Function`、字符串形式的定时器、`javascript:` 链接、内联事件属性 | 均未出现 | 测试检查 |

## 4. 可复现构建与哈希公布

- 构建只依赖仓库里的源码、`assets/vendor/` 下入库的第三方文件和 `package-lock.json` 锁定的 esbuild；没有时间戳、绝对路径和随机数。`tests/test_web_shell.mjs` 检查两次构建逐字节相同、文件名里的哈希与内容一致、`SHA256SUMS` 与文件一致。
- 不压缩，产物可以直接对照源码阅读。
- **公布的做法（建议，发布阶段落实）**：
  1. 每个版本在打 git tag 的提交上 `make web-deps && make build-shell`，把 `files.json` / `SHA256SUMS` 作为发布说明的附件，并写进 tag 说明（或签名 tag）。
  2. 中继部署时用同一份 `SHA256SUMS` 核对线上文件；任何人可以在自己机器上从同一 tag 构建并比对。
  3. `index.html` 引用的每个脚本和样式表都带 Subresource Integrity 属性（`integrity="sha256-…"`，完整的 SHA-256），浏览器只执行哈希一致的文件；所以只需比对 `index.html` 一个文件的哈希，就确认了整套脚本和样式（文件名里的 16 位哈希只用于缓存，不作安全依据）。不支持 SRI 的旧内核会忽略该属性，此时只能依赖 `SHA256SUMS` 的逐文件比对。将来可以提供一个书签工具或校验页，读取正在运行的页面的 `index.html` 并与公布值比对（规范 16.1）。注意：这只能证明「下发的是公布过的那一版」，不能防止恶意中继下发另一个 `index.html`（16.1 的已知局限）。
  4. 自建中继的用户直接部署自己构建的 `build/shell/`。

## 5. 设备端行为要点

- 配对密钥只在 URL 片段里，读出后立即从地址栏抹掉；只在用户点「开始配对」后才打开中继连接；等待电脑确认时显示 6 位校验码与剩余时间，提示「只在两边一致时允许」。
- 设备密钥由 WebCrypto 生成为不可导出，连同配对记录存 IndexedDB（库名 `tatai-relay`）。IndexedDB 打不开时退回内存并提示「关闭页面后需要重新扫码」。配对成功后调用 `navigator.storage.persist()`，被拒绝时提示「添加到主屏幕」。
- 一个浏览器可以配对多台电脑（每台一把设备密钥）；状态条下拉里切换，选择记在 `localStorage`（不是秘密）。
- 连接状态：经中继连接 · 电脑名 · 已连接 / 正在连接 / 已断开正在重试 / 电脑不在线；出问题时顶部有一条横幅说明原因与下次重试时间。
- 只有**经过认证**的「已撤销 / 设备未登记」才删除本地记录并显示「该设备已被电脑移除，请重新扫码配对」；中继伪造的明文提示只会造成重试（规范 T18）。
- 存储里的私钥句柄失效（被清理、WebKit 的已知问题）时删除该记录并引导重新扫码。

## 6. 自动化 E2E 已验证项与真机检查清单

M3-4 已在隔离自动化环境中用真实构建产物 `assets/shell-<哈希>.js` + Node 26 真实 WebCrypto（不可导出 P-256 私钥）+ 真实 WebSocket + 内存 IndexedDB + 严格 CSP 同源静态网关 + 真实本机 `Board`/`Handler`/`RelayService` + 环回中继及真实 `TataiRelay` 跑通端到端测试矩阵（`tests/test_remote_e2e.py` 与 `tests/test_relay_shell_e2e.mjs`）。

以下逐项标明**已在 M3-4 自动化 E2E 验证通过**的部分与**仍需主人在物理真机手工核对**的设备专属项。物理真机项请在 iOS Safari、iOS 微信、iOS 飞书、Android Chrome、Android 微信（XWeb）、Android 飞书、鸿蒙自带浏览器上各查一次；能做到的再加 iPad Safari、macOS Safari、桌面 Chrome。

**加密与存储**

1. `crypto.subtle` 与 `getRandomValues` 可用（页面不出现「这个浏览器不支持加密连接」）。
   - **状态**：协议与密钥流已在 M3-4 自动化 E2E（Node WebCrypto）验证；**真机各内置浏览器内核兼容性待真机手工核对**。
2. P-256 不可导出私钥存入 IndexedDB 后，关闭并重新打开浏览器（以及杀掉 App 进程后）仍能握手成功（规范 17.1 提到 Safari 26.4 上 X25519 的同类缺陷，P-256 未验证）。
   - **状态**：`extractable === false`、拒绝 `exportKey('pkcs8'/'jwk')` 以及重载页面复用已存句柄握手**已在 M3-4 自动化 E2E 验证通过**；**真机杀进程后 WebKit/XWeb 句柄持久化待真机手工核对**。
3. `navigator.storage.persist()` 的结果：Safari 普通标签页、添加到主屏幕后、Chrome。
   - **状态**：**待真机手工核对**（授权返回 `true`/`false` 时的 UI 逻辑已在自动化测试中覆盖）。
4. iOS「添加到主屏幕」后的网页应用与 Safari 是否共用配对记录（预计不共用，需要在主屏幕应用里重新扫码；确认后写进用户说明）。
   - **状态**：**待真机手工核对**。
5. 隐私 / 无痕模式、iOS 锁定模式（IndexedDB 被禁用）下：看到「不能长期保存配对」的提示，配对在本页内可用。
   - **状态**：退回内存与提示文案已在 `tests/test_relay_shell.mjs` 验证；**真机无痕/锁定模式行为待真机手工核对**。
6. 超过 7 天不打开（Safari ITP）后的表现：显示「需要先在电脑上扫码配对」而不是报错。
   - **状态**：**待真机手工核对**（空存储下显示「需要先在电脑上扫码配对」已由单测覆盖）。

**配对页**

7. 扫码后地址栏、历史记录、书签同步里没有 `#v=1&a=…&s=…`；微信、飞书「复制链接」「分享」「在浏览器打开」菜单里是否仍带原始片段（内置浏览器可能保留最初的 URL）。
   - **状态**：打开 `/pair#...` 后立即通过 `history.replaceState` 抹除片段且不发任何网络请求、抓包与日志不含配对密钥**已在 M3-4 自动化 E2E 验证通过**；**微信/飞书分享与复制链接菜单的 URL 缓存行为待真机手工核对**。
8. 扫码 App 打开的是哪个浏览器；提示「在哪个浏览器扫码就在哪个浏览器使用」是否清楚。
   - **状态**：**待真机手工核对**。
9. 窄屏（iPhone SE 宽 320 px）下配对页完整可见；输入设备名时软键盘不遮住按钮；按钮可点区域足够大；校验码大字清晰，倒计时每秒更新。
   - **状态**：配对 6 位 SAS 校验码与本机 `GET /api/remote/pairing/requests` 逐位一致、设备名传递与倒计时逻辑**已在 M3-4 自动化 E2E 与单测验证通过**；**320 px 窄屏排版与软键盘遮挡待真机手工核对**。
10. 默认设备名（「iPhone · 微信」等）在各环境下是否合理。
    - **状态**：UA 识别逻辑已在 `tests/test_relay_shell.mjs` 与 M3-4 自动化 E2E 验证；**各真机实际 UA 字符串待真机手工核对**。
11. 等待确认期间锁屏 / 切到其他 App 一两分钟再回来：连接是否还在（后台计时器节流会推迟信封层保活）；断了的话结局提示是否合理。
    - **状态**：**待真机手工核对**。

**看板**

12. 浏览器控制台没有 CSP 违规报告（除回复 Markdown 里手写 `style` 属性的已知情况）。
    - **状态**：严格 CSP 响应头（含 `object-src 'none'`）、全部 `<script>`/`<link>` SRI 校验、`SHA256SUMS` 与源码无内联脚本/样式检查**已在 M3-4 自动化 E2E 与 `tests/test_web_shell.mjs` 验证通过**（并记录了 `legacy/file-preview.js` PDF `<iframe>` 的已知限制，见 3.4）；**真机浏览器控制台实测待真机手工核对**。
13. 较旧 Safari 上 `connect-src` 里的显式 `wss://` 主机生效，连接正常。
    - **状态**：CSP 响应头含显式 `wss://<host>` 已在 M3-4 自动化 E2E 验证；**旧版 Safari 实测待真机手工核对**。
14. `blob:` 图片显示；点开大图（灯箱）；附件链接 `target=_blank` 打开 `blob:` 地址在内置浏览器里是否可用。
    - **状态**：经加密通道通过 `Tatai.net.image` 拉取图片字节并转 `blob:` URL、以及 `/file` 与 `/file-raw` 文件预览拉取**已在 M3-4 自动化 E2E 验证通过**；**灯箱手势与微信/飞书内置浏览器 `target=_blank` 打开 `blob:` 附件待真机手工核对**。
15. 网页图标（`blob:` 地址的 favicon）是否显示（不显示也不影响使用）。
    - **状态**：连上电脑后自动经加密通道取 `/api/host-icons/claude.png` 并挂载 `<link rel="icon" href="blob:...">` **已在 M3-4 自动化 E2E 验证通过**；**真机标签页图标渲染待真机手工核对**。
16. 从相册选 8 MB 的 HEIC / JPEG 上传：成功，页面不卡顿，内存不暴涨。
    - **状态**：真实图片上传至本机 `Board`（`POST .../uploads`）与 8 MiB 分片流式上传背压**已在 M3-4 自动化 E2E 与 `tests/test_net_relay.mjs` 验证通过**；**真机相册 HEIC 转码与大文件内存表现待真机手工核对**。
17. 事件流：电脑上会话有新回复时手机及时刷新；切到后台再回来后能恢复；Wi-Fi 与 4G 切换后自动重连。
    - **状态**：无缓冲 SSE 实时推送、`Last-Event-ID` 透传、电脑离线后重连并自动恢复 SSE 推送**已在 M3-4 自动化 E2E 验证通过**；**真机切后台恢复与 Wi-Fi/4G 网络切换待真机手工核对**。
18. 状态条的 `<details>` 下拉在内置浏览器里能展开；「在本机移除这台电脑」用到的 `confirm()` 对话框在微信、飞书里是否被拦截。
    - **状态**：**待真机手工核对**。
19. 电脑关机 / 退出塔台时显示「电脑不在线」并定时重试；电脑恢复后自动连上。
    - **状态**：**已在 M3-4 自动化 E2E 验证通过**（真实停止/重启 `RelayService`，状态条、顶部横幅、退避重试与重连后恢复请求和 SSE 全通）。
20. 在电脑上移除这台设备后，手机立即显示「该设备已被电脑移除」，再次打开仍是该提示并引导重新扫码。
    - **状态**：**已在 M3-4 自动化 E2E 验证通过**（同时验证了规范 T18 防伪造撤销：中继伪造未加密 `ERROR(revoked)`/`ALERT(revoked)` 绝不删除本地设备密钥；本机真实撤销后客户端收到认证加密 `CLOSE(revoked)` 立即删除本地记录并切到移除提示，重开页面收到认证 `DEVICE_NOT_RECOGNIZED` 同样清库并提示）。

## 7. 联调要做的事（接上真实连接器和中继）

1. **部署**：按 3.3 把外壳放到中继前置 nginx 的 web 根；CSP 换成实际主机并补上 `object-src 'none'`。
   - **状态**：线上部署阶段执行（M3-4 已在同源静态网关夹具中按 `csp.txt` 原样下发含 `object-src 'none'` 的严格 CSP 并通过全部校验）。
2. **配对二维码的主机**：电脑端生成的链接 `https://<relay-host>/pair#…` 必须与外壳所在主机一致（外壳只连自己的源）。
   - **状态**：**已在 M3-4 自动化 E2E 验证通过**（`POST /api/remote/pairing` 生成的链接主机与同源静态外壳 + `/v1/client` 网关完全一致）。
3. **端到端冒烟**：用环回中继 + 真实 `TataiRelay` + 真实本机 `Board`/`Handler`/`RelayService` + 本外壳，在隔离自动化环境（不干扰主人系统浏览器）跑通全链路：严格 CSP/SRI、`SHA256SUMS`、配对与 SAS 核对、前向保密加密会话与抓包零明文、会话/消息/事件流/图片/上传/追问/置顶/文件预览、远程审批与 `remote_cap`（`deny_only` 与 `ask`）、离线/上线自愈、T18 防伪造撤销与真实撤销闭环。
   - **状态**：**已在 M3-4 自动化 E2E 验证通过**（`tests/test_remote_e2e.py` 与 `tests/test_relay_shell_e2e.mjs` 均覆盖内建环回中继与真实 `TataiRelay` 两种后端）。
4. **白名单核对**：外壳实际发出的请求头只有 `accept`（事件流 `text/event-stream`、图片 `image/*`）、`content-type`、`last-event-id`；路径就是本机页面用的那些（规范 11.3）。连接器的转发白名单要覆盖它们。
   - **状态**：**已在 M3-4 完成全量核对并补齐**：补充 `POST /api/sessions/<uuid>/pin`、`PUT /api/permissions`（受 `remote.allow_global_settings` 与本机 `allow_remote_settings` 双重门控），修复 `GET /api/approvals?state=` 对 URL 编码 `%2C` 的匹配，确认 `/api/hosts`、`/api/feishu/*`、`/auth/bootstrap`、`/internal/*` 与本机专属 `/api/remote/*`（含 `status`/`devices`/`pairing`/`revoke`/`settings`/`identity/reset`）严格拦截返回 403，并在 `tests/test_remote_e2e.py`（`RemoteWhitelistAuditTest`）建立源码↔服务端路由↔连接器白名单↔规范 11.3 的静态对账测试。
5. **真实中继的行为**：撤销时 CONN_CLOSE 之前的加密 CLOSE(`revoked`) 是否先送达（规范 9.4「对 agent」第 4 条）——外壳只在收到它（或下一次握手的 `device_not_recognized`）时才清除本地记录；`replaced`、`quota_exceeded`、`rate_limited` 的关闭码与提示是否对得上。
   - **状态**：**撤销主路径已在 M3-4 接入真实 `TataiRelay` 的 E2E 中验证通过**（本机撤销后，真实 `TataiRelay` 先送达认证加密 `CLOSE(revoked)`，再以 4034 关闭，外壳立即清库；重连收到认证 `DEVICE_NOT_RECOGNIZED` 4033）；`replaced`/`quota_exceeded`/`rate_limited` 错误码映射已由 `tests/test_net_relay.mjs` 与 `tests/test_relay_shell.mjs` 覆盖。
6. **长时间运行**：本机服务每 300 秒结束一次事件流、24 小时换钥（`rekey`）时事件流是否无缝重开；后台标签页计时器被节流时会话是否被 60 秒空闲超时关闭、回到前台后是否自动恢复。
   - **状态**：换钥与事件流重开逻辑已由 `tests/test_net_relay.mjs` 覆盖；长时挂机与移动端后台节流待后续压测 / 真机验证。
7. **电脑端界面**：确认请求列表要显示设备名与校验码；手机端文案（`web/src/remote/copy.js`）与电脑端文案对齐；电脑端「生成手机配对二维码」的入口名称确定后，同步修改 `copy.js` 里的 `needPairingBody`。
   - **状态**：由 M2-3 电脑端界面完成后统一对齐文案（API 层 `GET /api/remote/pairing/requests` 已返回 `device_name` 与 `verification_code` 并经 M3-4 E2E 验证）。
8. **配对后的同连接握手**：规范 5.2 允许配对成功后在同一连接上直接握手；外壳目前关闭配对连接、再开一条新连接握手（多一次往返，agent 侧等待 HELLO 的 20 秒计时会超时结束那条连接，无害）。需要时可改为复用。
   - **状态**：保持当前行为（M3-4 自动化 E2E 中已验证关闭配对连接后重开握手快速稳定，无副作用）。
9. 真机检查清单（第 6 节）逐项过一遍，结论回写本文与规范 17 节。
   - **状态**：待主人用物理真机按第 6 节清单手工核对后回写。

### 7.1 一键运行本地自动化联调与外壳预览

在仓库根目录执行（均走隔离测试夹具，不触碰真实用户数据与生产端口，也不启动系统浏览器）：

```bash
# 1. 常规全量测试（使用内建同协议环回中继，零外部仓库依赖）
make test

# 2. 接入本地只读 TataiRelay 仓库的完整三方端到端联调（含真实 Board + RelayService + TataiRelay + 真实构建外壳）
.venv/bin/python tests/harness/isolate.py --env TATAI_RELAY_REPO=/Users/jingang/cdProjects/TataiRelay all

# 3. 仅运行远程访问 E2E 套件（Python + Node 真实外壳）
.venv/bin/python tests/harness/isolate.py --env TATAI_RELAY_REPO=/Users/jingang/cdProjects/TataiRelay py tests.test_relay_connector tests.test_remote_e2e
.venv/bin/python tests/harness/isolate.py --env TATAI_RELAY_REPO=/Users/jingang/cdProjects/TataiRelay js tests/test_relay_shell_e2e.mjs

# 4. 构建静态外壳产物并核对校验和（产物在 build/shell/，可部署到前置 nginx 或本机只读静态预览）
make build-shell
(cd build/shell && shasum -a 256 -c SHA256SUMS)
```
