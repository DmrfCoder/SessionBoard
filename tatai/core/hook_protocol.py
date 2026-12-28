"""Versioned facts shared by Tower's host adapters and Hook policy extensions."""
from __future__ import annotations

from collections import OrderedDict
from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
import json
import re
from threading import Condition, Lock
from time import monotonic
from unicodedata import normalize
from uuid import uuid4

PROTOCOL_VERSION = 2
EVENT_QUESTION_ANSWERED = 'QuestionAnswered'
VALID_INPUT_KINDS = frozenset({'human', 'question_answer', 'team_internal', 'workflow_internal', 'scheduled', 'system', 'bridge_api', 'external_api', 'share_guest'})
VALID_DELIVERY_CHANNELS = frozenset({
    'live_ticket', 'desktop_takeover', 'direct_followup', 'app_server_sync', 'app_server_async', 'codex_app_native', 'desktop_native',
})
PROMPT_ENTRY_EVENTS = frozenset({'PreInvocation', 'UserPromptSubmit'})
_TOOL_RESPONSE_LIMIT = 16 * 1024
_DELIVERED_PROMPT_LIMIT = 64 * 1024
_REQUEST_TAG = re.compile(r'<session-board-request>([A-Za-z0-9_-]{8,100})</session-board-request>')
_BOARD_MARKER = re.compile(r'【看板(?:追问|新会话)】')
_TRAE_RELAY_PREFIX = re.compile(r'这是用户通过会话看板提交给本 TRAE 原对话的追问，沿用本对话的模型和思考深度。')
_INTERACTION = re.compile(r'<session-board-interaction>.*?</session-board-interaction>', re.DOTALL)
_TEAM = re.compile(r'<tower-team-context>\s*.*?</tower-team-context>', re.DOTALL)
_TEAM_POLICY = re.compile(r'<tower-archive-policy>\s*(.*?)\s*</tower-archive-policy>', re.DOTALL)
_SEPARATOR = re.compile(r'[ \t]*(?:\r?\n(?:[ \t]*\r?\n)?)?')
_BOARD_SOURCES = frozenset({'board', 'board_desktop', 'board_cli', 'tower', 'scheduled', 'workflow', 'team'})
_AUTOMATED_SOURCES = frozenset({'bridge_api', 'local_api', 'share_guest', 'schedule', 'scheduled',
                                'workflow', 'team', 'system', 'background', 'automation', 'script', 'cli_bridge'})
_NATIVE_SOURCES = frozenset({'desktop_native', 'host_native', 'desktop', 'app', 'user_explicit', 'terminal'})
_RECOMMENDED_MARKER = r'(?:\((?:recommended|推荐)\)|（推荐）)'
_RECOMMENDED = re.compile(rf'^{_RECOMMENDED_MARKER}\s*|\s*{_RECOMMENDED_MARKER}$', re.IGNORECASE)
_MULTI_SUFFIX = re.compile(r'\s*\(可多选(?:,用逗号分隔)?\)$')
_SPLIT_SELECTIONS = re.compile(r'[,，、;；\n]')
_INSTALL_LOCK = Lock()


def _board_registry(board, attribute, factory):
    with _INSTALL_LOCK:
        registry = getattr(board, '__dict__', {}).get(attribute)
        if registry is None:
            registry = factory()
            setattr(board, attribute, registry)
        return registry


def _leading_envelope(prompt, *, keep_board=False):
    """Peel recognized leading wrappers and retain the first trusted envelope ID."""
    from cli_continuations import APP_SYNC_RE, HANDOFF_RE
    from tatai.core.prompts import WORKSPACE_PREFIX_RE, _WORKTREE_PREFIX_RE

    kept = []
    request_id = None
    team_policy = None
    wrapped = False
    board_envelope = True
    while prompt:
        body = prompt.lstrip()
        if worktree := _WORKTREE_PREFIX_RE.match(body):
            wrapped = True
            prompt = body[_SEPARATOR.match(body, worktree.end()).end():]
            continue
        request = _REQUEST_TAG.match(body) if board_envelope else None
        wrapper = WORKSPACE_PREFIX_RE.match(body) or HANDOFF_RE.match(body) or APP_SYNC_RE.match(body)
        if board_envelope:
            wrapper = request or _BOARD_MARKER.match(body) or _TRAE_RELAY_PREFIX.match(body) or _INTERACTION.match(body) or wrapper
        if wrapper:
            wrapped = True
            if request and request_id is None:
                request_id = request.group(1)
            remainder = body[wrapper.end():].lstrip()
            if keep_board:
                kept.append(prompt[:len(prompt) - len(remainder)])
            prompt = remainder
            continue
        if keep_board:
            break
        team = _TEAM.match(body)
        policy = _TEAM_POLICY.search(team.group()) if team else _TEAM_POLICY.match(body)
        if not (team or policy):
            break
        board_envelope = False
        if policy and team_policy is None:
            try:
                decoded = json.loads(policy.group(1))
                if isinstance(decoded, dict):
                    team_policy = decoded
            except ValueError:
                pass
        wrapped = True
        prompt = body[_SEPARATOR.match(body, (team or policy).end()).end():]
    return ''.join(kept) + prompt, request_id, team_policy, wrapped


def strip_hook_worktree_prefixes(prompt):
    """Legacy extension prompt view with the board and team envelopes intact."""
    return _leading_envelope(prompt, keep_board=True)[0]


def extract_leading_request_id(prompt):
    if not isinstance(prompt, str) or '<session-board-request>' not in prompt:
        return None
    return _leading_envelope(prompt)[1]


def prompt_fingerprint(prompt):
    return sha256(prompt.encode('utf-8', errors='surrogatepass')).hexdigest() if isinstance(prompt, str) else None


def host_turn_identity(event):
    return next(((field, event[field]) for field in ('turn_id', 'prompt_id', 'execution_num')
                 if event.get(field) is not None), None)


class DispatchIntentRegistry:
    """Bounded LRU with exact dispatch IDs and scoped fingerprints for unmarked transports."""

    def __init__(self, *, capacity=2048, ttl=6 * 3600):
        self.capacity = capacity
        self.ttl = ttl
        self.lock = Lock()
        self._records = OrderedDict()
        self.by_request_id = {}
        self.by_session_fingerprint = {}

    def _remove(self, key):
        record, _, fingerprint = self._records.pop(key)
        request_id = record['request_id']
        if self.by_request_id.get(request_id) == key:
            self.by_request_id.pop(request_id, None)
        if fingerprint is not None:
            keys = self.by_session_fingerprint[fingerprint]
            keys.remove(key)
            if not keys:
                del self.by_session_fingerprint[fingerprint]

    def register(self, record, delivered_prompt, *, preserve_classification: bool = False):
        now = monotonic()
        request_id = record['request_id']
        key = uuid4().hex
        with self.lock:
            for old, (_, expires, _) in tuple(self._records.items()):
                if now >= expires:
                    self._remove(old)
            previous = self.by_request_id.get(request_id)
            if previous is not None:
                if preserve_classification:
                    existing = self._records[previous][0]
                    record = dict(record)
                    for field in ('input_kind', 'source', 'team_meta', 'question_reply', 'provenance_verified'):
                        record[field] = existing.get(field)
                    if existing.get('raw_text'):
                        record['raw_text'] = existing['raw_text']
                    record['session_id'] = existing.get('session_id') or record.get('session_id')
                    record['has_images'] = bool(existing.get('has_images') or record.get('has_images'))
                    record['quote_present'] = bool(existing.get('quote_present') or record.get('quote_present'))
                    record['provider'] = record.get('provider') or existing.get('provider')
                self._remove(previous)
            session_id = record['session_id']
            fingerprint = (session_id, prompt_fingerprint(delivered_prompt)) if session_id and delivered_prompt else None
            bounded_prompt = None
            if isinstance(delivered_prompt, str):
                bounded_prompt = delivered_prompt.encode('utf-8', errors='replace')[:_DELIVERED_PROMPT_LIMIT].decode(
                    'utf-8', errors='ignore',
                )
            record = dict(record, delivered_prompt=bounded_prompt)
            self._records[key] = (deepcopy(record), now + self.ttl, fingerprint)
            if request_id:
                self.by_request_id[request_id] = key
            if fingerprint:
                self.by_session_fingerprint.setdefault(fingerprint, set()).add(key)
            while len(self._records) > self.capacity:
                self._remove(next(iter(self._records)))
            return deepcopy(record)

    def resolve(self, *, request_id, session_ids, provider, fingerprint, allow_fingerprint):
        with self.lock:
            candidates = [(self.by_request_id.get(request_id), 'registry_request_id')]
            if allow_fingerprint and fingerprint:
                now = monotonic()
                for sid in session_ids:
                    keys = self.by_session_fingerprint.get((sid, fingerprint), set())
                    for key in tuple(keys):
                        if self._records[key][1] <= now:
                            self._remove(key)
                    if len(keys) == 1:
                        candidates.append((next(iter(keys)), 'registry_fingerprint'))
            for key, resolution in candidates:
                if key is None or key not in self._records:
                    continue
                record, expires, _ = self._records[key]
                if monotonic() >= expires:
                    self._remove(key)
                    continue
                if record['session_id'] and record['session_id'] not in session_ids:
                    continue
                if record['provider'] and provider and record['provider'] != provider:
                    continue
                self._records.move_to_end(key)
                return deepcopy(record), resolution
        return None, None


def register_dispatch_intent(
    board, *, request_id=None, session_id=None, raw_text='', delivered_prompt=None, input_kind='human',
    source='board', provider=None, has_images=False, quote_present=False, team_meta=None, workspace_meta=None,
    question_reply=None, preserve_classification: bool = False, provenance_verified=None,
):
    if input_kind not in VALID_INPUT_KINDS:
        raise ValueError(f'invalid input kind: {input_kind}')
    if provenance_verified is None:
        provenance_verified = input_kind == 'human' and source in {'board', 'board_desktop', 'desktop_native'}
    record = dict(provenance_verified=bool(provenance_verified), request_id=request_id, session_id=session_id, raw_text=raw_text, input_kind=input_kind,
                  source=source, provider=provider, has_images=bool(has_images), quote_present=bool(quote_present),
                  team_meta=team_meta, workspace_meta=workspace_meta, question_reply=question_reply)
    return _board_registry(board, '_hook_dispatch_intents', DispatchIntentRegistry).register(
        record, raw_text if delivered_prompt is None else delivered_prompt,
        preserve_classification=preserve_classification or source == 'team',
    )


def _input(text, kind, source, request_id, resolution, *, has_images=False, quote_present=False, provenance_verified=None):
    if provenance_verified is None:
        provenance_verified = kind == 'human' and source in {'board', 'board_desktop', 'desktop_native'}
    return dict(provenance_verified=provenance_verified, text=text, kind=kind, source=source, request_id=request_id,
                is_human=kind in {'human', 'question_answer'}, has_images=has_images,
                quote_present=quote_present, resolution=resolution)


def resolve_user_input(board, event, *, host_root, raw_prompt_text):
    from tatai.core.prompts import BOARD_IMAGES_MARKER, REPLY_LANGUAGE_NOTE, strip_reply_style, strip_visual_guidance

    raw = raw_prompt_text if isinstance(raw_prompt_text, str) else ''
    source = event.get('source')
    source_key = source.lower() if isinstance(source, str) else ''
    origin = event.get('input_origin')
    automated_source = origin if isinstance(origin, str) and origin else (source_key if source_key in _AUTOMATED_SOURCES else None)
    native = source_key in _NATIVE_SOURCES and not automated_source
    trusted_request_id = next((event[key] for key in ('dispatch_request_id', 'request_id', 'client_request_id')
                               if isinstance(event.get(key), str) and event[key]), None)
    if event.get('hook_event_name') == EVENT_QUESTION_ANSWERED or event.get('_legacy_question_reply'):
        return _input('', 'system' if automated_source else 'question_answer', automated_source or source or 'board',
                      trusted_request_id, 'tower_unwrap'), None
    if native and not trusted_request_id and (event.get('provider') not in {None, 'codex'}
                                               or not parse_codex_question_reply_prompt(raw)):
        return _input(raw, 'human', 'desktop_native', None, 'host_native'), None
    text, envelope_id, policy, wrapped = _leading_envelope(raw)
    request_id = trusted_request_id or (envelope_id if not native else None)
    # An unmarked desktop message can be byte-identical to an earlier dispatch.
    # Only a trusted route marker makes a fingerprint lookup eligible.
    board_origin = (wrapped or source_key in _BOARD_SOURCES or event.get('cli_runner') is True
                    or event.get('is_child_continuation') is True or event.get('board_driven_turn') is True)
    session_ids = tuple(dict.fromkeys(sid for sid in (host_root, event.get('session_id')) if sid))
    record, resolution = _board_registry(board, '_hook_dispatch_intents', DispatchIntentRegistry).resolve(
        request_id=request_id, session_ids=session_ids, provider=event.get('provider'),
        fingerprint=prompt_fingerprint(raw), allow_fingerprint=board_origin and not native and request_id is None,
    )
    if record is not None:
        kind = record['input_kind']
        if automated_source and kind in {'human', 'question_answer'}:
            kind = 'bridge_api' if automated_source == 'bridge_api' else 'system'
        return _input(record['raw_text'], kind, automated_source or record['source'], record['request_id'], resolution,
                      has_images=record['has_images'], quote_present=record['quote_present'],
                      provenance_verified=False if automated_source else record.get('provenance_verified', False)), record

    if (not automated_source and event.get('provider') in {None, 'codex'}
            and parse_codex_question_reply_prompt(raw) is not None):
        # The envelope is a receipt, not a new human goal. Keep raw only in the event.
        return _input('', 'question_answer', 'desktop_native', None, 'host_native'), None

    visible = strip_reply_style(strip_visual_guidance(text))
    wrapped = wrapped or visible != text
    text = visible
    had_language_note = text.endswith(REPLY_LANGUAGE_NOTE)
    if had_language_note:
        text = text[:-len(REPLY_LANGUAGE_NOTE)]
    # The quote and attachment blocks are terminal, structured Tower wrappers.
    has_images = BOARD_IMAGES_MARKER in text and text.endswith('\n</codex-board-images>')
    if has_images:
        text = text.rsplit(BOARD_IMAGES_MARKER, 1)[0]
    has_quote = False
    if text.startswith('请回答下面的用户新问题。') and '用户新问题：\n' in text:
        question, marker, quotation = text.split('用户新问题：\n', 1)[1].rpartition('\n\n引用消息（JSON 数据）：\n')
        if marker:
            try:
                quote = json.loads(quotation)
                has_quote = isinstance(quote, dict) and quote.get('role') in {'user', 'assistant'} and isinstance(quote.get('text'), str)
            except ValueError:
                pass
            if has_quote:
                text = question
    wrapped = wrapped or had_language_note or has_images or has_quote
    kind = event.get('input_kind')
    if not isinstance(kind, str) or kind not in VALID_INPUT_KINDS:
        if event.get('question_reply') is not None:
            kind = 'question_answer'
        elif (policy or {}).get('user_input') is False:
            kind = 'team_internal'
        elif event.get('async_rewake') is True or event.get('injected_prompt') is True:
            kind = 'system'
        else:
            kind = 'human'
    if automated_source:
        from tatai.core.human_inputs import _automatic
        classification = _automatic(automated_source)
        if kind in {'human', 'question_answer'}:
            kind = classification.input_kind
        source = classification.source
    resolution = 'tower_unwrap' if wrapped or board_origin or trusted_request_id or kind != 'human' else 'host_native'
    if not automated_source:
        if resolution == 'host_native':
            source = 'desktop_native'
        elif source_key not in _BOARD_SOURCES and kind != 'question_answer':
            source = 'board'
    if not automated_source and source_key and source_key not in _BOARD_SOURCES and source_key not in _NATIVE_SOURCES and kind == 'human':
        kind, source, resolution = 'external_api', source_key, 'tower_unwrap'
    return _input(text, kind, source, request_id, resolution, has_images=has_images, quote_present=has_quote), None


@dataclass
class _Turn:
    turn_seq: int = 0
    turn_id: str | None = None
    last_request_id: str | None = None
    last_prompt_fp: str | None = None
    turn_open: bool = False
    last_step_idx: int | None = None
    user_input: dict | None = None
    host_turn: tuple | None = None

    def snapshot(self, phase, is_new=False):
        return dict(turn_seq=self.turn_seq, turn_id=self.turn_id, last_request_id=self.last_request_id,
                    last_prompt_fp=self.last_prompt_fp, turn_open=self.turn_open, last_step_idx=self.last_step_idx,
                    phase=phase, is_new_user_turn=is_new, is_human_input=bool((self.user_input or {}).get('is_human')))


class TurnStateTracker:
    def __init__(self, *, capacity=2048):
        self.capacity = capacity
        self.lock = Lock()
        self.turns = OrderedDict()

    def _get(self, key):
        turn = self.turns.setdefault(key, _Turn())
        self.turns.move_to_end(key)
        while len(self.turns) > self.capacity:
            self.turns.popitem(last=False)
        return turn

    @staticmethod
    def _step(turn, event):
        step = event.get('step_idx')
        if type(step) is int:
            turn.last_step_idx = step if turn.last_step_idx is None else max(turn.last_step_idx, step)

    def observe_prompt(self, key, *, provider, event, user_input):
        with self.lock:
            turn = self._get(key)
            if event.get('entry_policy_degraded') is True:
                human = bool(user_input['is_human'])
                return dict(turn.snapshot('recovery', human), is_human_input=human)
            request_id = user_input['request_id']
            fp = prompt_fingerprint(user_input['text'])
            has_input = bool(user_input['text'] or user_input['has_images'] or request_id)
            new = event.get('hook_event_name') == 'UserPromptSubmit'
            if provider == 'antigravity':
                host_turn = host_turn_identity(event)
                comparable = bool(host_turn and turn.host_turn and host_turn[0] == turn.host_turn[0])
                changed_execution = comparable and host_turn != turn.host_turn and not request_id
                new_input = has_input and (request_id != turn.last_request_id or fp != turn.last_prompt_fp)
                new = bool(new_input or changed_execution or (has_input and not turn.turn_open and not comparable))
                if host_turn is not None:
                    turn.host_turn = host_turn
            if new:
                turn.turn_seq += 1
                turn.turn_id = uuid4().hex
                turn.turn_open = True
                turn.last_request_id = request_id
                turn.last_prompt_fp = fp
                turn.last_step_idx = None
                turn.user_input = dict(user_input)
            self._step(turn, event)
            phase = 'continuation'
            human = user_input['is_human'] and (has_input or provider != 'antigravity')
            if new:
                phase = 'question_answer' if user_input['kind'] == 'question_answer' else (
                    'new_turn' if human else 'internal'
                )
            return turn.snapshot(phase, bool(new and human))

    def current_turn(self, key, *, event, phase_override=None):
        with self.lock:
            turn = self._get(key)
            self._step(turn, event)
            return turn.snapshot(phase_override or 'continuation')

    def current_user_input(self, key):
        with self.lock:
            turn = self.turns.get(key)
            return dict(turn.user_input) if turn and turn.user_input else None

    def close_turn(self, key, *, event, interrupted=False):
        with self.lock:
            turn = self._get(key)
            self._step(turn, event)
            turn.turn_open = False
            return turn.snapshot('interrupted' if interrupted else 'closed')


def turn_state_tracker(board):
    return _board_registry(board, '_hook_turn_tracker', TurnStateTracker)


def _norm_text(value):
    return ' '.join(normalize('NFKC', value).split()) if isinstance(value, str) else ''


def _option_display_label(option):
    label = option.get('label') if isinstance(option, dict) else option
    return _RECOMMENDED.sub('', label.strip()).strip() if isinstance(label, str) else ''


def _option_match_key(label):
    return _norm_text(label)


def _question_options(question):
    options = {}
    for option in question.get('options') or ():
        label = _option_display_label(option)
        if key := _option_match_key(label):
            options.setdefault(key, label)
    return options


def _question_title(question):
    return _MULTI_SUFFIX.sub('', _norm_text(question.get('question')))


def _question_is_multi(question):
    return bool(any(question.get(key) for key in ('multi', 'multiSelect', 'isMultiSelect', 'is_multi_select'))
                or _MULTI_SUFFIX.search(_norm_text(question.get('question'))))


def canonical_question_key(questions):
    normalized = [
        [_question_title(question), sorted(_question_options(question)), _question_is_multi(question)]
        for question in questions if isinstance(question, dict)
    ]
    return prompt_fingerprint(json.dumps(normalized, ensure_ascii=False, separators=(',', ':')))[:24]


def _answer_values(value):
    custom = False
    if isinstance(value, dict):
        custom = any(isinstance(value.get(key), str) and value[key].strip() for key in ('other', 'custom'))
        value = next((value[key] for key in ('other', 'custom', 'text', 'value')
                      if isinstance(value.get(key), str) and value[key].strip()), None)
    values = value if isinstance(value, (list, tuple)) else [value]
    return [item.strip() for item in values if isinstance(item, str) and item.strip()], custom


def question_reply_content_fingerprint(questions, answers, *, turn_id=None) -> str | None:
    """Same-turn answer identity independent of transport IDs and option metadata."""
    if not isinstance(answers, dict):
        return None
    rows = []
    for index, question in enumerate(questions or ()):
        if not isinstance(question, dict):
            continue
        text = question.get('question') or ''
        qid = question.get('id') or f'q{index}'
        values, _ = _answer_values(answers.get(qid, answers.get(text)))
        normalized = sorted({key for value in values
                             if (key := _option_match_key(_option_display_label(value)))})
        if normalized:
            rows.append([_question_title(question), normalized])
    if not rows:
        return None
    return sha256(json.dumps([turn_id, rows], ensure_ascii=False, separators=(',', ':'))
                  .encode('utf-8', errors='surrogatepass')).hexdigest()[:24]


def build_question_reply(question_id, questions, answers, delivery_channel, *, source='board'):
    if delivery_channel not in VALID_DELIVERY_CHANNELS:
        raise ValueError(f'invalid delivery channel: {delivery_channel}')
    if not isinstance(answers, dict):
        raise ValueError('expected question answers by ID')
    questions = [question for question in questions if isinstance(question, dict)]
    rows = []
    for index, question in enumerate(questions):
        text = question.get('question') or ''
        qid = question.get('id') or f'q{index}'
        if qid not in answers and text not in answers:
            continue
        values, explicit_custom = _answer_values(answers[qid] if qid in answers else answers[text])
        custom = explicit_custom
        options = _question_options(question)
        selected = []
        for value in values:
            label = _option_display_label(value)
            key = _option_match_key(label)
            parts = [key] if key in options or not _question_is_multi(question) else [
                _option_match_key(_option_display_label(part)) for part in _SPLIT_SELECTIONS.split(label) if part.strip()
            ]
            for part in parts:
                if part in options and not explicit_custom:
                    display_label = options[part]
                    if display_label not in selected:
                        selected.append(display_label)
                else:
                    custom = True
        row = dict(question_id=qid, question=text, answer=values, selected_options=selected, is_custom=custom)
        if question.get('secret') or question.get('isSecret'):
            row.update(answer=[], selected_options=[], redacted=True)
        rows.append(row)
    return dict(question_id=question_id, canonical_key=canonical_question_key(questions),
                delivery_channel=delivery_channel, source=source, answers=rows)


_DESKTOP_REJECTED = re.compile(
    r'用户在会话看板已回答|用户跳过了提问选项卡片|tool call denied|encountered error', re.IGNORECASE,
)


def _desktop_questions(questions):
    if isinstance(questions, str):
        try:
            questions = json.loads(questions)
        except ValueError:
            return []
    if not isinstance(questions, (list, tuple)):
        return []
    return [dict(question, id=question.get('id') or f'q{index}')
            for index, question in enumerate(questions) if isinstance(question, dict)
            and isinstance(question.get('question'), str) and question['question'].strip()]


def _desktop_answers(questions, raw_answers):
    answers = {}
    if not isinstance(raw_answers, (dict, list, tuple)):
        return None
    for index, question in enumerate(questions):
        qid = question['id']
        if isinstance(raw_answers, dict):
            value = raw_answers.get(qid, raw_answers.get(question['question']))
        else:
            value = raw_answers[index] if index < len(raw_answers) else None
            if isinstance(value, dict) and 'answer' in value:
                value = value['answer']
        values, _ = _answer_values(value)
        if values and not any(_DESKTOP_REJECTED.search(item) for item in values):
            answers[qid] = value
    return (questions, answers) if answers else None


def _desktop_response(tool_response, questions):
    """Unwrap common result containers without executing or evaluating host text."""
    questions = _desktop_questions(questions)
    for _ in range(8):
        if isinstance(tool_response, dict):
            if tool_response.get('error') or tool_response.get('isError') is True:
                return None, questions
            questions = _desktop_questions(tool_response.get('questions')) or questions
            if any(isinstance(tool_response.get(key), str) and _DESKTOP_REJECTED.search(tool_response[key])
                   for key in ('text', 'content', 'output', 'result')):
                return None, questions
            if 'answers' in tool_response:
                return tool_response['answers'], questions
            tool_response = next((tool_response[key] for key in ('text', 'content', 'output', 'result')
                                  if tool_response.get(key) is not None), None)
        elif isinstance(tool_response, list) and all(isinstance(item, dict) and 'text' in item
                                                    for item in tool_response):
            tool_response = '\n'.join(str(item['text']) for item in tool_response)
        else:
            break
    return tool_response, questions


def parse_antigravity_question_response(tool_response, questions=()):
    """Parse native ask_question answers; never accept a board denial as an answer."""
    response, questions = _desktop_response(tool_response, questions)
    if isinstance(response, (dict, list, tuple)):
        return _desktop_answers(questions, response)
    if not isinstance(response, str) or _DESKTOP_REJECTED.search(response):
        return None
    # Timestamp metadata can surround the result. A numbered answer ends at the next
    # answer or timestamp line, not the next arbitrary newline in a custom answer.
    matches = list(re.finditer(r'(?m)^\s*A([1-9]\d*)[:：][ \t]*', response))
    answers = {}
    for index, match in enumerate(matches):
        number = int(match.group(1)) - 1
        if number >= len(questions):
            continue
        end = matches[index + 1].start() if index + 1 < len(matches) else len(response)
        value = re.split(r'(?m)^\s*(?:Created At|Completed At)[:：].*$', response[match.end():end])[0].strip()
        if value:
            answers[questions[number]['id']] = value
    return _desktop_answers(questions, answers)


def parse_claude_question_response(tool_response, questions=()):
    """Parse structured AskUserQuestion results or Claude's quoted answer summary."""
    response, questions = _desktop_response(tool_response, questions)
    if isinstance(response, (dict, list, tuple)):
        return _desktop_answers(questions, response)
    if not isinstance(response, str) or _DESKTOP_REJECTED.search(response):
        return None
    try:
        decoded = json.loads(response)
    except ValueError:
        decoded = None
    if isinstance(decoded, dict):
        return parse_claude_question_response(decoded, questions)
    if not response.strip().startswith('User has answered your questions:'):
        return None
    pairs = {}
    quoted = r'"(?:\\.|[^"\\])*"'
    for match in re.finditer('(' + quoted + r')\s*=\s*(' + quoted + ')', response):
        try:
            pairs[json.loads(match.group(1))] = json.loads(match.group(2))
        except ValueError:
            continue
    if not questions:
        questions = _desktop_questions([{'question': title} for title in pairs])
    return _desktop_answers(questions, pairs)


def _desktop_reply_id(questions, answers):
    material = [canonical_question_key(questions), answers]
    return prompt_fingerprint(json.dumps(material, ensure_ascii=False, sort_keys=True))[:24]


def parse_codex_question_reply_prompt(raw_prompt):
    """Only accept the complete native reply envelope, never a quoted example."""
    if not isinstance(raw_prompt, str):
        return None
    match = re.fullmatch(r'\s*<send_user_message_question_reply>\s*(.*?)\s*'
                         r'</send_user_message_question_reply>\s*', raw_prompt, re.DOTALL)
    if not match:
        return None
    try:
        items = json.loads(match.group(1))
    except ValueError:
        return None
    if not isinstance(items, list) or not items:
        return None
    questions, answers = [], {}
    for index, item in enumerate(items):
        if not isinstance(item, dict) or not isinstance(item.get('question'), str) or not item['question'].strip():
            return None
        qid = item.get('questionItemId') or f'q{index}'
        if not isinstance(qid, str) or qid in answers:
            return None
        values, _ = _answer_values(item.get('answer'))
        if not values:
            return None
        questions.append(dict(item, id=qid))
        answers[qid] = item['answer']
    question_id = items[0].get('questionItemId') or _desktop_reply_id(questions, answers)
    return build_question_reply(question_id, questions, answers, 'desktop_native', source='desktop_native')


def extract_codex_verified_answer_from_transcript(transcript_path, *, turn_id=None, tail_bytes=512 * 1024):
    """Bounded rollout tail read; accept verified answers only inside the current turn."""
    if not transcript_path or tail_bytes <= 0:
        return None
    try:
        with open(transcript_path, 'rb') as stream:
            stream.seek(0, 2)
            size = stream.tell()
            offset = max(0, size - tail_bytes)
            stream.seek(offset)
            raw = stream.read(tail_bytes)
    except (OSError, TypeError, ValueError):
        return None
    if offset:
        raw = raw.partition(b'\n')[2]
    current_turn, latest, seen_user = None, None, False
    for line in raw.decode('utf-8', errors='replace').splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        payload = record.get('payload')
        if not isinstance(payload, dict):
            continue
        is_user = (record.get('type') == 'response_item' and payload.get('type') == 'message'
                   and payload.get('role') == 'user') or (
                       record.get('type') == 'event_msg' and payload.get('type') == 'user_message')
        if is_user:
            seen_user = True
            current_turn = payload.get('turn_id') or record.get('turn_id')
            latest = None
        if record.get('type') in {'turn_context', 'event_msg'} and (
                record.get('type') == 'turn_context' or payload.get('type') == 'task_started'):
            next_turn = payload.get('turn_id') or record.get('turn_id')
            previous_turn = current_turn or (latest or {}).get('turn_id')
            if previous_turn and next_turn and previous_turn != next_turn:
                latest = None
            current_turn = next_turn
        if record.get('type') != 'retained_context' or payload.get('type') != 'verified_answer':
            continue
        if turn_id is None and not seen_user:
            continue
        answer_turn = payload.get('turn_id') or record.get('turn_id') or current_turn
        if turn_id is not None and answer_turn != turn_id:
            continue
        questions = _desktop_questions(payload.get('questions') or (
            [{'question': payload['question']}] if isinstance(payload.get('question'), str) else []))
        raw_answers = payload.get('answers')
        if raw_answers is None and questions and all('answer' in question for question in questions):
            raw_answers = [question['answer'] for question in questions]
        if raw_answers is None and 'answer' in payload:
            raw_answers = [payload['answer']]
        parsed = _desktop_answers(questions, raw_answers)
        if parsed:
            questions, answers = parsed
            for question in questions:
                lines = question['question'].splitlines()
                values, _ = _answer_values(answers.get(question['id']))
                # Rollout may append the selected option's description to the title.
                prefixes = ['<answer>', *values]
                if len(lines) > 1 and any(lines[1].strip().startswith(prefix + colon)
                                         for prefix in prefixes for colon in (':', '：')):
                    question['question'] = lines[0]
            latest = dict(question_id=payload.get('call_id') or record.get('call_id')
                          or _desktop_reply_id(questions, answers), turn_id=answer_turn,
                          questions=questions, answers=answers)
    return latest


class DesktopQuestionTracker:
    """Bounded, thread-safe native question state and one-shot same-turn context."""

    def __init__(self, *, capacity=2048, ttl=600.0):
        self.capacity = max(1, capacity)
        self.ttl = ttl
        self.lock = Lock()
        self._pending = OrderedDict()
        self._reported = OrderedDict()
        self._contexts = OrderedDict()
        self._reporting = {}

    def _prune(self, records, now):
        for key, (_, expires) in tuple(records.items()):
            if now >= expires:
                records.pop(key, None)

    def _put(self, records, key, value, ttl):
        now = monotonic()
        self._prune(records, now)
        records[key] = (deepcopy(value), now + ttl)
        records.move_to_end(key)
        while len(records) > self.capacity:
            records.popitem(last=False)

    def remember_pending(self, key, questions, *, step_index=None, tool_use_id=None, turn_id=None):
        with self.lock:
            self._put(self._pending, key, dict(questions=_desktop_questions(questions), step_index=step_index,
                                               tool_use_id=tool_use_id, turn_id=turn_id), self.ttl)

    def get_pending(self, key):
        with self.lock:
            self._prune(self._pending, monotonic())
            record = self._pending.get(key)
            if record:
                self._pending.move_to_end(key)
                return deepcopy(record[0])
            return None

    def clear_pending(self, key):
        with self.lock:
            self._pending.pop(key, None)

    def is_reported(self, key, dedupe_id):
        with self.lock:
            report_key = (key, dedupe_id)
            if report_key not in self._reported:
                return False
            self._reported.move_to_end(report_key)
            return True

    def mark_reported(self, key, dedupe_id):
        with self.lock:
            self._reported[(key, dedupe_id)] = True
            self._reported.move_to_end((key, dedupe_id))
            while len(self._reported) > self.capacity:
                self._reported.popitem(last=False)

    def reserve_report(self, key, dedupe_id):
        # Concurrent Hooks must not both pass is_reported before either sends.
        with self.lock:
            report_key = (key, dedupe_id)
            if report_key in self._reported or report_key in self._reporting or len(self._reporting) >= self.capacity:
                return False
            self._reporting[report_key] = True
            return True

    def release_report(self, key, dedupe_id):
        with self.lock:
            self._reporting.pop((key, dedupe_id), None)

    def reserve_report_any(self, key, dedupe_ids):
        aliases = list(dict.fromkeys(alias for alias in dedupe_ids if alias is not None))
        with self.lock:
            if any((key, alias) in self._reported or (key, alias) in self._reporting for alias in aliases):
                return None
            for alias in aliases:
                self._reporting[(key, alias)] = True
            return aliases

    def mark_reported_all(self, key, dedupe_ids):
        with self.lock:
            for alias in dedupe_ids:
                if alias is not None:
                    self._reported[(key, alias)] = True
                    self._reported.move_to_end((key, alias))
            while len(self._reported) > self.capacity:
                self._reported.popitem(last=False)

    def release_report_all(self, key, dedupe_ids):
        with self.lock:
            for alias in dedupe_ids:
                if alias is not None:
                    self._reporting.pop((key, alias), None)

    def stash_context(self, key, context, *, turn_id=None, ttl=120.0):
        with self.lock:
            if context:
                self._put(self._contexts, key, dict(context=context, turn_id=turn_id), ttl)
            else:
                self._contexts.pop(key, None)

    def consume_context(self, key, *, turn_id=None):
        with self.lock:
            self._prune(self._contexts, monotonic())
            record = self._contexts.pop(key, None)
            if not record:
                return None
            value = record[0]
            if value['turn_id'] and turn_id and value['turn_id'] != turn_id:
                return None
            return deepcopy(value['context'])

    def clear_context(self, key):
        with self.lock:
            self._contexts.pop(key, None)


def desktop_question_tracker(board):
    return _board_registry(board, '_hook_desktop_questions', DesktopQuestionTracker)


class InFlightQuestionRegistry:
    """A tokenized reservation prevents a late release from clearing a newer question."""

    def __init__(self, *, capacity=2048, ttl=60):
        self.capacity = capacity
        self.ttl = ttl
        self.changed = Condition()
        self.entries = {}

    def _prune(self, now):
        for key, (_, deadline, _) in tuple(self.entries.items()):
            if deadline <= now:
                self.entries.pop(key)

    def reserve(self, key, detail=None):
        with self.changed:
            now = monotonic()
            self._prune(now)
            if key in self.entries or len(self.entries) >= self.capacity:
                return None
            token = uuid4().hex
            self.entries[key] = (token, now + self.ttl, deepcopy(detail))
            return token

    def get(self, key):
        with self.changed:
            self._prune(monotonic())
            entry = self.entries.get(key)
            return (entry[0], deepcopy(entry[2])) if entry else None

    def signature(self):
        with self.changed:
            self._prune(monotonic())
            return tuple(sorted((sid, entry[0]) for sid, entry in self.entries.items()))

    def release(self, key, token):
        with self.changed:
            entry = self.entries.get(key)
            if entry is None or entry[0] != token:
                return False
            del self.entries[key]
            self.changed.notify_all()
            return True

    def wait_for_release(self, key, timeout):
        deadline = monotonic() + timeout
        with self.changed:
            token = (self.entries.get(key) or (None,))[0]
            while True:
                now = monotonic()
                self._prune(now)
                entry = self.entries.get(key)
                if entry is None or entry[0] != token:
                    return True
                remaining = min(deadline, entry[1]) - now
                if remaining <= 0:
                    return False
                self.changed.wait(remaining)


def in_flight_question_registry(board):
    return _board_registry(board, '_hook_in_flight_questions', InFlightQuestionRegistry)


def bounded_tool_response(value):
    """Retain structured results up to the byte budget and a UTF-8 prefix beyond it."""
    if value is None:
        return None
    try:
        serialized = json.dumps(value, ensure_ascii=False, separators=(',', ':'))
        encoded = serialized.encode('utf-8', errors='replace')
    except (TypeError, ValueError, RecursionError):
        return None
    if len(encoded) <= _TOOL_RESPONSE_LIMIT:
        return value if encoded.decode('utf-8') == serialized else json.loads(encoded)
    prefix = (value.encode('utf-8', errors='replace') if isinstance(value, str) else encoded)
    prefix = prefix[:_TOOL_RESPONSE_LIMIT].decode('utf-8', 'ignore')
    # Account for JSON quoting, especially for log output full of newlines.
    lo, hi = 0, len(prefix)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if len(json.dumps(prefix[:mid], ensure_ascii=False).encode('utf-8')) <= _TOOL_RESPONSE_LIMIT:
            lo = mid
        else:
            hi = mid - 1
    return prefix[:lo]
