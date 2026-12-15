---
name: tower-schedule
description: 创建和管理 Tower 原生定时提醒、周期 AI 会话与托管脚本巡检，查询真实注册与执行结果。
---

# Tower 原生定时任务

定时提醒/巡检使用本插件脚本，不手搓 launchd/crontab，不在业务仓写调度脚本。可在隔离 Worktree 内直连正在运行的 Tower 注册并立即生效；这是控制面操作，无需合回业务代码。首次创建须用户授权任务内容与频率，创建成功必须回传真实 `job_id` 和 `next_run_at`，不要把计划或 HTTP 请求发出当作已生效。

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
