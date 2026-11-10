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
import signal
import subprocess
import time
import urllib.request


DATA_DIR = Path(os.environ.get("BOARD_DATA_DIR") or Path.home() / ".codex/session-board-ui")
CONFIG_PATH = DATA_DIR / "feishu-config.json"
STATE_PATH = DATA_DIR / "feishu-state.json"
REMOTE_URL_PATH = DATA_DIR / "remote-personal-url"
BOARD = "http://127.0.0.1:" + os.environ.get("BOARD_PORT", "50544")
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


HOST_NAMES = {"claude": "Claude", "trae": "TRAE"}


def reminder(task):
    sid = task["session_id"]
    host = HOST_NAMES.get(task.get("provider"), "Codex")
    title = f"{task.get('project_name') or host}-{task.get('title') or sid[:8]}"[:200]
    base = remote_board_url() or BOARD + "/"
    # The personal link redirects with its query kept, so the reminder opens this task.
    board_url = base + ("&" if "?" in base else "?") + "task=" + sid
    return f"{host} 会话已完成：{title}\n看板：{board_url}"


class Notifier:
    def __init__(self, config):
        self.config = config
        self.stop = False
        try:
            state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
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
        atomic_json(STATE_PATH, self.state)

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

    def send(self, task, key):
        sid = task["session_id"]
        identity = hashlib.sha256((sid + ":" + key).encode()).hexdigest()[:32]
        command = ["lark-cli", "--profile", self.config["profile"], "im", "+messages-send",
                   "--chat-id", self.config["chat_id"], "--text", reminder(task),
                   "--as", "bot", "--idempotency-key", identity, "--format", "json"]
        result = subprocess.run(command, env=CLI_ENV, text=True, capture_output=True, timeout=30)
        if result.returncode:
            raise RuntimeError(f"lark-cli send: {result.stderr[-400:] or result.stdout[-400:]}")
        response = json.loads(result.stdout)
        if not response.get("ok") or not response.get("data", {}).get("message_id"):
            raise RuntimeError(f"Feishu send failed: {str(response.get('error', response))[:400]}")
        log(f"sent completion reminder for {sid}: {response['data']['message_id']}")

    def scan(self):
        for task in board("/api/sessions")["sessions"]:
            try:
                self.scan_task(task)
            except Exception as error:
                log(f"task {task.get('session_id')} scan failed: {error}")

    def scan_task(self, task):
        sid = task["session_id"]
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
        if (previous is None and task.get("created_at", 0) < self.state["started_at"]
                and sid not in self.state["active_sessions"]):
            self.state["last_final_keys"][sid] = key
            self.save()
            return
        if task.get("status") != "completed":
            return
        self.send(task, key)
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
            for _ in range(30):
                if self.stop:
                    break
                time.sleep(0.1)
        log("Feishu completion notifier stopped")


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
