# 实施代理通用规则

每个实施代理开工前必须读完本文件。规则和任务说明冲突时，以任务说明为准；任务说明没提到的，一律按本文件。

背景：这个仓库的主人每天都在用装在本机上的「生产看板」（由仓库主目录安装而来），并且同时有别的会话在主目录里改代码。你的工作绝不能影响生产看板、主目录和主人的宿主配置。

## 1. 工作位置与分支

- 你在一个隔离的 git worktree 里。第一步执行 `git checkout -B task/<任务号> tatai-v1`，并用 `git log -1 --oneline` 确认基线正确。
- 只在两处写文件：你自己的 worktree（`git rev-parse --show-toplevel` 的输出）和系统临时目录（`$TMPDIR`、`/tmp`）。
- **不要**修改 `/Users/jingang/cdProjects/SessionBoard`（主目录）和 `/Users/jingang/cdProjects/Tatai`（集成目录）里的任何文件。
- 在任务分支上本地提交，小步提交。**不要** push，不要改动 `main`、`main-wip`、`tatai-v1` 这三个分支，不要改 git 配置。
- 提交信息用英文祈使句，说明做了什么和为什么（参考 `git log` 里已有的风格）。结尾按你自己上下文里给出的署名行处理；没有给出时不加。

## 2. 禁止触碰的东西

- 不运行任何会改动系统的安装/生命周期命令：`scripts/project_lifecycle.py` 的 `install` / `restart` / `uninstall` / `*-enable` / `*-disable`，`scripts/project_install.py --apply`，以及任何 `launchctl` 写操作。
- 不写入、不删除生产数据目录 `~/.codex/session-board-ui`。只有任务说明明确允许时才可以**只读**访问。
- 不修改宿主的配置和数据：`~/.claude`、`~/.codex`（除上一条的只读例外）、`~/.gemini`、`~/Library/Application Support/` 下各宿主目录、`~/Library/LaunchAgents`。不安装、不卸载、不升级任何宿主插件。
- 不调用生产看板（`127.0.0.1:50544`）的任何写接口。只读的 `GET` 仅在任务说明允许时使用。
- 不读取、不复制、不打印任何凭据（令牌、密钥、`auth.json`、钥匙串内容）。
- 不再派生子代理。

## 3. 环境变量与测试

你继承了生产看板注入的环境变量，它们会让测试结果失真，还会让你启动的进程连到生产看板。**起开发实例、调用任何宿主 CLI 之前都必须清掉**：

```sh
CLEAN="env -u SESSION_BOARD_CLI_RUNNER -u SESSION_BOARD_ROOT_SESSION -u BOARD_DATA_DIR -u BOARD_PORT -u PLUGIN_DATA -u CLAUDECODE -u CLAUDE_CODE_ENTRYPOINT -u CLAUDE_EFFORT"
```

跑测试一律用仓库根的 `make`，不需要再手动套 `$CLEAN`：

```sh
make test                              # Python 全量 + 前端全量
make test-py                           # 只跑 Python
make test-py T=tests.test_xxx          # 只跑一部分：模块、模块.类、模块.类.方法，可写多个（加引号）
make test-js                           # 只跑前端（tests/*.cjs 与 tests/*.mjs）
make test-js T=tests/test_xxx.cjs
```

- 统一入口（`tests/harness/isolate.py`）会：把 `HOME` 指到一次性临时目录；按白名单重建环境变量（上面那些继承变量一律不会进入测试）；在 `PATH` 最前面放 `launchctl`、`claude`、`codex`、`agy`、`open`、`osascript`、`ssh` 等危险命令的拦截桩；并在每个 Python 进程里加载守卫，拦截按绝对路径调用真实命令、读写真实 HOME（本检出与临时目录除外）、连接固定端口（50542–50544）或外网、给不是本次测试启动的进程发信号。
- 任何被拦下的调用都会记进守卫日志；日志不为空时整次运行判为失败，并打印出是哪个测试、哪一行。看到这种失败，修测试（临时目录、mock），不要绕开守卫。
- **不要**直接用 `python3 -m unittest` 跑测试：产品模块在导入时就按 `HOME` / `BOARD_DATA_DIR` 算数据路径，绕开统一入口会读到生产看板的数据和宿主配置。
- 有 `requirements-dev.txt` 时先 `make venv`；`.venv` 存在时测试自动用它的解释器。
- 调用真实宿主 CLI 的契约用例默认跳过，只有在第 4 节的真机实验条件下、在统一入口之外显式设置 `TATAI_REAL_HOST_TESTS=1` 才会运行。
- 基线：417 个 Python 测试（其中 1 个是上面那种默认跳过的真机契约用例）、14 个前端测试脚本。
- 交付门槛：`make test` 全部通过且守卫日志为空。不允许用删除、跳过或放宽断言的方式让测试通过。新增的行为必须有测试。
- 需要起后端开发实例时，必须显式指定临时数据目录和空闲端口：`$CLEAN BOARD_DATA_DIR=$(mktemp -d) BOARD_PORT=<空闲端口> python3 scripts/server.py`，用完关掉。

## 4. 真机实验（调用真实的 claude / codex / agy）

只有任务说明明确允许时才能做，并且：

- 在系统临时目录下新建的空文件夹里跑，不在任何真实项目目录里跑。
- 用最便宜的模型、一句话的提示词；每个宿主的真实模型调用次数不超过任务说明给的上限。
- 必须先用第 3 节的 `$CLEAN` 清环境变量。否则子进程会带着本次调度会话的标识连到生产看板，污染主人正在使用的会话。
- 尽量让实验会话不被生产看板收录（例如只对这一次调用禁用看板插件）。做不到时照常进行，但要把产生的每一个会话 ID 记在交付报告里。
- 不修改宿主的登录状态和全局设置；只用命令行参数或临时目录里的设置文件来改变单次调用的行为。

## 5. 代码约定

- Python 3.9 兼容。本机服务默认只用标准库，例外见 `decisions.md` 的 D5。
- 沿用所在文件已有的风格；标识符和代码注释用英文；用户可见文案用中文；`docs/` 下的文档用中文。
- 只做任务说明要求的事。发现任务范围之外的问题，记在交付报告里，不要顺手改。
- 不把会话内容、个人路径里的隐私信息、令牌写进仓库文件，也不发给任何外部服务。
- 页面 `assets/dashboard.html` 是 `web/src/` 的构建产物（见 `web/README.md`）。改了前端源码必须 `make build`，把产物和源码一起提交；`make build-check`（产物与源码逐字节一致）是交付门槛之一。不要直接改 `assets/dashboard.html`。

## 6. 拿不准的时候

- 不要猜宿主的行为。读代码、读 `--help`、做最小实验来确认；确认不了就在报告里写明「未验证」。
- 任务说明或 `decisions.md` 里的决定如果走不通，停下来在交付报告里说明原因和你的建议，不要自行改方向。

## 7. 交付报告

最后一条消息就是交付报告，用中文，按这个结构：

1. **结论**：做完了什么，一两句话。
2. **分支与提交**：分支名、`git log --oneline tatai-v1..HEAD` 的输出。
3. **改动说明**：按文件或模块说明改了什么、为什么。
4. **验证**：实际运行过的命令和结果（测试数量、通过/失败）。没跑过的不要写成跑过。
5. **未解决的问题与风险**：包括你没有验证的假设。
6. **偏离任务说明之处**：没有就写「无」。
7. **建议的后续任务**：可选。
