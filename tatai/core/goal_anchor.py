"""Classify user continuations and clean historical Antigravity snapshot tags."""
import re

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
_GOAL_ATTACHMENT_OPEN = r'<(tower-async-watch-(?:status|paused)|tower-schedule-run)(?=[\s>]|\Z)'
_GOAL_ATTACHMENT_BLOCK = re.compile(_GOAL_ATTACHMENT_OPEN + r'[^>]*>.*?</\1>', re.DOTALL)
_GOAL_ATTACHMENT_TAIL = re.compile(_GOAL_ATTACHMENT_OPEN)


def clean_goal_text(text):
    """Keep the user's goal text without transport and scheduling attachments."""
    if not isinstance(text, str):
        return ''
    text = _GOAL_ATTACHMENT_BLOCK.sub('', presented_prompt(text)[0])
    return _GOAL_ATTACHMENT_TAIL.split(text, maxsplit=1)[0].strip()


def strip_goal_snapshots(text):
    return _SNAPSHOT.sub('', text).split(_SNAPSHOT_OPEN, 1)[0].strip()


def _is_automatic_goal(text):
    return turn_triggers.is_legacy_system_trigger_text(text) or bool(
        isinstance(text, str) and (
            '<tower-post-deploy-report' in text or text.strip() == 'Tower 发布终态回执'
        )
    )


def _latest_substantive_user_goal(ledger, *, allow_choice_fallback=False):
    from tatai.core import teams

    choice_fallback = ''
    query_fallback = ''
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
        text = clean_goal_text(raw)
        if _is_automatic_goal(text) or text == '（查看图片）' or not is_substantive_goal(text):
            continue
        if is_short_choice_approval(text):
            if allow_choice_fallback and not choice_fallback:
                choice_fallback = text
            continue
        if teams.is_acceptance_query(text):
            if not query_fallback:
                query_fallback = text
            continue
        return text
    return choice_fallback or query_fallback


def continue_team_goal(goal, ledger):
    """Recover the latest meaningful user instruction for a short team follow-up."""
    if not goal:
        return goal
    clean = clean_goal_text(goal)
    if not clean or _is_automatic_goal(goal) or _is_automatic_goal(clean):
        return _latest_substantive_user_goal(ledger)
    goal = clean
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
    raw_turn = clean_goal_text(turn_user_text)
    automatic_turn = _is_automatic_goal(turn_user_text) or _is_automatic_goal(raw_turn)
    automatic_goal = _is_automatic_goal(user_goal)
    user_goal = clean_goal_text(user_goal)
    if automatic_goal or _is_automatic_goal(user_goal):
        user_goal = ''
    if automatic_turn:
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
    raw_turn = clean_goal_text(turn_user_text)
    if _is_automatic_goal(turn_user_text):
        return resolve_effective_turn_goal(turn_user_text, user_goal)
    user_goal = clean_goal_text(user_goal) if not _is_automatic_goal(user_goal) else ''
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
