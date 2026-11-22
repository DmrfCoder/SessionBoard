# 看板前端（web/）

看板页面 `assets/dashboard.html` 由本目录的源码构建而来，构建产物提交入库，服务端（`scripts/server.py`）和安装器照旧读取这一个文件。架构决定见 `docs/execution/decisions.md` 的 D4。

## 目录结构

```
web/
  build.mjs                构建脚本：web/src → assets/dashboard.html
  src/
    index.html             页面骨架；样式、模块、旧脚本的位置用占位符标出
    manifest.json          拼接清单：modules（模块入口）、styles、legacy 的文件顺序
    styles/*.css           样式表，按页面区域分成 16 个文件，按清单顺序拼接（层叠顺序即清单顺序）
    legacy/*.js            旧脚本，按功能分成 47 个文件，按清单顺序拼成一个经典脚本，共用一个作用域
    bridge.js              模块打包入口：建立全局桥接对象 Tatai
    net/                   传输层（ES 模块）：接口与外观 transport.js、直连实现 direct.js
    relay/                 中继协议核心（ES 模块，M3-1）；目前不并入页面
  tools/
    assemble.cjs           拼装页面（构建、核对工具、测试辅助共用；不依赖 node_modules）
    verify-split.mjs       核对工具：证明构建出的页面与拆分前等价
    lib/html.mjs           找出页面里的 <style>/<script>
    lib/css.mjs            CSS 分词与规则比对
```

相关的测试与辅助：`tests/harness/frontend.cjs`（测试按文件名加载源码）、`tests/test_net.mjs`（传输层）、`tests/test_verify_split.mjs`（核对工具）、`tests/test_web_build.mjs`（产物与源码一致）。

## 构建与核对

```sh
make web-deps      # npm ci：安装锁定版本的开发依赖（esbuild、acorn）到 node_modules
make build         # 重新构建 assets/dashboard.html
make build-check   # 重新构建到临时位置，与入库的产物逐字节比较；不一致即失败
make verify-split  # 用核对工具比较 assets/dashboard.html 与 tatai-v1 上拆分前的页面
```

- 构建只依赖源码和锁定版本的 esbuild，没有时间戳和绝对路径，同样的输入得到逐字节相同的输出。
- 不压缩。旧脚本共用一个作用域，不能改名；不压缩的页面在浏览器开发者工具里和 diff 里都可读。产物比拆分前大 7.5%（185,925 → 199,837 字节；模块包约 2.4 KB，其余是换行、缩进和文件头注释）。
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
- 第二种实现（中继的端到端加密传输，M3-4）实现同样的方法，再用 `Tatai.net.use(...)` 切换。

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
- 新的后端访问一律经过 `Tatai.net`，不要直接调用 `window.fetch`、`EventSource`，也不要直接把看板地址赋给 `src`/`href`。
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
