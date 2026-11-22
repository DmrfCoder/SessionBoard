# Antigravity 审批接入验证脚本

`agy_acp_permission.py`，只用标准库。通过 `agy acp`（Agent Client Protocol，stdio 上的 JSON-RPC）跑一轮，答复 agent 发来的 `session/request_permission`。验证结论见 `docs/design/approval-feasibility.md` 的 Antigravity 一节。

## 运行前

- 在 `$TMPDIR` 下新建一个空目录，在里面运行；先清掉看板注入的环境变量（`agent-rules.md` 第 3 节）。
- 看板的 Antigravity 插件**无法**只对一次 `agy` 调用禁用（插件开关在 CLI 的 `config.json` 里；换 `--app-data-dir` 等于换配置目录，按规则不做）。所以 `session/new` 一旦创建会话，插件钩子就会把它报给正在运行的看板。为了不在看板上反复新增条目，可以先 `--probe` 建一个会话，之后都用 `--resume <会话ID>` 复用它。
- macOS 的 `$TMPDIR` 在 `/var/folders/...`，它是 `/private/var/...` 的符号链接。用未解析的路径作 cwd 时，Antigravity 会把工作区里的文件当成工作区外（`accept-edits` 不会自动放行）。需要验证 `accept-edits` 时请传 `--cwd "$(pwd -P)"`。
- 本机当前网络下 `agy -p` 会因「账号在当前地区不可用」被资格检查拦下，但 `agy acp` 能正常跑回合。

## 用法

```sh
# 不调用模型：initialize + session/new，打印会话模式、模型列表和能力
python3 agy_acp_permission.py --probe

# 一轮真实回合（默认模型 gemini-3.8-flash-low）
python3 agy_acp_permission.py --resume <会话ID> --mode default --decide allow_once --prompt '运行命令 python3 -c "print(42)"'
python3 agy_acp_permission.py --resume <会话ID> --mode accept-edits --decide reject_once --prompt '...'
python3 agy_acp_permission.py --resume <会话ID> --decide allow_once --delay 900 --prompt '...'   # 挂起 15 分钟
python3 agy_acp_permission.py --resume <会话ID> --decide never --cancel-after 20 --prompt '...'  # 挂起时 session/cancel
python3 agy_acp_permission.py --resume <会话ID> --decide never --crash-after 15 --prompt '...'   # 模拟看板进程崩溃
python3 agy_acp_permission.py --resume <会话ID> --inspect                                       # 不调用模型：恢复后 10 秒内收到什么
python3 agy_acp_permission.py --skip-permissions --resume <会话ID> --prompt '...'               # turbo：agy acp --dangerously-skip-permissions
```

- `--mode`：`default` / `accept-edits` / `auto` / `plan`（来自 `session/new` 返回的 `availableModes`）。
- `--decide` 是逗号分隔的列表，按请求顺序取用，最后一项重复：`allow_once` / `allow_always` / `reject_once` / `reject_always` / `cancelled` / `never`。agent 没提供某种选项时（实测只给了 `allow_once` 和 `reject_once`），对应的 `optionId` 为空。
- 收发的每一行都写进 `--log`（默认 `./acp-<时间>.jsonl`）。
- 会产生什么：一个 Antigravity CLI 会话（会被看板插件报告给运行中的看板），以及模型执行的操作。
- 模型调用：每次真实运行 1 轮；`--probe` 不调用模型。
