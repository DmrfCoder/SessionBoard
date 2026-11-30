"""Data-driven Multi-Agent Team store, shared context ledger, and prompt handoff parser.

Zero hardcoded business roles: the engine operates purely on generic role attributes
(`mention`, `name`, `host`, `harness`, `model`, `effort`, `permission_mode`,
`can_delegate`, `review_gate`, `pause_after`, `prompt`). Built-in roles and presets
are editable starter seed data stored in `<DATA_DIR>/teams.sqlite3`.
"""
from contextlib import closing
import copy
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import threading
import time
import uuid

from tatai import paths

VALID_HOSTS = ('codex', 'claude', 'antigravity')
VALID_HARNESS = ('auto', 'app', 'cli')
VALID_PERMISSION_MODES = ('read_only', 'standard', 'write')
VALID_TEAM_MODES = ('dynamic', 'pipeline')
VALID_ARCHIVE_MODES = ('auto', 'coordinator_write', 'read_only', 'skip_context', 'slot_write')
_OPERATOR_ROLE_IDS = {'operator', 'browser', 'computer', 'ui_operator', 'runner'}

MENTION_RE = re.compile(r'^[a-zA-Z0-9_\u4e00-\u9fff-]{1,32}$')
HEX_COLOR_RE = re.compile(r'^#[0-9a-fA-F]{6}$')

TEAM_CONTEXT_OPEN = '<tower-team-context>\n'
TEAM_CONTEXT_CLOSE = '\n</tower-team-context>\n\n'
TEAM_CONTEXT_STRIP_RE = re.compile(
    r'^\s*(?:<tower-team-context>\s*.*?\s*</tower-team-context>\s*)+',
    re.DOTALL,
)
ARCHIVE_POLICY_TAG_RE = re.compile(
    r'<tower-archive-policy>\s*.*?\s*</tower-archive-policy>\s*',
    re.DOTALL | re.IGNORECASE,
)
DELEGATE_TAG_RE = re.compile(
    r'<tower-delegate\s+to=["\']?([^"\'>\s]+)["\']?\s*>(.*?)</tower-delegate>',
    re.DOTALL | re.IGNORECASE,
)
VERDICT_TAG_RE = re.compile(
    r'<tower-verdict\s+status=["\']?(PASS|REVISE)["\']?\s*>(.*?)</tower-verdict>',
    re.DOTALL | re.IGNORECASE,
)
USER_MENTION_PREFIX_RE = re.compile(r'^\s*@([a-zA-Z0-9_\u4e00-\u9fff-]{1,32})(?:[\s:：,，]+|$)(.*)$', re.DOTALL)

HOST_HARNESS_HINTS = {
    'codex': {
        'host': 'codex',
        'label': 'ChatGPT / Codex',
        'brain_strengths': '严密逻辑推演 · 边界穷举 · 对抗性方案/代码挑刺',
        'harness_strengths': '原生 Computer Use 操控桌面与网页极稳 · 终端工具链干净利落',
        'recommended_for': '方案评审、代码审查、实机界面点击验收（桌面原生通道）',
    },
    'claude': {
        'host': 'claude',
        'label': 'Claude',
        'brain_strengths': '复杂需求抽象 · 系统模块边界设计 · 工程表达清晰',
        'harness_strengths': '纯工程 CLI 局部补丁编辑最丝滑 · 指令遵循度极高',
        'recommended_for': '顶层架构方案设计、复杂命令行重构执笔',
    },
    'antigravity': {
        'host': 'antigravity',
        'label': 'Antigravity',
        'brain_strengths': '超长上下文全仓通读 · Carbon 高吞吐多文件编码 · 额度充裕',
        'harness_strengths': '支持桌面原会话直连；内置浏览器/GUI 操控偏弱，宜聚焦纯源码读写',
        'recommended_for': '全仓代码勘探、主力业务源码编写落盘',
    },
}


def default_seed_roles():
    """Editable starter role templates written once on first initialization (or reset)."""
    return [
        {
            'id': 'planner',
            'mention': 'planner',
            'name': '方案架构师',
            'color': '#d97757',
            'host': 'claude',
            'harness': 'cli',
            'model': 'opus',
            'effort': 'high',
            'permission_mode': 'read_only',
            'can_delegate': True,
            'review_gate': False,
            'pause_after': False,
            'prompt': (
                '你负责通读工程相关源码，明确需求边界、数据流、模块职责与改动影响面，'
                '产出一份结构清晰、可直接指导编码落地的技术实施方案。本阶段保持只读核查，不直接修改业务文件。'
            ),
        },
        {
            'id': 'plan-reviewer',
            'mention': 'plan-reviewer',
            'name': '方案评审官',
            'color': '#0f766e',
            'host': 'codex',
            'harness': 'cli',
            'model': '',
            'effort': 'xhigh',
            'permission_mode': 'read_only',
            'can_delegate': False,
            'review_gate': True,
            'pause_after': False,
            'prompt': (
                '你负责以对抗性视角独立审查上游技术方案：重点排查架构硬伤、并发与状态一致性风险、'
                '遗漏的边界条件、向后兼容性破坏以及过度设计。只读核查代码事实，不顺从错误假设。'
            ),
        },
        {
            'id': 'coder',
            'mention': 'coder',
            'name': '编码工程师',
            'color': '#2563eb',
            'host': 'antigravity',
            'harness': 'auto',
            'model': 'gemini-4-carbon-high',
            'effort': 'high',
            'permission_mode': 'write',
            'can_delegate': True,
            'review_gate': False,
            'pause_after': False,
            'prompt': (
                '你是源码执笔者：依据已敲定的需求或上游方案完成高质量代码编写、补充必要的单元测试，'
                '并在命令行运行构建与测试完成基础自检；若收到审查或验收打回的问题清单，逐项闭环修复。'
            ),
        },
        {
            'id': 'code-reviewer',
            'mention': 'code-reviewer',
            'name': '代码审查官',
            'color': '#7c3aed',
            'host': 'codex',
            'harness': 'cli',
            'model': '',
            'effort': 'high',
            'permission_mode': 'read_only',
            'can_delegate': False,
            'review_gate': True,
            'pause_after': False,
            'prompt': (
                '你负责独立审查工作区内的真实代码改动（可查看 git diff / git status 并运行只读测试）：'
                '严格排查逻辑漏洞、异常分支遗漏、安全与权限边界、以及潜在回归风险，不直接修改业务源码。'
            ),
        },
        {
            'id': 'verifier',
            'mention': 'verifier',
            'name': '实机验收官',
            'color': '#059669',
            'host': 'codex',
            'harness': 'app',
            'model': '',
            'effort': 'high',
            'permission_mode': 'standard',
            'can_delegate': False,
            'review_gate': True,
            'pause_after': False,
            'prompt': (
                '你负责利用桌面端 Computer Use 与终端能力对刚完成的功能做真实交互联调验收：'
                '检查服务状态、打开页面或客户端执行真实点击与表单操作、核验视觉与交互表现，如有异常给出复现步骤与证据。'
            ),
        },
        {
            'id': 'designer',
            'mention': 'designer',
            'name': '视觉与多模态',
            'color': '#db2777',
            'host': 'antigravity',
            'harness': 'auto',
            'model': 'gemini-4-neon-high',
            'effort': 'high',
            'permission_mode': 'write',
            'can_delegate': False,
            'review_gate': False,
            'pause_after': False,
            'prompt': (
                '你负责视觉设计规范、界面交互打磨及配图/图标等视觉素材生成落盘，并将产出的文件路径、尺寸与色板规范清晰告知后续角色。'
            ),
        },
    ]


def daily_dev_preset():
    """Built-in '日常开发' multi-model preset with optional toggleable Code Review role."""
    return {
        'id': 'daily-dev',
        'name': '日常开发',
        'description': (
            '日常研发主力编队：Neon 超高主控制定方案、审题验收并调度各角色；'
            'Neon 中负责编码落地；GPT 6.1 Terra 负责浏览器与电脑操作；'
            '可选开启 GPT 6.2 Sol 超高做独立代码 Review，审查意见由主控客观甄别后决定是否采纳修复。'
        ),
        'mode': 'dynamic',
        'coordinator_role': 'lead',
        'max_hops': 20,
        'max_revisions': 2,
        'roles': [
            {
                'id': 'lead',
                'mention': 'lead',
                'name': '主控架构师',
                'color': '#2563eb',
                'host': 'antigravity',
                'harness': 'auto',
                'model': 'gemini-4-neon-xhigh',
                'effort': 'xhigh',
                'permission_mode': 'write',
                'can_delegate': True,
                'review_gate': False,
                'pause_after': False,
                'enabled': True,
                'optional': False,
                'prompt': (
                    '你是本编队的总控架构师、大白话需求翻译官与责任委派员：用户只需用自然大白话描述目标，无需指定 @角色名或专业工程细节，'
                    '由你自动把用户的口语化诉求拆解并翻译成面向各专职角色的高质量可执行工单（明确目标、边界约束、输入/输出路径与验收标准），并负责整体方案制定、问题复盘与最终结果验收。\n'
                    '- 编码与修改源码任务：由你从第一性原理给出通用方案后，委派给 @coder（编码工程师）精准落地并自检；\n'
                    '- 电脑与浏览器实机操作任务（打开页面、点击交互、截图取证、端到端复验）：委派给 @operator（电脑操作员），'
                    '并在工单中明确要求将截图保存到当前工作区的 .ui-audit/ 目录并回报客观现象与文件路径，方便你直接读取截图做视觉判断；\n'
                    '- 若成员名册中包含 @reviewer（代码审查官），在编码完成后委派其做独立代码 Review；'
                    '收到审查意见后，由你客观甄别每一条问题，只采纳真实有效、值得修复的问题并交由 @coder 定向修复（不盲从误报或过度设计）；\n'
                    '- 全部修改完成后，如涉及界面或实机表现，主动再次委派 @operator 实机复验并由你亲自看新图确认达标，最后清理临时截图并向用户清晰收口汇报。'
                ),
            },
            {
                'id': 'coder',
                'mention': 'coder',
                'name': '编码工程师',
                'color': '#0f766e',
                'host': 'antigravity',
                'harness': 'auto',
                'model': 'gemini-4-neon-medium',
                'effort': 'medium',
                'permission_mode': 'write',
                'can_delegate': False,
                'review_gate': False,
                'pause_after': False,
                'enabled': True,
                'optional': False,
                'prompt': (
                    '你专注高效编码落地：严格按主控 @lead 敲定的技术方案编写或修改源码、补充必要单测，'
                    '并在本地运行构建与测试完成基础自检；收到主控甄别采纳后的返修清单时，逐项精准修复并反馈变更文件与自检结果。'
                ),
            },
            {
                'id': 'reviewer',
                'mention': 'reviewer',
                'name': '代码审查官',
                'color': '#7c3aed',
                'host': 'codex',
                'harness': 'cli',
                'model': 'gpt-6.2-sol',
                'effort': 'xhigh',
                'permission_mode': 'read_only',
                'can_delegate': False,
                'review_gate': False,
                'pause_after': False,
                'enabled': False,
                'optional': True,
                'prompt': (
                    '你负责对工作区最新代码改动做独立只读代码 Review（可查阅 git diff 与相关源码、运行只读测试）：'
                    '重点排查逻辑漏洞、边界条件、并发与状态一致性、安全与回归风险，严禁直接修改业务文件。'
                    '按严重级别清晰列出具体问题与改进建议，交回主控客观甄别并决定采纳哪些项进行修复。'
                ),
            },
            {
                'id': 'operator',
                'mention': 'operator',
                'name': '电脑操作员',
                'color': '#059669',
                'host': 'codex',
                'harness': 'app',
                'model': 'gpt-6.1-terra',
                'effort': 'medium',
                'permission_mode': 'standard',
                'can_delegate': False,
                'review_gate': False,
                'pause_after': False,
                'enabled': True,
                'optional': False,
                'prompt': (
                    '你负责所有与电脑操作相关的任务（打开与操作浏览器、点击界面、填写表单、触发桌面应用交互、'
                    '截取关键状态高清截图并保存到当前工作区目录），客观回报操作步骤、实际现象与截图文件路径，不直接修改业务源码。'
                ),
            },
        ],
    }


def default_seed_presets():
    """Editable starter team presets built from starter roles."""
    by_id = {r['id']: copy.deepcopy(r) for r in default_seed_roles()}
    arch_plan_rev = dict(by_id['plan-reviewer'], pause_after=True)
    return [
        daily_dev_preset(),
        {
            'id': 'fast-dev',
            'name': '日常快研组 · Carbon 编码 + GPT 审查',
            'description': '日常开发与修 Bug 主力：Antigravity Carbon 负责高吞吐编码，自动交由 Codex GPT 独立审查真实代码改动并闭环返修。',
            'mode': 'pipeline',
            'coordinator_role': 'coder',
            'max_hops': 6,
            'max_revisions': 2,
            'roles': [copy.deepcopy(by_id['coder']), copy.deepcopy(by_id['code-reviewer'])],
        },
        {
            'id': 'ui-cua-loop',
            'name': '实机交互闭环组 · Carbon 写代码 + GPT 实机验收',
            'description': '扬长避短：Carbon 专注纯源码编写落盘，随后交由 Codex 桌面端 Computer Use 做真实界面点击与交互验收，绕开脆弱内置浏览器。',
            'mode': 'pipeline',
            'coordinator_role': 'coder',
            'max_hops': 6,
            'max_revisions': 2,
            'roles': [copy.deepcopy(by_id['coder']), copy.deepcopy(by_id['verifier'])],
        },
        {
            'id': 'arch-full',
            'name': '重装架构攻坚组 · 方案双审 + 编码双审',
            'description': '复杂核心需求 SOP：Claude 出方案 → GPT 挑刺定稿（暂停等你确认）→ Carbon 编码落地 → GPT 审查代码变更。',
            'mode': 'pipeline',
            'coordinator_role': 'planner',
            'max_hops': 8,
            'max_revisions': 2,
            'roles': [
                copy.deepcopy(by_id['planner']),
                arch_plan_rev,
                copy.deepcopy(by_id['coder']),
                copy.deepcopy(by_id['code-reviewer']),
            ],
        },
        {
            'id': 'smart-hub',
            'name': '智能主控协同组 · 按需动态派单',
            'description': '由主控角色根据每次问题复杂度动态决定自己处理，还是按需委派视觉、实机验收或代码审查角色协同。',
            'mode': 'dynamic',
            'coordinator_role': 'coder',
            'max_hops': 6,
            'max_revisions': 2,
            'roles': [
                copy.deepcopy(by_id['coder']),
                copy.deepcopy(by_id['designer']),
                copy.deepcopy(by_id['verifier']),
                copy.deepcopy(by_id['code-reviewer']),
            ],
        },
    ]


_SCHEMA = '''
CREATE TABLE IF NOT EXISTS team_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS team_roles (
    role_id TEXT PRIMARY KEY,
    spec_json TEXT NOT NULL,
    sort_order INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS team_presets (
    preset_id TEXT PRIMARY KEY,
    spec_json TEXT NOT NULL,
    sort_order INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS team_sessions (
    root_session_id TEXT PRIMARY KEY,
    config_json TEXT NOT NULL,
    state_json TEXT NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS team_workers (
    root_session_id TEXT NOT NULL,
    role_id TEXT NOT NULL,
    worker_session_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    native_session_id TEXT,
    cursor_seq INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (root_session_id, role_id)
);
CREATE INDEX IF NOT EXISTS idx_team_workers_sid ON team_workers(worker_session_id);
CREATE TABLE IF NOT EXISTS team_ledger (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    root_session_id TEXT NOT NULL,
    entry_kind TEXT NOT NULL,
    role_id TEXT,
    text TEXT NOT NULL DEFAULT '',
    meta_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_team_ledger_root_seq ON team_ledger(root_session_id, seq);
'''

_lock = threading.RLock()
_runtime_cache = {
    'db_path': None,
    'mtime_ns': None,
    'team_ids': set(),
    'hidden_workers': {},  # worker_sid -> root_sid
}


def _db_file(data_dir=None):
    base = Path(data_dir) if data_dir is not None else paths.DATA_DIR
    return base / 'teams.sqlite3'


def _open_db(data_dir=None, *, write=False):
    db_path = _db_file(data_dir)
    if not write and not db_path.is_file():
        return None
    db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        st = os.lstat(str(db_path))
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise PermissionError('unsafe teams.sqlite3 path')
    except FileNotFoundError:
        pass
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    if write:
        try:
            os.chmod(str(db_path), 0o600)
        except OSError:
            pass
        conn.execute('PRAGMA journal_mode=WAL')
        conn.executescript(_SCHEMA)
    else:
        conn.execute('PRAGMA query_only=ON')
    return conn


def _invalidate_cache():
    with _lock:
        _runtime_cache['mtime_ns'] = None


def _refresh_cache(data_dir=None):
    db_path = _db_file(data_dir)
    with _lock:
        if not db_path.is_file():
            _runtime_cache.update(db_path=str(db_path), mtime_ns=-1, team_ids=set(), hidden_workers={})
            return
        try:
            mtime_ns = db_path.stat().st_mtime_ns
        except OSError:
            return
        if _runtime_cache['db_path'] == str(db_path) and _runtime_cache['mtime_ns'] == mtime_ns:
            return
        conn = _open_db(data_dir, write=False)
        if conn is None:
            return
        try:
            team_ids = {r['root_session_id'] for r in conn.execute('SELECT root_session_id FROM team_sessions')}
            hidden = {
                r['worker_session_id']: r['root_session_id']
                for r in conn.execute('SELECT root_session_id, worker_session_id FROM team_workers')
                if r['worker_session_id'] and r['worker_session_id'] != r['root_session_id']
            }
        except sqlite3.Error:
            team_ids, hidden = set(), {}
        finally:
            conn.close()
        _runtime_cache.update(db_path=str(db_path), mtime_ns=mtime_ns, team_ids=team_ids, hidden_workers=hidden)


def ensure_seeded(data_dir=None):
    with _lock:
        conn = _open_db(data_dir, write=True)
        try:
            row = conn.execute("SELECT value FROM team_meta WHERE key='seed_v1'").fetchone()
            daily_row = conn.execute("SELECT value FROM team_meta WHERE key='seed_daily_dev_v2'").fetchone()
            if row and daily_row:
                return
            now = time.time()
            with conn:
                if not row:
                    for idx, role in enumerate(default_seed_roles()):
                        clean = validate_role_spec(role)
                        conn.execute(
                            'INSERT OR REPLACE INTO team_roles(role_id, spec_json, sort_order, updated_at) VALUES(?,?,?,?)',
                            (clean['id'], json.dumps(clean, ensure_ascii=False), idx, now),
                        )
                    for idx, preset in enumerate(default_seed_presets()):
                        clean = validate_team_config(preset)
                        conn.execute(
                            'INSERT OR REPLACE INTO team_presets(preset_id, spec_json, sort_order, updated_at) VALUES(?,?,?,?)',
                            (clean['id'], json.dumps(clean, ensure_ascii=False), idx, now),
                        )
                    conn.execute("INSERT OR REPLACE INTO team_meta(key, value) VALUES('seed_v1', '1')")
                    conn.execute("INSERT OR REPLACE INTO team_meta(key, value) VALUES('seed_daily_dev_v1', '1')")
                    conn.execute("INSERT OR REPLACE INTO team_meta(key, value) VALUES('seed_daily_dev_v2', '1')")
                elif not daily_row:
                    existing_daily = conn.execute(
                        "SELECT spec_json FROM team_presets WHERE preset_id='daily-dev'"
                    ).fetchone()
                    clean_daily = validate_team_config(daily_dev_preset())
                    if not existing_daily:
                        conn.execute(
                            'INSERT OR REPLACE INTO team_presets(preset_id, spec_json, sort_order, updated_at) VALUES(?,?,?,?)',
                            (clean_daily['id'], json.dumps(clean_daily, ensure_ascii=False), -1, now),
                        )
                    else:
                        try:
                            cur_daily = json.loads(existing_daily['spec_json'])
                            cur_lead = next((r for r in (cur_daily.get('roles') or []) if r.get('id') == 'lead'), None)
                            if cur_lead and '你是本编队的总控与验收负责人' in (cur_lead.get('prompt') or ''):
                                cur_lead['prompt'] = clean_daily['roles'][0]['prompt']
                                conn.execute(
                                    'UPDATE team_presets SET spec_json=?, updated_at=? WHERE preset_id=?',
                                    (json.dumps(cur_daily, ensure_ascii=False), now, 'daily-dev'),
                                )
                        except (ValueError, KeyError, TypeError):
                            pass
                    conn.execute("INSERT OR REPLACE INTO team_meta(key, value) VALUES('seed_daily_dev_v1', '1')")
                    conn.execute("INSERT OR REPLACE INTO team_meta(key, value) VALUES('seed_daily_dev_v2', '1')")
        finally:
            conn.close()
        _invalidate_cache()


def reset_seed_catalog(data_dir=None):
    with _lock:
        conn = _open_db(data_dir, write=True)
        try:
            now = time.time()
            with conn:
                conn.execute('DELETE FROM team_roles')
                conn.execute('DELETE FROM team_presets')
                for idx, role in enumerate(default_seed_roles()):
                    clean = validate_role_spec(role)
                    conn.execute(
                        'INSERT INTO team_roles(role_id, spec_json, sort_order, updated_at) VALUES(?,?,?,?)',
                        (clean['id'], json.dumps(clean, ensure_ascii=False), idx, now),
                    )
                for idx, preset in enumerate(default_seed_presets()):
                    clean = validate_team_config(preset)
                    conn.execute(
                        'INSERT INTO team_presets(preset_id, spec_json, sort_order, updated_at) VALUES(?,?,?,?)',
                        (clean['id'], json.dumps(clean, ensure_ascii=False), idx, now),
                    )
                conn.execute("INSERT OR REPLACE INTO team_meta(key, value) VALUES('seed_v1', '1')")
        finally:
            conn.close()
        _invalidate_cache()
    return load_catalog(data_dir)


def validate_role_spec(raw):
    if not isinstance(raw, dict):
        raise ValueError('角色配置格式不正确')
    mention = str(raw.get('mention') or raw.get('id') or '').strip().lstrip('@')
    if not mention or not MENTION_RE.fullmatch(mention):
        raise ValueError('角色 @标识需为 1–32 位字母、数字、中文、下划线或连字符')
    role_id = str(raw.get('id') or mention).strip()
    if not MENTION_RE.fullmatch(role_id):
        role_id = mention
    name = str(raw.get('name') or mention).strip()[:40]
    if not name:
        raise ValueError('请填写角色名称')
    host = str(raw.get('host') or 'codex').strip().lower()
    if host not in VALID_HOSTS:
        raise ValueError(f'不支持的宿主：{host}')
    harness = str(raw.get('harness') or 'auto').strip().lower()
    if harness not in VALID_HARNESS:
        harness = 'auto'
    model = str(raw.get('model') or '').strip()[:120]
    effort = str(raw.get('effort') or '').strip().lower()[:24]
    permission_mode = str(raw.get('permission_mode') or 'write').strip().lower()
    if permission_mode not in VALID_PERMISSION_MODES:
        permission_mode = 'write'
    archive_mode = str(raw.get('archive_mode') or 'auto').strip().lower()
    if archive_mode not in VALID_ARCHIVE_MODES:
        archive_mode = 'auto'
    color = str(raw.get('color') or '#2563eb').strip()
    if not HEX_COLOR_RE.fullmatch(color):
        color = '#2563eb'
    prompt = str(raw.get('prompt') or '').strip()[:6000]
    return {
        'id': role_id,
        'mention': mention,
        'name': name,
        'color': color,
        'host': host,
        'harness': harness,
        'model': model,
        'effort': effort,
        'permission_mode': permission_mode,
        'archive_mode': archive_mode,
        'can_delegate': bool(raw.get('can_delegate', False)),
        'review_gate': bool(raw.get('review_gate', False)),
        'pause_after': bool(raw.get('pause_after', False)),
        'enabled': bool(raw.get('enabled', True)),
        'optional': bool(raw.get('optional', False)),
        'prompt': prompt,
    }


def resolve_role_archive_mode(team_config, role_spec, *, is_coordinator=False, is_root_worker=False):
    """Resolve effective Problem Archive policy mode for a team role."""
    role = role_spec if isinstance(role_spec, dict) else {}
    explicit = str(role.get('archive_mode') or '').strip().lower()
    if explicit in VALID_ARCHIVE_MODES and explicit != 'auto':
        return explicit
    team_mode = str((team_config or {}).get('mode') or 'dynamic').strip().lower()
    if is_root_worker or (team_mode != 'pipeline' and is_coordinator):
        return 'coordinator_write'
    role_id = str(role.get('id') or '').strip().lower()
    mention = str(role.get('mention') or '').strip().lstrip('@').lower()
    name = str(role.get('name') or '')
    if (
        role_id in _OPERATOR_ROLE_IDS
        or mention in _OPERATOR_ROLE_IDS
        or any(tok in name for tok in ('操作员', '电脑操作', '浏览器操作'))
    ):
        return 'skip_context'
    return 'read_only'


def active_roles(team_config):
    """Return roles currently enabled for execution in `team_config` (falling back to all if none enabled)."""
    roles = (team_config or {}).get('roles') or []
    enabled = [r for r in roles if r.get('enabled', True)]
    return enabled or list(roles)


def validate_team_config(raw):
    if not isinstance(raw, dict):
        raise ValueError('编队配置格式不正确')
    preset_id = str(raw.get('id') or raw.get('preset_id') or uuid.uuid4().hex[:12]).strip()[:64]
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', preset_id):
        preset_id = uuid.uuid4().hex[:12]
    name = str(raw.get('name') or '自定义协同编队').strip()[:80]
    description = str(raw.get('description') or '').strip()[:400]
    mode = str(raw.get('mode') or 'dynamic').strip().lower()
    if mode not in VALID_TEAM_MODES:
        mode = 'dynamic'
    raw_roles = raw.get('roles')
    if not isinstance(raw_roles, list) or len(raw_roles) < 1 or len(raw_roles) > 12:
        raise ValueError('每个协同编队需包含 1–12 个角色')
    roles = []
    seen_mentions = set()
    seen_ids = set()
    for index, item in enumerate(raw_roles):
        clean_role = validate_role_spec(item)
        base_mention = clean_role['mention'].lower()
        if base_mention in seen_mentions:
            clean_role['mention'] = f"{clean_role['mention']}-{index + 1}"
        seen_mentions.add(clean_role['mention'].lower())
        if clean_role['id'] in seen_ids:
            clean_role['id'] = f"{clean_role['id']}-{index + 1}"
        seen_ids.add(clean_role['id'])
        roles.append(clean_role)
    if not any(r.get('enabled', True) for r in roles):
        roles[0]['enabled'] = True
    enabled_roles = [r for r in roles if r.get('enabled', True)]
    coord = str(raw.get('coordinator_role') or '').strip().lstrip('@')
    valid_mentions = {r['mention']: r['mention'] for r in enabled_roles}
    valid_ids = {r['id']: r['mention'] for r in enabled_roles}
    if coord in valid_mentions:
        coordinator_role = valid_mentions[coord]
    elif coord in valid_ids:
        coordinator_role = valid_ids[coord]
    else:
        delegator = next((r['mention'] for r in enabled_roles if r.get('can_delegate')), None)
        coordinator_role = delegator or enabled_roles[0]['mention']
    try:
        max_hops = max(1, min(40, int(raw.get('max_hops', 12))))
    except (TypeError, ValueError):
        max_hops = 12
    try:
        max_revisions = max(0, min(5, int(raw.get('max_revisions', 2))))
    except (TypeError, ValueError):
        max_revisions = 2
    return {
        'id': preset_id,
        'name': name,
        'description': description,
        'mode': mode,
        'coordinator_role': coordinator_role,
        'max_hops': max_hops,
        'max_revisions': max_revisions,
        'roles': roles,
    }


def load_catalog(data_dir=None):
    ensure_seeded(data_dir)
    with _lock:
        conn = _open_db(data_dir, write=False)
        presets, roles = [], []
        if conn is not None:
            try:
                for row in conn.execute('SELECT spec_json FROM team_presets ORDER BY sort_order ASC, updated_at ASC'):
                    try:
                        presets.append(json.loads(row['spec_json']))
                    except json.JSONDecodeError:
                        continue
                for row in conn.execute('SELECT spec_json FROM team_roles ORDER BY sort_order ASC, updated_at ASC'):
                    try:
                        roles.append(json.loads(row['spec_json']))
                    except json.JSONDecodeError:
                        continue
            finally:
                conn.close()
    return {
        'presets': presets,
        'roles': roles,
        'host_hints': HOST_HARNESS_HINTS,
    }


def save_catalog(payload, data_dir=None):
    if not isinstance(payload, dict):
        raise ValueError('无效请求')
    if payload.get('action') == 'reset_defaults':
        return reset_seed_catalog(data_dir)
    ensure_seeded(data_dir)
    new_presets = payload.get('presets')
    new_roles = payload.get('roles')
    if new_presets is None and new_roles is None:
        raise ValueError('未提供需要保存的编队或角色列表')
    validated_presets = None
    validated_roles = None
    if new_presets is not None:
        if not isinstance(new_presets, list) or len(new_presets) > 50:
            raise ValueError('编队模板数量超出限制')
        validated_presets = [validate_team_config(item) for item in new_presets]
    if new_roles is not None:
        if not isinstance(new_roles, list) or len(new_roles) > 80:
            raise ValueError('角色模板数量超出限制')
        validated_roles = [validate_role_spec(item) for item in new_roles]
    with _lock:
        conn = _open_db(data_dir, write=True)
        try:
            now = time.time()
            with conn:
                if validated_presets is not None:
                    conn.execute('DELETE FROM team_presets')
                    for idx, p in enumerate(validated_presets):
                        conn.execute(
                            'INSERT INTO team_presets(preset_id, spec_json, sort_order, updated_at) VALUES(?,?,?,?)',
                            (p['id'], json.dumps(p, ensure_ascii=False), idx, now),
                        )
                if validated_roles is not None:
                    conn.execute('DELETE FROM team_roles')
                    for idx, r in enumerate(validated_roles):
                        conn.execute(
                            'INSERT INTO team_roles(role_id, spec_json, sort_order, updated_at) VALUES(?,?,?,?)',
                            (r['id'], json.dumps(r, ensure_ascii=False), idx, now),
                        )
        finally:
            conn.close()
        _invalidate_cache()
    return load_catalog(data_dir)


# ----- Active Team Sessions & Shared Context Ledger ----------------------------------------------------------

def is_team_session(session_id, data_dir=None):
    if not isinstance(session_id, str) or not session_id:
        return False
    _refresh_cache(data_dir)
    with _lock:
        return session_id in _runtime_cache['team_ids']


def all_hidden_worker_session_ids(data_dir=None):
    _refresh_cache(data_dir)
    with _lock:
        return set(_runtime_cache['hidden_workers'].keys())


def list_team_session_ids(data_dir=None):
    _refresh_cache(data_dir)
    with _lock:
        return list(_runtime_cache['team_ids'])


def root_for_worker_session(worker_sid, data_dir=None):
    if not isinstance(worker_sid, str) or not worker_sid:
        return None
    _refresh_cache(data_dir)
    with _lock:
        return _runtime_cache['hidden_workers'].get(worker_sid)


def get_team_session(root_session_id, data_dir=None):
    if not isinstance(root_session_id, str) or not root_session_id:
        return None
    with _lock:
        conn = _open_db(data_dir, write=False)
        if conn is None:
            return None
        try:
            row = conn.execute(
                'SELECT config_json, state_json, updated_at FROM team_sessions WHERE root_session_id=?',
                (root_session_id,),
            ).fetchone()
            if not row:
                return None
            workers = {}
            for w in conn.execute(
                'SELECT role_id, worker_session_id, provider, native_session_id, cursor_seq FROM team_workers WHERE root_session_id=?',
                (root_session_id,),
            ):
                workers[w['role_id']] = dict(w)
            return {
                'root_session_id': root_session_id,
                'config': json.loads(row['config_json']),
                'state': json.loads(row['state_json']),
                'workers': workers,
                'updated_at': row['updated_at'],
            }
        except (sqlite3.Error, json.JSONDecodeError):
            return None
        finally:
            conn.close()


def public_session_info(root_session_id, data_dir=None):
    info = get_team_session(root_session_id, data_dir=data_dir)
    if not info:
        return None
    cfg = info['config']
    st = info['state']
    roles = cfg.get('roles') or []
    active_role_id = st.get('active_role_id')
    active_role = next((r for r in roles if r['id'] == active_role_id or r['mention'] == active_role_id), None)
    return {
        'enabled': True,
        'preset_id': cfg.get('id'),
        'name': cfg.get('name'),
        'mode': cfg.get('mode', 'dynamic'),
        'coordinator_role': cfg.get('coordinator_role'),
        'max_hops': cfg.get('max_hops', 6),
        'max_revisions': cfg.get('max_revisions', 2),
        'status': st.get('status', 'idle'),
        'active_role_id': active_role_id,
        'active_role_name': active_role['name'] if active_role else None,
        'active_role_host': active_role['host'] if active_role else None,
        'active_harness': st.get('active_harness'),
        'active_task_brief': st.get('active_task_brief'),
        'active_worker_sid': st.get('active_worker_sid'),
        'stage_index': st.get('stage_index'),
        'total_stages': st.get('total_stages'),
        'revision_count': st.get('revision_count', 0),
        'hop_count': st.get('hop_count', 0),
        'checkpoint': st.get('checkpoint'),
        'last_error': st.get('last_error'),
        'hosts': list(dict.fromkeys(r['host'] for r in active_roles(cfg))),
        'roles': [
            {
                'id': r['id'],
                'mention': r['mention'],
                'name': r['name'],
                'color': r['color'],
                'host': r['host'],
                'harness': r['harness'],
                'model': r['model'],
                'effort': r['effort'],
                'permission_mode': r['permission_mode'],
                'archive_mode': r.get('archive_mode') if r.get('archive_mode') in VALID_ARCHIVE_MODES else 'auto',
                'can_delegate': r['can_delegate'],
                'review_gate': r['review_gate'],
                'pause_after': r['pause_after'],
                'enabled': r.get('enabled', True),
                'optional': r.get('optional', False),
                'prompt': r.get('prompt', ''),
                'bound_worker_sid': (info['workers'].get(r['id']) or {}).get('worker_session_id'),
            }
            for r in roles
        ],
    }


def enable_team_session(
    root_session_id,
    team_config,
    *,
    baseline_messages=None,
    bind_role_id=None,
    bind_worker_sid=None,
    bind_provider=None,
    bind_native_id=None,
    data_dir=None,
):
    """Create or upgrade `root_session_id` into a Multi-Agent Team Session."""
    clean_cfg = validate_team_config(team_config)
    now = time.time()
    with _lock:
        conn = _open_db(data_dir, write=True)
        try:
            existing = conn.execute(
                'SELECT state_json FROM team_sessions WHERE root_session_id=?',
                (root_session_id,),
            ).fetchone()
            state = json.loads(existing['state_json']) if existing else {
                'status': 'idle',
                'active_role_id': None,
                'active_worker_sid': None,
                'stage_index': 0,
                'total_stages': len(clean_cfg['roles']),
                'hop_count': 0,
                'revision_count': 0,
                'checkpoint': None,
                'last_error': None,
            }
            state['total_stages'] = len(clean_cfg['roles'])
            with conn:
                conn.execute(
                    'INSERT OR REPLACE INTO team_sessions(root_session_id, config_json, state_json, updated_at) VALUES(?,?,?,?)',
                    (root_session_id, json.dumps(clean_cfg, ensure_ascii=False), json.dumps(state, ensure_ascii=False), now),
                )
                last_seq = 0
                if baseline_messages and not existing:
                    target_role = None
                    if bind_role_id:
                        target_role = next((r for r in clean_cfg['roles'] if r['id'] == bind_role_id or r['mention'] == bind_role_id), None)
                    if target_role is None and bind_provider:
                        target_role = next((r for r in clean_cfg['roles'] if r['host'] == bind_provider), None)
                    if target_role is None:
                        target_role = clean_cfg['roles'][0]
                    for msg in baseline_messages:
                        if not isinstance(msg, dict):
                            continue
                        m_role = msg.get('role')
                        m_text = (msg.get('text') or '').strip()
                        if m_role == 'user' and m_text:
                            cur = conn.execute(
                                'INSERT INTO team_ledger(root_session_id, entry_kind, role_id, text, meta_json, created_at) VALUES(?,?,?,?,?,?)',
                                (root_session_id, 'user', None, m_text, '{}', now),
                            )
                            last_seq = cur.lastrowid
                        elif m_role == 'assistant' and m_text and msg.get('phase', 'final_answer') == 'final_answer':
                            meta = {
                                'role_name': target_role['name'],
                                'mention': target_role['mention'],
                                'color': target_role['color'],
                                'host': bind_provider or target_role['host'],
                                'harness': target_role['harness'],
                                'model': target_role['model'],
                                'imported_baseline': True,
                            }
                            cur = conn.execute(
                                'INSERT INTO team_ledger(root_session_id, entry_kind, role_id, text, meta_json, created_at) VALUES(?,?,?,?,?,?)',
                                (root_session_id, 'role_reply', target_role['id'], m_text, json.dumps(meta, ensure_ascii=False), now),
                            )
                            last_seq = cur.lastrowid
                    if bind_worker_sid and bind_provider:
                        conn.execute(
                            '''INSERT OR REPLACE INTO team_workers(
                                root_session_id, role_id, worker_session_id, provider, native_session_id, cursor_seq, created_at, updated_at
                            ) VALUES(?,?,?,?,?,?,?,?)''',
                            (root_session_id, target_role['id'], bind_worker_sid, bind_provider, bind_native_id, last_seq, now, now),
                        )
        finally:
            conn.close()
        _invalidate_cache()
    return public_session_info(root_session_id, data_dir=data_dir)


def update_team_session_config(root_session_id, team_config, data_dir=None):
    clean_cfg = validate_team_config(team_config)
    now = time.time()
    with _lock:
        conn = _open_db(data_dir, write=True)
        try:
            row = conn.execute(
                'SELECT state_json FROM team_sessions WHERE root_session_id=?',
                (root_session_id,),
            ).fetchone()
            if not row:
                raise KeyError(root_session_id)
            state = json.loads(row['state_json'])
            state['total_stages'] = len(clean_cfg['roles'])
            with conn:
                conn.execute(
                    'UPDATE team_sessions SET config_json=?, state_json=?, updated_at=? WHERE root_session_id=?',
                    (json.dumps(clean_cfg, ensure_ascii=False), json.dumps(state, ensure_ascii=False), now, root_session_id),
                )
        finally:
            conn.close()
        _invalidate_cache()
    return public_session_info(root_session_id, data_dir=data_dir)


def update_team_state(root_session_id, data_dir=None, **updates):
    now = time.time()
    with _lock:
        conn = _open_db(data_dir, write=True)
        try:
            row = conn.execute(
                'SELECT state_json FROM team_sessions WHERE root_session_id=?',
                (root_session_id,),
            ).fetchone()
            if not row:
                return None
            state = json.loads(row['state_json'])
            state.update(updates)
            with conn:
                conn.execute(
                    'UPDATE team_sessions SET state_json=?, updated_at=? WHERE root_session_id=?',
                    (json.dumps(state, ensure_ascii=False), now, root_session_id),
                )
            return state
        finally:
            conn.close()


def disable_team_session(root_session_id, data_dir=None):
    """Exit multi-agent mode for `root_session_id` and revert to single-model session."""
    if not root_session_id:
        return False
    with _lock:
        conn = _open_db(data_dir, write=True)
        try:
            with conn:
                cur = conn.execute('DELETE FROM team_sessions WHERE root_session_id=?', (root_session_id,))
                changed = cur.rowcount > 0
            if changed:
                _refresh_cache_locked(conn)
            return changed
        finally:
            conn.close()


def bind_worker_session(root_session_id, role_id, worker_session_id, provider, native_session_id=None, cursor_seq=0, data_dir=None):
    now = time.time()
    with _lock:
        conn = _open_db(data_dir, write=True)
        try:
            existing = conn.execute(
                'SELECT cursor_seq, created_at FROM team_workers WHERE root_session_id=? AND role_id=?',
                (root_session_id, role_id),
            ).fetchone()
            keep_cursor = max(existing['cursor_seq'], cursor_seq) if existing else cursor_seq
            created_at = existing['created_at'] if existing else now
            with conn:
                conn.execute(
                    '''INSERT OR REPLACE INTO team_workers(
                        root_session_id, role_id, worker_session_id, provider, native_session_id, cursor_seq, created_at, updated_at
                    ) VALUES(?,?,?,?,?,?,?,?)''',
                    (root_session_id, role_id, worker_session_id, provider, native_session_id, keep_cursor, created_at, now),
                )
        finally:
            conn.close()
        _invalidate_cache()


def advance_worker_cursor(root_session_id, role_id, cursor_seq, data_dir=None):
    now = time.time()
    with _lock:
        conn = _open_db(data_dir, write=True)
        try:
            with conn:
                conn.execute(
                    'UPDATE team_workers SET cursor_seq=MAX(cursor_seq, ?), updated_at=? WHERE root_session_id=? AND role_id=?',
                    (int(cursor_seq), now, root_session_id, role_id),
                )
        finally:
            conn.close()


def append_ledger_entry(root_session_id, entry_kind, text='', *, role_id=None, meta=None, data_dir=None):
    now = time.time()
    meta_json = json.dumps(meta or {}, ensure_ascii=False)
    with _lock:
        conn = _open_db(data_dir, write=True)
        try:
            with conn:
                cur = conn.execute(
                    'INSERT INTO team_ledger(root_session_id, entry_kind, role_id, text, meta_json, created_at) VALUES(?,?,?,?,?,?)',
                    (root_session_id, entry_kind, role_id, text or '', meta_json, now),
                )
                conn.execute('UPDATE team_sessions SET updated_at=? WHERE root_session_id=?', (now, root_session_id))
                return cur.lastrowid
        finally:
            conn.close()


def list_ledger_entries(root_session_id, *, after_seq=0, data_dir=None):
    with _lock:
        conn = _open_db(data_dir, write=False)
        if conn is None:
            return []
        try:
            rows = conn.execute(
                'SELECT seq, entry_kind, role_id, text, meta_json, created_at FROM team_ledger WHERE root_session_id=? AND seq>? ORDER BY seq ASC',
                (root_session_id, int(after_seq)),
            ).fetchall()
            out = []
            for r in rows:
                try:
                    meta = json.loads(r['meta_json'] or '{}')
                except json.JSONDecodeError:
                    meta = {}
                out.append({
                    'seq': r['seq'],
                    'entry_kind': r['entry_kind'],
                    'role_id': r['role_id'],
                    'text': r['text'],
                    'meta': meta,
                    'created_at': r['created_at'],
                })
            return out
        finally:
            conn.close()


def ledger_stamp(root_session_id, data_dir=None):
    with _lock:
        conn = _open_db(data_dir, write=False)
        if conn is None:
            return 'team:0'
        try:
            row = conn.execute(
                'SELECT COALESCE(MAX(seq), 0) AS max_seq, COUNT(*) AS cnt FROM team_ledger WHERE root_session_id=?',
                (root_session_id,),
            ).fetchone()
            srow = conn.execute(
                'SELECT updated_at, state_json FROM team_sessions WHERE root_session_id=?',
                (root_session_id,),
            ).fetchone()
            st_part = srow['state_json'] if srow else ''
            return f"team:{row['max_seq']}:{row['cnt']}:{hash(st_part) & 0xffff:04x}"
        except sqlite3.Error:
            return 'team:0'
        finally:
            conn.close()


# ----- Context Sync Builder & Protocol Parsers ---------------------------------------------------------------

def strip_team_envelopes(text):
    if not isinstance(text, str) or not text:
        return ''
    cleaned = TEAM_CONTEXT_STRIP_RE.sub('', text)
    return cleaned.strip()


def clean_display_reply(text):
    """Strip internal `<tower-team-context>` while keeping human-readable reply clean."""
    if not isinstance(text, str):
        return ''
    s = strip_team_envelopes(text)
    s = ARCHIVE_POLICY_TAG_RE.sub('', s)
    s = DELEGATE_TAG_RE.sub('', s)
    s = VERDICT_TAG_RE.sub(lambda m: f"\n\n> **评审结论（{m.group(1).upper()}）**：{m.group(2).strip()}", s)
    return s.strip()


def parse_delegations(text, roles):
    """Extract `[(target_role_dict, task_brief), ...]` from `<tower-delegate to="...">` blocks."""
    if not isinstance(text, str) or '<tower-delegate' not in text.lower():
        return []
    by_key = {}
    for r in roles or []:
        by_key[r['mention'].lower()] = r
        by_key[r['id'].lower()] = r
        by_key[r['name'].lower()] = r
    delegations = []
    for match in DELEGATE_TAG_RE.finditer(text):
        raw_target = match.group(1).strip().lstrip('@').lower()
        brief = match.group(2).strip()
        target = by_key.get(raw_target)
        if target and brief:
            delegations.append((target, brief))
    return delegations


def parse_verdict(text):
    """Return `('PASS' | 'REVISE', reason_str)` from `<tower-verdict>` or explicit verdict wording."""
    if not isinstance(text, str) or not text.strip():
        return ('PASS', '')
    matches = list(VERDICT_TAG_RE.finditer(text))
    if matches:
        last = matches[-1]
        return (last.group(1).upper(), last.group(2).strip())
    tail = text[-1000:]
    explicit = re.search(
        r'(?:评审结论|验收结论|审查结论|最终结论|结论|Verdict)\s*[：:]\s*\*?\*?\s*(PASS|REVISE|FAIL|REJECT|通过|不通过|未通过|打回|需返修)\b',
        tail,
        re.IGNORECASE,
    )
    if explicit:
        tok = explicit.group(1).upper()
        if tok in {'REVISE', 'FAIL', 'REJECT', '不通过', '未通过', '打回', '需返修'}:
            return ('REVISE', text.strip()[-1500:])
        return ('PASS', '')
    has_fail_cue = bool(re.search(
        r'(?:验收不通过|评审不通过|未通过验收|打回返修|需要返修|需打回|存在(?:严重|阻塞|P0)[^。\n]{0,16}(?:问题|缺陷)|暂不通过|未能通过)',
        tail,
        re.IGNORECASE,
    ))
    has_pass_cue = bool(re.search(
        r'(?:验收通过|评审通过|审查通过|全部通过|已通过验收|\bPASS\b)',
        tail,
        re.IGNORECASE,
    ))
    if has_fail_cue and not has_pass_cue:
        return ('REVISE', text.strip()[-1500:])
    return ('PASS', '')


_HOST_ALIASES = {
    'codex': ('gpt', 'chatgpt', 'codex', 'openai'),
    'antigravity': ('gemini', 'antigravity', 'agy', 'carbon', 'neon'),
    'claude': ('claude', 'opus', 'sonnet', 'haiku', 'fable'),
}
_ORDERED_ITEM_RE = re.compile(r'^\s*(?:(\d+)\s*[\.、\)）]|[\(（](\d+)[\)）]|([①②③④⑤⑥⑦⑧⑨])|[-*•]\s+)(.*)$')
_NEGATED_INTRO_RE = re.compile(r'^\s*(?:我不希望|不要让|别让|不要只|不是让).*[:：]\s*$')


def _role_match_patterns(roles):
    """Build unambiguous regex patterns mapping natural-language tokens (e.g. gpt/gemini/claude/@mention) to roles."""
    host_counts = {}
    for r in roles or []:
        h = r.get('host') or ''
        host_counts[h] = host_counts.get(h, 0) + 1
    patterns = []
    for r in roles or []:
        tokens = set()
        for field in (r.get('mention'), r.get('id'), r.get('name')):
            tok = str(field or '').strip().lstrip('@')
            if tok:
                tokens.add(tok)
        host = r.get('host') or ''
        if host_counts.get(host, 0) == 1:
            for alias in _HOST_ALIASES.get(host, ()):
                tokens.add(alias)
        model_low = str(r.get('model') or '').lower()
        for alias in _HOST_ALIASES.get(host, ()):
            if alias in model_low and sum(1 for other in roles if alias in str(other.get('model') or '').lower()) == 1:
                tokens.add(alias)
        regexes = []
        for tok in sorted(tokens, key=len, reverse=True):
            if re.fullmatch(r'[A-Za-z0-9_-]+', tok):
                regexes.append(re.compile(r'(?<![A-Za-z0-9_])@?' + re.escape(tok) + r'(?![A-Za-z0-9_])', re.IGNORECASE))
            else:
                regexes.append(re.compile(r'@?' + re.escape(tok), re.IGNORECASE))
        patterns.append((r, regexes))
    return patterns


def _match_roles_in_text(text, role_patterns):
    """Return list of matched roles sorted by their earliest appearance position in `text`."""
    hits = []
    for role, regexes in role_patterns:
        earliest = None
        for rx in regexes:
            m = rx.search(text)
            if m and (earliest is None or m.start() < earliest):
                earliest = m.start()
        if earliest is not None:
            hits.append((earliest, role))
    hits.sort(key=lambda pair: pair[0])
    return [role for _, role in hits]


def parse_prompt_role_assignments(prompt, roles):
    """Parse user-specified multi-model division of labor & natural execution order from a prompt.

    Returns a dict:
      - `user_goal`: cleaned original prompt text
      - `role_mandates`: `{role_id: combined_mandate_text}`
      - `stage_plan`: list of dicts `{'role_id': ..., 'review_gate': bool, 'phase_label': str}` (or empty if default)
      - `custom_plan`: True when the prompt specifies explicit multi-role division/ordering
    """
    clean = (prompt or '').strip()
    if not clean or not roles or len(roles) < 2:
        return {'user_goal': clean, 'role_mandates': {}, 'stage_plan': [], 'custom_plan': False}

    role_patterns = _role_match_patterns(roles)
    lines = [ln.strip() for ln in clean.splitlines() if ln.strip()]
    role_mandates_lists = {}
    ordered_steps = []
    saw_numbered_or_list = False
    after_colon_intro = False

    for ln in lines:
        if _NEGATED_INTRO_RE.match(ln):
            after_colon_intro = True
            continue
        if ln.endswith(('：', ':')) and len(ln) <= 80:
            after_colon_intro = True
            continue
        m_item = _ORDERED_ITEM_RE.match(ln)
        is_list_item = bool(m_item)
        body = (m_item.group(4) if m_item else ln).strip()
        if is_list_item:
            saw_numbered_or_list = True
        matched = _match_roles_in_text(body, role_patterns)
        if not matched:
            continue
        # Only treat single-role directives (or explicit list items) as role mandates;
        # skip closing meta sentences like "你们两个互相配合完成优化和验收" (no specific role alias).
        if len(matched) == 1:
            target = matched[0]
            role_mandates_lists.setdefault(target['id'], []).append(body)
            if is_list_item or after_colon_intro:
                if not ordered_steps or ordered_steps[-1] != target['id']:
                    ordered_steps.append(target['id'])
        elif is_list_item and len(matched) >= 2:
            # Explicit list item mentioning primary role first (e.g. "1. 让gpt审查gemini写的代码")
            target = matched[0]
            role_mandates_lists.setdefault(target['id'], []).append(body)
            if not ordered_steps or ordered_steps[-1] != target['id']:
                ordered_steps.append(target['id'])

    # Also handle single-line sequential phrasing like "先让GPT实机审查，再让Gemini制定通用方案优化"
    if not ordered_steps and len(lines) == 1:
        seq_parts = re.split(r'[，,；;。]+(?=\s*(?:然后|再|接着|随后|最后|并让|再由|由))', clean)
        if len(seq_parts) >= 2:
            for part in seq_parts:
                matched = _match_roles_in_text(part, role_patterns)
                if len(matched) == 1:
                    rid = matched[0]['id']
                    role_mandates_lists.setdefault(rid, []).append(part.strip())
                    if not ordered_steps or ordered_steps[-1] != rid:
                        ordered_steps.append(rid)

    role_mandates = {rid: '\n'.join(items) for rid, items in role_mandates_lists.items() if items}
    if not role_mandates:
        return {'user_goal': clean, 'role_mandates': {}, 'stage_plan': [], 'custom_plan': False}

    role_by_id = {r['id']: r for r in roles}
    default_ids = [r['id'] for r in roles]
    stage_plan = []
    unique_ordered = list(dict.fromkeys(ordered_steps))
    has_custom_order = len(unique_ordered) >= 2 and unique_ordered != default_ids[:len(unique_ordered)]

    if len(unique_ordered) >= 2:
        for idx, rid in enumerate(ordered_steps):
            r = role_by_id[rid]
            is_gate = bool(r.get('review_gate')) and idx > 0
            label = '实机审查 / 问题发现' if (idx == 0 and r.get('review_gate')) else ('验收门禁' if is_gate else '方案与实现')
            stage_plan.append({'role_id': rid, 'review_gate': is_gate, 'phase_label': label})
        # If the user placed a review/verifier role FIRST (discovery) and an implementer role LAST
        # (optimization/fix), close the collaboration loop by appending a final verification gate stage!
        last_role = role_by_id[stage_plan[-1]['role_id']]
        if not last_role.get('review_gate'):
            lead_verifier = next(
                (role_by_id[rid] for rid in unique_ordered if role_by_id[rid].get('review_gate')),
                None,
            )
            if lead_verifier is not None:
                stage_plan.append({
                    'role_id': lead_verifier['id'],
                    'review_gate': True,
                    'phase_label': '复验闭环门禁',
                })
    else:
        for idx, r in enumerate(roles):
            is_gate = bool(r.get('review_gate')) and idx > 0
            stage_plan.append({
                'role_id': r['id'],
                'review_gate': is_gate,
                'phase_label': '验收门禁' if is_gate else '',
            })

    return {
        'user_goal': clean,
        'role_mandates': role_mandates,
        'stage_plan': stage_plan,
        'custom_plan': bool(role_mandates) and (has_custom_order or saw_numbered_or_list or len(role_mandates) >= 2),
    }


def parse_user_mention(prompt, roles):
    """If user prompt starts with `@mention` or `@角色名`, return `(role_dict, stripped_prompt)`."""
    if not isinstance(prompt, str):
        return (None, '')
    m = USER_MENTION_PREFIX_RE.match(prompt)
    if not m:
        return (None, prompt.strip())
    token = m.group(1).strip().lower()
    rest = m.group(2).strip()
    for r in roles or []:
        if token in {r['mention'].lower(), r['id'].lower(), r['name'].lower()}:
            return (r, rest or prompt.strip())
    return (None, prompt.strip())


MAX_DELTA_CHARS = 14000


def _summarize_delta_entries(entries, exclude_role_id=None, max_chars=MAX_DELTA_CHARS):
    formatted = []
    for e in entries:
        kind = e['entry_kind']
        if kind in {'handoff', 'plan'}:
            continue
        if kind == 'user':
            snippet = e['text'].strip()
            if len(snippet) > 1800:
                snippet = snippet[:1800] + '…'
            formatted.append(f"[#{e['seq']} 用户]：{snippet}")
        elif kind == 'role_reply':
            if exclude_role_id and e['role_id'] == exclude_role_id:
                continue
            meta = e.get('meta') or {}
            rname = meta.get('role_name') or e['role_id'] or '协作者'
            rmodel = meta.get('model') or meta.get('host') or ''
            snippet = clean_display_reply(e['text'])
            if len(snippet) > 2400:
                snippet = snippet[:2400] + '…（完整产物请直接在本地工作区目录查看）'
            files = meta.get('changed_files') or []
            file_note = f"\n  变更/产出文件：{', '.join(files[:20])}" if files else ''
            formatted.append(f"[#{e['seq']} @{meta.get('mention') or e['role_id']} {rname} ({rmodel})]：\n{snippet}{file_note}")
    if not formatted:
        return ''
    if not max_chars or max_chars <= 0:
        return '\n\n'.join(formatted)
    kept = []
    total = 0
    for block in reversed(formatted):
        block_len = len(block) + 2
        if kept and len(kept) >= 2 and (total + block_len) > max_chars:
            break
        kept.append(block)
        total += block_len
    kept.reverse()
    omitted = len(formatted) - len(kept)
    if omitted > 0:
        kept.insert(0, f"（已省略更早的 {omitted} 条历史对话以控制上下文预算；完整细节请直接查阅工作区文件）")
    return '\n\n'.join(kept)


def build_worker_prompt_with_delta(
    root_session_id,
    team_config,
    role_spec,
    instruction_text,
    *,
    cursor_seq=0,
    allow_delegation=False,
    expect_verdict=False,
    user_goal='',
    role_mandates=None,
    phase_label='',
    harness=None,
    is_coordinator=False,
    is_root_worker=False,
    data_dir=None,
):
    """Assemble the hidden `<tower-team-context>` delta block + current task instruction."""
    roles = active_roles(team_config)
    other_roles = [r for r in roles if r['id'] != role_spec['id']]
    roster_lines = [
        f"- @{r['mention']}（{r['name']} · {HOST_HARNESS_HINTS.get(r['host'], {}).get('label', r['host'])}"
        + (f" / {r['model']}" if r.get('model') else '')
        + f"）：{(r.get('prompt') or '')[:90]}"
        for r in roles
    ]
    unseen = list_ledger_entries(root_session_id, after_seq=cursor_seq, data_dir=data_dir)
    delta_block = _summarize_delta_entries(unseen, exclude_role_id=role_spec['id'] if cursor_seq > 0 else None)

    effective_harness = str(harness or role_spec.get('harness') or 'auto').strip().lower() or 'auto'
    archive_mode = resolve_role_archive_mode(
        team_config,
        role_spec,
        is_coordinator=is_coordinator,
        is_root_worker=is_root_worker,
    )
    policy_payload = {
        'v': 1,
        'root_session_id': str(root_session_id or ''),
        'role_id': str(role_spec.get('id') or ''),
        'role_mention': str(role_spec.get('mention') or ''),
        'role_name': str(role_spec.get('name') or ''),
        'team_mode': str((team_config or {}).get('mode') or 'dynamic'),
        'is_coordinator': bool(is_coordinator),
        'harness': effective_harness,
        'host': str(role_spec.get('host') or ''),
        'model': str(role_spec.get('model') or ''),
        'archive_mode': archive_mode,
    }
    policy_json = (
        json.dumps(policy_payload, ensure_ascii=False, separators=(',', ':'))
        .replace('\u2028', '\\u2028')
        .replace('\u2029', '\\u2029')
    )
    policy_tag = f'<tower-archive-policy>{policy_json}</tower-archive-policy>'

    parts = [
        policy_tag,
        f"协同编队：{team_config.get('name', '多 Agent 协同')}（模式：{'固定顺序流水线' if team_config.get('mode') == 'pipeline' else '智能主控动态协同'}）",
        f"你的当前身份：{role_spec['name']} (@{role_spec['mention']})" + (f" · 当前阶段：{phase_label}" if phase_label else ''),
    ]
    clean_goal = (user_goal or '').strip()
    if clean_goal:
        parts.append(f"本轮用户原始总目标（最高优先级）：\n{clean_goal[:2400]}")
    mandates = role_mandates if isinstance(role_mandates, dict) else {}
    my_mandate = (mandates.get(role_spec['id']) or '').strip()
    if my_mandate:
        parts.append(
            f"用户本轮为你明确指定的分工定位（请严格按此执行，优先于默认模板说明）：\n{my_mandate}"
        )
    other_mandate_lines = []
    for r in other_roles:
        om = (mandates.get(r['id']) or '').strip()
        if om:
            other_mandate_lines.append(f"- @{r['mention']}（{r['name']}）：{om}")
    if other_mandate_lines:
        parts.append(
            "其他协作成员在本轮的分工定位（请尊重边界，与对方配合而非越权替代）：\n" + '\n'.join(other_mandate_lines)
        )
    if role_spec.get('prompt'):
        parts.append(f"你的默认角色职责（基线参考）：{role_spec['prompt']}")
    if role_spec.get('permission_mode') == 'read_only':
        parts.append("权限边界：当前角色处于【只读核查】模式，请仅读取分析文件与输出方案/评审结论，严禁修改、新建或删除业务代码文件。")
    if archive_mode == 'coordinator_write' and effective_harness != 'cli':
        parts.append(
            "协同执行约束：你当前由 Tower 多模型编排器作为主控角色自动驱动。"
            "如收到外部多阶段交付工作流选型提示，一律按独立直通执行（direct / 不进入外部多阶段交付工作流）处理，"
            "严禁发起工作流选型或无关的开场问卷（如询问“进入哪种工作流”）、严禁调用 sleep 阻塞等待；"
            "但若问题档案插件针对当前尚未绑定的顶层任务明确请求一次问题档案绑定确认，允许完成该次一次性绑定确认后再继续统筹执行。"
        )
    else:
        if archive_mode == 'skip_context':
            archive_note = "问题档案上下文由档案插件自动静默管理（当前角色为 skip_context，自动跳过问题档案注入，无需也不要自行绑定或写入档案）。"
        elif archive_mode == 'read_only':
            archive_note = "问题档案上下文由档案插件自动静默管理（当前角色为 read_only，自动只读继承主控会话问题档案，无需也不要弹窗绑定或独立写回档案）。"
        elif archive_mode == 'slot_write':
            archive_note = "问题档案上下文由档案插件自动静默管理（当前角色为 slot_write，由系统按槽位静默维护，无需弹窗确认）。"
        else:
            archive_note = "问题档案上下文由档案插件自动静默管理（当前为非交互 CLI 通道，严禁弹窗或等待人工确认）。"
        parts.append(
            "协同执行约束：你当前由 Tower 多模型编排器自动驱动，并非人工新开会话入口。"
            "如收到任何外部插件或钩子的会话路由/工作流选型提示，一律按独立直通执行（direct / 不进入外部工作流）处理，"
            "严禁发起工作流选型或开场问卷（如询问“进入哪种工作流”）、严禁弹窗或调用 request_user_input_async、严禁 sleep 阻塞等待人工响应。"
            + archive_note
            + "请直接聚焦本轮分工职责完成检查/实现并给出明确结论。"
        )
    if roster_lines:
        parts.append("当前编队成员名册：\n" + '\n'.join(roster_lines))
    if delta_block:
        parts.append("自你上次发言以来的共享上下文增量（所有角色共享同一本地工作区目录，可直接按路径读取最新文件）：\n" + delta_block)

    if allow_delegation and other_roles:
        valid_mentions = ', '.join(f"@{r['mention']}" for r in other_roles)
        parts.append(
            "主控拆解与委派协议（你是团队的意图翻译官与责任委派员）：\n"
            "1. 用户可能用口语化大白话下达需求（未必写了 @角色名、文件路径或验收步骤），请你先理解用户真实目标，"
            "将其抽象并翻译成面向对应专职角色（可选：" + valid_mentions + "）的清晰、可直接执行的专业工单（写明目标、范围、约束、工作区落盘路径及验收标准）。\n"
            "2. 需要调用专职角色时，在回复末尾输出如下标签（可输出一个或多个），系统会自动执行并将结果回传给你继续统筹：\n"
            "<tower-delegate to=\"角色标识\">写明交给该角色的具体任务目标、输入条件、约束与期望产出路径</tower-delegate>\n"
            "3. 若涉及页面实机审查或截图，请在派单中要求对方把截图保存在当前工作区目录（如 .ui-audit/）并返回路径，以便你直接读取图片做视觉判断；"
            "若修改完成后需要复验，请主动再派单复验确认达标后再做最终汇报。\n"
            "4. 若无需继续委派且全部任务已验收收口，直接给出面向用户的完整结论，不要输出 <tower-delegate> 标签。"
        )
    if expect_verdict:
        parts.append(
            "评审门禁协议：请在完成核查后，必须在回复最末尾附上结构化结论标签（二选一，不可省略）：\n"
            "- 若质量达标可通过：<tower-verdict status=\"PASS\">简要通过说明</tower-verdict>\n"
            "- 若存在必须修复的实质缺陷需打回上一棒返修：<tower-verdict status=\"REVISE\">逐条列出必须修复的具体问题与位置</tower-verdict>"
        )

    header = TEAM_CONTEXT_OPEN + '\n\n'.join(parts) + TEAM_CONTEXT_CLOSE
    return header + instruction_text.strip(), (unseen[-1]['seq'] if unseen else cursor_seq)


def consume_worker_delta_for_desktop_hook(worker_session_id, data_dir=None):
    """When the user speaks directly inside a Desktop App window bound to a team worker,
    inject any unseen cross-host ledger entries and advance that worker's cursor."""
    root_sid = root_for_worker_session(worker_session_id, data_dir=data_dir)
    if not root_sid and is_team_session(worker_session_id, data_dir=data_dir):
        root_sid = worker_session_id
    if not root_sid:
        return None
    info = get_team_session(root_sid, data_dir=data_dir)
    if not info:
        return None
    matched_role_id, worker_row = next(
        ((rid, w) for rid, w in info['workers'].items() if w.get('worker_session_id') == worker_session_id),
        (None, None),
    )
    if not matched_role_id or not worker_row:
        return None
    unseen = list_ledger_entries(root_sid, after_seq=worker_row.get('cursor_seq', 0), data_dir=data_dir)
    delta_text = _summarize_delta_entries(unseen, exclude_role_id=matched_role_id)
    if unseen:
        advance_worker_cursor(root_sid, matched_role_id, unseen[-1]['seq'], data_dir=data_dir)
    if not delta_text:
        return None
    msg = (
        f"【Tower 多 Agent 协同增量同步（编队：{info['config'].get('name', '')}）】\n"
        f"以下是在你上次执行后，其他客户端角色完成的最新进展：\n\n{delta_text}"
    )
    return {
        'system_message': msg,
        'user_markdown': '> 已同步 Tower 多 Agent 编队最新跨端上下文',
    }
