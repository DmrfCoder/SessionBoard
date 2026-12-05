---
name: read-tower-session
description: 按 Tower 会话 ID 读取另一会话的最新消息或完整记录，覆盖单 Agent、多 Agent 和从单 Agent 切换到多 Agent 的会话。
---

# 读取 Tower 会话

使用 Tower 详情页「复制会话 ID」提供的 ID。优先用本插件的读取脚本，单 Agent 会话开启编队后，后续角色回复、交接和终验会汇总到 Tower 编队账本。单独读取宿主原生日志容易漏掉这些消息。

从当前 `SKILL.md` 所在目录向上两层找到插件根目录，将下列命令里的 `/path/to/plugin` 换成该目录的绝对路径，将示例 UUID 换成目标会话 ID。

```sh
/bin/sh "/path/to/plugin/scripts/run-python.sh" -B "/path/to/plugin/scripts/read_session.py" c30951b5-7c3f-5585-a56e-07117057835d
```

默认显示最近 30 条精简消息。用 `--tail 10` 读取最近 10 条，用 `--since 30` 跳过当前消息流的前 30 条。用 `--all --include-steps --full` 读取全部可用记录、过程和完整正文，用 `--format json` 获取结构化记录。离线时可读取已写入编队账本的记录。
