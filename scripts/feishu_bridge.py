#!/usr/bin/env python3
"""Send Feishu DM reminders from the board's notifier thread.

The bot's credentials remain in its lark-cli profile. This module does not
read Feishu messages, create topics, or submit Codex follow-ups.
"""

import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
import threading
import urllib.request

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(1, _REPO_ROOT)

from tatai import paths as _board_paths
from tatai import storage as _board_storage


DATA_DIR = _board_paths.DATA_DIR
CONFIG_PATH = DATA_DIR / "feishu-config.json"
STATE_PATH = DATA_DIR / "feishu-state.json"
_INITIAL_STATE_PATH = STATE_PATH
REMOTE_URL_PATH = DATA_DIR / "remote-personal-url"
BOARD = f"http://{_board_paths.HOST}:{_board_paths.PORT}"
CLI_ENV = {**os.environ, "LARKSUITE_CLI_NO_UPDATE_NOTIFIER": "1",
           "LARKSUITE_CLI_NO_SKILLS_NOTIFIER": "1"}


def log(message):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), message, flush=True)


def atomic_json(path, value):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            json.dump(value, file, ensure_ascii=False, indent=2)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def board(path):
    with urllib.request.urlopen(BOARD + path, timeout=12) as response:
        return json.load(response)


def final_message(messages):
    for message in reversed(messages):
        if message.get("role") == "assistant" and message.get("phase") == "final_answer":
            return message
    return None


def final_key(message):
    if not message:
        return None
    material = f"{message.get('timestamp')}\n{message.get('text', '')}"
    return hashlib.sha256(material.encode()).hexdigest()


def remote_board_url():
    try:
        return REMOTE_URL_PATH.read_text(encoding="utf-8").strip()
    except OSError:
        return None


HOST_NAMES = {"claude": "Claude", "trae": "TRAE", "antigravity": "Antigravity"}


def reminder(task):
    sid = task["session_id"]
    host = HOST_NAMES.get(task.get("provider"), "Codex")
    title = f"{task.get('project_name') or host}-{task.get('title') or sid[:8]}"[:200]
    base = remote_board_url() or BOARD + "/"
    # The personal link redirects with its query kept, so the reminder opens this task.
    board_url = base + ("&" if "?" in base else "?") + "task=" + sid
    return f"{host} 会话已完成：{title}\n看板：{board_url}"


CARD_ATTEMPTS = 3          # a card is retried this often before the plain-text fallback
MERGE_SECONDS = 10 * 60   # a session finishing again within this window updates its card
SUMMARY_CHARS = 300
HOST_ICONS = {"claude": "✳️", "trae": "🟣", "antigravity": "✨"}


def task_url(task):
    base = remote_board_url() or BOARD + "/"
    return base + ("&" if "?" in base else "?") + "task=" + task["session_id"]


def plain_summary(text, limit=SUMMARY_CHARS):
    """Readable plain text from a Markdown reply: no code blocks, markup or blank runs."""
    text = re.sub(r"```.*?(```|$)", " ", text or "", flags=re.S)
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"^\s{0,3}(#{1,6}\s+|>\s?|[-*+]\s+)", "", text, flags=re.M)
    text = re.sub(r"[`*_~]", "", text)
    text = re.sub(r"\n{2,}", "\n", text).strip()
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def duration_text(ms):
    if not isinstance(ms, (int, float)) or ms <= 0:
        return None
    seconds = round(ms / 1000)
    return f"{seconds // 60} 分 {seconds % 60} 秒" if seconds >= 60 else f"{seconds} 秒"


def tokens_text(count):
    if not isinstance(count, (int, float)) or count <= 0:
        return None
    return f"{count / 10000:.0f} 万 Token" if count >= 10000 else f"{int(count)} Token"


SUMMARY_LINES = 12


def structured_summary(text, limit=SUMMARY_CHARS * 2, max_lines=SUMMARY_LINES):
    """Markdown reply -> the card's lark_md: headings bold, lists as bullets, code left out."""
    lines, used = [], 0
    for raw in re.sub(r"```.*?(```|$)", "\n（代码略）\n", text or "", flags=re.S).splitlines():
        line = raw.strip()
        if not line or re.fullmatch(r"\|?[\s:|-]+\|?", line):
            continue
        line = line.replace("<", "＜").replace(">", "＞") if not line.startswith(">") else line[1:].strip()
        line = re.sub(r"`([^`]*)`", r"\1", line)
        line = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", line)
        heading = re.match(r"#{1,6}\s+(.*)", line)
        if heading:
            line = "**" + heading.group(1).replace("**", "") + "**"
        elif re.match(r"[-*+]\s+", line):
            line = "• " + re.sub(r"^[-*+]\s+", "", line)
        elif line.startswith("|"):
            line = " · ".join(cell.strip() for cell in line.strip("|").split("|") if cell.strip())
        if used + len(line) > limit or len(lines) >= max_lines:
            lines.append("…（完整内容见看板）")
            break
        lines.append(line)
        used += len(line)
    return "\n".join(lines)


def reply_choices(message):
    """Labels a person can answer from the card: the open next-step options that are plain replies."""
    step = (message or {}).get("next_step") or {}
    if not step.get("active"):
        return []
    return [a["label"][:60] for a in step.get("actions") or []
            if isinstance(a, dict) and isinstance(a.get("label"), str) and a["label"].strip() and not a.get("app_action")][:4]


def card(task, message=None, include_summary=True, finished_at=None, count=1, key=None, answered=None):
    """An updatable Feishu card for one finished turn: info fields, then the result, then a way back."""
    provider = task.get("provider") or "codex"
    host = HOST_NAMES.get(provider, "Codex")
    failed = bool(task.get("last_error"))
    project = (task.get("project_name") or host)[:60]
    title = (task.get("title") or task["session_id"][:8])[:120]
    status = "出错" if failed else "已完成"
    when = time.strftime("%H:%M", time.localtime(finished_at or time.time()))

    def field(label, value):
        return {"is_short": True, "text": {"tag": "lark_md", "content": f"**{label}**\n{value}"}}
    fields = [field("状态", ("❌ " if failed else "✅ ") + status), field("应用", host)]
    duration = duration_text(task.get("last_turn_duration_ms"))
    if duration:
        fields.append(field("本轮耗时", duration))
    tokens = tokens_text(task.get("last_turn_tokens"))
    if tokens:
        fields.append(field("Token", tokens))
    elements = [{"tag": "div", "fields": fields}]
    step = (message or {}).get("next_step") or {}
    if include_summary:
        summary = structured_summary(step.get("recap") or (message or {}).get("text") or "")
        if summary:
            elements += [{"tag": "hr"}, {"tag": "div", "text": {"tag": "lark_md", "content": "**📝 结果摘要**\n" + summary}}]
        if step.get("ask") and step.get("active"):
            elements += [{"tag": "hr"}, {"tag": "div", "text": {"tag": "lark_md",
                         "content": "**❓ 等你决定**\n" + structured_summary(step["ask"], 300, 3)}}]
    note = when + (" 出错" if failed else " 完成") + (f" · 10 分钟内第 {count} 次完成" if count > 1 else "")
    buttons = []
    if answered:
        elements += [{"tag": "div", "text": {"tag": "lark_md", "content": f"✅ 已选择「{answered[:60]}」，已发送到会话"}}]
    elif key:
        # A choice goes back to the board as this session's follow-up, like the board's own buttons.
        for index, label in enumerate(reply_choices(message)):
            buttons.append({"tag": "button", "type": "primary" if index == 0 else "default",
                            "text": {"tag": "plain_text", "content": label},
                            "value": {"sb": "reply", "sid": task["session_id"], "key": key, "label": label}})
    buttons.append({"tag": "button", "type": "default" if buttons else "primary",
                    "text": {"tag": "plain_text", "content": "打开会话"}, "url": task_url(task)})
    elements += [{"tag": "hr"},
                 {"tag": "action", "actions": buttons},
                 {"tag": "note", "elements": [{"tag": "plain_text", "content": note}]}]
    return {"config": {"wide_screen_mode": True, "update_multi": True},
            "header": {"template": "red" if failed else "green",
                       "title": {"tag": "plain_text", "content": f"{HOST_ICONS.get(provider, '✅')} {project} · {title}"}},
            "elements": elements}


def _feishu_state_target():
    data_dir = _board_storage.resolve_patched_data_dir(STATE_PATH, _INITIAL_STATE_PATH, DATA_DIR)
    extra = {"feishu_state": Path(STATE_PATH)} if Path(STATE_PATH) != _INITIAL_STATE_PATH else None
    return data_dir, extra


class Notifier:
    @property
    def stop(self):
        return self._stop_event.is_set()

    @stop.setter
    def stop(self, value):
        event = getattr(self, '_stop_event', None)
        if event is None:
            event = self._stop_event = threading.Event()
        if value:
            event.set()
            # Closing the legacy stream also unblocks a pending stdout read.
            proc = getattr(self, 'process', None)
            if proc is not None and proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass
        else:
            event.clear()

    def __init__(self, config):
        self.config = config
        self.stop = False
        try:
            data_dir, extra = _feishu_state_target()
            state = _board_storage.load_feishu_state(data_dir, extra_sources=extra)
        except (OSError, ValueError):
            state = {}
        if state.get("version") == 2:
            self.state = state
            self.state.setdefault("active_sessions", [])
        else:
            self.state = {"version": 2, "started_at": time.time(),
                          "last_final_keys": {}, "active_sessions": []}
            self.seed_existing()
            self.save()

    def save(self):
        data_dir, extra = _feishu_state_target()
        _board_storage.save_feishu_state(data_dir, self.state, extra_sources=extra)

    def messages(self, sid):
        return board(f"/api/sessions/{sid}/messages")["messages"]

    def seed_existing(self):
        try:
            sessions = board("/api/sessions")["sessions"]
        except Exception as error:
            log(f"initial board snapshot unavailable: {error}")
            return
        for task in sessions:
            if task.get("status") == "running":
                self.state["active_sessions"].append(task["session_id"])
            try:
                key = final_key(final_message(self.messages(task["session_id"])))
                if key:
                    self.state["last_final_keys"][task["session_id"]] = key
            except Exception as error:
                log(f"could not seed {task['session_id']}: {error}")
        log(f"seeded {len(self.state['last_final_keys'])} existing tasks without sending old completions")

    def lark(self, *args):
        command = ["lark-cli", "--profile", self.config["profile"], *args, "--as", "bot", "--format", "json"]
        result = subprocess.run(command, env=CLI_ENV, text=True, capture_output=True, timeout=30)
        if result.returncode:
            raise RuntimeError(f"lark-cli {args[0]}: {result.stderr[-400:] or result.stdout[-400:]}")
        return json.loads(result.stdout)

    def send_message(self, identity, *content):
        response = self.lark("im", "+messages-send", "--chat-id", self.config["chat_id"], *content,
                             "--idempotency-key", identity)
        message_id = (response.get("data") or {}).get("message_id")
        if not response.get("ok") or not message_id:
            raise RuntimeError(f"Feishu send failed: {str(response.get('error', response))[:400]}")
        return message_id

    def send_card(self, identity, body, attempts=CARD_ATTEMPTS):
        """Brief network drops are common; the same idempotency key keeps retries from duplicating."""
        for attempt in range(attempts):
            try:
                return self.send_message(identity, "--msg-type", "interactive", "--content", json.dumps(body, ensure_ascii=False))
            except Exception as error:
                if attempt == attempts - 1:
                    raise
                log(f"card send attempt {attempt + 1} failed, retrying: {str(error)[:200]}")
                time.sleep(2 * (attempt + 1))

    def update_card(self, message_id, body):
        response = self.lark("api", "PATCH", f"/open-apis/im/v1/messages/{message_id}",
                             "--data", json.dumps({"content": json.dumps(body, ensure_ascii=False)}, ensure_ascii=False))
        if response.get("code") not in (0, None) or response.get("ok") is False:
            raise RuntimeError(f"Feishu card update failed: {str(response)[:400]}")

    def send(self, task, key, message=None):
        """Every finished turn notifies with a new card; a card sent for the session shortly
        before folds into a short pointer, so the chat keeps one full card per session."""
        sid = task["session_id"]
        identity = hashlib.sha256((sid + ":" + key).encode()).hexdigest()[:32]
        now = time.time()
        cards = self.state.setdefault("cards", {})
        previous = cards.get(sid)
        recent = previous and now - previous.get("at", 0) < MERGE_SECONDS
        count = previous.get("count", 1) + 1 if recent else 1
        body = card(task, message, self.config.get("include_summary", True) is not False, now, count, key)
        try:
            message_id = self.send_card(identity, body)
            log(f"sent completion card for {sid}: {message_id}")
        except Exception as error:
            # A card the bot cannot send still leaves the plain reminder.
            log(f"card send failed for {sid}, falling back to text: {error}")
            message_id = self.send_message(identity, "--text", reminder(task))
            log(f"sent completion reminder for {sid}: {message_id}")
        cards[sid] = {"message_id": message_id, "at": now, "count": count}
        if recent and previous.get("message_id") != message_id:
            try:
                self.update_card(previous["message_id"], superseded_card(task))
            except Exception as error:
                log(f"could not fold the earlier card for {sid}: {error}")

    def scan(self):
        import observed_sessions
        for task in board("/api/sessions")["sessions"]:
            if observed_sessions.is_ignored_background_session(task):
                continue
            try:
                self.scan_task(task)
            except Exception as error:
                log(f"task {task.get('session_id')} scan failed: {error}")

    def remind_awaiting(self, task):
        """One reminder per question/approval card the session waits on."""
        ticket = task.get("awaiting_ticket")
        if not task.get("awaiting") or not isinstance(ticket, str):
            return
        sent = self.state.setdefault("awaiting_sent", [])
        if ticket in sent:
            return
        identity = hashlib.sha256(("awaiting:" + ticket).encode()).hexdigest()[:32]
        try:
            message_id = self.send_card(identity, awaiting_card(task))
        except Exception as error:
            log(f"awaiting card failed for {task['session_id']}, falling back to text: {error}")
            what = AWAITING_TEXT.get(task.get("awaiting"), "处理")
            message_id = self.send_message(identity, "--text", f"{HOST_NAMES.get(task.get('provider'), 'Codex')} 正在等你{what}：{task_url(task)}")
        log(f"sent awaiting reminder for {task['session_id']}: {message_id}")
        sent.append(ticket)
        del sent[:-200]
        self.save()

    def scan_task(self, task):
        sid = task["session_id"]
        self.remind_awaiting(task)
        if task.get("status") == "running" and sid not in self.state["active_sessions"]:
            self.state["active_sessions"].append(sid)
            self.save()
        latest = final_message(self.messages(sid))
        key = final_key(latest)
        if not key:
            return
        previous = self.state["last_final_keys"].get(sid)
        if previous == key:
            return
        last_active = task.get("last_activity_at")
        historical_idle = isinstance(last_active, (int, float)) and 0 < last_active < time.time() - 600
        if (previous is None and (task.get("created_at", 0) < self.state["started_at"] or historical_idle)
                and sid not in self.state["active_sessions"]):
            self.state["last_final_keys"][sid] = key
            self.save()
            return
        if task.get("status") != "completed":
            return
        self.send(task, key, latest)
        self.state["last_final_keys"][sid] = key
        if sid in self.state["active_sessions"]:
            self.state["active_sessions"].remove(sid)
        self.save()

    def run(self):
        log("Feishu completion notifier started")
        while not self.stop:
            try:
                self.scan()
            except Exception as error:
                log(f"scan failed: {error}")
            self._stop_event.wait(3.0)
        log("Feishu completion notifier stopped")


AWAITING_TEXT = {"question": "回答问题", "approval": "审批操作"}


def awaiting_card(task, now=None):
    """The session is held on a board card (a question or an approval) until the person acts."""
    provider = task.get("provider") or "codex"
    host = HOST_NAMES.get(provider, "Codex")
    what = AWAITING_TEXT.get(task.get("awaiting"), "处理")
    title = f"{(task.get('project_name') or host)[:60]} · {(task.get('title') or task['session_id'][:8])[:120]}"
    now = time.time() if now is None else now
    deadline = task.get("awaiting_deadline")
    lines = [f"{host} 正在等你{what}，这一轮暂停在这里。"]
    if isinstance(deadline, (int, float)) and deadline > now:
        minutes = max(1, int((deadline - now) // 60))
        if provider == "antigravity":
            tail = "。" if task.get("headless") else "；超时后回到 Antigravity 本机界面等待处理。"
            lines.append(f"请在约 {minutes} 分钟内到看板处理{tail}")
        else:
            lines.append(f"请在约 {minutes} 分钟内到看板处理；超时后{('本轮会结束，问题会写进回复里' if task.get('awaiting') == 'question' else '这一步会被拒绝，本轮结束并在回复里说明')}。")
    return {"config": {"wide_screen_mode": True},
            "header": {"template": "orange", "title": {"tag": "plain_text", "content": f"⏳ {title}"[:200]}},
            "elements": [{"tag": "div", "text": {"tag": "plain_text", "content": "\n".join(lines)}},
                         {"tag": "action", "actions": [{"tag": "button", "type": "primary",
                                                        "text": {"tag": "plain_text", "content": "打开会话"},
                                                        "url": task_url(task)}]}]}


def superseded_card(task):
    """What an earlier card becomes once the same session has a newer result below it."""
    provider = task.get("provider") or "codex"
    host = HOST_NAMES.get(provider, "Codex")
    title = f"{(task.get('project_name') or host)[:60]} · {(task.get('title') or task['session_id'][:8])[:120]}"
    return {"config": {"wide_screen_mode": True, "update_multi": True},
            "header": {"template": "grey", "title": {"tag": "plain_text", "content": f"{HOST_ICONS.get(provider, '✅')} {title}"}},
            "elements": [{"tag": "div", "text": {"tag": "plain_text", "content": "这个会话已有新结果，见下方最新卡片。"}},
                         {"tag": "action", "actions": [{"tag": "button", "type": "default",
                                                        "text": {"tag": "plain_text", "content": "打开会话"},
                                                        "url": task_url(task)}]}]}


SESSION_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


class CardReplies(Notifier):
    """Feishu card button clicks become follow-ups of the session the card is about.

    Clicks arrive over lark-cli's event stream (a long connection, no public
    endpoint). Only this board's own chat counts, and only the choices of the
    session's latest answer: a stale card does nothing.
    """

    def __init__(self, config):
        self.config = config
        self.stop = False
        self.seen = set()
        self.process = None

    def post_followup(self, sid, label, request_id):
        request = urllib.request.Request(
            f"{BOARD}/api/sessions/{sid}/followup",
            json.dumps({"prompt": label, "client_request_id": request_id}, ensure_ascii=False).encode(),
            {"Content-Type": "application/json", "Origin": BOARD, "User-Agent": "SessionBoard-Feishu"}, method="POST")
        with urllib.request.urlopen(request, timeout=20) as response:
            return json.load(response)

    def handle(self, event):
        if event.get("chat_id") != self.config["chat_id"] or event.get("event_id") in self.seen:
            return "ignored"
        self.seen.add(event.get("event_id"))
        try:
            value = json.loads(event.get("action_value") or "{}")
        except ValueError:
            return "ignored"
        sid, label, key = value.get("sid"), value.get("label"), value.get("key")
        if value.get("sb") != "reply" or not isinstance(sid, str) or not SESSION_ID.fullmatch(sid) or not isinstance(label, str):
            return "ignored"
        task = next((t for t in board("/api/sessions")["sessions"] if t["session_id"] == sid), None)
        latest = final_message(self.messages(sid)) if task else None
        if (not task or task.get("status") == "running" or final_key(latest) != key
                or label not in reply_choices(latest)):
            log(f"stale card choice for {sid} ignored")
            return "stale"
        request_id = "fs-" + re.sub(r"[^A-Za-z0-9_-]", "", event.get("event_id") or "")[:90]
        self.post_followup(sid, label, request_id if len(request_id) >= 8 else "fs-" + key[:20])
        log(f"card choice for {sid} sent as follow-up")
        if event.get("message_id"):
            try:
                self.update_card(event["message_id"], card(task, latest, self.config.get("include_summary", True) is not False,
                                                           key=key, answered=label))
            except Exception as error:
                log(f"answered card update failed for {sid}: {error}")
        return "sent"

    def run(self):
        delay = 5
        while not self.stop:
            command = ["lark-cli", "--profile", self.config["profile"], "event", "consume", "card.action.trigger", "--as", "bot"]
            started = time.time()
            try:
                # consume stops when its stdin closes; an open pipe keeps it listening for the board's lifetime.
                self.process = subprocess.Popen(command, env=CLI_ENV, text=True, stdin=subprocess.PIPE,
                                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                log("Feishu card replies listening")
                for line in self.process.stdout:
                    if self.stop:
                        break
                    try:
                        self.handle(json.loads(line))
                    except Exception as error:
                        log(f"card reply failed: {error}")
            except Exception as error:
                log(f"card reply listener unavailable: {error}")
            finally:
                if self.process and self.process.poll() is None:
                    self.process.kill()
            # A listener that keeps dying (event not enabled in the console) backs off quietly.
            delay = 5 if time.time() - started > 300 else min(delay * 2, 600)
            self._stop_event.wait(delay)


def main():
    DATA_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    for key in ("profile", "chat_id"):
        if not config.get(key):
            raise SystemExit(f"Missing Feishu config field: {key}")
    lock_file = open(DATA_DIR / "feishu-bridge.lock", "w")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit("Feishu notifier is already running")
    notifier = Notifier(config)
    signal.signal(signal.SIGTERM, lambda *_: setattr(notifier, "stop", True))
    signal.signal(signal.SIGINT, lambda *_: setattr(notifier, "stop", True))
    notifier.run()


if __name__ == "__main__":
    main()
