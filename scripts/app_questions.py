"""Answer App-owned questions through its existing, same-user IPC router.

This is an internal desktop protocol, not a second app-server writer. Connections
are short lived; no new daemon, no App binary changes and no UI automation.
"""
import hashlib
import json
import os
from pathlib import Path
import socket
import stat
import struct
import threading
import time
import uuid


class QuestionError(RuntimeError):
    def __init__(self, *args, stale=False):
        super().__init__(*args)
        self.stale = bool(stale)


class AppIPC:
    def __init__(self, path=None):
        self.path = Path(path or Path.home() / '.codex/ipc/ipc.sock')
        self.client_id = 'initializing-client'
        self.owner = None
        self.session_id = None
        self.socket = None

    def __enter__(self):
        try:
            info, parent = self.path.lstat(), self.path.parent.lstat()
            if (not stat.S_ISSOCK(info.st_mode) or not stat.S_ISDIR(parent.st_mode)
                    or info.st_uid != os.getuid() or parent.st_uid != os.getuid()
                    or parent.st_mode & 0o022):
                raise QuestionError('Codex App 本地连接权限异常')
            self.socket = socket.socket(socket.AF_UNIX)
            self.socket.settimeout(6)
            self.socket.connect(str(self.path))
            self.client_id = self.request('initialize', {'clientType': 'session-board'}, 0)['result']['clientId']
            return self
        except (OSError, KeyError, QuestionError) as exc:
            self.__exit__(None, None, None)
            raise QuestionError('Codex App 问题连接暂不可用，请确认 App 已启动') from exc

    def __exit__(self, *args):
        if self.socket:
            self.socket.close()

    def send(self, value):
        body = json.dumps(value, ensure_ascii=False).encode()
        self.socket.sendall(struct.pack('<I', len(body)) + body)

    def receive(self):
        def read(size):
            data = b''
            while len(data) < size:
                chunk = self.socket.recv(size - len(data))
                if not chunk:
                    raise QuestionError('Codex App 连接中断；提交结果需核对')
                data += chunk
            return data
        size = struct.unpack('<I', read(4))[0]
        if not 0 < size <= 32 * 1024 * 1024:
            raise QuestionError('Codex App 状态数据大小异常')
        return json.loads(read(size))

    def request(self, method, params, version=1):
        request_id = str(uuid.uuid4())
        self.send({'type': 'request', 'requestId': request_id, 'sourceClientId': self.client_id,
                   'version': version, 'method': method, 'params': params,
                   **({'targetClientId': self.owner} if self.owner else {})})
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            message = self.receive()
            if message.get('type') == 'client-discovery-request':
                self.send({'type': 'client-discovery-response', 'requestId': message['requestId'],
                           'response': {'canHandle': False}})
            if message.get('requestId') == request_id:
                if message.get('resultType') != 'success':
                    raise QuestionError('Codex App 未接受此请求：' + str(message.get('error', '未知错误'))[:300])
                return message
        raise QuestionError('Codex App 响应超时；请先核对提交结果')

    def discover_owner(self, session_id):
        if self.owner is None:
            reply = self.request('thread-owner-discovery', {'hostId': 'local', 'conversationId': session_id})
            self.owner = reply['handledByClientId']
        self.session_id = session_id
        return self.owner

    def snapshot(self, session_id):
        self.discover_owner(session_id)
        self.send({'type': 'broadcast', 'method': 'thread-stream-following-changed', 'version': 1,
                   'sourceClientId': self.client_id, 'targetClientIds': [self.owner],
                   'params': {'hostId': 'local', 'conversationId': session_id, 'following': True}})
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            message = self.receive()
            params = message.get('params') or {}
            change = params.get('change') or {}
            if (message.get('method') == 'thread-stream-state-changed'
                    and message.get('sourceClientId') == self.owner
                    and params.get('conversationId') == session_id and change.get('type') == 'snapshot'):
                return change['conversationState']
        raise QuestionError('未收到 Codex App 当前问题状态')


def turns_in(state):
    history = (state.get('turnHistory') or {}).get('history') or {}
    entities = history.get('entitiesByKey') or {}
    return list(entities.values()) if entities else state.get('turns', [])


def answer_display(text):
    """Render native answer envelopes as human questions/answers on the board."""
    prefix, suffix = '<send_user_message_question_reply>', '</send_user_message_question_reply>'
    if not isinstance(text, str) or not text.strip().startswith(prefix) or not text.strip().endswith(suffix):
        return text
    try:
        answers = json.loads(text.strip()[len(prefix):-len(suffix)])
        if not isinstance(answers, list) or not answers or any(
                not isinstance(a, dict) or not isinstance(a.get('question'), str)
                or not isinstance(a.get('answer'), str) for a in answers):
            return text
        return '\n\n'.join(a['question'] + '\n回答：' + a['answer'] for a in answers)
    except (ValueError, TypeError):
        return text


def pending_questions(state):
    """Mirror App's pending IDs; do not revive questions from completed turns."""
    pending = []
    turns = {turn.get('turnId'): turn for turn in turns_in(state) if turn.get('status') == 'inProgress'}
    for request in state.get('requests', []):
        params = request.get('params') or {}
        if request.get('method') != 'item/tool/requestUserInput' or params.get('turnId') not in turns:
            continue
        questions = [{'id': q['id'], 'question': q.get('question', ''),
                      'options': q.get('options') or [], 'secret': bool(q.get('isSecret'))}
                     for q in params.get('questions', []) if q.get('id')]
        if questions:
            pending.append({'kind': 'blocking', 'id': str(request['id']),
                            'request_id': request['id'], 'turn_id': params['turnId'], 'questions': questions})
    for turn_id, turn in turns.items():
        answered = set()
        for item in turn.get('items', []):
            if item.get('type') == 'steeringUserMessage' and item.get('status') != 'accepted':
                continue
            content = item.get('content') if item.get('type') == 'userMessage' else item.get('input') if item.get('type') == 'steeringUserMessage' else None
            if not isinstance(content, list) or len(content) != 1:
                continue
            text = content[0].get('text', '')
            prefix, suffix = '<send_user_message_question_reply>', '</send_user_message_question_reply>'
            if text.strip().startswith(prefix) and text.strip().endswith(suffix):
                try:
                    replies = json.loads(text.strip()[len(prefix):-len(suffix)])
                    answered.update(reply['questionItemId'] for reply in replies)
                except (ValueError, KeyError, TypeError):
                    pass
        for item in turn.get('items', []):
            if item.get('type') != 'agentMessage' or not item.get('questions'):
                continue
            questions = []
            for index, question in enumerate(item['questions']):
                qid = json.dumps(['request_user_input_async', item['id'], index], separators=(',', ':'))
                if qid not in answered:
                    questions.append({'id': qid, 'question': question.get('title', ''),
                                      'options': question.get('options') or []})
            if questions:
                pending.append({'kind': 'async', 'id': item['id'], 'turn_id': turn_id, 'questions': questions})
    return pending


class QuestionService:
    def __init__(self, client_factory=AppIPC):
        self.client_factory = client_factory
        self.lock = threading.Lock()
        self.cache = {}
        self.submissions = {}

    def get(self, session_id):
        with self.lock:
            cached = self.cache.get(session_id)
            if cached and time.monotonic() - cached[0] < 2:
                return cached[1]
        try:
            with self.client_factory() as client:
                result = {'connected': True, 'pending': pending_questions(client.snapshot(session_id))}
        except (QuestionError, OSError, ValueError, KeyError, TypeError) as exc:
            result = {'connected': False, 'pending': [], 'error': str(exc)[:400]}
        with self.lock:
            if len(self.cache) > 100:
                self.cache.clear()
            self.cache[session_id] = (time.monotonic(), result)
        return result

    def answer(self, session_id, payload):
        if not isinstance(payload, dict) or not isinstance(payload.get('answers'), dict):
            raise ValueError('答案格式不正确')
        request_key = payload.get('client_request_id')
        if not isinstance(request_key, str) or not 8 <= len(request_key) <= 100:
            raise ValueError('提交标识不正确')
        fingerprint = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        key = (session_id, request_key)
        # Serialize submission and fresh validation, including simultaneous tabs.
        with self.lock:
            previous = self.submissions.get(key)
            if previous:
                if previous['fingerprint'] != fingerprint:
                    raise ValueError('同一提交标识不能更改答案')
                return previous['result']
            with self.client_factory() as client:
                state = client.snapshot(session_id)
                pending = pending_questions(state)
                group = next((q for q in pending if q['id'] == payload.get('question_id')
                              and q['turn_id'] == payload.get('turn_id')), None)
                if group is None:
                    raise QuestionError('此问题已回答或已过期，请刷新看板', stale=True)
                answers = payload['answers']
                if set(answers) != {q['id'] for q in group['questions']}:
                    raise ValueError('请回答本组所有问题')
                if any(not isinstance(a, str) or not a.strip() or len(a) > 4000 for a in answers.values()):
                    raise ValueError('答案不能为空，且每项最多 4000 字')
                if group['kind'] == 'blocking':
                    method = 'thread-follower-submit-user-input'
                    params = {'conversationId': session_id, 'requestId': group['request_id'],
                              'response': {'answers': {qid: {'answers': [a.strip()]} for qid, a in answers.items()}}}
                else:
                    replies = [{'questionItemId': q['id'], 'question': q['question'], 'answer': answers[q['id']].strip()}
                               for q in group['questions']]
                    text = '<send_user_message_question_reply>\n' + json.dumps(replies, ensure_ascii=False) + '\n</send_user_message_question_reply>'
                    method = 'thread-follower-steer-turn'
                    message_id = str(uuid.uuid4())
                    params = {'conversationId': session_id, 'input': [{'type': 'text', 'text': text, 'text_elements': []}],
                              'clientUserMessageId': message_id, 'attachments': [],
                              'restoreMessage': {'id': message_id, 'text': text, 'cwd': state.get('cwd'),
                                  'createdAt': int(time.time() * 1000), 'requiresExistingOwner': True,
                                  'context': {'prompt': text, 'turnTrigger': 'send_user_message_async_question',
                                              'addedFiles': [], 'fileAttachments': [], 'imageAttachments': [], 'ideContext': None},
                                  'responsesapiClientMetadata': {'source': 'codex'}}}
                # Never automatically retry a request whose delivery is uncertain.
                result = {'ok': False, 'uncertain': True, 'error': '答案发送结果待核对，请勿重复提交；可在 App 查看'}
                self.submissions[key] = {'fingerprint': fingerprint, 'result': result}
                try:
                    client.request(method, params)
                    remaining = pending_questions(client.snapshot(session_id))
                    resolved = not any(q['id'] == group['id'] and q['turn_id'] == group['turn_id'] for q in remaining)
                    result = {'ok': True, 'resolved': resolved,
                              'notice': '答案已提交，原任务继续执行' if resolved else 'App 已接收答案，等待问题状态更新'}
                except (QuestionError, OSError, ValueError) as exc:
                    result['error'] = str(exc)[:400] + '；请先在 App 核对，避免重复提交'
                self.submissions[key]['result'] = result
                if len(self.submissions) > 2000:
                    oldest = next(iter(self.submissions))
                    self.submissions.pop(oldest)
                self.cache.pop(session_id, None)
                return result
