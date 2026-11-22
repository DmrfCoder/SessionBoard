# Claude 审批接入验证脚本

两个脚本，只用标准库，验证结论见 `docs/design/approval-feasibility.md` 的 Claude 一节。

## 运行前

- 在 `$TMPDIR` 下新建一个空目录，在里面运行。
- 必须先清掉看板注入的环境变量（`docs/execution/agent-rules.md` 第 3 节的 `$CLEAN`），并且建议再去掉所有 `CLAUDE_CODE_*` 和 `CLAUDE_PID`，否则子进程会关联到调度它的会话。
- 两个脚本都默认用 `--settings '{"enabledPlugins":{"session-board-claude@session-board-local":false}}'` 只对本次调用禁用看板插件，所以实验会话不会被生产看板收录。这一写法已实测（`get_hooks_listing` 返回空列表，`SessionStart` 不再触发）。

## claude_stdio_permission.py：流式控制协议（推荐方案）

以 `claude -p --input-format stream-json --output-format stream-json --verbose --permission-prompt-tool stdio` 启动一轮，先发 `initialize` 控制请求，再发用户消息；收到 `control_request`（`subtype: can_use_tool`）后按参数答复 `control_response`。

```sh
python3 claude_stdio_permission.py --prompt '运行命令 python3 -c "print(42)"' --decide allow
python3 claude_stdio_permission.py --prompt '...' --mode acceptEdits --decide deny --message '不要运行命令'
python3 claude_stdio_permission.py --prompt '...' --decide always          # 回传建议的规则，目标改为 session
python3 claude_stdio_permission.py --prompt '...' --decide allow --delay 900
python3 claude_stdio_permission.py --prompt '...' --decide never --interrupt-after 20
python3 claude_stdio_permission.py --prompt '...' --decide never --crash-after 15   # 模拟看板进程崩溃
python3 claude_stdio_permission.py --resume <会话ID> --fork --session-id <新UUID> --prompt '...'
```

- `--decide` 是逗号分隔的列表，按请求顺序取用，最后一项重复：`allow` / `always` / `deny` / `deny-interrupt` / `never`。
- 收发的每一行都写进 `--log`（默认 `./wire-<时间>.jsonl`），旁边的 `.pid` 文件是 claude 进程号。
- 会产生什么：一个 Claude 会话（记录在 `~/.claude/projects/<目录名>/` 下），以及模型执行的操作（例如创建文件、运行命令）。
- 模型调用：每次运行 1 轮（默认 `--model haiku`，一句话提示词）。一轮里模型通常会发 2–3 次 API 请求（调用工具、再根据结果回答）。`--crash-after` 那种情况下，CLI 把审批失败当作拒绝，模型会再尝试几步才结束，请求次数更多。

## hook_gate.py：钩子路径

作为 `--settings` 里的命令钩子使用，按 `STATE_DIR/decision` 文件（内容 `allow`、`deny` 或 `deny:<说明>`）决定。

```sh
W=<本目录绝对路径>; S=$PWD/state; mkdir -p $S
# 1) PermissionRequest 钩子挂起等待（纯 -p，没有权限宿主）
claude -p --output-format stream-json --verbose --permission-mode default --model haiku \
  --settings "{\"enabledPlugins\":{\"session-board-claude@session-board-local\":false},\"hooks\":{\"PermissionRequest\":[{\"matcher\":\"*\",\"hooks\":[{\"type\":\"command\",\"command\":\"python3 $W/hook_gate.py permission-wait $S 900\",\"timeout\":1000}]}]}}" \
  -- '运行命令 python3 -c "print(42)"'
# 另开终端：printf allow > state/decision

# 2) PreToolUse 返回 defer，-p 进程以 stop_reason=tool_deferred 退出；写入决定后不带提示词恢复
claude -p --output-format stream-json --verbose --permission-mode default --model haiku \
  --settings "{\"enabledPlugins\":{\"session-board-claude@session-board-local\":false},\"hooks\":{\"PreToolUse\":[{\"matcher\":\"Bash\",\"hooks\":[{\"type\":\"command\",\"command\":\"python3 $W/hook_gate.py pretool-defer $S\",\"timeout\":30}]}]}}" \
  -- '运行命令 python3 -c "print(42)"'
printf allow > state/decision
claude -p --resume <上一步的 session_id> --output-format stream-json --verbose --permission-mode default --model haiku \
  --settings '<同上>' < /dev/null
```

- 钩子收到的负载和输出写进 `STATE_DIR/hook-log.jsonl`。
- 模型调用：用法 1 是 1 轮；用法 2 是 2 轮（挂账一轮、恢复一轮）。
