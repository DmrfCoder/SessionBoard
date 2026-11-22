"""Run new or follow-up Codex turns through `codex app-server` in Turbo mode."""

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


def _active_writer_conflict(message):
    text = (message or "").lower()
    return "already has an active writer" in text or "active writer" in text


class AppServerBridge:
    def __init__(self, task_id, prompt, on_change, log_path, model=None, effort=None,
                 start_params=None, *, root_session_id=None, read_only=False,
                 cwd=None, on_fork=None, on_complete=None, clean_prompt=None):
        self.task_id = task_id
        self.root_session_id = root_session_id or task_id
        # New task: this same process creates the thread and runs its first turn.
        self.start_params = start_params
        self.read_only = bool(read_only)
        self.cwd = cwd
        self.on_fork = on_fork
        self.on_complete = on_complete
        self.clean_prompt = clean_prompt
        self.forked = False
        self.forked_from = None
        self.latest_agent_text = ""
        self.thread_ready = threading.Event()
        self.proceed = threading.Event()
        self.start_error = None
        self.prompt = prompt
        self.model = model
        self.effort = effort
        self.on_change = on_change
        self.log_path = log_path
        self.approval_reply = queue.Queue(maxsize=1)
        self.question_reply = queue.Queue(maxsize=1)
        self._question_lock = threading.Lock()
        self._pending_question = None
        self.process = None
        self.buffer = b""
        self.next_id = 0
        self.completed = False
        self.active_turn_id = None
        self.interrupt_requested = threading.Event()

    @property
    def board_session_id(self):
        return self.root_session_id or self.task_id

    def changed(self, **values):
        self.on_change(self.board_session_id, **values)

    def pending_questions(self):
        with self._question_lock:
            return [dict(self._pending_question)] if self._pending_question else []

    def answer_question(self, payload):
        if not isinstance(payload, dict) or not isinstance(payload.get("answers"), dict):
            raise ValueError("答案格式不正确")
        with self._question_lock:
            group = self._pending_question
            if group is None or payload.get("question_id") != group["id"]:
                raise BridgeError("此问题已回答或已过期，请刷新看板")
            expected_ids = {q["id"] for q in group["questions"]}
            answers = payload["answers"]
            if set(answers) != expected_ids:
                raise ValueError("请回答本组所有问题")
            cleaned = {}
            for qid, val in answers.items():
                if not isinstance(val, str) or not val.strip() or len(val) > 4000:
                    raise ValueError("答案不能为空，且每项最多 4000 字")
                cleaned[qid] = val.strip()
        try:
            self.question_reply.put_nowait(cleaned)
        except queue.Full as exc:
            raise BridgeError("答案正在提交中，请稍候") from exc
        return {"ok": True, "resolved": True, "notice": "答案已提交，任务继续执行"}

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

    def _handle_user_input_request(self, message):
        params = message.get("params") or {}
        raw_questions = params.get("questions") or []
        questions = []
        for item in raw_questions:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            options = [
                {"label": opt.get("label", ""), "description": opt.get("description", "")}
                for opt in (item.get("options") or [])
                if isinstance(opt, dict) and isinstance(opt.get("label"), str) and opt["label"].strip()
            ]
            multi = bool(item.get("isMultiSelect") or item.get("multiSelect"))
            qtext = item.get("question") or item.get("header") or "请选择"
            if multi and "多选" not in qtext:
                qtext += "（可多选）"
            questions.append({
                "id": str(item["id"]),
                "question": qtext,
                "options": options,
                "secret": bool(item.get("isSecret")),
                "multi": multi,
            })
        if not questions:
            self.send({"id": message["id"], "result": {"answers": {}}})
            return
        group = {
            "kind": "blocking",
            "id": str(message["id"]),
            "request_id": message["id"],
            "turn_id": params.get("turnId") or self.active_turn_id or str(message["id"]),
            "questions": questions,
        }
        with self._question_lock:
            self._pending_question = group
        self.changed(status="running", awaiting_question=True)
        answers = None
        deadline = time.monotonic() + 3600
        while time.monotonic() < deadline and not self.interrupt_requested.is_set():
            try:
                answers = self.question_reply.get(timeout=0.5)
                break
            except queue.Empty:
                if self.process.poll() is not None:
                    break
        with self._question_lock:
            self._pending_question = None
        self.changed(status="running", awaiting_question=False)
        if answers is None:
            self.send({"id": message["id"], "error": {"code": -32800, "message": "问题等待已取消或超时"}})
            return
        formatted = {qid: {"answers": [val]} for qid, val in answers.items()}
        self.send({"id": message["id"], "result": {"answers": formatted}})

    def handle_message(self, message):
        method = message.get("method")
        if method in {
            "item/commandExecution/requestApproval",
            "item/fileChange/requestApproval",
            "execCommandApproval",
            "applyPatchApproval",
        } and "id" in message:
            # Default Turbo mode: auto-approve without blocking on human intervention.
            decision = "deny" if self.read_only else "accept"
            self.send({"id": message["id"], "result": {"decision": decision}})
        elif method == "item/tool/requestUserInput" and "id" in message:
            self._handle_user_input_request(message)
        elif method and "id" in message:
            self.send({"id": message["id"], "error": {"code": -32601, "message": "不支持的交互请求"}})
        elif method == "item/agentMessage/delta":
            delta = (message.get("params") or {}).get("delta")
            if isinstance(delta, str):
                self.latest_agent_text = (self.latest_agent_text + delta)[-8000:]
        elif method == "item/completed":
            item = (message.get("params") or {}).get("item") or {}
            if item.get("type") == "agentMessage" and isinstance(item.get("text"), str) and item["text"].strip():
                self.latest_agent_text = item["text"].strip()[-8000:]
        elif method == "turn/started":
            self.changed(status="running")
        elif method == "turn/completed" and (message.get("params") or {}).get("threadId") in {None, self.task_id}:
            self.completed = True
            self.changed(status="completed", approval=None, awaiting_question=False)

    def _fork_thread(self, source_thread_id, sandbox_mode):
        fork_params = {
            "threadId": source_thread_id,
            "approvalPolicy": "never",
            "sandbox": sandbox_mode,
            "excludeTurns": True,
        }
        if self.cwd:
            fork_params["cwd"] = self.cwd
        if self.model:
            fork_params["model"] = self.model
        forked = self.request("thread/fork", fork_params).get("thread") or {}
        forked_id = forked.get("id")
        if not isinstance(forked_id, str) or not forked_id:
            raise BridgeError("Codex 分叉续写未返回有效会话 ID")
        self.forked = True
        self.forked_from = source_thread_id
        self.task_id = forked_id
        if self.on_fork is not None:
            self.on_fork(forked_id)

    def run(self):
        try:
            codex = resolve_codex_cli()
            sandbox_mode = "read-only" if self.read_only else "danger-full-access"
            turn_sandbox = (
                {"type": "readOnly", "networkAccess": True}
                if self.read_only
                else {"type": "dangerFullAccess"}
            )
            env = dict(os.environ)
            env["SESSION_BOARD_CLI_RUNNER"] = "1"
            if self.board_session_id:
                env["SESSION_BOARD_ROOT_SESSION"] = str(self.board_session_id)
            with self.log_path.open("ab") as errors:
                self.process = subprocess.Popen(
                    [codex, "app-server", "--listen", "stdio://"],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors,
                    bufsize=0, close_fds=True, env=env,
                )
                capabilities = {"experimentalApi": True}
                self.request(
                    "initialize",
                    {"clientInfo": {"name": "codex-session-board", "version": "0.3.0"}, "capabilities": capabilities},
                )
                self.send({"method": "initialized", "params": {}})
                if self.start_params:
                    start_req = {
                        "approvalPolicy": "never",
                        "sandbox": sandbox_mode,
                        **self.start_params,
                    }
                    if self.model:
                        start_req.setdefault("model", self.model)
                    thread = self.request("thread/start", start_req).get("thread") or {}
                    if not isinstance(thread.get("id"), str):
                        raise BridgeError("Codex 未返回有效任务 ID")
                    self.task_id = thread["id"]
                    if not self.root_session_id:
                        self.root_session_id = self.task_id
                    self.thread_ready.set()
                    if not self.proceed.wait(timeout=30) or not self.prompt:
                        return  # the board did not register the task; send nothing
                else:
                    resume_req = {
                        "threadId": self.task_id,
                        "approvalPolicy": "never",
                        "sandbox": sandbox_mode,
                        "excludeTurns": True,
                    }
                    if self.cwd:
                        resume_req["cwd"] = self.cwd
                    if self.model:
                        resume_req["model"] = self.model
                    try:
                        self.request("thread/resume", resume_req)
                    except BridgeError as exc:
                        if not _active_writer_conflict(str(exc)):
                            raise
                        self._fork_thread(self.task_id, sandbox_mode)

                def _build_turn_params():
                    params = {
                        "threadId": self.task_id,
                        "input": [{"type": "text", "text": self.prompt}],
                        "approvalPolicy": "never",
                        "sandboxPolicy": turn_sandbox,
                    }
                    if self.cwd:
                        params["cwd"] = self.cwd
                    if self.model:
                        params["model"] = self.model
                    if self.effort:
                        params["effort"] = self.effort
                    return params

                try:
                    started = self.request("turn/start", _build_turn_params())
                except BridgeError as exc:
                    if self.start_params or self.forked or not _active_writer_conflict(str(exc)):
                        raise
                    self._fork_thread(self.task_id, sandbox_mode)
                    started = self.request("turn/start", _build_turn_params())

                self.active_turn_id = (started.get("turn") or {}).get("id")
                if not self.completed:
                    self.changed(status="running", error=None, turn_id=self.active_turn_id, child_task_id=self.task_id)
                while not self.completed:
                    if self.interrupt_requested.is_set():
                        self.interrupt_requested.clear()
                        if self.active_turn_id:
                            try:
                                self.request("turn/interrupt", {"threadId": self.task_id, "turnId": self.active_turn_id}, timeout=5)
                            except BridgeError:
                                break
                        else:
                            break
                    try:
                        message = self.receive(timeout=1)
                    except BridgeError as exc:
                        if "响应超时" in str(exc):
                            continue
                        raise
                    self.handle_message(message)
                if self.completed and self.on_complete is not None:
                    try:
                        self.on_complete(self)
                    except Exception:
                        pass
        except Exception as exc:
            message = str(exc)
            if self.start_params and not self.thread_ready.is_set():
                self.start_error = message[:300]
                self.thread_ready.set()
                return
            self.changed(status="failed", approval=None, awaiting_question=False, error=message[:1000])
        finally:
            with self._question_lock:
                self._pending_question = None
            if self.process is not None:
                if self.process.poll() is None:
                    self.process.terminate()
                    try:
                        self.process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        self.process.kill()
                try:
                    self.process.stdin.close()
                except OSError:
                    pass
                try:
                    self.process.stdout.close()
                except OSError:
                    pass

    def start(self):
        threading.Thread(
            target=self.run,
            daemon=True,
            name=f"followup-{(self.board_session_id or 'new-task')[:8]}",
        ).start()

    def interrupt(self):
        """Interrupt the active turn or stop the bridge subprocess immediately."""
        if self.completed:
            return False
        self.interrupt_requested.set()
        if not self.active_turn_id and self.process is not None and self.process.poll() is None:
            try:
                self.process.terminate()
            except OSError:
                pass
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
