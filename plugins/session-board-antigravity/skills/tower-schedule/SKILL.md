---
name: tower-schedule
description: 创建和管理 Tower 原生定时任务与有界异步守望，释放长任务等待并查询真实注册和执行结果。
---

# Tower 原生定时任务

定时提醒/巡检使用本插件脚本，不手搓 launchd/crontab，不在业务仓写调度脚本。可在隔离 Worktree 内直连正在运行的 Tower 注册并立即生效；这是控制面操作，无需合回业务代码。仅永久/周期定时任务首次创建须用户授权任务内容与频率，创建成功必须回传真实 `job_id` 和 `next_run_at`，不要把计划或 HTTP 请求发出当作已生效。

将 `/path/to/plugin` 替换为本 Skill 所在目录向上两层的插件绝对路径。入口统一为：

```sh
/bin/sh "/path/to/plugin/scripts/run-python.sh" -B "/path/to/plugin/scripts/tower_schedule.py" list --format json
```

三种模式（以下命令均接在上述 Python 脚本路径后）：

- 唤醒原会话：`create --name "检查实验" --in 10m --target-kind session_followup --session-id <UUID> --prompt "检查实验并总结"`
- 新建独立会话：`create --name "每日分析" --cron "0 10 * * *" --timezone Asia/Shanghai --target-kind new_session --host codex --cwd /absolute/project --prompt "分析昨日结果"`
- 托管轻量巡检：`create --name "服务巡检" --every 5m --target-kind script_check --script-type py --script-file /absolute/check.py --condition exit_nonzero --notify-policy on_trigger`

脚本内容通过 API 托管到 Tower 数据目录，不依赖原脚本路径长期存活；仅提交可信脚本。复杂配置（静默时段、异常联动、模型/编队、引用会话）使用 `--json '{...}'` 或 `--json-file /absolute/job.json`，字段为原生 API 的 `target_config` 等结构。不要绕过 `TOWER_SCHEDULE_SPAWN_DEPTH` 的继承限制。

管理：`get <job_id>`、`update <job_id> --name "新名称"`、`pause <job_id> --reason "暂停"`、`resume <job_id>`、`delete <job_id>`、`run-now <job_id>`、`runs [job_id] --limit 50`；预览：`preview --cron "0 10 * * *" --timezone Asia/Shanghai --count 5`。立即试跑、修改和删除前确认用户意图，发起后检查运行台账，不把触发成功当作真实执行终态。

仅用本机 127.0.0.1 与安全 token 鉴权；`--data-dir` / `--port` 可指定实例，支持 TOWER/TATAI/BOARD 数据目录和端口环境变量。未连接或鉴权失败停止并报告，不转用系统定时器、不持续盲重试。远程分享访客不允许管理。

## 跨会话协同：原生等待另一个 Tower 会话收口（首选 `--watch-session`）

等待另一个 Tower 会话执行完成（含其自动合回、主干部署、部署后自动回调与自有子守望）或遇到阻塞时，**必须使用原生 `--watch-session` 会话守望**，禁止手写 Python/Shell 脚本轮询或解析 `/api/sessions/.../worktree/status`、`/messages` 内部原始字段（防止误把回调终态 `dispatched` 等内部字段当成忙碌而长期空转）。若刚通过一次性 `session_followup` 向目标会话派单，传入 `--delivery-job-id <派单job_id>` 让 Tower 一并跟踪派单投递与消费；目标会话遇到审批/提问/检查点阻塞、失败或合回部署收口时会立刻唤醒原会话。

```sh
watch --name "等待目标会话收口" --session-id <原会话UUID> --watch-session <目标会话UUID> --delivery-job-id <派单job_id> --every 30s --settle-seconds 10 --prompt "读取目标会话最新回执并继续验收，禁止重复派单" --ttl 4h --chain-ttl 8h --max-wakeups 8
```

如需忽略部署阶段或目标会话的子守望，可追加 `--no-wait-deploy` 或 `--no-wait-watches`。

## 外部长异步任务：提交 → 守望 → 释放回合

统一以 **3 分钟**为时间尺度分界线：≤ 3 分钟可在回合内短等；> 3 分钟或耗时不可控的 Hive/Spark/TQS、CI、云真机、长构建等外部异步任务，禁止回合内干等、持续探针轮询或调用宿主定时器。提交后持久化已有外部作业 ID 与续跑动作，必须使用 `watch` 注册异步守望，确认真实回执后立即释放当前回合；不要重复提交外部作业。

已授权任务推进中及无人值守触发回合的异步守望免弹窗，无需再次请求人工授权。守望单阶段默认 4 小时、整链默认 8 小时、默认最多 8 次模型唤醒（硬顶 20 次），链路共享预算不得绕过；长任务过夜档可按需用 `--chain-ttl` 申请最高 24 小时，单段 `--ttl` 硬顶也为 24 小时。未指定整链窗口且单段超过 8 小时时，整链默认自动拉齐到单段窗口。进入新阶段可在整链剩余额度内自动获得新单段等待窗口；原地无进展连续续等，条件/观测守望达 2 次、定时接力达 3 次时自动停靠熔断。达到整链上限或唤醒预算耗尽时，最后一次唤醒要求汇报并进入停靠态，等待人工续期，不得换根绕过预算。轻量条件检查未命中不唤醒模型。普通定时任务的派生限制仍保留。

外部平台异步作业（Hive/Spark/TQS/Aeolus/CI/云真机等）（包括工单、审批、查询、构建）标准使用 `--condition observe` 状态观测模式。探针只查询状态并输出 `{"state": "...", "detail": "..."}`：离散状态放 `state`，进度、耗时放 `detail`，勿硬编码 `SUCCESS|FAILED` 终态列表。`exit 0` 表示成功取得当前状态；查询、鉴权或解析失败直接非 0 退出并透传 stderr。Tower 本地缓存已确认运行态，出现未缓存新态或已缓存运行态详情连续 12 次且至少 30 分钟冻结时调用极轻语义裁判；停滞复核按输出阶段重置额度，裁判不可用不消耗有效裁决额度，按 5 分钟冷却重试并有界兜底唤醒；裁判不可用且状态离开基线时采用失败安全兜底唤醒，受唤醒预算限制。

```sh
watch --name "外部查询状态观测" --session-id <UUID> --external-ids "已有任务ID" --script-type py --script-file /absolute/observe.py --condition observe --every 2m --prompt "复用已有任务取结果，禁止重提" --ttl 4h --chain-ttl 8h --max-wakeups 8
```

Shell 探针也会静态拦截 `2>/dev/null`、`&>/dev/null`、`2>&-` 等吞错写法；Python 拦截 `stderr=DEVNULL` 与捕获但未读取的 `PIPE`。不得将查询错误伪装成健康等待。

文件出现、进程退出等确定性本地布尔判断继续用 `--condition exit_zero`；CLI 未指定条件时仍默认此模式。

推荐条件守望：退出码 `0` 表示就绪并唤醒；`1` 表示健康等待，建议向 stdout 输出简短心跳；`>=2` 或 stderr 中的致命执行/传输报错表示探针失败。连续失败默认 3 次熔断为 `paused_error`，并按剩余预算诊断唤醒一次。

条件模式默认做语法校验与单次试跑预检，失败或已就绪会拒绝注册；确需跳过试跑可传 `--no-preflight`（静态语法校验仍保留）。严禁吞掉子进程 `stderr`：使用 `capture_output=True` 时须读取并透传至 `sys.stderr`，避免将执行故障误报为等待。

```sh
watch --name "本地结果文件守望" --session-id <UUID> --summary "等待本地结果文件" --script-type py --script-file /absolute/check.py --every 2m --condition exit_zero --prompt "读取已生成的本地文件并汇总" --dedupe-key query-result --ttl 4h --chain-ttl 8h --max-wakeups 8
```

兜底有界接力（仅当状态必须借助浏览器、MCP 或模型判断时使用）：

```sh
watch --name "查询结果复查" --session-id <UUID> --summary "复查已有查询" --external-ids "3047674" --in 10m --prompt "检查已有作业，未就绪在同一因果链续挂 watch，已就绪拉取结果" --dedupe-key query-result
```

运行中或停靠中的守望支持前端一键续期，或 `extend <job_id>`：默认加 4 小时、6 次唤醒。可用 `extend <job_id> --by 4h --add-wakeups 6` 显式指定，`--by` 范围 300–86400 秒，`--add-wakeups` 范围 0–20；续期后核对真实回执。自动续挂不等于人工续期，不得自行续期绕过停靠护栏。

上述示例接在统一 Python 脚本入口之后。支持 `--json` / `--json-file` 原生 API 配置；条件模式自动构造原会话 `escalate_target`，也可提供 `--stage`、`--artifact-paths`、`--next-action` 等交接信息。成功必须回传 `job_id`、`root_run_id`、`next_run_at`、`expires_at`，缺少合法回执不得宣称已注册。

自动继承 `TOWER_SCHEDULE_ROOT_RUN_ID`、`TOWER_SCHEDULE_SPAWN_DEPTH`、`TOWER_SCHEDULE_JOB_ID`、`TOWER_SCHEDULE_RUN_ID`；环境因果链根优先于显式根标识，不得用新根逃逸预算。可用 `list --job-kind async_watch --root-run-id <root_run_id>` 查看链路。

普通人工追问不会自动暂停活跃守望，入口会附带 `<tower-async-watch-status>` 活跃守望快照交由主模型自主决策：与守望对应的外部作业无关、仅提问讨论或只需了解现状时不要修改守望；若本轮将提前执行守望后续动作、提前收尾或取消/替换对应外部作业，须先调用 `delete <job_id>` 注销守望（仅中途干预且后续仍需继续等待时用 `pause <job_id>` 暂停，已暂停且确认需续等时用 `resume <job_id>` 恢复）并核对回执；多 Agent 协同由主控在派单第一步统筹落实。暂停或注销会自动作废尚未投递的排队唤醒并退回未消耗的唤醒预算。仅手动点击「停止」按钮会由入口直接暂停关联守望并作废排队唤醒。

## 回调待处理与可靠恢复

守望命中先持久化结果事件，进入 `callback_pending`，目标会话接单或入队确认后才核销；不会等待业务跑完或因业务耗时而强杀回合。会话忙碌会排队，瞬态故障有界退避重试；检查点、归档、已回收工作区或重试耗尽进入死信，仍保留 `callback_pending`。看板未读与待处理卡是无条件兜底，飞书仅为可选尽力通知。

先读 `get <job_id> --format json` 的待投递结果与原因，核实外部真实状态，禁止重新提交外部副作用。经用户明确确认后可操作：

- 重投：`redeliver <job_id>`。归档会话需明确确认并加 `--allow-unarchive`；恢复已回收工作区需明确确认并加 `--allow-restore-worktree`，自动回调绝不擅自恢复。
- 转交已有会话：`transfer <job_id> --target-session-id <UUID>`。
- 转交新会话：`transfer <job_id> --new-session --host codex --cwd /absolute/project`（host/cwd 可选，仅用于新会话）。

恢复仅重投同一结果事件，不能盲重做外部提交；不得自动切换到未经可用性、权限合规与同会话幂等验证的备用宿主或通道。每次操作后核对 API 真实回执。
