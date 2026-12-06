# Tower 隔离浏览器验收

从仓库根目录执行。脚手架在 `/tmp` 为真实 Board 分配独立 HOME、数据目录和夹具工作区，在 `127.0.0.1` 监听动态端口。浏览器走真实一次性票据和 Cookie 鉴权。当前检出的 `assets/dashboard.html` 决定页面版本。启动时优先使用 Playwright 缓存中的 Chromium 无头浏览器，也支持本机 Chrome 的独立无头进程和临时配置目录。

```sh
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python3 -B tests/harness/ui_audit.py audit \
  --scenario basic --select team --out-dir .ui-audit --report .ui-audit/basic.json

PYTHONDONTWRITEBYTECODE=1 .venv/bin/python3 -B tests/harness/ui_audit.py serve \
  --scenario question-card --out-info /tmp/tower-question-audit.json
```

`audit` 默认保存桌面 1280×800 和移动 390×844 的 PNG，可用 `--viewports mobile` 单独跑一端。`--select` 接收场景键或 `serve` 输出的会话 ID。`--probe '布尔 JS 表达式'` 可断言详情内的自定义状态。控制台错误、未捕获页面异常、HTTP ≥400 或加载失败、探针失败均使退出码非零。需要允许已知 HTTP 失败时可传 `--allow-http /具体路径`，支持精确路径或完整 URL，可重复传参。

| 场景 | 会话键 | 页面证据 |
| --- | --- | --- |
| `basic` | `single`、`team`（默认） | 已完成的单模型对话，团队过程分组、外露主控终答及已通过验收项 |
| `convergence-pause` | `pause` | 止损暂停卡和失败 → 通过 → 失败轨迹 |
| `question-card` | `question` | Claude 待答问题卡，支持提交真实隔离队列 |
| `completion-race` | `race` | 列表由运行切为完成的同一次 DOM 更新里点击会话，记录 SSE 转态和点击到终答渲染的耗时 |

`serve` 输出 `base_url`、一次性的 `auth_url` 和 `sessions`。在自定义浏览器或 HTTP 客户端消费 `auth_url`，或用 Python 的 `fetch_auth_cookie()` 取得 Cookie 请求头值。票据默认有效期 5 分钟。按 Ctrl+C 或发送 SIGTERM 结束服务。

```python
from tests.harness.ui_audit import BrowserAuditor, IsolatedBoardAuditServer

with IsolatedBoardAuditServer() as board, BrowserAuditor() as audit:
    sid = board.seed_scenario("completion-race")["race"]
    audit.set_viewport("mobile")
    audit.navigate(board)
    audit.complete_and_select(board, sid, final_text="指定的竞态终答")
    audit.settle()
    audit.capture(".ui-audit/race-mobile.png")
    assert audit.report()["passed"]
```

扩展夹具时调用 `seed_single_session(provider=..., messages=...)` 写入 Codex、Claude 或 Antigravity 原生文本日志，或使用 `seed_team_session(...)`、`add_worker_reply(...)`、`add_coordinator_reply(...)` 写入团队账本。自行调度状态切换时调用 `mark_session_completed(sid, final_text=..., role_id=...)` 发出真实 SSE。

**验收回执模板** 记录场景、会话键、双端探针结果、三类错误数量、竞态耗时（适用时）及 PNG 和 JSON 路径。确认图中目标状态实际可见，再回传退出码和证据路径。
