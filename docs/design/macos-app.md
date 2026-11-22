# 菜单栏应用设计（M4-5a）

> 任务 M4-5a　｜　日期 2026-11-22　｜　基线 `tatai-v1` @ `2ff7d19`
>
> 范围：把「命令行脚本安装 + launchd 常驻 + 系统 Python」换成「签名的菜单栏应用 + 内置 Python 运行时」的设计，以及 `macos/` 下可构建、可测试、能在开发模式下守护后台服务的骨架。正式接入安装流程、内置运行时、签名公证、自动更新是后续任务（第 10 节）。
>
> 依据：`docs/product-release-plan.md` 4.1、4.2、5.7 节；`docs/execution/decisions.md` D1、D2、D5、D11；现有实现 `scripts/service_control.py`、`service_runtime.py`、`project_install.py`、`project_lifecycle.py`、`tunnel_control.py` 与各插件的钩子客户端。
>
> 标注约定：**未验证** 表示依据是文档、经验或推理，没有在本机实测；「需要谁定」写在条目里。

## 0. 结论摘要

1. **进程模型**：应用是后台服务的父进程，自己守护它（健康检查、指数退避重启、崩溃循环熔断），不再用 launchd 常驻服务。开机自启只注册**应用本身**为登录项（`SMAppService.mainApp`），最低系统 **macOS 13**。退出应用即停止服务。
2. **运行时布局**：应用包只是分发载体。首次启动和每次更新后，应用把包里的服务代码和 Python 运行时**安装到数据目录下的不可变版本目录**，服务和钩子都从那里运行，`runtime-location.json` 永远不指向应用包内。这样现有的「不可变运行时 + 回滚」机制和钩子客户端的校验原样保留，应用被移动、更新、删除时钩子也不会指向不存在的路径。
3. **钩子不能再依赖 `python3`**：现在所有钩子命令都写 `python3 -B ...`，在没有装命令行工具的 Mac 上这是一个会弹「安装开发者工具」对话框的占位程序。必须换成随插件分发的 `/bin/sh` 小脚本，由它找到数据目录里登记的解释器，找不到就静默退出 0。这是发布前的硬性前置条件。
4. **钩子不能再自己拉起服务**：`service_control.ensure_server` 在没有 LaunchAgent 时会用宿主的 `python3` 起一个独立服务。应用形态下这会和应用守护的服务抢端口，也会让「暂停」「退出」失效。需要在数据目录放一个「服务归应用管理」的标记，`ensure_server` 见到它就只检查、不启动。
5. **内置 Python**：用 python-build-standalone 的 `install_only_stripped` 发行版，3.12，两种架构各一份再用 `lipo` 合成通用包；第三方依赖用官方 `universal2` 轮子在构建时装进 `site-packages`。整包估计 45–70 MB（**未验证**）。
6. **骨架已实现**：`macos/` 下的 Swift 包，库 `TataiKit`（66 个测试）加一个很薄的 AppKit 可执行目标；开发模式一条命令 `macos/scripts/run-dev.sh` 可跑；`macos/scripts/build-app.sh` 产出未签名 `.app`。

## 1. 进程模型

### 1.1 现在的做法（要替代的东西）

| 职责 | 现在由谁做 | 代码 |
|---|---|---|
| 常驻与崩溃重启 | launchd：`RunAtLoad`、`KeepAlive`、`ThrottleInterval 5` | `project_install.migrate_service` 写的 plist |
| 开机自启 | 同一个 LaunchAgent（`com.codex.session-board-ui`） | 同上 |
| 启动命令与环境 | plist 的 `ProgramArguments=[sys.executable, <release>/scripts/server.py]`、`EnvironmentVariables`（`PATH` 取自安装时的终端、`BOARD_DATA_DIR`、`PLUGIN_DATA`、`PYTHONDONTWRITEBYTECODE`） | 同上 |
| 身份核验 | `/health?scope=runtime` 的 `service`、`runtime.root`、`runtime.version`、`runtime.data_dir`、`pid`，与 `lsof` 看到的监听进程、`ps` 看到的命令行、launchd 记录的 PID 三方一致 | `service_control._ready`、`_health_pid`、`_verified_listener` |
| 替换与回滚 | 空闲检查（`native-receipts` 里没有在途请求）→ `bootout` → 改 plist → `bootstrap` → 等健康；失败按报告目录回滚 | `service_control.restart`、`project_install.migrate_service`、`rollback_runtime` |
| 钩子侧兜底 | 钩子每次调用 `ensure_server`：有 plist 时 `kickstart`；**没有 plist 时用 `sys.executable` 起一个独立服务** | `service_control.ensure_server`，被 `hook.py`、`claude_hook.py`、`antigravity_hook.py`、`antigravity_app_sidecar.py` 调用 |
| 远程隧道 | 另一个 LaunchAgent `com.codex.session-board-tunnel` | `tunnel_control.py` |
| 卸载 | 写 `service-disabled.json`、`bootout`、删 plist、卸各宿主插件，保留数据 | `project_lifecycle.uninstall` |

### 1.2 新的关系：应用是服务的父进程

- 应用启动后把 `scripts/server.py` 作为**子进程**运行，自己负责守护。选择子进程而不是「应用包里带一个 `SMAppService.agent` 的 LaunchAgent」，原因：
  - 「暂停」「退出」「重试」「正在重启」都要应用实时知道并控制服务状态；由 launchd 管时应用只能间接查询，还要处理 launchd 的节流和 `bootout` 竞态（`migrate_service` 里专门有一段等 launchd 注销的循环）。
  - 不往 `~/Library/LaunchAgents` 写任何东西，卸载就是删应用加一次清理，不会留下孤儿 launchd 项。
  - `SMAppService.agent` 的 plist 必须放在包内并用 `BundleProgram` 指向包内路径，正好撞上第 2 节说的「运行时不能指向包内」。
- 启动命令严格是 `[<解释器>, <版本目录>/scripts/server.py]` 两个参数。这是 `service_control._python_server_command` 接受的唯一形状：钩子核验监听进程时要求命令行恰好两段、第一段名字是 `python…`、第二段是 `<root>/scripts/server.py`。骨架里 `ServiceCommand.make` 按此拼装，并有测试固定。
- 环境变量：从应用继承的环境出发，去掉 `agent-rules.md` 第 3 节列出的那些看板与宿主注入的变量、所有 `PYTHON*`（防止 `PYTHONPATH`/`PYTHONHOME` 劫持内置运行时）和 `TATAI_DEV_*`；再设 `BOARD_DATA_DIR`、`PLUGIN_DATA`、`BOARD_PORT`、`PYTHONDONTWRITEBYTECODE=1`、`PYTHONUNBUFFERED=1`。
- **`PATH` 是个真问题**：从 Finder 或登录项启动的应用只拿到 `/usr/bin:/bin:/usr/sbin:/sbin`，而服务要找 `codex`、`claude`、`agy`、`node`。现在的 LaunchAgent 是把安装时终端里的 `PATH` 抄进 plist。骨架的做法是在继承的 `PATH` 后面补上 `/opt/homebrew/bin`、`/usr/local/bin`、`~/.local/bin`。这不够：用 `nvm`、`volta`、`asdf` 装的 CLI 不在这些目录。建议 M4-5 采用「宿主适配层自己探测 CLI 的绝对路径」（M1-4 本来就要做版本探测），而不是去执行用户的登录 shell 读 `PATH`（慢、可能有副作用）。**需要调度者定**。
- 标准输出和错误追加到数据目录的 `server.log`（权限 0600），与现在相同。

### 1.3 守护策略（骨架已实现，`ServiceSupervisor`）

状态：`idle → probing → starting → running`，以及 `backingOff`、`stopping`、`paused`、`stopped`、`failed`。由定时的 `tick()` 驱动，每次看一眼子进程和一次 `/health?scope=runtime`。

| 环节 | 规则 | 默认值 |
|---|---|---|
| 启动前探测 | 先问 `/health`：是本配置的服务（`service`、`runtime.root`、`runtime.data_dir` 都对得上）就**接管**它；有别的东西在端口上就报「端口被占用」，**绝不替换**；没人应答才启动 | — |
| 启动超时 | 启动后 `/health` 必须报出这个子进程的 PID | 30 秒，超时 `SIGKILL` 后按崩溃处理 |
| 运行中探活 | 定期探测；连续失败达到阈值就当作卡死，先 `SIGTERM` 再按崩溃处理 | 每 5 秒；连续 3 次 |
| 崩溃重启 | 指数退避 | 1、2、4、8、16、32、60 秒封顶 |
| 退避清零 | 健康运行满一段时间后，下一次崩溃从 1 秒重新算 | 60 秒 |
| 崩溃循环熔断 | 时间窗内退出次数达到上限就停止重启，菜单显示错误和「重试」 | 300 秒内 5 次 |
| 优雅停止 | `SIGTERM`，宽限期后 `SIGKILL` | 5 秒 |
| 别人抢先 | 启动中发现 `/health` 报的是另一个属于本配置的 PID（例如被钩子拉起的），终止自己的子进程，接管那一个 | — |

- **应用退出时服务怎么办：一起停**。骨架的「退出」先停服务（最多等 8 秒）再退出。理由：「退出」和「暂停」对用户都应当是「看板不再工作」，心智模型简单；服务离开应用单独跑，用户就没有地方看到它、也关不掉它。代价：退出会打断正在执行的看板回合（见 1.5）。**需要主人定**：是否改成「退出只关菜单，服务继续」。
- **应用崩溃时服务怎么办：继续跑，下次接管**。父进程被 `SIGKILL` 时子进程不会被连带杀掉，服务成为孤儿继续工作；应用再次启动时探测到它属于本配置，直接接管（已实测，见附录 B）。应用自己没有人重启，这是有意的：登录项只在登录时启动应用；应用崩溃应当很少见，而崩溃后服务仍在跑、钩子仍正常。
- **暂停**：停服务，记住暂停状态（骨架只在内存里，M4-5 要持久化到数据目录，见 2.4 的 `service-owner.json`），钩子见到暂停标记直接放行。恢复即重新探测和启动。

### 1.4 单实例

- 以**数据目录**为单位：应用启动时在数据目录里对 `menubar.lock` 加 `flock(LOCK_EX|LOCK_NB)`，拿不到就说明另一份应用在管这个数据目录，打包模式下顺手打开看板网页，然后退出。`flock` 随进程消失自动释放，崩溃不会留下死锁；文件里写持锁 PID 只是为了诊断。
- 为什么不用「同一 bundle id 只能开一个」：开发模式和正式安装应当能同时存在（数据目录、端口都不同），而两份应用管同一个数据目录才是真正要防的。打包后 LaunchServices 本身也会把重复打开同一个 `.app` 合并成激活已有实例，这是额外的一层。
- 服务这一层另有保证：端口只有一个监听者；探测时只接管本配置的服务，别的一律不碰。

### 1.5 正在执行的回合

看板发起的回合（`claude -p`、`agy -p`、`codex app-server`）由服务以独立进程组启动，但它们的输出管道接在服务上；服务一停，这些回合就会断。现在的 `service_control.restart` 用 `_assert_idle`（`native-receipts` 里没有发送中的请求）挡住替换。应用需要同样的判断，而且要覆盖 CLI 回合：

- 新增一个只读接口（例如 `GET /internal/service/activity`，带 `X-Board-Token`），返回「正在执行的看板回合数、在途追问数」。M4-5 做。
- 退出、暂停、更新前先问它：不为零时提示「有 N 个回合正在执行，现在退出会中断它们」，用户可选「等它们结束」「仍然退出」。

### 1.6 开机自启

- 用 `SMAppService.mainApp.register()` 把**应用**注册为登录项。用户在「系统设置 → 通用 → 登录项」里能看到、能关；注册时系统会发一条「已添加登录项」通知，不是权限弹窗。
- 骨架里只在一处调用它（`macos/Sources/TataiMenuBar/SystemLoginItem.swift`），并且只有「打包运行、在 `.app` 里、不在测试进程里」时才会用到（`LoginItemPolicy`，有测试）；其余情况一律是空操作的 `DisabledLoginItem`。开发模式下菜单里的开关是灰的。
- **最低系统版本定为 macOS 13（Ventura）**。理由：`SMAppService` 是 13 才有的 API，旧的 `SMLoginItemSetEnabled` 需要另带一个辅助应用、已被废弃；13 之前的系统已不再获得安全更新。是否要抬到 14：各宿主桌面端自己的最低版本我没有核对（**未验证**），如果主要宿主都要求 14，抬高不损失用户。**需要调度者定**，改 `Identity.swift` 的 `minimumSystemVersion` 和 `Package.swift` 的 `platforms` 两处。

### 1.7 职责搬家

| 职责 | 搬到应用 | 保留在 Python 侧 |
|---|---|---|
| 常驻、崩溃重启、开机自启 | ✓（守护 + 登录项） | — |
| 启动命令与环境 | ✓（`ServiceCommand`） | — |
| 身份核验（`/health` 的 root、version、data_dir、pid） | ✓ 应用探测时用同一套字段 | `service_control` 的核验逻辑保留，给钩子用 |
| 安装与升级的文件工作（清单、哈希、不可变版本、报告、回滚） | 只负责调用 | ✓ 继续用 `project_install` 的 `stage_tree`、`_verify_tree`、报告目录，改为由内置解释器执行，去掉 launchd 部分 |
| 宿主插件的安装、卸载、信任 | 只提供入口（引导页是网页） | ✓ `claude_integration`、`antigravity_integration`、`trae_integration` 等不变 |
| `service-disabled.json`（已卸载） | 写入方变成应用的卸载流程 | ✓ 语义不变，所有钩子已经认它 |
| 启动锁 `service-control.lock` | 应用启动服务前也拿这把锁，避免和钩子并发 | ✓ |
| 远程隧道 LaunchAgent | — | 产品里由中继连接器取代（M3-3），隧道只是主人的个人设施，M4-7 移除 |

## 2. 运行时布局

### 2.1 应用包

```
Tatai.app/Contents/                 （开发期名字是 SessionBoard.app，见第 4 节）
  Info.plist                        LSUIElement、LSMinimumSystemVersion 13.0、Sparkle 的 SUFeedURL 与 SUPublicEDKey
  MacOS/Tatai                       Swift 可执行文件（通用二进制）
  Frameworks/Sparkle.framework      M5-1
  Resources/AppIcon.icns
  Resources/python/                 内置 Python 运行时（第 3 节），只读，作为安装源
  Resources/payload/                服务代码：scripts/、tatai/、assets/、README.md，外加 manifest.json
  Resources/plugins/                各宿主插件的源目录（plugins/session-board*），安装插件时用
```

- `payload/manifest.json` 在构建时生成，内容就是 `project_install.backend_manifest` 的文件清单、`manifest_hash` 和 `service_runtime.build_version`。应用据此判断数据目录里是否已有同一版本，不用每次启动都重新哈希。
- `.pyc` 在构建时用内置解释器 `compileall` 预编译进包，签名会把它们一起封存；运行时 `PYTHONDONTWRITEBYTECODE=1`，任何时候都不往包里写。
- 现在 `project_install.EXCLUDED` 会把 `plugins/` 排除在服务代码之外，所以插件源目录单独放 `Resources/plugins/`。

骨架的 `build-app.sh` 产出的是这个结构的子集（没有 Python、payload 和 plugins 的内容，只有占位说明），见附录 A。

### 2.2 数据目录里的运行时（推荐方案）

```
<数据目录>/
  runtime-location.json             schema 2，见下
  runtime/
    releases/<内容哈希>/            服务代码，不可变（与现在完全相同）
    python/<运行时哈希>/            内置解释器的副本，不可变（新增）
    interpreter                     一行文本：当前解释器的绝对路径，给 /bin/sh 钩子脚本读
  service-owner.json                {"owner": "app", "bundle_id": ..., "paused": false}（新增）
  menubar.lock、menubar.log、server.log、token、……
```

`runtime-location.json` 的第 2 版在原有 `root`、`version`、`content_hash` 之外增加 `python`（解释器路径，必须在 `runtime/python/` 之下）和 `installed_by`（应用版本）。旧字段语义不变，现有钩子客户端只读 `root` 并校验它在 `runtime/releases/` 之下，所以不用改就兼容。

**为什么要把运行时复制出应用包，而不是让 `runtime-location.json` 直接指向包内**：

| 情形 | 指向包内会怎样 | 复制到数据目录 |
|---|---|---|
| 应用没从「下载」挪走就打开 | Gatekeeper 的 App Translocation 把包放到一个随机的只读路径，下次启动路径又变，钩子拿到的是失效路径 | 不受影响（另外首次启动仍会提示把应用移到「应用程序」，见第 6 节） |
| 用户把应用挪到别处、改名 | 钩子指向旧路径，直到应用再次启动改写定位文件 | 不受影响 |
| Sparkle 原地替换应用包 | 正在运行的解释器按需导入的标准库模块可能来自新版本，版本不一致时崩溃；钩子在替换瞬间失败 | 旧进程用旧目录直到退出，新版本装进新目录后再切换 |
| 用户把应用拖进废纸篓 | 钩子找不到解释器 | 钩子照常运行并快速放行（服务不在，`ensure_server` 见到 `service-owner.json` 不会拉起服务） |
| 回滚 | 只能重装旧版应用 | 上一版的 `releases/` 和 `python/` 还在，定位文件改回去即可，沿用现有回滚报告 |
| 钩子客户端的校验 | 要改：现在它们要求 `root` 在 `<数据目录>/runtime/releases/` 之下 | 不用改 |

代价是磁盘：每个版本多占一份解释器（约 40–60 MB，**未验证**）。保留当前版和上一版，更旧的在切换成功后删除。复制出来的 Mach-O 保留自己的签名；它们没有隔离属性，不会再经过 Gatekeeper 评估（**未验证**，M5-1 在公证后的真机上确认 hardened runtime 和库验证在包外仍然通过）。

### 2.3 不可变运行时与回滚怎么取舍

保留，并且是推荐方案的前提。具体到应用形态：

- 安装（首次启动、更新后首次启动）：应用用**包内**解释器运行一个新的安装入口（M4-5 在 `tatai/install/` 下实现，复用 `project_install` 的 `stage_tree`、`_verify_tree`、`atomic_json`、报告目录），把 `Resources/payload` 装成 `runtime/releases/<哈希>`，把 `Resources/python` 装成 `runtime/python/<哈希>`，都先写到临时目录、校验清单、再原子改名。
- 切换：在服务空闲时（1.5）停服务 → 改写 `runtime-location.json` 和 `interpreter` → 用新目录启动 → 健康检查通过才算成功；失败就把两个文件改回去、用旧目录重启，并写回滚报告。这和 `migrate_service` 的流程一一对应，只是把 `launchctl bootout/bootstrap` 换成了停止和启动子进程。
- 去掉的部分：plist 的读写、校验和 `launchctl` 调用。

### 2.4 钩子如何定位运行时，并保证失败即放行

现在各插件的钩子命令都是 `python3 -B "<插件目录>/scripts/<客户端>.py"`（Codex 的 `hooks.json` 和 `.mcp.json`、Claude 的 `hooks/hooks.json`、Antigravity 的 `hooks.json`、TRAE 的钩子），客户端再用 `sys.executable` 跑 `<root>/scripts/<钩子>.py`。应用形态下有两处必须改（M4-5，改的是 `plugins/` 和 `scripts/`，本任务不动）：

1. **解释器**。在没有装命令行工具的 Mac 上，`/usr/bin/python3` 是一个占位程序，每次调用都会弹「需要安装命令行开发者工具」的对话框，而且钩子会因此挂住或失败。改为随插件分发一个 `/bin/sh` 脚本 `scripts/run-python.sh`：读 `<数据目录>/runtime/interpreter`，文件存在且可执行就 `exec` 它，否则什么也不输出、退出 0。钩子命令变成 `/bin/sh "<插件目录>/scripts/run-python.sh" -B "<插件目录>/scripts/<客户端>.py"`。`/bin/sh` 在任何 macOS 上都有。
2. **不拉起服务**。`ensure_server` 在 `service-owner.json` 存在且 `owner == "app"` 时：服务健康就照常返回；不健康就直接返回失败（钩子随即放行），不 `Popen`、不碰 launchd。`paused == true` 时连健康检查都不做。

失败即放行的整条链：解释器不在 → 脚本退出 0；定位文件坏了或指向别处 → 客户端已有的 `try/except` 退出 0；服务不在或暂停 → `ensure_server` 失败 → 钩子放行；服务慢 → 客户端已有的超时。数据目录路径在客户端里是写死的（`~/.codex/session-board-ui`），M4-7 改名时随插件一起换。

## 3. 内置 Python 运行时

### 3.1 候选

| 方案 | 说明 | 结论 |
|---|---|---|
| **python-build-standalone**（Astral 维护） | 预编译、可重定位的 CPython，提供 `aarch64-apple-darwin` 和 `x86_64-apple-darwin` 的 `install_only` 与 `install_only_stripped` 包，uv 和 Rye 都在用 | **推荐** |
| python.org 官方安装包里的 `Python.framework` | 官方签名，`universal2` | 设计上是安装到 `/Library/Frameworks`，搬进别的包要改加载路径，不如上一项省事 |
| BeeWare 的 Python-Apple-support | 为嵌入 App 准备的框架 | 主要面向 iOS；macOS 上也能用，但社区规模小于上一项 |
| 让用户自己装 Python | — | 违背「不开终端完成安装」 |

版本：建议 **3.12**（3.9 已停止维护；3.13 起的自由线程等变化对我们没有用处）。服务代码在内置运行时落地前保持 3.9 兼容（D3），落地后仍建议在 CI 里保留 3.9 一档，直到不再支持脚本安装方式。

### 3.2 架构与体积（**未验证**，M4-5 实测后更新）

- python-build-standalone 没有 `universal2` 包。两个做法：(a) 两种架构各下一份，逐个 Mach-O 用 `lipo -create` 合并，纯 Python 文件只留一份，得到一个通用运行时；(b) 出两个安装包。推荐 (a)：用户不用挑，Sparkle 的更新源也只要一个。
- 估算：单架构 `install_only_stripped` 解压后约 40–50 MB；裁掉 `test/`、`idlelib/`、`tkinter`（连同 Tcl/Tk）、`ensurepip`、`lib2to3`、`pydoc_data` 后约 25–30 MB；合成通用后约 35–45 MB；加上依赖、服务代码和 Swift 外壳，**应用约 45–60 MB，压缩成 DMG 约 20–30 MB**。产品方案里「40 MB 以内」大概率指 DMG，需要 M4-5 实测确认。

### 3.3 签名与公证对内嵌二进制的要求

- 公证要求包里**每一个** Mach-O（`python3`、`libpython3.12.dylib`、`lib-dynload/*.so`、`site-packages` 里的 `.so`）都用 Developer ID 签名、开 hardened runtime、带安全时间戳，且没有 `get-task-allow`。必须由内向外逐个签，再签应用本身；不要用已废弃的 `codesign --deep`。
- 不签名的 Mach-O 放在包里任何位置都会让公证失败。放在 `Contents/Resources/` 下的 Mach-O 能否通过 `codesign --verify --strict` 和公证，社区做法不一（py2app 放在 `Resources/lib`，Briefcase 放在 `Frameworks/`），**未验证**。M5-1 先用临时签名 `codesign -s - -o runtime` 在本机复现 hardened runtime 的行为，再用 Developer ID 实测，必要时把 `python/` 挪到 `Contents/Frameworks/`。
- hardened runtime 下 Python 可能需要的授权：`ctypes`/`cffi` 的回调在某些版本要 `com.apple.security.cs.allow-unsigned-executable-memory`；加载第三方 `.so` 时，只要它们和主程序是同一个团队签的，库验证就能过，不需要 `disable-library-validation`。都是**未验证**，以 M5-1 实测为准，能不加就不加。
- 复制到数据目录的那一份（2.2）沿用同一套签名，不重新签。

### 3.4 第三方依赖

- `cryptography` 和 `websockets`（D5：中继与飞书长连接用，延迟导入，缺失时对应功能关闭）在**构建时**用包内解释器 `pip install --only-binary=:all: --target`（或直接解开轮子）装进 `python/lib/python3.12/site-packages`，固定版本并核对哈希（写进一个 `requirements-app.txt`，带 `--require-hashes`）。用户安装时不联网。
- 两者都发布官方 `macosx_*_universal2` 轮子（`cryptography` 是 abi3，一个轮子覆盖各个 3.x；`websockets` 按 CPython 版本出），可以直接放进通用运行时（**未验证**具体版本号，M4-5 锁版本时确认）。
- 构建环境只在打包机上联网拉取发行版和轮子，产物进 CI 缓存或国内对象存储，避免每次构建都访问 GitHub 和 PyPI（产品方案第 6 节）。

## 4. 数据与标识

- 遵守 D2：开发期间所有已有标识**保持旧值**，`AppIdentity.current`（`macos/Sources/TataiKit/Identity.swift`）是 Swift 侧唯一的来源：

| 字段 | 当前值 | 对应 `tatai/identity.py` |
|---|---|---|
| `appName`、`displayName` | `SessionBoard` | `PRODUCT_NAME` |
| `bundleIdentifier` | `net.jofun.tatai`（暂定，D2） | 无（新增） |
| `serviceName` | `session-board` | `SERVICE` |
| 数据目录 | `~/.codex/session-board-ui` | `DATA_DIR_PARENT` / `DATA_DIR_NAME` |
| `defaultPort` | 50544 | `DEFAULT_PORT` |
| `protectedPorts` | 50542、50543、50544 | `TUNNEL_PORT`、`GATEWAY_PORT`、`DEFAULT_PORT` |
| `legacyLaunchdLabel` | `com.codex.session-board-ui` | `LAUNCHD_LABEL` |
| 环境变量 | `BOARD_DATA_DIR`、`BOARD_PORT`、`PLUGIN_DATA` | `ENV_DATA_DIR`、`ENV_PORT` |
| 开发模式 | 前缀 `TATAI_DEV_`，端口 50650，目录名 `tatai-menubar-dev` | 无（新增） |
| `minimumSystemVersion` | 13.0 | 无（新增） |

- 应用代码在使用处读 `AppIdentity.current` 的属性；打包脚本通过 `TataiMenuBar --print-identity` 读同一份值写进 `Info.plist`，脚本里不出现任何名字。
- `IdentityTests.testMatchesThePythonIdentityModule` 读取 `tatai/identity.py`，逐项比对；任何一边改了另一边没改，`make macos-test` 就失败。M4-7 的切换因此是「改 `identity.py` 和 `Identity.swift` 两个文件」，两者被测试绑在一起。
- **待定**：开发期应用包叫 `SessionBoard.app`（遵守「用户可见的产品名保持旧值」），而 bundle id 已经是新的 `net.jofun.tatai`。M4-7 把应用名改成「塔台」时 bundle id 不变，登录项和 Sparkle 的设置都跟着 bundle id 走，不受影响。如果调度者希望开发期就叫 `Tatai.app`，只改 `appName`/`displayName` 两个字段，但那会和「产品名保持旧值」不一致。**需要调度者定**。
- 数据目录最终是 `~/Library/Application Support/Tatai`（产品方案 5.1），由 M4-7 迁移，不在本任务范围。

## 5. 菜单与状态

### 5.1 图标状态（`StatusIndicator`，有测试）

按优先级从高到低，同时满足时取最高的一个：

| 状态 | 何时 | 图标（SF Symbol，模板图） | 角标 |
|---|---|---|---|
| 出错 | 守护失败（崩溃循环、端口被占、已有脚本安装、启动失败），或正在退避重启 | `exclamationmark.triangle` | — |
| 已暂停 | 用户暂停；或尚未启动、已停止 | `pause.circle`（按钮显示为置灰） | — |
| 启动中 | 探测、启动、停止过程中 | `antenna.radiowaves.left.and.right.slash` | — |
| 需要处理 | 有会话 `needs_input` 或 `needs_approval`（等回答、等审批） | `exclamationmark.bubble` | 数量 |
| 有未读 | 有会话 `unread` | `bubble.left` | 数量 |
| 运行中 | 其余 | `antenna.radiowaves.left.and.right` | — |

已归档（`board_archived`）的会话不计数。角标超过 99 显示「99+」。正式图标由设计稿替换，替换只改 `symbolName` 一处。

### 5.2 菜单项（`StatusReducer.reduce`，有测试）

```
[开发模式]                    仅开发模式
运行中 / 2 个会话需要你处理 / 后台服务意外退出，4 秒后重启 / ……
──────────
打开看板                      服务运行中才可点；用默认浏览器打开 http://127.0.0.1:<端口>/
──────────
宿主连接                      服务运行中才显示
Codex：桌面端已连接
Claude：已接入，3 个会话
Antigravity：已接入，1 个会话，原会话直连未连接
TRAE：未接入
──────────
暂停 / 恢复 / 重试            按状态三选一
登录时自动打开   ✓            开发模式和未打包时为灰
设置…                         M4-1 之前打开看板首页
检查更新…                     M5-1 之前为灰
──────────
退出 SessionBoard             ⌘Q
```

所有用户可见文案集中在 `macos/Sources/TataiKit/Strings.swift` 的 `L10n`，日志和标识符保持英文。

### 5.3 数据从哪里来、多久取一次

| 用途 | 接口 | 频率 |
|---|---|---|
| 守护（是不是我们的服务、PID） | `GET /health?scope=runtime` | 启动中每 0.25 秒；运行中每 5 秒 |
| 计数和宿主连接 | `GET /api/sessions`：`sessions[].status/unread/needs_input/needs_approval/board_archived`，顶层的 `relay_connected`（Codex 桌面端）、`claude`、`antigravity`、`trae` 三个状态块 | 运行中每 10 秒，另外每次打开菜单时取一次 |

请求带 `X-Board-Token`（读数据目录里的 `token`），不走系统代理。M2-1 落地后应用属于「钩子与本机工具」这一类主体，用同一个令牌即可。

两点改进留给后续任务：

- `/api/sessions` 是给网页用的重接口（会顺带补 Claude 的思考深度、算恢复命令），菜单只要计数。建议 M4-5 加一个轻量的 `GET /api/summary`（三个计数加各宿主状态），并让应用订阅 `/api/events`，有变化再取，平时不轮询。
- 宿主状态现在只有「有没有观测到会话」，不等于「钩子是否生效」。健康面板（M4-2）有了逐项检查后，菜单改用它的结论。

## 6. 首次启动与权限

### 6.1 首次打开做什么

1. **位置检查**：如果应用正在被 App Translocation 运行（路径里有 `/AppTranslocation/`）或不在 `/Applications`，提示「请把塔台移到“应用程序”文件夹」并提供「替我移动」；移动后重新打开。不移动也能用，但不登记钩子（避免定位到临时路径）。
2. **旧安装检查**：`~/Library/LaunchAgents/com.codex.session-board-ui.plist` 存在时，不启动服务（骨架已实现：状态为「本机已有脚本安装的看板在运行，需要先迁移」），进入第 8 节的迁移流程。
3. **安装运行时**：按 2.3 把服务代码和解释器装进数据目录，写 `runtime-location.json`、`runtime/interpreter`、`service-owner.json`。
4. **启动服务**并等健康。
5. **打开引导页**（网页，M4-3）：用默认浏览器打开 `http://127.0.0.1:<端口>/` 的引导路由。宿主探测、插件安装、权限档位、手机配对、飞书接入都在网页里完成，网页调服务接口，服务用内置解释器执行现有的 `*_integration.py`。
6. **登录项**：引导页最后一步询问「登录时自动打开」，用户同意后应用调用 `SMAppService.mainApp.register()`。网页如何把这个选择交给应用：服务写一个设置项，应用轮询 `/api/summary` 时读到后执行（或应用直接开一个只监听 Unix 套接字的小接口）。**需要 M4-3 定**。默认是否勾选：**需要主人定**（建议默认勾选并明确说明）。

### 6.2 系统权限

| 权限 | 是否需要 | 说明 |
|---|---|---|
| 登录项 | 是 | 不是授权弹窗，系统只发通知；用户可在系统设置里关掉，应用读 `SMAppService.mainApp.status` 显示真实状态 |
| 通知 | 可选 | 只有应用自己发本地通知时才要（飞书是主要通知渠道）。v1.0 建议不用，免一次授权 |
| 文件和文件夹（「文稿」「桌面」「下载」） | 很可能会弹（**未验证**） | 服务是应用的子进程，访问受保护目录时系统按应用来弹授权。会触发的地方：新建会话时浏览个人目录（`folder_picker.list_folders` 会列出这三个文件夹）、读取项目在这些目录里的会话、项目分组。引导页要先解释再触发；被拒绝时对应功能要能降级而不是报错 |
| 完全磁盘访问 | 不需要 | 读的是 `~/.codex`、`~/.claude`、`~/.gemini` 和各宿主自己的目录，这些不受 TCC 保护（**未验证** Antigravity 和 TRAE 在 `~/Library/Application Support/` 下的目录） |
| 自动化（Apple 事件） | 目前看不需要 | `tatai/web/icons.py` 用 `osascript -l JavaScript` 在本进程内渲染图标，不控制别的应用；`claude_app_wake.py` 用 `open -g` 打开链接，不走 Apple 事件 |
| 辅助功能、屏幕录制 | 不需要 | — |
| 网络 | 不需要授权 | 只监听 `127.0.0.1`，不会触发「接受传入连接」；若用户开了第三方防火墙另说 |

## 7. 自动更新（只做设计）

- **接入点**：M5-1 引入 Sparkle 2（`SPUStandardUpdaterController`），这是唯一的第三方 Swift 依赖。`Info.plist` 写 `SUFeedURL`（国内 CDN 上的 appcast）和 `SUPublicEDKey`；更新包用 EdDSA 签名，同时它本身也是 Developer ID 签名并公证过的。菜单「检查更新…」调 `checkForUpdates`，后台按 Sparkle 的默认节奏自动检查。
- **何时安装**：Sparkle 替换应用包需要应用退出。用 Sparkle 的「延后安装」委托（**未验证**具体回调名，M5-1 对照 Sparkle 2 文档确认）把安装推迟到服务空闲（1.5 的接口为零）且用户不在操作时；有回合在执行就等，最长等到用户下次手动退出。
- **运行时怎么切换**：
  1. 旧应用退出时按 1.3 停服务（此时已确认空闲）。
  2. Sparkle 换包并重新打开应用。
  3. 新应用发现包内 `manifest.json` 的版本和数据目录里的当前版本不同，按 2.3 安装新版本目录、切换、健康检查；失败自动回到上一版本目录并在菜单里显示「更新后的服务未能启动，已回到上一版本」。
  4. 旧版本目录保留到下一次成功更新之后。
- **正在执行的回合不被打断**靠的是第 2 步之前的空闲判断，而不是热替换：服务本身不支持在执行中换代码，也没必要支持。
- 钩子在换包期间不受影响：它们只认数据目录里的版本，换包不动数据目录。
- 宿主插件的升级（插件目录里的钩子客户端变了）由新版本服务在启动后按需执行，沿用各 `*_integration.reinstall_registered` 的现有逻辑。

## 8. 与现有安装方式的共存与迁移（只做设计，本任务不执行）

### 8.1 共存规则

- 同一个数据目录同一时刻只能有一个主人：LaunchAgent（脚本安装）或应用。应用见到旧 LaunchAgent 的 plist 就**不启动服务**（骨架已实现并有测试），只显示需要迁移。
- 开发模式不受此限：它用独立的数据目录和端口，从不看 LaunchAgents（D11）。

### 8.2 切换要做的事（M4-5 实现「迁移」命令，主人机器上的实际执行属于 M4-7 或其演练）

前置：服务空闲（`_assert_idle` 加上 1.5 的接口）；应用已在 `/Applications`。

1. 写迁移报告目录 `<数据目录>/install-reports/<时间>-app-migration/`，备份 `LaunchAgent-before.plist`、`runtime-location-before.json`、隧道 plist。
2. 用现有核验（`_plist_owned`、`_assert_managed_listener`）确认监听者确实是这份安装，然后 `launchctl bootout` 并删除 plist。隧道 LaunchAgent 视主人是否还需要个人隧道决定保留与否（中继上线前建议保留）。
3. 按 2.3 安装应用的版本目录，写 `runtime-location.json`（schema 2）、`runtime/interpreter`、`service-owner.json`。
4. 按新格式重装各宿主插件（钩子命令换成 `run-python.sh`），沿用 `*_integration.reinstall_registered`。
5. 应用启动服务、健康检查通过；注册登录项（征得同意）。
6. 删除 `service-disabled.json`（如果有）。数据文件一律不动。

### 8.3 回滚

按报告目录逆序：停应用的服务 → 删 `service-owner.json`、恢复 `runtime-location-before.json` → 恢复 LaunchAgent plist 并 `bootstrap` → 用旧版本插件包恢复钩子（`retained_distribution_plan` 已能从报告重建）→ 注销登录项。旧的 `runtime/releases/<哈希>` 在迁移中不删除，所以回滚不依赖源码检出。

### 8.4 和 M4-7 的关系

M4-7 要同时做改名（数据目录、插件名、launchd 标签）和迁移。建议把本节的「脚本安装 → 应用」放在改名**之前**单独演练一次（标识不变，风险小、容易回滚），确认稳定后再做改名迁移。**需要调度者定**。

## 9. 开发模式

- 一条命令：`macos/scripts/run-dev.sh`。它清掉 `agent-rules.md` 第 3 节列出的继承变量，设 `TATAI_DEV_REPO=<仓库根>`，再 `swift run TataiMenuBar --dev`。参数原样透传，例如 `--headless`（不建状态栏图标）、`--exit-after 20`（到时自动退出）。
- 默认值：解释器 `/usr/bin/python3`（系统 Python），数据目录 `$TMPDIR/tatai-menubar-dev/data`，端口 50650。可用 `TATAI_DEV_PYTHON`、`TATAI_DEV_DATA_DIR`、`TATAI_DEV_PORT` 或同名命令行参数覆盖。
- 硬性保护（`RuntimeConfiguration.validateDevelopment`，有测试）：端口不能是 50542–50544，也不能低于 1024；数据目录不能是生产数据目录、不能在它里面、也不能包含它（例如 `~/.codex`）；继承来的 `BOARD_DATA_DIR`、`BOARD_PORT` 不起作用。
- 不接管任何东西：开发模式从不读写 `~/Library/LaunchAgents`、不调用 `launchctl`、登录项是空操作、不写生产数据目录。各插件的钩子客户端把数据目录写死为生产目录，所以没有任何钩子会连到开发实例（D11）。
- `--print-config` 打印解析后的配置，`--print-identity` 打印标识。

## 10. 后续任务

到「可发布的安装包」为止：

| 任务 | 内容 | 依赖 | 需要主人提供 |
|---|---|---|---|
| **M4-5b** 钩子与服务的应用形态改造 | `run-python.sh` 脚本和各插件钩子命令改写；`ensure_server` 认 `service-owner.json`（不拉起、暂停即放行）；`runtime-location.json` schema 2；只读的活动接口（1.5）和轻量的 `/api/summary`（5.3）。全部改 `scripts/`、`plugins/`、`tatai/`，带测试，行为对脚本安装不变 | M1-3（路由拆分后再加接口） | — |
| **M4-5** 应用接入安装流程与内置运行时 | `build-app.sh` 拉取并裁剪 python-build-standalone、合成通用运行时、装依赖、预编译、生成 `manifest.json`；`tatai/install/` 的应用安装入口（复用 `project_install`）；应用里的「安装到数据目录 → 切换 → 回滚」；暂停状态持久化；位置检查；`PATH`/CLI 探测方案落地 | M4-5a、M4-5b、M1-4 | 无；构建机需要能访问 GitHub 和 PyPI 一次（或主人提供国内镜像） |
| **M4-5c** 迁移命令与演练 | 第 8 节的迁移和回滚，在临时 HOME 里全流程演练，产出演练记录 | M4-5 | 主人确认演练窗口；真机执行在 M4-7 |
| **M4-3** 首次引导（已有） | 引导页加上「登录时自动打开」和受保护文件夹的说明 | M4-1、M4-2、M4-5 | 文案确认 |
| **M5-1** 打包、签名公证、自动更新 | Developer ID 逐个签名、hardened runtime 授权实测、`notarytool` 公证与 `stapler`、DMG；接入 Sparkle 2、EdDSA 密钥、appcast 生成、国内 CDN 下载源；「检查更新」菜单项 | M4-5 | **Apple Developer Program 账号（Developer ID Application 证书）**、公证用的 App 专用密码或 API Key、Sparkle 的 EdDSA 私钥保管方式、更新源域名和 CDN（依赖备案） |
| **M4-7** 改名切换（已有） | `identity.py` 与 `Identity.swift` 同时切换，应用名改「塔台」，数据目录迁到 `~/Library/Application Support/Tatai`，旧 LaunchAgent 迁移到应用 | 其余全部 | 主人的切换窗口 |
| 正式图标与菜单栏图标 | 应用图标、菜单栏模板图（各状态） | — | 设计稿 |
| 崩溃与错误上报（可选，产品方案 5.7） | 默认关闭，同意后只报堆栈 | M5-1 | 上报服务选型 |

## 附录 A　骨架说明

```
macos/
  Package.swift                       swift-tools-version 6.0，macOS 13，无第三方依赖
  Sources/TataiKit/                   全部可测试的逻辑
    Identity.swift                    标识（第 4 节）
    Strings.swift                     用户可见文案
    RuntimeConfiguration.swift        命令行与环境 → 配置；开发模式的保护
    ServiceCommand.swift              启动命令与环境
    ServiceSupervisor.swift           守护状态机、退避策略
    BoardPayloads.swift               /health 与 /api/sessions 的解析、健康判定
    StatusModel.swift                 状态与菜单内容
    SingleInstance.swift              flock 单实例
    LoginItem.swift                   登录项接口、空实现、使用策略
    Dependencies.swift                进程、HTTP、时钟的注入接口
    SystemImplementations.swift       真实的进程启动器与 HTTP 客户端
  Sources/TataiMenuBar/               很薄的 AppKit 外壳
    main.swift                        参数、配置、--print-identity/--print-config/--render-icon
    AppDelegate.swift                 定时驱动守护、轮询状态、菜单动作、退出流程、信号
    StatusItemController.swift        NSStatusItem 与菜单
    SystemLoginItem.swift             唯一调用 SMAppService 的地方
    PlaceholderIcon.swift             占位应用图标
  Tests/TataiKitTests/                66 个测试；守护用假的进程、HTTP 和时钟；真实启动器只启动 /bin/sh 和 /bin/sleep
  scripts/build-app.sh                组装未签名 .app（ARCHS="arm64 x86_64" 可出通用二进制）
  scripts/run-dev.sh                  开发模式入口
```

`make macos-build` 产出的结构：

```
macos/.build/app/SessionBoard.app/Contents/
  Info.plist            CFBundleIdentifier net.jofun.tatai、LSUIElement true、LSMinimumSystemVersion 13.0
  PkgInfo
  MacOS/SessionBoard    （仅链接器临时签名，未用 Developer ID 签名）
  Resources/AppIcon.icns
  Resources/payload/README.txt
  Resources/python/README.txt
```

这个包现在能被构建和检查，但打包模式下启动会因为找不到 `Resources/payload/scripts/server.py` 而报错退出，这是预期的。

## 附录 B　本任务的实测

均在开发模式下进行：数据目录 `$TMPDIR/tatai-menubar-dev/data`，端口 50650，验证后立即退出、删除临时目录，没有留下进程。

| 行为 | 结果 |
|---|---|
| 无界面运行，启动服务并在 1 秒内健康 | 通过；`/health` 报出的 root 是本 worktree、data_dir 是临时目录 |
| 用 `SIGKILL` 杀掉服务 | 守护记录退出，1 秒退避后重启新进程并恢复健康 |
| `/api/sessions` 解析与状态行 | 通过（读到「N 个会话正在执行」） |
| 到时退出（`--exit-after`） | 先 `SIGTERM` 停服务，再退出；端口释放 |
| 同一数据目录开第二份 | 第二份立即退出 |
| 应用被 `SIGKILL`，服务成为孤儿；再开应用 | 新应用接管原服务（`adopted`），退出时把它也停掉 |
| 带状态栏图标运行约 4 秒后收到 `SIGTERM` | 正常停服务并退出；图标本身没有截图核对 |
| 开发模式拒绝 `--port 50544` 和 `--data-dir ~/.codex/session-board-ui` | 通过 |

实测中发现并修复了一个问题：最初用 `.terminateLater` 等待服务停止，AppKit 在那种状态下跑的是模态运行循环，驱动停止的主线程任务没有被执行，应用卡住不退出。改为先取消这次退出、在正常运行循环里停服务、再发起退出；子进程退出也改由终止回调记录，不再依赖运行循环更新 `Process.isRunning`。

## 附录 C　M4-5 与 M4-5c 实施、实测与迁移演练记录

> 任务 M4-5（含 M4-5c 迁移演练）　｜　日期 2026-11-22　｜　基线 `tatai-v1` @ `33f83a5`

### C.1 已落地的架构裁决与新增模块

- **CLI `PATH` 策略（1.2）**：不执行用户登录 shell；由宿主适配层（M1-4）做绝对路径探测，同时 `ServiceCommand.fallbackPath` 补充常见非登录路径前缀（`/opt/homebrew/bin`、`/usr/local/bin`、`~/.local/bin`、`~/.volta/bin`、`~/.cargo/bin`）。
- **退出与暂停前的活动拦截（1.3 & 1.5）**：保持「退出应用即优雅停止后台服务」；退出/暂停前查询 `GET /internal/service/activity`，在活跃回合数或待发追问数不为零时经 `ActivityConfirmationPolicy`（界面模式下为 `NSAlert`，`--headless`/测试模式下可注入）弹窗确认「有 N 个回合正在执行，现在退出/暂停会中断它们」，默认按钮「等待结束」，次按钮「仍然退出 / 仍然暂停」。
- **轻量状态与免密打开看板（5.3）**：状态轮询已从 `GET /api/sessions` 切换为轻量接口 `GET /api/summary`（解析 `running_count`、`needs_action_count`、`unread_count`、`hosts`、`remote`）；菜单栏「打开看板」「设置…」以及二次启动激活均优先请求 `POST /internal/auth/bootstrap-ticket`（带 `X-Board-Token`）获取一次性回环引导 URL，失败时平滑降级为 `http://127.0.0.1:<port>/`。
- **包内装配与不可变运行时（`tatai/install/`、`requirements-app.txt`、`macos/scripts/`）**：
  - `tatai/install/app_installer.py` 与 `tatai/install/cli.py`：打包期生成 `Contents/Resources/payload/manifest.json`、`Contents/Resources/plugins/plugins-manifest.json` 及 `Contents/Resources/python/runtime-manifest.json`（校验相对内部软链与纯 Python Mach-O 架构解析）；运行期幂等同步到 `<DATA_DIR>/runtime/{releases,python}/`，原子写入 schema-2 `runtime-location.json`（含 `schema: 2`、`schema_version: 2`、`python_hash`、`installed_by`）、`runtime/interpreter`（0600）与 `service-owner.json`，保留「当前版 + 上一版」并清理更旧目录，升级后启动失败时经 `rollback_app_runtime` 原子回退并在菜单栏展示「更新后的服务未能启动，已回到上一版本」。
  - `requirements-app.txt` 与 `macos/scripts/fetch-python-runtime.sh`：锁定 `cryptography==50.0.2` 与 `websockets==15.0.1`，供联网打包机拉取 `python-build-standalone` CPython 3.12 双架构、`lipo` 合并并裁剪冗余标准库（`test`/`idlelib`/`tkinter`/`ensurepip`/`pydoc_data` 等）及装入 wheel。
  - `macos/scripts/build-app.sh`：离线友好，始终装配真实 `Resources/payload/`（189 个文件 + `manifest.json`）与 `Resources/plugins/`（3 个宿主插件）；传入 `TATAI_BUNDLED_PYTHON_SRC` 时打包完整内置运行时并 `compileall` 预编译 `.pyc`；传入 `--use-local-python-shim` 时构造可重定位本地解释器桩用于离线 CI 与打包模式实测。
- **位置检查与暂停持久化（`TataiKit`）**：新增 `AppLocation.assess`（开发模式豁免；检测 `/AppTranslocation/` 时置 `allowsHookRegistration = false`、传入 `TATAI_ALLOW_HOOK_REGISTRATION=0` 并展示迁移提示；不在 `/Applications` 时展示建议提示）与 `FileServiceOwnerStore`（原子 `0600` 持久化 `service-owner.json` 的 `paused` 状态，应用重启后保持暂停）。

### C.2 隔离环境实测结果（全部在 `$TMPDIR`，零生产触碰）

| 验证项 | 方法 | 结果 |
|---|---|---|
| 离线构建默认 `.app` | `make macos-build` | 通过；产出 `SessionBoard.app`，含真实 `payload/manifest.json`（189 文件）、3 个插件与 `python/README.txt` |
| 打包模式实测（`--use-local-python-shim`） | 隔离 `HOME` + `$TMPDIR/bundled-data` + 临时空闲端口 + `--headless --exit-after 4` | 通过；自动同步包内运行时到 `<dataDir>/runtime/{releases,python}`、写 schema-2 `runtime-location.json`/`interpreter`/`service-owner.json`，启动子进程并在 1 秒内健康进入「运行中」，4 秒后优雅退出且端口完全释放、零残留进程 |
| 开发模式实测 | `macos/scripts/run-dev.sh --headless --exit-after 4`（隔离临时目录与端口） | 通过；从工作树启动、`/api/summary` 状态就绪、4 秒后优雅退出且端口释放 |
| Python 安装与回滚单测 | `tests/test_app_installer.py`（8 个用例） | 全部通过，`Guard log: empty`（覆盖首次安装、幂等跳过保 `paused`、v1→v2→v3 清理、损坏升级回滚、`.pyc` 预编译、逃逸软链与清单篡改拦截、CLI 子进程往返） |
| **M4-5c 迁移与回滚全流程演练** | `tests/test_app_migration_rehearsal.py`（2 个全流程用例） | 全部通过，`Guard log: empty`（见下） |
| Swift `TataiKit` 单元测试 | `make macos-test`（77 个用例） | 全部通过（含 `/api/summary`、`/internal/service/activity` 拦截策略、`POST /internal/auth/bootstrap-ticket`、`service-owner.json` 暂停持久化、`AppLocation` 判定、升级失败自动回滚状态机、真实 Swift→Python `SubprocessBundleRuntimeInstaller` 往返） |

### C.3 M4-5c 迁移演练记录（临时 HOME）

在 `$TMPDIR` 下搭建与生产一致的旧版脚本安装基线：schema-1 `runtime-location.json`、`com.codex.session-board-ui.plist`（0600）、个人隧道 `com.codex.session-board-tunnel.plist`（0600）、SQLite 会话表与旧版 JSON（`read-markers.json`、`archived-sessions.json`）、旧版 `python3 -B` 形态的 TRAE 钩子配置，以及模拟的残留 `service-disabled.json`：

1. **前置拦截演练**：存在 `native-receipts` 发送中记录、`activity_checker` 返回 `idle=false`、或传入非看板归属的隧道 plist 时，`migrate_legacy_to_app` 均在零文件修改、零 `launchctl` 调用前拒绝执行。
2. **正式迁移演练（`migrate_legacy_to_app`）**：生成 `<DATA_DIR>/install-reports/<ts>-app-migration/` 并完整备份 `LaunchAgent-before.plist`、`runtime-location-before.json`、`service-disabled-before.json` 及只读副本 `tunnel-before.plist`；经注入的 `launchctl` 执行 `print` + `bootout` 并移除看板 plist；个人隧道 plist 逐字节完好；写入 schema-2 `runtime-location.json`、`runtime/interpreter` 与 `service-owner.json`（保留旧 release 目录供无源码回滚）；TRAE 钩子升级为 `/bin/sh .../trae/run-python.sh -B ...`；清理 `service-disabled.json`。
3. **迁移后真实服务验收**：使用迁移后的 `runtime/interpreter` 启动 `<DATA_DIR>/runtime/releases/<hash>/scripts/server.py`（临时空闲端口），实测 `GET /health?scope=runtime`（`service`、`root`、`data_dir`、`pid` 全匹配）、`GET /api/summary`（HTTP 200）、`GET /internal/service/activity`（带令牌 HTTP 200，`idle=true`）与 `POST /internal/auth/bootstrap-ticket`（返回一次性回环引导 URL）全部通过，随后干净停止进程。
4. **逆序全量回滚演练（`rollback_app_to_legacy`）**：停止应用服务 → 恢复旧 TRAE 钩子与宿主回调 → 删除 `service-owner.json` 与 `runtime/interpreter` → 逐字节恢复 schema-1 `runtime-location.json` 与 `LaunchAgent-before.plist`（0600）并调用注入的 `launchctl bootstrap` → 验证个人隧道 plist 与所有 SQLite/会话数据 100% 保留。

### C.4 尚未验证项（留待联网构建机 / M5-1 / M4-7）

- 联网运行 `macos/scripts/fetch-python-runtime.sh` 拉取 `python-build-standalone` 双架构包并用 `lipo` 合成通用二进制后的精确体积（`--print-plan` 与语法校验已在离线环境通过）。
- Apple Developer ID 逐文件签名、hardened runtime 授权、`notarytool` 公证及复制出 `.app` 后的 Gatekeeper 校验（M5-1）。
- 真机 GUI 下点击菜单项触发 `NSAlert`、`SMAppService` 登录项注册、Intel Mac 运行及受保护目录 TCC 弹窗。
