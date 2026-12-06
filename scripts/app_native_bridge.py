"""Send a board follow-up through the running Codex App's native writer."""

import json
import html
import hashlib
import re
import os
from pathlib import Path
import queue
import socket
import sys
import threading
import time

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(1, _REPO_ROOT)

try:
    from tatai import identity as _identity
except ImportError:
    _identity = None

from app_server_bridge import AppServerBridge
from app_questions import AppIPC, QuestionError, turns_in


_ENV_DATA_DIR = _identity.ENV_DATA_DIR if _identity else "BOARD_DATA_DIR"
_DEFAULT_DATA_DIR = (
    Path.home() / _identity.DATA_DIR_PARENT / _identity.DATA_DIR_NAME
    if _identity else Path.home() / ".codex" / "session-board-ui"
)
RELAY_SOCKET = Path(os.environ.get(_ENV_DATA_DIR) or _DEFAULT_DATA_DIR) / "native-relay-v2.sock"
TOKEN_FILE = RELAY_SOCKET.parent / "token"
RELAY_HEALTH_INTERVAL = 30
APP_DISCONNECT_GRACE = 60
ROLLOUT_READ_GRACE = 60
CONNECTION_LOST_ERROR = "Codex App 连接持续不可用，暂时无法核对本轮执行状态；未重新发送"


class NativeUnavailable(RuntimeError):
    """Local relay was unavailable before any request bytes were sent."""


class NativeRejected(RuntimeError):
    """The App explicitly rejected a tool call before accepting a turn."""



class NativeBusy(NativeUnavailable):
    """The original App owner is busy; no tool request was dispatched."""


def native_session_idle(thread_id, client_factory=None):
    """Read the real App owner, independently of either project's board state."""
    try:
        with (client_factory or AppIPC)() as client:
            state = client.snapshot(thread_id)
    except (QuestionError, OSError, ValueError, KeyError, TypeError) as exc:
        # An idle original chat may be unloaded by the App UI. Its App-owned
        # native read_thread tool can still inspect it without claiming a writer.
        result = relay_thread_state(thread_id)
        if result.get('busy'):
            raise NativeBusy('Codex App 原会话正在运行，消息未发送；请等本轮结束后继续')
        if result.get('ok') is True:
            return True
        raise NativeUnavailable('无法核对 Codex App 原会话状态，消息未发送；等待原会话连接') from exc
    if any(turn.get('status') == 'inProgress' for turn in turns_in(state)):
        raise NativeBusy('Codex App 原会话正在运行，消息未发送；请等本轮结束后继续')
    return True


def relay_thread_state(thread_id):
    """Read only through this project's authenticated App-owned companion."""
    try:
        request = {'op':'thread_state','threadId':thread_id,'token':TOKEN_FILE.read_text().strip()}
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(9); client.connect(str(RELAY_SOCKET))
            client.sendall((json.dumps(request)+'\n').encode())
            response = b''
            while b'\n' not in response and len(response) < 32768:
                chunk = client.recv(4096)
                if not chunk:break
                response += chunk
        result = json.loads(response.split(b'\n',1)[0])
        return result if isinstance(result,dict) else {'ok':False}
    except (OSError, ValueError):
        return {'ok':False}


def relay_health():
    """Bounded, read-only health check including the downstream App connection."""
    try:
        request = {"op": "health", "token": TOKEN_FILE.read_text().strip()}
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(1.5)
            client.connect(str(RELAY_SOCKET))
            client.sendall((json.dumps(request) + "\n").encode())
            response = b""
            while b"\n" not in response and len(response) < 8192:
                chunk = client.recv(4096)
                if not chunk: break
                response += chunk
        result = json.loads(response.split(b"\n", 1)[0])
        if result.get('protocol') != 2 or result.get('ok') is not True:
            raise ValueError('Unsupported relay health response')
        return {key: result.get(key) for key in ('status', 'app_connected', 'app_socket_connected', 'native_peer_verified', 'instance', 'relay_owner', 'pid', 'protocol', 'data_dir', 'pending_requests', 'disabled')}
    except (OSError, ValueError):
        return {"status": "reconnecting", "app_connected": False, "relay_owner": False, "protocol": 2}


def dispatch_receipt(request_id, thread_id, prompt, model=None, effort=None):
    """Read a durable receipt only if it matches this frozen native request."""
    if not re.fullmatch(r'[a-zA-Z0-9_-]{8,100}',request_id or ''): return None
    try:
        raw=json.loads((RELAY_SOCKET.parent/'native-receipts'/(request_id+'.json')).read_text())
        payload={'threadId':thread_id,'prompt':prompt}
        if model: payload['model']=model
        if effort: payload['effort']=effort
        digest=hashlib.sha256(json.dumps(payload,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
        return raw['result'] if raw.get('hash')==digest and isinstance(raw.get('result'),dict) else None
    except (OSError,ValueError,KeyError):
        return None


def delegated_prompt(payload):
    """A native follow-up is stored as a codex_delegation output, not user role."""
    if payload.get("type") != "function_call_output" or payload.get("namespace") != "codex_app" or payload.get("name") != "send_message_to_thread":
        return None
    output = payload.get("output")
    if not isinstance(output, str) or not output.startswith("<codex_delegation>"):
        return None
    start = output.find("<input>")
    end = output.rfind("</input>")
    if start < 0 or end < start:
        return None
    # Codex serializes delegated input inside XML and escapes angle brackets.
    # Decode it before matching the submitted prompt or displaying it.
    return html.unescape(output[start + len("<input>"):end])


TRANSCRIPT_WAIT_SECONDS = 10.0


class AppNativeBridge:
    def __init__(self, task_id, prompt, on_change, rollout_path, log_path, model=None, effort=None,
                 allow_fallback=False, request_id=None):
        self.task_id = task_id
        self.prompt = prompt
        self.on_change = on_change
        self.rollout_path = Path(rollout_path) if rollout_path else None
        self.log_path = log_path
        self.model = model
        self.effort = effort
        self.allow_fallback = False  # Existing chats always retain their original App writer.
        self.request_id = request_id
        self.approval_reply = queue.Queue(maxsize=1)

    def changed(self, **values):
        self.on_change(self.task_id, **values)

    def transcript_path(self, wait=TRANSCRIPT_WAIT_SECONDS):
        # A freshly created thread may land on disk a moment after Codex reports it.
        deadline = time.monotonic() + max(0.0, wait)
        while True:
            if self.rollout_path and self.rollout_path.is_file():
                return self.rollout_path
            matches = list((Path.home() / ".codex" / "sessions").rglob(f"*{self.task_id}.jsonl"))
            if matches:
                return matches[-1]
            if time.monotonic() >= deadline:
                raise RuntimeError("找不到此任务的本地会话记录（Codex 尚未把该对话写入 ~/.codex/sessions）")
            time.sleep(0.5)

    def dispatch(self):
        # Replaying an existing durable receipt only reads that result; it must
        # not treat its own already-running turn as a new send. New requests
        # read the App's actual owner, not either project's local busy cache.
        prior = dispatch_receipt(self.request_id, self.task_id, self.prompt, self.model, self.effort) if self.request_id else None
        if not prior or prior.get('sent') is False:
            native_session_idle(self.task_id)
        request = {"threadId": self.task_id, "prompt": self.prompt}
        if self.request_id:
            request["requestId"] = self.request_id
        if self.model:
            request["model"] = self.model
        if self.effort:
            request["effort"] = self.effort
        try:
            request["token"] = TOKEN_FILE.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise NativeUnavailable("本机伴随连接尚未就绪，消息未发送，等待自动重连") from exc
        try:
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(25)
                try:
                    client.connect(str(RELAY_SOCKET))
                except OSError as exc:
                    raise NativeUnavailable("本机伴随连接尚未就绪，消息未发送，等待自动重连") from exc
                client.sendall((json.dumps(request, ensure_ascii=False) + "\n").encode())
                response = b""
                while b"\n" not in response:
                    chunk = client.recv(4096)
                    if not chunk:
                        break
                    response += chunk
                    if len(response) > 8192:
                        raise RuntimeError("伴随进程回执过长")
            reply = json.loads(response.split(b"\n", 1)[0])
        except (socket.timeout, TimeoutError) as exc:
            raise RuntimeError("伴随进程响应超时；消息是否送达尚无法确认，请先在 Codex App 检查") from exc
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            raise RuntimeError("伴随进程连接失败或回执无效；请在 Codex App 检查消息是否送达") from exc
        if reply.get("ok") is not True:
            detail = str(reply.get("error") or "未知错误")
            if reply.get("busy") and reply.get("sent") is False:
                raise NativeBusy(detail)
            if reply.get("unavailable") and reply.get("sent") is False:
                raise NativeUnavailable(detail)
            if reply.get("sent") is False or reply.get("rejected") or detail == "Invalid app tool request":
                raise NativeRejected(detail)
            if reply.get("sent"):
                detail += "；消息是否送达请在 Codex App 检查，避免重复发送"
            raise RuntimeError(detail)

    def wait_for_turn(self, path, offset):
        pending = b""
        target_turn = None
        completed = {}
        started_deadline = time.monotonic() + 60
        next_health_check = time.monotonic() + RELAY_HEALTH_INTERVAL
        disconnected_since = None
        unreadable_since = None
        file_identity = None
        # A confirmed App turn can spend hours building or waiting for a human.
        # Its terminal event, rather than elapsed execution time, ends the wait.
        while True:
            now = time.monotonic()
            try:
                with path.open("rb") as stream:
                    state = os.fstat(stream.fileno())
                    identity = (state.st_dev, state.st_ino)
                    if file_identity is not None and identity != file_identity:
                        raise RuntimeError("原会话记录已替换，无法安全核对本轮状态；未重新发送")
                    if state.st_size < offset:
                        raise RuntimeError("原会话记录已截断，无法安全核对本轮状态；未重新发送")
                    file_identity = identity
                    stream.seek(offset)
                    chunk = stream.read()
                    offset = stream.tell()
                unreadable_since = None
            except OSError:
                chunk = b""
                if unreadable_since is None:
                    unreadable_since = now
                elif now - unreadable_since >= ROLLOUT_READ_GRACE:
                    raise RuntimeError("持续无法读取原会话记录，暂时无法核对本轮状态；未重新发送")
            pending += chunk
            *lines, pending = pending.split(b"\n")
            for line in lines:
                try:
                    record = json.loads(line)
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                payload = record.get("payload") or {}
                if record.get("type") == "response_item" and delegated_prompt(payload) == self.prompt:
                    target_turn = (payload.get("internal_chat_message_metadata_passthrough") or {}).get("turn_id")
                    if target_turn:
                        self.changed(status="running", error=None,
                                     turn_id=target_turn,
                                     notice="消息已进入 Codex App；如需批准操作，请在 App 中处理。")
                if record.get("type") == "event_msg" and payload.get("type") in {"task_complete", "turn_aborted"}:
                    completed[payload.get("turn_id")] = payload.get("type")
                if (target_turn is not None and target_turn not in completed
                        and record.get("type") == "event_msg" and payload.get("type") == "task_started"
                        and payload.get("turn_id") != target_turn):
                    raise RuntimeError("出现更新的原会话回合，无法确认原任务是否完成；未重新发送")
            if target_turn is not None and target_turn in completed:
                if completed[target_turn] == "task_complete":
                    self.changed(status="completed", approval=None, notice=None)
                else:
                    self.changed(status="failed", approval=None, error="Codex App 中的本轮任务已中断")
                return
            if target_turn is None and time.monotonic() > started_deadline:
                raise RuntimeError("Codex App 已接收请求，但尚未看到对应回合；请在 App 中检查，避免重复发送")
            if now >= next_health_check:
                next_health_check = now + RELAY_HEALTH_INTERVAL
                health = relay_health()
                if health.get('status') == 'ready' and health.get('app_connected') is True:
                    disconnected_since = None
                elif disconnected_since is None:
                    disconnected_since = now
                elif now - disconnected_since >= APP_DISCONNECT_GRACE:
                    raise RuntimeError(CONNECTION_LOST_ERROR)
            time.sleep(0.5)

    def run(self):
        if not RELAY_SOCKET.is_socket():
            self.changed(status="waiting_relay", not_sent=True, error="等待 Codex App 伴随连接，消息未发送")
            return
        try:
            path = self.transcript_path()
            prior = dispatch_receipt(self.request_id, self.task_id, self.prompt, self.model, self.effort) if self.request_id else None
            offset = 0 if prior and prior.get('sent') is not False else path.stat().st_size
            self.dispatch()
            self.wait_for_turn(path, offset)
        except Exception as exc:
            # The desktop may reject a private relay call for a task that is
            # no longer loaded.  This is an explicit rejection (the rollout
            # remains untouched), so the supported App Server writer can try
            # the idle task without risking a duplicate turn.
            if isinstance(exc, NativeUnavailable):
                self.changed(status="waiting_session" if isinstance(exc, NativeBusy) else "waiting_relay", approval=None, not_sent=True, error=str(exc))
                return
            self.changed(status="failed", approval=None, error=str(exc)[:1000],
                         not_sent=isinstance(exc, NativeRejected))

    def start(self):
        threading.Thread(target=self.run, daemon=True, name=f"native-followup-{self.task_id[:8]}").start()
