# Codex 审批接入验证脚本

`codex_approval_spike.py`，只用标准库。通过 `codex app-server --listen stdio://`（JSON-RPC，一行一条消息）跑一轮，按参数答复服务端发来的审批请求。验证结论见 `docs/design/approval-feasibility.md` 的 Codex 一节。

## 运行前

- 在 `$TMPDIR` 下新建一个空目录，在里面运行；先清掉看板注入的环境变量（`agent-rules.md` 第 3 节）。
- 不要设置 `CODEX_HOME`。脚本只用命令行参数改变单个 app-server 进程的行为，不写 `~/.codex/config.toml`。
- 脚本默认给 app-server 加 `--disable hooks`，本进程不加载任何钩子，看板的 Codex 插件不会把实验线程报给生产看板。注意：`-c 'plugins."session-board@personal".enabled=false'` 不起作用（`hooks/list` 仍列出插件钩子），本任务前几次实验用的就是这个写法，那些线程被生产看板收录了。
- 一定要用 `--model` 指定便宜的模型（本机默认是最贵的那档）。实验用的是 `gpt-6-luna` + `--effort low`。
- 不要回答 `acceptWithExecpolicyAmendment`：它会把规则写进你的持久执行策略。

## 用法

```sh
# 不调用模型：协议握手、模型列表、权限配置档，以及各 approvalPolicy × sandbox 组合是否被接受（ephemeral 线程）
python3 codex_approval_spike.py --probe

# 一轮真实回合
python3 codex_approval_spike.py --model gpt-6-luna --approval untrusted --sandbox workspace-write \
  --decide accept --ephemeral --prompt '运行命令 python3 -c "print(42)"'
python3 codex_approval_spike.py ... --decide decline
python3 codex_approval_spike.py ... --decide acceptForSession          # 同一会话内同类命令不再询问
python3 codex_approval_spike.py ... --decide accept --delay 900          # 挂起 15 分钟后批准
python3 codex_approval_spike.py ... --decide never --interrupt-after 20  # 挂起时 turn/interrupt
python3 codex_approval_spike.py ... --decide never --crash-after 15      # 模拟看板进程崩溃
python3 codex_approval_spike.py --resume <线程ID> ...                     # thread/resume 已有线程

# 不调用模型：读取某线程最后几轮的状态，再 thread/resume 一次，看服务端会不会补发审批
python3 codex_approval_spike.py --inspect <线程ID> --approval untrusted --sandbox read-only
```

- `--decide` 是逗号分隔的列表，按请求顺序取用，最后一项重复：`accept` / `acceptForSession` / `decline` / `cancel` / `never`。
- 收发的每一行都写进 `--log`（默认 `./rpc-<时间>.jsonl`）。
- 会产生什么：一个 Codex 线程（不加 `--ephemeral` 时写入 `~/.codex/sessions/`），以及模型执行的操作。
- 模型调用：每次真实运行 1 轮；`--probe` 和 `--inspect` 不调用模型。
