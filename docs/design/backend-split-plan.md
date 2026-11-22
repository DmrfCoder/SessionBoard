# 后端拆分方案

决策依据是 `docs/execution/decisions.md` 的 D3：把 `scripts/server.py` 和 `scripts/` 下的平铺模块分步迁进仓库根下的 `tatai/` 包，每一步都是纯结构调整，行为不变，并且能用 `tools/verify_move.py` 机械核对。本文记录已经做了什么、每个定义最终去哪里、模块之间怎么依赖、迁移时遵守的规范，以及剩下两步怎么做。

代码里有几处按节号引用本文：`tatai/hosts/__init__.py` 引用第 3 节（宿主模块的依赖规则），映射文件引用第 4.2 节（拆函数体的等价性）、第 5 节（入口脚本找到 `tatai` 包的方式）和第 6 节（映射文件），`tatai/hosts/claude/legacy.py` 引用附录 A，`tatai/identity.py` 引用附录 B。改动节号时要同步改这些引用。

## 1. 现状

### 1.1 第 1 步（M1-1）

第 1 步先搭地基，再把不依赖别的东西的叶子迁出去（提交 `a93b92e`…`e1955c4`，合并于 `b911813`）：

| 提交 | 内容 |
|---|---|
| `a93b92e` | 运行时打包带上 `tatai/`：`project_install.PAYLOAD_DIRS` 和 `service_runtime.BUILD_DIRECTORIES` 加入 `tatai`；`tests/test_runtime_package.py` 从本检出组装一个发布目录并从中启动服务 |
| `ec306fd` | `tatai/identity.py`（产品标识）与 `tatai/paths.py`（运行时路径）；`server.py` 改为读 `paths.X` / `identity.X`，并把检出根目录放进 `sys.path` |
| `8e3da9f` | 上传、提示词、ID、"无项目"目录 → `tatai/core/{uploads,prompts,ids,workspace}.py` |
| `d182e76` | 宿主图标 → `tatai/web/icons.py` |
| `a8ea7a1` | 三家的转录读取 → `tatai/hosts/<宿主>/transcript.py`；分发与缓存 → `tatai/core/{transcripts,transcript_cache}.py` |
| `5ca0ba2` | 各宿主在看板内存里的状态 → `tatai/hosts/<宿主>/state.py`、`tatai/hosts/antigravity/sidecar.py`、`tatai/hosts/codex/app.py` |
| `47d119e` | 事件流签名与发件箱视图 → `tatai/core/{events,outbox}.py` |
| `e1955c4` | 已退役的 Claude 投递路径集中到 `tatai/hosts/claude/legacy.py`（附录 A） |

同期还有 `4b1aa2e`、`81d2ace`、`1b50681` 三个提交建立并加强了核对工具。

### 1.2 第 2 步（M1-2）

本次把 `server.py` 顶层里属于某一家宿主的代码迁出，并把 `launch_cli_followup_spec` 按宿主拆开（细节见 4.1、4.2）。迁移前先把主目录在 `tatai-baseline-1` 之后的新改动（Claude 配额采样与配额界面，快照 `tatai-baseline-2`）移植进当前结构，搬迁核对从移植完成的提交 `9bce4f3` 算起。

`server.py` 的行数：`tatai-v1` 上 4572 行，移植新改动后 4591 行，第 2 步完成后 3742 行。

### 1.3 现在的 `tatai/` 模块图

```
tatai/
  identity.py              产品标识（D2）
  paths.py                 运行时路径（D3）
  core/
    ids.py                 UUID_TEXT、SESSION_ID_RE
    prompts.py             回复语言、图片与引用包装、还原用户原话
    uploads.py             上传与草稿图片、各宿主可读的上传目录
    workspace.py           "无项目"的聊天目录
    transcript_cache.py    转录缓存锁
    followup_state.py      追问状态的就地替换、待空闲后执行的 CLI 追问队列、Turbo 运行器判断（第 2 步）
    observed.py            persist_observed（第 2 步）
    transcripts.py         按宿主分发的转录读取、增量切片         ← 跨宿主分发
    events.py              事件流签名、唤醒 /api/events 的轮询   ← 跨宿主分发
    outbox.py              跨设备发件箱视图                       ← 依赖 transcripts
  hosts/
    codex/
      app.py               Codex App 可读的状态：哪些是 Codex 会话、建议缓存、中继探测、未读、项目根目录
      transcript.py        rollout 解析与转录
      turns.py             看板追问回合（app-server）（第 2 步）
      watch.py             rollout 监视、标题与项目名刷新、恢复的运行中状态核对、未送达追问重发（第 2 步）
    claude/
      state.py             钩子等待、停止请求、偏好、恢复的追问、/health 状态
      transcript.py        转录读取（拼接 CLI 续写）
      hooks.py             看板自己结束回合时给钩子的输出（第 2 步）
      metadata.py          桌面端标题与 local id 刷新（第 2 步）
      turns.py             看板追问回合（`claude -p`）（第 2 步）
      legacy.py            已退役的投递路径（附录 A）
    antigravity/
      state.py             钩子等待、停止、偏好、新建记录、通道模式、Sidecar 是否配置
      sidecar.py           Sidecar 长轮询任务队列
      transcript.py        转录读取（拼接 CLI 续写）
      app.py               桌面端通道：唤醒、经 Sidecar 发追问、过期未领取任务、绑定新建会话（第 2 步）
      turns.py             看板追问回合（`agy -p`）（第 2 步）
  web/
    icons.py               宿主应用图标
  remote/                  中继协议（M3-1，不在拆分范围内）
```

## 2. 目标模块图

### 2.1 包结构

以 D3 为准：

```
tatai/
  identity.py  paths.py
  core/          会话状态、追问队列与发件箱、续写合并、事件流、看板本体（board）、跨宿主分发（dispatch）
  hosts/codex/  hosts/claude/  hosts/antigravity/  hosts/trae/
                 每家宿主的会话读取、回合启动、钩子处理、集成安装
  web/           HTTP 服务：基础处理类、路由表、按域划分的处理模块、静态资源
  storage/       持久化（observed-sessions、session-hosts.sqlite3 等）
  integrations/  飞书等通知通道
  remote/        中继
  install/       安装、生命周期、运行时版本
scripts/         只留薄入口：server.py、各钩子入口、状态栏脚本、shell 脚本
```

### 2.2 `server.py` 剩余的顶层定义

"步骤"一列：3 表示第 3 步，4 表示 M1-4（宿主适配接口）之后。

| 定义 | 去向 | 步骤 | 说明 |
|---|---|---|---|
| `RUNTIME`、`RUNTIME['data_dir']`、`sys.path` 引导语句 | 留在 `scripts/server.py` | — | 入口职责，见第 5 节 |
| `main` | 函数体迁入 `tatai/web/app.py:serve()`，`server.py` 的 `main` 只调用它 | 3 | `main` 启动的线程列表不变 |
| `*_PATH_RE`（14 个） | `tatai/web/routes.py` | 3 | 与路由表放在一起 |
| `MAX_PROMPT_CHARS`、`MAX_QUESTION_CHARS`、`MAX_PROMPT_BODY` | `tatai/web/limits.py` | 3 | `tests/test_prompt_limits.py` 读取它们，改为从新模块读 |
| `PAGE`、`VENDOR_SCRIPTS` | `tatai/web/static.py` | 3 | 导入时读取 `assets/`；`paths.ASSETS_DIR` 不变 |
| `EVENT_PING`、`EVENT_STREAM_SECONDS` | `tatai/web/handler.py`（与 `stream_events` 同处） | 3 | `tests/test_claude_http.py` 打这两个补丁，改为新模块 |
| `SIDECAR_NEW_TIMEOUT` | `tatai/web/handlers/antigravity.py` | 3 | 只有 `handle_create_antigravity_session` 读它；测试补丁跟着改 |
| `Board`（10 个方法） | `tatai/core/board.py` | 3 | 映射文件已为 `tatai.core.board:observation_boundary` 预留了字面量规则 |
| `observation_boundary` | `tatai/core/board.py` | 3 | 同上 |
| `board_archived` | `tatai/core/board.py` | 3 | 会话列表接口用 |
| `launch_cli_followup_spec`、`sticky_model_effort` | `tatai/core/dispatch.py` | 3 | 按宿主分发的薄壳；`tests/test_cli_continuations.py` 对它打补丁，改为新模块 |
| `dispatch_ready_cli_followups`、`watch_waiting_followups` | `tatai/core/dispatch.py` | 3 | 跨宿主分发 |
| `resolve_board_session` | `tatai/core/dispatch.py` | 3 | 子会话映射回根会话，依赖 `_is_cli_runner` |
| `terminal_resume_command` | `tatai/core/dispatch.py` | 3 | 三家的恢复命令；M1-4 后由各宿主适配器提供 |
| `mark_awaiting_confirmation` | `tatai/core/dispatch.py` | 3 | `confirmation_gate` 的薄包装，确认流程里跨宿主使用 |
| `_is_app_bridge` | `tatai/hosts/codex/turns.py` | 3 | 见 3.3 的补丁耦合 |
| `codex_project_for` | `tatai/hosts/codex/projects.py` | 3 | 只有新建 Codex 会话的处理方法用它，和那组处理方法一起迁，测试补丁一次改完（见 4.3） |
| `sync_antigravity_sessions`、`refresh_antigravity_metadata` | 第 3 步先到 `tatai/core/watchers.py`，M1-4 后到 `tatai/hosts/antigravity/watch.py` | 3 / 4 | 有循环依赖，见 3.2 的 C1 |
| `Handler` | 拆成基础类、路由表和按域的处理类，见 2.3 | 3 | |

### 2.3 `Handler` 的方法

第 3 步把 `Handler` 拆成：`tatai/web/handler.py` 里的基础类（传输与读请求体）、`tatai/web/routes.py` 里的路由表，以及 `tatai/web/handlers/` 下按域划分的混入类（mixin）。方法原样搬进混入类，`Handler` 由这些类组合而成；核对工具按方法名跟踪改了类名的方法。

| 去向 | 方法 |
|---|---|
| `tatai/web/handler.py`（基础类） | `log_message`、`send_bytes`、`send_json`、`valid_host`、`stream_events`、`read_browser_json`、`read_plugin_json`、`from_local_browser` |
| `tatai/web/routes.py`（路由表） | `do_GET`、`do_POST`、`do_PUT` 的分支（见 4.3 的 3c） |
| `tatai/web/handlers/sessions.py` | `handle_projects`、`handle_image_upload`、`handle_read`、`handle_archive`、`_handle_dismiss_outbox` |
| `tatai/web/handlers/followups.py` | `handle_followup`、`_handle_cli_host_followup`、`_cancel_queued_cli_followup`、`handle_interrupt`、`handle_question_answer`、`handle_approval`、`handle_confirmation_setting`、`handle_confirmation_resolve` |
| `tatai/web/handlers/codex.py` | `handle_create_thread`、`handle_board_hook`、`handle_hook`、`record_plugin_activity` |
| `tatai/web/handlers/claude.py` | `handle_create_claude_session`、`handle_claude_answer`、`handle_claude_stop`、`handle_claude_settings`、`handle_claude_approval`、`claude_public_followup`、`handle_claude_followup`、`handle_claude_hook`、`claude_decide`、`handle_claude_wait`、`record_claude_activity` |
| `tatai/web/handlers/antigravity.py` | `handle_create_antigravity_session`、`handle_set_antigravity_transport`、`handle_antigravity_sidecar_poll`、`handle_antigravity_sidecar_complete`、`handle_antigravity_answer`、`handle_antigravity_stop`、`handle_antigravity_settings`、`handle_antigravity_approval`、`antigravity_public_followup`、`handle_antigravity_followup`、`handle_antigravity_hook`、`antigravity_decide`、`handle_antigravity_wait`、`record_antigravity_activity` |
| `tatai/web/handlers/trae.py` | `handle_trae_hook` |

按宿主划分的处理方法放在 `tatai/web/handlers/` 而不是 `tatai/hosts/<宿主>/`：它们调用跨宿主的分发（`launch_cli_followup_spec`、`dispatch_ready_cli_followups`、`resolve_board_session`），宿主包不能依赖这些（第 3 节）。M1-4 定义宿主适配接口后，钩子决策（`claude_decide`、`record_claude_activity` 等）里与 HTTP 无关的部分再抽到宿主包。

### 2.4 `scripts/` 下的平铺模块

"入口"表示被宿主插件、launchd 或其他进程按路径运行（`scripts/<名字>.py`），必须留在原处；它们的实现可以迁走，入口只剩引导和一次调用。状态栏脚本会被复制到数据目录单独运行（`identity.ENV_STATUSLINE_DATA_DIR`），不能依赖 `tatai` 包，保持自包含。

| 模块 | 去向 | 备注 |
|---|---|---|
| `server` | 薄入口 | 第 3 步 |
| `hook`、`claude_hook`、`antigravity_hook`、`trae_hook`、`trae_hook_client`、`relay_launcher`、`antigravity_app_sidecar` | 入口，留在 `scripts/` | 插件与 Sidecar 按路径调用 |
| `claude_statusline`、`antigravity_statusline` | 留在 `scripts/`，自包含 | 被复制运行；服务端对它们的调用（采样、读取）以后经 `tatai/hosts/<宿主>/usage.py` 包一层 |
| `remote_gateway`、`project_lifecycle`、`project_install`、`migrate_data`、`import_observed_sessions`、`trae_install`、`trae_native_probe`、`feishu_bridge`（有 `__main__`） | 入口留在 `scripts/`，实现迁走 | 见下列各自去向 |
| `claude_sessions`、`claude_launch`、`claude_followups`、`claude_hook_dispatch`、`claude_app_wake` | `tatai/hosts/claude/{sessions,launch,queue,hook_events,app_wake}.py` | `claude_app_wake` 只剩 `legacy.py` 在用（附录 A） |
| `claude_integration` | `tatai/hosts/claude/install.py` | |
| `antigravity_sessions`、`antigravity_launch`、`antigravity_followups`、`antigravity_hook_dispatch` | `tatai/hosts/antigravity/{sessions,launch,queue,hook_events}.py` | |
| `antigravity_integration` | `tatai/hosts/antigravity/install.py` | |
| `app_server_bridge`、`app_native_bridge`、`app_questions`、`app_controls`、`board_hook_dispatch` | `tatai/hosts/codex/{app_server,native_bridge,questions,controls,hook_events}.py` | `app_native_bridge` 的投递路径已退役（附录 A），中继探测仍在用 |
| `trae_hook_dispatch`、`trae_integration`、`trae_native_bridge`、`trae_native_install`、`trae_native_transport` | `tatai/hosts/trae/{hook_events,install,native_bridge,native_install,native_transport}.py` | TRAE 在 `server.py` 里只有 `Board.__init__` 的恢复和 `handle_trae_hook` |
| `cli_turn_runner` | `tatai/core/cli_runner.py` | 两家 CLI 共用的运行器；宿主相关的命令拼装（`build_claude_command`、`build_antigravity_command`）以后分到各宿主的 `turns.py` |
| `cli_continuations` | `tatai/core/continuations.py` | 续写合并 |
| `followup_outbox` | `tatai/core/outbox_store.py` | 与 `tatai/core/outbox.py`（视图）区分 |
| `confirmation_gate` | `tatai/core/confirmation.py` | |
| `session_hosts` | `tatai/storage/session_hosts.py` | 宿主身份与 TRAE 钩子传输共用的 sqlite；TRAE 传输部分以后分到 `tatai/hosts/trae/` |
| `observed_sessions` | `tatai/storage/observed.py` | |
| `project_groups`、`folder_picker`、`inline_images` | `tatai/core/{project_groups,folders,inline_images}.py` | |
| `feishu_bridge` | `tatai/integrations/feishu.py` | |
| `service_control`、`service_runtime`、`project_install`、`project_lifecycle`、`connection_lifecycle`、`tunnel_control`、`migrate_data` | `tatai/install/` | 安装相关模块要特别小心：生产安装由它们完成（agent-rules 第 2 节） |
| `remote_gateway` | `tatai/remote/gateway.py` 或删除 | 中继（M3）上线后由调度者决定 |
| `import_observed_sessions` | `tatai/storage/import_snapshot.py` | |

平铺模块整体迁移时用映射文件的 `module_moves`（第 6 节）。注意：`scripts/` 里的入口和别的平铺模块按裸名互相导入（`import claude_sessions`），测试也按裸名导入并对它们打补丁；一个平铺模块迁走后，所有导入它的地方（含测试）都要改，钩子入口在迁走依赖前要先加上第 5 节的引导。

## 3. 依赖关系

### 3.1 分层

从下到上，每层只能导入它下面的层：

1. 标准库；`tatai.identity`、`tatai.paths`。
2. `scripts/` 的平铺模块（按裸名导入；迁移期间的过渡状态）。
3. `tatai.core` 的叶子：`ids`、`prompts`、`uploads`、`workspace`、`transcript_cache`、`followup_state`、`observed`。
4. `tatai.hosts.<宿主>.*`。宿主模块可以导入第 1–3 层和**本宿主**的其他模块；不导入别的宿主，不导入跨宿主分发的 core 模块（`tatai.core.transcripts`、`tatai.core.events`、`tatai.core.outbox`，第 3 步以后还有 `tatai.core.dispatch`、`tatai.core.board`、`tatai.core.watchers`），不导入 `tatai.web` 和 `server`。
5. 跨宿主分发的 core 模块（导入各宿主）。
6. `tatai.web`。
7. 入口 `scripts/server.py`。

这一条规则也写在 `tatai/hosts/__init__.py` 里。原因很实际：分发模块在导入时就导入各宿主模块，宿主模块反过来导入分发模块就是循环导入，`from x import y` 在模块初始化一半时会失败。

### 3.2 已知的循环与解法

| 编号 | 循环 | 现在的处理 | 解法 |
|---|---|---|---|
| C1 | `sync_antigravity_sessions`（Antigravity 元数据刷新）发现会话变空闲时，起线程调用 `dispatch_ready_cli_followups`；后者再调用 `dispatch_antigravity_sidecar_followup` 和 `launch_cli_followup_spec`（宿主层）。 | 第 2 步把它和 `refresh_antigravity_metadata` 留在 `server.py`。 | 第 3 步和分发器一起进 `tatai/core/watchers.py`（第 5 层，可以导入分发器）。M1-4 再拆开：宿主部分只返回"有排队追问可以执行了"（现在的 `dispatch_queued`），由 core 的监视循环去起分发线程；这是代码改动，要在映射文件里逐条说明。 |
| C2 | `Board.record_rollout_event` 起线程调用 `dispatch_ready_cli_followups`。 | 都在 `server.py`。 | `tatai/core/board.py` 导入 `tatai/core/dispatch.py`；分发器的函数都以 `board` 为参数，不需要导入 `board` 模块，因此不成环。 |
| C3 | `tatai.core.transcripts` 导入三家的转录读取；宿主若导入 `tatai.core.transcripts` 就成环。 | 宿主模块只用本宿主的读取函数和 `tatai.core.transcript_cache`。 | 规则 3.1 第 4 条。 |
| C4 | `tatai.core.events` 导入 Claude 与 Antigravity 的 `state`。 | 同上，宿主不导入 `events`。 | 同上。 |
| C5 | `Handler` 的方法调用一切。 | — | 第 6 层，只被入口导入。 |
| C6 | 平铺模块之间：`claude_sessions` 导入 `claude_followups`、`cli_continuations`；`antigravity_followups` 导入 `claude_followups`；`cli_turn_runner` 导入 `claude_launch`、`antigravity_launch` 与两个状态栏脚本，等等。 | 都是裸名导入，暂无环。 | 平铺模块迁移时按 2.4 的去向逐个迁，保持依赖方向：宿主内的模块之间可以互相依赖，跨宿主的（`antigravity_followups` → `claude_followups` 的票据实现）要先抽到 `tatai/core`。 |

### 3.3 测试补丁的耦合

补丁要打在代码查找这个名字的模块上。有两处要特别注意：

- **`AppServerBridge`**。`_is_app_bridge` 读的是所在模块的 `AppServerBridge`，并且专门照顾了测试把它换成 Mock 的情况（`isinstance(cls, type)` 为假时改看 `pending_questions`）。追问路径的构造现在在 `tatai.hosts.codex.turns` 里，测试补丁打在那里；新建 Codex 会话（`handle_create_thread`）仍在 `server` 里构造，测试补丁仍打在 `server`。第 3 步把 `_is_app_bridge` 与 `handle_create_thread` 迁走时，三者要按同一个模块打补丁，迁移前先确认每个打了 `AppServerBridge` 补丁的测试走的是哪条路径（`tests/test_board_http.py` 一个测试里两条路径都有）。
- **`query_app_server`**。`codex_project_for`（项目查找/创建）和 `handle_create_thread`（`project/read`、`thread/start`）用的是同一个替身；`tests/test_chat_tasks.py` 用一个 `side_effect` 同时回答这几种请求。两者迁到不同模块后，这个测试要在两个模块上打同一个替身，所以第 2 步没有单独迁 `codex_project_for`，留到第 3 步和 `handle_create_thread` 同时迁（见 4.3）。

## 4. 后两步的划分

### 4.1 第 2 步：宿主逻辑迁入 `tatai/hosts/`（本次，已完成）

每一项一个提交，每个提交 `make test` 全绿、核对工具无未解释问题。

| 子步 | 内容 | 提交 |
|---|---|---|
| 2a | 共享的叶子：`_set_followup_state`、`pending_cli_followups`、`_is_cli_runner` → `tatai/core/followup_state.py`；`persist_observed` → `tatai/core/observed.py`。宿主模块要用它们，必须先离开 `server.py`。 | `ada45b8` |
| 2b | Claude：钩子输出与停止标记 → `hosts/claude/hooks.py`；桌面端元数据 → `hosts/claude/metadata.py`。 | `e263415` |
| 2c | Antigravity 桌面端通道（唤醒、Sidecar 追问、过期任务、绑定新建会话，及唤醒开关和领取超时）→ `hosts/antigravity/app.py`。测试改为在新模块上关闭唤醒。 | `f4809e7` |
| 2d | Codex 后台工作（rollout 监视、元数据刷新、状态核对、中继重发）→ `hosts/codex/watch.py`。测试的 `native_session_idle`、`relay_health`、`query_app_server` 补丁改到新模块。 | `fb89f3e` |
| 2e | 拆 `launch_cli_followup_spec`（4.2）。 | `5826f22` |
| 2f | 删掉 `server.py` 里只为已迁出代码保留的导入；测试改为从定义模块引用。 | `e80c947` |

本步有意留下的：

- `sync_antigravity_sessions`、`refresh_antigravity_metadata`：循环 C1，见 3.2。
- `codex_project_for`：补丁耦合，见 3.3，随第 3 步的 Codex 处理方法一起迁。
- `Handler` 里按宿主划分的方法：第 3 步。
- 平铺模块（2.4）：工作量和风险都在测试的裸名导入上，建议作为独立任务（"2g"），按宿主一家一个提交，用 `module_moves` 核对；TRAE 的全部代码都在这一类里。

### 4.2 `launch_cli_followup_spec` 的拆分与等价性

原函数约 400 行：先读 spec 和会话、算出 `cwd`、`native` 和沿用的模型/深度（前导部分），然后是 `if provider == 'codex'`、`'claude'`、`'antigravity'` 三个分支，每个分支都以 `return` 结束，最后是 `raise ValueError`。

拆法：

1. 每个分支的函数体**原样**成为宿主函数的函数体：`tatai.hosts.codex.turns:launch_codex_followup`、`tatai.hosts.claude.turns:launch_claude_followup`、`tatai.hosts.antigravity.turns:launch_antigravity_followup`（宿主函数加了一行文档字符串）。
2. 宿主函数的参数正好是分支读到的外层局部变量，由 `tools/verify_move.py --fragment-params <修订> server:launch_cli_followup_spec "provider == 'codex'"` 算出：`board`、`session_id` 按位置，其余按关键字（只能按关键字传）。
3. 原函数的分支体换成一条 `return launch_<宿主>_followup(board, session_id, 名字=名字, ...)`；前导部分和最后的 `raise` 不动。

为什么等价：

- 分支体在新函数里看到的每个名字都和原来指向同一个对象：外层局部变量作为同名参数传入（值相同，`task` 是同一个字典）；全局名字由核对工具在新旧两个模块里逐个解析，确认指向同一定义。分支里的嵌套回调（`_on_codex_fork` 等）原来闭包捕获外层函数的局部变量，现在捕获宿主函数的同名局部变量；分支返回后外层函数不再修改这些变量，所以回调看到的值相同。
- 每个分支都以 `return` 结束，分支之后的代码（只有 `raise`）原来就不会在分支执行后运行，也不会看到分支里赋值的局部变量。
- 返回值原样返回；分支里抛出的异常原样穿过薄壳。

怎么核对：映射文件的 `fragments` 记了这三个分支，`verify_move.py` 把旧分支体（套用映射后）与新函数体逐节点比较，三个都是"相同"，并检查新函数里每个自由名字的指向；薄壳本身是"原地修改"，由 `explained` 条目说明。薄壳的形状（每个分支只有一条 `return`、关键字参数与 `--fragment-params` 完全一致、调用的函数正是 `fragments` 记的目标、宿主函数的参数表没有默认值）另用一段一次性脚本核对过，结果写在 M1-2 的交付报告里；以后同类拆分可以把这项检查并进核对工具。

### 4.3 第 3 步：HTTP 层与薄入口（M1-3，已完成）

目标：`Handler` 拆成路由表加按域的处理模块，`server.py` 只剩入口。迁移前先在 `64ebfa0` 将主目录 `tatai-baseline-2..tatai-baseline-3` 的改动（占位模型名清理与移动端缩放修复）移植进当前结构，并在 `abbdaa5` 修复测试守卫对正在退出的自有子进程的误判；第 3 步搬迁核对从 `64ebfa0` 算起。`server.py` 行数从 `tatai-v1` 的 3738 行、移植后的 3759 行降至 20 行。

| 子步 | 内容 | 风险点 | 核对 | 提交 |
|---|---|---|---|---|
| 3a | core 的看板本体与分发：`Board`、`observation_boundary`、`board_archived` → `tatai/core/board.py`；`launch_cli_followup_spec`、`sticky_model_effort`、`dispatch_ready_cli_followups`、`watch_waiting_followups`、`resolve_board_session`、`terminal_resume_command`、`mark_awaiting_confirmation` → `tatai/core/dispatch.py`；`sync_antigravity_sessions`、`refresh_antigravity_metadata` → `tatai/core/watchers.py`。 | 测试大量使用 `server.Board`、`server.Board.update_followup`、`server.sticky_model_effort`，并对 `server.launch_cli_followup_spec` 打补丁（调用方 `dispatch_ready_cli_followups` 搬走后补丁必须跟过去，否则替身不生效而去启动真实 CLI——守卫会拦下并报出来）。`observation_boundary` 的字面量规则已在映射文件里。 | 纯搬迁，22 个定义 AST 相同。 | `e5c91f1` |
| 3b | 静态资源与常量：`PAGE`、`VENDOR_SCRIPTS` → `tatai/web/static.py`；路径正则 → `tatai/web/routes.py`；长度上限 → `tatai/web/limits.py`；`EVENT_PING`、`EVENT_STREAM_SECONDS` 随 3c 的基础类。 | `PAGE` 在导入时读文件；测试读 `server.PAGE`、`server.MAX_PROMPT_CHARS`。 | 纯搬迁，19 个常量 AST 相同。 | `ccb651b` |
| 3c | `Handler` 的基础方法 → `tatai/web/handler.py` 的基础类；按 2.3 把处理方法搬进 `tatai/web/handlers/*.py` 的混入类（`codex_project_for` → `tatai/hosts/codex/projects.py`、`SIDECAR_NEW_TIMEOUT` 随 Antigravity 混入类迁走；`_is_app_bridge` 实际落点为 `tatai/web/handlers/codex.py` 而非 `tatai/hosts/codex/turns.py`，避免把新建路径的 `AppServerBridge` 与追问路径的 Mock 替身混淆）；`Handler` 定义为这些类的组合，放在 `tatai/web/handler.py`。 | `Handler` 的方法里没有 `super()`（只有 `Board.__init__` 用零参数 `super()`，3a 整类迁移不受影响）；类注解 `server: Board`；测试用 `Handler.__new__(Handler)` 构造处理对象；MRO 里无同名覆盖。`AppServerBridge`、`query_app_server` 的补丁耦合见 3.3：`tests/test_chat_tasks.py` 在 `tatai.hosts.codex.projects` 和 `tatai.web.handlers.codex` 上打同一个替身。 | 60 个定义搬迁，58 个 AST 相同，`Handler` 类壳与 `do_GET`（`RUNTIME` 占位）在映射文件说明；一次性脚本确认 MRO 精确解析原 54 个方法名且无覆盖。 | `9a55390` |
| 3d | 路由表：`do_GET`、`do_POST`、`do_PUT` 的 `if path == ...` / `elif` 链改成 `tatai/web/routes.py` 里的表（`GET_ROUTES`、`POST_ROUTES`、`PUT_ROUTES`）加 42 个路由函数与 `route()`，三个 `do_*` 变成校验 Host 后查表调用；`RUNTIME` 占位随 `/health` 路由迁入 `tatai/web/routes.py`。 | 这是代码改动，不是搬迁：`do_GET` 约 290 行，大部分分支不以 `return` 结束（落到方法末尾）；分支先后顺序决定匹配优先级；Host 校验（`valid_host`）与前置公共处理必须留在查表之前。 | 先在 `c1b5612` 给 `verify_move.py` 增加"函数末尾 if/elif 链且无带值 return 时分支落尾等价于裸 return"规则并配单测；再在 `2c19e6c` 逐分支抽成路由函数，42 个分支 `fragments` 全部 AST 相同，另用脚本逐条核对路由表与旧分支链一致。 | `c1b5612`、`2c19e6c` |
| 3e | 薄入口：`main` 的函数体原样迁到 `tatai/web/app.py:serve()`；`server.py` 只剩 `sys.path` 引导、`RUNTIME` 计算与注入、`main`（调用 `serve()`）和 `if __name__ == '__main__'`，清理掉全部不再使用的导入（含附录 A 记录的 `should_block_tool`），测试改为直接引用定义模块。 | launchd 与 `service_control` 按 `scripts/server.py` 启动，路径不变；`RUNTIME` 必须在导入 `tatai` 之前由 `service_runtime.capture_runtime` 计算（记录进程加载的代码快照）。 | `verify_move` 核对无未解释问题；一次性脚本验证 `tatai.web.app:serve` 函数体与原 `server:main` AST 相同且自由名解析零问题；开发实例 `/health`、`/`、`/api/sessions` 实测 200。 | `70a661a` |

每个子步的验收：`make test` 全绿且守卫日志为空；`python3 tools/verify_move.py --map docs/design/backend-split-map.json <子步前> <子步后>` 无未解释问题；`git diff <子步前> <子步后> -- tests` 只有导入和补丁目标的变化；按 agent-rules 第 3 节起开发实例，`GET /`、`GET /api/sessions` 正常。全部做完后从第 3 步开始前的提交到最后一个提交再跑一次核对。

## 5. 规范

以下是第 1、2 步实际采用的做法。

**路径与标识。** 运行时路径只在 `tatai/paths.py`，产品标识只在 `tatai/identity.py`。使用处按模块属性读取：`from tatai import paths` 然后写 `paths.DATA_DIR`；不写 `from tatai.paths import DATA_DIR`（复制出来的名字不会跟着测试补丁变）。函数自己有名为 `paths` 的局部变量或参数时，写全名 `tatai.paths.X`（模块顶部 `import tatai.paths`）。迁移时顺手把写死的值换成 `identity.X`，映射文件用字面量规则说明，并且只在目标常量正好等于那个值时成立。`paths.py` 的派生路径在导入时算好，不跟随被补丁的父目录：测试改了 `DATA_DIR` 又需要别的上传目录时，`UPLOADS_DIR` 也要一起补丁。

**测试补丁的规范位置。** 补丁打在代码查找这个名字的模块上：

- 路径：`patch.object(paths, 'DATA_DIR', tmp)`（`from tatai import paths`），不打在 `server` 上。
- 被调用的协作对象（`query_app_server`、`AppServerBridge`、`native_session_idle`、`relay_health`、开关和超时常量等）：打在调用它的代码现在所在的模块上，例如 `patch.object(codex_watch, 'native_session_idle', ...)`、`patch.object(codex_turns, 'AppServerBridge')`、`patch.object(antigravity_app, 'ANTIGRAVITY_WAKE_ENABLED', False)`。
- 对模块对象本身的属性打补丁（`server.time.sleep`、`server.cli_turn_runner.CliTurnRunner`、`server.claude_statusline.trigger_background_sample`）在哪里都生效，可以不改。
- 测试调用已迁走的函数时，从定义它的模块引用（`codex_watch.reconcile_observed_status(...)`）；`server.py` 不为测试保留用不到的导入。
- 只改导入、引用和补丁目标，不改断言。替身打错地方时，守卫通常会拦下真实命令（例如真实的 `codex app-server` 或 `open -a Antigravity`）并让整次运行失败，所以搬迁后一定跑全量。

**入口如何找到 `tatai`。** `scripts/server.py` 按路径运行，Python 自动把 `scripts/` 放在 `sys.path[0]`，平铺模块因此能按裸名导入。`tatai/` 与 `scripts/` 同在检出根（或发布目录）下，入口在导入 `tatai` 之前执行：

```python
if str(Path(__file__).resolve().parents[1]) not in sys.path:
    sys.path.insert(1, str(Path(__file__).resolve().parents[1]))
```

放在第 1 位而不是第 0 位，是为了让 `scripts/` 里的平铺模块继续优先。`tatai/` 里的模块在迁移期间仍按裸名导入平铺模块（`import claude_sessions`），依赖入口已把 `scripts/` 放上 `sys.path`；测试同样先把 `scripts/` 插到 `sys.path` 最前面。新的入口如果要导入 `tatai`，照抄这两行。目前钩子入口（`claude_hook.py` 等）不导入 `tatai`。

**运行时打包。** 安装器把 `tatai/` 复制进每个发布目录（`project_install.PAYLOAD_DIRS`），运行时版本覆盖 `tatai/`（`service_runtime.BUILD_DIRECTORIES`），没有 `tatai/` 的旧发布版本号不变，可以回滚。新增子包不需要改打包；新增顶层目录才需要。`tests/test_runtime_package.py` 组装发布目录并从中启动服务，它通过就说明发布目录里的导入能工作。

**模块写法。** 新模块第一行是说明它管什么的文档字符串；导入分三组（标准库、`scripts/` 平铺模块、`tatai`），组内按字母序；定义原样搬入，不改名、不改注释、不重排。`server.py` 改为从新模块导入它仍在使用的名字，删掉只有迁走的代码才用的导入。

**提交。** 一个主题一个提交，提交信息说明迁了哪些定义、去了哪个模块、核对结果（多少个定义、是否 AST 相同）、测试改了什么。每个提交都要 `make test` 全绿、核对工具无未解释问题。

## 6. 搬迁核对与映射文件

核对工具 `tools/verify_move.py` 比较两个修订里 `scripts/`、`tatai/` 下的全部顶层函数、类、方法和模块常量：

```sh
python3 tools/verify_move.py --map docs/design/backend-split-map.json <旧修订> <新修订>
python3 tools/verify_move.py --brief <旧修订> WORKTREE        # 未提交的工作区
python3 tools/verify_move.py --fragment-params <修订> server:launch_cli_followup_spec "provider == 'codex'"
```

退出码 0 表示没有未解释的变化。映射文件 `docs/design/backend-split-map.json` 的字段：

- `rules`：允许的改名。`{"from": "DATA_DIR", "to": "paths.DATA_DIR"}` 这类名字规则只在新旧名字解析到同一定义、且新名字没有被局部变量遮住时成立；`where` 把规则限定在某个模块或定义上（限定的规则优先）；`literal` 规则把字面量换成 `identity` 常量，只在常量值正好相同时成立。
- `moves`：工具按名字找不到去向时，显式写 `"旧模块:名字": "新模块:名字"`。
- `module_moves`：整个模块换了路径（平铺模块迁进 `tatai` 时用），模块里的定义随之跟踪。
- `fragments`：从函数里抽出的分支，`{"old": "模块:函数", "test": "分支条件", "new": "模块:新函数"}`；工具比较分支体与新函数体，要求分支以 `return`/`raise` 结束。
- `explained`：不是纯搬迁的变化逐条说明原因（定义、顶层语句、注释三类）。

核对的起点：第 2 步从移植完成的提交 `9bce4f3` 算起，这样移植带来的功能改动不会混进搬迁核对。`fragments` 只在起点修订里还有原分支时才找得到；从拆分之后的修订开始核对会报"找不到片段"，这时以完整区间的结果为准。

## 7. 不做的事

- 不修 bug、不删死代码、不改命名、不重排函数内部逻辑、不改注释（发现的问题记在附录和交付报告里）。
- 不改对外接口：HTTP 路径与返回内容、文件格式、日志内容、进程与线程模型、`scripts/<名字>` 的路径都不变。
- 拆分期间不引入宿主适配接口（M1-4）、会话来源字段（D12）、权限三档（D7）；这些是行为改动，在拆分之后做。
- 不追求"每个文件不超过 800 行"，先按职责切开（D3）。
- 不改 `tatai/remote/`、`plugins/`、前端的传输层与中继代码。

## 附录 A　死代码与遗留路径（留给以后清理）

线索来自 `docs/status/host-matrix.md` 的 G14，以及拆分时的观察。本表只记录，不删除。

| 位置 | 内容 | 依据 |
|---|---|---|
| `tatai/hosts/claude/legacy.py` | `CLAUDE_UNSUPPORTED`、`claude_app_wakes`、`wake_claude_app_sessions`、`claude_handoffs`、`BOARD_IMAGE_PATH`、`handoff_prompt`、`hand_off_stale_claude_followups`：把看板追问排进 Claude `Stop` 钩子的队列、唤醒空闲的 Claude App 会话、把无法送达的追问交给新开的终端会话（screen）。 | 运行中的看板不调用；只有测试在用（G14）。 |
| `scripts/claude_app_wake.py` | 只被 `legacy.py` 使用。 | 同上。 |
| `scripts/claude_followups.py` 的队列投递部分 | 钩子等待票据和偏好仍在用；排队投递随 `legacy.py` 一起退役。 | G14。 |
| Claude 钩子的 `--rewake` 监听 | 旧的唤醒方案。 | G14。 |
| `scripts/antigravity_launch.py` 的 `launch` | 新建会话已改走 Sidecar 或 `agy -p`。 | G14。 |
| `scripts/app_native_bridge.py` 的 `AppNativeBridge` 投递 | 没有任何代码再构造 `AppNativeBridge`，所以 `tatai.hosts.codex.watch.retry_waiting_followups`（只处理 `AppNativeBridge` 状态）实际上不会做任何事；同一模块的 `relay_health`、`native_session_idle` 仍在用。 | G14；`grep "AppNativeBridge("`。 |
| `hooks/hooks.json` | 仓库根的遗留钩子配置，安装器不打包。 | G14。 |
| `scripts/server.py` 导入的 `should_block_tool` | 拆分之前就已不用（已在第 3 步 `3e` / `70a661a` 随薄入口清理）。 | 拆分时的未用导入检查。 |
| `tatai/web/routes.py` 的 `RUNTIME = None` 占位 | 由入口 `scripts/server.py` 在导入时写入；若未来新增不经 `scripts/server.py` 直接调用 `tatai.web.app.serve()` 的入口，需显式传入或初始化 `RUNTIME`，否则 `/health` 读取 `RUNTIME['pid']` 会失败。 | 第 3 步 `3c`–`3e` 拆分时的观察。 |

另外三处不是死代码但值得以后顺手处理：`scripts/antigravity_statusline.py` 的 `probe_Snapshot` 函数名大小写不合惯例（服务端按这个名字调用）；`tatai.hosts.antigravity.app` 里 `SIDE_CAR_CLAIM_TIMEOUT` 与 `tatai.web.handlers.antigravity` 的 `SIDECAR_NEW_TIMEOUT` 拼写不一致；`tatai.web.handlers.codex._is_app_bridge` 因与新建路径 `AppServerBridge` 测试补丁耦合暂留在 `tatai/web/handlers/codex.py`（未迁到 `tatai/hosts/codex/turns.py`），待 M1-4 宿主适配接口统一收口。

## 附录 B　仍然写死产品标识的模块

D2 要求运行时标识只出现在 `tatai/identity.py`。下列平铺模块仍自己写着旧值（`session-board`、`SessionBoard`、端口 50542–50544、`BOARD_*` / `SESSION_BOARD_*` 环境变量名、`~/.codex/session-board-ui`），迁进 `tatai` 时一并换成 `identity.X`，并在映射文件里写字面量规则：

`antigravity_app_sidecar`（它自己的 `DEFAULT_PORT = 50544`）、`antigravity_followups`、`antigravity_hook`、`antigravity_integration`、`antigravity_launch`、`antigravity_sessions`、`antigravity_statusline`、`app_native_bridge`、`app_questions`、`app_server_bridge`、`claude_followups`、`claude_hook`、`claude_integration`、`claude_sessions`、`claude_statusline`、`cli_continuations`、`cli_turn_runner`、`confirmation_gate`、`feishu_bridge`、`hook`、`import_observed_sessions`、`migrate_data`、`project_install`、`relay_launcher`、`remote_gateway`、`service_control`、`session_hosts`、`trae_hook`、`trae_hook_client`、`trae_install`、`trae_integration`、`trae_native_install`、`trae_native_transport`、`tunnel_control`。

例外：两个状态栏脚本会被复制到数据目录单独运行（`install_user_status_line`），各钩子入口在宿主进程里按路径运行，都不能假定 `tatai` 可导入；它们的标识值要在切换时（M4-7）单独处理（例如由安装器写入或经环境变量传入，届时再定）。`server.py` 里剩下的 `SessionBoard` 字样都在日志内容里，按"日志内容不变"保留到 M4-7。
