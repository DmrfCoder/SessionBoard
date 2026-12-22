"""Recover the user's original Antigravity instructions at a compaction boundary."""
from collections import deque
from contextlib import closing
from functools import lru_cache
import json
from pathlib import Path
import re
import sqlite3

import antigravity_sessions
import cli_continuations

from tatai.core import turn_triggers
from tatai.core.prompts import presented_prompt


_ACKNOWLEDGEMENTS = frozenset({
    '继续', '继续任务', '继续执行', '继续当前任务', '继续吧', '请继续', '可以继续',
    '继续处理', '继续干', '接着做', '好的', '好', '好吧', '可以', '认可', '确认', '同意',
    '行', '行吧', '嗯', '收到', '知道了', '没问题', '就这样', '就这么做', '就这样吧',
    'ok', 'okay', 'yes', 'yep', 'yeah', 'sure', 'continue', 'goahead',
    '确认继续', '继续推进', '确认执行', '继续跑', '继续工作',
    '恢复执行', '恢复任务', '接着跑',
    '开始', '开始吧', '请开始', '可以开始', '开始做', '开始做吧', '开始执行', '开始推进',
    '执行', '执行吧', '请执行', '照此执行',
    '按方案做', '按方案推进', '按方案执行', '按方案来', '按此方案', '按此方案做',
    '按此方案执行', '按这个来', '按这个做', '按这个执行', '按上述方案', '按上述方案做',
    '按上述方案执行', '同意方案', '同意继续', '批准', '放行',
    'lgtm', 'approve', 'approved', 'confirm', 'confirmed', 'proceed', 'go',
    'soundsgood', 'letsgo', 'doit', 'shipit',
})
_EXECUTION_CONTINUATION_RE = re.compile(
    r'(?:请|麻烦)?(?:(?:现在|马上|赶紧|尽快|快|直接|继续|接着|开始)(?:直接|继续)?)?'
    r'(?:继续|做完|完成|做|干|落地|开工|开始|执行|推进|处理|修|改|跑|测)'
    r'(?:吧|呀|啊|呗|啦|一下)?'
)
_TEAM_CONTEXT = re.compile(r'^\s*<tower-team-context>\s*(.*?)\s*</tower-team-context>', re.DOTALL)
_TEAM_GOAL = re.compile(
    r'^本轮用户原始总目标（最高优先级）：\s*\n(.*?)'
    r'(?=\n\n(?:用户本轮为你明确指定的分工定位|其他协作成员在本轮的分工定位|你的默认角色职责|'
    r'外部持久任务验收清单|本轮为研发工作流只读阶段|权限边界|上下文提示|协同执行约束|当前编队成员名册|自你上次发言以来)|\Z)',
    re.MULTILINE | re.DOTALL,
)
_CONTINUE_GOAL_PREFIX = '本轮用户指令为继续执行，请延续此前的核心目标与验收要求：'
_CHOICE_GOAL_PREFIX = '本轮用户拍板选择：'
_CHOICE_GOAL_SEP = '。请按此决策延续并落地核心目标：'
CONTINUATION_CLOSEOUT_INSTRUCTION = (
    '此前的派单及部署前发言会折进「自主推进过程」，用户主视图只直接看到本轮最终回复。'
    '最终回复必须独立、完整地正面回应用户原始问题与诉求，不能假设用户已展开折叠内容。'
)
_CHOICE_CUE_RE = re.compile(
    r'(?:选项|方案|拍板|采用|采纳|认可|同意|(?<![\u4e00-\u9fffA-Za-z])选择?\s*[A-Za-z1-9一二三四]|'
    r'(?:就|我|都|直接)选\s*[A-Za-z1-9一二三四]|(?:option|plan)\s*[A-Za-z1-9])',
    re.IGNORECASE,
)
_CHOICE_OPTION_ID_RE = re.compile(
    r'(?:(?<![A-Za-z])[A-Za-z](?![A-Za-z])|[1-9]\d?(?!\d)|[一二三四五六七八九十]|'
    r'(?:该|此|原|上述|这个?)\s*(?:选项|方案))',
    re.IGNORECASE,
)
_CHOICE_NON_DECISION_RE = re.compile(
    r'[?？]|(?:吗|么|还是|为什么|为啥|怎么|如何|是否|能否|可否|对不对|行不行|好不好|是不是)\s*$|'
    r'(?:不选|别选|不要|别用|不用|放弃|取消|反对|否决|拒绝|暂不)'
)
_CHOICE_SEP_RE = re.compile(r'[\s,，。.;；!！、/\\()（）\[\]【】「」:：-]+')
_CHOICE_TOKEN_RE = re.compile(
    r'(?:'
    r'(?:第\s*)?(?:[1-9]\d?(?!\d)|[一二三四五六七八九十]+)\s*[.、)）:：]'
    r'|(?:第\s*)?(?:选项|方案|备选|计划|路线|option|plan)'
    r'(?:\s*(?:(?<![A-Za-z])[A-Za-z](?![A-Za-z])|[1-9]\d?(?!\d)|[一二三四五六七八九十]+))?'
    r'|(?:(?<![A-Za-z])[A-Za-z](?![A-Za-z])|[1-9]\d?(?!\d)|[一二三四五六七八九十]+)\s*(?:号|个)?\s*(?:选项|方案)'
    r'|(?:该|此|原|上述|这个|这种|那个|该项)\s*(?:选项|方案)'
    r'|第\s*(?:[1-9]\d?(?!\d)|[一二三四五六七八九十]+)\s*(?:个|项|条|种|步)?'
    r'|没有问题|没问题|就这样吧|就这么做|就这样|直接上|按照|按此|照此|就按|就选|就用|我选|都选'
    r'|采用|采纳|拍板|同意|认可|确认|批准|放行|选择|支持|继续|推进|执行|开始|处理|落地|实施|进行|使用'
    r'|可以|好吧|好的|行吧|直接|okay|lgtm|approved|approve|confirmed|confirm|proceed|yeah|yep|sure|yes|ok|go'
    r'|[选按照用上走来做行好吧了就]'
    r'|(?<![A-Za-z])[A-Za-z](?![A-Za-z])'
    r'|[1-9]\d?(?!\d)'
    r'|[一二三四五六七八九十]'
    r')',
    re.IGNORECASE,
)


def is_execution_continuation(text):
    """Identify a short request to act that supplies no new task details."""
    if not isinstance(text, str) or '?' in text or '？' in text:
        return False
    normalized = re.sub(r'[\s。！!，,~～]+', '', text)
    return bool(_EXECUTION_CONTINUATION_RE.fullmatch(normalized))


def is_substantive_goal(text):
    if not isinstance(text, str):
        return False
    normalized = re.sub(r'[\W_]+', '', text).casefold()
    return bool(normalized and normalized not in _ACKNOWLEDGEMENTS and not is_execution_continuation(text))


def is_short_choice_approval(text):
    """Return True for brief option-selection/approval replies without task specs."""
    if not isinstance(text, str):
        return False
    raw = text.strip()
    if not raw or len(raw) > 48 or not is_substantive_goal(raw):
        return False
    if _CHOICE_NON_DECISION_RE.search(raw):
        return False
    if not _CHOICE_CUE_RE.search(raw) or not _CHOICE_OPTION_ID_RE.search(raw):
        return False
    pos = 0
    length = len(raw)
    while pos < length:
        sep = _CHOICE_SEP_RE.match(raw, pos)
        if sep:
            pos = sep.end()
            continue
        tok = _CHOICE_TOKEN_RE.match(raw, pos)
        if not tok:
            return False
        pos = tok.end()
    return True


_SNAPSHOT = re.compile(r'<tower-goal-snapshot>(.*?)</tower-goal-snapshot>', re.DOTALL)
_SNAPSHOT_OPEN = '<tower-goal-snapshot>'
_GOAL_OMISSION = '\n…（中间省略）…\n'
_RULE = '如有冲突，一律以更新的用户原始指令为准。已完成或被推翻的事项无需重复执行。'


def strip_goal_snapshots(text):
    return _SNAPSHOT.sub('', text).split(_SNAPSHOT_OPEN, 1)[0].strip()


def _records(path, before_step=None, after_step=None):
    chosen = antigravity_sessions.preferred_transcript(path)
    if chosen is None:
        return
    try:
        with chosen.open('rb') as stream:
            for raw in stream:
                try:
                    record = json.loads(raw)
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if not isinstance(record, dict):
                    continue
                step = record.get('step_index')
                if type(step) is int and before_step is not None and step >= before_step:
                    break
                if after_step is not None and (type(step) is not int or step <= after_step):
                    continue
                yield record
    except OSError:
        return


def _is_automatic_goal(text):
    return turn_triggers.is_legacy_system_trigger_text(text) or bool(
        isinstance(text, str) and (
            '<tower-post-deploy-report' in text or text.strip() == 'Tower 发布终态回执'
        )
    )


def _user_goal(record):
    if record.get('type') not in {'USER_INPUT', 'SYSTEM_MESSAGE'}:
        return ''
    content = record.get('content')
    if (antigravity_sessions._is_auto_nudge_content(content) or record.get('workflow_trigger') is True
            or antigravity_sessions.extract_workflow_trigger(content)[0] is not None):
        return ''
    text, _ = antigravity_sessions.extract_board_followup(content)
    if text is None and record.get('type') == 'USER_INPUT' and record.get('source') == 'USER_EXPLICIT':
        text = antigravity_sessions.clean_user_input(content)
    if not text or _is_automatic_goal(text):
        return ''
    text, _, _, _ = presented_prompt(cli_continuations.strip_handoff(text))
    if _is_automatic_goal(text):
        return ''
    team = _TEAM_CONTEXT.match(text)
    if team:
        goal = _TEAM_GOAL.search(team[1])
        text = strip_continue_goal_prefix(goal[1]) if goal else ''
    return text.strip() if is_substantive_goal(text) else ''


def _collect_goals(records, limit, *, pin_first):
    first = None
    recent = deque(maxlen=limit)
    newest_at = None
    for record in records:
        text = _user_goal(record)
        if not text:
            continue
        newest_at = antigravity_sessions._parse_timestamp(record.get('created_at'))
        if pin_first and first is None:
            first = text
            continue
        if text == first:
            continue
        if text in recent:
            recent.remove(text)
        recent.append(text)
    goals = ([first] if first else []) + list(recent)
    return [text if len(text) <= 500 else text[:300] + _GOAL_OMISSION + text[-200:]
            for text in goals], newest_at


def extract_goals_from_antigravity_transcript(transcript_path, max_goals=5, *, before_step=None, after_step=None):
    limit = max(0, min(5, max_goals))
    if not limit:
        return []
    pin_first = after_step is None
    goals, _ = _collect_goals(_records(transcript_path, before_step, after_step),
                              limit - int(pin_first), pin_first=pin_first)
    return goals


def extract_latest_snapshot(transcript_path, *, before_step=None, after_step=None):
    latest = None
    for record in _records(transcript_path, before_step, after_step):
        if record.get('type') != 'PLANNER_RESPONSE' or record.get('source') != 'MODEL':
            continue
        text = record.get('content')
        step = record.get('step_index')
        if not isinstance(text, str) or type(step) is not int:
            continue
        for match in _SNAPSHOT.finditer(text):
            snapshot = match[1].strip()
            if snapshot and len(snapshot) <= 800 and _SNAPSHOT_OPEN not in snapshot and not text[match.end():].strip():
                latest = {'text': snapshot, 'step_index': step, 'created_at': record.get('created_at')}
    return latest


def _latest_substantive_user_goal(ledger, *, allow_choice_fallback=False):
    fallback = ''
    for entry in reversed(ledger or ()):
        if entry.get('entry_kind') != 'user' or entry.get('kind') == 'system_trigger':
            continue
        raw = entry.get('text') or ''
        meta = entry.get('meta') or {}
        if (_is_automatic_goal(raw) or meta.get('trigger')
                or meta.get('internal_worktree_task') == 'post_deploy_continue'
                or meta.get('gate_rework') or meta.get('async_review_fix')
                or meta.get('source') == 'larkai_workflow'):
            continue
        text = presented_prompt(raw)[0].strip()
        if _is_automatic_goal(text) or text == '（查看图片）' or not is_substantive_goal(text):
            continue
        if is_short_choice_approval(text):
            if allow_choice_fallback and not fallback:
                fallback = text
            continue
        return text
    return fallback


def continue_team_goal(goal, ledger):
    """Recover the latest meaningful user instruction for a short team follow-up."""
    if not goal:
        return goal
    clean = presented_prompt(goal)[0]
    if _is_automatic_goal(goal) or _is_automatic_goal(clean):
        return _latest_substantive_user_goal(ledger)
    goal = clean.strip() if isinstance(clean, str) else clean
    if is_short_choice_approval(goal):
        prior = _latest_substantive_user_goal(ledger, allow_choice_fallback=False)
        return f'{_CHOICE_GOAL_PREFIX}{goal.strip()}{_CHOICE_GOAL_SEP}{prior}' if prior else goal
    if is_substantive_goal(goal):
        return goal
    prior = _latest_substantive_user_goal(ledger, allow_choice_fallback=True)
    return _CONTINUE_GOAL_PREFIX + prior if prior else goal


def strip_continue_goal_prefix(text):
    """Strip outer whitespace and any leading continuation/choice prefix from a goal string."""
    if not isinstance(text, str):
        return ''
    cleaned = text.strip()
    if cleaned.startswith(_CONTINUE_GOAL_PREFIX):
        return cleaned.removeprefix(_CONTINUE_GOAL_PREFIX).strip()
    if cleaned.startswith(_CHOICE_GOAL_PREFIX):
        body = cleaned.removeprefix(_CHOICE_GOAL_PREFIX)
        if _CHOICE_GOAL_SEP in body:
            return body.split(_CHOICE_GOAL_SEP, 1)[1].strip()
        return body.strip()
    return cleaned


def _recovered_substantive_goal(user_goal, raw_turn=''):
    recovered = strip_continue_goal_prefix(user_goal)
    if (
        recovered
        and is_substantive_goal(recovered)
        and not is_short_choice_approval(recovered)
        and recovered != raw_turn
    ):
        return recovered
    return ''


def resolve_effective_turn_goal(turn_user_text, user_goal=''):
    """Resolve the effective turn goal, recovering ``user_goal`` for short confirmations or choices."""
    raw_turn = turn_user_text.strip() if isinstance(turn_user_text, str) else ''
    if _is_automatic_goal(raw_turn):
        recovered = strip_continue_goal_prefix(user_goal)
        return '' if _is_automatic_goal(recovered) else recovered
    if is_short_choice_approval(raw_turn):
        recovered = _recovered_substantive_goal(user_goal, raw_turn)
        return f'{raw_turn}（延续目标：{recovered}）' if recovered else raw_turn
    if is_substantive_goal(raw_turn):
        return raw_turn
    recovered = strip_continue_goal_prefix(user_goal)
    if recovered and is_substantive_goal(recovered):
        return recovered
    return raw_turn or recovered


def format_gate_turn_request(turn_user_text, user_goal='', *, executed_delivery=False):
    """Format ``current_turn_user_request`` for final-gate evaluation.

    Preserves substantive turn requests verbatim; enriches short choice/approval
    replies and short confirmations with recovered core goals (and delivery cues
    when execution/verification receipts exist) without leaking internal prefixes.
    """
    raw_turn = turn_user_text.strip() if isinstance(turn_user_text, str) else ''
    if _is_automatic_goal(raw_turn):
        return resolve_effective_turn_goal(raw_turn, user_goal)
    if is_short_choice_approval(raw_turn):
        recovered = _recovered_substantive_goal(user_goal, raw_turn)
        if executed_delivery:
            if recovered:
                return f'用户本轮拍板「{raw_turn}」并已触发实际编码/验证交付；对应核心目标：{recovered}'
            return f'用户本轮拍板「{raw_turn}」并已触发实际编码/验证交付（请对照原始执行回执核验并将已达标验收项更新为 passed）'
        return f'用户本轮拍板「{raw_turn}」；对应核心目标：{recovered}' if recovered else raw_turn
    if is_substantive_goal(raw_turn):
        return raw_turn
    effective = resolve_effective_turn_goal(raw_turn, user_goal)
    if effective and effective != raw_turn:
        if raw_turn:
            return f'用户本轮回复「{raw_turn}」确认继续/执行以下目标：{effective}'
        return effective
    return raw_turn or effective


def _connect(data_dir):
    path = Path(data_dir) / 'goal-anchors.sqlite3'
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=0.2)
    try:
        db.execute('CREATE TABLE IF NOT EXISTS goal_anchors '
                   '(session_id TEXT PRIMARY KEY, last_reinjected_step INTEGER NOT NULL)')
        # Keep compatible with databases created by older Tower versions.
        db.execute("""CREATE TABLE IF NOT EXISTS goal_snapshots (
            session_id TEXT PRIMARY KEY, last_prompted_cycle INTEGER,
            snapshot_text TEXT, snapshot_step INTEGER, snapshot_at TEXT,
            snapshot_compaction_count INTEGER)""")
    except sqlite3.Error:
        db.close()
        raise
    return db


def prepare_compaction(transcript_path, *, data_dir=None, session_id=None):
    info = antigravity_sessions.context_and_compaction_info(transcript_path)
    step = info['last_compaction_step']
    if step is None:
        return None
    compactions = info['compactions']
    previous = compactions[-2]['step_index'] if len(compactions) > 1 else None
    path = antigravity_sessions.preferred_transcript(transcript_path)
    cycle = info['compaction_count']
    recovery = _prepare_recovery(path, step, previous, cycle)
    if data_dir is None or not session_id or recovery['snapshot']:
        return recovery
    db_path = Path(data_dir) / 'goal-anchors.sqlite3'
    if not db_path.is_file():
        return recovery
    try:
        with closing(_connect(data_dir)) as db:
            stored = db.execute(
                'SELECT snapshot_text,snapshot_step,snapshot_at FROM goal_snapshots WHERE session_id=? '
                'AND snapshot_compaction_count=? AND snapshot_step>? AND snapshot_step<?',
                (session_id, cycle - 1, previous if previous is not None else -1, step),
            ).fetchone()
    except (OSError, sqlite3.Error):
        return recovery
    if not stored:
        return recovery
    snapshot = dict(zip(('text', 'step_index', 'created_at'), stored))
    goals, latest_at = _collect_goals(_records(path, step, snapshot['step_index']), 2, pin_first=False)
    return dict(recovery, snapshot=snapshot, goals=goals, latest_goal_at=latest_at)


@lru_cache(maxsize=128)
def _prepare_recovery(transcript_path, step, previous, cycle):
    snapshot = extract_latest_snapshot(transcript_path, before_step=step, after_step=previous)
    goals, latest_at = _collect_goals(
        _records(transcript_path, step, snapshot['step_index'] if snapshot else None),
        2 if snapshot else 4, pin_first=not snapshot,
    )
    return {'step': step, 'cycle': cycle, 'snapshot': snapshot,
            'goals': goals, 'latest_goal_at': latest_at}


def observe_goal_snapshot(data_dir, session_id, transcript_path):
    """Persist a completed snapshot from the current host compaction cycle."""
    if not (Path(data_dir) / 'goal-anchors.sqlite3').is_file():
        return
    info = antigravity_sessions.context_and_compaction_info(transcript_path)
    cycle = info['compaction_count']
    try:
        with closing(_connect(data_dir)) as db, db:
            row = db.execute('SELECT last_prompted_cycle,snapshot_compaction_count FROM goal_snapshots '
                             'WHERE session_id=?', (session_id,)).fetchone()
            if not row or row[0] != cycle or row[1] == cycle:
                return
            snapshot = extract_latest_snapshot(transcript_path, after_step=info['last_compaction_step'])
            if snapshot:
                _save_snapshot(db, session_id, snapshot, info['compaction_count'])
    except (OSError, sqlite3.Error):
        pass


def _save_snapshot(db, session_id, snapshot, cycle):
    db.execute(
        'INSERT INTO goal_snapshots(session_id,snapshot_text,snapshot_step,snapshot_at,snapshot_compaction_count) '
        'VALUES (?,?,?,?,?) ON CONFLICT(session_id) DO UPDATE SET snapshot_text=excluded.snapshot_text, '
        'snapshot_step=excluded.snapshot_step,snapshot_at=excluded.snapshot_at, '
        'snapshot_compaction_count=excluded.snapshot_compaction_count '
        'WHERE goal_snapshots.snapshot_step IS NULL OR excluded.snapshot_step >= goal_snapshots.snapshot_step',
        (session_id, snapshot['text'], snapshot['step_index'], snapshot['created_at'], cycle),
    )


def consume_high_watermark_prompt(data_dir, session_id, transcript_path, threshold=0.82):
    info = antigravity_sessions.context_and_compaction_info(transcript_path)
    tokens, limit = info['context_tokens'], info['context_limit']
    if tokens <= 0 or limit <= 0 or tokens < threshold * limit:
        return None
    try:
        with closing(_connect(data_dir)) as db, db:
            claimed = db.execute(
                'INSERT INTO goal_snapshots(session_id,last_prompted_cycle) VALUES (?,?) '
                'ON CONFLICT(session_id) DO UPDATE SET last_prompted_cycle=excluded.last_prompted_cycle '
                'WHERE goal_snapshots.last_prompted_cycle IS NULL OR '
                'excluded.last_prompted_cycle > goal_snapshots.last_prompted_cycle',
                (session_id, info['compaction_count']),
            ).rowcount
    except (OSError, sqlite3.Error):
        return None
    if claimed:
        return {
            'system_message': '上下文水位已达到提醒阈值。请正常推进当前任务，并在本次模型回复末尾单独追加 '
                              '<tower-goal-snapshot>...</tower-goal-snapshot>，正文最多 800 字。'
                              '请列出未完成核心目标、用户点名的硬性验收或回测项、已完成或已被用户推翻的旧要求。'
                              '保留具体对象及通过条件，不把计划当成已完成。无需调用工具或等待用户。',
            'user_markdown': '已请求模型记录高水位目标快照。',
        }
    return None


def format_open_acceptance_block(data_dir, session_id):
    import cli_continuations
    from tatai.core import teams

    owner_sid = cli_continuations.root_for_child(session_id, 'antigravity') or session_id
    root_sid = teams.root_for_worker_session(owner_sid, data_dir)
    if root_sid is None and owner_sid != session_id:
        root_sid = teams.root_for_worker_session(session_id, data_dir)
    return teams.format_acceptance_block(root_sid or owner_sid, required_only=True, data_dir=data_dir)


def consume_compaction_reinjection(
    data_dir, session_id, transcript_path, *, recovery=None, archive_step=None, checklist_session_id=None,
):
    if recovery is None:
        recovery = prepare_compaction(transcript_path, data_dir=data_dir, session_id=session_id)
    if not recovery:
        return None
    step = recovery['step']
    snapshot, goals = recovery['snapshot'], recovery['goals']
    use_archive = not snapshot and archive_step == step
    checklist = format_open_acceptance_block(data_dir, checklist_session_id or session_id)
    if not snapshot and not goals and not use_archive and not checklist:
        return None
    try:
        with closing(_connect(data_dir)) as db, db:
            claimed = db.execute(
                'INSERT INTO goal_anchors VALUES (?,?) ON CONFLICT(session_id) DO UPDATE '
                'SET last_reinjected_step=excluded.last_reinjected_step '
                'WHERE excluded.last_reinjected_step > goal_anchors.last_reinjected_step',
                (session_id, step),
            ).rowcount
            if claimed and snapshot:
                _save_snapshot(db, session_id, snapshot, recovery['cycle'] - 1)
    except (OSError, sqlite3.Error):
        return None
    if not claimed:
        return None
    if use_archive or (not snapshot and not goals):
        return {
            'system_message': checklist,
            'user_markdown': '已恢复会话验收清单。' if checklist else '',
        }
    if snapshot:
        when = snapshot['created_at'] or f"步骤 {snapshot['step_index']}"
        message = f"检测到上下文自动压缩。以下是压缩前现场快照（{when}），以此作为当前执行清单。{_RULE}\n\n"
        message += snapshot['text']
        if goals:
            message += '\n\n快照之后的用户增量追问（从早到晚）：\n\n' + '\n\n'.join(goals)
        label = '已恢复压缩前的目标快照。'
    else:
        message = '检测到上下文自动压缩。以下为压缩前保留的用户原始目标与必检约束，按时间从早到晚排列。'
        message += '宿主摘要可能遗漏看板追问，请逐条核对。' + _RULE + '\n\n' + '\n\n'.join(goals)
        label = '已恢复上下文压缩前的用户目标供模型核对。'
    return {'system_message': '\n\n'.join(filter(None, (checklist, message))), 'user_markdown': label}
