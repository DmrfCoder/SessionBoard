"""Run a follow-up turn in an existing Codex task through App Server."""

import json
import os
from pathlib import Path
import queue
import selectors
import shutil
import subprocess
import threading
import time


class BridgeError(Exception):
    pass


def resolve_codex_cli():
    """Use the desktop runtime so model discovery matches the App version."""
    resources = os.environ.get("CODEX_ELECTRON_RESOURCES_PATH")
    roots = ([Path(resources)] if resources else []) + [
        Path("/Applications/ChatGPT.app/Contents/Resources"),
        Path("/Applications/Codex.app/Contents/Resources"),
    ]
    for root in roots:
        candidate = root / "codex-cli/bin/codex"
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    codex = shutil.which("codex")
    if not codex:
        raise BridgeError("找不到 Codex CLI；请确认 Codex App 或 CLI 已安装")
    return codex


class AppServerBridge:
    def __init__(self, task_id, prompt, on_change, log_path, model=None, effort=None):
        self.task_id = task_id
        self.prompt = prompt
        self.model = model
        self.effort = effort
        self.on_change = on_change
        self.log_path = log_path
        self.approval_reply = queue.Queue(maxsize=1)
        self.process = None
        self.buffer = b""
        self.next_id = 0
        self.completed = False
        self.active_turn_id = None
        self.interrupt_requested = threading.Event()

    def changed(self, **values):
        self.on_change(self.task_id, **values)

    def send(self, message):
        data = (json.dumps(message, ensure_ascii=False) + "\n").encode()
        self.process.stdin.write(data)
        self.process.stdin.flush()

    def receive(self, timeout=60):
        deadline = time.monotonic() + timeout
        while True:
            if b"\n" in self.buffer:
                line, self.buffer = self.buffer.split(b"\n", 1)
                try:
                    return json.loads(line)
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise BridgeError("等待 Codex App Server 响应超时")
            with selectors.DefaultSelector() as selector:
                selector.register(self.process.stdout, selectors.EVENT_READ)
                if not selector.select(min(remaining, 1)):
                    if self.process.poll() is not None:
                        raise BridgeError("Codex App Server 已退出")
                    continue
            chunk = os.read(self.process.stdout.fileno(), 65536)
            if not chunk:
                raise BridgeError("Codex App Server 连接已关闭")
            self.buffer += chunk

    def request(self, method, params, timeout=60):
        self.next_id += 1
        request_id = self.next_id
        self.send({"id": request_id, "method": method, "params": params})
        while True:
            message = self.receive(timeout=timeout)
            if message.get("id") == request_id and "method" not in message:
                if "error" in message:
                    error = message["error"]
                    raise BridgeError(error.get("message", str(error)) if isinstance(error, dict) else str(error))
                return message.get("result", {})
            self.handle_message(message)

    def handle_message(self, message):
        method = message.get("method")
        if method in {"item/commandExecution/requestApproval", "item/fileChange/requestApproval"} and "id" in message:
            params = message.get("params") or {}
            detail = params.get("command") or params.get("reason") or "Codex 请求批准下一步操作"
            self.changed(status="needs_approval", approval={"kind": method, "detail": str(detail)[:2000]})
            try:
                decision = self.approval_reply.get(timeout=600)
            except queue.Empty:
                decision = "cancel"
            self.send({"id": message["id"], "result": {"decision": decision}})
            self.changed(status="running", approval=None)
        elif method and "id" in message:
            self.send({"id": message["id"], "error": {"code": -32601, "message": "此看板暂不支持处理该交互请求，请在 Codex App 中继续。"}})
            self.changed(status="running", notice="遇到暂不支持的交互请求；请在 Codex App 中查看任务。")
        elif method == "turn/started":
            self.changed(status="running")
        elif method == "turn/completed" and (message.get("params") or {}).get("threadId") == self.task_id:
            self.completed = True
            self.changed(status="completed", approval=None)

    def run(self):
        try:
            codex = resolve_codex_cli()
            with self.log_path.open("ab") as errors:
                self.process = subprocess.Popen(
                    [codex, "app-server", "--listen", "stdio://"],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors,
                    bufsize=0, close_fds=True,
                )
                self.request("initialize", {"clientInfo": {"name": "codex-session-board", "version": "0.2.0"}, "capabilities": {}})
                self.send({"method": "initialized", "params": {}})
                self.request("thread/resume", {"threadId": self.task_id})
                turn_params = {"threadId": self.task_id, "input": [{"type": "text", "text": self.prompt}]}
                if self.model:
                    turn_params["model"] = self.model
                if self.effort:
                    turn_params["effort"] = self.effort
                started = self.request("turn/start", turn_params)
                self.active_turn_id = (started.get("turn") or {}).get("id")
                if not self.completed:
                    self.changed(status="running", error=None, turn_id=self.active_turn_id)
                while not self.completed:
                    if self.interrupt_requested.is_set() and self.active_turn_id:
                        self.interrupt_requested.clear()
                        self.request("turn/interrupt", {"threadId": self.task_id, "turnId": self.active_turn_id})
                    try:
                        message = self.receive(timeout=1)
                    except BridgeError as exc:
                        if "响应超时" in str(exc):
                            continue
                        raise
                    self.handle_message(message)
        except Exception as exc:
            message = str(exc)
            if "already has an active writer" in message:
                message = "Codex App 仍持有此任务，网页无法接管并追问。消息未发送；请在 Codex App 中继续。"
            self.changed(status="failed", approval=None, error=message[:1000])
        finally:
            if self.process is not None:
                if self.process.poll() is None:
                    self.process.terminate()
                    try:
                        self.process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        self.process.kill()
                self.process.stdin.close()
                self.process.stdout.close()

    def start(self):
        threading.Thread(target=self.run, daemon=True, name=f"followup-{self.task_id[:8]}").start()

    def interrupt(self):
        """Ask this bridge's writer to interrupt its own active turn."""
        if self.completed:
            return False
        self.interrupt_requested.set()
        return True


def query_app_server(requests, experimental=False):
    """Run short App Server requests in one temporary connection."""
    codex = resolve_codex_cli()
    client = AppServerBridge("", "", lambda *args, **kwargs: None, None)
    process = subprocess.Popen(
        [codex, "app-server", "--listen", "stdio://"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        bufsize=0, close_fds=True,
    )
    client.process = process
    try:
        capabilities = {"experimentalApi": True} if experimental else {}
        client.request("initialize", {"clientInfo": {"name": "codex-session-board", "version": "0.3.0"}, "capabilities": capabilities}, timeout=15)
        client.send({"method": "initialized", "params": {}})
        results = []
        for method, params in requests:
            try:
                results.append(client.request(method, params, timeout=15))
            except BridgeError as exc:
                results.append({"error": str(exc)})
        return results
    finally:
        process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
        process.stdin.close()
        process.stdout.close()
