"""Track work-unit convergence from step receipts, repository changes, and probes."""

import copy
import hashlib
import math
import os
import re
import unicodedata

from tatai.core import compliance_sanitizer, final_gate, teams
from tatai.core.orchestration import cow_worktree
from tatai.core.write_attribution import _DELETION_SUFFIX, _relative_path


_BENIGN_FAILURE_PHRASE_RE = re.compile(
    r'(?:'
    r'\b0\s*(?:failed|failures?|errors?|skipped|timed?\s*out|timeouts?)\b'
    r'|(?:failed|failures?|errors?|skipped)\s*[:=]\s*0\b'
    r'|\btimeouts?\s*[:=]\s*0\b'
    r'|(?:失败|报错|异常|错误|跳过|超时)\s*[:：=]?\s*0\b'
    r'|(?:无|没有|未见|未发现|未出现)\s*(?:任何)?\s*(?:失败|报错|异常|超时|错误|failures?|errors?|timeouts?|skipped)'
    r'|(?:已?修复了?|解决了?|fixed|resolved)\s*[^\s，。,.;；:：\n]{0,16}?(?:报错|异常|超时|错误|bug|crash|error|timeout|failure)'
    r'|\d+(?:\.\d+)?\s*(?:ms|毫秒|s|秒|min|分钟)\s*的?\s*超时'
    r'(?!\s*(?:失败|中断|退出|终止|报错|异常|阻塞|无响应|未返回))'
    r'|(?:默认|配置|设置|支持|增加|调整|设定|指定|最大|最小|连接|请求|读取|写入)?\s*超时\s*'
    r'(?:时间|时长|配置|阈值|上限|限制|参数|窗口|设置|保护|兜底|降级|重试|策略|机制|处理|逻辑|默认值?|控制)'
    r'|\btimeout(?:_?(?:sec(?:ond)?s?|ms|config|limit|threshold|window|policy|value|default))?\s*='
    r')',
    re.IGNORECASE,
)
_FAILURE_SIGNAL_RE = re.compile(
    r'(?:'
    r'Traceback\s*\(most recent call last\)'
    r'|(?-i:\bFAILED\s*\(\s*(?:failures?|errors?)\s*=\s*[1-9]\d*)'
    r'|(?-i:(?:^|\n)[ \t]*FAILED(?:\s|$|\(|:))'
    r'|(?-i:(?:^|\n)[ \t]*(?:FAIL|ERROR):\s+)'
    r'|\b[1-9]\d*\s*(?:failed|failures?|errors?|timed?\s*out)\b'
    r'|(?:failed|failures?|errors?)\s*[:=]\s*[1-9]\d*'
    r'|(?:exit\s*code|returncode|退出码)\s*[:：=]?\s*[1-9]\d*'
    r'|\bverdict\s*[:：=]\s*(?:REVISE|FAIL|REJECT)\b'
    r'|(?:测试|单测|回归|执行|构建|编译|运行|用例|检查|校验|验证|命令|脚本|部署)\s*(?:失败|报错|异常|超时)'
    r'|(?:失败|报错)\s*[:：]'
    r'|未通过|未能完成|未完成|无法运行'
    r'|(?:请求|连接|等待|响应|启动|调用|接口|任务|会话|桥接|步骤|流程|已|发生|触发|出现|导致|报)\s*超时'
    r'|超时\s*(?:失败|中断|退出|终止|报错|异常|阻塞|无响应|未返回|[:：=]\s*[1-9]\d*)'
    r'|\btimed?\s*out\b|\b[1-9]\d*\s*timeouts?\b|\btimeouts?\s*[:=]\s*[1-9]\d*(?!\d|\.\d)'
    r'|\b(?:timeout(?:error|exception)|readtimeout|connecttimeout|deadline\s+exceeded)\b|\(\s*timeout\s*\)'
    r')',
    re.IGNORECASE,
)
_PASSING_VERIFICATION_RE = re.compile(
    r'(?:'
    r'\bRan\s+\d+\s+tests?\b[\s\S]{0,160}?\bOK\b'
    r'|\b\d+\s+passed\b'
    r'|\btests?\s+passed\b'
    r'|(?:exit\s*code|returncode|退出码)\s*[:：=]?\s*0\b'
    r'|(?:单测|单元测试|回归用例|回归测试|定向测试|局部测试|本地编译|编译|语法检查|类型检查|静态检查|lint|校验|自检|测试|py_compile|unittest|pytest|vitest|jest|node\s+--test|cargo\s+test|go\s+test|make\s+test[-a-z]*)'
    r'[^\n。；;]{0,40}?(?<![未没不])(?<!没有)(?<!未能)(?<!尚未)(?<!并未)(?:全部通过|均通过|已通过|通过|成功|\bOK\b|\bPASS(?:ED)?\b)'
    r'|(?<![未没不])(?<!没有)(?<!未能)(?<!尚未)(?<!并未)(?:全部通过|均通过|已通过|通过)\s*(?:全部|所有|\d+\s*(?:个|条|项))?\s*(?:单测|单元测试|回归用例|回归测试|定向测试|测试|用例|检查|校验)'
    r')',
    re.IGNORECASE,
)

def _without_ephemeral_doc_fetch_changes(changed, tracked=()):
    return [
        path for path in changed if not cow_worktree.is_ephemeral_cow_slice_path(path)
        and (not final_gate.is_ephemeral_doc_fetch_artifact(path)
             or final_gate._changed_path(path) in tracked)
    ]

def normalize_review_rel_paths(paths, cwd=None) -> list[str]:
    if not paths:
        return []
    if isinstance(paths, str):
        raw_items = teams.normalize_delegate_scope(paths)
    elif isinstance(paths, (list, tuple, set)):
        raw_items = list(paths)
    else:
        return []
    out = []
    seen = set()
    for entry in raw_items:
        clean = str(entry or '').removesuffix(_DELETION_SUFFIX).strip()
        if not clean:
            continue
        if cwd and os.path.isabs(clean):
            rel = _relative_path(cwd, clean)
            if rel:
                clean = rel
        for norm in teams.normalize_delegate_scope([clean]):
            if norm and norm not in {'.', '*'} and norm not in seen:
                seen.add(norm)
                out.append(norm)
    return out

def review_slice_key(slice_label, scope_paths) -> str:
    """Return a stable key identifying a review slice within a turn."""
    norm_slice = teams.normalize_delegate_slice(slice_label)
    if norm_slice:
        return norm_slice
    norm_scope = teams.normalize_delegate_scope(scope_paths)
    if norm_scope:
        digest = hashlib.sha256('\n'.join(sorted(norm_scope)).encode('utf-8')).hexdigest()[:12]
        return f'scope:{digest}'
    return 'default'

def step_status_and_progress(text, meta):
    status = str(meta.get('step_status') or '').strip().lower()
    if status in teams.VALID_STEP_STATUSES:
        return status, str(meta.get('step_progress') or '')
    status, progress, _ = teams.extract_and_strip_step_status_details(text)
    return status, progress


def receipts_have_failure_signal(receipt_entries):
    for entry in receipt_entries or ():
        meta = entry.get('meta') or {}
        if meta.get('worker_error'):
            return True
        verdict = str(meta.get('verdict') or '').strip().upper()
        if verdict in {'REVISE', 'FAIL', 'REJECT'}:
            return True
        text = str(entry.get('text') or '')
        step_status, _ = step_status_and_progress(text, meta)
        if step_status in {'failed', 'blocked'}:
            return True
        if step_status in {'ok', 'waiting'}:
            continue
        _, text = teams.extract_and_strip_step_status(text)
        cleaned = _BENIGN_FAILURE_PHRASE_RE.sub(' ', text)
        if _FAILURE_SIGNAL_RE.search(cleaned):
            return True
    return False


def step_has_stall_signal(sub_res):
    reply = (sub_res.get('clean_reply') or '').strip()
    verdict = str(sub_res.get('verdict') or '').strip().upper()
    meta = sub_res.get('reply_meta') or {}
    return (
        verdict in {'REVISE', 'FAIL', 'REJECT'}
        or (not reply and meta.get('step_status') != 'waiting')
        or receipts_have_failure_signal([{'text': reply, 'meta': meta}])
    )

def step_changed_files(result, *, scoped=False):
    meta = result.get('reply_meta') or {}
    local = meta.get('scoped_changed_files', result.get('scoped_changed_files')) if scoped else None
    if local is None:
        local = result.get('changed_files', meta.get('changed_files'))
    external = result.get('external_changed_files', meta.get('external_changed_files'))
    tracked = meta.get('tracked_doc_fetch_paths', result.get('tracked_doc_fetch_paths')) or ()
    files = [*(local or ()), *(external or ())]
    commits = _commit_deltas(result)
    for delta in commits:
        worktree = delta.get('worktree')
        for path in delta.get('files') or ():
            if isinstance(path, str) and path:
                files.append(os.path.join(worktree, path) if worktree else path)
    files = [path for path in files if not cow_worktree.is_ephemeral_cow_slice_path(path)]
    return list(dict.fromkeys(_without_ephemeral_doc_fetch_changes(files, tracked)))


def _commit_deltas(result):
    meta = result.get('reply_meta') or {}
    return [
        delta for delta in (meta.get('commit_deltas') or result.get('commit_deltas') or ())
        if isinstance(delta, dict) and (delta.get('sha') or delta.get('files'))
    ]


def _review_changed_files(result):
    # The sensor only emits commit deltas from this repository's object store.
    # Preserve their repo-relative paths for review overlap even if the checkout is external.
    files = step_changed_files(result, scoped=True)
    for delta in _commit_deltas(result):
        files.extend(path for path in delta.get('files') or () if isinstance(path, str))
    return normalize_review_rel_paths(files)


_PHASE_BRIEF_PART_RE = re.compile(r'[\u3400-\u9fff]+|[a-z0-9]+')
_PHASE_BRIEF_CONNECTOR_RE = re.compile(r'以及|并且|然后|或者|请先|请再|请继续|继续|一下|进行|根据|同时')
_PHASE_BRIEF_STOP_WORDS = frozenset(
    'a an and as at by for from in into is it of on or please the then to with'.split()
)


def _phase_brief_tokens(brief):
    normalized = unicodedata.normalize('NFKC', brief).casefold()
    parts = _PHASE_BRIEF_PART_RE.findall(_PHASE_BRIEF_CONNECTOR_RE.sub(' ', normalized))
    tokens = set()
    length = 0
    for part in parts:
        if part in _PHASE_BRIEF_STOP_WORDS:
            continue
        length += len(part)
        if part.isascii():
            tokens.add(part)
        else:
            tokens.update(a + b for a, b in zip(part, part[1:]))
    return tokens, length


def is_distinct_phase_brief(prev_step, brief, *, action_mode='', slice_label=None, scope_paths=None):
    if action_mode != (prev_step.get('action_mode') or ''):
        return True
    prev_slices = {s for s in str(prev_step.get('slice_label') or '').split('|') if s}
    cur_slices = {s for s in str(slice_label or '').split('|') if s}
    if cur_slices and (not prev_slices or cur_slices.isdisjoint(prev_slices)):
        return True
    previous_scope = prev_step.get('scope_paths') or ()
    if scope_paths and previous_scope and not teams.scopes_overlap(previous_scope, scope_paths):
        return True
    tokens, length = _phase_brief_tokens(brief)
    previous_tokens = set(prev_step.get('brief_tokens') or ())
    union = tokens | previous_tokens
    return bool(
        length >= 12 and (prev_step.get('brief_length') or 0) >= 12 and union
        and len(tokens & previous_tokens) / len(union) < 0.35
    )


_STALL_TRACE_LIMIT = 5
_EVIDENCE_KEY_LIMIT = 16
_EVIDENCE_CANDIDATE_RE = re.compile(r'\]\(([^)\n]+)\)|`([^`\n]+)`|([^\s<>，。；、：！？【】()\[\]`"\'“”‘’]+)')
_EVIDENCE_FILE_RE = re.compile(
    r'[^/\\.\s]\.(?:png|jpe?g|webp|gif|avif|svg|heic|pdf|html?|md|log|txt|jsonl?|csv|tsv|xml|xlsx|docx|mp4|webm)$',
    re.IGNORECASE,
)
_EVIDENCE_ASCII_FILENAME_RE = re.compile(r'^[A-Za-z0-9_.-]+$')
_TOWER_TRACE_BLOCK_RE = re.compile(r'<(tower-[\w-]+)\b[^>]*(?<!/)>.*?</\1\s*>', re.IGNORECASE | re.DOTALL)
_TOWER_TRACE_TAG_RE = re.compile(r'</?tower-[\w-]+\b[^>]*>', re.IGNORECASE)

_WAIT_TZ_OFFSET = r'[+-]\d{2}:?\d{2}'
_WAIT_CLOCK = (
    r'\d{1,2}:\d{2}(?::\d{2})?'
    rf'(?:\s*(?:(?:utc|gmt)(?:{_WAIT_TZ_OFFSET})?|{_WAIT_TZ_OFFSET}|'
    r'z|[aecmph][sd]t|[jkiw]st|cest|cet|eest|eet|bst|[ap]m)\b)?'
)
_WAIT_TIMESTAMP_RE = re.compile(
    rf'(?<!\d)(?:\d{{4}}[-/]\d{{2}}[-/]\d{{2}}(?:[t ]{_WAIT_CLOCK})?'
    rf'|\d{{8}}[-_t]\d{{4}}(?:\d{{2}})?|{_WAIT_CLOCK})(?!\d)', re.I,
)
_WAIT_ROUND_RE = re.compile(r'第\s*\d+\s*[轮次回]|\bround\s*#?\s*\d+\b', re.I)
_WAIT_DURATION_NUMBER = r'\d+(?:[.,]\d+)?'
_WAIT_DURATION_UNIT = (
    r'(?:毫秒|秒钟?|分钟?|小时|天|(?:ms|s(?:ec(?:ond)?s?)?|m(?:in(?:ute)?s?)?|h(?:ours?|rs?)?|days?)(?![a-z]))'
)
_WAIT_DURATION_WITH_UNIT = rf'{_WAIT_DURATION_NUMBER}\s*{_WAIT_DURATION_UNIT}'
_WAIT_DURATION_VALUE = rf'(?:{_WAIT_CLOCK}|{_WAIT_DURATION_WITH_UNIT}(?:\s*{_WAIT_DURATION_WITH_UNIT})*)'
_WAIT_DURATION_SEPARATOR = r'\s*[:=]?\s*(?:约|about\s+)?\s*'
_WAIT_DURATION_RE = re.compile(
    r'(?:等待(?:时长|耗时)|已?耗时|用时|'
    r'\b(?:elapsed(?:[ _-]?(?:time|ms|secs?|seconds|minutes))?|duration(?:_ms|_seconds)?|'
    r'wait[ _-]time)\b)'
    rf'{_WAIT_DURATION_SEPARATOR}(?:{_WAIT_DURATION_VALUE}|{_WAIT_DURATION_NUMBER})'
    r'|(?:已(?:经)?等待|等待了?|\bwait(?:ed(?:\s+for)?|ing\s+for)\b)'
    rf'{_WAIT_DURATION_SEPARATOR}{_WAIT_DURATION_VALUE}', re.I,
)


def _trace_reply(result):
    reply = _TOWER_TRACE_BLOCK_RE.sub('', result.get('clean_reply') or '')
    return _TOWER_TRACE_TAG_RE.sub('', teams.clean_display_reply(reply))


def _trace_lines(text):
    cleaned = _TOWER_TRACE_TAG_RE.sub('', _TOWER_TRACE_BLOCK_RE.sub('', str(text or '')))
    cleaned = re.sub(r'\[([^\]\n]+)\]\([^)\n]+\)', r'\1', teams.clean_display_reply(cleaned))
    cleaned = re.sub(r'(?<![/\d])\*{2,3}(?![/\d])', '', cleaned)
    cleaned = re.sub(r'(?<!/)\*(?![\s*/])([^*\n]+?)(?<![\s*/])\*(?!/)', r'\1', cleaned)
    lines = [' '.join(line.strip(' #>*`|\t-').split()) for line in cleaned.splitlines()]
    return [line for line in lines if line and any(char.isalnum() for char in line)]


def external_progress_fingerprint(result, explicit_progress=''):
    explicit = ' '.join(unicodedata.normalize('NFKC', explicit_progress).casefold().split())
    if len(explicit) > 200:
        explicit = hashlib.sha256(explicit.encode()).hexdigest()
    if explicit:
        return 'explicit:' + explicit
    _, reply = teams.extract_and_strip_step_status(result.get('clean_reply') or '')
    lines = []
    for line in _trace_lines(reply)[:12]:
        line = unicodedata.normalize('NFKC', line).casefold()
        for noise in (_WAIT_DURATION_RE, _WAIT_TIMESTAMP_RE, _WAIT_ROUND_RE):
            line = noise.sub('', line)
        line = ' '.join(line.strip(' \t,，;；。.:：|()[]-').split())
        if any(char.isalnum() for char in line):
            lines.append(line)
    if not lines:
        return ''
    return 'fallback:' + hashlib.sha1('\n'.join(lines).encode()).hexdigest()[:16]


def step_evidence_keys(result):
    meta = result.get('reply_meta') or {}
    candidates = [(path, False) for path in step_changed_files(result)]
    for source in (result, meta):
        for key in ('evidence_keys', 'changed_files', 'scoped_changed_files', 'external_changed_files',
                    'evidence_paths', 'artifact_paths', 'screenshot_paths'):
            paths = source.get(key)
            if isinstance(paths, str):
                candidates.append((paths, False))
            elif isinstance(paths, (list, tuple)):
                candidates.extend((path, False) for path in paths)
    for match in _EVIDENCE_CANDIDATE_RE.finditer(_trace_reply(result)):
        bare = match.group(3)
        candidates.append((bare, True) if bare is not None else (match.group(1) or match.group(2), False))
    keys = set()
    for source in (result, meta):
        explicit = source.get('evidence_keys')
        if isinstance(explicit, str):
            explicit = [explicit]
        keys.update(key.strip() for key in (explicit or ()) if isinstance(key, str) and key.strip())
    for candidate, is_bare in candidates:
        if not isinstance(candidate, str) or candidate.endswith(_DELETION_SUFFIX):
            continue
        cleaned = candidate.strip(' <>`*"\'“”‘’').rstrip('.,;:').strip(' <>`*"\'“”‘’')
        path = re.sub(r'(?::\d+|#L\d+)(?::\d+)?$', '', cleaned)
        if is_bare and '/' not in path and not _EVIDENCE_ASCII_FILENAME_RE.match(path):
            continue
        if '://' not in path and not _TOWER_TRACE_TAG_RE.search(path) and _EVIDENCE_FILE_RE.search(path):
            keys.add(os.path.normpath(path))
    return keys


def stall_trace_entry(round_number, role, outcome, result, *, changed_files=(), empty_write=False):
    if outcome in {'waiting', 'wait_stall'}:
        reply = result.get('clean_reply') or ''
        _, progress = step_status_and_progress(reply, result.get('reply_meta') or {})
        lines = _trace_lines(reply)
        label = '等待外部依赖推进' if outcome == 'waiting' else '外部依赖无进度变化'
        detail = progress or next(iter(lines), '')
        summary = f'{label} · {detail}' if detail else label
    elif outcome == 'repeat':
        if empty_write:
            summary = '本轮未检测到文件改动'
        elif changed_files:
            summary = '改动与上一轮重叠：' + '、'.join(sorted(changed_files))
        else:
            summary = '同类任务未提供新的验证证据'
    else:
        lines = _trace_lines(result.get('clean_reply') or '')
        signal = _FAILURE_SIGNAL_RE if outcome in {'fail', 'partial'} else _PASSING_VERIFICATION_RE
        if outcome in {'fail', 'partial'}:
            reason_lines = _trace_lines(result.get('verdict_reason') or '')
            if reason_lines:
                summary = next(
                    (line for line in reason_lines if signal.search(_BENIGN_FAILURE_PHRASE_RE.sub(' ', line))),
                    reason_lines[0],
                )
            else:
                summary = next((line for line in lines if signal.search(_BENIGN_FAILURE_PHRASE_RE.sub(' ', line))), '')
                if not summary:
                    error_lines = _trace_lines((result.get('reply_meta') or {}).get('error') or '')
                    signature_label = extract_failure_signature(result)['label']
                    summary = signature_label or next(iter(error_lines), '') or next(iter(lines), '')
        else:
            summary = next((line for line in lines if signal.search(_BENIGN_FAILURE_PHRASE_RE.sub(' ', line))), '')
            if not summary and outcome == 'pass' and (shas := _commit_shas(result)):
                verification = _PASSING_VERIFICATION_RE.search('\n'.join(lines))
                if verification:
                    summary = verification[0]
                else:
                    count = len(set(changed_files) or set(step_changed_files(result)))
                    summary = f'已提交 {len(shas)} 笔 ({shas[0][:7]}) · 改动 {count} 个文件'
            if not summary:
                summary = ('已更新：' + '、'.join(sorted(changed_files))) if changed_files else (lines[0] if lines else '')
    if outcome == 'partial':
        summary = f'部分推进 · {summary}' if summary else '部分推进 · 已取得新证据，仍有失败'
    summary = ' '.join(_TOWER_TRACE_TAG_RE.sub('', _TOWER_TRACE_BLOCK_RE.sub('', summary)).split())
    if not summary:
        summary = (
            '执行未通过或未返回有效回执' if outcome == 'fail'
            else '重复同类任务无新证据' if outcome == 'repeat'
            else '本轮执行通过'
        )
    return {
        'round': round_number, 'role_id': role['id'], 'role_mention': role.get('mention') or role['id'],
        'outcome': outcome, 'summary': compliance_sanitizer.redact_compliance_refs(
            summary if len(summary) <= 88 else summary[:87] + '…'),
    }

def _safe_nonneg_int(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0:
        return int(value)
    return 0


_ANSI_RE = re.compile(r'\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))')
_PID_RE = re.compile(r'\b(?:pids?|process[ _-]?id)\s*[:=#]?\s*\d+\b', re.I)
_FLOAT_DURATION_RE = re.compile(rf'\b\d+[.,]\d+\s*{_WAIT_DURATION_UNIT}', re.I)
_ISO_FRACTION_RE = re.compile(r'(?<=\d:\d\d:\d\d)\.\d+')
_FILE_LOCATION_RE = re.compile(r"(?<=[\w./-]):\d+(?::\d+)?(?=[:\s]|$)|\bline\s+\d+\b", re.I)
_TEST_ID_RE = re.compile(
    r'(?m)^\s*(?:FAIL(?:ED)?|ERROR):?\s+'
    r'((?:[\w./\\-]+::[^\s]+|test[\w.]+)(?:\s+\([\w.]+\))?)'
    r'|^\s*(?:not ok\s+\d+\s*-\s*)([^\n#]+)'
)
_ASSERTION_RE = re.compile(
    r'\b(?:AssertionError|AssertionFailedError|assertion\s+(?:failed|error))\b|断言(?:失败|错误)|(?:失败|错误)\s*[:：]\s*断言',
    re.I,
)
_EXCEPTION_RE = re.compile(
    r"(?m)^\s*(?:E\s+)?(?:(?:[\w.]+\.)?)([A-Z][\w]*(?:Error|Exception)|Error|Exception)"
    r"\b\s*:?\s*([^\n]*)"
)
_EXIT_CODE_RE = re.compile(r'(?:exit\s*code|returncode|退出码)\s*[:：=]?\s*([1-9]\d*)', re.I)
_TIMEOUT_RE = re.compile(
    r'\b(?:time[ -]?out(?:error|exception)?|timed\s+out|deadline\s+exceeded|readtimeout|connecttimeout)\b|超时',
    re.I,
)
_NO_DEVICE_RE = re.compile(
    r'\bno (?:currently )?(?:available |eligible |idle |free )?(?:(?:cloud|physical|test) )?devices?\b'
    r'|\bno (?:(?:cloud|physical|test) )?devices? (?:are )?available\b'
    r'|\b(?:devices?|device pool)\b[^\n.]{0,40}\b(?:unavailable|exhausted|fully occupied|no capacity)\b'
    r'|(?:没有|暂无|无|缺少|找不到|未找到|未发现)(?:任何|空闲|可用|符合条件的|符合条件|可分配|的|云|测试){0,5}(?:真机|设备)'
    r'|(?:真机|设备)(?:池|资源)?[^\n。；，]{0,24}(?:无可用|不可用|均被占用|全部占用|已耗尽|全忙|借用失败|申请失败)'
    r'|(?:借不到|租不到|无法借用|无法分配|无法申请)(?:云)?(?:真机|设备)',
    re.I,
)
_OFFLINE_DEVICE_RE = re.compile(r'\bdevice\b[^\n.]{0,45}\b(?:offline|unauthorized|disconnected)\b|(?:设备|真机).{0,24}(?:离线|未授权|断连)', re.I)
_DEVICE_TARGET_RE = re.compile(
    r'\b(?:device(?:[ _-]id)?|serial|udid|model)\s*[:=#]\s*([\w.-]+)'
    r'|(?:设备(?:编号|序列号|型号)|机型)\s*[:=#]\s*([\w.-]+)'
    r'|\b((?:huawei|honor|xiaomi|redmi|vivo|oppo|samsung|pixel|iphone|harmonyos)(?:[- ](?:[a-z]*\d[\w.-]*|pro|max))?)\b'
    r'|(华为|荣耀|小米|三星|鸿蒙)',
    re.I,
)
_DEVICE_BRANDS = {'华为': 'huawei', '荣耀': 'honor', '小米': 'xiaomi', '三星': 'samsung', '鸿蒙': 'harmonyos'}
_MISSING_TOOL_RE = re.compile(
    r'(?:no such command|command not found)\s*:\s*([\w./+-]+)'
    r'|([\w./+-]+)[\x60\'"]?\s*:\s*command not found\b(?!\s*:)'
    r'|(?:sh|bash|zsh|fish):\s*(?:\d+:\s*)?([\w./+-]+)\s*:\s*not found\b'
    r'|(?:missing|required but missing)\s+(?:(?:system\s+)?(?:tool|command|binary|executable)\s+)'
    r'[\x60\'"]?([\w./+-]+)'
    r'|(?:(?:缺少|找不到|缺失)\s*(?:系统)?(?:工具|命令|可执行文件)\s*[:：]?\s*|未安装\s*)'
    r'[\x60\'"]?([a-z][a-z0-9_./+-]*)[\x60\'"]?(?=\s|[,，。;；、)]|$)'
    r'|[\x60\'"]?([a-z][\w./+-]*)[\x60\'"]?\s*(?:命令|工具)?(?:未安装|未找到|不可用)',
    re.I,
)
_OTHER_ENV_RE = re.compile(
    r'(?P<permission>permission denied|access denied|operation not permitted|权限不足|无权访问)'
    r'|(?P<credentials>(?:missing|expired|invalid)\s+(?:credentials?|token|authentication)|凭据(?:缺失|过期)|未登录|未授权)'
    r'|(?P<quota>quota exceeded|rate limit exceeded|额度耗尽|配额不足)'
    r'|(?P<dependency>外部依赖(?:不可用|阻塞)|外部环境(?:阻塞|缺失)|environment (?:blocked|unavailable))',
    re.I,
)
_PASSED_COUNT_RE = re.compile(
    r'\b(\d+)\s+(?:tests?\s+)?passed\b|\bpassed\s*[:=]\s*(\d+)\b'
    r'|(?:通过|已通过)\s*(\d+)\s*(?:[个条项]\s*)?(?:用例|测试|回归)'
    r'|(\d+)\s*[个条项]?\s*(?:用例|测试|回归)\s*(?:已|均|全)?通过',
    re.I,
)
_PASSED_ITEM_RE = re.compile(
    r'(?m)^\s*(?:PASSED|PASS|通过)\s*[:：]?\s+([^\n]+?)\s*$'
    r'|^\s*((?:\S+::\S+|\S+\s*(?:设备|真机)))\s+(?:PASSED|PASS|通过)(?:\s+\[\s*\d+%\])?\s*$'
)
_REPAIR_BRIEF_RE = re.compile(r'修复|返修|修正|补丁|纠正|\b(?:fix|patch|repair|correct)\b', re.I)
_PASS_COUNT_PREFIX = 'tests-passed:'


def _without_dynamic_noise(text):
    text = unicodedata.normalize('NFKC', _ANSI_RE.sub('', str(text or '')))
    for noise in (_PID_RE, _WAIT_DURATION_RE, _FLOAT_DURATION_RE, _ISO_FRACTION_RE,
                  _WAIT_TIMESTAMP_RE, _WAIT_ROUND_RE):
        text = noise.sub('', text)
    return text


def _signature_key(text):
    text = _FILE_LOCATION_RE.sub('', _without_dynamic_noise(text)).casefold()
    return ' '.join(text.split()).strip(' :;,.，。')[:240]


def _receipt_text(result):
    meta = result.get('reply_meta') or {}
    keys = ('error', 'worker_error', 'stdout', 'stderr')
    values = [result.get('verdict_reason'), *(meta.get(key) for key in keys),
              *(result.get(key) for key in keys), _trace_reply(result)]
    return '\n'.join(
        _without_dynamic_noise(_BENIGN_FAILURE_PHRASE_RE.sub(' ', value))
        for value in values if isinstance(value, str)
    )


def _has_passing_verification(result):
    return bool(_PASSING_VERIFICATION_RE.search(_BENIGN_FAILURE_PHRASE_RE.sub(' ', _receipt_text(result))))


def _passed_metrics(result, text):
    meta = result.get('reply_meta') or {}
    passed = set()
    for source in (result, meta):
        metrics = source.get('passed_metrics') or ()
        if isinstance(metrics, str):
            metrics = [metrics]
        passed.update(_signature_key(metric) for metric in metrics if isinstance(metric, str))
    passed.update(
        _signature_key(re.sub(r'\s+\[\s*\d+%\]$', '', match.group(1) or match.group(2)))
        for match in _PASSED_ITEM_RE.finditer(text)
    )
    counts = [int(next(group for group in match.groups() if group)) for match in _PASSED_COUNT_RE.finditer(text)]
    unittest_passed = re.search(r'(?m)^Ran (\d+) tests?\b[^\n]*\n\s*OK\b', text)
    if unittest_passed:
        counts.append(int(unittest_passed.group(1)))
    metrics = sorted(passed - {''})[:_EVIDENCE_KEY_LIMIT - bool(counts)]
    if counts:
        metrics.append(f'{_PASS_COUNT_PREFIX}{max(counts)}')
    return metrics


def _environment_cause(text):
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        missing = _MISSING_TOOL_RE.search(line)
        if missing:
            tool = next(group for group in missing.groups() if group)
            return 'missing-tool:' + os.path.basename(tool).casefold(), line
        for family, pattern in (('no-device', _NO_DEVICE_RE), ('offline-device', _OFFLINE_DEVICE_RE)):
            if pattern.search(line):
                target = _DEVICE_TARGET_RE.search(line)
                if target:
                    name = _signature_key(next(group for group in target.groups() if group))
                    family += ':' + _DEVICE_BRANDS.get(name, name.replace(' ', '-'))
                return family, line
        env = _OTHER_ENV_RE.search(line)
        if env and (env.lastgroup != 'credentials' or not _EXCEPTION_RE.match(line)):
            detail = _signature_key(line[env.end():] or line[:env.start()])
            return env.lastgroup + (':' + detail if detail else ''), line
    return '', ''


def extract_failure_signature(result, *, status='', verdict='') -> dict:
    """Describe the actual cause and any passing checks stated in a step receipt."""
    meta = result.get('reply_meta') or {}
    reply = result.get('clean_reply') or ''
    status = str(status or step_status_and_progress(reply, meta)[0] or '').strip().lower()
    verdict = str(verdict or result.get('verdict') or meta.get('verdict') or '').strip().upper()
    text = _receipt_text(result)
    cleaned = _BENIGN_FAILURE_PHRASE_RE.sub(' ', text)
    passed = _passed_metrics(result, text)

    def signature(category, key='', label=''):
        label = next(iter(_trace_lines(label)), '')
        return {'category': category, 'key': key, 'label': label[:160], 'passed_metrics': passed}

    if verdict == 'REVISE':
        reason = result.get('verdict_reason') or next(iter(_trace_lines(reply)), '')
        return signature('review_revise', _signature_key(reason), reason)
    env_key, env_line = _environment_cause(cleaned)
    if env_key:
        return signature('env_blocked', env_key, env_line)

    test_ids = sorted({_signature_key(match.group(1) or match.group(2)) for match in _TEST_ID_RE.finditer(cleaned)})
    assertion = next((line for line in cleaned.splitlines() if _ASSERTION_RE.search(line)), '')
    if assertion or test_ids:
        # Named failures are stable across changed assertion values and source line numbers.
        key = '|'.join(test_ids[:8]) if test_ids else _signature_key(assertion)
        return signature('test_assertion', key, test_ids[0] if test_ids else assertion)

    timeout = next((line for line in cleaned.splitlines() if _TIMEOUT_RE.search(line)), '')
    if timeout:
        target = re.sub(rf'\b(?:after|for)\s+{_WAIT_DURATION_WITH_UNIT}', '', timeout, flags=re.I)
        key = _signature_key(_TIMEOUT_RE.sub('timeout', target))
        return signature('timeout', key, timeout)

    exception = _EXCEPTION_RE.search(cleaned)
    if exception:
        kind, detail = exception.groups()
        return signature('runtime_error', _signature_key(f'{kind}: {detail}'), exception.group())
    exit_code = _EXIT_CODE_RE.search(cleaned)
    if exit_code:
        return signature('runtime_error', 'exit:' + exit_code.group(1), exit_code.group())

    signal = next((line for line in _trace_lines(cleaned) if _FAILURE_SIGNAL_RE.search(line)), '')
    label = signal or (next(iter(_trace_lines(text)), '') if status in {'failed', 'blocked'} else '')
    return signature('generic_fail', '', label)


def failure_signatures_match(prev_sig, cur_sig) -> bool:
    if not prev_sig or not cur_sig or prev_sig.get('category') != cur_sig.get('category'):
        return False
    previous = prev_sig.get('key') or ''
    current = cur_sig.get('key') or ''
    if previous == current:
        return True
    if prev_sig.get('category') != 'env_blocked':
        return False
    prev_family, _, prev_target = previous.partition(':')
    cur_family, _, cur_target = current.partition(':')
    if prev_family == cur_family and prev_family in {'no-device', 'offline-device'}:
        # Generic reports can confirm a known blocker. Two named devices cannot.
        return not (prev_target and cur_target) or prev_target == cur_target
    known_families = {'no-device', 'offline-device', 'missing-tool', 'permission', 'credentials', 'quota', 'dependency'}
    if {prev_family, cur_family} & known_families and prev_family != cur_family:
        return False
    if prev_family == 'missing-tool' or not (previous and current):
        return False
    previous_words, _ = _phase_brief_tokens(prev_target or previous)
    current_words, _ = _phase_brief_tokens(cur_target or current)
    return len(previous_words & current_words) / max(1, len(previous_words | current_words)) >= 0.75


_MAX_TRACKED_ROLES = 64
_MAX_UNITS_PER_ROLE = 24
_MAX_REWORK_BUCKETS = 48
_MAX_STATE_PATHS = 40
_MAX_COMMIT_SHAS = 8
_PROBE_CONTINUATION_RE = re.compile(
    r'^(?:(?:请?(?:继续|再次|重新|仍然|仍旧|仍在|持续|接着)|(?:still|continue|keep)(?:\s+(?:to|on))?\s+)'
    r'\s*[,，:：]?\s*)+',
)


def _commit_shas(result):
    return list(dict.fromkeys(
        sha for delta in _commit_deltas(result) if isinstance(sha := delta.get('sha'), str) and sha
    ))


class ConvergenceTracker:
    """Keep independent counters for each role and work unit. Dispatch checks are read-only."""

    def __init__(self, limit, passed_acceptance_count=0, *, resume_state=None):
        self.limit = limit
        state = resume_state or {}
        self.workspace_unchanged_ops_failures = _safe_nonneg_int(state.get(
            'workspace_unchanged_ops_failures'))
        self.workspace_ops_baseline = state.get('workspace_ops_baseline')
        self.workspace_ops_trace = [self._redact_workspace_trace(entry) for entry in
                                    (state.get('workspace_ops_trace') or [])[-_STALL_TRACE_LIMIT:]]
        self.workspace_ops_last_signature = copy.deepcopy(state.get('workspace_ops_last_signature') or {})
        self.workspace_ops_external_only = state.get('workspace_ops_external_only') is True
        self.external_ops_blocker_streak = _safe_nonneg_int(state.get('external_ops_blocker_streak'))
        self.role_stall_counts = dict(state.get('role_stall_counts') or {})
        self.role_wait_stall_counts = dict(state.get('role_wait_stall_counts') or {})
        self.role_last_step = copy.deepcopy(state.get('role_last_step') or {})
        self.redundant_ops_nudge_roles = {
            str(rid) for rid in state.get('redundant_ops_nudge_roles') or () if rid
        }
        self.passed_acceptance_count = state.get('passed_acceptance_count', passed_acceptance_count)
        self.role_traces = {
            rid: list(trace[-_STALL_TRACE_LIMIT:]) for rid, trace in (state.get('role_traces') or {}).items()
        }
        self.rework_buckets = {
            key: self._copy_rework_bucket(bucket)
            for key, bucket in (state.get('rework_buckets') or {}).items()
        }
        if 'rework_buckets' not in state and any(
            state.get(key) for key in ('rework_loop_streak', 'last_revise_mention', 'rework_trace')
        ):
            self.rework_buckets['default'] = {
                'key': 'default', 'slice': None, 'files': [], 'pending_rework': True,
                'reworked_since_revise': True, 'streak': _safe_nonneg_int(state.get('rework_loop_streak')),
                'last_revise_mention': state.get('last_revise_mention', ''),
                'trace': list((state.get('rework_trace') or [])[-_STALL_TRACE_LIMIT:]),
            }
        self.unit_states = copy.deepcopy(state.get('unit_states') or {})
        self.env_blocker_states = copy.deepcopy(state.get('env_blocker_states') or {})
        self.probe_states = copy.deepcopy(state.get('probe_states') or {})
        self.implicit_ops_nudge_roles = set(state.get('implicit_ops_nudge_roles') or ())
        self._implicit_ops_nudge_candidates = set()
        if ('workspace_unchanged_ops_failures' not in state and 'unit_states' not in state
                and not any(key in state for key in ('workspace_ops_trace', 'workspace_ops_last_signature',
                    'workspace_ops_external_only', 'external_ops_blocker_streak'))):
            self.workspace_unchanged_ops_failures = max((
                self.role_stall_counts.get(rid, 0) for rid, unit in self.role_last_step.items()
                if unit.get('action_mode') == 'ops' and unit.get('had_failure')
                and not unit.get('changed_files')), default=0)

    @staticmethod
    def _copy_rework_bucket(bucket):
        snapshot = dict(bucket, files=list(bucket['files']), trace=list(bucket['trace'][-_STALL_TRACE_LIMIT:]))
        if 'review_evidence' in bucket:
            # Each role's evidence list is replaced, never mutated in place.
            snapshot['review_evidence'] = dict(bucket['review_evidence'])
        return snapshot

    @staticmethod
    def _bucket_rank(bucket):
        trace = bucket['trace']
        return bucket['streak'], _safe_nonneg_int(trace[-1].get('round')) if trace else 0

    def _strongest_rework_bucket(self, slice_label=None, scope_paths=None):
        slice_label = teams.normalize_delegate_slice(slice_label)
        files = teams.normalize_delegate_scope(scope_paths)
        return max(
            (bucket for bucket in self.rework_buckets.values()
             if self._matches_dispatch(bucket, slice_label, files)),
            key=self._bucket_rank, default={},
        )

    @property
    def rework_loop_streak(self):
        return self._strongest_rework_bucket().get('streak', 0)

    @property
    def last_revise_mention(self):
        return self._strongest_rework_bucket().get('last_revise_mention', '')

    @property
    def rework_trace(self):
        return self._strongest_rework_bucket().get('trace', [])

    @staticmethod
    def _review_range(dispatch):
        slice_label = teams.normalize_delegate_slice(dispatch.get('slice'))
        scope = teams.normalize_delegate_scope(dispatch.get('scope'))
        files = sorted(set(scope) | set(normalize_review_rel_paths(dispatch.get('reviewed_files'))))
        key = dispatch.get('review_slice_key') or review_slice_key(slice_label, scope)
        if slice_label:
            key = f'slice:{key}'
        else:
            key = review_slice_key(None, files)
        return key, slice_label, files

    @staticmethod
    def _matches_review(bucket, slice_label, files):
        if bucket['files'] and files:
            return teams.scopes_overlap(bucket['files'], files)
        if slice_label:
            return bucket['slice'] == slice_label
        return not files and bucket['key'] == 'default'

    @classmethod
    def _matches_dispatch(cls, bucket, slice_label, files):
        return (
            not (slice_label or files)
            or bucket['key'] == 'default'
            or (files and not teams.is_narrow_scope(files))
            or cls._matches_review(bucket, slice_label, files)
        )

    def _mark_reworked(self, files):
        # Absolute external paths cannot prove a write in a repo-relative scope.
        local_files = [path for path in files if teams.is_narrow_scope([path])]
        for bucket in self.rework_buckets.values():
            scope = bucket['files']
            if bucket['pending_rework'] and (
                not teams.is_narrow_scope(scope) or (local_files and teams.scopes_overlap(scope, local_files))
            ):
                bucket['reworked_since_revise'] = True

    def _unreworked_reviewers(self):
        return {
            rid for rid, step in self.role_last_step.items()
            if any(key in self.rework_buckets and not self.rework_buckets[key]['reworked_since_revise']
                   for unit in (step, *self.unit_states.get(rid, {}).values())
                   for key in unit.get('review_bucket_keys', ()))
        }

    def _observe_revise(self, dispatch, role, result, round_number, *, clean):
        key, slice_label, files = self._review_range(dispatch)
        bucket = max(
            (item for item in self.rework_buckets.values()
             if item['pending_rework'] and self._matches_review(item, slice_label, files)),
            key=lambda item: (item['slice'] == slice_label, item['key'] == key, self._bucket_rank(item)),
            default=None,
        )
        if bucket is None:
            if key in self.rework_buckets:
                key = f'{key}/{review_slice_key(None, files)}'
            bucket = self.rework_buckets[key] = {
                'key': key, 'slice': slice_label, 'files': files, 'pending_rework': False,
                'reworked_since_revise': False, 'streak': 0, 'last_revise_mention': '', 'trace': [],
            }
        progressed = not bucket['pending_rework'] or bucket['reworked_since_revise']
        if progressed:
            bucket['streak'] = bucket['streak'] + 1 if bucket['pending_rework'] else 0
            bucket['trace'].append(stall_trace_entry(round_number, role, 'fail', result))
            del bucket['trace'][:-_STALL_TRACE_LIMIT]
            bucket.update(pending_rework=True, reworked_since_revise=False, last_revise_mention=(role.get('mention') or role['id']))
            bucket.pop('review_evidence', None)
        bucket['slice'] = bucket['slice'] or slice_label
        bucket['files'] = sorted(set(bucket['files']) | set(files))[:_MAX_STATE_PATHS]

        repeat = False
        if clean:
            evidence_by_role = bucket.setdefault('review_evidence', {})
            prior = evidence_by_role.get(role['id'])
            new_evidence = step_evidence_keys(result) - set(prior or ())
            repeat = prior is not None and not new_evidence
            evidence_by_role[role['id']] = (sorted(new_evidence) + (prior or []))[:_EVIDENCE_KEY_LIMIT]
        return bucket['key'], repeat

    @staticmethod
    def _recent(mapping, limit):
        return dict(list(mapping.items())[-limit:])

    def checkpoint_state(self):
        """Preserve bounded convergence windows across budget and harness pauses."""
        bucket = self._strongest_rework_bucket()
        state = {
            'role_stall_counts': self._recent(self.role_stall_counts, _MAX_TRACKED_ROLES),
            'role_wait_stall_counts': self._recent(self.role_wait_stall_counts, _MAX_TRACKED_ROLES),
            'role_last_step': self._recent(self.role_last_step, _MAX_TRACKED_ROLES),
            'rework_buckets': self._recent(self.rework_buckets, _MAX_REWORK_BUCKETS),
            'rework_loop_streak': bucket.get('streak', 0),
            'last_revise_mention': bucket.get('last_revise_mention', ''),
            'passed_acceptance_count': self.passed_acceptance_count,
            'role_traces': self._recent(self.role_traces, _MAX_TRACKED_ROLES),
            'rework_trace': bucket.get('trace', []),
        }
        if self.workspace_unchanged_ops_failures:
            state['workspace_unchanged_ops_failures'] = self.workspace_unchanged_ops_failures
        if self.workspace_ops_baseline is not None:
            state['workspace_ops_baseline'] = self.workspace_ops_baseline
        for key in ('workspace_ops_trace', 'workspace_ops_last_signature',
                    'workspace_ops_external_only', 'external_ops_blocker_streak'):
            if value := getattr(self, key):
                state[key] = value
        if self.unit_states:
            state['unit_states'] = {
                rid: self._recent(units, _MAX_UNITS_PER_ROLE)
                for rid, units in self._recent(self.unit_states, _MAX_TRACKED_ROLES).items()
            }
        if self.env_blocker_states:
            state['env_blocker_states'] = self._recent(self.env_blocker_states, _MAX_TRACKED_ROLES)
        if self.probe_states:
            state['probe_states'] = self._recent(self.probe_states, _MAX_TRACKED_ROLES)
        if self.redundant_ops_nudge_roles:
            state['redundant_ops_nudge_roles'] = sorted(self.redundant_ops_nudge_roles)[-_MAX_TRACKED_ROLES:]
        if self.implicit_ops_nudge_roles:
            state['implicit_ops_nudge_roles'] = sorted(self.implicit_ops_nudge_roles)
        return copy.deepcopy(state)

    @staticmethod
    def _work_range(slice_label, scope_paths):
        label = teams.normalize_delegate_slice(slice_label)
        if label:
            label = teams.normalize_delegate_slice(unicodedata.normalize('NFKC', label).casefold())
        return label, sorted(teams.normalize_delegate_scope(scope_paths))[:_MAX_STATE_PATHS]

    @staticmethod
    def _same_unit(step, slice_label, scope_paths):
        previous_slice, previous_scope = ConvergenceTracker._work_range(
            step.get('slice_label'), step.get('scope_paths'),
        )
        if previous_slice and slice_label and previous_slice != slice_label:
            return False
        if previous_scope and scope_paths:
            return _unit_scopes_overlap(previous_scope, scope_paths)
        if previous_slice or slice_label:
            return previous_slice == slice_label
        return not (previous_scope or scope_paths)

    def _legacy_unit(self, rid):
        step = self.role_last_step.get(rid) or {}
        stall = self.role_stall_counts.get(rid, 0)
        wait = self.role_wait_stall_counts.get(rid, 0)
        if step or stall or wait:
            return dict(
                step, stall_count=stall, wait_stall_count=wait,
                trace=self.role_traces.get(rid, []), soft_nudged=rid in self.redundant_ops_nudge_roles,
            )
        return {}

    def _find_unit(self, rid, slice_label, scope_paths, *, dispatch=False):
        units = self.unit_states.get(rid, {})
        if dispatch and not (slice_label or scope_paths):
            last_key = self.role_last_step.get(rid, {}).get('work_unit_key')
            if last_key in units:
                return last_key, units[last_key]
        matches = ((key, unit) for key, unit in reversed(units.items())
                   if self._same_unit(unit, slice_label, scope_paths))
        if dispatch:
            match = max(matches, key=lambda item: self._dispatch_rank(item[1]), default=None)
        else:
            match = next(matches, None)
        if match is not None:
            return match

        # Before unit_states existed the most recent step was the only known work unit.
        if not units:
            legacy = self._legacy_unit(rid)
            if legacy and (self._same_unit(legacy, slice_label, scope_paths)
                           or (dispatch and not (slice_label or scope_paths))):
                legacy_label, legacy_scope = self._work_range(legacy.get('slice_label'), legacy.get('scope_paths'))
                return self._new_unit_key(legacy_label, legacy_scope, units), legacy
        return self._new_unit_key(slice_label, scope_paths, units), {}

    @staticmethod
    def _new_unit_key(slice_label, scope_paths, units):
        if not slice_label:
            return review_slice_key(None, scope_paths)
        key = f'slice:{slice_label}'
        if key in units:
            key += '/' + review_slice_key(None, scope_paths)
        return key

    def _acceptance_advanced(self, passed_acceptance_count):
        advanced = passed_acceptance_count > self.passed_acceptance_count
        self.passed_acceptance_count = passed_acceptance_count
        return advanced

    def _clear_stalls(self, *, preserve=(), clear_rework=True):
        for mapping in (self.role_stall_counts, self.role_wait_stall_counts, self.role_last_step,
                        self.unit_states, self.env_blocker_states, self.probe_states):
            for rid in mapping.keys() - preserve:
                del mapping[rid]
        self.redundant_ops_nudge_roles.intersection_update(preserve)
        if clear_rework:
            self.rework_buckets.clear()

    def reset_for_phase_transition(self, reason=''):
        """Start a new convergence window while retaining the acceptance baseline."""
        self._clear_stalls()
        self.role_traces.clear()

    def _publish_unit(self, rid, key, unit):
        # Legacy consumers still read the counters and last-step metadata for the last wave.
        unit_metadata = {
            'brief_tokens', 'brief_length', 'action_mode', 'slice_label', 'scope_paths', 'changed_files',
            'had_failure', 'evidence_keys', 'review_bucket_keys', 'was_waiting', 'progress_fingerprint',
            'has_state_mutation', 'outcome', 'commit_shas',
        }
        self.role_stall_counts[rid] = max(unit['stall_count'], self.env_blocker_states.get(rid, {}).get('streak', 0))
        if 'wait_stall_count' in unit or rid in self.role_wait_stall_counts:
            self.role_wait_stall_counts[rid] = unit.get('wait_stall_count', 0)
        self.role_last_step[rid] = {field: unit[field] for field in unit_metadata if field in unit}
        self.role_last_step[rid]['work_unit_key'] = key
        if unit.get('soft_nudged') and unit.get('action_mode') == 'ops':
            self.redundant_ops_nudge_roles.add(rid)
        else:
            self.redundant_ops_nudge_roles.discard(rid)

    def _clear_other_role_stalls(self, writes, *, preserve=()):
        # A relevant write allows the blocked work to be retried. Keep other slices
        # and role-wide environment blockers, which a source change cannot resolve.
        roles = self.role_last_step.keys() | self.role_stall_counts.keys() | self.unit_states.keys()
        for rid in roles - preserve:
            files = [path for writer, paths in writes.items() if writer != rid for path in paths]
            if not files:
                continue
            def matches(unit):
                scope = unit.get('scope_paths') or ()
                return not scope or _unit_scopes_overlap(scope, files)

            if self._clear_matching_units(rid, matches):
                self.probe_states.pop(rid, None)

    def _clear_matching_units(self, rid, matches):
        units = self.unit_states.get(rid, {})
        if units:
            for key, unit in list(units.items()):
                if matches(unit):
                    del units[key]
            if units:
                last_key = self.role_last_step.get(rid, {}).get('work_unit_key')
                key = last_key if last_key in units else next(reversed(units))
                self._publish_unit(rid, key, units[key])
                return False
        elif not matches(self._legacy_unit(rid)):
            return False
        self.unit_states.pop(rid, None)
        self.role_last_step.pop(rid, None)
        self.role_stall_counts.pop(rid, None)
        self.role_wait_stall_counts.pop(rid, None)
        self.redundant_ops_nudge_roles.discard(rid)
        return True

    def observe_coordinator_progress(self, role, result, passed_acceptance_count):
        """Record progress during coordination without counting it as a delegation wave."""
        self._observe_workspace_ops([(role, result)])
        meta = result.get('reply_meta') or {}
        if self._acceptance_advanced(passed_acceptance_count):
            self._clear_stalls()
        elif meta.get('permission_mode', role.get('permission_mode')) == 'write':
            files = _review_changed_files(result)
            if files:
                self._mark_reworked(files)
                self._clear_other_role_stalls({role['id']: files}, preserve=self._unreworked_reviewers())
            if files or _commit_deltas(result):
                self.redundant_ops_nudge_roles.discard(role['id'])

    def _round_number(self):
        return 1 + max(
            (_safe_nonneg_int(trace[-1].get('round'))
             for trace in (*self.role_traces.values(), *(bucket['trace'] for bucket in self.rework_buckets.values()))
             if trace),
            default=0,
        )

    @staticmethod
    def _append_trace(trace, entry):
        trace.append(entry)
        del trace[:-_STALL_TRACE_LIMIT]

    def observe_probe(self, role, probe_res):
        """Count comparable timeouts, including when each probe only sees one poll."""
        status = probe_res.get('status')
        progressed = status in {'matched', 'changed'} or probe_res.get('observed_change')
        if not progressed and status != 'timeout':
            return False
        rid = role['id']
        previous = self.probe_states.get(rid, {})
        phase = probe_res.get('phase') or probe_res.get('stage') or probe_res.get('label')
        phase = _PROBE_CONTINUATION_RE.sub('', ' '.join(_without_dynamic_noise(phase).casefold().split()))[:160]
        previous_phase = _PROBE_CONTINUATION_RE.sub('', previous.get('phase') or '')
        stdout = probe_res.get('stdout') or probe_res.get('progress') or ''
        output = ' '.join(_without_dynamic_noise(stdout).split())
        fingerprint = hashlib.sha256(output.encode()).hexdigest() if output else ''
        progressed = bool(progressed or (
            previous and ((phase and previous_phase and phase != previous_phase)
                          or (fingerprint and fingerprint != previous.get('fingerprint')))
        ))
        count = 0 if progressed else previous.get('stall_count', self.role_wait_stall_counts.get(rid, 0)) + 1
        entry = stall_trace_entry(
            self._round_number(), role, 'waiting' if progressed else 'wait_stall',
            {'clean_reply': ' · '.join(part for part in (str(probe_res.get('label') or ''), output[:88]) if part)},
        )
        trace = list(previous.get('trace', []))
        self._append_trace(trace, entry)
        self.probe_states[rid] = {
            'phase': phase or previous.get('phase', ''),
            'fingerprint': fingerprint or previous.get('fingerprint', ''),
            'stall_count': count, 'trace': trace,
            'soft_nudged': bool(count and previous.get('soft_nudged')),
        }
        self.role_wait_stall_counts[rid] = count
        self.role_stall_counts[rid] = count
        self._append_trace(self.role_traces.setdefault(rid, []), entry)
        return not progressed

    def _observe_step(self, role, brief, result, previous, slice_label, scope_paths,
                      round_number, *, status, progress, signature, disposition):
        meta = result.get('reply_meta') or {}
        mode = teams.normalize_action_mode(meta.get('action_mode') or role.get('action_mode'))
        writer = meta.get('permission_mode', role.get('permission_mode')) == 'write'
        files = set(normalize_review_rel_paths(step_changed_files(result, scoped=True)))
        commit_shas = _commit_shas(result)
        previous_commit_shas = previous.get('commit_shas') or []
        mutation = bool(files or _commit_deltas(result))
        phase_changed = not previous or is_distinct_phase_brief(
            previous, brief, action_mode=mode, slice_label=slice_label, scope_paths=scope_paths,
        )
        old_evidence = previous.get('evidence_keys') or []
        evidence = {item[:256] for item in step_evidence_keys(result)}
        new_evidence = evidence - set(old_evidence)
        previous_metrics = previous.get('passed_metrics') or []
        new_metrics, seen_metrics = _metric_progress(previous_metrics, signature['passed_metrics'])
        verification = _has_passing_verification(result)
        new_verification = verification and not previous.get('verified')
        previous_failure = previous.get('failure_signature')
        same_failure = failure_signatures_match(previous_failure, signature)
        if same_failure and signature['category'] == 'env_blocked' and ':' not in signature['key']:
            signature = dict(signature, key=previous_failure['key'])
        failure_streak = previous.get('same_failure_streak', 0)
        fail_count = previous.get('total_fail_count', 0)
        stall_count = previous.get('stall_count', 0)
        wait_count = previous.get('wait_stall_count', 0)
        previous_wait = bool(previous.get('was_waiting')) and not phase_changed
        progress_fp = previous.get('progress_fingerprint', '') if previous_wait else ''
        was_waiting = previous_wait
        empty_write = False

        if disposition == 'fail':
            fail_count += 1
            failure_streak = failure_streak + 1 if same_failure else 1
            partial = (
                previous_failure and not same_failure
                and (new_metrics or new_evidence or mutation)
                and fail_count < max(self.limit + 2, 5)
            )
            outcome = 'partial' if partial else 'fail'
            stall_count = 0 if partial else stall_count + 1
            wait_count = 0
        elif disposition == 'waiting':
            current_fp = external_progress_fingerprint(result, progress)
            wait_advanced = not previous_wait or mutation or bool(current_fp and current_fp != progress_fp)
            outcome = 'waiting' if wait_advanced else 'wait_stall'
            wait_count = 0 if wait_advanced else wait_count + 1
            stall_count = 0 if wait_advanced else stall_count + 1
            was_waiting = True
            progress_fp = current_fp or progress_fp
            failure_streak = 0
        else:
            positive = status == 'ok' or verification or new_evidence or new_metrics or mode not in {'', 'code'}
            empty_write = writer and not (mutation or positive)
            previous_files = set(previous.get('changed_files') or ())
            overlap_repeat = (
                writer and not phase_changed and not previous.get('had_failure')
                and files and files <= previous_files and not (set(commit_shas) - set(previous_commit_shas))
            )
            passed = disposition == 'pass' or (
                disposition != 'repeat' and not (empty_write or overlap_repeat) and (
                    mutation or new_evidence or new_metrics or new_verification or phase_changed
                    or (previous.get('had_failure') and (positive or not writer))
                )
            )
            outcome = 'pass' if passed else 'repeat'
            stall_count = 0 if passed else stall_count + 1
            failure_streak = wait_count = 0
            if passed:
                fail_count = 0
            was_waiting = False

        tokens, length = _phase_brief_tokens(brief[:12000])
        unit = {
            'brief_tokens': sorted(tokens)[:128], 'brief_length': length, 'action_mode': mode,
            'slice_label': slice_label or previous.get('slice_label'),
            'scope_paths': sorted(set(scope_paths) | set(previous.get('scope_paths') or ()))[:_MAX_STATE_PATHS],
            'changed_files': sorted(files)[:_MAX_STATE_PATHS],
            'commit_shas': list(dict.fromkeys([*commit_shas, *previous_commit_shas]))[:_MAX_COMMIT_SHAS],
            'has_state_mutation': mutation, 'had_failure': disposition == 'fail', 'outcome': outcome,
            'evidence_keys': _recent_items(new_evidence, old_evidence),
            'passed_metrics': seen_metrics, 'same_failure_streak': failure_streak,
            'total_fail_count': fail_count, 'stall_count': stall_count,
            'soft_nudged': bool(stall_count and not mutation and previous.get('soft_nudged')),
            'trace': list((previous.get('trace') or [])[-_STALL_TRACE_LIMIT:]),
        }
        if was_waiting or 'wait_stall_count' in previous:
            unit['wait_stall_count'] = wait_count
        if was_waiting:
            unit.update(was_waiting=True, progress_fingerprint=progress_fp[:240])
        if disposition == 'fail':
            unit['failure_signature'] = signature
        if verification or previous.get('verified'):
            unit['verified'] = True
        if disposition == 'fail' and mode == 'ops' and not mutation:
            unchanged = previous.get('unchanged_ops_failures', 0) if previous.get('action_mode') == 'ops' else 0
            unit['unchanged_ops_failures'] = unchanged + 1
        entry = stall_trace_entry(round_number, role, outcome, result, changed_files=files, empty_write=empty_write)
        self._append_trace(unit['trace'], entry)
        return unit

    def _observe_environment(self, rid, states):
        # Parallel reports of the same blocker are observations in one wave.
        blockers = [unit for unit in states if (unit.get('failure_signature') or {}).get('category') == 'env_blocked']
        if not blockers or any(
            not failure_signatures_match(blockers[0]['failure_signature'], unit['failure_signature'])
            for unit in blockers[1:]
        ):
            self.env_blocker_states.pop(rid, None)
            return
        signature = max((unit['failure_signature'] for unit in blockers), key=lambda sig: len(sig['key']))
        previous = self.env_blocker_states.get(rid, {})
        prior_signature = previous.get('signature')
        same = failure_signatures_match(prior_signature, signature)
        trace = list(previous.get('trace', [])) if same else []
        self._append_trace(trace, blockers[0]['trace'][-1])
        if same and ':' in prior_signature['key'] and ':' not in signature['key']:
            signature = prior_signature  # A generic report must not hide a different named device next round.
        self.env_blocker_states[rid] = {
            'signature': signature, 'streak': previous['streak'] + 1 if same else 1, 'trace': trace,
            'soft_nudged': bool(same and previous.get('soft_nudged')),
        }

    @staticmethod
    def _redact_workspace_trace(entry):
        return {key: compliance_sanitizer.redact_compliance_refs(value) if isinstance(value, str) else value
                for key, value in entry.items()}

    def reset_workspace_ops(self):
        self.workspace_unchanged_ops_failures = 0
        self.workspace_ops_baseline = None
        self.workspace_ops_trace = []
        self.workspace_ops_last_signature = {}
        self.workspace_ops_external_only = False
        self.external_ops_blocker_streak = 0
        self.implicit_ops_nudge_roles.clear()
        self._implicit_ops_nudge_candidates.clear()

    @staticmethod
    def _external_ops_failure(result, status, signature):
        meta = result.get('reply_meta') or {}
        text = _receipt_text(result)
        local_failure = signature['category'] == 'test_assertion' or re.search(
            r'\b[1-9]\d*\s+(?:failed|failures?|errors?)\b|AssertionError|'
            r'(?:测试|单测|回归|编译|构建).{0,12}(?:失败|报错|未通过)|'
            r'\b(?:build|compil(?:e|ation)|pytest|unittest|tests?).{0,20}\b(?:failed|failure|error)\b', text, re.I)
        return not local_failure and (
            status == 'blocked' or meta.get('side_effect_class', result.get('side_effect_class')) == 'external_side_effect'
            or signature['category'] in {'env_blocked', 'timeout'}
        )

    def _observe_workspace_ops(self, steps):
        """One wave is one observation; distinct external blockers are new facts."""
        if any(step_changed_files(result) or _commit_deltas(result) for _, result in steps):
            self.reset_workspace_ops()
            return
        failed = []
        for role, result in steps:
            meta = result.get('reply_meta') or {}
            if teams.normalize_action_mode(meta.get('action_mode') or role.get('action_mode')) != 'ops':
                continue
            status, _ = step_status_and_progress(result.get('clean_reply') or '', meta)
            if status in {'failed', 'blocked'} or step_has_stall_signal(result):
                signature = extract_failure_signature(result, status=status)
                external = self._external_ops_failure(
                    dict(result, side_effect_class=result.get('side_effect_class') or role.get('side_effect_class')),
                    status, signature)
                # A meaningful external fact must not collapse to the generic empty key.
                if external and signature['category'] == 'generic_fail' and signature['label'] not in {
                    '', '环境故障', '环境阻塞', '外部环境阻塞'}:
                    signature = dict(signature, key=_signature_key(signature['label']))
                signature = {key: compliance_sanitizer.redact_compliance_refs(value)
                             if isinstance(value, str) else value for key, value in signature.items()}
                failed.append((role, result, signature, external))
            elif status != 'waiting' and str(meta.get('step_status') or '').lower() not in {
                    'canceled', 'cancelled'} and not meta.get('canceled_by_coordinator'):
                self.reset_workspace_ops()
                return
        if not failed:
            return
        external_only = all(item[3] for item in failed)
        previous = self.workspace_ops_last_signature
        # A repeated blocker anywhere in a parallel wave must not be hidden by another new one.
        repeated = next((item for item in failed if failure_signatures_match(previous, item[2])), None)
        current = (repeated or next((item for item in failed if not item[3]), failed[0]))[2]
        progressive = (self.workspace_ops_external_only and external_only and previous
                       and not repeated and self.workspace_unchanged_ops_failures < 2)
        self.workspace_unchanged_ops_failures = (
            1 if progressive else self.workspace_unchanged_ops_failures + 1)
        self.external_ops_blocker_streak = (
            self.external_ops_blocker_streak + 1 if external_only else 0)
        self.workspace_ops_external_only = external_only
        self.workspace_ops_last_signature = {
            key: compliance_sanitizer.redact_compliance_refs(value) if isinstance(value, str) else value
            for key, value in current.items()}
        for role, result, _, _ in failed:
            entry = stall_trace_entry(self._round_number(), role, 'fail', result)
            self._append_trace(self.workspace_ops_trace, self._redact_workspace_trace(entry))

    def workspace_ops_blocked(self):
        return self.workspace_unchanged_ops_failures >= 2 or (
            self.workspace_ops_external_only and self.limit > 0
            and self.external_ops_blocker_streak >= max(self.limit, 4))

    def workspace_ops_reason(self):
        count = (self.external_ops_blocker_streak if self.workspace_ops_external_only
                 else self.workspace_unchanged_ops_failures)
        if self.workspace_ops_external_only:
            reason = (f'连续 {count} 轮运维/核查均遇到外部阻塞未能继续（无需改动本地代码），'
                      '已暂停等待你决定下一步怎么处理。')
            if self.workspace_ops_trace:
                reason += '最近卡在：' + self.workspace_ops_trace[-1]['summary']
        else:
            reason = (f'连续 {count} 轮验证均未通过且代码尚未修改，为避免原地空转已自动暂停；'
                      '请先修复问题，或直接回复说明外部阻塞。')
        return compliance_sanitizer.redact_compliance_refs(reason)

    def observe_wave(self, steps, passed_acceptance_count) -> bool:
        """Record completed delegation steps and report whether their wave advanced."""
        self._observe_workspace_ops([(role, result) for role, _, _, result in steps])
        acceptance_advanced = self._acceptance_advanced(passed_acceptance_count)
        if not steps:
            if acceptance_advanced:
                self._clear_stalls()
            return False
        round_number = _safe_nonneg_int(steps[0][2].get('wave_number')) or self._round_number()
        prepared = []
        writes = {}
        preserve = set()
        has_revise = False
        for role, brief, dispatch, result in steps:
            rid = role['id']
            meta = result.get('reply_meta') or {}
            reply = result.get('clean_reply') or ''
            status, progress = step_status_and_progress(reply, meta)
            verdict = str(result.get('verdict') or meta.get('verdict') or '').strip().upper()
            signature = extract_failure_signature(result, status=status, verdict=verdict)
            is_reviewer = bool(role.get('review_gate'))
            review_pass = is_reviewer and verdict == 'PASS'
            revise = is_reviewer and verdict == 'REVISE'
            clean_revise = revise and bool(reply.strip()) and not meta.get('worker_error') and status not in {'failed', 'blocked'}
            receipt_failed = step_has_stall_signal(result)
            if not reply.strip() and (step_changed_files(result) or _commit_deltas(result)):
                # A repository mutation can be observed even if the worker's reply is missing.
                receipt_failed = (
                    verdict in {'REVISE', 'FAIL', 'REJECT'}
                    or receipts_have_failure_signal([{'text': reply, 'meta': meta}])
                )
            unstructured_failure = not status and signature['category'] != 'generic_fail' and not (
                signature['category'] == 'env_blocked' and _has_passing_verification(result)
            )
            hard_failure = not (review_pass or clean_revise) and (receipt_failed or unstructured_failure)
            has_revise |= revise
            if hard_failure or status == 'waiting':
                preserve.add(rid)
            if meta.get('permission_mode', role.get('permission_mode')) == 'write':
                files = _review_changed_files(result)
                if files:
                    writes.setdefault(rid, set()).update(files)
            disposition = (
                'pass' if review_pass else 'fail' if hard_failure else 'waiting' if status == 'waiting' else ''
            )
            prepared.append((role, brief, dispatch, result, status, progress, signature, disposition, revise, clean_revise))

        if acceptance_advanced:
            self._clear_stalls(preserve=preserve)
        if writes:
            self._mark_reworked(set().union(*writes.values()))
            self._clear_other_role_stalls(writes, preserve=preserve | self._unreworked_reviewers())
        # Approvals clear matching review ranges before recording new rejections.
        approvals = []
        for role, _, dispatch, _, _, _, _, disposition, *_ in prepared:
            if role.get('review_gate') and disposition == 'pass':
                _, slice_label, files = self._review_range(dispatch)
                approvals.append(self._work_range(slice_label, files))
                for key, bucket in list(self.rework_buckets.items()):
                    if not (slice_label or files) or self._matches_review(bucket, slice_label, files):
                        del self.rework_buckets[key]
        has_hard_failure = any(item[7] == 'fail' for item in prepared)
        if approvals and not has_hard_failure:
            protected = preserve | self._unreworked_reviewers() | self.env_blocker_states.keys()
            if any(not (label or paths) for label, paths in approvals):
                self._clear_stalls(preserve=protected, clear_rework=False)
            else:
                for rid in (self.role_last_step.keys() | self.role_stall_counts.keys()) - protected:
                    self._clear_matching_units(rid, lambda unit: any(
                        self._same_unit(unit, label, paths) for label, paths in approvals
                    ))

        any_progressed = acceptance_advanced
        by_role = {}
        baselines = {}
        for role, brief, dispatch, result, status, progress, signature, disposition, revise, clean_revise in prepared:
            rid = role['id']
            scope = dispatch.get('scope') or dispatch.get('reviewed_files')
            label, paths = self._work_range(dispatch.get('slice'), scope)
            key, previous = self._find_unit(rid, label, paths)
            previous = baselines.setdefault((rid, key), previous)
            review_pass = role.get('review_gate') and disposition == 'pass'
            review_key = None
            if revise:
                review_key, repeat = self._observe_revise(dispatch, role, result, round_number, clean=clean_revise)
                if clean_revise:
                    disposition = 'repeat' if repeat else 'pass'
            elif acceptance_advanced and not disposition:
                disposition = 'pass'
            unit = self._observe_step(
                role, brief, result, previous, label, paths, round_number,
                status=status, progress=progress, signature=signature, disposition=disposition,
            )
            if clean_revise:
                unit['review_bucket_keys'] = [review_key]
            any_progressed |= unit['outcome'] in {'pass', 'partial', 'waiting'}
            trace = self.role_traces.setdefault(rid, [])
            self._append_trace(trace, unit['trace'][-1])
            if review_pass and not has_hard_failure:
                self._clear_matching_units(rid, lambda prior: self._same_unit(prior, label, paths))
                continue

            units = self.unit_states.setdefault(rid, {})
            touched = by_role.setdefault(rid, {})
            current = touched.get(key)
            # Duplicate dispatches for one unit in a wave share a baseline. Keep the
            # higher-risk receipt for the next dispatch without doubling the count.
            if current is None or self._unit_rank(unit) >= self._unit_rank(current):
                touched[key] = unit
                units.pop(key, None)
                units[key] = unit
                self.unit_states[rid] = self._recent(units, _MAX_UNITS_PER_ROLE)

        for rid, touched in by_role.items():
            self._observe_environment(rid, list(touched.values()))
            key, unit = max(reversed(touched.items()), key=lambda item: self._unit_rank(item[1]))
            if unit['outcome'] in {'pass', 'partial'}:
                self.probe_states.pop(rid, None)
            self._publish_unit(rid, key, unit)
        if acceptance_advanced:
            self.rework_buckets.clear()
        else:
            self.rework_buckets = self._recent(self.rework_buckets, _MAX_REWORK_BUCKETS)
        return not has_revise and any_progressed

    @staticmethod
    def _unit_rank(unit):
        priority = {'pass': 0, 'waiting': 0, 'partial': 1, 'repeat': 2, 'wait_stall': 3, 'fail': 4}
        return unit['stall_count'], priority[unit['outcome']]

    def _dispatch_rank(self, unit):
        failures = unit.get('total_fail_count', 0)
        return max(unit.get('stall_count', 0), failures if failures >= max(self.limit + 2, 5) else 0)

    def _intended_repair(self, unit, mode, brief, paths):
        if mode != 'code' or not unit.get('had_failure') or unit.get('action_mode') == 'code':
            return False
        cause = (unit.get('failure_signature') or {}).get('category')
        if cause in {'env_blocked', 'review_revise'} or unit.get('total_fail_count', 0) >= max(self.limit + 2, 5):
            return False
        if unit.get('action_mode') != 'ops' and cause != 'test_assertion':
            return False
        return bool(_REPAIR_BRIEF_RE.search(brief or '') or teams.is_narrow_scope(paths))

    def _dispatch_stalls(self, role, slice_label, scope_paths, action_mode, brief):
        rid = role['id']
        label, paths = self._work_range(slice_label, scope_paths)
        key, unit = self._find_unit(rid, label, paths, dispatch=True)
        mode = teams.normalize_action_mode(action_mode if action_mode is not None else role.get('action_mode'))
        role_label = f"角色「{role.get('name') or rid}」（@{role.get('mention') or rid}）"
        if not (label or paths) and rid in self.probe_states:
            probe = self.probe_states[rid]
            count = probe['stall_count']
            yield 'external_wait_stall', count, (
                f'{role_label}的探针已连续 {count} 轮等待超时且无外部进展。'
            ), probe, None
        if unit.get('wait_stall_count'):
            count = unit['wait_stall_count']
            yield 'external_wait_stall', count, (
                f'{role_label}的外部依赖连续 {count} 轮无进度变化，'
                '为避免重复巡检消耗额度已自动暂停。'
            ), unit, key
        if role.get('permission_mode') == 'write' or role.get('review_gate'):
            bucket = self._strongest_rework_bucket(slice_label, scope_paths)
            if bucket.get('streak'):
                count = bucket['streak']
                stalled_slice = bucket['slice'] or label
                scope_note = f'（分片：{stalled_slice}）' if stalled_slice else ''
                yield 'rework_loop', count, (
                    f"「编码 ↔ @{bucket['last_revise_mention']} 审查」闭环已连续 {count} 轮打回仍未收敛，"
                    '为避免反复拉锯消耗额度已自动暂停。' + scope_note
                ), bucket, None
        blocker = self.env_blocker_states.get(rid)
        if blocker:
            count = blocker['streak']
            yield 'role_stall', count, (
                f"{role_label}连续 {count} 轮遇到同一环境阻塞（{blocker['signature']['label']}），"
                '为避免重复执行已自动暂停。'
            ), blocker, None
        if self._intended_repair(unit, mode, brief, paths):
            return
        review_keys = unit.get('review_bucket_keys')
        if review_keys and not any(
            not bucket['reworked_since_revise'] and self._matches_dispatch(bucket, slice_label, paths)
            for review_key, bucket in self.rework_buckets.items() if review_key in review_keys
        ):
            return
        total = unit.get('total_fail_count', 0)
        if total >= max(self.limit + 2, 5):
            yield 'role_stall', total, f'{role_label}累计失败 {total} 次，已达到单个工作单元失败上限。', unit, key
        elif unit.get('stall_count'):
            count = unit['stall_count']
            yield 'role_stall', count, (
                f'{role_label}已连续 {count} 轮未产生实质新进展'
                '（持续失败/阻塞或重复同类任务），为避免原地空转消耗额度已自动暂停。'
            ), unit, key

    @staticmethod
    def _redundant_ops(unit):
        return (
            unit.get('action_mode') == 'ops' and unit.get('had_failure') is True
            and not (unit.get('has_state_mutation') or unit.get('changed_files'))
            and unit.get('unchanged_ops_failures', unit.get('stall_count', 0)) >= 2
            and unit.get('stall_count', 0) >= 2
        )

    def should_block_redundant_ops_retry(self, role, *, action_mode=''):
        """Hard stop after two unchanged ops failures, independent of role/slice/nudges."""
        if role['id'] in self.implicit_ops_nudge_roles:
            return False
        if action_mode == '':
            _, unit = self._find_unit(role['id'], None, [], dispatch=True)
            return role['id'] not in self.redundant_ops_nudge_roles and (
                self.workspace_ops_blocked() or self._redundant_ops(unit))
        return teams.normalize_action_mode(action_mode) == 'ops' and self.workspace_ops_blocked()

    def mark_redundant_ops_nudged(self, role_id):
        if role_id:
            self.redundant_ops_nudge_roles.add(str(role_id))
            if role_id in self._implicit_ops_nudge_candidates:
                self.implicit_ops_nudge_roles.add(str(role_id))

    def should_soft_nudge(self, role, *, action_mode=None, slice_label=None, scope_paths=None, brief=''):
        """Ask the coordinator to change strategy once before the hard pause threshold."""
        label, paths = self._work_range(slice_label, scope_paths)
        key, unit = self._find_unit(role['id'], label, paths, dispatch=True)
        mode = teams.normalize_action_mode(action_mode if action_mode is not None else role.get('action_mode'))
        progressive_external = (mode == 'ops' and self.workspace_ops_external_only
                                and self.workspace_unchanged_ops_failures == 1)
        if (mode == 'ops' and self.workspace_ops_blocked()
                and action_mode is not None):
            return {
                'stall_kind': 'role_stall', 'stall_count': (self.external_ops_blocker_streak
                    if self.workspace_ops_external_only else self.workspace_unchanged_ops_failures),
                'work_unit_key': key, 'redundant_ops_retry': True,
                'reason': self.workspace_ops_reason(), 'external_ops_blocker': self.workspace_ops_external_only,
            }
        if (action_mode is None and mode == 'ops' and self._redundant_ops(unit)
                and not progressive_external and not unit.get('soft_nudged')
                and role['id'] not in self.redundant_ops_nudge_roles):
            # Compatibility-only callers omit action_mode; runtime dispatch always supplies it.
            self._implicit_ops_nudge_candidates.add(role['id'])
            return {'stall_kind': 'role_stall', 'stall_count': unit['stall_count'],
                    'work_unit_key': key, 'redundant_ops_retry': True, 'reason': self.workspace_ops_reason()}
        stalls = tuple(item for item in self._dispatch_stalls(role, slice_label, scope_paths, mode, brief)
                       if not (progressive_external and item[0] == 'role_stall' and item[3] is unit))
        if self.limit > 0 and any(count >= self.limit for _, count, _, _, _ in stalls):
            return None
        if self.limit < 3:
            return None
        for kind, count, _, state, key in stalls:
            if count == self.limit - 1 and not state.get('soft_nudged'):
                return {
                    'stall_kind': kind, 'stall_count': count, 'work_unit_key': state.get('key', key),
                    'reason': f'同一阻塞或工作单元已连续 {count} 轮无进展，请调整工单目标、验证证据或执行策略。',
                    'has_state_mutation': bool(state.get('has_state_mutation')),
                    'failure_signature': state.get('failure_signature') or state.get('signature'),
                }
        return None

    def repeats_wave_nudge(self, role, wave_nudges, *, slice_label=None, scope_paths=None,
                           action_mode=None, brief=''):
        """Match a still-blocked dispatch to a nudge from the same coordinator wave."""
        return any(
            state.get('soft_nudged') and self.wave_nudge_key(role, kind, state.get('key', key)) in wave_nudges
            for kind, _, _, state, key in self._dispatch_stalls(role, slice_label, scope_paths, action_mode, brief)
        )

    @staticmethod
    def wave_nudge_key(role, kind, work_unit_key):
        # A review loop is shared by the writer and reviewer.
        return (None if kind == 'rework_loop' else role['id'], kind, work_unit_key)

    def mark_soft_nudged(self, role_id, *, slice_label=None, scope_paths=None, nudge=None):
        """Persist the nudge for the applicable stall episode across resume."""
        rid = str(role_id)
        label, paths = self._work_range(slice_label, scope_paths)
        key, unit = self._find_unit(rid, label, paths, dispatch=True)
        kind = nudge['stall_kind'] if nudge else None
        target = nudge['work_unit_key'] if nudge else None
        if unit and (not nudge or (target == key and kind in {'role_stall', 'external_wait_stall'})):
            unit['soft_nudged'] = True
            self.unit_states.setdefault(rid, {})[key] = unit
            self.role_last_step.setdefault(rid, {}).setdefault('work_unit_key', key)
            if self._redundant_ops(unit):
                self.redundant_ops_nudge_roles.add(rid)
                if nudge is None:
                    self.implicit_ops_nudge_roles.add(rid)
        blocker = self.env_blocker_states.get(rid)
        if (blocker and blocker['streak'] >= max(2, self.limit - 1)
                and (not nudge or (kind == 'role_stall' and target is None))):
            blocker['soft_nudged'] = True
        probe = self.probe_states.get(rid)
        if probe and not (label or paths) and (not nudge or (kind == 'external_wait_stall' and target is None)):
            probe['soft_nudged'] = True
        bucket = self._strongest_rework_bucket(slice_label, scope_paths)
        if (bucket and bucket['streak'] == self.limit - 1
                and (not nudge or (kind == 'rework_loop' and target == bucket['key']))):
            bucket['soft_nudged'] = True

    def should_pause(self, role, *, slice_label=None, scope_paths=None, action_mode=None, brief='',
                     after_soft_nudge=False):
        if self.limit <= 0:
            return None
        mode = teams.normalize_action_mode(action_mode if action_mode is not None else role.get('action_mode'))
        if mode == 'ops' and self.workspace_ops_external_only:
            if self.workspace_ops_blocked():
                return 'role_stall', self.external_ops_blocker_streak, self.workspace_ops_reason()
        progressive_external = (mode == 'ops' and self.workspace_ops_external_only
                                and self.workspace_unchanged_ops_failures == 1)
        label, paths = self._work_range(slice_label, scope_paths)
        _, unit = self._find_unit(role['id'], label, paths, dispatch=True)
        for kind, count, reason, state, key in self._dispatch_stalls(role, slice_label, scope_paths, action_mode, brief):
            if progressive_external and kind == 'role_stall' and state is unit:
                continue
            if count >= self.limit:
                return kind, count, reason
            if after_soft_nudge and count == self.limit - 1 and self.limit >= 3 and state.get('soft_nudged'):
                mode = teams.normalize_action_mode(action_mode if action_mode is not None else role.get('action_mode'))
                label, paths = self._work_range(slice_label, scope_paths)
                if key is not None and is_distinct_phase_brief(
                    state, brief, action_mode=mode, slice_label=label, scope_paths=paths,
                ):
                    continue
                return kind, count, f'已向主控反馈连续 {count} 轮无进展，主控再次派发同一工作，已自动暂停。'
        return None

    def stall_trace_for(self, role, stall_kind, *, slice_label=None, scope_paths=None):
        if stall_kind == 'role_stall' and self.workspace_ops_blocked() and self.workspace_ops_trace:
            return list(self.workspace_ops_trace)
        if stall_kind == 'rework_loop':
            return list(self._strongest_rework_bucket(slice_label, scope_paths).get('trace') or ())
        rid = role['id']
        if stall_kind == 'role_stall':
            blocker = self.env_blocker_states.get(rid, {})
            if self.limit > 0 and (
                blocker.get('streak', 0) >= self.limit
                or (blocker.get('soft_nudged') and blocker.get('streak') == self.limit - 1)
            ):
                return list(blocker.get('trace') or self.workspace_ops_trace)
            if not (slice_label or scope_paths):
                return list(self.role_traces.get(rid) or self.workspace_ops_trace)
        if stall_kind == 'external_wait_stall' and not (slice_label or scope_paths):
            probe = self.probe_states.get(rid)
            if probe and (
                probe['stall_count'] >= self.limit > 0
                or (self.limit >= 3 and probe.get('soft_nudged') and probe['stall_count'] == self.limit - 1)
            ):
                return list(probe.get('trace') or ())
        label, paths = self._work_range(slice_label, scope_paths)
        _, unit = self._find_unit(rid, label, paths, dispatch=True)
        trace = unit.get('trace') or (() if label or paths else self.role_traces.get(rid, ()))
        return list(trace or (self.workspace_ops_trace if stall_kind == 'role_stall' else ()))


def _unit_scopes_overlap(left, right):
    broad = {'.', '..', '/', '*', '**'}
    if any(path in broad or '*' in path or '?' in path or '..' in path.split('/')
           for path in (*left, *right)):
        return True
    return any(a == b or a.startswith(b + '/') or b.startswith(a + '/') for a in left for b in right)


def _recent_items(new, old):
    return (sorted(item[:256] for item in new) + list(old))[:_EVIDENCE_KEY_LIMIT]


def _metric_progress(previous, current):
    if not current:
        return False, list(previous)
    def count(metrics):
        return max(
            (int(metric[len(_PASS_COUNT_PREFIX):]) for metric in metrics
             if metric.startswith(_PASS_COUNT_PREFIX) and metric[len(_PASS_COUNT_PREFIX):].isdigit()),
            default=0,
        )
    old_count, new_count = count(previous), count(current)
    old_items = [metric for metric in previous if not metric.startswith(_PASS_COUNT_PREFIX)]
    new_items = {metric for metric in current if not metric.startswith(_PASS_COUNT_PREFIX)} - set(old_items)
    seen = _recent_items(new_items, old_items)
    if old_count or new_count:
        seen = seen[:_EVIDENCE_KEY_LIMIT - 1] + [f'{_PASS_COUNT_PREFIX}{max(old_count, new_count)}']
    return bool(new_items or new_count > old_count), seen
