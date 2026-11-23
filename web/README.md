# 看板前端（web/）

看板页面 `assets/dashboard.html` 由本目录的源码构建而来，构建产物提交入库，服务端（`scripts/server.py`）和安装器照旧读取这一个文件。同一套源码还能构建出由中继域名下发的「网页外壳」（`make build-shell`，见下文和 `docs/design/relay-web-shell.md`）。架构决定见 `docs/execution/decisions.md` 的 D4、D6。

## 目录结构

```
web/
  build.mjs                构建脚本：web/src → assets/dashboard.html；--shell 时 → build/shell/（中继外壳）
  src/
    index.html             页面骨架；样式、模块、旧脚本的位置用占位符标出（两种产物共用）
    manifest.json          拼接清单：modules（本机页面的模块入口）、shell（外壳的模块入口与额外样式）、styles、legacy
    styles/*.css           样式表，按页面区域分成 10 个文件，按清单顺序拼接（层叠顺序即清单顺序）
    legacy/*.js            旧脚本，按功能分成 54 个文件，按清单顺序拼成一个经典脚本，共用一个作用域
    capabilities.js        后端能力探测（console / approvals / pin），在 SessionBoard 旧后端上自动降级
    bridge.js              本机页面的模块入口：Tatai.net 用直连传输
    shell.js               外壳的模块入口：Tatai.net 用中继传输，加配对页、说明页、状态条
    net/                   传输层（ES 模块）
      transport.js           接口说明与外观 createNet
      direct.js              直连实现
      relay.js               中继实现（请求、上传、事件流、图片的入口）
      response.js            与 fetch 的 Response / Headers 兼容的对象
      events.js              与 EventSource 兼容的事件流（加密流上自己解析）
      sse.js                 text/event-stream 解析器
      streams.js             每个会话的并发流上限（ACCEPT.max_streams）
      images.js              图片缓存：blob: 地址、去重、上限与释放
    approvals/             统一审批卡与输入区权限档位组件（ES 模块，本机与外壳共用）
      constants.js           词表、倒计时格式化、远程上限/重启作废判定、diff 分行
      api.js                 经 Tatai.net 访问 /api/approvals 与 /api/permissions
      cards.js               审批卡渲染与交互（严格 CSP 纯文本 DOM）
      permissions-ui.js      输入区权限胶囊、本会话覆盖选择器与 Turbo 首次风险确认
      index.js               外观 createApprovals，挂到 Tatai.approvals
    remote/                外壳的设备端（ES 模块，只进外壳）
      link.js                一条 client link：WebSocket ↔ RelayClient
      connection.js          RelayConnection：连接、重连与退避、状态
      records.js             配对记录：可用性检查、选哪台电脑
      store.js               密钥存储：IndexedDB，打不开时退回内存
      pairing.js             配对页逻辑层：片段解析、设备名、状态机、结局文案选择
      status.js              状态条逻辑层
      copy.js                外壳的全部中文文案
      dom.js、pages.js、status-bar.js  上面几项的 DOM 部分
      shell.css              外壳自己的样式（不进本机页面）
    relay/                 中继协议核心（ES 模块，M3-1）；只进外壳
  tools/
    assemble.cjs           拼装页面（构建、核对工具、测试辅助共用；不依赖 node_modules）
    verify-split.mjs       核对工具：证明构建出的页面与拆分前等价
    lib/html.mjs           找出页面里的 <style>/<script>
    lib/css.mjs            CSS 分词与规则比对
```

相关的测试与辅助：`tests/harness/frontend.cjs`（测试按文件名加载源码）、`tests/test_net.mjs`（传输层与直连实现）、`tests/test_net_relay.mjs`（中继传输、连接管理与配对结局，对端是 Python agent 核心）、`tests/test_relay_shell.mjs`（外壳各逻辑层）、`tests/test_web_shell.mjs`（外壳构建与 CSP）、`tests/test_verify_split.mjs`（核对工具）、`tests/test_web_build.mjs`（产物与源码一致）。

## 构建与核对

```sh
make web-deps      # npm ci：安装锁定版本的开发依赖（esbuild、acorn）到 node_modules
make build         # 重新构建 assets/dashboard.html（若存在兄弟仓库 ../SessionBoard/assets/，同时同步生成 ../SessionBoard/assets/dashboard.html）
make build-check   # 重新构建到临时位置，与入库的产物逐字节比较；不一致即失败
make build-shell   # 构建中继网页外壳到 build/shell（不入库；可用 SHELL_OUT=目录 改位置）
make verify-split  # 用核对工具比较 assets/dashboard.html 与 tatai-v1 上拆分前的页面
```

### 两种产物与运行模式

页面用哪种传输**在构建时决定**，不在运行时猜：

| 产物 | 模块入口 | 传输 | 谁下发 |
|---|---|---|---|
| `assets/dashboard.html`（单文件，入库） | `bridge.js` | 直连 | 本机服务、远程网关 |
| `build/shell/`（多文件，不入库） | `shell.js` | 中继（端到端加密） | 中继域名前面的 Web 服务器 |

- 本机页面的模块包里没有中继协议核心、中继传输和配对页的任何代码（`tests/test_web_shell.mjs` 检查包里不出现 `RelayClient`、`/v1/client` 等），所以本机服务下发的页面**只能**直连，任何页面标记、域名或查询参数都改变不了这一点。不并入的理由：体积（中继部分约 170 KB 未压缩，本机页面用不到）和攻击面（本机页面里不存在能把请求转到别处的代码）。
- 外壳总是中继模式；`Tatai.relay.mode === 'relay'`、`Tatai.net.transport.name === 'relay'`。中继端点就是下发外壳的同一个源：`wss://<当前主机>/v1/client`（规范 9.1、16.2 要求外壳独占该源）。
- 外壳的构建要求见规范 16.10：没有内联脚本和内联样式，CSP 见 `make build-shell` 输出的 `csp.txt`。`index.html` 以带内容哈希的文件名和 `integrity="sha256-…"` 引用样式表、两个第三方脚本、模块包和旧脚本（旧脚本仍是**一个**经典脚本，与本机页面内联的那段逐字节相同）；`SHA256SUMS`、`files.json` 是供公布的文件清单。构建是确定性的。详细说明、哈希公布和真机检查清单见 `docs/design/relay-web-shell.md`。

- 构建只依赖源码和锁定版本的 esbuild，没有时间戳和绝对路径，同样的输入得到逐字节相同的输出。
- 不压缩。旧脚本共用一个作用域，不能改名；不压缩的页面在浏览器开发者工具里和 diff 里都可读。产物比拆分前大 7.5%（185,925 → 199,837 字节；模块包约 2.4 KB，其余是换行、缩进和文件头注释）。外壳也不压缩，便于对照源码核对公布的哈希。
- 模块由 esbuild 打成一个 IIFE（目标 `es2020`，不新于旧脚本已用到的语法），放在一个内联 `<script>` 里，位置在第三方脚本之后、旧脚本之前。旧脚本拼成**一个**经典 `<script>`：拆成多个 `<script>` 会改变函数提升和出错时的行为。
- `make test` 不联网、不执行 npm。`node_modules` 不存在时，需要 esbuild 或 acorn 的用例跳过并在用例名后写明原因（直接运行 `node tests/test_x.mjs` 可以看到）；`tests/test_web_build.mjs` 里不需要 esbuild 的部分仍会检查「除模块包外，产物与源码一致」。
- 合并时 `assets/dashboard.html` 冲突，一律以重新构建为准：解决源码冲突后 `make build`。

### 核对工具 verify-split.mjs

```sh
node web/tools/verify-split.mjs                         # 默认：git tatai-v1:assets/dashboard.html 对 assets/dashboard.html
node web/tools/verify-split.mjs --before old.html --after new.html
node web/tools/verify-split.mjs --before-ref <版本> --src <源码目录>
```

退出码 0 表示等价，1 表示不等价（逐条列出差异），2 表示无法核对。判定规则：

1. **脚本**。拆分前页面唯一的内联脚本，与构建页面的最后一个内联脚本（旧脚本）比较，都按经典脚本用 acorn 解析。顶层语句分两类：
   - 函数声明会被提升，位置不影响语义：两边的函数名集合必须相同、同一边不得重名、每个函数的语法树完全相同；
   - 其余所有顶层语句（`let`/`const`/`class` 声明、表达式、事件绑定、启动调用、`try` 块，乃至单独的 `;`）：语法树完全相同，相对顺序完全一致。

   语法树比较除源码位置（`start`/`end`/`loc`）外的全部属性，所以标识符、运算符、字面量（包括写法 `raw`，如 `300000` 和 `3e5` 也算不同）和结构的任何变化都算差异；空白、换行、注释和多余的括号不算。另外，拆分前的每一条注释都必须还在（允许新增注释）。
2. **样式**。两边的 `<style>` 经同一个分词器（`lib/css.mjs`）处理：去掉注释，空白串归一成一个空格，并去掉 `{`、`}`、`;` 两侧和首尾的空白（这些位置的空白在 CSS 里没有意义；其他位置的空白保留，所以后代选择器 `a b` 与 `ab` 不同）。归一后的记号序列必须完全相同；规则逐条比对，缺失、新增、改动、调换的规则都会报出。注释同样必须保留。
3. **页面**。把 `<style>` 和内联 `<script>` 的内容换成占位符后，两个页面必须逐字节相同；这涵盖全部标记和外链脚本标签。

每条差异都给出拆分前页面的行列号，以及构建页面的行列号；构建页面正是由 `--src` 的源码拼成时，还给出源文件和行号（如 `legacy/boot.js:16`）。

阶段 4（传输层）之后，`make verify-split` 预期报告不等价：它列出的正是传输层改动的那几个函数和语句，以及多出来的模块脚本。拆分本身的等价性在 tag `m1-6-split` 上核对。

## 旧代码与新模块的边界

- **旧代码**（`src/legacy/`）是经典脚本，不是模块：没有 `import`/`export`，所有文件共用一个顶层作用域，函数和变量互相直接引用。文件只是为了分工和减少冲突，清单顺序就是它们在页面里的顺序。
- **新代码**一律是 `src/` 下的 ES 模块，由 `bridge.js` 汇总、esbuild 打包。模块之间用 `import`，不能直接读写旧代码的顶层变量。
- 两边只通过全局桥接对象 **`Tatai`** 互相调用。模块包先于旧脚本执行，所以旧代码在任何时候都可以用 `Tatai.xxx`；模块要调用旧代码时，由旧代码在自己的某个 `*-bindings.js` 里把函数挂上去（例如 `Tatai.legacy={showTask}`），模块只在运行时（事件回调里）读取，不要在模块加载时读取。

目前 `Tatai` 上只有：

| 名字 | 内容 |
|---|---|
| `Tatai.net` | 传输层外观（`src/net/transport.js` 的 `createNet`）：`request`、`upload`、`canStream`、`events`、`image`，以及 `use(transport)` 切换实现、`transport` 读取当前实现 |
| `Tatai.i18n` | 前端文案资源化（`src/i18n/index.js`、`src/i18n/zh-CN.js`）：`locale`、`messages`、`locales`、`t(key, vars, fallback)`、`has(key)`、`setLocale(locale)` |
| `Tatai.approvals` | 统一审批卡与输入区权限档位控制（`src/approvals/index.js` 的 `createApprovals`）：票据拉取/按需详情补全/提交/倒计时、输入区权限胶囊与按会话覆盖（本机页面与中继外壳共用） |
| `Tatai.capabilities` | 后端能力探测（`src/capabilities.js` 的 `createCapabilities`）：根据 `/api/admin/health`、`/api/permissions` 和 `/api/sessions` 探测 `console`/`approvals`/`pin`，使同一份构建产物兼容 `SessionBoard` 旧后端 |
| `Tatai.relay` | 只在外壳里有：`{mode: 'relay', connection}`，`connection` 是 `src/remote/connection.js` 的 `RelayConnection`（`status`、`subscribe()`） |

### 传输层

页面对后端的一切访问都经过 `Tatai.net`。旧代码里的用法：

| 用途 | 旧代码 | 直连实现做的事 |
|---|---|---|
| 请求 | `fetch(path, init)`（`legacy/fetch.js` 里的包装，转给 `Tatai.net.request`） | `fetch(基路径 + path, init)` |
| 上传 | `Tatai.net.upload(path, file, type)` | `fetch(基路径 + path, {method:'POST', headers:{'Content-Type':type}, body:file})` |
| 事件流 | `Tatai.net.canStream()`、`Tatai.net.events('/api/events')` | 浏览器的 `EventSource`，地址同上 |
| 图片地址 | `Tatai.net.image(path, url => img.src = url)` | 立即回调看板地址 |

接口细节写在 `src/net/transport.js` 的注释里。要点：

- **图片地址是异步形态**：调用方传回调、得到 Promise，不假设调用返回时地址已经就绪。直连实现能立即给出地址，回调在 `image()` 返回前就执行，所以赋值时机和以前完全一样；中继实现可以先取字节再给 `blob:` 地址。非看板路径（例如回复里的 https 图片）原样返回。
- **事件流沿用 `EventSource` 语义**：`onopen`/`onmessage`/`onerror`、`readyState`、`close()`。断开时触发 `onerror`；`readyState` 为 0（CONNECTING）表示实现正在自己重连，连上后再次触发 `onopen`；为 2（CLOSED）表示放弃，需要重新调用 `events()`。
- **基路径**：远程网关在子路径下提供页面时，会在 `<head>` 里插入 `<meta name="board-base-path">`。直连实现读它，给看板路径（`/api/`、`/assets/`、`/tasks/`、`/?…`）加前缀，规则与旧代码的 `boardPath()` 相同（`tests/test_net.mjs` 保证两者一致）。页面内导航（任务链接、`history` 地址）仍用旧代码的 `boardPath()`，它们不是对后端的访问。
- 第二种实现是中继传输（`src/net/relay.js`，M3-4a），由外壳入口 `shell.js` 在旧脚本运行之前装好，见下一节。

### 中继传输

`createRelayTransport({connection})` 实现与直连相同的五个方法，全部走 `RelayConnection` 维护的端到端加密会话（`src/remote/connection.js`；协议见 `docs/design/relay-protocol.md`）。

**旧代码实际用到的成员**（逐个查过 `src/legacy/` 的全部调用点）与对应测试：

| 对象 | 旧代码用到的 | 另外实现的 | 测试 |
|---|---|---|---|
| `request()` 的参数 | `method`、`headers`（普通对象）、`body`（字符串）、`cache`、`signal` | `headers` 也可以是 `Headers`/`Map`/数组；`body` 也可以是 `Blob`/字节 | `test_net_relay.mjs`「requests carry only the whitelisted headers…」 |
| `Response` | `ok`、`status`、`text()`、`json()` | `statusText`、`headers.get()/has()/forEach()/entries()`（不分大小写）、`blob()`、`arrayBuffer()`、`body`（ReadableStream）、`bodyUsed`、`url`、`redirected`、`type` | 「Response members the page uses, and the usual rest」 |
| 取消 | `AbortController.abort()`（`fetchBoardJson` 的时限、`sync.js` 的取消） | 响应头之前、读响应体期间、调用前已取消三种情况；拒绝原因沿用 `signal.reason` | 「AbortSignal: before the head…」 |
| `EventSource` | `onmessage`（`e.data`）、`onerror`、`readyState`（判断 `=== 2`）、`close()` | `onopen`、`addEventListener()`（具名事件）、`url`、`withCredentials`、`CONNECTING/OPEN/CLOSED` 常量、`lastEventId` | 「event stream: EventSource members…」「rekey…」「computer offline…」「revocation…」 |

要点：

- **请求头只发白名单**（`accept`、`content-type`、`last-event-id`，规范 8.1）。其他头（`Cookie`、`Authorization`、`X-Board-Token` 等）静默丢弃；`cache`、`credentials` 在加密通道里没有意义，忽略。字符串请求体没有 `content-type` 时补 `text/plain;charset=UTF-8`，`Blob` 补它自己的类型，与 `fetch` 一致。
- **响应在响应头到达时返回**，响应体随即在后台读完：页面经常对失败的请求不读响应体，不读也必须释放流和流量控制额度，否则 32 个并发流很快耗尽。并发流超过电脑宣布的 `max_streams` 时排队等待（`src/net/streams.js`）。
- **网络错误与 `fetch` 一致**：拒绝为 `TypeError('Failed to fetch')`（`cause` 里是原因）。连接正在建立时请求最多等 15 秒；最近一次失败是「电脑不在线」「中继不可达」「连接太多」「额度用完」「版本过旧」之一时立即失败，不让页面空等；设备被撤销、密钥丢失、未配对时永远立即失败。
- **上传**：`Blob` 以 256 KiB 一片读出，只在该流待发字节低于 1 MiB 时继续读（协议核心 `client.js`，规范 8.3），8 MiB 的文件不会在内存里整份出现两次。
- **事件流**：`GET` 加 `accept: text/event-stream`，在加密流上用 `src/net/sse.js` 解析（CRLF/CR/LF、注释、`id`、`retry`、具名事件，按 HTML 标准）。流结束（本机服务每 300 秒结束一次）、出错或会话重建（换钥、网络切换、电脑重连）时触发 `error`、`readyState` 回到 0，等 `retry` 指定的时间后在新会话上自动重开，并带上 `last-event-id`；响应不是 200 的 `text/event-stream`，或连接已终止（被撤销、密钥丢失、未配对）时 `readyState` 变 2 并触发一次 `error`，与浏览器的 `EventSource` 相同。
- **图片**（`src/net/images.js`）：`/api/` 下的图片经加密通道取字节，生成 `blob:` 地址；同一路径只取一次，已取到的地址同步返回（重新渲染列表不闪烁）。`data:`、`blob:` 原样返回；其他地址（回复 Markdown 里的 `https://` 图片、相对路径）**不发请求**，与取图失败一样给一张空图片，`<img>` 照常触发 `error`（宿主图标据此回退到内置 SVG，与直连时 404 的表现一致）。文档里仍显示的地址不释放；不再显示的在缓存超过上限（160 张或 48 MiB）时按最近最少使用释放，或在 2 分钟没有被引用后释放；节点移除会触发检查，离开页面（`pagehide`）时全部 `revokeObjectURL`。
- 传输层接口本身没有改动：图片的释放由中继实现自己观察文档完成，旧代码不需要调用任何释放方法。

### 外壳的设备端（`src/remote/`、`src/shell.js`）

- **运行流程**：`shell.js` 先同步装好 `Tatai.net`（中继传输）。地址是 `/pair` 时读出片段并立刻 `history.replaceState` 抹掉，进入配对页；否则读 IndexedDB 里的配对记录，选出要显示的电脑（`localStorage` 记住上次的选择，否则取最近配对的）连接，并在侧栏和顶部显示状态。没有配对记录时显示「需要先在电脑上扫码配对」说明页；设备被撤销或密钥丢失时删掉本地记录并引导重新扫码。
- **配对页**：逻辑在 `pairing.js`（片段解析按规范 5.1、默认设备名「机型 · 浏览器」、状态机 `ready → connecting → confirm → success/failed`、每种结局的中文提示和「同一二维码是否还值得重试」），DOM 在 `pages.js`。用户点「开始配对」后才打开中继连接（规范 14 节：中继对未就绪连接只等 30 秒）。等待确认时显示 6 位校验码和剩余时间，并约每秒驱动一次 `tick()` 发信封层保活。成功后申请持久化存储（规范 17.1），浏览器拒绝时提示「添加到主屏幕」；随后原地进入看板，不刷新页面。
- **多台电脑**：每台电脑一条记录（各自的设备密钥）。状态条的下拉里可以切换电脑、在本机移除某台电脑的配对（电脑上的设备记录要在电脑上移除）。
- **文案**：外壳的全部中文文案在 `copy.js`，逻辑层只引用它，便于统一修改和测试。

## 新增一个模块

1. 在 `src/<名字>/` 下写 ES 模块（入口建议 `index.js`），只用浏览器标准 API，不引入运行时依赖。
2. 在 `src/bridge.js` 里 `import`，挂到 `Tatai` 上自己的命名空间（例如 `Tatai.settings`），并在上面的表里补一行。
3. 测试写成 `tests/test_<名字>.mjs`（`node:test`），直接 `import` 模块源码；需要 DOM 的部分用假对象。
4. `make build`，把 `assets/dashboard.html` 一起提交。

## 给旧代码加功能或改功能

- 改函数：直接改它所在的文件（按功能命名，例如任务列表在 `task-list.js`、追问发送在 `followups.js`）。函数声明会被提升，放在哪个文件、什么位置都不影响执行。
- 有副作用的顶层语句（事件绑定、启动调用）放在 `*-bindings.js` 或 `boot.js`，不要和函数定义混在同一个文件里：测试要能只加载函数定义。新的顶层 `let`/`const` 放在用到它的功能的状态文件（`state.js` 或对应文件开头）里，注意它们执行的先后就是清单顺序。
- 新文件：加进 `src/manifest.json` 的 `legacy` 列表，位置决定它的顶层语句在页面里的执行先后。
- 不要用旧代码里已有的顶层名字声明新东西（共用一个作用域，`let`/`const` 重名是语法错误，函数重名会互相覆盖）。脚本里不能出现 `</script`、`<script`、`<!--`（构建会拒绝）。
- 新的后端访问一律经过 `Tatai.net`，不要直接调用 `window.fetch`、`EventSource`，也不要直接把看板地址赋给 `src`/`href`；把含图片的 HTML 插入页面时，先去掉 `src` 再由 `Tatai.net.image()` 赋值（参考 `markdown.js`），否则浏览器会在插入的瞬间直接请求原地址。
- 外壳有严格的 CSP：不要写内联事件属性（`onclick=`）、`style` 属性字符串（`setAttribute('style',…)`、`innerHTML` 里的 `style=`）、`eval`/`new Function`/字符串形式的 `setTimeout`。通过 CSSOM 设置样式（`el.style.height=…`、`style.setProperty()`）不受影响。`tests/test_web_shell.mjs` 会检查。
- 现有代码是紧凑写法：每条语句一行、块按层缩进，语句内部不加空格。这是为了让拆分与原页面能机械比对，也因为一些测试直接匹配源码文本（例如 `indexedDB.open('session-board-conversations',5)`，`sync.js` 里有两处为此特意留在同一行）。新写的代码可以用正常的格式，改已有代码时注意别破坏这些被测试匹配的片段。
- 改完 `make build`，把产物和源码一起提交；`make build-check` 是交付门槛之一。

## 测试怎么加载源码

前端测试不再从 `assets/dashboard.html` 里截取字符串，而是通过 `tests/harness/frontend.cjs` 按文件名加载：

```js
const {legacy, page} = require('./harness/frontend.cjs');
vm.createContext(scope);
vm.runInContext(legacy('api.js', 'outbox.js'), scope);  // src/legacy 下的文件，按清单顺序拼接
assert.match(page(), /id="question-panel"/);            // 由源码拼成的整页（不含模块包）
```

- `legacy(...files)` 不管参数顺序，总按清单顺序拼接，所以顶层语句的相对顺序与页面一致；文件名不在清单里会报错。
- 选文件时只加载需要的：函数文件可以多加（多出的函数声明无害，但不要盖掉测试自己提供的同名桩）；带顶层语句的文件（`state.js`、`*-bindings.js`、`boot.js` 等）只在测试确实需要那些语句时加载。
- 模块包不在测试的 vm 里运行。`legacy()` 返回的代码开头带一段传输层替身（`NET_DOUBLE`）：作用域里没有 `Tatai` 时，它把 `Tatai.net` 的调用转回测试已经提供的 `fetch`、`EventSource`、`boardPath` 桩——这正是阶段 4 之前旧代码直接使用的名字，所以现有测试的桩和断言都不用改。要测真实的传输层，在作用域里先放一个 `Tatai`（见 `tests/test_net.mjs`）。
- 新测试写成 `tests/*.cjs` 或 `tests/*.mjs`，`make test-js` 会自动发现。依赖 `node_modules` 的用例在缺依赖时用 `{skip: '原因'}` 跳过。
