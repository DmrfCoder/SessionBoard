"""Conservative eligibility checks before a session can produce a Todo."""

from collections.abc import Mapping
from dataclasses import dataclass
import os
import re

from .schema import MAX_NEXT_ACTION_LEN, MAX_SUMMARY_LEN, MAX_TITLE_LEN, _clean_text

_PATH_FIELDS = ('cwd', 'project_root', 'repo_root', 'worktree_path', 'project_name')
_TOPIC_FIELDS = ('topic_id', 'topic_key', 'topic_title', 'group_name')
_L4 = re.compile(r'(?<![a-z0-9])l4(?![a-z0-9])', re.I | re.ASCII)
_L3 = re.compile(r'(?<![a-z0-9])l3(?![a-z0-9])', re.I | re.ASCII)
_SELF_PROJECT = re.compile(r'(?<![a-z0-9])(?:personal[-_]?ai|agent[-_]loop)(?![a-z0-9])', re.I | re.ASCII)
_SELF_TOPIC = re.compile(r'(?<![a-z0-9])agent-loop-[a-z0-9._-]+', re.I | re.ASCII)
_FEISHU_SOURCES = ('feishu_group', 'feishu_dm', 'manual')

_NEGATIVE = tuple(re.compile(pattern, re.I) for pattern in (
    r'纯问答|概念解释|代码阅读结论|仅(?:做|是)?(?:解释|分析)|\b(?:conceptual explanation|read-only analysis)\b',
    r'纯方案|(?:仅|只)(?:做|是)?(?:方案讨论|架构讨论)|方案(?:对比|权衡|探讨)|架构(?:取舍|权衡|探讨)|\b(?:design discussion|architecture trade-?offs)\b',
    r'建议(?:你|您|主人)?(?:去|先|可以|考虑)?|后续可以考虑|可以(?:考虑|试试)|可选(?:优化|改进)|不妨|\b(?:optional improvement|you could|you may want to|consider trying|recommend that)\b',
    r'缺(?:少|失)?(?:验收|测试|部署|执行)?回执|AI\s*自审|建议复核|人工(?:复核|核对|二次确认)|请(?:你|您)?复核|二次确认|未能验证|尚未验证|'
    r'\b(?:missing (?:verification |test )?(?:receipt|evidence)|manual review recommended|could not verify|unable to verify)\b',
    r'(?:回复|答复)用户|向用户(?:说明|汇报|反馈|回复)|\b(?:reply|respond|report back|explain) to the user\b',
))
_PURE_QUESTION = re.compile(
    r'^\s*(?:请问\s*)?(?:什么是|为什么|怎么|如何|解释一下|帮我(?:解释|看看).{0,60}(?:是什么|为什么|怎么实现)|'
    r'(?:what|why) (?:is|are|does|do)\b|how does\b|explain\b)|'
    r'^(?:请)?\s*(?:对比|讨论|分析).{0,60}(?:方案|取舍|架构|权衡)',
    re.I,
)
_NO_PENDING_ACTION = re.compile(
    r'无需(?:用户|主人|你|您)?(?:操作|处理|确认|执行)|没有(?:遗留|后续|待办)|'
    r'(?:用户|主人|你|您)(?:已|已经)(?:处理|完成|审批|合并|授权|确认)|'
    r'已(?:由|经)(?:用户|主人|你|您)|'
    r'\b(?:no (?:further |user )?action (?:is )?required|already (?:approved|merged|completed))\b',
    re.I,
)
_OWNER = re.compile(
    r'^(?:请(?:你|您|主人)?\s*|(?:接下来)?(?:需要|需|仍需|待)(?:由)?(?:你|您|主人|用户)\s*|'
    r'(?:你|您|主人|用户)(?:需要|需|请)\s*|(?:交|留)给(?:你|您|主人)\s*[：:]?\s*|'
    r'please\s+|you (?:need to|must)\s+|owner(?: action)?\s*:\s*)',
    re.I,
)
_RESOURCE = r'(?:MR|PR|合并请求|拉取请求|工单|审批单|申请单|实验|控制台|平台|看板|主仓|主分支|发布单|上线单|页面|飞书|merge request|pull request|ticket|console|dashboard|main branch)'
_ACTION = re.compile(
    rf'(?:^(?:在|到|去)\s*.{{0,65}}?{_RESOURCE}.{{0,60}}?(?:合并|审批|发布|授权|点击确认|点确认|提交|关闭|验收|签收)|'
    rf'^(?:在|到|去)\s*[^，。！？；]{{1,40}}?\s*(?:合并|审批|批准|发布|授权|关闭|提交|处理|完成|点击确认|点确认|验收)\s*.{{0,75}}?'
    rf'(?:{_RESOURCE}|部署(?:结果)?|合回)|'
    rf'^(?:把|将).{{0,65}}?{_RESOURCE}.{{0,50}}?(?:合并|审批|发布|关闭|提交)|'
    rf'^(?:合并|审批|批准|发布|授权|关闭|提交|处理|完成|点击确认|点确认|验收)\s*.{{0,75}}?'
    rf'(?:{_RESOURCE}|部署(?:结果)?|合回)|'
    rf'^(?:merge|approve|publish|authorize|close|submit|confirm|accept)\s+.{{0,75}}?'
    rf'(?:{_RESOURCE}|deployment|release))',
    re.I,
)
_CLAUSE = re.compile(r'[\n。！？；]+')
_TODO_PREFIX = re.compile(r'^\s*(?:[-*]\s+|\d+[.)、]\s*|待办\s*[：:]\s*)')


@dataclass(frozen=True)
class ExclusionDecision:
    excluded: bool
    is_l4: bool
    is_self_meta: bool
    reasons: tuple[str, ...]


def _text(value):
    return value.strip() if isinstance(value, str) else ''


def _mapping(value):
    return value if isinstance(value, Mapping) else {}


def _values(mappings, keys):
    return [value for row in mappings for key in keys if (value := _text(row.get(key)))]


def _path(value):
    return os.path.normpath(os.path.expanduser(value).replace('\\', '/')).casefold()


def _matches_blacklist(blacklist, paths, projects, topics, session_ids):
    for key, candidates in (
        ('excluded_paths', paths), ('excluded_projects', projects),
        ('excluded_topics', topics), ('excluded_session_ids', session_ids),
    ):
        rules = blacklist.get(key, ())
        if isinstance(rules, str):
            rules = [rules]
        if not isinstance(rules, (list, tuple, set, frozenset)):
            continue
        for rule in rules:
            if not (rule := _text(rule)):
                continue
            if key == 'excluded_paths':
                prefix = _path(rule)
                if any(p == prefix or p.startswith(prefix.rstrip('/') + '/') for p in paths):
                    return True
            elif key == 'excluded_topics':
                if any(rule.casefold() in candidate.casefold() for candidate in candidates):
                    return True
            elif any(rule.casefold() == candidate.casefold() for candidate in candidates):
                return True
    return False


def evaluate_exclusion(session_ctx, *, blacklist=None):
    session = _mapping(session_ctx)
    topic = _mapping(session.get('topic_meta'))
    archive = _mapping(session.get('archive_meta'))
    worktree = _mapping(session.get('worktree'))
    metadata = _mapping(session.get('metadata'))
    rows = (session, metadata, topic, archive, worktree)
    paths = _values(rows, (*_PATH_FIELDS, 'worktree_dir'))
    topics = _values(rows, _TOPIC_FIELDS) + _values((topic, archive), ('id', 'key', 'title'))
    segments = [segment for path in paths for segment in path.replace('\\', '/').split('/')]
    titles = topics + _values(rows, ('archive_title', 'archive_topic_title'))
    explicit_l4 = (
        any(row.get('is_l4') is True for row in rows)
        or any(value.casefold() == 'l4' for value in _values(rows, ('security_level', 'archive_level')))
        or any(_L4.search(title) for title in titles)
    )
    non_l3_push = any('push_android' in segment.casefold() and not _L3.search(segment) for segment in segments)
    private = topic.get('excluded') is True or any(
        row.get(flag) is True for row in rows
        for flag in ('privacy_excluded', 'knowledge_excluded', 'exclude_from_todo')
    )
    blacklisted = _matches_blacklist(
        _mapping(blacklist), [_path(path) for path in paths],
        _values(rows, ('project_name',)), topics, _values((session, metadata), ('session_id',)),
    )
    personal = any(_SELF_PROJECT.search(segment) for segment in segments) or any(
        _SELF_TOPIC.search(value) for value in topics
    )
    feishu = any(value.casefold() in _FEISHU_SOURCES for value in _values(rows, ('source_kind',)))
    agent_workspace = (
        any('tower_agent_workspace' in segment.casefold() for segment in segments)
        or any(value.casefold() == 'tower_agent_workspace' for value in _values(rows, ('workspace_kind',)))
        or any(row.get('is_tower_agent_workspace') is True for row in rows)
    )
    reasons = tuple(reason for hit, reason in (
        (explicit_l4, 'l4'), (non_l3_push, 'non_l3_push_android'),
        (private, 'privacy_or_knowledge_excluded'), (blacklisted, 'privacy_blacklist'),
        (personal, 'personalai_or_agent_loop'), (feishu, 'feishu_bridge'),
        (agent_workspace, 'tower_agent_workspace'),
    ) if hit)
    return ExclusionDecision(bool(reasons), explicit_l4 or non_l3_push, personal or feishu or agent_workspace, reasons)


def _suppressed(text):
    return any(pattern.search(text) for pattern in _NEGATIVE) or bool(_NO_PENDING_ACTION.search(text))


def _action_from_text(text, *, owner_assigned=False):
    for clause in _CLAUSE.split(text):
        clause = _TODO_PREFIX.sub('', clause.strip()).strip(' *`')
        owner = _OWNER.match(clause)
        if owner is None and not owner_assigned:
            continue
        action = clause[owner.end():].strip() if owner else clause
        if _ACTION.match(action):
            return action
    return ''


def _ledger_action(session):
    ledger = _mapping(session.get('goal_ledger'))
    items = ledger.get('items', ())
    if not isinstance(items, (list, tuple)):
        return ''
    for item in items:
        item = _mapping(item)
        if item.get('status') not in ('pending', 'open', 'waiting_owner', 'blocked'):
            continue
        owner_assigned = item.get('owner') in ('owner', 'user', 'human') or (
            item.get('requires_human') in (True, 1) and item.get('source') == 'user'
        )
        action = _text(item.get('next_action')) or _text(item.get('text'))
        if action and not _suppressed(action):
            concrete = _action_from_text(action, owner_assigned=owner_assigned)
            if concrete:
                return concrete
    return ''


def classify_natural_followup(session_ctx, *, assistant_text='', user_text='', model_classifier=None):
    session = _mapping(session_ctx)
    assistant_text, user_text = _text(assistant_text), _text(user_text)
    if (evaluate_exclusion(session).excluded or _PURE_QUESTION.search(user_text)
            or _suppressed(assistant_text) or _suppressed(user_text)):
        return None
    action = _ledger_action(session) or _action_from_text(assistant_text)
    if not action:
        return None
    result = {
        'title': _clean_text(action, MAX_TITLE_LEN),
        'summary': '',
        'next_action': _clean_text(action, MAX_NEXT_ACTION_LEN),
    }
    if model_classifier is not None:
        try:
            candidate = _mapping(model_classifier(
                session, assistant_text=assistant_text, user_text=user_text,
            ))
            action_text = _text(candidate.get('next_action'))
            if _clean_text(action_text, MAX_NEXT_ACTION_LEN) != result['next_action']:
                return result
            title, summary = _text(candidate.get('title')), _text(candidate.get('summary'))
            if title and not _suppressed(' '.join((title, summary, action_text))):
                result['title'] = _clean_text(title, MAX_TITLE_LEN) or result['title']
                result['summary'] = _clean_text(summary, MAX_SUMMARY_LEN)
        except Exception:
            pass
    return result
