"""Conservative eligibility checks before a session can produce a Todo."""

from collections.abc import Mapping
from dataclasses import dataclass
import os
import re

from .schema import (
    MAX_NEXT_ACTION_LEN, MAX_SUMMARY_LEN, MAX_TITLE_LEN, _clean_text,
    extract_artifacts, extract_entity_anchors, extract_mr_urls,
    extract_settings_deploy_urls, watch_canonical_key_for,
)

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


# These exits consume only metadata-approved content; never export raw transcripts.
_PUSH_TOKEN = re.compile(r'[^\s`<>，。；！？、（）]*Push_Android[^\s`<>，。；！？、（）]*', re.I)
_L3_PUSH_COMPONENT = re.compile(r'^Push_Android_L3[\w.-]*$', re.I)


def _safe_completion_evidence(text):
    text = _text(text)
    text = re.sub(r'https?://[^\s/]+:[^\s/]+@[^\s<>`]+', '[REDACTED]', text, flags=re.I)
    text = re.sub(r'(?i)\bBearer\s+[^\s,;，。；`]+', '[REDACTED]', text)
    text = re.sub(r'(?i)(?:x-focus-ingest-token|token|secret|password|cookie)\s*[:=]\s*["\']?[^\s,;，。；`"\']+', '[REDACTED]', text)
    def safe_path(match):
        value = match.group()
        components = value.replace('\\', '/').split('/')
        return '' if any('push_android' in part.lower() and not _L3_PUSH_COMPONENT.fullmatch(part)
                         for part in components) else value
    text = _PUSH_TOKEN.sub(safe_path, text)
    text = re.sub(r'/(?:Users|home)/[^/\s]+/', '', text)
    text = re.sub(r'(?<![\d.])(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?![\d.])', '', text)
    return text


def _scrub_completion_text(text, limit):
    text = _safe_completion_evidence(text)
    text = re.sub(r'\[([^\]]+)\]\(https?://[^)]+\)', r'\1', text)
    text = re.sub(r'(?m)^\s*#{1,6}\s*', '', text).replace('**', '').replace('__', '')
    text = re.sub('[\U0001f000-\U0001faff\u2600-\u27ff\ufe0f]', '', text)
    return _clean_text(text, limit)


def _completed_ledger_texts(ledger):
    items = _mapping(ledger).get('items', ())
    if not isinstance(items, (list, tuple)):
        return []
    return [' '.join(_text(item.get(key)) for key in ('title', 'text', 'summary', 'result', 'evidence'))
            for raw in items if (item := _mapping(raw)).get('status') in
            ('completed', 'done', 'succeeded', 'success', 'landed')]


_EXPERIMENT = re.compile(r'(?:Libra\s*|新)?实验\s*[`「#]*([0-9]{5,10})(?![0-9])', re.I)
_WATCH_POSITIVE = {
    'libra': re.compile(r'已(?:开启|启动|开实验|开流|放量|上线|提审|提交审批|切流)|正在运行|\b(?:launched|started|submitted)\b', re.I),
    'mr': re.compile(r'已(?:创建|发起|生成|提交|推送并创建)|已提\s*(?:交|出|起|了)?\s*(?:MR|PR|合并请求)|待审批|待合并|等待\s*CI|\b(?:created|submitted|awaiting (?:review|merge|CI))\b', re.I),
    'settings_deploy': re.compile(r'已(?:提交|创建发布单|触发发布|开始灰度)|灰度中|发布中|审批中|\b(?:submitted|publishing|canary)\b', re.I),
}
_WATCH_NEGATIVE = {
    'libra': re.compile(r'未启动|暂不启动|未切线上流量|均未启动|未提交审批|未提交评审|保持未启动|待提审状态|仅创建草稿|建议|可以考虑|计划|打算|准备|如果|假设|已结束|已下线|已推全|已关闭|已废弃|老实验|历史实验|已排除', re.I),
    'mr': re.compile(r'未创建|未提交|暂不提|搁置|建议|计划|如果|假设|(?:帮你|需要我).{0,30}(?:提|创建).{0,10}MR|已合入|已合并|已关闭|\b(?:merged|closed|draft)\b', re.I),
    'settings_deploy': re.compile(r'未提交|仅草稿|暂不发布|不包含发布|建议|计划|如果|假设|已全量|发布完成|已\s*100%|已回滚|已取消', re.I),
}


_WEAK_WATCH_NEGATIVE = re.compile(r'建议|可以考虑|计划|打算|准备|如果|假设', re.I)
_WATCH_STRONG_NEGATIVE = {
    kind: re.compile(pattern.pattern.replace('|建议', '').replace('|可以考虑', '')
                     .replace('|计划', '').replace('|打算', '').replace('|准备', '')
                     .replace('|如果', '').replace('|假设', ''), re.I)
    for kind, pattern in _WATCH_NEGATIVE.items()
}
_SECTION_BOUNDARY = re.compile(r'^#{1,6}\s|提醒|建议|下一步|风险')


def _watch_anchors(text):
    anchors = extract_entity_anchors(text)
    anchors.extend('libra:' + value for value in _EXPERIMENT.findall(text))
    return list(dict.fromkeys(a for a in anchors if re.fullmatch(r'(?:libra|mr|settings_deploy):[0-9]+', a)))


_LIBRA_TERMINAL = re.compile(r'已结束|已下线|已推全|已关闭|已废弃|老实验|历史实验|已排除|未创建|创建失败|\b(?:ended|closed|rolled out|failed to create)\b', re.I)
_LIBRA_DRAFT = re.compile(r'未启动|暂不启动|待提审|待提交审批|待提交评审|待启动|待开启|未切线上流量|仅创建草稿|未提交审批|未提交评审|均未启动|\bdraft\b|not started', re.I)
_LIBRA_LANDED = re.compile(r'已(?:经)?(?:完成|落地|创建|新建|复制|更新|修改|配置|保存|补齐|加上|添加|建好|回读|核验)|(?:创建|新建|复制|更新|修改|配置|保存)(?:完成|成功|生效)|回读核验(?:生效|一致|通过)?|已(?:经)?.{0,40}?(?:创建|新建|复制|更新|修改|配置|保存|补齐|加上|添加|建好|回读核验)')
_LIBRA_HYPOTHESIS = re.compile(r'建议|可以考虑|计划|打算|准备|如果|假设|需要我|是否|要不要|吗[？?]|\b(?:should|could|would)\b', re.I)


def classify_external_watches(session_ctx, *, assistant_text='', user_text='', goal_ledger=None):
    if evaluate_exclusion(session_ctx).excluded or _PURE_QUESTION.search(_text(user_text)):
        return []
    results = {}
    rejected = set()
    libra_terminal, libra_unstarted, libra_drafts = set(), set(), {}
    for text in [_text(assistant_text), *_completed_ledger_texts(goal_ledger or _mapping(session_ctx).get('goal_ledger'))]:
        # Sentence-local evidence prevents an unrelated object's denial/terminal status leaking across objects.
        clauses = [v.strip() for v in re.split(r'[\n。；;]+', text) if v.strip()]
        for index, clause in enumerate(clauses):
            anchors = _watch_anchors(clause)
            for anchor in anchors:
                kind, value = anchor.split(':')
                local = clause
                if kind == 'libra':
                    # Draft admission uses one object-local sentence, never borrowed status.
                    if len(anchors) > 1:
                        local = ' '.join(piece for piece in re.split(r'[，,]|(?:而|但)(?=\s*(?:MR|实验|发布单))', clause)
                                         if anchor in _watch_anchors(piece))
                    if _LIBRA_TERMINAL.search(local):
                        libra_terminal.add(anchor)
                    if _LIBRA_DRAFT.search(local):
                        libra_unstarted.add(anchor)
                        if (5 <= len(value) <= 10 and _LIBRA_LANDED.search(local)
                                and not _LIBRA_TERMINAL.search(local) and not _LIBRA_HYPOTHESIS.search(local)):
                            summary = _scrub_completion_text(local, MAX_SUMMARY_LEN)
                            if summary:
                                libra_drafts.setdefault(anchor, dict(tier='action_now', primary_anchor=anchor,
                                    canonical_key=watch_canonical_key_for(anchor), title=f'实验 {value} 待提审启动',
                                    next_action=f'前往 Libra 核对配置并提审启动实验 {value}', summary=summary,
                                    entity_anchors=[anchor, *[a for a in extract_entity_anchors(
                                        _safe_completion_evidence(local)) if a != anchor]]))
                        continue
                # Only an undecided anchor sentence may borrow its immediate continuation.
                if (len(anchors) == 1 and not _WATCH_POSITIVE[kind].search(local)
                        and not _WATCH_STRONG_NEGATIVE[kind].search(local) and index + 1 < len(clauses)):
                    adjacent = clauses[index + 1]
                    other_kind = (kind != 'mr' and re.search(r'\bMR\b', adjacent, re.I)
                                  or kind != 'libra' and '实验' in adjacent
                                  or kind != 'settings_deploy' and '发布单' in adjacent)
                    if not _watch_anchors(adjacent) and not _SECTION_BOUNDARY.search(adjacent) and not other_kind:
                        local += ' ' + adjacent
                if len(anchors) > 1:
                    # Split comma-separated object statements, retaining only this object's statement.
                    pieces = re.split(r'[，,]|(?:而|但)(?=\s*(?:MR|实验|发布单))', clause)
                    local = ' '.join(piece for piece in pieces if anchor in _watch_anchors(piece))
                if _WATCH_STRONG_NEGATIVE[kind].search(local):
                    rejected.add(anchor)
                    results.pop(anchor, None)
                    continue
                action_clauses = re.split(r'[，,]', local)
                actionable = any(_WATCH_POSITIVE[kind].search(piece) and not _WEAK_WATCH_NEGATIVE.search(piece)
                                 for piece in action_clauses)
                if (anchor in rejected or not actionable
                        or re.search(r'需要我|是否|要不要|吗[？?]|\b(?:should|could|would)\b', local, re.I)):
                    continue
                safe_local = _safe_completion_evidence(local)
                mr_urls, settings_urls = extract_mr_urls(safe_local), extract_settings_deploy_urls(safe_local)
                if kind == 'mr' and not any('mr:' + value in extract_entity_anchors(url) for url in mr_urls):
                    continue
                if kind == 'settings_deploy' and not any(anchor in extract_entity_anchors(url) for url in settings_urls):
                    continue
                summary = _scrub_completion_text(local, MAX_SUMMARY_LEN)
                if not summary:
                    continue
                label = {'libra': '实验', 'mr': 'MR', 'settings_deploy': 'Settings 发布单'}[kind]
                results.setdefault(anchor, dict(primary_anchor=anchor, canonical_key=watch_canonical_key_for(anchor),
                    title=f'{label} {value} 持续观察', summary=summary, tier='watching',
                    watch_condition={'libra': '观察实验流量、指标与结论；下一工作日回看平台状态',
                                     'mr': '观察 CI、评审和合并状态；下一工作日回看 MR',
                                     'settings_deploy': '观察审批、灰度和发布结果；下一工作日回看发布单'}[kind],
                    entity_anchors=[anchor, *[a for a in extract_entity_anchors(safe_local) if a != anchor]],
                    mr_urls=mr_urls, settings_deploy_urls=settings_urls))
    for anchor in libra_terminal | libra_unstarted:
        results.pop(anchor, None)
    for anchor, draft in libra_drafts.items():
        if anchor not in libra_terminal:
            results[anchor] = draft
    return [{k: v for k, v in result.items() if not isinstance(v, list) or v}
            for result in results.values()]


_FACT_DONE = re.compile(
    r'(?:已|完成|成功).{0,100}(?:定位|根因|修复|修正|修改|改动|升级|推送|推分支|核验|验证|实测|回读|报告)|'
    r'(?:定位|修复|升级|推送|验证|核验|报告).{0,25}(?:完成|成功|已生效)|'
    r'\b(?:fixed|resolved|upgraded|pushed|verified|tested|root cause identified)\b', re.I)
_FACT_FAILURE = re.compile(r'未完成|尚未完成|暂未完成|未能(?:定位|修复|升级|推送|验证|完成)|无法定位|定位失败|修复失败|升级失败|推送失败|验证失败|仅(?:做|是)?(?:分析|讨论|方案)|只(?:做|是)?(?:分析|讨论|方案)|^(?:如果|假设|计划|打算|准备|建议)', re.I)


def classify_completion_fact(session_ctx, *, assistant_text='', user_text='', recent_user_texts=(), goal_ledger=None):
    if evaluate_exclusion(session_ctx).excluded or _PURE_QUESTION.search(_text(user_text)):
        return None
    text = _text(assistant_text)
    if re.search(r'纯问答|纯方案|仅(?:做|是)?(?:方案讨论|架构讨论)|方案对比|架构取舍', text):
        return None
    clauses = [v.strip() for v in re.split(r'[\n。；;]+', text) if v.strip()]
    completed = [v for v in clauses if _FACT_DONE.search(v) and not _FACT_FAILURE.search(v)
                 and not re.search(r'^(?:请|需要你|待你|需用户)|(?:已|已经)(?:请|请求|要求)(?:你|用户|主人)', v.strip(' *-#'))]
    if not completed:
        return None
    summary = _scrub_completion_text('；'.join(completed), MAX_SUMMARY_LEN)
    if not summary:
        return None
    safe_text = _safe_completion_evidence(text)
    title = _scrub_completion_text(_mapping(session_ctx).get('title') or completed[0], MAX_TITLE_LEN)
    result = dict(title=title or '会话完成结论', summary=summary,
                artifacts=extract_artifacts(text, user_text, *recent_user_texts),
                entity_anchors=extract_entity_anchors(safe_text), mr_urls=extract_mr_urls(safe_text),
                settings_deploy_urls=extract_settings_deploy_urls(safe_text))
    return {k: v for k, v in result.items() if not isinstance(v, list) or v}
