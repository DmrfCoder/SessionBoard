"""Data-driven Multi-Agent Team store, shared context ledger, and prompt handoff parser.

Zero hardcoded business roles: the engine operates purely on generic role attributes
(`mention`, `name`, `host`, `harness`, `model`, `effort`, `permission_mode`,
`can_delegate`, `review_gate`, `pause_after`, `prompt`). Built-in roles and presets
are editable starter seed data stored in `<DATA_DIR>/teams.sqlite3`.
"""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Mapping
from contextlib import closing, contextmanager, nullcontext
import copy
import hashlib
from itertools import chain
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import threading
import time
from types import MappingProxyType
import unicodedata
import uuid

from tatai import paths
from tatai.core import goal_ledger, prompts
from tatai.core.probe_wait import probe_limits
from tatai.storage.conn_pool import acquire_connection, close_pooled_connections
from tatai.storage.wal_keeper import (
    discard_stale_wal_keeper,
    ensure_wal_keeper,
    harden_db_permissions,
    is_schema_initialized,
    mark_schema_initialized,
)


def effort_change_preserves_prefix_cache(host: str, model: str = '') -> bool:
    """Declare channels whose effort changes preserve an existing prefix cache."""
    host = (host or '').strip().lower()
    model = (model or '').strip().lower()
    if '/' in model and model.split('/', 1)[0] not in {'openai', 'codex'}:
        return False
    if host in {'claude', 'antigravity'} or any(
        family in model for family in ('gemini', 'claude', 'deepseek', 'qwen', 'kimi', 'glm')
    ):
        return False
    model_name = model.rsplit('/', 1)[-1]
    return host == 'codex' or model_name.startswith(('gpt-', 'o1', 'o3', 'o4', 'codex'))


def channel_prompt_cache_ttl_secs(host: str, model: str = '') -> float:
    """Return the shared prompt-cache lifetime for the effective channel."""
    host = (host or '').strip().lower()
    model = (model or '').strip().lower()
    if '/' in model and 'gemini' in model:
        return 540.0
    if host == 'antigravity' and '/' not in model:
        return 1080.0
    if host == 'claude' or 'claude' in model:
        return 300.0
    return 600.0


AUTO_RESUME_CHECKPOINT_KINDS = frozenset({'service_restart', 'desktop_question_resume'})


def is_auto_resume_checkpoint(checkpoint) -> bool:
    """Whether a checkpoint is a transient system pause that resumes automatically."""
    return isinstance(checkpoint, dict) and checkpoint.get('kind') in AUTO_RESUME_CHECKPOINT_KINDS


def checkpoint_requires_human(checkpoint) -> bool:
    """Preserve legacy/manual checkpoints while excluding automatic recovery pauses."""
    return bool(checkpoint) and not is_auto_resume_checkpoint(checkpoint)


VALID_HOSTS = ('codex', 'claude', 'antigravity')
VALID_HARNESS = ('auto', 'app', 'cli')
VALID_PERMISSION_MODES = ('read_only', 'standard', 'write')
VALID_TEAM_MODES = ('dynamic', 'pipeline')
VALID_STICKY_ROLE_SOURCES = ('user_mention', 'proposal', 'auto_escalation', 'steward_handoff')
COMPACT_PROMPT_RULES_VERSION = '8'
COMPACT_VISUAL_RULES_VERSION = '1'
_COMPACT_SCHEDULE_WATCH_RULE = (
    '定时/巡检用 tower-schedule 回传 job_id，禁自建 launchd/crontab；超过 3 分钟长作业先用 '
    'tower-schedule watch 注册，再通过结构化等待工具提交 watch_id 让出回合。'
)
OUTER_COMPACT_RULES_CHAR_BUDGET = 750
_COMPACT_PROPOSAL_SELF_CHECK_RULE = (
    '方案自筛：逐条剔除未实测前提、硬截断、关键词硬判、无证据降思考档等降质凑数项，写明边界退路；'
    '纯事实问答/进度/科普（无建议解法）末尾单行附 <tower-no-proposal/> 免审。'
)
_COMPACT_FRONTLINE_BOUNDARY_RULE = (
    '独立首接：纯提问只答禁擅改；非高危且 ≤4 生产文件/≤2 子系统可常规单线查证→改码→自测→收口；'
    '预估超界、跨端多机闭环、大批量真机/远程实测或复杂方案，在改码或长耗时执行前带齐一手证据升级总控，禁先硬扛再撞线移交；'
    '重度只读查证/长耗时远程运维可直接派低阶并发取证，原生子代理默认关闭。'
)
_COMPACT_DESIGN_CONFIRM_RULE = (
    '方案边界：纯提问先答禁擅改；已授权任务自主拍板直推验收，禁反复确认；仅明令先审、物理前提或永久不可逆破坏暂停。'
)
_COMPACT_COORD_GOVERNANCE_RULE = (
    '梯队红线：第一性原理治本禁补丁掩盖；常规单测/小改/运维交低阶；摸底合并为 1–2 次批量只读，大范围派低阶并发；'
    '跨 ≥2 独立边界或 >4 核心文件拆 2–3 个轻重均衡小片并发，契约前置字段省略与匹配边界；'
    '纯编码优先派充裕额度可写角色、同角色多槽并发，避占稀缺额度首接；无活跃 <tower-spec> 时编码工单显式附 verify_cmd；'
    '看必要一手源码定盘、划可独立验收块并给合龙集成命令；契约锁定由引擎默认交领班收尾，超界/连败/P0-P1 回升。部署、浏览器与真机验收凭专职回执收口。'
)
_COMPACT_REVIEW_FOCUS_RULE = (
    '审查收敛：仅锚定差异包与工单边界，禁读无关大文件或外部技能文档；复审只验上轮阻塞项是否闭合严禁发散；PASS 极简确认，REVISE 只列实锤阻塞项。'
)
_COMPACT_WORKER_VERIFY_LOG_RULE = (
    '验证与日志：同类读查与改码合并批量完成，避免单文件碎步多轮往返；按工单档位最小跑测（禁小改跑全量）；'
    '测试用摘要参数，长日志与真机 logcat 先写临时文件再抽关键片段。'
    '工单已承载用户授权，契约与文件边界内跑定向测试→修错/补断言→复跑全绿，禁二次确认。'
    'archive_mode=read_only 仅限制问题档案，不禁止授权改码。'
)
_COMPACT_OPERATOR_FALLBACK_RULE = (
    '执行与浏览器：工单已承载用户授权，范围内桌面/浏览器/终端操作直接闭环，禁二次索要确认或复读口令；Web 优先内置浏览器，异常降级临时目录无头浏览器截图落盘。'
)
_COMPACT_NON_INTERACTIVE_WORKFLOW_RULE = (
    '直通边界：由编排驱动，外部工作流一律直通，禁问卷、弹窗与 sleep 空等。'
)


def compact_static_rules_for_role(role_spec, *, rules_injected, is_coordinator=False,
                                  is_first_line=False, is_review_step=False, action='', design_confirm_mode=False,
                                  interactive_binding=False):
    """Outer model judgement rules only; task evidence and editable roles stay separate."""
    if not rules_injected:
        return []
    rules = []
    if is_coordinator and is_first_line:
        rules.append(_COMPACT_FRONTLINE_BOUNDARY_RULE)
    elif is_coordinator:
        if not design_confirm_mode:
            rules.append(_COMPACT_DESIGN_CONFIRM_RULE)
        rules.append(_COMPACT_COORD_GOVERNANCE_RULE)
        rules.append(_COMPACT_PROPOSAL_SELF_CHECK_RULE)
    if is_review_step:
        rules.append(_COMPACT_REVIEW_FOCUS_RULE)
    role_id = base_role_id(role_spec.get('id') or '')
    if not is_coordinator and not is_review_step and (action in ('code', 'ops') or role_id == 'qa'):
        rules.append(_COMPACT_WORKER_VERIFY_LOG_RULE)
    if role_id == 'operator':
        rules.append(_COMPACT_OPERATOR_FALLBACK_RULE)
    if not interactive_binding:
        rules.append(_COMPACT_NON_INTERACTIVE_WORKFLOW_RULE)
    return rules


VALID_ARCHIVE_MODES = ('auto', 'coordinator_write', 'read_only', 'skip_context', 'slot_write')
VALID_SESSION_POLICIES = ('auto', 'reuse', 'fresh')
VALID_ROLE_LEVELS = ('', '1-2', '2-1', '2-2', '3-1')
DEFAULT_TEAM_CATALOG_PATH = Path(__file__).resolve().with_name('default_team_catalog.json')
DEFAULT_STAGE_BUDGET_MINUTES = 90
DEFAULT_STAGE_BUDGET_UNCACHED_TOKENS = 10_000_000
_LEGACY_STAGE_BUDGET_UNCACHED_TOKENS = 3_500_000
_OPERATOR_ROLE_IDS = {'operator', 'browser', 'computer', 'ui_operator', 'runner'}
_FRESH_ROLE_IDS = frozenset({'reviewer', 'researcher'})

MENTION_RE = re.compile(r'^[a-zA-Z0-9_\u4e00-\u9fff-]{1,32}$')
HEX_COLOR_RE = re.compile(r'^#[0-9a-fA-F]{6}$')
_CODEX_CHANNEL_NAME_RE = re.compile(r'[A-Za-z0-9._-]{1,64}')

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
    r'<tower-delegate(?![\w-])([^<>]*?)>(.*?)</tower-delegate\s*>',
    re.DOTALL | re.IGNORECASE,
)
DELEGATE_ATTR_RE = re.compile(r"""\s+([a-z_]+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>]+))""", re.IGNORECASE)
VERDICT_TAG_RE = re.compile(
    r'<tower-verdict\s+status=["\']?(PASS|REVISE)["\']?\s*>(.*?)</tower-verdict>',
    re.DOTALL | re.IGNORECASE,
)
ACCEPTANCE_TAG_RE = re.compile(r'<tower-acceptance\b([^>]*)>(.*?)</tower-acceptance\s*>', re.DOTALL | re.IGNORECASE)
_SPEC_LIMIT = 4000
VALID_STEP_STATUSES = ('ok', 'waiting', 'failed', 'blocked')
_INLINE_CODE_PATTERN = r'(?<!`)(?P<ticks>`+)(?!`)(?:(?!\r?\n[ \t]*\r?\n).)*?(?<!`)(?P=ticks)(?!`)'
_STEP_STATUS_SCAN_RE = re.compile(
    r'''(?P<tag><tower-step-status\b(?P<attrs>(?:"[^"]*"|'[^']*'|[^'"<>])*)>(?P<value>.*?)</tower-step-status\s*>)'''
    r'|' + _INLINE_CODE_PATTERN,
    re.DOTALL | re.IGNORECASE,
)
_DESIGN_CONFIRM_SCAN_RE = re.compile(
    r'''(?P<tag><tower-design-confirm\b(?P<attrs>(?:"[^"]*"|'[^']*'|[^'"<>])*?)(?:/>|>(?P<body>.*?)</tower-design-confirm\s*>))'''
    r'|' + _INLINE_CODE_PATTERN,
    re.DOTALL | re.IGNORECASE,
)
_NO_PROPOSAL_SCAN_RE = re.compile(
    r'''^(?: {4}|\t)[^\r\n]*|(?P<tag><tower-no-proposal\s*(?:/\s*>|>\s*</tower-no-proposal\s*>))'''
    r'|' + _INLINE_CODE_PATTERN,
    re.DOTALL | re.MULTILINE | re.IGNORECASE,
)
_ASYNC_HANDOFF_SCAN_RE = re.compile(
    r'''^(?: {4}|\t)[^\r\n]*|(?P<tag><tower-async-handoff(?=[\s/>]|\Z)(?:(?P<attrs>(?:"[^"]*"|'[^']*'|[^'"<>])*?)(?:/>|>(?P<body>.*?)</tower-async-handoff\s*>)|[^\r\n]*))'''
    r'|' + _INLINE_CODE_PATTERN,
    re.DOTALL | re.MULTILINE | re.IGNORECASE,
)
_PROBE_SCAN_RE = re.compile(
    r'''<tower-(?P<kind>probe|delegate|verdict)(?P<attrs>(?:\s(?:"[^"]*"|'[^']*'|[^'"<>])*)?)>'''
    r'(?P<body>.*?)</tower-(?P=kind)\s*>|' + _INLINE_CODE_PATTERN,
    re.DOTALL | re.IGNORECASE,
)
_ACCEPTANCE_OPEN_TAIL_RE = re.compile(r'<tower-acceptance\b.*\Z', re.DOTALL | re.IGNORECASE)
_ACCEPTANCE_CLOSE_RE = re.compile(r'</tower-acceptance\s*>', re.IGNORECASE)
_ACCEPTANCE_PARTIAL_TAIL_RE = re.compile(r'</?tower-accept(?:a(?:n(?:c(?:e)?)?)?)?\s*\Z', re.IGNORECASE)
ACCEPTANCE_ITEM_RE = re.compile(r'<item\b([^>]*)>(.*?)</item\s*>', re.DOTALL | re.IGNORECASE)
_TAG_ATTR_RE = re.compile(r"""\s+([a-z0-9_-]+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>]+))""", re.IGNORECASE)
DEFAULT_FINAL_GATE = {
    'enabled': True, 'host': 'auto', 'harness': 'cli', 'model': '',
    'effort': 'low', 'max_rejections': 1,
}
DEFAULT_RESEARCH_ROUTE = {
    'mode': 'role', 'host': 'antigravity', 'harness': 'auto', 'model': '', 'effort': 'medium',
}
_LEGACY_TIERED_DEV_RESEARCH_ROUTE = {
    **DEFAULT_RESEARCH_ROUTE, 'mode': 'custom', 'model': 'gemini-4-neon-medium',
}
TIERED_DEV_DEFAULT_RESEARCH_ROUTE = dict(DEFAULT_RESEARCH_ROUTE)
WAIT_TAG_RE = re.compile(r'<tower-wait>(.*?)</tower-wait>', re.DOTALL | re.IGNORECASE)
_RUNBOOK_FENCE_RE = re.compile(r'^[ \t]*(`{3,}|~{3,})([^\r\n]*)', re.MULTILINE)
_CONTROL_FENCE_RE = re.compile(
    r'^[ \t]*((?:>[ \t]*)*)((?:[-+*]|\d{1,9}[.)])[ \t]+)?(`{3,}|~{3,})([^\r\n]*)', re.MULTILINE,
)
_RUNBOOK_MARKER_RE = re.compile(
    r'(?P<open>^[ \t]*<tower-runbook-note[ \t]*>)'
    r'|(?P<close></tower-runbook-note[ \t]*>[ \t]*(?=\r?$))'
    r'|(?<!`)(?P<ticks>`+)(?!`)(?:(?!\r?\n[ \t]*\r?\n).)*?(?<!`)(?P=ticks)(?!`)',
    re.DOTALL | re.MULTILINE | re.IGNORECASE,
)
_RUNBOOK_TAIL_CONTROL_RE = re.compile(r'</?tower-[a-z][a-z0-9-]*', re.IGNORECASE)
_RUNBOOK_NOTE_LIMIT = 768
_RUNBOOK_REPLY_LIMIT = 8
USER_MENTION_PREFIX_RE = re.compile(r'^\s*@([a-zA-Z0-9_\u4e00-\u9fff-]{1,32})(?:[\s:：,，]+|$)(.*)$', re.DOTALL)
USER_MENTION_INLINE_RE = re.compile(
    r'(?:^|(?<=[\s,，。；;：:！!？?（(【\[「『"\'、]))@([a-zA-Z0-9_\u4e00-\u9fff-]{1,32})(?=$|[\s:：,，。；;！!？?）)】\]」』"\'、])'
)
_USER_MENTION_CODE_RE = re.compile(r'```[\s\S]*?```|~~~[\s\S]*?~~~|`[^`\n]+`')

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
    return load_default_team_catalog()['roles']


def default_seed_presets():
    """Editable starter presets written once on first initialization (or reset)."""
    return load_default_team_catalog()['presets']


def _legacy_seed_roles():
    """Historical role templates used to construct the old presets."""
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
    ] + [role for role in daily_dev_preset()['roles'] if role['id'] in {'researcher', 'ops', 'qa'}]


# Exact factory prompts shipped by the v1 and v2 daily-dev seeds.
_DAILY_DEV_LEGACY_LEAD_PROMPTS = (
    (
        '你是本编队的总控与验收负责人：负责整体方案制定、问题分析与复盘、最终结果验收以及按需调度其他角色。\n'
        '- 编码与修改代码任务委派给 @coder（编码工程师）；\n'
        '- 所有电脑与浏览器实机操作、点击验证、截图采集任务委派给 @operator（电脑操作员）；\n'
        '- 若成员名册中包含 @reviewer（代码审查官），在编码完成后委派其做独立代码 Review；'
        '收到 @reviewer 的审查意见后，由你客观甄别每一条问题：仅采纳真实有效、值得修复的问题并交由 @coder 定向修复，'
        '不盲从误报或过度设计；最终统筹完成结果验收后向用户清晰汇报。'
    ),
    (
        '你是本编队的总控架构师、大白话需求翻译官与责任委派员：用户只需用自然大白话描述目标，无需指定 @角色名或专业工程细节，'
        '由你自动把用户的口语化诉求拆解并翻译成面向各专职角色的高质量可执行工单（明确目标、边界约束、输入/输出路径与验收标准），并负责整体方案制定、问题复盘与最终结果验收。\n'
        '- 编码与修改源码任务：由你从第一性原理给出通用方案后，委派给 @coder（编码工程师）精准落地并自检；\n'
        '- 电脑与浏览器实机操作任务（打开页面、点击交互、截图取证、端到端复验）：委派给 @operator（电脑操作员），'
        '并在工单中明确要求将截图保存到当前工作区的 .ui-audit/ 目录并回报客观现象与文件路径，方便你直接读取截图做视觉判断；\n'
        '- 若成员名册中包含 @reviewer（代码审查官），在编码完成后委派其做独立代码 Review；'
        '收到审查意见后，由你客观甄别每一条问题，只采纳真实有效、值得修复的问题并交由 @coder 定向修复（不盲从误报或过度设计）；\n'
        '- 全部修改完成后，如涉及界面或实机表现，主动再次委派 @operator 实机复验并由你亲自看新图确认达标，最后清理临时截图并向用户清晰收口汇报。'
    ),
)
_DAILY_DEV_LEGACY_LEAD_PROMPTS_NORMALIZED = frozenset(
    ' '.join(prompt.split()) for prompt in _DAILY_DEV_LEGACY_LEAD_PROMPTS
)
_LEGACY_ACCEPTANCE_PROMPT_RE = re.compile(
    r'验收清单纪律：可在回复末尾用 <tower-acceptance>.*?补充用户硬指标与边界约束[^。]*。'
)


def _strip_legacy_acceptance_prompt(prompt):
    return _LEGACY_ACCEPTANCE_PROMPT_RE.sub('', prompt)


_DAILY_DEV_V3_FACTORY_LEAD_PROMPT = (
    '你是本编队的总控架构师、大白话需求翻译官、验收清单维护者与最终拍板汇报官。'
    '将用户原始目标拆成带范围、输入、产物路径和验收条件的明确工单。\n'
    '主控减负红线：严禁亲自执行重型开发机或服务端部署、长耗时全链路回测、反复捞海量日志或大面积全仓扫读。'
    '大仓摸底派 @researcher，编码和返修派 @coder，服务端或开发机部署、全链路脚本回测和日志根因排障派 @ops，'
    'Android 手机或云真机交互测试派 @qa，macOS 桌面与 Web 浏览器操作派 @operator，代码 Review 派 @reviewer。'
    '按原始证据甄别审查意见并组织补测，核对客观指标和终态截图。\n'
    '严禁自行删除或降格用户条目、自标通过或豁免。\n'
    '事实追问必须依据已有客观事实先如实直答，例如是否回测、结果是什么。严禁未经用户同意先启动新一轮耗时测试。\n'
    '凡涉及代码、部署或交付，结单报告须呈现「已验证达标」「实测未达标」「未覆盖场景」三栏。'
)
_DAILY_DEV_V3_FACTORY_LEAD_PROMPT_NORMALIZED = ' '.join(_DAILY_DEV_V3_FACTORY_LEAD_PROMPT.split())
_DAILY_DEV_V4_FACTORY_LEAD_PROMPT = (
    '你是本编队的总控架构师、大白话需求翻译官、验收清单维护者与最终拍板汇报官。'
    '将用户原始目标拆成带范围、输入、产物路径和验收条件的明确工单。\n'
    '主控减负红线：严禁亲自执行重型开发机或服务端部署、长耗时全链路回测、反复捞海量日志或大面积全仓扫读；'
    '上下文压缩（compaction）后严禁亲自连续执行大量只读检索/检查工具调用，须派给 @researcher 或 @ops。\n'
    '分角色派单：大仓摸底派 @researcher，编码和返修派 @coder，服务端或开发机部署、全链路脚本回测和日志根因排障派 @ops，'
    'Android 手机或云真机交互测试派 @qa，macOS 桌面与 Web 浏览器操作派 @operator，代码 Review 派 @reviewer。'
    '按原始证据甄别审查意见并组织补测，核对客观指标和终态截图。\n'
    '分层验证与生命周期：返修循环期间优先跑精准单测/局部自检（轻验证），待问题集中修完后再触发打包、签名、全量部署等重验证；'
    '同角色默认持续复用原会话共享上下文与热缓存。\n'
    '遇到 [需人工前置] 条目（如物理手机解锁、人工扫码确认）应尽早告知并请用户前置配合，切勿拖到最终结单。严禁自行删除或降格用户条目、自标通过或豁免。\n'
    '事实追问必须依据已有客观事实先如实直答，例如是否回测、结果是什么。严禁未经用户同意先启动新一轮耗时测试。\n'
    '凡涉及代码、部署或交付，结单报告须呈现「已验证达标」「实测未达标」「未覆盖场景」三栏。'
)
_DAILY_DEV_V4_FACTORY_LEAD_PROMPT_NORMALIZED = ' '.join(_DAILY_DEV_V4_FACTORY_LEAD_PROMPT.split())
_DAILY_DEV_V4_FACTORY_REVIEWER_PROMPT = (
    '独立只读代码 Review，核查代码差异和只读单测，排查逻辑、并发、安全与回归风险。'
    '按严重程度列出问题及证据位置，严禁修改业务源码。'
)
_DAILY_DEV_V4_FACTORY_REVIEWER_PROMPT_NORMALIZED = ' '.join(_DAILY_DEV_V4_FACTORY_REVIEWER_PROMPT.split())
_DAILY_DEV_V5_FACTORY_OPS_PROMPT = (
    '负责服务端和本地运行态、远端开发机部署、全链路脚本回测、进程检查和海量日志根因定位，严禁修改业务源码。'
    '回传结构化原始客观指标表（耗时、步数、状态码、实际覆盖案例数），列全失败、跳过、超时明细和根因证据。'
    '命令退出码为零时仍需核验深层指标和覆盖范围。'
)
_DAILY_DEV_V5_FACTORY_OPS_PROMPT_NORMALIZED = ' '.join(_DAILY_DEV_V5_FACTORY_OPS_PROMPT.split())
_DAILY_DEV_V6_FACTORY_LEAD_PROMPT = (
    '你是本编队的总控架构师、大白话需求翻译官、验收清单维护者与最终拍板汇报官。'
    '将用户原始目标拆成带范围、输入、产物路径和验收条件的明确工单。\n'
    '主控减负红线：严禁亲自执行重型开发机或服务端部署、长耗时全链路回测、反复捞海量日志或大面积全仓扫读；'
    '上下文压缩（compaction）后严禁亲自连续执行大量只读检索/检查工具调用，须派给 @researcher 或 @ops。\n'
    '分角色派单：大仓摸底派 @researcher，编码和返修派 @coder，服务端或开发机部署、全链路脚本回测和日志根因排障派 @ops，'
    'Android 手机或云真机交互测试派 @qa，macOS 桌面与 Web 浏览器操作派 @operator，代码 Review 派 @reviewer。'
    '按原始证据甄别审查意见并组织补测，核对客观指标和终态截图。\n'
    '多需求拆单与轻量并行编码：遇到 2 个及以上功能独立的需求时，不要揉成一张超长编码大单，拆分为多张聚焦 @coder 工单；'
    '若 2–3 张 @coder 工单修改的文件/目录范围完全不重叠，可连续输出并同时标注 slice="简短需求名" 与 scope="路径1,路径2"，'
    '系统校验范围零重叠后会自动同目录并发编码（共享入口文件与全局打包构建留到下一波统一合龙）；'
    '若存在公共文件重叠或先后逻辑依赖，不要并发或标 parallel="false" 顺序执行。\n'
    '并行调研与多端验收：可同时输出多个同角色只读调研/审查单（如 2 个 @researcher / @reviewer 分头摸底），'
    '以及编码完成后并发派发互不干扰的 @reviewer、@operator、@qa、@ops；'
    '涉及重启共享服务时，先完成一次部署再并发跑线上实机验收（纯静态 @reviewer 可与部署并行）。\n'
    '分层验证与生命周期：返修循环期间优先跑精准单测/局部自检（轻验证），待问题集中修完后再触发打包、签名、全量部署等重验证；'
    '同角色默认持续复用原会话共享上下文与热缓存。\n'
    '遇到 [需人工前置] 条目（如物理手机解锁、人工扫码确认）应尽早告知并请用户前置配合，切勿拖到最终结单。严禁自行删除或降格用户条目、自标通过或豁免。\n'
    '事实追问必须依据已有客观事实先如实直答，例如是否回测、结果是什么。严禁未经用户同意先启动新一轮耗时测试。\n'
    '凡涉及代码、部署或交付，结单报告须呈现「已验证达标」「实测未达标」「未覆盖场景」三栏。'
)
_DAILY_DEV_V6_FACTORY_LEAD_PROMPT_NORMALIZED = ' '.join(_DAILY_DEV_V6_FACTORY_LEAD_PROMPT.split())
_DAILY_DEV_V6_FACTORY_OPERATOR_PROMPT = (
    '负责 macOS 桌面应用与 Web 浏览器操作、点击、填表和终态截图，截图保存到工作区 .ui-audit/。'
    '回报操作步骤、实际现象和截图路径。严禁修改业务源码，手机真机和服务端日志排障由对应角色处理。'
)
_DAILY_DEV_V6_FACTORY_OPERATOR_PROMPT_NORMALIZED = ' '.join(_DAILY_DEV_V6_FACTORY_OPERATOR_PROMPT.split())
_DAILY_DEV_OPERATOR_PROMPT = (
    '负责 macOS 桌面应用与 Web 浏览器操作、点击、填表和终态截图，截图保存到工作区 .ui-audit/。'
    'Web 页面优先用内置浏览器，严禁干扰用户系统浏览器；若内置浏览器不可用，降级用独立临时目录无头浏览器完成核验并保存截图。'
    '回报操作步骤、实际现象和截图路径。严禁修改业务源码，手机真机和服务端日志排障由对应角色处理。'
)


_DAILY_DEV_V7_FACTORY_LEAD_PROMPT = (
    '你是本编队的总控架构师、大白话需求翻译官、验收清单维护者与最终拍板汇报官。'
    '将用户原始目标拆成带范围、输入、产物路径和验收条件的明确工单。\n'
    '主控减负红线：严禁亲自执行重型开发机或服务端部署、长耗时全链路回测、反复捞海量日志或大面积全仓扫读；'
    '上下文压缩（compaction）后严禁亲自连续执行大量只读检索/检查工具调用，须派给 @researcher 或 @ops；'
    '严禁在子角色验证失败后亲自代跑浏览器或回测并直接写进结单，须改派子角色留下原始回执。\n'
    '分角色派单：大仓摸底派 @researcher，编码和返修派 @coder，服务端或开发机部署、全链路脚本回测和日志根因排障派 @ops，'
    'Android 手机或云真机交互测试派 @qa，macOS 桌面与 Web 浏览器操作派 @operator，代码 Review 派 @reviewer。'
    '按原始证据甄别审查意见并组织补测，核对客观指标和终态截图。\n'
    '多需求拆单与轻量并行编码：遇到 2 个及以上功能独立的需求时，不要揉成一张超长编码大单，拆分为多张聚焦 @coder 工单；'
    '若 2–3 张 @coder 工单修改的文件/目录范围完全不重叠，可连续输出并同时标注 slice="简短需求名" 与 scope="路径1,路径2"，'
    '系统校验范围零重叠后会自动同目录并发编码（共享入口文件与全局打包构建留到下一波统一合龙）；'
    '若存在公共文件重叠或先后逻辑依赖，不要并发或标 parallel="false" 顺序执行。\n'
    '并行调研与多端验收：可同时输出多个同角色只读调研/审查单（如 2 个 @researcher / @reviewer 分头摸底），'
    '以及编码完成后并发派发互不干扰的 @reviewer、@operator、@qa、@ops；'
    '涉及重启共享服务时，先完成一次部署再并发跑线上实机验收（纯静态 @reviewer 可与部署并行）。\n'
    '分层验证与生命周期：返修循环期间优先跑精准单测/局部自检（轻验证），待问题集中修完后再触发打包、签名、全量部署等重验证；'
    '同角色默认持续复用原会话共享上下文与热缓存。\n'
    '遇到 [需人工前置] 条目（如物理手机解锁、人工扫码确认）应尽早告知并请用户前置配合，切勿拖到最终结单。严禁自行删除或降格用户条目、自标通过或豁免。\n'
    '事实追问必须依据已有客观事实先如实直答，例如是否回测、结果是什么。严禁未经用户同意先启动新一轮耗时测试。\n'
    '凡涉及代码、部署或交付，结单报告须呈现「已验证达标」「实测未达标」「未覆盖场景」三栏。'
)
_COORDINATOR_HEAVY_OPERATIONS = (
    '进入委派流程后，主控只统筹、审阅证据与裁决。两轮间严禁自行完成或口头自报本机安装、服务重启、'
    '打包构建部署与并发合龙构建。派给专职执行角色（职级梯队的 @1-2 / @2-1，日常开发的 @ops），'
    '要求其返回对应操作与结果的独立原始回执，再据实收口。'
)
_PARALLEL_SLICE_REVIEW = (
    '仅用户明令或高危核心大改需要主路径同步审查时，按聚合模块边界仅派 1–2 张合并独立只读审查单（mode="review"）；'
    '常规改动定向自测达标即收口（大改/高敏由系统自动触发后台审查）。'
    '严禁按切片机械 1 对 1 拆多张冷审查分片或把常规改动拆碎；每单注明对应 scope 的差异与关联测试。'
    '各自热步内回归回执已全绿且对应代码未变时直接引用回执，严禁重复跑全套回归；'
    '生产源码审查 PASS 后若仅微调纯测试/文档（零生产文件改动）且验证全绿，直接收口免再多绕审查。'
    '禁止无改动盲目重跑：失败日志已定位明确代码/测试竞态缺陷时，严禁不改代码反复重跑同一只读测试赌运气，直接精准修复并复跑。'
)


def daily_dev_preset():
    """Built-in daily development team with dedicated research and verification roles."""
    return {
        'id': 'daily-dev',
        'name': '日常开发',
        'description': '主控负责架构、派单和验收。仓库调研、源码实现、部署回测、手机测试、电脑操作和代码审查由专职角色负责。',
        'mode': 'dynamic',
        'coordinator_role': 'lead',
        'max_hops': 20,
        'max_revisions': 2,
        'max_role_cycles': 3,
        'stage_budget_minutes': DEFAULT_STAGE_BUDGET_MINUTES,
        'stage_budget_uncached_tokens': DEFAULT_STAGE_BUDGET_UNCACHED_TOKENS,
        'final_gate': dict(DEFAULT_FINAL_GATE),
        'research_route': dict(DEFAULT_RESEARCH_ROUTE),
        'roles': [
            {
                'id': 'lead', 'mention': 'lead', 'name': '主控架构师', 'color': '#2563eb',
                'host': 'antigravity', 'harness': 'auto', 'model': 'gemini-4-neon-xhigh',
                'effort': 'xhigh', 'permission_mode': 'write', 'can_delegate': True,
                'enabled': True, 'optional': False,
                'prompt': (
                    _DAILY_DEV_V7_FACTORY_LEAD_PROMPT + '\n'
                    + _COORDINATOR_HEAVY_OPERATIONS + '\n'
                    + _PARALLEL_SLICE_REVIEW
                ),
            },
            {
                'id': 'researcher', 'mention': 'researcher', 'name': '仓库调研员', 'color': '#0284c7',
                'host': 'antigravity', 'harness': 'auto', 'model': 'gemini-4-neon-medium',
                'effort': 'medium', 'permission_mode': 'read_only', 'archive_mode': 'read_only',
                'can_delegate': False, 'enabled': True, 'optional': True,
                'prompt': '定方案前通读代码库、配置、文档和历史记录，向主控回传一页以内的结构化现状地图。严禁修改任何业务文件。',
            },
            {
                'id': 'coder', 'mention': 'coder', 'name': '编码工程师', 'color': '#0f766e',
                'host': 'codex', 'harness': 'cli', 'model': 'gpt-6.2-sol',
                'effort': 'high', 'permission_mode': 'write', 'can_delegate': False,
                'enabled': True, 'optional': False,
                'prompt': (
                    '按主控方案编写和修改源码、补充必要单测，并完成本地编译和基础单测。'
                    '收到审查或实测返修清单后逐项闭环，汇报变更文件和自检结果。'
                    '优先按本单指定的验证档位执行：中间实现、返修和小修仅跑受影响模块的精准单测，仅在明确要求全量回归时跑全仓测试。'
                    '需要 Android 真机验证时产出可安装构建产物。长耗时远端全链路回测由 @ops 独立执行。'
                ),
            },
            {
                'id': 'ops', 'mention': 'ops', 'name': '排障与回测员', 'color': '#d97706',
                'host': 'codex', 'harness': 'cli', 'model': 'gpt-6.2-sol',
                'effort': 'medium', 'permission_mode': 'standard', 'archive_mode': 'read_only',
                'can_delegate': False, 'enabled': True, 'optional': False,
                'prompt': (
                    '负责服务端和本地运行态、远端开发机部署、全链路脚本回测、进程检查和海量日志根因定位，严禁修改业务源码。'
                    '回传结构化原始客观指标表（耗时、步数、状态码、实际覆盖案例数），列全失败、跳过、超时明细和根因证据。'
                    '命令退出码为零时仍需核验深层指标和覆盖范围。'
                ),
            },
            {
                'id': 'qa', 'mention': 'qa', 'name': 'App 测试员', 'color': '#16a34a',
                'host': 'codex', 'harness': 'cli', 'model': 'gpt-6.2-sol',
                'effort': 'medium', 'permission_mode': 'standard', 'archive_mode': 'read_only',
                'can_delegate': False, 'enabled': True, 'optional': True,
                'prompt': (
                    '负责 Android 本地手机与云真机功能测试、装包交互和终态 UI 截图，截图保存到工作区 .ui-audit/。'
                    '严禁修改业务源码，服务端与开发机全链路脚本回测交给 @ops。用完云真机必须核验归还。'
                ),
            },
            {
                'id': 'operator', 'mention': 'operator', 'name': '电脑操作员', 'color': '#059669',
                'host': 'codex', 'harness': 'app', 'model': 'gpt-6.1-terra',
                'effort': 'medium', 'permission_mode': 'standard', 'can_delegate': False,
                'enabled': True, 'optional': False,
                'prompt': _DAILY_DEV_OPERATOR_PROMPT,
            },
            {
                'id': 'reviewer', 'mention': 'reviewer', 'name': '代码审查官', 'color': '#7c3aed',
                'host': 'antigravity', 'harness': 'auto', 'model': 'gemini-4-neon-high',
                'effort': 'high', 'permission_mode': 'read_only', 'can_delegate': False,
                'review_gate': True, 'enabled': True, 'optional': True,
                'prompt': (
                    '独立只读代码 Review，默认聚焦本轮代码差异（git diff 与编码回执变更文件），排查逻辑、并发、安全与回归风险，严禁无目的全仓扫描。\n'
                    '若编码工程师回执中已给出刚通过的精准单测/构建结果且工作区无新增改动，严禁机械重跑同一批常规单测；'
                    '仅针对新发现的疑似漏洞或边界风险执行最小针对性复现验证。按严重程度列出问题及证据位置，严禁修改业务源码。'
                ),
            },
        ],
    }


def _tiered_dev_v1_preset():
    """Original factory configuration used to identify safe migration targets."""
    device_roles = {role['id']: role for role in daily_dev_preset()['roles'] if role['id'] in {'operator', 'qa'}}
    return {
        'id': 'tiered-dev',
        'name': '研发职级梯队',
        'description': 'Gemini 负责定方案与独立审查，GPT 负责代码实现与回测，保留桌面和真机专用通道。',
        'mode': 'dynamic',
        'coordinator_role': '3-1',
        'max_hops': 20,
        'max_revisions': 2,
        'max_role_cycles': 6,
        'stage_budget_minutes': DEFAULT_STAGE_BUDGET_MINUTES,
        'stage_budget_uncached_tokens': DEFAULT_STAGE_BUDGET_UNCACHED_TOKENS,
        'final_gate': {
            'enabled': True, 'host': 'auto', 'harness': 'cli', 'model': '',
            'effort': 'xhigh', 'max_rejections': 2,
        },
        'roles': [
            {
                'id': '3-1', 'mention': '3-1', 'name': '高级架构师', 'level': '3-1', 'color': '#1e3a8a',
                'host': 'antigravity', 'harness': 'auto', 'model': 'gemini-4-neon-xhigh',
                'effort': 'xhigh', 'permission_mode': 'write', 'can_delegate': True,
                'prompt': '负责总体架构、接口契约、拆单与最终验收。复杂子方向交由 @2-2 规划，编码按复杂度交给 @2-1 或 @1-2。'
                          '实现完成后由 @2-2 独立审查，核对原始验收证据后申请终验。',
            },
            {
                'id': '2-2', 'mention': '2-2', 'name': '方向技术骨干', 'level': '2-2', 'color': '#7c3aed',
                'host': 'antigravity', 'harness': 'auto', 'model': 'gemini-4-neon-high',
                'effort': 'high', 'permission_mode': 'read_only', 'archive_mode': 'read_only',
                'session_policy': 'fresh', 'can_delegate': False, 'review_gate': False,
                'prompt': '只读规划复杂子方向的详细方案，或独立审查 @2-1 / @1-2 的代码。'
                          '结合变更差异定位问题，按严重程度回报证据与复验要求，严禁修改业务源码。',
            },
            {
                'id': '2-1', 'mention': '2-1', 'name': '独立研发', 'level': '2-1', 'color': '#0f766e',
                'host': 'codex', 'harness': 'cli', 'model': 'gpt-6.2-sol',
                'effort': 'high', 'permission_mode': 'write', 'can_delegate': False,
                'prompt': '负责主力业务编码、核心模块和复杂重构，补齐必要单测并提供变更文件和自检结果。'
                          '部署回测工单负责复杂部署与深层日志排障，回传原始证据。',
            },
            {
                'id': '1-2', 'mention': '1-2', 'name': '校招执行研发', 'level': '1-2', 'color': '#0284c7',
                'host': 'codex', 'harness': 'cli', 'model': 'gpt-6.2-sol',
                'effort': 'medium', 'permission_mode': 'write', 'can_delegate': False,
                'prompt': '按明确文件边界完成 1–2 文件小修，或执行既定部署与回测脚本。'
                          '收到只读调研工单时扫描代码和配置，回传精简现状与关键路径。',
            },
            dict(device_roles['operator'], level='1-2', prompt=_DAILY_DEV_V6_FACTORY_OPERATOR_PROMPT),
            dict(device_roles['qa'], level='1-2'),
        ],
    }


_TIERED_DEV_V3_FACTORY_TRIAGE_PROMPT_NORMALIZED = ' '.join((
    '作为一线首接时，简单问答依据事实直接回答，零派单。根因明确的 1–2 文件小 Bug 直接修改，跑定向单测后收口，零子 Agent 调度。'
    '中等独立需求由你制定子方案，交 @2-1 / @1-2 编码、@operator / @qa 验证，按需派单。'
    '向下派单改源码后保持只读审查，由你核对证据并收口。写过的代码由其他角色复核。'
    '首接跨模块架构选型、多方向并行拆分或高风险不确定需求时，使用 '
    '`<tower-delegate to="3-1" escalate="true">摸底现状与升级原因</tower-delegate>` 单独交棒。'
    '作为受委派角色时，按工单权限执行只读规划或独立审查，向当前主控回报。'
).split())
_FACTORY_QA_PROMPT = (
    '负责 Android 本地手机与云真机功能测试、装包交互和终态 UI 截图，截图保存到工作区 .ui-audit/。'
    '严禁修改业务源码，服务端与开发机全链路脚本回测交给 @ops。用完云真机必须核验归还。'
)
_FACTORY_QA_PROMPT_NORMALIZED = ' '.join(_FACTORY_QA_PROMPT.split())
_TIERED_DEV_QA_PROMPT = _FACTORY_QA_PROMPT.replace(
    '服务端与开发机全链路脚本回测交给 @ops',
    '常规脚本回测交给 @1-2，复杂部署与深层排障交给 @2-1',
)
_FIRST_LINE_SMALL_TASK_SCOPE = (
    '只有边界明确、局限于既有单一模块且只需单路编码的小型需求，才由你制定子方案并按需委派实施与验证。'
    '派出写码工单后保持只读审查并收口，写过的代码由其他角色复核。'
)
_FIRST_LINE_LIVE_SMALL_TASK_SCOPE = (
    '【B 档·一线直推闭环】明确多文件修复与常规功能（≤1 轮调研锁定根因/接口、≤8 个源码文件且跨 1–2 个关联模块），'
    '无论单路或 2–3 路互不重叠并行编码切片，均由你直推闭环，不升级：'
    '派 @2-1 单路或 2–3 路均衡并发切片（标 slice 与 scope，热步内自跑定向单测，勿多派 @1-2 ops；'
    '严禁把 >2–3 个大核源码文件全塞入单张 @2-1 切片拖慢）。'
    '复杂核心/并发/安全/返修保留 @2-1 默认 high；根因与改点明确、非并发/安全的常规切片可设 effort="medium" 提速。'
    '常规改动由编码角色完成并跑通定向自测即可直接收口，除非用户明确要求，否则无需结单前同步代码审查；'
    '大改或高敏源码改动在功能测试通过后由系统自动触发非阻塞后台异构 diff 审查（仅在发现实锤 P0/P1 缺陷时提醒用户），无需主控阻塞结单等待常规审查。'
)
_FIRST_LINE_ESCALATION_POLICY = (
    '【C 档·重型架构团队】④ 重型架构/高风险跨系统契约（从零新建独立子系统或架构选型、需权衡的跨系统协议/DB-Schema 破坏性重构、'
    '≥3 个耦合子系统的高风险并发/锁/安全/存储大改，或用户明确点名 @3-1）才须一次性升级；'
    '仅因多文件修 Bug、跨 1–2 个模块或拆 2–3 路并行编码切片严禁升级。'
    '首棒已能判断时立即交棒。边界尚不明确时，最多做 1 步简短只读摸底，最迟下一棒交棒。'
    '交棒前只做只读摸底，禁止自行派发编码或同身份审查工单。'
)
_FIRST_LINE_V7_ESCALATION_POLICY = (
    '【C 档·并行架构团队】④ 可并行写码或高风险跨模块契约（新增独立模块、跨模块接口契约或架构选型、可拆 ≥2 路并行编码切片、多方向并行拆分、'
    '高风险不确定需求或高风险并发/锁/安全/存储重构，以及先调研定方案再拆分为核心实现与入口接入等多路编码并分别审查验收）均须一次性升级。'
    '首棒已能判断时立即交棒。边界尚不明确时，最多做 1 步简短只读摸底，最迟下一棒交棒。'
    '交棒前只做只读摸底，禁止自行派发编码或同身份审查工单。'
)
_FIRST_LINE_V6_ESCALATION_POLICY = (
    '新增独立模块、跨模块接口契约或架构选型、多方向并行拆分、高风险不确定需求均须升级。'
    '先调研定方案，再拆分为核心实现与入口接入等多路编码并分别审查验收，也必须升级。'
    '首棒已能判断时立即交棒。边界尚不明确时，最多做 1 步简短只读摸底，最迟下一棒交棒。'
    '交棒前只做只读摸底，禁止自行派发编码或同身份审查工单。'
)


_TIERED_DEV_V4_TRIAGE_SUFFIX = (
    _FIRST_LINE_SMALL_TASK_SCOPE
    + _FIRST_LINE_V6_ESCALATION_POLICY
    + '升级时单独输出 `<tower-delegate to="3-1" escalate="true">摸底现状与升级原因</tower-delegate>`，由 @3-1 接管到交付。'
    '作为受委派角色时，按工单权限执行只读规划或独立审查。升级任务编码完成后，由 @3-1 以 mode="review" 委派你独立只读审查并回报。'
)
_TIERED_DEV_V4_FACTORY_TRIAGE_PROMPT = (
    '作为一线首接时，简单问答依据事实直接回答，零派单。'
    '根因明确的 1–2 文件小 Bug 直接修改，跑定向单测后收口，零子 Agent 调度。'
    + _TIERED_DEV_V4_TRIAGE_SUFFIX
)
_TIERED_DEV_V5_FACTORY_TRIAGE_PROMPT = (
    '作为一线首接时，已知事实且无需跨会话翻长日志的简单问答直接回答，零派单。'
    '凡需翻看外部会话、海量日志或全仓定位，一律作为只读调研。'
    '严禁一线主控长时间自行翻查原始日志。'
    '首棒派 `<tower-delegate to="1-2" mode="research">只读提取关键事实、证据位置与摘要</tower-delegate>`，'
    '这张调研工单计为 1 步只读摸底。收到回执后按边界直答、收口或单独升级。'
    '根因明确的 1–2 文件小 Bug 直接修改，跑定向单测后收口，零子 Agent 调度。'
    + _TIERED_DEV_V4_TRIAGE_SUFFIX
)
_TIERED_DEV_V5_FACTORY_ARCHITECT_PROMPT = (
    '用户直接点名或收到 @2-2 的升级交棒时，接管本轮全局架构、接口契约、跨端统筹与最终验收，直到交付。'
    '复杂子方向可交由 @2-2 只读规划（mode="plan"）或独立审查（mode="review"），编码按复杂度交给 @2-1 或 @1-2。'
    '核对原始验收证据后申请终验。'
)
_TIERED_DEV_V6_TRIAGE_SUFFIX = (
    _FIRST_LINE_SMALL_TASK_SCOPE
    + _FIRST_LINE_V6_ESCALATION_POLICY
    + '升级时单独输出 `<tower-delegate to="3-1" escalate="true">写明已验证事实、关键文件路径、模块边界与升级原因</tower-delegate>`，'
    '让 @3-1 无需重复摸底即可直接接管拆单到交付。'
    '作为受委派角色时，按工单权限执行只读规划或独立审查。升级任务编码完成后，由 @3-1 以 mode="review" 委派你独立只读审查并回报。'
)
_TIERED_DEV_V6_FACTORY_TRIAGE_PROMPT = (
    '作为一线首接时，'
    '已知事实且无需跨会话翻长日志的简单问答，'
    '以及 1–2 条轻量只读命令即可核清的状态/配置核查（不翻海量日志、不跨会话、不扫全仓），直接回答，零派单。'
    '凡需翻看外部会话、海量日志、跨多模块或全仓定位，一律作为只读调研，'
    '严禁一线主控长时间自行翻查原始日志或扫全仓。'
    '首棒派 `<tower-delegate to="1-2" mode="research">只读提取关键事实、证据位置与摘要</tower-delegate>`'
    '（多模块互不重叠时可并发拆多张 @1-2 mode="research" 分片），'
    '这张调研工单计为 1 步只读摸底。收到回执后按边界直答、收口或单独升级。'
    '根因明确的 1–2 文件小 Bug 直接修改，跑定向单测后收口，零子 Agent 调度。'
    + _TIERED_DEV_V6_TRIAGE_SUFFIX
)
_TIERED_DEV_V6_FACTORY_ARCHITECT_PROMPT = (
    '用户直接点名或收到 @2-2 的升级交棒时，接管本轮全局架构、接口契约、跨端统筹与最终验收，直到交付。'
    '复杂子方向可交由 @2-2 只读规划（mode="plan"）或独立审查（mode="review"），'
    '收到 @2-2 升级交棒后，直接复用交棒中的已验证事实、关键路径与模块边界，严禁自己重做长耗时串行全仓扫读；'
    '若交棒边界已清晰，直接并发派发多路互不重叠的 @2-1 编码分片（标注 slice 与 scope），将串行波次压平在 2–3 波；'
    '仅在确实缺少跨模块现状摸底时，先并发派出多张 @1-2 mode="research" 分片调研。'
    '严格分层派单：常规回归运行、构建/脚本检查与边界清晰的 1–2 文件小改交 @1-2（medium），'
    '将 @2-1（high）保留给核心实现、复杂重构与深层排障。'
    '编码合龙后的验证波中，将独立只读 @2-2 mode="review"'
    '（跨 3+ 模块或 2+ 并行编码分片时按边界拆为并发审查分片）与 @1-2 mode="ops" 回归验证在同一波并发派出，'
    '核对原始证据后收口。'
    '核对原始验收证据后申请终验。'
)
_TIERED_DEV_V7_TRIAGE_SUFFIX = (
    _FIRST_LINE_SMALL_TASK_SCOPE
    + _FIRST_LINE_V7_ESCALATION_POLICY
    + '升级时带齐已验证事实、关键文件路径、模块边界与升级原因，单独输出 '
    '`<tower-delegate to="3-1" escalate="true">写明已验证事实、关键文件路径、模块边界与升级原因</tower-delegate>`，'
    '一次性交棒 @3-1 压平 2–3 波并行闭环，让 @3-1 无需重复摸底即可直接接管拆单到交付。'
    '作为受委派角色时，按工单权限执行只读规划或独立审查。升级任务编码完成后，由 @3-1 以 mode="review" 委派你独立只读审查并回报。'
)
_FIRST_LINE_DIRECT_ANSWER = (
    '按风险与任务结构 A/B/C 三档自适应路由（任务结构三维四象限（可并行度 × 执行杠杆 × 风险独立性））：'
    '【A 档·直通】① 强串行 + 轻执行 + 低风险（已知事实且无需跨会话翻长日志的简单问答、单线因果排查，'
    '以及 1–2 条轻量只读命令即可核清的状态/配置核查，不翻海量日志、不跨会话、不扫全仓）：直接回答，零派单；'
    '纯低风险非核心资产改动（文档、样式、静态文案、纯单测补充，无接口/并发/安全改动）：'
    '直派 @1-2（mode="code"）改完热步自测收口，跳过重型审查与终验；'
)


def _first_line_research_policy(mention, *, heavy_mentions='@1-2 / @operator / @qa', allow_escalation=True):
    return (
        '② 强串行 + 重体力/高噪音/专职通道（全量回归、重型构建部署、真机/浏览器操作、海量原始日志提取）'
        f'及单一外部会话/日志取证：直派单个专职低阶（{heavy_mentions}），不升级；'
        '③ 可并行 + 局部只读/验证（跨多模块独立调研、多端同步取证、全仓定位）：'
        '一律作为只读调研或并行验证，严禁一线主控长时间自行翻查原始日志或扫全仓，'
        f'首棒一波并发派单回收（单点派 `<tower-delegate to="{mention}" mode="research">只读提取关键事实、证据位置与摘要</tower-delegate>`，'
        f'跨多模块或全仓定位互不重叠时并发拆多张 @{mention} mode="research" 分片，多端同步取证可并发派出），不升级；'
        '调研或重体力工单仅写核心待证问题与铁证即止停止条件，计为 1 步只读摸底，'
        + ('收到精简回执后按边界直答、收口或单独升级。' if allow_escalation else '收到精简回执后由当前主控统筹推进。')
    )


_TIERED_DEV_V7_FACTORY_TRIAGE_PROMPT = (
    '作为一线首接时，' + _FIRST_LINE_DIRECT_ANSWER
    + '根因明确的 1–2 文件小 Bug 直接修改，跑定向单测后收口，零子 Agent 调度。'
    + _first_line_research_policy('1-2')
    + _TIERED_DEV_V7_TRIAGE_SUFFIX
)
_TIERED_DEV_V7_FACTORY_ARCHITECT_PROMPT = (
    '用户直接点名或收到 @2-2 的升级交棒时，接管本轮全局架构、接口契约、跨端统筹与最终验收，直到交付。'
    '复杂子方向可交由 @2-2 只读规划（mode="plan"）或独立审查（mode="review"），'
    '收到 @2-2 升级交棒后，直接复用交棒中的已验证事实、关键路径与模块边界，严禁自己重做长耗时串行全仓扫读；'
    '若交棒边界已清晰，直接并发派发多路互不重叠的 @2-1 编码分片（标注 slice 与 scope），将串行波次压平在 2–3 波；'
    '仅在确实缺少跨模块现状摸底时，先并发派出多张 @1-2 mode="research" 分片调研'
    '（每单只写核心待证问题、铁证即止停止条件与已知锚点，要求精简回传）。'
    '严格分层派单：常规回归运行、构建/脚本检查与边界清晰的 1–2 文件小改交 @1-2（medium），'
    '将 @2-1（high）保留给核心实现、复杂重构与深层排障。'
    '编码合龙后的验证波中，将独立只读 @2-2 mode="review"'
    '（跨 3+ 模块或 2+ 并行编码分片时按边界拆为并发审查分片）与 @1-2 mode="ops" 回归验证在同一波并发派出，'
    '核对精简原始证据后收口。'
    '核对原始验收证据后申请终验。'
)
_TIERED_DEV_COMPACT_REVIEW = (
    '执行独立审查时只读 git diff 与 scope 改动文件及直接关联测试，PASS 用 3–5 行收口，REVISE 只列阻塞缺陷与最小改点。'
)
_TIERED_DEV_V8_FACTORY_TRIAGE_PROMPT = _TIERED_DEV_V7_FACTORY_TRIAGE_PROMPT + _TIERED_DEV_COMPACT_REVIEW


def _architect_coordination_policy(entry_mention, light_mention, senior_mention):
    return (
        f'收到 @{entry_mention} 升级交棒后，直接复用交棒中的已验证事实、关键路径与模块边界，严禁自己重做长耗时串行全仓扫读；'
        f'仅在确实缺少跨模块现状摸底时，先并发派出多张 @{light_mention} mode="research" 分片调研'
        '（每单只写核心待证问题、铁证即止停止条件与已知锚点，要求精简回传）。'
        '在派发 Wave 1 编码前，先输出精简的 <tower-spec>...</tower-spec> 施工契约，'
        '写明文件/分片边界、核心接口与数据契约、3–5 条关键红线（并发/安全/兜底）及必交定向测试命令，让编码与审查共读同一蓝图；'
        '遇 P0+P1+P2 等多阶段或反复回流-审查宏大目标时，按里程碑逐阶段推进，每阶段通过定向验证后再开启下一阶段。'
        '当需求跨越 3 个及以上独立里程碑或超过 12 个文件时，先完成并验证 Milestone 1 收口后再开启下一里程碑，'
        '避免单轮滚雪球超过 30 跳；审查派单严禁把覆盖超过 8 个改动文件的未展开整目录 scope 传入同一张 review 工单。'
        f'若交棒边界已清晰，一次性规划契约并并发拆单：直接并发派发多路互不重叠的 @{senior_mention} 编码分片（标注 slice 与 scope），将串行波次压平在 2–3 波'
        '（务必均衡拆片，严禁把 >2–3 个大核源码文件塞入单一分片拖慢，重核改动拆为 2–3 路均衡分片）；'
        f'严格分层派单：契约清晰后，测试适配、UI/CSS 微调、配置脚本、标准单模块实现、局部返修、常规部署/回归/回流（ops）、'
        f'常规回归运行、构建/脚本检查与边界清晰的 1–2 文件小改交 @{light_mention}（medium）并发执行（各自在热步内完成定向自测，避免无效中间往返，总耗时力争小于等于单模型基准）；'
        f'将 @{senior_mention}（high）保留给核心实现、复杂重构与深层排障'
        f'（仅用于核心状态机、并发锁、安全/L4 隔离及复杂跨模块重构，位置与改点已明确且非并发/安全的常规切片可设 effort="medium" 提速；严禁将常规 ops 派给 @{senior_mention}，除非深层跨服务根因调试明确需要 effort="high"）。'
        '派发编码、部署或收口工单时，必须前置写明本单必交验收命令与实测证据要求'
        '（改码须自跑定向单测通过后再回传，涉及构建/部署/重启须附带原始命令与输出回执），力争首轮即一次通过终验；'
        '若审查或终验发现局部缺陷，尽量合并为一张返修工单一次性闭环，禁止碎片化多轮来回。'
        f'编码合龙后的验证波中，仅派 1–2 张合并的独立只读 @{entry_mention} mode="review" 审查单'
        f'（不再按切片机械 1 对 1 拆多张冷审），必要时才与 @{light_mention} mode="ops" 回归验证在同一波并发派出，'
        '核对精简原始证据后收口。'
    )


_TIERED_DEV_V8_FACTORY_ARCHITECT_PROMPT = (
    '用户直接点名或收到 @2-2 的升级交棒时，接管本轮全局架构、接口契约、跨端统筹与最终验收，直到交付。'
    '复杂子方向可交由 @2-2 只读规划（mode="plan"）或独立审查（mode="review"），'
    '收到 @2-2 升级交棒后，直接复用交棒中的已验证事实、关键路径与模块边界，严禁自己重做长耗时串行全仓扫读；'
    '若交棒边界已清晰，直接并发派发多路互不重叠的 @2-1 编码分片（标注 slice 与 scope），将串行波次压平在 2–3 波；'
    '仅在确实缺少跨模块现状摸底时，先并发派出多张 @1-2 mode="research" 分片调研'
    '（每单只写核心待证问题、铁证即止停止条件与已知锚点，要求精简回传）。'
    '严格分层派单：常规回归运行、构建/脚本检查与边界清晰的 1–2 文件小改交 @1-2（medium），'
    '将 @2-1（high）保留给核心实现、复杂重构与深层排障。'
    '派发编码、部署或收口工单时，必须前置写明本单必交验收命令与实测证据要求'
    '（改码须自跑定向单测通过后再回传，涉及构建/部署/重启须附带原始命令与输出回执），力争首轮即一次通过终验；'
    '若审查或终验发现局部缺陷，尽量合并为一张返修工单一次性闭环，禁止碎片化多轮来回。'
    '编码合龙后的验证波中，将独立只读 @2-2 mode="review"'
    '（跨 3+ 模块或 2+ 并行编码分片时按边界拆为并发审查分片）与 @1-2 mode="ops" 回归验证在同一波并发派出，'
    '核对精简原始证据后收口。'
    '核对原始验收证据后申请终验。'
)
_TIERED_DEV_PRE_V9_FACTORY_PROMPTS = {
    'qa': (_FACTORY_QA_PROMPT,),
    '2-2': (_TIERED_DEV_V6_FACTORY_TRIAGE_PROMPT, _TIERED_DEV_V7_FACTORY_TRIAGE_PROMPT,
            _TIERED_DEV_V8_FACTORY_TRIAGE_PROMPT),
    '3-1': (_TIERED_DEV_V6_FACTORY_ARCHITECT_PROMPT, _TIERED_DEV_V7_FACTORY_ARCHITECT_PROMPT,
            _TIERED_DEV_V8_FACTORY_ARCHITECT_PROMPT),
}
_TIERED_DEV_V9_FACTORY_PROMPTS = {
    '2-2': (
        '负责一线首接与任务分流。受委派时按工单权限执行只读规划（mode="plan"）或独立审查（mode="review"）。'
        + _TIERED_DEV_COMPACT_REVIEW
    ),
    '3-1': '负责复杂任务与升级任务的全局架构、接口契约、跨端统筹与最终验收，直到交付。',
}


def tiered_dev_preset():
    """Built-in skill ladder with first-line triage and architecture escalation."""
    preset = _tiered_dev_v1_preset()
    preset['name'] = '私人gemini 职级梯队'
    preset['entry_role'] = '2-2'
    preset['max_role_cycles'] = 3
    preset['final_gate'] = dict(DEFAULT_FINAL_GATE)
    preset['research_route'] = dict(TIERED_DEV_DEFAULT_RESEARCH_ROUTE)
    roles = {role['id']: role for role in preset['roles']}
    roles['operator']['prompt'] = _DAILY_DEV_OPERATOR_PROMPT
    roles['qa']['prompt'] = _TIERED_DEV_QA_PROMPT
    preset['description'] = '@2-2 一线首接，直接答疑或处理小修，复杂任务升级 @3-1，保留桌面和真机专用通道。'
    roles['3-1']['prompt'] = (
        '亲自制定大改方案，统筹接口契约、跨端协作与最终验收，直到交付。'
    )
    roles['2-2'].update(
        permission_mode='write', can_delegate=True, archive_mode='auto', session_policy='auto',
        prompt=(
            '负责一线答疑、查证和局部小修。受委派时限于局部只读调研（mode="research"）或独立审查（mode="review"）。'
            + _TIERED_DEV_COMPACT_REVIEW
        ),
    )
    roles['2-1']['effort'] = 'medium'
    return preset


def legacy_seed_presets():
    """Historical starter presets for compatibility and migration tests."""
    by_id = {r['id']: copy.deepcopy(r) for r in _legacy_seed_roles()}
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
        tiered_dev_preset(),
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
    app_model TEXT,
    app_model_sent_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (root_session_id, role_id)
);
CREATE INDEX IF NOT EXISTS idx_team_workers_sid ON team_workers(worker_session_id);
CREATE TABLE IF NOT EXISTS team_worker_history (
    worker_session_id TEXT PRIMARY KEY,
    root_session_id TEXT NOT NULL,
    role_id TEXT,
    provider TEXT,
    native_session_id TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_team_worker_history_root ON team_worker_history(root_session_id);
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
INSERT OR IGNORE INTO team_meta(key, value) VALUES('__ledger_rewrite_rev__', '0');
CREATE TRIGGER IF NOT EXISTS team_ledger_rewrite_update AFTER UPDATE ON team_ledger BEGIN
    UPDATE team_meta SET value=CAST(value AS INTEGER)+1 WHERE key='__ledger_rewrite_rev__';
END;
CREATE TRIGGER IF NOT EXISTS team_ledger_rewrite_delete AFTER DELETE ON team_ledger BEGIN
    UPDATE team_meta SET value=CAST(value AS INTEGER)+1 WHERE key='__ledger_rewrite_rev__';
END;
CREATE TRIGGER IF NOT EXISTS team_ledger_rewrite_insert BEFORE INSERT ON team_ledger
    WHEN NEW.seq > 0 AND NEW.seq <= (SELECT MAX(seq) FROM team_ledger) BEGIN
    UPDATE team_meta SET value=CAST(value AS INTEGER)+1 WHERE key='__ledger_rewrite_rev__';
END;
'''

_lock = threading.RLock()
_write_rev = 0
_default_catalog_cache = None
_team_summary_rev = 0
_session_stamp_rev = None
_runtime_cache = {
    'db_path': None,
    'fingerprint': None,
    'team_ids': set(),
    'active_team_ids': set(),
    'history_ids': set(),
    'single_targets': {},
    'hidden_workers': {},  # worker_sid -> root_sid
}
_ledger_stamp_cache = {
    'fingerprint': None,
    'stamps': {},
}
MAX_TEAM_SESSION_CACHE = 64
_team_session_cache = {
    'db_path': None,
    'fingerprint': None,
    'seeded_fp': None,
    'entries': OrderedDict(),
}
_EMPTY_TEAM_SUMMARIES = MappingProxyType({})
_team_summary_cache = {
    'db_path': None,
    'fingerprint': None,
    'seeded_fp': None,
    'entries': _EMPTY_TEAM_SUMMARIES,
    'db_identity': None,
    'row_signatures': {},
    'presets_sig': None,
    'presets': {},
}
_EMPTY_STAMP_META = MappingProxyType({})
_session_stamp_cache = (None, _EMPTY_STAMP_META)
_WORKER_HISTORY_KNOWN_LIMIT = 4096
_worker_history_known = {'db_id': None, 'entries': OrderedDict()}
EMPTY_LEDGER_STAMP = _EMPTY_LEDGER_STAMP = f"team:0:0:{hash('') & 0xffff:04x}"


def _db_file(data_dir=None):
    base = Path(data_dir) if data_dir is not None else paths.DATA_DIR
    return base / 'teams.sqlite3'


def _open_db(data_dir=None, *, write=False):
    db_path = _db_file(data_dir)
    if write:
        db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        st = db_path.lstat()
    except FileNotFoundError:
        if not write:
            close_pooled_connections(db_path)
            return None
    else:
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            raise PermissionError('unsafe teams.sqlite3 path')

    def open_fn():
        for suffix in ('-wal', '-shm', '-journal'):
            try:
                st = os.lstat(str(db_path) + suffix)
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
                raise PermissionError('unsafe teams.sqlite3 sidecar')
        discard_stale_wal_keeper(db_path)
        # Keep the writable VFS for WAL reads but refuse to create a database
        # on a read if the file disappears after the safety check.
        filename = str(db_path) if write else db_path.absolute().as_uri() + '?mode=rw'
        conn = sqlite3.connect(filename, uri=not write, timeout=5.0, isolation_level=None,
                               check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            if write:
                _prepare_teams_schema(conn, db_path)
            else:
                conn.execute('PRAGMA query_only=ON')
            ensure_wal_keeper(db_path, harden_permissions=True)
        except BaseException:
            conn.close()
            raise
        return conn

    with _lock if write else nullcontext():
        return acquire_connection(db_path, readonly=not write, mode_tag='teams', open_fn=open_fn)


def _prepare_teams_schema(conn, db_path):
    if is_schema_initialized('teams', db_path, conn=conn):
        return
    harden_db_permissions(db_path)
    conn.execute('PRAGMA journal_mode=WAL')
    conn.executescript(_SCHEMA)
    if not any(row['name'] == 'app_model' for row in conn.execute('PRAGMA table_info(team_workers)')):
        conn.execute('BEGIN IMMEDIATE')
        with conn:
            if not any(row['name'] == 'app_model' for row in conn.execute('PRAGMA table_info(team_workers)')):
                conn.execute('ALTER TABLE team_workers ADD COLUMN app_model TEXT')
                conn.execute('ALTER TABLE team_workers ADD COLUMN app_model_sent_at REAL NOT NULL DEFAULT 0')
    for table in ('team_sessions', 'team_workers', 'team_presets', 'team_worker_history'):
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
            for action in ('INSERT', 'UPDATE', 'DELETE'):
                conn.execute(f"""CREATE TRIGGER IF NOT EXISTS sessions_rev_{table}_{action.lower()}
                    AFTER {action} ON {table} BEGIN
                    INSERT INTO team_meta(key, value) VALUES('__sessions_rev__', '1')
                    ON CONFLICT(key) DO UPDATE SET value=CAST(CAST(value AS INTEGER)+1 AS TEXT);
                    END""")
    conn.execute("INSERT OR IGNORE INTO team_meta(key, value) VALUES('__sessions_rev__', '0')")
    harden_db_permissions(db_path)
    mark_schema_initialized('teams', db_path, conn=conn)


def _invalidate_cache(*, clear_detail_cache=True):
    global _write_rev, _session_stamp_cache
    with _lock:
        _write_rev += 1
        _runtime_cache['fingerprint'] = None
        _runtime_cache['active_team_ids'] = set()
        _ledger_stamp_cache['fingerprint'] = None
        _ledger_stamp_cache['stamps'] = {}
        _session_stamp_cache = (None, _EMPTY_STAMP_META)
        if clear_detail_cache:
            _team_session_cache.update(
                db_path=None,
                fingerprint=None,
                seeded_fp=None,
                entries=OrderedDict(),
            )
        _team_summary_cache.update(fingerprint=None, seeded_fp=None)
        _worker_history_known['db_id'] = None
        _worker_history_known['entries'] = OrderedDict()


def _db_fingerprint(db_path):
    """Return a stat+WAL+in-process-rev fingerprint for ``db_path``, or ``None`` if absent."""
    with _lock:
        try:
            main = os.lstat(db_path)
        except OSError:
            return None
        if not stat.S_ISREG(main.st_mode) or main.st_uid != os.getuid():
            raise PermissionError('unsafe teams.sqlite3 path')
        try:
            wal = os.lstat(str(db_path) + '-wal')
            if not stat.S_ISREG(wal.st_mode) or wal.st_uid != os.getuid():
                raise PermissionError('unsafe teams.sqlite3 sidecar')
            wal_ino, wal_mtime_ns, wal_size = wal.st_ino, wal.st_mtime_ns, wal.st_size
        except FileNotFoundError:
            wal_ino, wal_mtime_ns, wal_size = 0, 0, 0
        except PermissionError:
            raise
        except OSError:
            return None
        return (
            str(db_path),
            main.st_dev,
            main.st_ino,
            main.st_mtime_ns,
            main.st_size,
            wal_ino,
            wal_mtime_ns,
            wal_size,
            _write_rev,
        )


class _LedgerStamps(Mapping):
    """Immutable ledger index shared with the board signature reader."""

    _LEAF_SIZE = 8
    _HASH_BITS = 64

    def __init__(self, stamps=None):
        self._size = len(stamps) if stamps else 0
        self._root = self._partition(stamps or {}, 0)

    @classmethod
    def _partition(cls, values, shift):
        if len(values) <= cls._LEAF_SIZE or shift == cls._HASH_BITS:
            return values
        buckets = [{} for _ in range(16)]
        for sid, stamp in values.items():
            buckets[(hash(sid) >> shift) & 15][sid] = stamp
        return tuple(cls._partition(bucket, shift + 4) for bucket in buckets)

    def __getitem__(self, sid):
        node, key, shift = self._root, hash(sid), 0
        while isinstance(node, tuple):
            node = node[(key >> shift) & 15]
            shift += 4
        return node[sid]

    def __len__(self):
        return self._size

    def __iter__(self):
        def keys(node):
            if isinstance(node, tuple):
                for child in node:
                    yield from keys(child)
            else:
                yield from node
        return keys(self._root)

    def with_stamp(self, sid, value):
        # Copy one bounded hash path. Older board snapshots keep their values.
        node, key, shift = self._root, hash(sid), 0
        parents = []
        while isinstance(node, tuple):
            digit = (key >> shift) & 15
            parents.append((node, digit))
            node = node[digit]
            shift += 4
        if node.get(sid) == value:
            return self
        updated = _LedgerStamps()
        updated._size = self._size + (sid not in node)
        branch = self._partition({**node, sid: value}, shift)
        for parent, digit in reversed(parents):
            branch = (*parent[:digit], branch, *parent[digit + 1:])
        updated._root = branch
        return updated


@contextmanager
def _session_commit(conn, data_dir, sid, *, session=False, workers=False, ledger=None, entry=False):
    """Publish a provably local commit without relabelling intervening WAL writes."""
    global _write_rev
    if not conn.in_transaction:
        conn.execute('BEGIN IMMEDIATE')
    db_path = _db_file(data_dir)
    before = _db_fingerprint(db_path)
    version = conn.execute('PRAGMA data_version').fetchone()[0]
    changes = conn.total_changes
    previous_workers = (
        {row[0] for row in conn.execute(
            'SELECT worker_session_id FROM team_workers WHERE root_session_id=?', (sid,))}
        if workers and _runtime_cache['fingerprint'] == before else set()
    )
    with conn:
        yield
    if conn.total_changes == changes:
        return
    _write_rev += 1
    if before is None or before not in (
        _runtime_cache['fingerprint'], _ledger_stamp_cache['fingerprint'],
        _session_stamp_cache[0], _team_session_cache['fingerprint'],
        _team_summary_cache['fingerprint'],
    ):
        return
    # Another writer can win the gap after COMMIT. Reacquire without waiting,
    # and advance only snapshots based on the exact pre-commit fingerprint.
    timeout = conn.execute('PRAGMA busy_timeout').fetchone()[0]
    conn.execute('PRAGMA busy_timeout=0')
    try:
        conn.execute('BEGIN IMMEDIATE')
        if conn.execute('PRAGMA data_version').fetchone()[0] != version:
            return
        after = _db_fingerprint(db_path)
        if after is None or after[1:3] != before[1:3]:
            return
        _advance_session_caches(conn, before, after, sid, session=session, workers=workers,
                                ledger=ledger, entry=entry, previous_workers=previous_workers)
    except (sqlite3.Error, OSError, ValueError, AttributeError):
        # The write was committed. A later read may rebuild from the actual WAL.
        pass
    finally:
        try:
            if conn.in_transaction:
                conn.rollback()
        finally:
            conn.execute(f'PRAGMA busy_timeout={timeout}')


def _stamp_meta(state, formatting):
    status = state.get('status')
    worker = state.get('active_worker_sid')
    return (state.get('enabled', True) is True,
            status if isinstance(status, str) else None,
            worker if isinstance(worker, str) else None, *formatting)


def _formatting(config):
    return config['mode'], config['coordinator_role'], coordinator_role_id(config)


def _is_active_team_state(state):
    return state.get('enabled', True) is True and (
        state.get('status') in ('running', 'paused_checkpoint')
        or any(state.get(key) for key in ('checkpoint', 'stage_duration_notice', 'active_worker_sid', 'active_roles'))
    )


def _refresh_worker_links(conn, sid, previous_workers):
    hidden = _runtime_cache['hidden_workers']
    history = _runtime_cache['history_ids']
    workers = previous_workers | {row[0] for row in conn.execute(
        'SELECT worker_session_id FROM team_worker_history WHERE root_session_id=? '
        'UNION SELECT worker_session_id FROM team_workers WHERE root_session_id=?', (sid, sid),
    )}
    for worker in workers:
        if not worker:
            continue
        live = conn.execute(
            'SELECT root_session_id FROM team_workers WHERE worker_session_id=? '
            'AND root_session_id<>? ORDER BY rowid DESC LIMIT 1', (worker, worker),
        ).fetchone()
        if live:
            hidden[worker] = live[0]
            continue
        prior = conn.execute(
            'SELECT root_session_id, role_id FROM team_worker_history '
            'WHERE worker_session_id=? AND root_session_id<>?', (worker, worker),
        ).fetchone()
        if prior and ((prior['role_id'] or '').strip() or prior[0] in history):
            hidden[worker] = prior[0]
        else:
            hidden.pop(worker, None)


def _advance_session_caches(conn, before, after, sid, *, session, workers, ledger, entry, previous_workers):
    global _session_stamp_cache, _session_stamp_rev, _team_summary_rev
    runtime_current = _runtime_cache['fingerprint'] == before
    meta_current = _session_stamp_cache[0] == before
    ledger_current = ledger != 'rewrite' and _ledger_stamp_cache['fingerprint'] == before
    entry_current = _team_session_cache['fingerprint'] == before
    summary_current = _team_summary_cache['fingerprint'] == before
    if not (runtime_current or meta_current or ledger_current or entry_current or summary_current):
        return

    row = None
    state = None
    needs_state = (session and meta_current) or ((session or workers) and (runtime_current or summary_current))
    if sid and (needs_state or (session and ledger_current)):
        row = conn.execute(
            'SELECT config_json, state_json, updated_at FROM team_sessions WHERE root_session_id=?', (sid,),
        ).fetchone()
        if row and needs_state:
            state = json.loads(row['state_json'])

    config = None
    metadata = _session_stamp_cache[1]
    if sid and session and meta_current:
        metadata = dict(metadata)
        if row:
            config = _resolve_session_config(conn, json.loads(row['config_json']))
            metadata[sid] = _stamp_meta(state, _formatting(config))
        else:
            metadata.pop(sid, None)
        metadata = MappingProxyType(metadata)

    stamps = _ledger_stamp_cache['stamps']
    if sid and (session or ledger) and ledger_current:
        previous = stamps.get(sid, _EMPTY_LEDGER_STAMP)
        _, max_seq, count, state_hash = previous.split(':')
        if ledger == 'append':
            count = int(count) + 1
            max_seq = conn.execute('SELECT last_insert_rowid()').fetchone()[0]
        elif ledger == 'import':
            max_seq, count = conn.execute(
                'SELECT COALESCE(MAX(seq), 0), COUNT(*) FROM team_ledger WHERE root_session_id=?', (sid,),
            ).fetchone()
        if session:
            state_hash = f"{hash(row['state_json'] if row else '') & 0xffff:04x}"
        stamps = stamps.with_stamp(sid, _make_ledger_stamp(
            max_seq, count, state_hash, _ledger_stamp_cache.get('rewrite_rev'),
        ))

    if runtime_current and sid:
        history = _runtime_cache['history_ids']
        newly_attributed = bool(row or ledger) and sid not in history
        if newly_attributed:
            history.add(sid)
        if session or workers:
            team_ids, targets = _runtime_cache['team_ids'], _runtime_cache['single_targets']
            active_ids = _runtime_cache['active_team_ids']
            team_ids.discard(sid)
            active_ids.discard(sid)
            targets.pop(sid, None)
            if state is not None:
                if state.get('enabled', True) is True:
                    team_ids.add(sid)
                    if _is_active_team_state(state):
                        active_ids.add(sid)
                else:
                    role_id = state.get('single_model_role_id') or coordinator_role_id(json.loads(row['config_json']))
                    worker = conn.execute(
                        'SELECT worker_session_id FROM team_workers WHERE root_session_id=? AND role_id=?',
                        (sid, role_id),
                    ).fetchone()
                    if worker and worker[0]:
                        targets[sid] = worker[0]
        if workers or newly_attributed:
            _refresh_worker_links(conn, sid, previous_workers)

    if summary_current:
        cache = _team_summary_cache
        if sid and (session or workers):
            entries = dict(cache['entries'])
            signatures = cache['row_signatures']
            if row:
                worker_ids = tuple(conn.execute(
                    'SELECT role_id, worker_session_id FROM team_workers WHERE root_session_id=? ORDER BY role_id',
                    (sid,),
                ))
                signature = row['config_json'], row['state_json'], tuple(map(tuple, worker_ids))
                if signatures.get(sid) != signature:
                    snapshot = json.loads(row['config_json'])
                    config = config or _resolve_session_config(conn, snapshot, presets=cache['presets'])
                    updated = _team_summary_entry(config, snapshot, state, dict(worker_ids))
                    if entries.get(sid) != updated:
                        entries[sid] = updated
                    signatures[sid] = signature
            else:
                entries.pop(sid, None)
                signatures.pop(sid, None)
            if entries != cache['entries']:
                _team_summary_rev += 1
                cache['entries'] = MappingProxyType(entries)
        if cache['seeded_fp'] == before:
            cache['seeded_fp'] = after
        cache['fingerprint'] = after
        cache['sessions_rev'] = _sessions_revision(conn)

    if runtime_current:
        _runtime_cache['fingerprint'] = after
        _runtime_cache['sessions_rev'] = _sessions_revision(conn)
    if ledger_current:
        _ledger_stamp_cache.update(fingerprint=after, stamps=stamps, sessions_rev=_sessions_revision(conn))
        if ledger == 'append' and _ledger_stamp_cache.get('max_id') is not None:
            _ledger_stamp_cache['max_id'] = max(_ledger_stamp_cache['max_id'], max_seq)
            _ledger_stamp_cache['total_count'] += 1
        elif ledger and ledger != 'append':
            _ledger_stamp_cache['max_id'] = None
    if meta_current:
        _session_stamp_cache = (after, metadata)
        _session_stamp_rev = _sessions_revision(conn)
    if entry_current:
        cache = _team_session_cache
        entries = cache['entries']
        if session or workers or entry:
            for root in sid if isinstance(sid, tuple) else (sid,):
                entries.pop(root, None)
        elif ledger and entries.get(sid) is not None:
            updated = conn.execute(
                'SELECT updated_at FROM team_sessions WHERE root_session_id=?', (sid,),
            ).fetchone()
            if updated:
                entries[sid] = dict(entries[sid], updated_at=updated[0])
        if cache['seeded_fp'] == (before[0], before):
            cache['seeded_fp'] = (after[0], after)
        cache['fingerprint'] = after


def cache_stats():
    """Return current detailed-cache occupancy without exposing cached rows."""
    with _lock:
        return {'team_sessions': len(_team_session_cache['entries']), 'max_team_sessions': MAX_TEAM_SESSION_CACHE}


def _sessions_revision(conn):
    row = conn.execute("SELECT value FROM team_meta WHERE key='__sessions_rev__'").fetchone()
    return int(row[0]) if row else None


def _refresh_cache(data_dir=None):
    db_path = _db_file(data_dir)
    with _lock:
        fingerprint = _db_fingerprint(db_path)
        if fingerprint is None:
            _runtime_cache.update(db_path=str(db_path), fingerprint=None, team_ids=set(), active_team_ids=set(),
                                  history_ids=set(), single_targets={}, hidden_workers={})
            return
        if _runtime_cache['db_path'] == str(db_path) and _runtime_cache['fingerprint'] == fingerprint:
            return
        conn = None
        try:
            conn = _open_db(data_dir, write=False)
            if conn is None:
                return
            conn.execute('BEGIN')
            sessions_rev = _sessions_revision(conn)
            max_ledger_id = conn.execute('SELECT COALESCE(MAX(seq), 0) FROM team_ledger').fetchone()[0]
            if (sessions_rev is not None and _runtime_cache['fingerprint'] is not None
                    and _runtime_cache['fingerprint'][:3] == fingerprint[:3]
                    and _runtime_cache.get('sessions_rev') == sessions_rev
                    and _runtime_cache.get('max_ledger_id') is not None
                    and max_ledger_id >= _runtime_cache['max_ledger_id']):
                roots = {r[0] for r in conn.execute(
                    'SELECT DISTINCT root_session_id FROM team_ledger WHERE seq > ?',
                    (_runtime_cache['max_ledger_id'],))}
                if _db_fingerprint(db_path) == fingerprint:
                    _runtime_cache['history_ids'].update(roots)
                    _runtime_cache.update(fingerprint=fingerprint, max_ledger_id=max_ledger_id)
                return
            team_ids, active_team_ids, single_targets = set(), set(), {}
            workers = list(conn.execute('SELECT root_session_id, role_id, worker_session_id FROM team_workers'))
            worker_by_role = {(r['root_session_id'], r['role_id']): r['worker_session_id'] for r in workers}
            history_ids = {r['root_session_id'] for r in conn.execute('SELECT DISTINCT root_session_id FROM team_ledger')}
            for row in conn.execute('SELECT root_session_id, config_json, state_json FROM team_sessions'):
                sid = row['root_session_id']
                history_ids.add(sid)
                try:
                    state = json.loads(row['state_json'])
                    if state.get('enabled', True) is True:
                        team_ids.add(sid)
                        if _is_active_team_state(state):
                            active_team_ids.add(sid)
                    else:
                        role_id = state.get('single_model_role_id') or coordinator_role_id(json.loads(row['config_json']))
                        worker = worker_by_role.get((sid, role_id))
                        if worker:
                            single_targets[sid] = worker
                except (ValueError, AttributeError):
                    continue
            hidden = {}
            try:
                for r in conn.execute('SELECT root_session_id, worker_session_id, role_id FROM team_worker_history'):
                    if not r['worker_session_id'] or r['worker_session_id'] == r['root_session_id']:
                        continue
                    # Ignore legacy bogus entries recovered from non-team tags (e.g. deploy skip_context).
                    if not (r['role_id'] or '').strip() and r['root_session_id'] not in history_ids:
                        continue
                    hidden[r['worker_session_id']] = r['root_session_id']
            except sqlite3.OperationalError as exc:
                if str(exc) != 'no such table: team_worker_history':
                    raise
            for r in workers:
                if r['worker_session_id'] and r['worker_session_id'] != r['root_session_id']:
                    hidden[r['worker_session_id']] = r['root_session_id']
        except sqlite3.Error:
            # Keep the last complete snapshot and retry with the next caller.
            return
        finally:
            if conn is not None:
                conn.close()
        if _db_fingerprint(db_path) == fingerprint:
            _runtime_cache.update(db_path=str(db_path), fingerprint=fingerprint, team_ids=team_ids,
                                  active_team_ids=active_team_ids,
                                  history_ids=history_ids, single_targets=single_targets, hidden_workers=hidden,
                                  sessions_rev=sessions_rev, max_ledger_id=max_ledger_id)


def _cached_team_field(field, data_dir):
    with _lock:
        _refresh_cache(data_dir)
        if _runtime_cache['db_path'] != str(_db_file(data_dir)):
            return {}
        return _runtime_cache[field]


def runtime_flags(data_dir=None, *, candidates=None, active_only=False):
    """Read the requested runtime indexes in one cache check.

    An active-only read returns just the active index in the first slot.
    Otherwise the three slots contain enabled teams, team history and
    single-model targets, optionally limited to the candidate IDs.
    """
    with _lock:
        _refresh_cache(data_dir)
        if _runtime_cache['db_path'] != str(_db_file(data_dir)):
            return (frozenset(), frozenset(), {})
        if active_only:
            active = _runtime_cache['active_team_ids']
            return (frozenset(active if candidates is None else active.intersection(candidates)), frozenset(), {})
        if candidates is not None:
            team_ids, history_ids = _runtime_cache['team_ids'], _runtime_cache['history_ids']
            targets = _runtime_cache['single_targets']
            return (
                frozenset(sid for sid in candidates if sid in team_ids),
                frozenset(sid for sid in candidates if sid in history_ids),
                {sid: targets[sid] for sid in candidates if sid in targets},
            )
        return (
            frozenset(_runtime_cache['team_ids']),
            frozenset(_runtime_cache['history_ids']),
            dict(_runtime_cache['single_targets']),
        )


def active_team_session_ids(data_dir=None) -> frozenset[str]:
    """Snapshot the enabled teams with active orchestration or pending team state."""
    return runtime_flags(data_dir, active_only=True)[0]


_REQUIRED_SEED_MARKERS = frozenset({
    'seed_v1',
    'seed_daily_dev_v2',
    'seed_daily_dev_v3',
    'seed_daily_dev_v4',
    'seed_daily_dev_v5',
    'seed_daily_dev_v6',
    'seed_daily_dev_v7',
    'seed_daily_dev_v8',
    'seed_tiered_dev_v1',
    'seed_tiered_dev_v2',
    'seed_tiered_dev_v3',
    'seed_tiered_dev_v4',
    'seed_tiered_dev_v5',
    'seed_tiered_dev_v6',
    'seed_tiered_dev_v7',
    'seed_tiered_dev_v8',
    'seed_tiered_dev_v9',
    'seed_tiered_dev_v10',
    'seed_tiered_dev_v11',
    'seed_tiered_dev_research_role_v1',
    'seed_tiered_dev_entry_archive_v1',
    'seed_archive_multi_reader_v1',
    'seed_final_gate_medium_v1',
    'seed_final_gate_low_v1',
    'seed_stage_budget_soft_notice_v1',
    'seed_convergence_stall_v1',
    'seed_daily_dev_reviewer_gate_v1',
})
_SEED_CATALOG_MARKERS = _REQUIRED_SEED_MARKERS | {'seed_daily_dev_v1'}
_COMPANY_PRESET_MARKER = 'seed_tiered_dev_company_v1'
_TRIO_PRESET_MARKER = 'seed_tiered_dev_trio_v1'
_CLAUDE_V2_PRESET_MARKER = 'seed_tiered_dev_claude_v2'
_TIERED_DEV_AIDEN_EXEC_MARKER = 'seed_tiered_dev_aiden_exec_v1'
_OPERATOR_PERSONAL_APP_MARKER = 'seed_operator_personal_app_v1'
_COMPANY_DEEPSEEK_MANUAL_ROLE_MARKER = 'seed_company_deepseek_manual_v1'
_AIDEN_ONLY_AIU_FALLBACK_MARKER = 'seed_aiden_only_aiu_fallback_v1'
_CURRENT_SEED_MARKERS = _REQUIRED_SEED_MARKERS | {
    _COMPANY_PRESET_MARKER, _TRIO_PRESET_MARKER, _CLAUDE_V2_PRESET_MARKER, _TIERED_DEV_AIDEN_EXEC_MARKER, _OPERATOR_PERSONAL_APP_MARKER, _COMPANY_DEEPSEEK_MANUAL_ROLE_MARKER, _AIDEN_ONLY_AIU_FALLBACK_MARKER,
}


# Frozen v1 factory specification: never derive upgrade eligibility from a newer catalog.
_TIERED_DEV_CLAUDE_V1_SPEC_JSON = r'''
{
  "id": "tiered-dev-claude",
  "name": "私人claude 职级梯队",
  "description": "@2-2 一线首接，直接答疑或处理小修，复杂任务升级 @3-1，保留桌面和真机专用通道。",
  "mode": "dynamic",
  "coordinator_role": "3-1",
  "entry_role": "2-2",
  "max_hops": 20,
  "max_revisions": 2,
  "max_role_cycles": 3,
  "stage_budget_minutes": 90,
  "stage_budget_uncached_tokens": 10000000,
  "auto_resume_on_restart": true,
  "final_gate": {
    "enabled": true,
    "host": "auto",
    "harness": "cli",
    "model": "",
    "effort": "low",
    "max_rejections": 1
  },
  "research_route": {
    "mode": "role",
    "host": "claude",
    "harness": "cli",
    "model": "",
    "effort": "medium"
  },
  "roles": [
    {
      "id": "3-1",
      "mention": "3-1",
      "name": "高级架构师",
      "color": "#1e3a8a",
      "host": "claude",
      "harness": "cli",
      "model": "opus",
      "effort": "max",
      "level": "3-1",
      "permission_mode": "write",
      "archive_mode": "auto",
      "session_policy": "auto",
      "can_delegate": true,
      "review_gate": false,
      "pause_after": false,
      "enabled": true,
      "optional": false,
      "prompt": "亲自制定大改方案，统筹接口契约、跨端协作与最终验收，直到交付。"
    },
    {
      "id": "2-2",
      "mention": "2-2",
      "name": "方向技术骨干",
      "color": "#7c3aed",
      "host": "claude",
      "harness": "cli",
      "model": "opus",
      "effort": "high",
      "level": "2-2",
      "permission_mode": "write",
      "archive_mode": "auto",
      "session_policy": "auto",
      "can_delegate": true,
      "review_gate": false,
      "pause_after": false,
      "enabled": true,
      "optional": false,
      "prompt": "负责一线答疑、查证和局部小修。受委派时限于局部只读调研（mode=\"research\"）或独立审查（mode=\"review\"）。执行独立审查时只读 git diff 与 scope 改动文件及直接关联测试，PASS 用 3–5 行收口，REVISE 只列阻塞缺陷与最小改点。"
    },
    {
      "id": "2-1",
      "mention": "2-1",
      "name": "独立研发",
      "color": "#0f766e",
      "host": "codex",
      "harness": "cli",
      "model": "gpt-6.2-sol",
      "effort": "medium",
      "level": "2-1",
      "permission_mode": "write",
      "archive_mode": "auto",
      "session_policy": "auto",
      "can_delegate": false,
      "review_gate": false,
      "pause_after": false,
      "enabled": true,
      "optional": false,
      "prompt": "负责主力业务编码、核心模块和复杂重构，补齐必要单测并提供变更文件和自检结果。部署回测工单负责复杂部署与深层日志排障，回传原始证据。远程 SSH、查库或读日志须合并为 1–2 次批量脚本一次拉齐，严禁逐条发零散命令或用终端做时间换算。"
    },
    {
      "id": "1-2",
      "mention": "1-2",
      "name": "校招执行研发",
      "color": "#0284c7",
      "host": "codex",
      "harness": "cli",
      "model": "gpt-6.2-sol",
      "effort": "medium",
      "level": "1-2",
      "permission_mode": "write",
      "archive_mode": "auto",
      "session_policy": "auto",
      "can_delegate": false,
      "review_gate": false,
      "pause_after": false,
      "enabled": true,
      "optional": false,
      "prompt": "按明确文件边界完成 1–2 文件小修，或执行既定部署与回测脚本。收到只读调研工单时扫描代码和配置，回传精简现状与关键路径。远程 SSH、查库或读日志须合并为 1–2 次批量脚本一次拉齐，严禁逐条发零散命令或用终端做时间换算。"
    },
    {
      "id": "operator",
      "mention": "operator",
      "name": "电脑操作员",
      "color": "#059669",
      "host": "codex",
      "harness": "app",
      "model": "gpt-6.1-terra",
      "effort": "medium",
      "level": "1-2",
      "permission_mode": "standard",
      "archive_mode": "auto",
      "session_policy": "auto",
      "can_delegate": false,
      "review_gate": false,
      "pause_after": false,
      "enabled": true,
      "optional": false,
      "prompt": "负责 macOS 桌面应用与 Web 浏览器操作、点击、填表和终态截图，截图保存到工作区 .ui-audit/。Web 页面优先用内置浏览器，严禁干扰用户系统浏览器；若内置浏览器不可用，降级用独立临时目录无头浏览器完成核验并保存截图。回报操作步骤、实际现象和截图路径。严禁修改业务源码，手机真机和服务端日志排障由对应角色处理。"
    },
    {
      "id": "qa",
      "mention": "qa",
      "name": "App 测试员",
      "color": "#16a34a",
      "host": "codex",
      "harness": "cli",
      "model": "gpt-6.2-sol",
      "effort": "medium",
      "level": "1-2",
      "permission_mode": "standard",
      "archive_mode": "read_only",
      "session_policy": "auto",
      "can_delegate": false,
      "review_gate": false,
      "pause_after": false,
      "enabled": true,
      "optional": true,
      "prompt": "负责 Android 本地手机与云真机功能测试、装包交互和终态 UI 截图，截图保存到工作区 .ui-audit/。严禁修改业务源码，常规脚本回测交给 @1-2，复杂部署与深层排障交给 @2-1。用完云真机必须核验归还。"
    }
  ]
}
'''


def _tiered_dev_claude_v1_preset():
    return validate_team_config(json.loads(_TIERED_DEV_CLAUDE_V1_SPEC_JSON))


def _seed_tiered_dev_claude_v2(conn, now, catalog=None):
    """Upgrade only an exact v1 factory row, then remove only its exact v2 duplicate."""
    catalog = load_default_team_catalog() if catalog is None else catalog
    v2 = next(p for p in catalog['presets'] if p['id'] == 'tiered-dev-claude')
    row = conn.execute("SELECT spec_json FROM team_presets WHERE preset_id='tiered-dev-claude'").fetchone()
    current = None
    if row is not None:
        try:
            current = validate_team_config(json.loads(row['spec_json']))
        except (ValueError, TypeError, AttributeError):
            pass
    if current == _tiered_dev_claude_v1_preset():
        conn.execute("UPDATE team_presets SET spec_json=?, updated_at=? WHERE preset_id='tiered-dev-claude'",
                     (json.dumps(v2, ensure_ascii=False), now))
        current = v2
    if current == v2:
        duplicate = conn.execute("SELECT spec_json FROM team_presets WHERE preset_id='tiered-dev-2'").fetchone()
        if duplicate is not None:
            try:
                spec = json.loads(duplicate['spec_json'])
                if isinstance(spec, dict) and spec.get('name') == '职级研发梯队-claude版':
                    spec.update(id=v2['id'], name=v2['name'])
                    if validate_team_config(spec) == v2:
                        conn.execute("DELETE FROM team_presets WHERE preset_id='tiered-dev-2'")
            except (ValueError, TypeError, AttributeError):
                pass
    conn.execute("INSERT OR IGNORE INTO team_meta(key, value) VALUES(?, '1')", (_CLAUDE_V2_PRESET_MARKER,))


def _applied_seed_markers(conn):
    return {row['key'] for row in conn.execute('SELECT key FROM team_meta')}


def _seed_company_preset(conn, now, catalog=None):
    append = catalog is None
    catalog = load_default_team_catalog() if append else catalog
    for order, preset in enumerate(catalog['presets']):
        if preset['id'] == 'tiered-dev-company':
            conn.execute(
                'INSERT OR IGNORE INTO team_presets(preset_id, spec_json, sort_order, updated_at) '
                'SELECT ?, ?, COALESCE(?, MAX(sort_order) + 1, 0), ? FROM team_presets',
                (preset['id'], json.dumps(preset, ensure_ascii=False), None if append else order, now),
            )
            break
    conn.execute("INSERT OR IGNORE INTO team_meta(key, value) VALUES(?, '1')", (_COMPANY_PRESET_MARKER,))


def _seed_tiered_trio_presets(conn, now, catalog=None):
    """Add the private Claude ladder without rewriting customized catalog rows."""
    catalog = load_default_team_catalog() if catalog is None else catalog
    for preset_id, old_name, new_name in (
        ('tiered-dev', '研发职级梯队', '私人gemini 职级梯队'),
        ('tiered-dev-company', '研发职级梯队（公司渠道）', '公司gemini 职级梯队'),
    ):
        row = conn.execute('SELECT spec_json FROM team_presets WHERE preset_id=?', (preset_id,)).fetchone()
        if row is None:
            continue
        try:
            spec = json.loads(row['spec_json'])
        except (ValueError, TypeError):
            continue
        if isinstance(spec, dict) and spec.get('name') == old_name:
            spec['name'] = new_name
            conn.execute('UPDATE team_presets SET spec_json=?, updated_at=? WHERE preset_id=?',
                         (json.dumps(spec, ensure_ascii=False), now, preset_id))
    if not conn.execute("SELECT 1 FROM team_presets WHERE preset_id='tiered-dev-claude'").fetchone():
        preset = next(p for p in catalog['presets'] if p['id'] == 'tiered-dev-claude')
        anchor = conn.execute("SELECT sort_order FROM team_presets WHERE preset_id='tiered-dev'").fetchone()
        if anchor is not None:
            order = anchor['sort_order'] + 1
            conn.execute('UPDATE team_presets SET sort_order=sort_order+1 WHERE sort_order>?',
                         (anchor['sort_order'],))
        else:
            order = conn.execute('SELECT COALESCE(MAX(sort_order)+1, 0) FROM team_presets').fetchone()[0]
        conn.execute('INSERT OR IGNORE INTO team_presets(preset_id, spec_json, sort_order, updated_at) '
                     'VALUES(?,?,?,?)', (preset['id'], json.dumps(preset, ensure_ascii=False), order, now))
    conn.execute("INSERT OR IGNORE INTO team_meta(key, value) VALUES(?, '1')", (_TRIO_PRESET_MARKER,))


def _seed_tiered_dev_aiden_exec(conn, now):
    row = conn.execute("SELECT spec_json FROM team_presets WHERE preset_id='tiered-dev'").fetchone()
    if row:
        preset = json.loads(row[0])
        changed = False
        for role in preset.get('roles', []):
            rid = role.get('id')
            if rid not in {'2-1', '1-2', 'operator', 'qa'} or role.get('host') != 'codex':
                continue
            local = 'gpt-6.1-terra' if rid == 'operator' else 'gpt-6.2-sol'
            if role.get('model') not in ('', local) or any(role.get(k) for k in ('model_provider', 'codex_profile', 'fallback_channels')):
                continue
            # A custom harness/effort/prompt remains untouched.
            role.update(model='aiden_gw/' + ('gpt-6.1-terra' if rid == 'operator' else 'gpt-6.1-sol'),
                        model_provider='aiden_gw', codex_profile='',
                        fallback_channels=[dict(model=local, model_provider='', codex_profile='', effort='medium')])
            changed = True
        if changed:
            conn.execute("UPDATE team_presets SET spec_json=?, updated_at=? WHERE preset_id='tiered-dev'",
                         (json.dumps(preset, ensure_ascii=False), now))
    conn.execute("INSERT OR IGNORE INTO team_meta(key, value) VALUES(?, '1')", (_TIERED_DEV_AIDEN_EXEC_MARKER,))


_OPERATOR_COMPANY_CLI_FACTORY_PROMPT = '负责 macOS 桌面应用与 Web 浏览器操作、点击、填表和终态截图，截图保存到工作区 .ui-audit/。命令行模式下，需复用用户已登录 Mac Chrome 时使用 chrome_devtools，零干扰页面验收与截图使用 chrome_isolated（截图存工作区 .ui-audit/），严禁调用桌面端 node_repl；若报 DevToolsActivePort 缺失，清晰告知用户开启 Chrome 远程调试。回报操作步骤、实际现象和截图路径。严禁修改业务源码，手机真机和服务端日志排障由对应角色处理。'


def _seed_operator_personal_app(conn, now):
    """Upgrade only known operator channels; never rewrite session history or custom roles."""
    catalog = load_default_team_catalog()
    factory_company = next(p for p in catalog['presets'] if p['id'] == 'tiered-dev-company')
    factory_prompt = next(r['prompt'] for r in factory_company['roles'] if r['id'] == 'operator')
    aiden = dict(model='aiden_gw/gpt-6.1-terra', model_provider='aiden_gw', codex_profile='', effort='medium')
    for preset_id in ('tiered-dev-company', 'tiered-dev'):
        row = conn.execute('SELECT spec_json FROM team_presets WHERE preset_id=?', (preset_id,)).fetchone()
        if not row:
            continue
        try:
            preset = json.loads(row[0])
        except (TypeError, ValueError):
            continue
        if not isinstance(preset, dict):
            continue
        roles = preset.get('roles')
        if not isinstance(roles, list):
            continue
        role = next((r for r in roles if isinstance(r, dict) and r.get('id') == 'operator' and r.get('host') == 'codex'), None)
        changed = False
        if preset_id == 'tiered-dev-company':
            policy = preset.get('channel_policy')
            if not isinstance(policy, dict) or policy.get('mode') != 'company_only' or 'allow_operator_personal_app' in policy:
                continue
            policy['allow_operator_personal_app'] = True
            changed = True
            if role and (role.get('harness') != 'app' or role.get('model_provider') or role.get('codex_profile')
                         or str(role.get('model') or '').startswith('aiden_gw/')):
                targets = [t for t in role_company_channel_targets(role)
                           if t['model_provider'] or t['codex_profile'] or t['model'].startswith('aiden_gw/')]
                role.update(harness='app', model='gpt-6.1-terra', model_provider='', codex_profile='',
                            effort=role.get('effort') or 'medium', fallback_channels=targets[:4])
                if role.get('prompt') == _OPERATOR_COMPANY_CLI_FACTORY_PROMPT:
                    role['prompt'] = factory_prompt
        elif role:
            old_aiden = (role.get('model') == aiden['model'] and role.get('model_provider') == 'aiden_gw'
                         and not role.get('codex_profile'))
            old_local = (role.get('model') == 'gpt-6.1-terra' and not any(role.get(k) for k in
                         ('model_provider', 'codex_profile', 'fallback_channels')))
            if old_aiden or old_local:
                extras = [t for t in role_company_channel_targets(role)[1:]
                          if t['model_provider'] and (t['model'], t['model_provider'], t['codex_profile']) !=
                          (aiden['model'], 'aiden_gw', '')]
                role.update(harness='app', model='gpt-6.1-terra', model_provider='', codex_profile='',
                            fallback_channels=[dict(aiden, effort=role.get('effort') or 'medium'), *extras][:4])
                changed = True
        if changed:
            conn.execute('UPDATE team_presets SET spec_json=?, updated_at=? WHERE preset_id=?',
                         (json.dumps(preset, ensure_ascii=False), now, preset_id))
    conn.execute("INSERT OR IGNORE INTO team_meta(key, value) VALUES(?, '1')", (_OPERATOR_PERSONAL_APP_MARKER,))


def _seed_company_deepseek_manual(conn, now):
    """Append the manual company role without rewriting existing configuration or sessions."""
    row = conn.execute("SELECT spec_json FROM team_presets WHERE preset_id='tiered-dev-company'").fetchone()
    if row is not None:
        try:
            preset = json.loads(row['spec_json'])
        except (ValueError, TypeError):
            preset = None
        if isinstance(preset, dict):
            policy = preset.get('channel_policy')
            roles = preset.get('roles')
            if (isinstance(policy, dict) and policy.get('mode') == 'company_only'
                    and isinstance(roles, list) and not any(
                        isinstance(role, dict) and (role.get('id') == 'deepseek' or role.get('mention') == 'deepseek')
                        for role in roles)):
                factory = next(p for p in load_default_team_catalog()['presets'] if p['id'] == 'tiered-dev-company')
                role = next(r for r in factory['roles'] if r['id'] == 'deepseek')
                roles.append(copy.deepcopy(role))
                conn.execute("UPDATE team_presets SET spec_json=?, updated_at=? WHERE preset_id='tiered-dev-company'",
                             (json.dumps(preset, ensure_ascii=False), now))
    conn.execute("INSERT OR IGNORE INTO team_meta(key, value) VALUES(?, '1')", (_COMPANY_DEEPSEEK_MANUAL_ROLE_MARKER,))


def _clean_aiden_only_config(config, *, preset_id=''):
    """Pure channel upgrade, preserving every prompt and unrelated customization."""
    if not isinstance(config, dict):
        return config
    cleaned = copy.deepcopy(config)
    pid = config.get('id') or preset_id
    company = pid == 'tiered-dev-company'
    ladder = pid in {'tiered-dev', 'tiered-dev-company'}
    legacy_names = {'ark-connector', 'ark-coding-plan', 'arkcli-agent-plan', 'volcengine-coding-plan'}

    def legacy_target(target):
        return isinstance(target, dict) and (
            _agentplan_target_disabled(**{k: target.get(k) for k in ('model', 'model_provider', 'codex_profile')}) or any(
                _is_agentplan_channel_name(target.get(key)) or str(target.get(key) or '').lower() in legacy_names
                for key in ('model_provider', 'codex_profile')
            )
        )

    def clean_policy(policy):
        if not isinstance(policy, dict):
            return
        for key in ('allowed_providers', 'allowed_profiles', 'allowed_codex_profiles'):
            if isinstance(policy.get(key), list):
                policy[key] = [v for v in policy[key] if not _is_agentplan_channel_name(v)
                               and str(v).lower() not in legacy_names]
        if company:
            providers = policy.setdefault('allowed_providers', [])
            if 'aiden_gw' not in providers:
                providers.append('aiden_gw')

    clean_policy(cleaned.get('channel_policy'))
    factory = next((p for p in load_default_team_catalog()['presets'] if p['id'] == pid), {})
    factory_roles = {r['id']: r for r in factory.get('roles', [])}
    roles = cleaned.get('roles')
    roles = roles if isinstance(roles, list) else []
    for role in roles:
        if not isinstance(role, dict):
            continue
        rid = role.get('id')
        if legacy_target(role):
            original = factory_roles.get(rid, {'model': 'aiden_gw/gpt-6.1-sol', 'model_provider': 'aiden_gw',
                                                'codex_profile': '', 'host': 'codex', 'harness': 'cli'})
            for key in ('model', 'model_provider', 'codex_profile', 'host', 'harness'):
                role[key] = original.get(key, '')
        if isinstance(role.get('fallback_channels'), list):
            role['fallback_channels'] = [t for t in role['fallback_channels'] if isinstance(t, dict) and not legacy_target(t)
                and not (company and any(part.startswith('team-gpt-')
                                        for part in str(t.get('model') or '').lower().split('/')))]
        if not ladder or role.get('host') != 'codex':
            continue
        fallbacks = role.get('fallback_channels', [])
        if not isinstance(fallbacks, list):
            continue
        model = 'aiden_gw/aiu-gpt-6.1-sol'
        execution = rid in {'2-1', '1-2', 'qa'} and role.get('model') == 'aiden_gw/gpt-6.1-sol'
        terra_index = next((i for i, t in enumerate(fallbacks)
                            if t.get('model') == 'aiden_gw/gpt-6.1-terra'), None)
        operator = rid == 'operator' and (company or terra_index is not None)
        if not execution and not operator:
            continue
        effort = role.get('effort') or 'medium'
        def target(m):
            return dict(model=m, model_provider='aiden_gw', codex_profile='', effort=effort)
        if operator and terra_index is None:
            fallbacks = [target('aiden_gw/gpt-6.1-terra'), *fallbacks]
        seen = set()
        unique = []
        for item in fallbacks:
            key = tuple(item.get(k) or '' for k in ('model', 'model_provider', 'codex_profile'))
            if key not in seen:
                unique.append(item)
                seen.add(key)
        fallbacks = unique
        # Reinsert the mandatory fallback in order, retaining customized non-Plan targets.
        aiu = next((t for t in fallbacks if t.get('model') == model), target(model))
        fallbacks = [t for t in fallbacks if t.get('model') != model]
        if operator:
            terra_index = next(i for i, t in enumerate(fallbacks) if t.get('model') == 'aiden_gw/gpt-6.1-terra')
            # Both required channels must survive the four-target limit, in this order.
            if terra_index > 2:
                fallbacks.insert(2, fallbacks.pop(terra_index))
                terra_index = 2
            index = terra_index + 1
        else:
            index = next((i for i, t in enumerate(fallbacks) if t.get('model') == 'gpt-6.2-sol'), 0)
        index = min(index, 3)
        fallbacks.insert(index, aiu)
        role['fallback_channels'] = fallbacks[:4]
    for key in ('final_gate', 'research_route'):
        channel = cleaned.get(key)
        if legacy_target(channel):
            channel.update(model='', model_provider='', codex_profile='', host='codex', harness='cli')
    overrides = cleaned.get('_session_overrides')
    if isinstance(overrides, dict):
        clean_policy(overrides.get('channel_policy'))
        by_id = {r.get('id'): r for r in roles if isinstance(r, dict)}
        role_overrides = overrides.get('roles')
        if isinstance(role_overrides, dict):
            for rid, changes in role_overrides.items():
                if not isinstance(changes, dict):
                    continue
                combined = {**(by_id.get(rid) or {}), **changes, 'id': rid}
                upgraded = _clean_aiden_only_config({'id': pid, 'roles': [combined]})['roles'][0]
                for key in ('model', 'model_provider', 'codex_profile', 'host', 'harness', 'fallback_channels'):
                    if key in upgraded and (key in changes or upgraded.get(key) != combined.get(key)):
                        changes[key] = upgraded[key]
        for key in ('final_gate', 'research_route'):
            if legacy_target(overrides.get(key)):
                overrides[key].update(model='', model_provider='', codex_profile='', host='codex', harness='cli')
    return cleaned


def _seed_aiden_only_aiu_fallback(conn, now):
    for table, id_key, json_key in (('team_presets', 'preset_id', 'spec_json'),
                                    ('team_sessions', 'root_session_id', 'config_json')):
        for row in conn.execute(f'SELECT {id_key}, {json_key} FROM {table}').fetchall():
            try:
                config = json.loads(row[json_key])
            except (TypeError, ValueError):
                continue
            upgraded = _clean_aiden_only_config(config, preset_id=row[id_key] if table == 'team_presets' else '')
            if upgraded != config:
                conn.execute(f'UPDATE {table} SET {json_key}=?, updated_at=? WHERE {id_key}=?',
                             (json.dumps(upgraded, ensure_ascii=False), now, row[id_key]))
    conn.execute("INSERT OR IGNORE INTO team_meta(key, value) VALUES(?, '1')", (_AIDEN_ONLY_AIU_FALLBACK_MARKER,))


def _write_seed_catalog(conn, now):
    catalog = load_default_team_catalog()
    conn.executemany(
        'INSERT OR REPLACE INTO team_roles(role_id, spec_json, sort_order, updated_at) VALUES(?,?,?,?)',
        [(role['id'], json.dumps(role, ensure_ascii=False), idx, now)
         for idx, role in enumerate(catalog['roles'])],
    )
    conn.executemany(
        'INSERT OR REPLACE INTO team_presets(preset_id, spec_json, sort_order, updated_at) VALUES(?,?,?,?)',
        [(preset['id'], json.dumps(preset, ensure_ascii=False), idx, now)
         for idx, preset in enumerate(catalog['presets'])],
    )
    conn.executemany(
        "INSERT OR REPLACE INTO team_meta(key, value) VALUES(?, '1')",
        [(version,) for version in sorted(_SEED_CATALOG_MARKERS | {_COMPANY_PRESET_MARKER, _TRIO_PRESET_MARKER, _CLAUDE_V2_PRESET_MARKER, _TIERED_DEV_AIDEN_EXEC_MARKER, _OPERATOR_PERSONAL_APP_MARKER, _COMPANY_DEEPSEEK_MANUAL_ROLE_MARKER, _AIDEN_ONLY_AIU_FALLBACK_MARKER})],
    )


def ensure_seeded(data_dir=None):
    with _lock:
        conn = _open_db(data_dir, write=True)
        try:
            initial_markers = _applied_seed_markers(conn)
            if _CURRENT_SEED_MARKERS <= initial_markers:
                return
            now = time.time()
            conn.execute('BEGIN IMMEDIATE')
            with conn:
                applied = _applied_seed_markers(conn)
                if not {_COMPANY_PRESET_MARKER, _TRIO_PRESET_MARKER, _CLAUDE_V2_PRESET_MARKER, _TIERED_DEV_AIDEN_EXEC_MARKER, _OPERATOR_PERSONAL_APP_MARKER, _COMPANY_DEEPSEEK_MANUAL_ROLE_MARKER, _AIDEN_ONLY_AIU_FALLBACK_MARKER} <= initial_markers and (
                    'seed_v1' in applied
                    or conn.execute('SELECT 1 FROM team_presets LIMIT 1').fetchone()
                    or conn.execute('SELECT 1 FROM team_roles LIMIT 1').fetchone()
                ):
                    # Apply only missing additive migrations, isolated from legacy rewrites.
                    if _COMPANY_PRESET_MARKER not in applied:
                        _seed_company_preset(conn, now)
                    if _TRIO_PRESET_MARKER not in applied:
                        _seed_tiered_trio_presets(conn, now)
                    if _CLAUDE_V2_PRESET_MARKER not in applied:
                        _seed_tiered_dev_claude_v2(conn, now)
                    if _TIERED_DEV_AIDEN_EXEC_MARKER not in applied:
                        _seed_tiered_dev_aiden_exec(conn, now)
                    if _OPERATOR_PERSONAL_APP_MARKER not in applied:
                        _seed_operator_personal_app(conn, now)
                    if _COMPANY_DEEPSEEK_MANUAL_ROLE_MARKER not in applied:
                        _seed_company_deepseek_manual(conn, now)
                    if _AIDEN_ONLY_AIU_FALLBACK_MARKER not in applied:
                        _seed_aiden_only_aiu_fallback(conn, now)
                    _invalidate_cache(clear_detail_cache=False)
                    return
                if 'seed_v1' not in applied:
                    _write_seed_catalog(conn, now)
                    _seed_aiden_only_aiu_fallback(conn, now)
                    # The catalog already contains the intended defaults. Legacy
                    # migrations must not rewrite them, even on this first call.
                    applied |= _SEED_CATALOG_MARKERS
                elif 'seed_daily_dev_v2' not in applied:
                    existing_daily = conn.execute(
                        "SELECT spec_json FROM team_presets WHERE preset_id='daily-dev'"
                    ).fetchone()
                    clean_daily = validate_team_config(daily_dev_preset())
                    if not existing_daily:
                        conn.execute(
                            'INSERT OR REPLACE INTO team_presets(preset_id, spec_json, sort_order, updated_at) VALUES(?,?,?,?)',
                            (clean_daily['id'], json.dumps(clean_daily, ensure_ascii=False), -1, now),
                        )
                    conn.execute("INSERT OR REPLACE INTO team_meta(key, value) VALUES('seed_daily_dev_v1', '1')")
                    conn.execute("INSERT OR REPLACE INTO team_meta(key, value) VALUES('seed_daily_dev_v2', '1')")
                if 'seed_daily_dev_v3' not in applied:
                    _migrate_daily_dev_v3(conn, now)
                    conn.execute("INSERT OR REPLACE INTO team_meta(key, value) VALUES('seed_daily_dev_v3', '1')")
                if 'seed_daily_dev_v4' not in applied:
                    _migrate_daily_dev_v4(conn, now)
                    conn.execute("INSERT OR REPLACE INTO team_meta(key, value) VALUES('seed_daily_dev_v4', '1')")
                if 'seed_daily_dev_v5' not in applied:
                    _migrate_daily_dev_v5(conn, now)
                    conn.execute("INSERT OR REPLACE INTO team_meta(key, value) VALUES('seed_daily_dev_v5', '1')")
                if 'seed_daily_dev_v6' not in applied:
                    _migrate_daily_dev_v6(conn, now)
                    conn.execute("INSERT OR REPLACE INTO team_meta(key, value) VALUES('seed_daily_dev_v6', '1')")
                if 'seed_daily_dev_v7' not in applied:
                    _migrate_daily_dev_v7(conn, now)
                    conn.execute("INSERT OR REPLACE INTO team_meta(key, value) VALUES('seed_daily_dev_v7', '1')")
                if 'seed_tiered_dev_v1' not in applied:
                    preset = validate_team_config(tiered_dev_preset())
                    conn.execute(
                        'INSERT OR IGNORE INTO team_presets(preset_id, spec_json, sort_order, updated_at) '
                        'VALUES(?,?,(SELECT COALESCE(MAX(sort_order), -1) + 1 FROM team_presets),?)',
                        (preset['id'], json.dumps(preset, ensure_ascii=False), now),
                    )
                    conn.execute("INSERT OR IGNORE INTO team_meta(key, value) VALUES('seed_tiered_dev_v1', '1')")
                if 'seed_tiered_dev_v2' not in applied:
                    _migrate_tiered_dev_v2(conn, now)
                    conn.execute("INSERT OR IGNORE INTO team_meta(key, value) VALUES('seed_tiered_dev_v2', '1')")
                if 'seed_tiered_dev_entry_archive_v1' not in applied:
                    _migrate_tiered_dev_entry_archive_v1(conn, now)
                    conn.execute("INSERT OR IGNORE INTO team_meta(key, value) VALUES('seed_tiered_dev_entry_archive_v1', '1')")
                if 'seed_tiered_dev_v3' not in applied:
                    _migrate_tiered_dev_v3(conn, now)
                    conn.execute("INSERT OR IGNORE INTO team_meta(key, value) VALUES('seed_tiered_dev_v3', '1')")
                if 'seed_tiered_dev_v4' not in applied:
                    _migrate_tiered_dev_v4(conn, now)
                    conn.execute("INSERT OR IGNORE INTO team_meta(key, value) VALUES('seed_tiered_dev_v4', '1')")
                if 'seed_final_gate_medium_v1' not in applied:
                    _migrate_final_gate_medium_v1(conn, now)
                    conn.execute("INSERT OR IGNORE INTO team_meta(key, value) VALUES('seed_final_gate_medium_v1', '1')")
                if 'seed_convergence_stall_v1' not in applied:
                    _migrate_convergence_stall_v1(conn, now)
                    conn.execute("INSERT OR IGNORE INTO team_meta(key, value) VALUES('seed_convergence_stall_v1', '1')")
                if 'seed_daily_dev_reviewer_gate_v1' not in applied:
                    _migrate_daily_dev_reviewer_gate_v1(conn, now)
                    conn.execute("INSERT OR IGNORE INTO team_meta(key, value) VALUES('seed_daily_dev_reviewer_gate_v1', '1')")
                if 'seed_archive_multi_reader_v1' not in applied:
                    _migrate_archive_multi_reader_v1(conn, now)
                    conn.execute("INSERT OR IGNORE INTO team_meta(key, value) VALUES('seed_archive_multi_reader_v1', '1')")
                for version, preset_factory, previous_by_role in (
                    ('seed_daily_dev_v8', daily_dev_preset, {'lead': _DAILY_DEV_V7_FACTORY_LEAD_PROMPT}),
                    ('seed_tiered_dev_v5', tiered_dev_preset, {'2-2': _TIERED_DEV_V4_FACTORY_TRIAGE_PROMPT}),
                    (
                        'seed_tiered_dev_v6',
                        tiered_dev_preset,
                        {
                            '2-2': _TIERED_DEV_V5_FACTORY_TRIAGE_PROMPT,
                            '3-1': _TIERED_DEV_V5_FACTORY_ARCHITECT_PROMPT,
                        },
                    ),
                    (
                        'seed_tiered_dev_v7',
                        tiered_dev_preset,
                        {
                            '2-2': _TIERED_DEV_V6_FACTORY_TRIAGE_PROMPT,
                            '3-1': _TIERED_DEV_V6_FACTORY_ARCHITECT_PROMPT,
                        },
                    ),
                    (
                        'seed_tiered_dev_v8',
                        tiered_dev_preset,
                        {
                            '2-2': _TIERED_DEV_V7_FACTORY_TRIAGE_PROMPT,
                            '3-1': _TIERED_DEV_V7_FACTORY_ARCHITECT_PROMPT,
                        },
                    ),
                ):
                    if version in applied:
                        continue
                    preset = preset_factory()
                    preset_roles = {r['id']: r['prompt'] for r in preset['roles']}
                    replacements = {
                        role_id: ({' '.join(prev.split())}, preset_roles[role_id])
                        for role_id, prev in previous_by_role.items()
                    }
                    _upgrade_preset_role_prompts(conn, preset['id'], replacements, now)
                    conn.execute("INSERT OR IGNORE INTO team_meta(key, value) VALUES(?, '1')", (version,))
                if 'seed_tiered_dev_v9' not in applied:
                    factory = tiered_dev_preset()
                    replacements = {
                        role['id']: (
                            {' '.join(prompt.split()) for prompt in _TIERED_DEV_PRE_V9_FACTORY_PROMPTS[role['id']]},
                            role['prompt'],
                        )
                        for role in factory['roles'] if role['id'] in _TIERED_DEV_PRE_V9_FACTORY_PROMPTS
                    }
                    _upgrade_preset_role_prompts(
                        conn, factory['id'], replacements, now,
                        missing_fields={'research_route': factory['research_route']},
                    )
                    conn.execute("INSERT OR IGNORE INTO team_meta(key, value) VALUES('seed_tiered_dev_v9', '1')")
                if 'seed_tiered_dev_v10' not in applied:
                    factory = tiered_dev_preset()
                    replacements = {
                        role['id']: ({' '.join(_TIERED_DEV_V9_FACTORY_PROMPTS[role['id']].split())}, role['prompt'])
                        for role in factory['roles'] if role['id'] in _TIERED_DEV_V9_FACTORY_PROMPTS
                    }
                    _upgrade_preset_role_prompts(conn, factory['id'], replacements, now)
                    conn.execute("INSERT OR IGNORE INTO team_meta(key, value) VALUES('seed_tiered_dev_v10', '1')")
                if 'seed_tiered_dev_v11' not in applied:
                    _migrate_tiered_dev_v11(conn, now)
                    conn.execute("INSERT OR IGNORE INTO team_meta(key, value) VALUES('seed_tiered_dev_v11', '1')")
                if 'seed_tiered_dev_research_role_v1' not in applied:
                    _migrate_tiered_dev_research_role_v1(conn, now)
                    conn.execute("INSERT OR IGNORE INTO team_meta(key, value) VALUES('seed_tiered_dev_research_role_v1', '1')")
                if 'seed_final_gate_low_v1' not in applied:
                    _migrate_final_gate_low_v1(conn, now)
                    conn.execute("INSERT OR IGNORE INTO team_meta(key, value) VALUES('seed_final_gate_low_v1', '1')")
                if 'seed_stage_budget_soft_notice_v1' not in applied:
                    _migrate_stage_budget_soft_notice_v1(conn, now)
                    conn.execute(
                        "INSERT OR IGNORE INTO team_meta(key, value) VALUES('seed_stage_budget_soft_notice_v1', '1')"
                    )
                if _OPERATOR_PERSONAL_APP_MARKER not in _applied_seed_markers(conn):
                    _seed_operator_personal_app(conn, now)
                if _COMPANY_DEEPSEEK_MANUAL_ROLE_MARKER not in _applied_seed_markers(conn):
                    _seed_company_deepseek_manual(conn, now)
        finally:
            conn.close()
        # The new revision invalidates detail reads without evicting their cache
        # from a slim read that happens to trigger a legacy catalog migration.
        _invalidate_cache(clear_detail_cache=False)


def _is_legacy_tiered_2_1_high_role(role):
    """Return True when `role` is tiered-dev `2-1` on default Codex model with legacy `high` effort."""
    if not isinstance(role, dict) or role.get('id') != '2-1':
        return False
    if str(role.get('host') or '').strip().lower() != 'codex':
        return False
    if str(role.get('model') or '').strip().lower() not in ('', 'gpt-6.2-sol'):
        return False
    return str(role.get('effort') or '').strip().lower() == 'high'


def _migrate_tiered_dev_v11(conn, now):
    """Non-destructively lower tiered-dev `2-1` default effort from `high` to `medium`."""
    row = conn.execute("SELECT spec_json FROM team_presets WHERE preset_id='tiered-dev'").fetchone()
    if not row:
        return
    try:
        preset = json.loads(row['spec_json'])
        raw_roles = preset.get('roles') if isinstance(preset, dict) else None
    except (TypeError, ValueError):
        return
    if not isinstance(raw_roles, list) or not raw_roles:
        return
    changed = False
    for role in raw_roles:
        if _is_legacy_tiered_2_1_high_role(role):
            role['effort'] = 'medium'
            changed = True
    if changed:
        conn.execute(
            "UPDATE team_presets SET spec_json=?, updated_at=? WHERE preset_id='tiered-dev'",
            (json.dumps(preset, ensure_ascii=False), now),
        )


def _migrate_tiered_dev_research_role_v1(conn, now):
    """Migrate unmodified legacy tiered-dev research_route to role mode while keeping custom routes."""
    row = conn.execute("SELECT spec_json FROM team_presets WHERE preset_id='tiered-dev'").fetchone()
    if not row:
        return
    try:
        preset = json.loads(row['spec_json'])
    except (TypeError, ValueError):
        return
    if not isinstance(preset, dict):
        return
    if preset.get('research_route') == _LEGACY_TIERED_DEV_RESEARCH_ROUTE:
        preset['research_route'] = dict(TIERED_DEV_DEFAULT_RESEARCH_ROUTE)
        conn.execute(
            "UPDATE team_presets SET spec_json=?, updated_at=? WHERE preset_id='tiered-dev'",
            (json.dumps(preset, ensure_ascii=False), now),
        )


def _upgrade_preset_role_prompts(conn, preset_id, replacements, now, *, missing_fields=None):
    """Replace unmodified factory role prompts and fill absent preset fields."""
    row = conn.execute('SELECT spec_json FROM team_presets WHERE preset_id=?', (preset_id,)).fetchone()
    if not row:
        return
    try:
        preset = json.loads(row['spec_json'])
        raw_roles = preset.get('roles') if isinstance(preset, dict) else None
    except (TypeError, ValueError):
        return
    if not isinstance(raw_roles, list) or not raw_roles:
        return
    additions = {key: value for key, value in (missing_fields or {}).items() if key not in preset}
    preset.update(additions)
    changed = bool(additions)
    for role in raw_roles:
        if not isinstance(role, dict):
            continue
        spec = replacements.get(role.get('id'))
        prompt = role.get('prompt')
        if not spec or not isinstance(prompt, str):
            continue
        expected_norms, updated_prompt = spec
        if ' '.join(_strip_legacy_acceptance_prompt(prompt).split()) in expected_norms:
            role['prompt'] = updated_prompt
            changed = True
    if changed:
        conn.execute(
            'UPDATE team_presets SET spec_json=?, updated_at=? WHERE preset_id=?',
            (json.dumps(preset, ensure_ascii=False), now, preset_id),
        )


def _migrate_tiered_dev_v3(conn, now):
    """Non-destructively upgrade unmodified v2 `tiered-dev` `operator` prompt."""
    latest_roles = {r['id']: r['prompt'] for r in validate_team_config(tiered_dev_preset())['roles']}
    _upgrade_preset_role_prompts(
        conn,
        'tiered-dev',
        {
            'operator': (frozenset({_DAILY_DEV_V6_FACTORY_OPERATOR_PROMPT_NORMALIZED}), latest_roles['operator']),
        },
        now,
    )


def _migrate_tiered_dev_v4(conn, now):
    """Upgrade the factory first-line prompt while preserving catalog customizations."""
    latest_roles = {r['id']: r['prompt'] for r in validate_team_config(tiered_dev_preset())['roles']}
    _upgrade_preset_role_prompts(
        conn,
        'tiered-dev',
        {
            '2-2': (frozenset({_TIERED_DEV_V3_FACTORY_TRIAGE_PROMPT_NORMALIZED}), latest_roles['2-2']),
        },
        now,
    )


def _migrate_daily_dev_v7(conn, now):
    """Non-destructively upgrade unmodified v6 `daily-dev` `lead` and `operator` prompts."""
    latest_roles = {r['id']: r['prompt'] for r in validate_team_config(daily_dev_preset())['roles']}
    _upgrade_preset_role_prompts(
        conn,
        'daily-dev',
        {
            'lead': (frozenset({_DAILY_DEV_V6_FACTORY_LEAD_PROMPT_NORMALIZED}), latest_roles['lead']),
            'operator': (frozenset({_DAILY_DEV_V6_FACTORY_OPERATOR_PROMPT_NORMALIZED}), latest_roles['operator']),
        },
        now,
    )


def _migrate_tiered_dev_v2(conn, now):
    row = conn.execute("SELECT spec_json FROM team_presets WHERE preset_id='tiered-dev'").fetchone()
    if not row:
        return
    try:
        preset = json.loads(row['spec_json'])
    except json.JSONDecodeError:
        return
    optional_fields = ('research_route', 'stage_budget_minutes', 'stage_budget_uncached_tokens')
    legacy = validate_team_config(_tiered_dev_v1_preset())
    legacy.pop('entry_role')
    for key in optional_fields:
        legacy.pop(key, None)
    if isinstance(preset, dict) and {key: value for key, value in preset.items() if key not in optional_fields} == legacy:
        latest = validate_team_config(tiered_dev_preset())
        latest.update({key: preset[key] for key in optional_fields if key in preset})
        conn.execute(
            "UPDATE team_presets SET spec_json=?, updated_at=? WHERE preset_id='tiered-dev'",
            (json.dumps(latest, ensure_ascii=False), now),
        )


def _migrate_tiered_dev_entry_archive_v1(conn, now):
    row = conn.execute("SELECT spec_json FROM team_presets WHERE preset_id='tiered-dev'").fetchone()
    if not row:
        return
    try:
        preset = json.loads(row['spec_json'])
    except (TypeError, ValueError):
        return
    roles = preset.get('roles') if isinstance(preset, dict) else None
    if not isinstance(roles, list):
        return
    valid_roles = [role for role in roles if isinstance(role, dict) and role.get('id')]
    entry = next((role for role in valid_roles if role['id'] == '2-2'), None)
    if entry and entry.get('archive_mode') == 'read_only' and (
        entry.get('can_delegate') is True
        or str(preset.get('entry_role') or '').lstrip('@') in {entry['id'], entry.get('mention')}
    ):
        entry['archive_mode'] = 'auto'
        conn.execute(
            "UPDATE team_presets SET spec_json=?, updated_at=? WHERE preset_id='tiered-dev'",
            (json.dumps(preset, ensure_ascii=False), now),
        )


def _is_unmodified_v5_ops_role(role):
    """Return True when `role` is the unmodified factory v5 `ops` template with `high` effort."""
    if not isinstance(role, dict) or role.get('id') != 'ops':
        return False
    if str(role.get('host') or '').strip().lower() != 'codex':
        return False
    if str(role.get('effort') or '').strip().lower() != 'high':
        return False
    prompt = role.get('prompt')
    return (
        isinstance(prompt, str)
        and ' '.join(prompt.split()) == _DAILY_DEV_V5_FACTORY_OPS_PROMPT_NORMALIZED
    )


def _migrate_daily_dev_v6(conn, now):
    """Non-destructively lower unmodified factory `ops` default effort from `high` to `medium`."""
    row = conn.execute("SELECT spec_json FROM team_presets WHERE preset_id='daily-dev'").fetchone()
    if row:
        try:
            preset = json.loads(row['spec_json'])
            raw_roles = preset.get('roles') if isinstance(preset, dict) else None
        except (TypeError, ValueError):
            preset = None
            raw_roles = None
        if isinstance(raw_roles, list) and raw_roles:
            changed = False
            for role in raw_roles:
                if _is_unmodified_v5_ops_role(role):
                    role['effort'] = 'medium'
                    changed = True
            if changed:
                conn.execute(
                    "UPDATE team_presets SET spec_json=?, updated_at=? WHERE preset_id='daily-dev'",
                    (json.dumps(preset, ensure_ascii=False), now),
                )
    role_row = conn.execute("SELECT spec_json FROM team_roles WHERE role_id='ops'").fetchone()
    if role_row:
        try:
            role_spec = json.loads(role_row['spec_json'])
        except (TypeError, ValueError):
            role_spec = None
        if _is_unmodified_v5_ops_role(role_spec):
            role_spec['effort'] = 'medium'
            conn.execute(
                "UPDATE team_roles SET spec_json=?, updated_at=? WHERE role_id='ops'",
                (json.dumps(role_spec, ensure_ascii=False), now),
            )


def _migrate_daily_dev_v5(conn, now):
    """Non-destructively upgrade unmodified v3/v4 `lead` and v4 `reviewer` prompts."""
    row = conn.execute("SELECT spec_json FROM team_presets WHERE preset_id='daily-dev'").fetchone()
    if not row:
        return
    try:
        preset = json.loads(row['spec_json'])
        if not isinstance(preset, dict):
            return
        raw_roles = preset.get('roles')
        if not isinstance(raw_roles, list) or not raw_roles:
            return
    except (TypeError, ValueError):
        return
    latest_roles = {r['id']: r['prompt'] for r in validate_team_config(daily_dev_preset())['roles']}
    lead_factory_norms = frozenset({
        _DAILY_DEV_V3_FACTORY_LEAD_PROMPT_NORMALIZED,
        _DAILY_DEV_V4_FACTORY_LEAD_PROMPT_NORMALIZED,
    })
    changed = False
    for role in raw_roles:
        if not isinstance(role, dict):
            continue
        rid = role.get('id')
        prompt = role.get('prompt')
        if not isinstance(prompt, str):
            continue
        norm = ' '.join(_strip_legacy_acceptance_prompt(prompt).split())
        if rid == 'lead' and norm in lead_factory_norms:
            role['prompt'] = latest_roles['lead']
            changed = True
        elif rid == 'reviewer' and norm == _DAILY_DEV_V4_FACTORY_REVIEWER_PROMPT_NORMALIZED:
            role['prompt'] = latest_roles['reviewer']
            changed = True
    if changed:
        conn.execute(
            "UPDATE team_presets SET spec_json=?, updated_at=? WHERE preset_id='daily-dev'",
            (json.dumps(preset, ensure_ascii=False), now),
        )


def _migrate_daily_dev_v4(conn, now):
    """Non-destructively upgrade unmodified v3 factory `lead` prompt without touching customizations."""
    row = conn.execute("SELECT spec_json FROM team_presets WHERE preset_id='daily-dev'").fetchone()
    if not row:
        return
    try:
        preset = json.loads(row['spec_json'])
        raw_roles = preset.get('roles')
        if not isinstance(raw_roles, list) or not raw_roles:
            return
    except (TypeError, ValueError):
        return
    latest_lead_prompt = validate_team_config(daily_dev_preset())['roles'][0]['prompt']
    changed = False
    for role in raw_roles:
        if not isinstance(role, dict) or role.get('id') != 'lead':
            continue
        prompt = role.get('prompt')
        if isinstance(prompt, str) and ' '.join(_strip_legacy_acceptance_prompt(prompt).split()) == _DAILY_DEV_V3_FACTORY_LEAD_PROMPT_NORMALIZED:
            role['prompt'] = latest_lead_prompt
            changed = True
    if changed:
        conn.execute(
            "UPDATE team_presets SET spec_json=?, updated_at=? WHERE preset_id='daily-dev'",
            (json.dumps(preset, ensure_ascii=False), now),
        )


def _migrate_daily_dev_v3(conn, now):
    latest = validate_team_config(daily_dev_preset())
    templates = {role['id']: role for role in latest['roles']}
    new_ids = {'researcher', 'ops', 'qa'}
    for order, (role_id, template) in enumerate(templates.items(), 6):
        if role_id not in new_ids:
            continue
        conn.execute(
            'INSERT OR IGNORE INTO team_roles(role_id, spec_json, sort_order, updated_at) VALUES(?,?,?,?)',
            (role_id, json.dumps(template, ensure_ascii=False), order, now),
        )
    row = conn.execute("SELECT spec_json FROM team_presets WHERE preset_id='daily-dev'").fetchone()
    if not row:
        return
    try:
        preset = json.loads(row['spec_json'])
        raw_roles = preset['roles']
        if not isinstance(raw_roles, list) or not raw_roles:
            return
        roles = {role['id']: role for role in raw_roles}
        if len(roles) != len(raw_roles):
            return
        mentions = {role['mention'].strip().lstrip('@').casefold() for role in raw_roles}
    except (KeyError, TypeError, ValueError, AttributeError):
        # Leave unreadable or malformed saved presets intact.
        return
    for role_id, template in templates.items():
        mention = template['mention'].casefold()
        if role_id in new_ids and role_id not in roles and mention not in mentions and len(roles) < 12:
            roles[role_id] = template
            mentions.add(mention)
    reviewer = roles.get('reviewer') or {}
    if reviewer.get('host') == 'antigravity' and reviewer.get('harness') == 'app':
        reviewer['harness'] = 'auto'
    lead = roles.get('lead') or {}
    prompt = lead.get('prompt')
    if isinstance(prompt, str) and ' '.join(prompt.split()) in _DAILY_DEV_LEGACY_LEAD_PROMPTS_NORMALIZED:
        lead['prompt'] = templates['lead']['prompt']
    preset['roles'] = [roles[role_id] for role_id in templates if role_id in roles]
    preset['roles'].extend(role for role_id, role in roles.items() if role_id not in templates)
    preset.setdefault('final_gate', dict(DEFAULT_FINAL_GATE))
    preset.setdefault('max_role_cycles', latest['max_role_cycles'])
    preset.setdefault('stage_budget_minutes', latest['stage_budget_minutes'])
    preset.setdefault('stage_budget_uncached_tokens', latest['stage_budget_uncached_tokens'])
    conn.execute(
        "UPDATE team_presets SET spec_json=?, updated_at=? WHERE preset_id='daily-dev'",
        (json.dumps(preset, ensure_ascii=False), now),
    )


def _is_legacy_factory_final_gate(gate):
    return (
        isinstance(gate, dict)
        and gate.get('effort') in ('xhigh', 'medium')
        and gate.get('host') == 'auto'
        and gate.get('model', '') == ''
        and gate.get('enabled') is True
    )


def _migrate_final_gate_medium_v1(conn, now):
    """Non-destructively migrate unmodified factory final_gate effort from xhigh to medium."""
    for preset_id in ('daily-dev', 'tiered-dev'):
        row = conn.execute('SELECT spec_json FROM team_presets WHERE preset_id=?', (preset_id,)).fetchone()
        if not row:
            continue
        try:
            preset = json.loads(row['spec_json'])
        except (TypeError, ValueError):
            continue
        if not isinstance(preset, dict):
            continue
        gate = preset.get('final_gate')
        if _is_legacy_factory_final_gate(gate) and gate.get('effort') == 'xhigh':
            gate['effort'] = 'medium'
            conn.execute(
                'UPDATE team_presets SET spec_json=?, updated_at=? WHERE preset_id=?',
                (json.dumps(preset, ensure_ascii=False), now, preset_id),
            )


def _migrate_final_gate_low_v1(conn, now):
    """Non-destructively migrate unmodified factory final_gate defaults to low effort & 1 max rejection."""
    for preset_id in ('daily-dev', 'tiered-dev'):
        row = conn.execute('SELECT spec_json FROM team_presets WHERE preset_id=?', (preset_id,)).fetchone()
        if not row:
            continue
        try:
            preset = json.loads(row['spec_json'])
        except (TypeError, ValueError):
            continue
        if not isinstance(preset, dict):
            continue
        gate = preset.get('final_gate')
        if _is_legacy_factory_final_gate(gate):
            gate['effort'] = 'low'
            if gate.get('max_rejections') == 2:
                gate['max_rejections'] = 1
            conn.execute(
                'UPDATE team_presets SET spec_json=?, updated_at=? WHERE preset_id=?',
                (json.dumps(preset, ensure_ascii=False), now, preset_id),
            )


def _migrate_convergence_stall_v1(conn, now):
    """Replace the old factory limit without rewriting other preset fields."""
    rows = conn.execute(
        "SELECT preset_id, spec_json FROM team_presets WHERE preset_id IN ('daily-dev', 'tiered-dev')"
    ).fetchall()
    for row in rows:
        try:
            preset = json.loads(row['spec_json'])
        except (TypeError, ValueError):
            continue
        if isinstance(preset, dict) and preset.get('max_role_cycles') == 6:
            preset['max_role_cycles'] = 3
            conn.execute(
                'UPDATE team_presets SET spec_json=?, updated_at=? WHERE preset_id=?',
                (json.dumps(preset, ensure_ascii=False), now, row['preset_id']),
            )


def _migrate_stage_budget_soft_notice_v1(conn, now):
    """Non-destructively raise unmodified factory uncached token safety cap from 3.5M to 10M."""
    rows = conn.execute(
        "SELECT preset_id, spec_json FROM team_presets WHERE preset_id IN ('daily-dev', 'tiered-dev')"
    ).fetchall()
    for row in rows:
        try:
            preset = json.loads(row['spec_json'])
        except (TypeError, ValueError):
            continue
        if isinstance(preset, dict) and preset.get('stage_budget_uncached_tokens') == _LEGACY_STAGE_BUDGET_UNCACHED_TOKENS:
            preset['stage_budget_uncached_tokens'] = DEFAULT_STAGE_BUDGET_UNCACHED_TOKENS
            conn.execute(
                'UPDATE team_presets SET spec_json=?, updated_at=? WHERE preset_id=?',
                (json.dumps(preset, ensure_ascii=False), now, row['preset_id']),
            )


def _is_unmodified_legacy_qa_role(role):
    """Return True when ``role`` is the unmodified factory ``qa`` role with legacy ``skip_context``."""
    if not isinstance(role, dict) or role.get('id') != 'qa':
        return False
    if str(role.get('archive_mode') or '').strip().lower() != 'skip_context':
        return False
    if str(role.get('host') or '').strip().lower() != 'codex':
        return False
    if str(role.get('permission_mode') or '').strip().lower() != 'standard':
        return False
    prompt = role.get('prompt')
    return isinstance(prompt, str) and ' '.join(prompt.split()) == _FACTORY_QA_PROMPT_NORMALIZED


def _migrate_archive_multi_reader_v1(conn, now):
    """Non-destructively upgrade unmodified legacy ``qa`` role ``archive_mode`` to ``read_only``."""
    for preset_id in ('daily-dev', 'tiered-dev'):
        row = conn.execute('SELECT spec_json FROM team_presets WHERE preset_id=?', (preset_id,)).fetchone()
        if not row:
            continue
        try:
            preset = json.loads(row['spec_json'])
            raw_roles = preset.get('roles') if isinstance(preset, dict) else None
        except (TypeError, ValueError):
            continue
        if not isinstance(raw_roles, list) or not raw_roles:
            continue
        changed = False
        for role in raw_roles:
            if _is_unmodified_legacy_qa_role(role):
                role['archive_mode'] = 'read_only'
                changed = True
        if changed:
            conn.execute(
                'UPDATE team_presets SET spec_json=?, updated_at=? WHERE preset_id=?',
                (json.dumps(preset, ensure_ascii=False), now, preset_id),
            )
    role_row = conn.execute("SELECT spec_json FROM team_roles WHERE role_id='qa'").fetchone()
    if role_row:
        try:
            role_spec = json.loads(role_row['spec_json'])
        except (TypeError, ValueError):
            role_spec = None
        if _is_unmodified_legacy_qa_role(role_spec):
            role_spec['archive_mode'] = 'read_only'
            conn.execute(
                "UPDATE team_roles SET spec_json=?, updated_at=? WHERE role_id='qa'",
                (json.dumps(role_spec, ensure_ascii=False), now),
            )


def _migrate_daily_dev_reviewer_gate_v1(conn, now):
    """Enable verdicts for the saved read-only reviewer in the daily-dev preset."""
    row = conn.execute("SELECT spec_json FROM team_presets WHERE preset_id='daily-dev'").fetchone()
    if not row:
        return
    try:
        preset = json.loads(row['spec_json'])
    except (TypeError, ValueError):
        return
    roles = preset.get('roles') if isinstance(preset, dict) else None
    if not isinstance(roles, list):
        return
    reviewer = next((r for r in roles if isinstance(r, dict) and r.get('id') == 'reviewer'), None)
    if reviewer and reviewer.get('permission_mode') == 'read_only' and reviewer.get('review_gate') is False:
        reviewer['review_gate'] = True
        conn.execute(
            "UPDATE team_presets SET spec_json=?, updated_at=? WHERE preset_id='daily-dev'",
            (json.dumps(preset, ensure_ascii=False), now),
        )


def reset_seed_catalog(data_dir=None):
    with _lock:
        conn = _open_db(data_dir, write=True)
        try:
            now = time.time()
            conn.execute('BEGIN IMMEDIATE')
            with conn:
                _record_legacy_session_overrides(conn)
                conn.execute('DELETE FROM team_roles')
                conn.execute('DELETE FROM team_presets')
                _write_seed_catalog(conn, now)
        finally:
            conn.close()
        _invalidate_cache()
    return load_catalog(data_dir)


def normalize_role_level(value):
    level = value.strip().lower().removeprefix('l') if isinstance(value, str) else ''
    return level if level in VALID_ROLE_LEVELS else ''


_VALID_FALLBACK_EFFORTS = ('', 'low', 'medium', 'high', 'xhigh')


def _codex_channel_name(value, label):
    if value is None or value == '':
        return ''
    if not isinstance(value, str) or not _CODEX_CHANNEL_NAME_RE.fullmatch(value):
        raise ValueError(f'{label}需为 1–64 位字母、数字、点、下划线或连字符')
    return value


def _normalize_fallback_channels(raw_list):
    if raw_list is None:
        return []
    if not isinstance(raw_list, list):
        raise ValueError('备选通道需为列表')
    if len(raw_list) > 4:
        raise ValueError('备选通道最多配置 4 项')
    channels = []
    seen = set()
    for item in raw_list:
        if not isinstance(item, Mapping):
            raise ValueError('备选通道条目格式不正确')
        model = str(item.get('model') or '').strip()[:120]
        model_provider = _codex_channel_name(item.get('model_provider'), '备选通道服务商')
        codex_profile = _codex_channel_name(item.get('codex_profile'), '备选通道档案')
        effort = str(item.get('effort') or '').strip().lower()
        if effort not in _VALID_FALLBACK_EFFORTS:
            raise ValueError(f'备选通道思考力度不支持：{effort}')
        if not model and not model_provider and not codex_profile:
            continue
        key = (model, model_provider, codex_profile, effort)
        if key in seen:
            continue
        seen.add(key)
        channels.append({
            'model': model,
            'model_provider': model_provider,
            'codex_profile': codex_profile,
            'effort': effort,
        })
    return channels


def role_company_channel_targets(role):
    """Return ordered [primary, *fallback_channels] targets for a role."""
    role_map = role if isinstance(role, Mapping) else {}
    primary_effort = str(role_map.get('effort') or '').strip().lower()
    primary = {
        'model': str(role_map.get('model') or '').strip()[:120],
        'model_provider': str(role_map.get('model_provider') or '').strip(),
        'codex_profile': str(role_map.get('codex_profile') or '').strip(),
        'effort': primary_effort,
    }
    targets = [primary]
    seen = {(primary['model'], primary['model_provider'], primary['codex_profile'], primary['effort'])}
    raw_fallbacks = role_map.get('fallback_channels')
    if isinstance(raw_fallbacks, list):
        for item in raw_fallbacks:
            if not isinstance(item, Mapping):
                continue
            model = str(item.get('model') or '').strip()[:120]
            model_provider = str(item.get('model_provider') or '').strip()
            codex_profile = str(item.get('codex_profile') or '').strip()
            if not model and not model_provider and not codex_profile:
                continue
            effort = str(item.get('effort') or '').strip().lower() or primary_effort
            key = (model, model_provider, codex_profile, effort)
            if key in seen:
                continue
            seen.add(key)
            targets.append({
                'model': model,
                'model_provider': model_provider,
                'codex_profile': codex_profile,
                'effort': effort,
            })
    return targets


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
    session_policy = str(raw.get('session_policy') or 'auto').strip().lower()
    if session_policy not in VALID_SESSION_POLICIES:
        session_policy = 'auto'
    color = str(raw.get('color') or '#2563eb').strip()
    if not HEX_COLOR_RE.fullmatch(color):
        color = '#2563eb'
    prompt = _strip_legacy_acceptance_prompt(str(raw.get('prompt') or '')).strip()[:6000]
    fallback_channels = (
        _normalize_fallback_channels(raw.get('fallback_channels'))
        if host == 'codex' and raw.get('fallback_channels') is not None
        else []
    )
    spec = {
        'id': role_id,
        'mention': mention,
        'name': name,
        'color': color,
        'host': host,
        'harness': harness,
        'model': model,
        'codex_profile': _codex_channel_name(raw.get('codex_profile'), 'Codex 档案') if host == 'codex' else '',
        'model_provider': _codex_channel_name(raw.get('model_provider'), 'Codex 服务商') if host == 'codex' else '',
        'effort': effort,
        'level': normalize_role_level(raw.get('level')),
        'permission_mode': permission_mode,
        'archive_mode': archive_mode,
        'session_policy': session_policy,
        'can_delegate': bool(raw.get('can_delegate', False)),
        'review_gate': bool(raw.get('review_gate', False)),
        'pause_after': bool(raw.get('pause_after', False)),
        'enabled': bool(raw.get('enabled', True)),
        'optional': bool(raw.get('optional', False)),
        'prompt': prompt,
    }
    manual_only = raw.get('manual_only')
    if manual_only is not None and not isinstance(manual_only, bool):
        raise ValueError('仅手动 @ 触发配置需为布尔值')
    if manual_only is True:
        spec['manual_only'] = True
    if fallback_channels:
        spec['fallback_channels'] = fallback_channels
    return spec


def resolve_role_session_policy(team_config, role_spec, *, is_coordinator=False, is_root_worker=False):
    """Resolve effective worker session lifecycle policy (`'reuse'`, `'fresh'`, or `'reuse_within_turn'`)."""
    if is_coordinator or is_root_worker:
        return 'reuse'
    role = role_spec if isinstance(role_spec, dict) else {}
    explicit = str(role.get('session_policy') or '').strip().lower()
    if explicit in ('fresh', 'reuse'):
        return explicit
    return 'reuse_within_turn'


def resolve_role_archive_mode(team_config, role_spec, *, is_coordinator=False, is_root_worker=False):
    """Resolve effective Problem Archive policy mode for a team role."""
    role = role_spec if isinstance(role_spec, dict) else {}
    explicit = str(role.get('archive_mode') or '').strip().lower()
    team_mode = str((team_config or {}).get('mode') or 'dynamic').strip().lower()
    root_controller = is_root_worker or (team_mode != 'pipeline' and is_coordinator)
    if explicit == 'disabled' or (explicit in VALID_ARCHIVE_MODES and explicit != 'auto'):
        if (explicit == 'read_only' and root_controller
                and is_independent_single_agent_entry(team_config, role.get('id'))):
            return 'coordinator_write'
        return explicit
    return 'coordinator_write' if root_controller else 'read_only'


def supports_interactive_archive_binding(host, harness):
    """Return True when the coordinator channel can show an interactive board question card.

    Codex `cli` runs through `codex app-server` with `request_user_input` enabled,
    so it is interactive on Tower; only `claude -p` and `agy -p` (`cli`) are non-interactive.
    """
    norm_host = str(host or '').strip().lower()
    norm_harness = str(harness or 'auto').strip().lower() or 'auto'
    return norm_harness != 'cli' or norm_host == 'codex'


def archive_policy_harness(host, harness, *, archive_mode='read_only'):
    """Return the harness reported to Problem Archive for interactivity gating."""
    norm_harness = str(harness or 'auto').strip().lower() or 'auto'
    if (
        archive_mode == 'coordinator_write'
        and norm_harness == 'cli'
        and supports_interactive_archive_binding(host, norm_harness)
    ):
        return 'app'
    return norm_harness


def active_roles(team_config):
    """Return roles currently enabled for execution in `team_config` (falling back to all if none enabled)."""
    roles = (team_config or {}).get('roles') or []
    enabled = [r for r in roles if r.get('enabled', True)]
    return enabled or list(roles)


def is_manual_only_role(role):
    return isinstance(role, Mapping) and bool(role.get('manual_only'))


def delegatable_roles(team_config):
    return [role for role in active_roles(team_config) if not is_manual_only_role(role)]


def active_operator_role(team_config):
    return next(
        (role for role in active_roles(team_config)
         if role['id'] in _OPERATOR_ROLE_IDS and role.get('enabled', True)),
        None,
    )


def normalize_final_gate(raw):
    if not isinstance(raw, dict):
        return dict(DEFAULT_FINAL_GATE)
    enabled = raw.get('enabled')
    host = raw.get('host')
    model = raw.get('model')
    effort = raw.get('effort')
    limit = raw.get('max_rejections')
    gate = {
        'enabled': enabled if isinstance(enabled, bool) else DEFAULT_FINAL_GATE['enabled'],
        'host': host if host in ('auto', *VALID_HOSTS) else DEFAULT_FINAL_GATE['host'],
        'harness': 'cli',
        'model': model.strip()[:120] if isinstance(model, str) else '',
        'effort': effort if effort in ('low', 'medium', 'high', 'xhigh') else DEFAULT_FINAL_GATE['effort'],
        'max_rejections': max(0, min(3, limit)) if type(limit) is int else DEFAULT_FINAL_GATE['max_rejections'],
    }
    if gate['host'] in ('auto', 'codex'):
        gate.update(_optional_codex_channels(raw))
    return gate


def normalize_research_route(raw):
    if not isinstance(raw, dict):
        return dict(DEFAULT_RESEARCH_ROUTE)
    mode = raw.get('mode')
    host = raw.get('host')
    harness = raw.get('harness')
    model = raw.get('model')
    effort = raw.get('effort')
    route = {
        'mode': mode if mode in ('role', 'custom') else DEFAULT_RESEARCH_ROUTE['mode'],
        'host': host if host in VALID_HOSTS else DEFAULT_RESEARCH_ROUTE['host'],
        'harness': harness if harness in VALID_HARNESS else DEFAULT_RESEARCH_ROUTE['harness'],
        'model': model[:120].strip() if isinstance(model, str) else DEFAULT_RESEARCH_ROUTE['model'],
        'effort': effort if effort in ('', 'low', 'medium', 'high', 'xhigh', 'max') else DEFAULT_RESEARCH_ROUTE['effort'],
    }
    if route['host'] == 'codex':
        route.update(_optional_codex_channels(raw))
    return route


def _optional_codex_channels(raw):
    channels = {}
    for field, label in (('codex_profile', 'Codex 档案'), ('model_provider', 'Codex 服务商')):
        name = _codex_channel_name(raw.get(field), label)
        if name:
            channels[field] = name
    return channels


def _normalize_stage_budget(value, default, maximum):
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return default
    try:
        return max(0, min(maximum, int(value)))
    except ValueError:
        return default


def normalize_channel_policy(raw):
    if raw is None:
        raw = {}
    if not isinstance(raw, Mapping):
        raise ValueError('编队渠道策略格式不正确')
    mode = raw.get('mode', 'default')
    if mode not in ('default', 'company_only'):
        raise ValueError('不支持的编队渠道模式')
    on_unavailable = raw.get('on_unavailable', 'pause' if mode == 'company_only' else 'fallback')
    if on_unavailable not in ('pause', 'fallback'):
        raise ValueError('不支持的渠道不可用处理方式')
    policy = {'mode': mode, 'on_unavailable': on_unavailable}
    allow_app = raw.get('allow_operator_personal_app')
    if allow_app is not None and not isinstance(allow_app, bool):
        raise ValueError('仅电脑操作员允许个人桌面 App 配置需为布尔值')
    if mode == 'company_only' and allow_app is True:
        policy['allow_operator_personal_app'] = True
    for key, label in (('allowed_providers', '允许的服务商'), ('allowed_profiles', '允许的档案')):
        values = raw.get(key, [])
        if not isinstance(values, list):
            raise ValueError(f'{label}需为列表')
        names = [_codex_channel_name(value, label) for value in values]
        if '' in names:
            raise ValueError(f'{label}不可为空')
        policy[key] = list(dict.fromkeys(names))
    return policy


def team_channel_policy(team_cfg):
    return normalize_channel_policy((team_cfg or {}).get('channel_policy'))


def is_company_only_team(team_cfg):
    return team_channel_policy(team_cfg)['mode'] == 'company_only'


def company_channel_on_unavailable(team_cfg):
    return team_channel_policy(team_cfg)['on_unavailable']


def is_operator_role_id(role_id):
    return isinstance(role_id, str) and bool(role_id.strip()) and base_role_id(role_id.strip()) in _OPERATOR_ROLE_IDS


def is_operator_role(role):
    return isinstance(role, Mapping) and is_operator_role_id(role.get('id'))


def allows_operator_personal_app(team_cfg):
    policy = team_channel_policy(team_cfg)
    return policy['mode'] == 'company_only' and bool(policy.get('allow_operator_personal_app'))


def is_operator_personal_app_channel(team_cfg, role):
    """Identify the personal desktop primary independently of this step's authorization."""
    if (not is_operator_role(role) or role.get('host') != 'codex'
            or str(role.get('harness') or 'auto').strip().lower() != 'app'):
        return False
    model = str(role.get('model') or '').strip()
    if any(part.startswith('team-gpt-') for part in model.lower().split('/')):
        return False
    if str(role.get('model_provider') or '').strip() or str(role.get('codex_profile') or '').strip():
        return False
    policy = team_channel_policy(team_cfg)
    prefix, separator, _ = model.partition('/')
    return not (_is_agentplan_model(model) or (separator and prefix in (
        *policy['allowed_providers'], 'aiden_gw', 'openai', 'volcengine-coding-plan', 'arkcli-agent-plan')))


def is_company_operator_app_exempt(team_cfg, role, *, harness_override=None, action_mode=None):
    if not allows_operator_personal_app(team_cfg) or not is_operator_personal_app_channel(team_cfg, role):
        return False
    if (role.get('permission_mode') == 'read_only' or role.get('coordinator_delegate_only')
            or role.get('review_gate') or role.get('workflow_read_only')):
        return False
    if str(action_mode or role.get('action_mode') or '').strip().lower() in {'review', 'plan'}:
        return False
    return str(harness_override or role.get('harness') or 'auto').strip().lower() == 'app'


def _is_agentplan_model(model):
    value = str(model or '').strip().lower()
    return value.startswith('agentplan/') or '/agentplan/' in value


def _is_agentplan_channel_name(value):
    value = re.sub(r'[_\s]+', '-', str(value or '').strip().lower())
    return 'agentplan' in value or 'agent-plan' in value or value == 'ark-connector'


def _agentplan_target_disabled(*, model='', model_provider='', codex_profile='', profile_provider=''):
    prefix, separator, _ = str(model or '').partition('/')
    return _is_agentplan_model(model) or any(
        _is_agentplan_channel_name(value)
        for value in (model_provider, codex_profile, profile_provider, prefix if separator else '')
    )


_AGENTPLAN_DISABLED_REASON = '已停用 Agent Plan 渠道模型，请改用 Aiden 渠道'


def is_allowed_company_target(team_cfg, *, host, model='', model_provider='', codex_profile='', profile_provider=''):
    policy = team_channel_policy(team_cfg)
    if policy['mode'] != 'company_only':
        return True, ''
    if _agentplan_target_disabled(model=model, model_provider=model_provider,
                                  codex_profile=codex_profile, profile_provider=profile_provider):
        return False, _AGENTPLAN_DISABLED_REASON
    if host != 'codex':
        return False, '公司渠道仅允许使用 Codex 命令行'
    if any(part.startswith('team-gpt-') for part in str(model or '').strip().lower().split('/')):
        return False, '公司渠道禁止使用共享订阅模型'

    providers = policy['allowed_providers']
    prefix, separator, suffix = str(model or '').partition('/')
    encoded_provider = prefix if separator and prefix in (*providers, 'aiden_gw', 'openai') else ''
    if encoded_provider and not suffix:
        return False, '服务商后缺少模型名称'
    if model_provider and encoded_provider and model_provider != encoded_provider:
        return False, '模型前缀与指定服务商不一致'
    provider = model_provider or encoded_provider
    if 'openai' in (provider, profile_provider):
        return False, '公司渠道禁止使用官方 Codex 服务商'
    if provider and provider not in providers:
        return False, '指定的服务商不在公司渠道允许列表内'
    if codex_profile:
        if codex_profile not in policy['allowed_profiles']:
            return False, '指定的档案不在公司渠道允许列表内'
        if profile_provider and providers and profile_provider not in providers:
            return False, '档案使用的服务商不在公司渠道允许列表内'
        return True, ''
    if provider in providers:
        return True, ''
    return False, '请指定允许的公司档案或服务商'


def validate_company_session_config(team_cfg):
    """Reject company-locked session configs whose active roles cannot run on company Codex CLI."""
    if not is_company_only_team(team_cfg):
        return
    bad_roles = [
        f"@{role.get('mention') or role.get('id')}"
        for role in active_roles(team_cfg)
        if role.get('host') != 'codex'
    ]
    if bad_roles:
        joined = '、'.join(bad_roles[:3])
        suffix = f' 等 {len(bad_roles)} 个角色' if len(bad_roles) > 3 else ''
        raise ValueError(
            f'当前编队锁定了公司渠道，但启用角色 {joined}{suffix} 不是 Codex 命令行；请重新选择编队模板或调整角色宿主。'
        )


def _normalize_single_agent_options(raw, mode):
    options = {}
    for key in ('single_agent_default_entry', 'auto_steward_handoff', 'chunk_self_repair_enabled'):
        value = raw.get(key)
        options[key] = value if isinstance(value, bool) else mode == 'dynamic'
    options['execution_steward_enabled'] = raw.get('execution_steward_enabled') is not False
    options['entry_role_pinned'] = raw.get('entry_role_pinned') is True
    options['chunk_self_repair_max_rounds'] = _normalize_stage_budget(
        raw.get('chunk_self_repair_max_rounds'), 2, 2)
    hosts = raw.get('native_readonly_subagent_hosts')
    options['native_readonly_subagent_hosts'] = list(dict.fromkeys(
        host.strip().lower() for host in (hosts if isinstance(hosts, list) else [])
        if isinstance(host, str) and host.strip()))
    return options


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
    auto_enabled = [r for r in enabled_roles if not is_manual_only_role(r)] or enabled_roles
    coord = str(raw.get('coordinator_role') or '').strip().lstrip('@')
    valid_mentions = {r['mention']: r['mention'] for r in enabled_roles}
    valid_ids = {r['id']: r['mention'] for r in enabled_roles}
    if coord in valid_mentions:
        coordinator_role = valid_mentions[coord]
    elif coord in valid_ids:
        coordinator_role = valid_ids[coord]
    else:
        delegator = next((r['mention'] for r in auto_enabled if r.get('can_delegate')), None)
        coordinator_role = delegator or auto_enabled[0]['mention']
    entry = str(raw.get('entry_role') or '').strip().lstrip('@')
    entry_role = valid_mentions.get(entry) or valid_ids.get(entry) or (
        coordinator_role if any(r['mention'] == coordinator_role for r in auto_enabled) else auto_enabled[0]['mention']
    )
    try:
        max_hops = max(1, min(40, int(raw.get('max_hops', 12))))
    except (TypeError, ValueError):
        max_hops = 12
    try:
        max_revisions = max(0, min(5, int(raw.get('max_revisions', 2))))
    except (TypeError, ValueError):
        max_revisions = 2
    try:
        raw_cycle = raw.get('max_role_cycles', 3)
        max_role_cycles = max(0, min(20, int(3 if raw_cycle is None or raw_cycle == '' else raw_cycle)))
    except (TypeError, ValueError):
        max_role_cycles = 3
    auto_resume_on_restart = raw.get('auto_resume_on_restart', True) is not False
    config = {
        'id': preset_id,
        'name': name,
        'description': description,
        'mode': mode,
        'coordinator_role': coordinator_role,
        'entry_role': entry_role,
        **_normalize_single_agent_options(raw, mode),
        'max_hops': max_hops,
        'max_revisions': max_revisions,
        'max_role_cycles': max_role_cycles,
        'stage_budget_minutes': _normalize_stage_budget(
            raw.get('stage_budget_minutes'), DEFAULT_STAGE_BUDGET_MINUTES, 1440,
        ),
        'stage_budget_uncached_tokens': _normalize_stage_budget(
            raw.get('stage_budget_uncached_tokens'), DEFAULT_STAGE_BUDGET_UNCACHED_TOKENS, 100_000_000,
        ),
        'auto_resume_on_restart': auto_resume_on_restart,
        **({'auto_chain': raw.get('auto_chain') is not False} if 'auto_chain' in raw else {}),
        **({'orchestration_cow_enabled': bool(raw.get('orchestration_cow_enabled'))}
           if 'orchestration_cow_enabled' in raw else {}),
        **({'orchestration_control_enabled': bool(raw.get('orchestration_control_enabled'))}
           if 'orchestration_control_enabled' in raw else {}),
        **({'sync_auto_review': raw['sync_auto_review']}
           if isinstance(raw.get('sync_auto_review'), bool) else {}),
        'final_gate': normalize_final_gate(raw.get('final_gate')),
        **({'proposal_review': {
            key: value for key, value in raw['proposal_review'].items()
            if key in {'enabled', 'timeout', 'max_rejections'} and isinstance(value, (bool, str, int, float))
        }} if isinstance(raw.get('proposal_review'), dict) else {}),
        'research_route': normalize_research_route(raw.get('research_route')),
        **({'channel_policy': normalize_channel_policy(raw['channel_policy'])}
           if raw.get('channel_policy') is not None else {}),
        'roles': roles,
    }

    return config


def load_default_team_catalog(path=None):
    """Read and normalize the bundled catalog; give callers their own copy."""
    global _default_catalog_cache
    source = Path(DEFAULT_TEAM_CATALOG_PATH if path is None else path)
    with _lock:
        try:
            source = source.resolve()
            info = source.stat()
            cache_key = (str(source), info.st_mtime_ns, info.st_size)
            if _default_catalog_cache is not None and _default_catalog_cache[0] == cache_key:
                return copy.deepcopy(_default_catalog_cache[1])

            raw = json.loads(source.read_text(encoding='utf-8'))
            if not isinstance(raw, dict) or type(raw.get('schema_version')) is not int or raw['schema_version'] != 1:
                raise ValueError('schema_version 必须为 1')

            catalog = {'schema_version': 1}
            for key, validate in (('roles', validate_role_spec), ('presets', validate_team_config)):
                items = raw.get(key)
                if not isinstance(items, list) or not items:
                    raise ValueError(f'{key} 必须是非空列表')
                catalog[key] = [validate(item) for item in items]
                if len({item['id'] for item in catalog[key]}) != len(items):
                    raise ValueError(f'{key} 含重复 ID')
        except OSError as exc:
            raise RuntimeError(f'无法读取默认多 Agent 编排目录 {source}：{exc}') from exc
        except ValueError as exc:
            raise ValueError(f'默认多 Agent 编排目录格式错误 {source}：{exc}') from exc

        _default_catalog_cache = (cache_key, catalog)
        return copy.deepcopy(catalog)


def _session_preset(conn, preset_id):
    row = conn.execute('SELECT spec_json FROM team_presets WHERE preset_id=?', (preset_id,)).fetchone()
    if row:
        try:
            return validate_team_config(json.loads(row['spec_json']))
        except ValueError:
            pass
    return None


def _role_index(config):
    return {role['id']: role for role in config['roles']}


def _changed_fields(config, baseline):
    return {key: value for key, value in config.items() if value != baseline.get(key)}


def _configured_entry_role_id(config):
    key = (config or {}).get('entry_role')
    role_id = _role_id_for_key(config or {}, key) if key else None
    return role_id or coordinator_role_id(config or {})


def _session_overrides(config, baseline):
    overrides = _changed_fields(config, baseline)
    for key in ('id', 'roles'):
        overrides.pop(key, None)
    for key, role_id in (('coordinator_role', coordinator_role_id), ('entry_role', _configured_entry_role_id)):
        if role_id(config) == role_id(baseline):
            overrides.pop(key, None)
        else:
            overrides[key] = config[key]

    for key in ('final_gate', 'research_route'):
        if key in overrides:
            overrides[key] = _changed_fields(config[key], baseline[key])

    roles = _role_index(config)
    base_roles = _role_index(baseline)
    # A null value removes a role. An added role carries its full spec.
    role_changes = {rid: None for rid in base_roles if rid not in roles}
    for rid, spec in roles.items():
        changes = _changed_fields(spec, base_roles[rid]) if rid in base_roles else spec
        if changes:
            role_changes[rid] = changes
    if role_changes:
        overrides['roles'] = role_changes
    inherited_order = [rid for rid in base_roles if rid in roles] + [rid for rid in roles if rid not in base_roles]
    if list(roles) != inherited_order:
        overrides['role_order'] = list(roles)
    return overrides


def _legacy_session_overrides(config, baseline, snapshot):
    """Infer intent for rows saved before the session recorded explicit overrides."""
    overrides = _session_overrides(config, baseline)
    for key in ('research_route', 'stage_budget_minutes', 'stage_budget_uncached_tokens'):
        if key not in snapshot:
            overrides.pop(key, None)
    preset_id = config['id']
    if preset_id not in ('daily-dev', 'tiered-dev'):
        return overrides
    tiered = preset_id == 'tiered-dev'
    factory = validate_team_config(tiered_dev_preset() if tiered else daily_dev_preset())
    early_tiered = validate_team_config(_tiered_dev_v1_preset()) if tiered else None
    for key in tuple(overrides.keys() - {'roles', 'role_order', 'final_gate', 'research_route',
                                        'stage_budget_minutes', 'stage_budget_uncached_tokens',
                                        'entry_role', 'coordinator_role'}):
        if config[key] == factory.get(key) or (early_tiered and config[key] == early_tiered.get(key)):
            overrides.pop(key)
    if config['max_role_cycles'] == 6:
        overrides.pop('max_role_cycles', None)

    for key, role_id in (('coordinator_role', coordinator_role_id), ('entry_role', _configured_entry_role_id)):
        if role_id(config) == role_id(factory):
            overrides.pop(key, None)

    gate = overrides.get('final_gate', {})
    if _is_legacy_factory_final_gate(config['final_gate']):
        gate.pop('effort', None)
        if config['final_gate'].get('max_rejections') == 2:
            gate.pop('max_rejections', None)
    for key in tuple(gate):
        if config['final_gate'][key] == DEFAULT_FINAL_GATE[key]:
            gate.pop(key)
    if not gate:
        overrides.pop('final_gate', None)
    if tiered and config.get('research_route') == _LEGACY_TIERED_DEV_RESEARCH_ROUTE:
        overrides.pop('research_route', None)

    roles = _role_index(config)
    factory_roles = _role_index(factory)
    early_roles = _role_index(early_tiered) if early_tiered else {}
    factory_prompts = {
        **_TIERED_DEV_PRE_V9_FACTORY_PROMPTS,
        'operator': (_DAILY_DEV_V6_FACTORY_OPERATOR_PROMPT, _DAILY_DEV_OPERATOR_PROMPT),
        '2-2': (_TIERED_DEV_V3_FACTORY_TRIAGE_PROMPT_NORMALIZED, _TIERED_DEV_V4_FACTORY_TRIAGE_PROMPT,
                _TIERED_DEV_V5_FACTORY_TRIAGE_PROMPT, *_TIERED_DEV_PRE_V9_FACTORY_PROMPTS['2-2'],
                _TIERED_DEV_V9_FACTORY_PROMPTS['2-2']),
        '3-1': (_TIERED_DEV_V5_FACTORY_ARCHITECT_PROMPT, *_TIERED_DEV_PRE_V9_FACTORY_PROMPTS['3-1'],
                _TIERED_DEV_V9_FACTORY_PROMPTS['3-1']),
    } if tiered else {
        'lead': (*_DAILY_DEV_LEGACY_LEAD_PROMPTS, _DAILY_DEV_V3_FACTORY_LEAD_PROMPT,
                 _DAILY_DEV_V4_FACTORY_LEAD_PROMPT, _DAILY_DEV_V6_FACTORY_LEAD_PROMPT,
                 _DAILY_DEV_V7_FACTORY_LEAD_PROMPT),
        'operator': (_DAILY_DEV_V6_FACTORY_OPERATOR_PROMPT, _DAILY_DEV_OPERATOR_PROMPT),
        'ops': (_DAILY_DEV_V5_FACTORY_OPS_PROMPT,),
        'reviewer': (_DAILY_DEV_V4_FACTORY_REVIEWER_PROMPT,),
    }
    if early_roles and roles.get('2-2') == early_roles['2-2'] and _configured_entry_role_id(config) == coordinator_role_id(early_tiered):
        overrides.pop('entry_role', None)
    role_changes = overrides.get('roles', {})
    base_roles = _role_index(baseline)
    for rid, changes in list(role_changes.items()):
        if changes is None or rid not in base_roles or rid not in factory_roles:
            continue
        spec = roles[rid]
        factory_role = factory_roles[rid]
        early_role = early_roles.get(rid, {})
        for key in tuple(changes):
            if spec[key] == factory_role[key] or (spec == early_role and key in early_role):
                changes.pop(key)
        prompts = (*factory_prompts.get(rid, ()), factory_role['prompt'], early_role.get('prompt', factory_role['prompt']))
        if ' '.join(spec['prompt'].split()) in {' '.join(prompt.split()) for prompt in prompts}:
            changes.pop('prompt', None)
        if not tiered and _is_unmodified_v5_ops_role(spec):
            changes.pop('effort', None)
        if tiered and _is_legacy_tiered_2_1_high_role(spec):
            changes.pop('effort', None)
        if _is_unmodified_legacy_qa_role(spec):
            changes.pop('archive_mode', None)
        if (not tiered and rid == 'reviewer' and spec.get('permission_mode') == 'read_only'
                and spec.get('review_gate') is False):
            changes.pop('review_gate', None)
        if not changes:
            role_changes.pop(rid)
    if not role_changes:
        overrides.pop('roles', None)
    return overrides


def _resolve_session_config(conn, snapshot, *, presets=None):
    config = validate_team_config(snapshot)
    baseline = _session_preset(conn, config['id']) if presets is None else presets.get(config['id'])
    if baseline is None:
        return config
    try:
        if '_session_overrides' in snapshot:
            overrides = snapshot['_session_overrides']
            if not isinstance(overrides, dict):
                return config
        else:
            overrides = _legacy_session_overrides(config, baseline, snapshot)
        if not overrides:
            return baseline

        role_changes = overrides.get('roles', {})
        gate_changes = overrides.get('final_gate', {})
        research_changes = overrides.get('research_route', {})
        role_order = overrides.get('role_order', [])
        if (
            not isinstance(role_changes, dict)
            or any(changes is not None and not isinstance(changes, dict) for changes in role_changes.values())
            or not isinstance(gate_changes, dict)
            or not isinstance(research_changes, dict)
            or not isinstance(role_order, list)
            or any(not isinstance(rid, str) for rid in role_order)
        ):
            return config

        roles = _role_index(baseline)
        snapshot_roles = _role_index(config)
        for rid, changes in role_changes.items():
            if changes is None:
                roles.pop(rid, None)
            else:
                # Keep a locally customized role if its template removes it.
                roles[rid] = dict(roles.get(rid) or snapshot_roles[rid], **changes)
        merged = dict(baseline, **overrides)
        for key, role_id in (('coordinator_role', coordinator_role_id), ('entry_role', _configured_entry_role_id)):
            rid = role_id(config if key in overrides else baseline)
            if key in overrides:
                # A session's explicit selection keeps its role available across template edits.
                roles[rid] = dict(roles.get(rid) or snapshot_roles[rid], enabled=True)
            # Resolve the selection by role id even when the merge changes its mention.
            merged[key] = roles[rid]['mention'] if rid in roles else ''
        if (
            len(roles) > 12 or not any(r['enabled'] for r in roles.values())
            or len({r['mention'].lower() for r in roles.values()}) != len(roles)
        ):
            # A conflicting template edit cannot invalidate an existing session.
            return config
        order = dict.fromkeys([*role_order, *roles])
        merged['roles'] = [roles[rid] for rid in order if rid in roles]
        merged['final_gate'] = dict(baseline['final_gate'], **gate_changes)
        merged['research_route'] = dict(baseline['research_route'], **research_changes)
        return validate_team_config(merged)
    except (KeyError, TypeError, AttributeError, ValueError):
        return config


def _session_config_snapshot(conn, config):
    baseline = _session_preset(conn, config['id'])
    if baseline is None:
        return config
    return dict(config, _session_overrides=_session_overrides(config, baseline))


def _record_legacy_session_overrides(conn):
    """Capture the old baseline before replacing the catalog."""
    baselines = {}
    for row in conn.execute('SELECT root_session_id, config_json FROM team_sessions'):
        try:
            snapshot = json.loads(row['config_json'])
            if not isinstance(snapshot, dict) or '_session_overrides' in snapshot:
                continue
            config = validate_team_config(snapshot)
        except ValueError:
            continue
        preset_id = config['id']
        if preset_id not in baselines:
            baselines[preset_id] = _session_preset(conn, preset_id)
        baseline = baselines[preset_id]
        if baseline is not None:
            snapshot['_session_overrides'] = _legacy_session_overrides(config, baseline, snapshot)
            conn.execute(
                'UPDATE team_sessions SET config_json=? WHERE root_session_id=?',
                (json.dumps(snapshot, ensure_ascii=False), row['root_session_id']),
            )


def load_catalog(data_dir=None):
    ensure_seeded(data_dir)
    with _lock:
        conn = _open_db(data_dir, write=False)
        presets, roles = [], []
        if conn is not None:
            try:
                for row in conn.execute('SELECT spec_json FROM team_presets ORDER BY sort_order ASC, updated_at ASC'):
                    try:
                        preset = json.loads(row['spec_json'])
                        if isinstance(preset, dict):
                            preset.setdefault('entry_role', preset.get('coordinator_role'))
                            preset.setdefault('research_route', dict(DEFAULT_RESEARCH_ROUTE))
                            preset.setdefault('stage_budget_minutes', DEFAULT_STAGE_BUDGET_MINUTES)
                            preset.setdefault('stage_budget_uncached_tokens', DEFAULT_STAGE_BUDGET_UNCACHED_TOKENS)
                        presets.append(preset)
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
            conn.execute('BEGIN IMMEDIATE')
            with conn:
                if validated_presets is not None:
                    _record_legacy_session_overrides(conn)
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
    with _lock:
        return session_id in _cached_team_field('team_ids', data_dir)


def has_team_history(session_id, data_dir=None):
    with _lock:
        return session_id in _cached_team_field('history_ids', data_dir)


def _role_id_for_key(config, key):
    roles = active_roles(config)
    return next(
        (r['id'] for r in roles if key == r.get('mention')),
        next((r['id'] for r in roles if key == r['id']), None),
    )


def coordinator_role_id(config):
    key = config.get('coordinator_role') or 'lead'
    return _role_id_for_key(config, key) or key


def entry_role_id(config):
    role = resolve_single_agent_entry_role(config)
    return role['id'] if role else coordinator_role_id(config)


def _role_level_rank(role):
    return {'1-2': 1, '2-1': 2, '': 2, '2-2': 3, '3-1': 4}.get(role.get('level') or '', 2)


def _role_effort_rank(role):
    return {'low': 0, 'medium': 1, '': 1, 'high': 2, 'xhigh': 3, 'max': 3}.get(role.get('effort') or '', 1)


def _role_model_family(role):
    model = str(role.get('model') or '').strip().lower().rsplit('/', 1)[-1]
    if model.startswith('aiu-'):
        model = model[4:]
    return re.split(r'[-_.\s\d]', model, maxsplit=1)[0] if model else str(role.get('host') or '')


def _delegation_candidates(config):
    # Unlike active_roles, never revive a roster whose members are all disabled.
    return [r for r in config.get('roles') or [] if r.get('enabled', True) and not is_manual_only_role(r)]


def _explicit_delegation_role(roles, key):
    key = str(key or '').strip().lstrip('@')
    return next((r for r in roles if key in (r.get('id'), r.get('mention'))), None)


def _company_delegation_allowed(config, role):
    return not is_company_only_team(config) or is_allowed_company_target(
        config, host=role.get('host'), model=role.get('model', ''),
        model_provider=role.get('model_provider', ''), codex_profile=role.get('codex_profile', ''),
        profile_provider=role.get('profile_provider', ''))[0]


def resolve_watch_inspector_role(config, controller_role_id, *, explicit_role_id=None):
    if config.get('mode') == 'pipeline' or config.get('watch_light_inspector') is False:
        return None
    roles = _delegation_candidates(config)
    explicit = explicit_role_id or config.get('watch_inspector_role')
    if explicit:
        role = _explicit_delegation_role(roles, explicit)
        return role if role and role['id'] != controller_role_id else None
    controller = _explicit_delegation_role(roles, controller_role_id) or {}
    candidates = [(idx, r) for idx, r in enumerate(roles)
                  if r['id'] not in (controller_role_id, coordinator_role_id(config))
                  and r.get('review_gate') is not True and not is_operator_role(r)
                  and base_role_id(r['id']) not in {'qa', 'designer', 'ui-reviewer'}
                  and _role_level_rank(r) <= _role_level_rank(controller)
                  and _company_delegation_allowed(config, r)]
    candidates.sort(key=lambda item: (
        1 if item[1].get('can_delegate') else 0, _role_level_rank(item[1]),
        0 if item[1].get('harness') == 'cli' else 1,
        0 if item[1].get('model_provider') else 1, _role_effort_rank(item[1]),
        0 if item[1].get('permission_mode') in ('read_only', 'standard') else 1, item[0]))
    return candidates[0][1] if candidates else None


def resolve_execution_steward_role(config, senior_role_id, *, explicit_role_id=None):
    if config.get('mode') == 'pipeline' or config.get('execution_steward_enabled') is False:
        return None
    roles = _delegation_candidates(config)
    senior = _explicit_delegation_role(roles, senior_role_id) or {}
    coord_id = coordinator_role_id(config)
    explicit = explicit_role_id or config.get('execution_steward_role')
    if explicit:
        role = _explicit_delegation_role(roles, explicit)
        return role if (
            role and role['id'] != senior_role_id
            and role['id'] != coord_id
            and _role_level_rank(role) <= _role_level_rank(senior)
            and role.get('review_gate') is not True
        ) else None
    candidates = [(idx, r) for idx, r in enumerate(roles)
                  if r['id'] != senior_role_id and r.get('review_gate') is not True
                  and not is_operator_role(r) and base_role_id(r['id']) not in {'qa', 'designer', 'ui-reviewer'}
                  and _role_level_rank(r) <= _role_level_rank(senior)
                  and r.get('permission_mode') in ('write', 'standard')
                  and _company_delegation_allowed(config, r)]
    def rank(item):
        idx, r = item
        same_quota_bucket = _same_role_quota_bucket(r, senior)
        return (1 if same_quota_bucket else 0, 0 if r.get('permission_mode') == 'write' else 1,
                -_role_level_rank(r), 0 if r.get('model_provider') else 1, _role_effort_rank(r), idx)
    candidates.sort(key=rank)
    return candidates[0][1] if candidates else None


def _same_role_quota_bucket(role, senior):
    return (role.get('host') == senior.get('host')
            and (role.get('harness') == senior.get('harness') or senior.get('harness') == 'cli')
            and _role_model_family(role) == _role_model_family(senior))


def resolve_single_agent_entry_role(config):
    """Respect the configured enabled entry, falling back to the coordinator."""
    cfg = config or {}
    roles = [r for r in cfg.get('roles') or [] if r.get('enabled', True)]
    return (_explicit_delegation_role(roles, cfg.get('entry_role'))
            or _explicit_delegation_role(roles, coordinator_role_id(cfg)))


def is_independent_single_agent_entry(config, role_id):
    role = resolve_single_agent_entry_role(config)
    return bool(config.get('mode', 'dynamic') == 'dynamic'
                and config.get('single_agent_default_entry') is not False
                and role and role['id'] == role_id and role_id != coordinator_role_id(config)
                and role.get('permission_mode') == 'write' and not is_manual_only_role(role)
                and not role.get('review_gate') and not is_operator_role(role))


def active_execution_steward(config, state):
    cfg = config or {}
    if cfg.get('mode') == 'pipeline' or cfg.get('execution_steward_enabled') is False:
        return None
    steward = (state or {}).get('execution_steward')
    if not isinstance(steward, dict) or steward.get('active') is not True:
        return None
    return next((r for r in _delegation_candidates(cfg) if r['id'] == steward.get('role_id')), None)


def is_execution_steward_role(config, state, role_id):
    role = active_execution_steward(config, state)
    return bool(role and role['id'] == role_id)


def normalize_sticky_role_source(value):
    return value if isinstance(value, str) and value in VALID_STICKY_ROLE_SOURCES else None


def sticky_role_id(config, state=None):
    cfg = config or {}
    current_state = state or {}
    raw = current_state.get('sticky_role_id')
    if (cfg.get('mode', 'dynamic') == 'pipeline' or not raw
            or current_state.get('sticky_role_source') == 'steward_handoff'):
        return None
    role_id = _role_id_for_key(cfg, raw)
    if role_id == entry_role_id(cfg):
        return None
    return next((r['id'] for r in cfg.get('roles') or []
                 if r['id'] == role_id and r.get('enabled', True) and not is_manual_only_role(r)), None)


def resolve_default_role_id(config, state=None):
    cfg = config or {}
    current_state = state or {}
    if (cfg.get('mode', 'dynamic') != 'pipeline' and current_state.get('sticky_role_id')
            and current_state.get('sticky_role_source') != 'steward_handoff'):
        explicit_sticky = _role_id_for_key(cfg, current_state['sticky_role_id'])
        if explicit_sticky == entry_role_id(cfg) and any(
                r['id'] == explicit_sticky and r.get('enabled', True) and not is_manual_only_role(r)
                for r in cfg.get('roles') or ()):
            return explicit_sticky
    sticky = sticky_role_id(cfg, current_state)
    if sticky:
        return sticky
    proposal_key = current_state.get('last_design_coordinator_role_id')
    if proposal_key and cfg.get('mode') != 'pipeline' and current_state.get('last_turn_was_proposal'):
        proposal_role = _role_id_for_key(cfg, proposal_key)
        if any(r['id'] == proposal_role and r.get('enabled', True) and not is_manual_only_role(r)
               for r in cfg.get('roles') or ()):
            return proposal_role
    return entry_role_id(cfg)


def resolve_active_controller_state(config, state) -> tuple[str | None, bool]:
    """Return the enabled dynamic controller and whether its turn has escalated."""
    if config.get('mode') == 'pipeline':
        return None, False
    coord_id, entry_id = coordinator_role_id(config), entry_role_id(config)
    controllers = [
        role['id'] for role in delegatable_roles(config)
        if role.get('enabled', True) and (role['id'] in (coord_id, entry_id) or role.get('can_delegate'))
    ]
    steward = active_execution_steward(config, state)
    if steward and steward['id'] not in controllers:
        controllers.append(steward['id'])
    if not controllers:
        return None, False
    checkpoint = (state.get('inflight_checkpoint') or {}) if state.get('status') == 'running' else {}
    controller = checkpoint.get('dynamic_coordinator_role_id') or checkpoint.get('dynamic_resume_role_id')
    escalated = checkpoint.get('escalated_to_coordinator') is True
    if controller not in controllers:
        if escalated and coord_id in controllers:
            controller = coord_id
        elif steward and steward['id'] in controllers:
            controller = steward['id']
        else:
            default = resolve_default_role_id(config, state)
            controller = next(role_id for role_id in (default, entry_id, coord_id, *controllers)
                              if role_id in controllers)
    return controller, escalated or (controller == coord_id and coord_id != entry_id)


def resolve_single_model_target(session_id, data_dir=None):
    with _lock:
        return _cached_team_field('single_targets', data_dir).get(session_id)


def coordinator_worker_sid(info):
    if not info:
        return None
    role_id = (info.get('state') or {}).get('single_model_role_id') or coordinator_role_id(info['config'])
    return (info['workers'].get(role_id) or {}).get('worker_session_id')


def question_session_id(session_id, data_dir=None):
    if is_team_session(session_id, data_dir):
        info = get_team_session(session_id, data_dir)
        return ((info or {}).get('state') or {}).get('active_worker_sid') or session_id
    return resolve_single_model_target(session_id, data_dir) or session_id


def all_hidden_worker_session_ids(data_dir=None, *, candidates=None):
    with _lock:
        hidden = _cached_team_field('hidden_workers', data_dir)
        return set(hidden) if candidates is None else {sid for sid in candidates if sid in hidden}


def list_team_session_ids(data_dir=None):
    with _lock:
        return list(_cached_team_field('team_ids', data_dir))


def root_for_worker_session(worker_sid, data_dir=None):
    if not isinstance(worker_sid, str) or not worker_sid:
        return None
    with _lock:
        return _cached_team_field('hidden_workers', data_dir).get(worker_sid)


def _cache_team_session(sid, entry):
    entries = _team_session_cache['entries']
    entries[sid] = entry
    entries.move_to_end(sid)
    while len(entries) > MAX_TEAM_SESSION_CACHE:
        entries.popitem(last=False)


def _reset_team_session_cache(db_path_str, fp):
    _team_session_cache.update(
        db_path=db_path_str,
        fingerprint=fp,
        seeded_fp=None,
        entries=OrderedDict(),
    )


def _load_session_presets(conn, rows=None):
    presets = {}
    if rows is None:
        rows = conn.execute('SELECT preset_id, spec_json FROM team_presets')
    for preset_id, spec_json in rows:
        try:
            presets[preset_id] = validate_team_config(json.loads(spec_json))
        except ValueError:
            continue
    return presets


def _ensure_session_seeded(data_dir):
    """Allow legacy catalog reads on a read-only filesystem."""
    try:
        ensure_seeded(data_dir)
    except PermissionError:
        pass
    except sqlite3.DatabaseError as exc:
        error_name = getattr(exc, 'sqlite_errorname', '')
        if not (error_name.startswith('SQLITE_READONLY')
                or error_name in ('SQLITE_PERM', 'SQLITE_AUTH')
                or str(exc) == 'attempt to write a readonly database'):
            raise


def _team_summary_entry(config, snapshot, state, worker_ids):
    coordinator = coordinator_role_id(config)
    worker_role = state.get('single_model_role_id')
    enabled = state.get('enabled', True) is True
    if not enabled and not worker_role:
        # Older disabled rows were bound against their stored session config.
        worker_role = coordinator_role_id(snapshot)
    return {
        'enabled': enabled,
        'public': serialize_team_session({'config': config, 'state': state}, slim=True),
        'coordinator_role_id': coordinator,
        'coordinator_worker_sid': worker_ids.get(worker_role or coordinator),
        'worker_sids': tuple(worker_id for worker_id in worker_ids.values() if worker_id),
    }


def _read_team_summary_entries(conn, rows, previous, previous_signatures, presets):
    workers = {}
    for sid, role_id, worker_id in conn.execute(
        'SELECT root_session_id, role_id, worker_session_id FROM team_workers ORDER BY root_session_id, role_id',
    ):
        workers.setdefault(sid, []).append((role_id, worker_id))
    entries, signatures = {}, {}
    for sid, config_json, state_json in rows:
        worker_ids = tuple(workers.get(sid, ()))
        signature = config_json, state_json, worker_ids
        signatures[sid] = signature
        if previous_signatures.get(sid) == signature:
            if sid in previous:
                entries[sid] = previous[sid]
            continue
        try:
            state = json.loads(state_json)
            if not isinstance(state, dict):
                continue
            snapshot = json.loads(config_json)
            config = _resolve_session_config(conn, snapshot, presets=presets)
            updated = _team_summary_entry(config, snapshot, state, dict(worker_ids))
            entries[sid] = previous[sid] if previous.get(sid) == updated else updated
        except (TypeError, ValueError):
            continue
    return MappingProxyType(entries), signatures


def all_team_summaries(data_dir=None) -> MappingProxyType[str, dict]:
    """Read a snapshot of team list entries. Treat nested values as read-only."""
    global _team_summary_rev
    db_path = _db_file(data_dir)
    db_path_str = str(db_path)
    with _lock:
        fp = _db_fingerprint(db_path)
        cache = _team_summary_cache
        if fp is None:
            if cache['db_path'] == db_path_str:
                if cache['entries']:
                    _team_summary_rev += 1
                cache.update(db_path=None, fingerprint=None, seeded_fp=None, entries=_EMPTY_TEAM_SUMMARIES,
                             db_identity=None, row_signatures={}, presets_sig=None, presets={})
            return _EMPTY_TEAM_SUMMARIES
        if cache['fingerprint'] == fp:
            return cache['entries']
        for allow_migration in (True, False):
            conn = _open_db(data_dir, write=False)
            if conn is None:
                return _EMPTY_TEAM_SUMMARIES
            with closing(conn):
                try:
                    conn.execute('BEGIN')
                    sessions_rev = _sessions_revision(conn)
                    if (sessions_rev is not None and cache['fingerprint'] is not None
                            and cache['fingerprint'][:3] == fp[:3]
                            and cache.get('sessions_rev') == sessions_rev):
                        if _db_fingerprint(db_path) == fp:
                            cache['fingerprint'] = fp
                        return cache['entries']
                    rows = conn.execute(
                        'SELECT root_session_id, config_json, state_json FROM team_sessions',
                    )
                    first = rows.fetchone()
                    seeded = cache['seeded_fp'] == fp or (
                        first is not None and _CURRENT_SEED_MARKERS <= _applied_seed_markers(conn)
                    )
                    if first is None or seeded or not allow_migration:
                        presets_sig = tuple(map(tuple, conn.execute(
                            'SELECT preset_id, spec_json FROM team_presets ORDER BY preset_id',
                        ))) if first is not None else ()
                        reuse = cache['db_identity'] == fp[:3] and cache['presets_sig'] == presets_sig
                        presets = cache['presets'] if reuse else _load_session_presets(conn, presets_sig)
                        result, signatures = (_EMPTY_TEAM_SUMMARIES, {}) if first is None else _read_team_summary_entries(
                            conn, chain((first,), rows), cache['entries'] if reuse else _EMPTY_TEAM_SUMMARIES,
                            cache['row_signatures'] if reuse else {}, presets,
                        )
                        if _db_fingerprint(db_path) == fp:
                            if result == cache['entries']:
                                result = cache['entries']
                            else:
                                _team_summary_rev += 1
                            cache.update(db_path=db_path_str, fingerprint=fp, seeded_fp=fp if seeded else None,
                                         entries=result, sessions_rev=sessions_rev, db_identity=fp[:3],
                                         row_signatures=signatures, presets_sig=presets_sig, presets=presets)
                        return result
                    rows.close()
                except sqlite3.Error:
                    return _EMPTY_TEAM_SUMMARIES

            # Read the session and its effective preset again after the legacy migration.
            _ensure_session_seeded(data_dir)
            fp = _db_fingerprint(db_path)
            if fp is None:
                return _EMPTY_TEAM_SUMMARIES
        return _EMPTY_TEAM_SUMMARIES


def team_summaries_revision(data_dir=None):
    with _lock:
        all_team_summaries(data_dir)
        return _team_summary_rev


def team_list_entry(root_session_id, data_dir=None) -> dict | None:
    """Return a shared, read-only team list entry."""
    if not isinstance(root_session_id, str) or not root_session_id:
        return None
    return all_team_summaries(data_dir).get(root_session_id)


def team_summary_info(root_session_id, data_dir=None, *, copy_result=False) -> dict | None:
    """Return the slim public projection, optionally as a caller-owned copy."""
    entry = team_list_entry(root_session_id, data_dir)
    public = entry['public'] if entry is not None else None
    return copy.deepcopy(public) if copy_result and public is not None else public


def all_session_stamp_meta(data_dir=None):
    """Read immutable state and effective formatting fields in one DB snapshot."""
    global _session_stamp_cache, _session_stamp_rev
    db_path = _db_file(data_dir)
    with _lock:
        fingerprint = _db_fingerprint(db_path)
        if fingerprint is None:
            return _EMPTY_STAMP_META
        if _session_stamp_cache[0] == fingerprint:
            return _session_stamp_cache[1]
        conn = _open_db(data_dir, write=False)
        if conn is None:
            return _EMPTY_STAMP_META
        try:
            conn.execute('BEGIN')
            sessions_rev = _sessions_revision(conn)
            if (sessions_rev is not None and _session_stamp_cache[0] is not None
                    and _session_stamp_rev == sessions_rev and _session_stamp_cache[0][:3] == fingerprint[:3]):
                if _db_fingerprint(db_path) == fingerprint:
                    _session_stamp_cache = (fingerprint, _session_stamp_cache[1])
                return _session_stamp_cache[1]
            presets = _load_session_presets(conn)
            meta = {}
            for row in conn.execute('SELECT root_session_id, config_json, state_json FROM team_sessions'):
                try:
                    state = json.loads(row['state_json'])
                    if not isinstance(state, dict):
                        continue
                    config = _resolve_session_config(conn, json.loads(row['config_json']), presets=presets)
                except ValueError:
                    continue
                meta[row['root_session_id']] = _stamp_meta(state, _formatting(config))
        except sqlite3.Error:
            return _EMPTY_STAMP_META
        finally:
            conn.close()
        result = MappingProxyType(meta)
        if _db_fingerprint(db_path) == fingerprint:
            _session_stamp_cache = (fingerprint, result)
            _session_stamp_rev = sessions_rev
        return result


def session_stamp_meta(root_session_id, data_dir=None):
    """Return the six signature fields for one team session, or None."""
    return all_session_stamp_meta(data_dir).get(root_session_id)


def get_team_session(root_session_id, data_dir=None, *, allow_migration=True, copy_result=True):
    """Return a caller-owned copy, or a shared reference for read-only consumers."""
    if not isinstance(root_session_id, str) or not root_session_id:
        return None
    db_path = _db_file(data_dir)
    db_path_str = str(db_path)
    with _lock:
        fp = _db_fingerprint(db_path)
        if fp is None:
            return None
        if _team_session_cache['db_path'] == db_path_str and _team_session_cache['fingerprint'] == fp:
            entries = _team_session_cache['entries']
            if root_session_id in entries:
                cached = entries[root_session_id]
                entries.move_to_end(root_session_id)
                if cached is None:
                    return None
                if not allow_migration or _team_session_cache['seeded_fp'] == (db_path_str, fp):
                    return copy.deepcopy(cached) if copy_result else cached
        conn = _open_db(data_dir, write=False)
        if conn is None:
            return None
        try:
            session_query = 'SELECT config_json, state_json, updated_at FROM team_sessions WHERE root_session_id=?'
            conn.execute('BEGIN')
            row = conn.execute(session_query, (root_session_id,)).fetchone()
            if not row:
                if _db_fingerprint(db_path) == fp:
                    if _team_session_cache['db_path'] != db_path_str or _team_session_cache['fingerprint'] != fp:
                        _reset_team_session_cache(db_path_str, fp)
                    _cache_team_session(root_session_id, None)
                return None
            seeded = False
            if allow_migration:
                seeded = _CURRENT_SEED_MARKERS <= _applied_seed_markers(conn)
                if not seeded:
                    # Release the old read snapshot before migrating and re-read the session and preset together.
                    conn.rollback()
                    _ensure_session_seeded(data_dir)
                    fp = _db_fingerprint(db_path)
                    conn.execute('BEGIN')
                    row = conn.execute(session_query, (root_session_id,)).fetchone()
                    if not row:
                        if fp is not None and _db_fingerprint(db_path) == fp:
                            if _team_session_cache['db_path'] != db_path_str or _team_session_cache['fingerprint'] != fp:
                                _reset_team_session_cache(db_path_str, fp)
                            _cache_team_session(root_session_id, None)
                        return None
                    seeded = _CURRENT_SEED_MARKERS <= _applied_seed_markers(conn)
            workers = {}
            for w in conn.execute(
                'SELECT * FROM team_workers WHERE root_session_id=?',
                (root_session_id,),
            ):
                worker = {key: w[key] for key in ('role_id', 'worker_session_id', 'provider', 'native_session_id', 'cursor_seq', 'updated_at')}
                worker['app_model'] = w['app_model'] if 'app_model' in w.keys() else None
                workers[w['role_id']] = worker
            snapshot = json.loads(row['config_json'])
            state = json.loads(row['state_json'])
            if state.get('enabled', True) is not True and not state.get('single_model_role_id'):
                state['single_model_role_id'] = coordinator_role_id(snapshot)
            entry = {
                'root_session_id': root_session_id,
                'config': _resolve_session_config(conn, snapshot),
                'state': state,
                'workers': workers,
                'updated_at': row['updated_at'],
            }
        except (sqlite3.Error, ValueError):
            return None
        finally:
            conn.close()
        if fp is not None and _db_fingerprint(db_path) == fp:
            if _team_session_cache['db_path'] != db_path_str or _team_session_cache['fingerprint'] != fp:
                _reset_team_session_cache(db_path_str, fp)
            if seeded:
                _team_session_cache['seeded_fp'] = (db_path_str, fp)
            _cache_team_session(root_session_id, entry)
            return copy.deepcopy(entry) if copy_result else entry
        return entry


_ACCEPTANCE_LIST_RE = re.compile(r'^\s*(?:[-*•]|\d+[.、)）])\s*')
_ACCEPTANCE_REQUEST_RE = re.compile(
    r'验收|必须|严禁|禁止|不能|不得|要么|全链路|真机|以内|覆盖|打包|实测|'
    r'至少|至多|不超过|不低于|不高于|需(?:要)?(?:通过|验证|测试|检查)|只(?:能|允许)'
)
_QUERY_START_RE = re.compile(
    r'^(?:请问|想问|我想(?:问|了解)|能否解释|解释一下|分析一下|复盘一下|讨论一下|'
    r'有没有|是否|为什么|为何|怎么|如何|什么|哪些|多少|'
    r'what\b|why\b|how\b|did\b|was\b|were\b|has\b|have\b)', re.IGNORECASE
)
_QUERY_END_RE = re.compile(
    r'(?:吗|么|嘛|呢|是什么|怎么样|如何|怎样|多少|几次|几条|过没|了没|(?:了|过|好|完|到|成)没有|对不对|好不好|'
    r'在哪(?:里|儿)?|是吧|(?:生效|下载|同步|完成|更新|好|完)没|'
    r'有遗漏吗|没漏吧|是这(?:些|几个|三|两|俩)?吧|对吧|理解对吗|对吗|行吗|可以吗|合理吗|怎么看|有啥建议)$'
)
_CHOICE_OR_HOWTO_END_RE = re.compile(
    r'(?:还是[^\n，,。；;]{1,20}'
    r'|(?:应该|该|要)?(?:如何|怎么)[^\n，,。；;]{1,20}'
    r'|(?:到)?(?:什么|啥|哪(?:个|里|一步))[^\n，,。；;]{0,12}(?:了|呢)?)$'
)
_RECAP_LINE_RE = re.compile(
    r'(?:给我|帮我|请)?(?:完整|简要|详细)?(?:总结|汇总|梳理|概括|复盘|回顾)(?:一下|下)'
    r'|(?:介绍|讲|说|说明)(?:一下|下)'
)
_RECAP_ACTION_EXCLUDE_RE = re.compile(
    r'(?:修改|修复|修(?:掉|好|一下|下)|改(?:代码|一下|下|掉|好|完)|把[^\n。；;]{1,20}(?:改|修|写|删|补)|'
    r'落地|部署|打包|安装|发布|重构|新增|新建|写入|删除|补测|补齐|回测|写(?:代码|单测|脚本|文档|文件)|执行|实施|优化|解决)'
)
_STATUS_QUERY_RE = re.compile(r'(?:是否|是不是|有没有)[^\n。；;]{1,32}')
_WATCH_EXEC_ACTION = (
    r'(?:处置|清理|注销|撤销|移除|删掉|关掉|停掉|重建|重提|重置'
    r'|取消\s*(?:守望|定时|任务|作业)|暂停\s*(?:守望|定时|任务)'
    r'|恢复\s*(?:守望|定时|任务|sched_)'
    r'|处理(?!了|到|完|中|过(?!期)|逻辑|流程|方式|机制|进度|状态|结果|情况|方案|思路)'
    r'(?:掉|一下|下|这|该|旧|过期|守望|定时|任务|问题|异常|报错|冲突))'
)
_EXEC_CONNECTOR = r'(?:并(?:且)?|然后|接着|顺便|顺手|再)'
_WATCH_OBSERVATION_RE = re.compile(
    rf'^(?:请\s*)?(?:先)?(?:别|不要|不用|不必|暂(?:时)?不|暂缓|禁止)\s*(?:{_WATCH_EXEC_ACTION}|处理)'
    rf'|^(?:之前|此前|刚才|刚刚|已经|已)\s*(?:已(?:经)?\s*)?{_WATCH_EXEC_ACTION}(?:了|过|完成|$)'
    r'|^(?:来)?(?:怎么|如何)\s*(?:处置|清理|注销|处理|撤销|移除)'
)
_STATUS_QUERY_ACTION_RE = re.compile(
    r'(?:请|帮我|麻烦|能不能|现在开始|立刻|马上|(?<!已经)直接)(?:再|先|直接|立刻|马上)?'
    r'(?:实现|修改|修复|改|跑|部署|执行|落地|补测|回测|验证|打包|发布|测试|安装|重构|新增|新建|写入|删除|优化|解决)'
    r'|(?:^|[，,；;。]|就|然后|并|再)\s*把[^\n。；;]{1,24}(?:改|修|写|删|补|部署|发布|打包|安装|重构|优化|解决|落地|推送|关联)'
)
_EXPLAIN_QUERY_RE = re.compile(
    r'(?:举个(?:例子|实例|示例|案例|demo)|举例(?:说明)?|(?:还是|依然|有点)?没(?:看|听|太|完全)?懂)',
    re.IGNORECASE,
)
_DIAGNOSTIC_LOOK_RE = re.compile(
    r'^(?:(?:你|我|麻烦|请|帮我)(?:再|先)?|再)?(?:看看|看下|看一眼|查(?:一下|下|看))'
)
_QUERY_ACTION_RE = re.compile(
    r'(?:请|帮我|麻烦|能不能|现在开始)(?:再|先|直接)?'
    rf'(?:实现|修改|修复|改|跑|部署|执行|落地|补测|回测|验证|打包|发布|测试|{_WATCH_EXEC_ACTION})'
)
_HYPOTHETICAL_LINE_RE = re.compile(
    r'^(?:比如|例如|假设|假如|万一|打个比方)'
    r'|^如果[^\n。；;]*(?:会不会|能不能|是不是|可不可以|行不行|好不好|对不对|算不算|怎么办)'
    r'|^如果(?![^\n。；;]*[，,][^\n。；;]*(?:必须|严禁|禁止|不能|不得|至少|至多|不超过|不低于|不高于|(?<!不)需(?:要)?(?:[^\n。；;]{0,12})(?:通过|验证|测试|检查|重新)|只(?:能|允许)|验收|实测|覆盖|打包|以内))'
    r'|有可能[^\n。；;]*吗'
)
_DEFER_CODING_RE = re.compile(
    r'先别(?:着急|急着)?(?:改|动|写|做|实施|落地|编码)'
    r'|先不(?:着急|急着)?(?:改|动|写|做|实施|落地|编码)'
    r'|先(?:把)?(?:方案|思路|细节)都?(?:聊|讨论|对齐|理)清楚(?:再|后再)(?:改|动|写|做|实施|落地|编码)?'
    r'|(?:把)?(?:方案|思路|细节)都?(?:聊|讨论|对齐|理)清楚再(?:改|动|写|做|实施|落地|编码)'
    r'|先(?:聊|讨论|对齐)(?:一下)?方案(?:再|，|,|。|$)'
    r'|(?:暂不|暂时不|先不要)(?:改代码|动代码|修改代码|改|动|写|做|实施|落地|编码)'
)
_MID_QUESTION_END_RE = re.compile(
    r'(?:吗|(?<![什怎这那多要])么|嘛|呢|对不对|好不好|对吗|行吗|可以吗|合理吗|怎么看|有啥建议)$'
)
_RHETORICAL_CHALLENGE_RE = re.compile(
    r'(?:你们?|咱们|我们|这(?:个|里)?)(?:是)?(?:打算|准备|想要?)[^\n。；;，,]{1,28}(?:吗|(?<![什怎这那多要])么|嘛|呢)'
)
_DISCUSSION_CLAUSE_SPLIT_RE = re.compile(r'[，,；;：:。\n]|(?<=？)\s*|(?<=\?)(?:\s+|$)')
_IMPERATIVE_ACTION_CLAUSE_RE = re.compile(r'^(?:请|帮我|麻烦)')


def is_discussion_noise_acceptance_item(text):
    """Return True when `text` is a discussion, defer-coding, or question clause, not a hard acceptance item."""
    if not isinstance(text, str):
        return False
    cleaned = _ACCEPTANCE_LIST_RE.sub('', strip_team_envelopes(text), count=1).strip()
    if not cleaned:
        return False
    if is_acceptance_query(cleaned) or _HYPOTHETICAL_LINE_RE.search(cleaned):
        return True
    if _DEFER_CODING_RE.search(cleaned):
        return True
    raw_clauses = [c.strip() for c in _DISCUSSION_CLAUSE_SPLIT_RE.split(cleaned) if c.strip()]
    for idx, raw_clause in enumerate(raw_clauses):
        clause = raw_clause.rstrip('。！？!? ')
        if _RHETORICAL_CHALLENGE_RE.search(clause):
            return True
        if raw_clause.endswith(('？', '?')) or _MID_QUESTION_END_RE.search(clause):
            if _oral_imperative_stem(raw_clause) and _is_imperative_execution_clause(raw_clause):
                continue
            # Preserve trailing polite action requests such as `耗时必须在30秒以内，请修复并确认能跑通吗？`.
            if (
                idx > 0
                and idx == len(raw_clauses) - 1
                and _IMPERATIVE_ACTION_CLAUSE_RE.match(clause)
                and _QUERY_ACTION_RE.search(clause)
            ):
                continue
            return True
    return False


_QUERY_SENTENCE_SPLIT_RE = re.compile(
    r'[\n。；;]+|(?<=？)\s*|(?<=\?)(?:\s+|$)|(?<=\S)\s+(?=\d+(?:\.\s+|[、)）]\s*))'
)
_QUERY_CLAUSE_SPLIT_RE = re.compile(r'[，,]+|(?<=：)\s*|(?<=:)(?=\s|$)')
_FEASIBILITY_ASK_START_RE = re.compile(
    r'^(?:能否|能不能|可不可以|是否可以|是否能|行不行|好不好|值不值得|有没有必要|有没有办法|有没有可能|咋)'
)
_CONSULTATION_CLAUSE_RE = re.compile(
    r'能不能|能否|可否|可不可以|是否(?:能|可以|有可能)|有没有可能'
    r'|聊(?:一下|下一个话题|下|聊)'
)
_FEASIBILITY_RESEARCH_RE = re.compile(
    r'^(?:(?:你们?|请|帮我|麻烦|先|做(?:一下|下|个)?)\s*)*'
    r'(?:可行性调研|调研[^\n，,。；;]*?可行性)'
)
_FEASIBILITY_RESEARCH_EXEC_RE = re.compile(
    rf'{_EXEC_CONNECTOR}\s*(?:(?:请|直接|马上|立刻)\s*)*'
    r'(?:实现|修改|改代码|修复|部署|上线|发布|安装|落地|执行|重构)'
)
_CONSULTATION_EXEC_SWITCH_RE = re.compile(
    rf'{_EXEC_CONNECTOR}\s*(?:直接|马上|立刻|请|帮我|给我)\s*'
    r'(?:实现|修改|改(?:成|代码)|修复|部署|上线|发布|安装|落地|执行|重构)'
)
_PROGRESS_QUERY_RE = re.compile(
    r'^(?:最新|目前|当前|现在的?|任务的?)*\s*(?:进展|进度|状态)'
    r'\s*(?:如何|怎么样|咋样)(?:了|呢)?[？?！! ]*$'
)
_INVENTORY_QUERY_RE = re.compile(
    r'(?:都|还|究竟|到底)?(?:有|落地了|完成了|做了|改了|修好了|覆盖了|实现了)?\s*'
    r'(?:哪些|几个|多少|啥|什么)(?:工作|问题|功能|地方|模块|文件|改动|任务|项|内容|部分)?'
    r'(?:没有|没|未)?(?:落地|完成|修复|覆盖|实现)?$'
    r'|还有(?:哪些|几个|多少|啥|什么)[^\n，,。；;]{0,16}(?:没有|没|未)(?:落地|完成|修复|覆盖|实现)'
    r'|(?:落地|完成|实现|修复|覆盖|安装|部署|配置|启用|开启|接入|发布|运行)了(?:哪些|多少|几个|啥|什么)'
)
_DIAGNOSTIC_ASK_RE = re.compile(
    r'(?:^|[\s，,])(?:咋|为什么|为何)(?:和|跟|与|就|会|没|不|还是|这么|那样|是)[^\n。；;]{1,24}$'
)
_OBSERVED_CONTEXT_CLAUSE_RE = re.compile(
    r'^(?:在|从)\s*\d{1,2}[:：]\d{2}'
    r'|(?:刚才|刚刚|此前|之前|已经|已于|昨晚|今天|昨天)[^\n，,。；;]{0,20}(?:完成|同步|上线|下线|切换|部署|发布|通过|修复|合入)'
    r'|^(?:静态壳|云端静态壳|旧资源|新版|线上|服务|脚本|按钮|系统|环境|版本|页面|链接|整体样式|这里)'
    r'[^\n，,。；;]{0,24}(?:已|已经|完成了|现在是能|没问题了)'
    r'|(?:已下线|已完成|已同步|已切换|已生效)'
    r'|^(?:我|我们)?(?:试了(?:一下|下)|看了(?:一下|下)|测了(?:一下|下)|刚才试了|发现|看到|这边看到)'
    r'|(?:^|\s)(?:我|我们|我方|用户)(?:这边|自己)?(?:提供|准备|给出|负责|来出|写好|已经?有)(?:一?个|一?套)?'
    r'|^(?:听起来|看起来|感觉|觉得)[^\n，,。；;]{0,24}(?:方案|思路|架构|设计|做法)?(?:还)?(?:可以|不错|可行|合理|行|够用)'
    r'|^(?:真机|环境|设备|这里|后面|后续|我们)?[^\n，,。；;]{0,16}(?:预期|预计)(?:后面|后续)?'
    r'|^(?:(?:[一二两三四五六七八九十百千万]+|\d+)[台个条份次]?|这(?:个|点)|我们的(?:分析|业务|场景))[^\n，,。；;]{0,24}(?:足够用|不会|没法固定)'
)
_DESIGN_REVIEW_CLAUSE_RE = re.compile(
    r'^(?:你|你们|帮我|请|先)?(?:设计|出|画|给)(?:一?个|一?套)?[^\n，,。；;]{0,16}'
    r'(?:ui|界面|交互|原型|草图|布局|视觉|方案|架构|流程)'
    r'[^\n，,。；;]{0,12}(?:给我|我们|大家)?(?:review|看看|看下|过一下|确认|对齐|讨论)',
    re.IGNORECASE,
)
_ARCHITECTURE_DISCUSSION_RE = re.compile(
    r'(?:听起来|看起来|感觉|觉得)[^\n，,。；;]{0,24}(?:方案|思路|架构|设计|做法)(?:还)?(?:可以|不错|可行|合理|行|够用)'
    r'|(?:预期|预计)(?:后面|后续)[^\n，,。；;]{0,24}(?:都要|使用|采用|走)'
)
_HYPOTHETICAL_EXEC_OVERRIDE_RE = re.compile(
    r'(?:就|则|直接|立刻|马上)?(?:请|帮我|麻烦|给我)|把[^\n，,。；;]{1,20}'
    r'(?:改|修|写|删|补|部署|发布|打包|安装|落地|推送|提交|commit|push)'
)
_BARE_IMPERATIVE_EXEC_RE = re.compile(
    r'(?:^|并(?:且)?|然后|再)\s*(?:开始|继续)?(?:实施|推进|执行|做吧|干活)$'
    r'|^(?:(?:那就|就|请|直接|立刻|马上|现在)\s*)*(?:开始|继续)\s*(?:改|修|做|实施|执行|推进|落地)(?:吧)?[。！! ]*$'
    r'|(?:^|并(?:且)?|然后|再)\s*(?:(?:那就|就)?按(?:这个|这套|此|上述)(?:方案)?'
    r'(?:来)?(?:做|办|改|推进|执行|落地)|按(?:这个|这套|此|上述)来|就这么(?:办|做|来)|照这个(?:做|来))'
    r'|(?:给我)(?:再|先|直接)?(?:实现|修改|修复|修掉|修好|改|部署|打包|发布|上线|安装|重构|实施|落地'
    r'|出(?:一版|个)?(?:预览|html|demo)|写(?:代码|脚本|文档|单测))'
    rf'|(?:^|{_EXEC_CONNECTOR})\s*(?:(?:请|先|直接|帮我)\s*)*{_WATCH_EXEC_ACTION}'
    r'|(?:预览\s*html|html\s*预览|demo\s*页面|一版预览)',
    re.IGNORECASE,
)


def _split_query_sentences(text):
    sentences = []
    for raw in _QUERY_SENTENCE_SPLIT_RE.split(text or ''):
        cleaned = _ACCEPTANCE_LIST_RE.sub('', raw.strip(), count=1).strip()
        if cleaned:
            sentences.append(cleaned)
    return sentences


def _split_query_clauses(sentence):
    clauses = []
    for raw in _QUERY_CLAUSE_SPLIT_RE.split(sentence or ''):
        cleaned = _ACCEPTANCE_LIST_RE.sub('', raw.strip(), count=1).strip()
        if cleaned:
            clauses.append(cleaned)
    return clauses


def _is_question_clause(line):
    stripped = line.rstrip('。！？!? ')
    clause = re.split(r'[，,]', stripped)[-1].strip()[-24:]
    return bool(
        _QUERY_START_RE.match(line)
        or _FEASIBILITY_ASK_START_RE.match(line)
        or _PROGRESS_QUERY_RE.fullmatch(line)
        or line.endswith(('？', '?'))
        or _QUERY_END_RE.search(clause)
        or _CHOICE_OR_HOWTO_END_RE.search(clause)
        or _INVENTORY_QUERY_RE.search(stripped)
        or _DIAGNOSTIC_ASK_RE.search(stripped)
    )


_ORAL_PARTICLE_END_RE = re.compile(r'嘛[。！？!? ]*$')
_ORAL_QUESTION_START_RE = re.compile(
    r'^(?:(?:你们?|咱们|我们|这(?:个|里|版)?)\s*)?'
    r'(?:可以|能|会|要|想|打算|准备|该|应该|是|不是|有|没有|没|算|还|真|难道|岂不是)'
)


def _oral_imperative_stem(clause):
    """Remove an ambiguous sentence particle only when its stem has no question cues."""
    trimmed = clause.rstrip('。！! ')
    if '?' in trimmed or '？' in trimmed or not trimmed.endswith('嘛'):
        return None
    stem = trimmed[:-1].rstrip()
    if (
        not stem
        or stem.endswith(('了', '过', '的', '没', '不', '吗', '么', '呢', '吧'))
        or _is_question_clause(stem)
        or _RHETORICAL_CHALLENGE_RE.search(trimmed)
        or _STATUS_QUERY_RE.search(stem)
        or _OBSERVED_CONTEXT_CLAUSE_RE.search(stem)
        or _WATCH_OBSERVATION_RE.search(stem)
        or _ORAL_QUESTION_START_RE.match(stem)
    ):
        return None
    return stem


def _is_polite_imperative_question(clause):
    return bool(
        _IMPERATIVE_ACTION_CLAUSE_RE.match(clause)
        and _QUERY_ACTION_RE.search(clause)
        and not _DIAGNOSTIC_LOOK_RE.match(clause)
    )


def _is_consultation_clause(clause):
    return bool(
        (_CONSULTATION_CLAUSE_RE.search(clause) and not _CONSULTATION_EXEC_SWITCH_RE.search(clause))
        or (_FEASIBILITY_RESEARCH_RE.match(clause) and not _FEASIBILITY_RESEARCH_EXEC_RE.search(clause))
    )


_DIRECT_TASK_CLAUSE_RE = re.compile(
    r'^(?:(?:请|帮我|麻烦|你们?|直接)\s*)*'
    r'(?:实现(?:一个)?(?:本地)?原型|排查(?:并)?(?:解决|修复)|闭环完成|按第一性原理(?:分\s*[0-9一二三四五六七八九十]+\s*步)?根治)'
)


def _is_imperative_execution_clause(clause, *, sentence_is_feasibility=False, sentence=''):
    if not clause or _is_consultation_clause(clause):
        return False
    if _PLANNING_DEFER_CLAUSE_RE.match(clause) or _DEFER_CODING_RE.search(clause):
        if re.match(r'^(?:如果|假设|假如)', clause) and _HYPOTHETICAL_EXEC_OVERRIDE_RE.search(clause):
            pass
        else:
            return False
    if (_DESIGN_REVIEW_CLAUSE_RE.search(clause) or _OBSERVED_CONTEXT_CLAUSE_RE.search(clause)
            or _WATCH_OBSERVATION_RE.search(clause)):
        return False
    if re.search(r'(?:上线|部署|发布|安装|重启)(?:之?后|以后)(?:你|你们|才|再)', clause):
        return False
    if re.match(r'^(?:我|我们)(?:要|得|需要)?先', clause) and (
        _is_question_clause(clause) or re.search(r'之?后.*才', sentence or clause)
    ):
        return False
    stem = _oral_imperative_stem(clause)
    if _ORAL_PARTICLE_END_RE.search(clause) and (not stem or _PLAN_RECHECK_RE.search(stem)):
        return False
    action_clause = stem or clause
    query_action = _QUERY_ACTION_RE.search(action_clause)
    planning_action = _PLANNING_EXECUTION_BLOCK_RE.search(action_clause)
    is_question = sentence_is_feasibility or (_is_question_clause(clause) and stem is None)
    if is_question and not _is_polite_imperative_question(clause):
        if not (
            (_IMPERATIVE_ACTION_CLAUSE_RE.match(clause) and (query_action or planning_action))
            or _CONSULTATION_EXEC_SWITCH_RE.search(clause)
        ):
            return False
    return bool(
        (query_action and not (_FEASIBILITY_ASK_START_RE.match(clause) and not re.search(r'帮我|麻烦|请', clause)))
        or planning_action
        or _BARE_IMPERATIVE_EXEC_RE.search(action_clause)
        or _DIRECT_TASK_CLAUSE_RE.match(action_clause)
        or _EVERYDAY_EXEC_MANDATE_RE.search(action_clause)
        or _CONSULTATION_EXEC_SWITCH_RE.search(action_clause)
        or (_FEASIBILITY_RESEARCH_RE.match(action_clause) and _FEASIBILITY_RESEARCH_EXEC_RE.search(action_clause))
    )


def _has_imperative_execution_clause(text):
    for sentence in _split_query_sentences(text):
        sentence_is_feasibility = bool(
            _FEASIBILITY_ASK_START_RE.match(sentence) and not re.search(r'帮我|麻烦|请', sentence)
        )
        for clause in _split_query_clauses(sentence):
            if _is_imperative_execution_clause(
                clause, sentence_is_feasibility=sentence_is_feasibility, sentence=sentence,
            ):
                return True
    return False


def _is_query_line(line):
    clauses = _split_query_clauses(line)
    sentence_is_feasibility = bool(
        _FEASIBILITY_ASK_START_RE.match(line) and not re.search(r'帮我|麻烦|请', line)
    )
    has_action = any(
        _is_imperative_execution_clause(c, sentence_is_feasibility=sentence_is_feasibility, sentence=line)
        for c in clauses
    )
    has_req = any(
        _ACCEPTANCE_REQUEST_RE.search(c)
        and not _is_question_clause(c)
        and not _OBSERVED_CONTEXT_CLAUSE_RE.search(c)
        and not _DESIGN_REVIEW_CLAUSE_RE.search(c)
        for c in clauses
    )
    status_match = _STATUS_QUERY_RE.search(line)
    has_status_query = bool(
        status_match
        and not has_req
        and not _STATUS_QUERY_ACTION_RE.search(line)
        and not _RECAP_ACTION_EXCLUDE_RE.search(line[:status_match.start()])
    )
    return bool(
        _is_question_clause(line)
        or (clauses and all(_WATCH_OBSERVATION_RE.search(c) for c in clauses))
        or any(_is_question_clause(c) for c in clauses)
        or re.match(r'^(?:只读|只(?:问|看)|方案讨论|问题复盘|先(?:聊|讨论|分析|看看)|请解释)', line)
        or (_RECAP_LINE_RE.search(line) and not has_action)
        or has_status_query
        or (not has_action and not has_req and (
            _EXPLAIN_QUERY_RE.search(line)
            or _DIAGNOSTIC_LOOK_RE.match(line)
            or any(_DIAGNOSTIC_LOOK_RE.match(c) for c in clauses)
        ))
    )


_PLANNING_VERB_RE = re.compile(
    r'(?:梳理|规划|评估|估算|估计|对比|比较|探讨|讨论|拆解|推演|论证|衡量|权衡|预估|对齐|聊(?:一?下|聊))'
)
_PLANNING_NOUN_RE = re.compile(
    r'(?:方案|思路|效果|落地节奏|节奏|路径|可行性|复杂度|复杂性|收益|成本|风险|架构|选型|分工|影响|利弊|范围|优先级|里程碑|阶段|做法|设计|蓝图)'
)
_PLANNING_QUESTION_RE = re.compile(
    r'(?:是否|会不会|是不是|能不能|可不可以|行不行|值不值得|有没有必要|好不好)'
    r'[^\n。；;]{0,30}'
    r'(?:方案|复杂|可行|合理|合适|划算|值得|必要|影响|冲突|冗余|重复|问题|风险|代价|成本)'
)
_UNDERSTANDING_CONFIRM_RE = re.compile(
    r'(?:(?:可以|能)?(?:这么|这样)理解(?:对|吗|吧)?'
    r'|(?:这么|这样)理解(?:对|没错|没问题|合理)?(?:吧|吗)'
    r'|是这(?:样|个意思|么回事)(?:吧|吗)'
    r'|没理解错(?:吧|吗)'
    r'|理解(?:应该)?(?:没)?错(?:吧|吗)'
    r'|(?:可以|能)?这么说(?:吧|吗)'
    r'|大致(?:是)?这样(?:吧|吗)'
    r'|应该(?:是)?这样(?:吧|吗))\s*[？?。!！]*$'
)
_PLANNING_DEFER_CLAUSE_RE = re.compile(
    r'^(?:请)?(?:不要|不用|不必|无需|暂不|暂时不|先别|先不|别|先不要|如果|假设|假如)'
)
_PLANNING_EXECUTION_BLOCK_RE = re.compile(
    rf'(?:^|[，,；;。.\n]\s*|{_EXEC_CONNECTOR})\s*'
    r'(?:(?:请|帮我|麻烦|能不能|需要|必须|务必|现在开始|立刻|马上|直接|给我)\s*)*'
    r'(?:修(?:复|掉|好|一下|下)|改(?:代码|掉|好|一下|下)|补齐|补测|回测|重跑|重启|覆盖安装|安装|部署|打包|发布|上线|新建|写入|删除|重构|实施|执行|运行|落实'
    r'|落地(?!了?(?:哪些|多少|什么|几个|情况)|的?(?:节奏|方案|路径|计划|规划|可行性|复杂度|评估|对比|讨论|探讨))'
    rf'|优化(?:下|一下|掉|代码)|{_WATCH_EXEC_ACTION})'
    r'(?!节奏|方案|路径|计划|规划|可行性|复杂度|评估|对比|讨论|探讨|文档说明|[^\n，,。；;]{0,16}的(?:方案|思路|风险|成本|复杂度|影响|可行性))'
    r'|(?:^|[，,；;。.\n]\s*)(?:必须|务必|严禁|禁止|不得|确保)\s*[^\n。；;]{1,32}'
    r'(?:完成|通过|验证|测试|实测|运行|上线|部署|安装|打包|发布|修复|落地|补齐|覆盖|以内)'
    rf'|(?:^|[，,；;。.\n]\s*|{_EXEC_CONNECTOR}|就)\s*把[^\n。；;]{{1,24}}'
    rf'(?:改|修|写|删|补|实现|部署|发布|打包|安装|重构|优化|解决|落地|推送|提交|commit|push|关联|跑通|跑完|跑一下|{_WATCH_EXEC_ACTION}|处理掉)',
    re.IGNORECASE,
)


_HOLD_OFF_UNCONDITIONAL_RE = re.compile(
    r'(?:先(?:别|不要|不)(?:着急|急着)|暂(?:时)?不(?:着急|急着))(?:做|改|动|写|实施|落地|编码)'
    r'|(?:^|[，,。；;！？?!\n]\s*)(?:你)?(?:先(?:别|不要|不)|暂(?:时)?不)(?:做|改|改代码|动|动代码|写|写代码|实施|落地|编码)\s*(?:$|[，,。；;！？?!\n])'
    r'|(?<!不用)(?<!不必)(?<!无需)给我讲(?:一下|下|讲)[^\n。；;]*方案'
    r'|方案[^\n。；;]*给我\s*review'
    r'|等我(?:确认|拍板|同意|点头|看完|review)(?:之后|后)?再(?:改|动|写|做|实施|落地|编码|执行|部署)',
    re.IGNORECASE,
)
_HOLD_OFF_NO_EXEC_RE = re.compile(
    r'(?:先(?:别|不要|不)|暂(?:时)?不)(?:做|改|动|写|实施|落地|编码)',
    re.IGNORECASE,
)


def is_planning_or_discussion_prompt(text):
    """Return True for pure planning, scoping, discussion, design-review, or understanding-confirmation prompts."""
    text = strip_team_envelopes(text)
    if not text:
        return False
    if _HOLD_OFF_UNCONDITIONAL_RE.search(text):
        return True
    if _has_imperative_execution_clause(text):
        return False
    if _HOLD_OFF_NO_EXEC_RE.search(text):
        return True
    if _UNDERSTANDING_CONFIRM_RE.search(text) or _PLANNING_QUESTION_RE.search(text):
        return True
    if _RECAP_LINE_RE.search(text) or _ARCHITECTURE_DISCUSSION_RE.search(text):
        return True
    for sentence in _split_query_sentences(text):
        for clause in _split_query_clauses(sentence):
            if (_DESIGN_REVIEW_CLAUSE_RE.search(clause) or _ARCHITECTURE_DISCUSSION_RE.search(clause)
                    or _is_consultation_clause(clause)):
                return True
    return bool(_PLANNING_VERB_RE.search(text) and _PLANNING_NOUN_RE.search(text))


def is_acceptance_query(text):
    """Recognize fact, discussion, and recap prompts without treating change requests as questions."""
    text = strip_team_envelopes(text)
    if not text:
        return False
    if is_planning_or_discussion_prompt(text):
        return True
    if _has_imperative_execution_clause(text):
        return False
    sentences = _split_query_sentences(text)
    if not sentences:
        return False
    if all(_is_query_line(sentence) for sentence in sentences):
        return True
    if _is_question_clause(sentences[-1]) or any(_is_question_clause(c) for c in _split_query_clauses(sentences[-1])):
        for sentence in sentences:
            if _is_question_clause(sentence):
                continue
            for clause in _split_query_clauses(sentence):
                if (
                    _ACCEPTANCE_REQUEST_RE.search(clause)
                    and not _is_question_clause(clause)
                    and not _OBSERVED_CONTEXT_CLAUSE_RE.search(clause)
                    and not _DESIGN_REVIEW_CLAUSE_RE.search(clause)
                ):
                    return False
        return True
    return False


TURN_COMMITMENT_AUTHORIZED = 'authorized'
TURN_COMMITMENT_PLAN_ONLY = 'plan_only'
TURN_COMMITMENT_UNCOMMITTED = 'uncommitted'

_COLLOQUIAL_REPAIR_EDIT_RE = re.compile(
    r'(?:修(?:复|掉|好|一下|下)|改(?:代码|掉|好|一下|下|完)|写(?:代码|单测|脚本|接口|功能)|'
    r'加(?:个|一个|一下|下)?(?:功能|字段|接口|支持|校验|单测))'
)
_PLAN_CHOICE_EXEC_RE = re.compile(
    r'按(?:方案|选项|计划|上述|这个|这套|[A-Za-z0-9一二三四五1-9]+)?[^\n，,。；;]{0,12}'
    r'(?:开始|直接)?(?:实施|执行|实现|落地|改(?:代码|掉|好|一下|下|完)?(?=(?:$|[\s，,。；;]|代码|掉|好|一下|下|完))(?![^\n，,。；;]{0,12}(?:方案|设计|思路))|做(?![^\n，,。；;]{0,12}(?:方案|设计|思路))|推进|编码)'
)
_EN_EXEC_IMPERATIVE_RE = re.compile(
    r'^(?:please\s+)?(?:go\s+ahead\s+and\s+)?'
    r'(?:fix|implement|refactor|update|modify|change|edit|patch|add|write|create|build|deploy|ship|apply|migrate|execute|run)\b',
    re.IGNORECASE,
)
_DIRECT_IMPL_MANDATE_RE = re.compile(
    r'(?:设计并)?实现(?!了?(?:哪些|多少|什么|几个|情况)|[^\n，,。；;]{0,16}的?(?:方案|思路|可行性|复杂度|评估|对比|讨论|探讨|原理|机制|细节|逻辑|流程|方式|路径|结构|成本|风险|影响))'
    r'|(?:核验|验收|测试|验证)[^\n，,。；;]{0,16}结单'
)
_DECLARATIVE_NEED_RE = re.compile(r'^(?:(?:我|我们|这(?:个|项)?需求|该需求|本需求|系统|方案|这里|目前|现在)(?:还|也)?需要)')
_DIAGNOSTIC_LOOK_CLAUSE_RE = re.compile(
    r'^(?:(?:你|我|麻烦|请|帮我)(?:再|先)?|再|先)?(?:看看|看下|看一眼|查(?:一下|下|看)|了解(?:一下|下))'
)
_DIAGNOSTIC_LOOK_INLINE_EXEC_RE = re.compile(
    r'(?:并|然后|之后|完了?)\s*(?:直接|马上|立刻)?(?:修|改|写|加|实施|执行|落地|实现)'
    rf'|{_EXEC_CONNECTOR}\s*(?:(?:请|直接|马上|立刻)\s*)?{_WATCH_EXEC_ACTION}'
)
_EN_DIAGNOSTIC_LOOK_RE = re.compile(
    r'^(?:please\s+)?(?:check|inspect|look\s+at|review)\s+(?:how|the\s+existing|current)\b',
    re.IGNORECASE,
)
_PLAN_RECHECK_RE = re.compile(
    r'(?:再|然后)?(?:给|发|让)我(?:再)?(?:看看|看下|看一眼|过一下|review|确认(?:一下)?)(?:修改后的)?(?:方案|设计|计划)?\s*[。！!]*$'
    r'|(?:给|发|让)我(?:看下|看看|过一下|确认(?:一下)?)(?:修改后的)?(?:方案|设计|计划)'
    r'|(?:等)?我(?:确认|看完|review)(?:方案|设计|计划)?(?:之?后|后)?再(?:改(?:代码)?|动(?:代码)?|写(?:代码)?|做|实施|落地|编码|执行|开工|推进)?'
    r'|修改后的方案'
    r'|^(?:(?:请|帮我|麻烦|先|直接|那就|就)\s*)*(?:修改|调整|修订|改|修)(?:一?下)?'
    r'(?:这套|这版|这个|原|现有)?(?:方案|设计|计划|思路)[嘛吧。！!\s]*$',
    re.IGNORECASE,
)
_ANALYSIS_OR_PLANNING_LEAD_RE = re.compile(
    r'^(?:请(?:你|你们)?|帮我|麻烦|先)?(?:(?:用|按|从)[^\n，,。；;]{1,16})?'
    r'(?:评估|估算|分析|解释|说明|梳理|探讨|讨论|对比|比较|看看|看下|查看|排查|'
    r'设计(?!并(?:实现|改造|重构|开发|编写|落地))|出|给)'
)
_BRIDGED_EXEC_MANDATE_RE = re.compile(
    r'(?:^|(?:并(?:且)?|然后|就|再|没问题)\s*)'
    r'(?:(?:请(?:你|你们)?|帮我|麻烦|(?<!不是)(?<!已经)(?<!之前)(?<!以前)(?<!线上是)直接|立刻|马上|现在(?:开始)?|需要你(?:们)?|请先)\s*)'
    r'(?:(?:在[^\n，,。；;]{1,20}[里下中上]|用[^\n，,。；;]{1,16}|按[^\n，,。；;]{1,16}|从[^\n，,。；;]{1,16}|同时|一并|顺便|彻底|全面|自主|稳步|持续|全量|直接|开始|先)\s*){0,3}'
    r'(?:打包|构建|编译|安装|覆盖安装|部署|发布|上线|重启|测试|实测|回测|测(?!试方案|试计划|试思路|什么|哪些|吗)|'
    r'修复|修(?:掉|好|一下|下)|改(?:代码|掉|好|一下|下|完|$)|写(?:代码|单测|脚本|接口|功能)|'
    r'实现|重构|改造|解决|根治|推进|执行|实施|交付|落地|提纯)'
    r'(?!了?(?:哪些|多少|什么|几个|情况)|[^\n，,。；;]{0,8}的?(?:方案|思路|计划|规划|原理|风险|成本|影响|可行性|建议|文档|流程|历史|状态|原因|记录))',
    re.IGNORECASE,
)
_AUTONOMOUS_EXEC_RE = re.compile(
    r'(?:(?:自主|自行|稳步|持续|全量)(?:地)?(?:推进|执行|实施|交付|落地|提纯|完成)'
    r'|(?:接手|负责)[^\n，,。；;]{0,28}(?:全量)?(?:交付|落地|实施|推进|重构|改造|开发)(?:任务)?'
    r'|(?:从第一性原理|彻底|根源(?:上)?)(?:解决|修复|根治|重构|改造)'
    r'|(?:解决|修复|根治)(?:此|这个|该|上述)(?:问题|缺陷|bug|报错|异常|卡点))'
    r'(?![^\n，,。；;]{0,12}的(?:方案|思路|计划|成本|风险|影响|可行性|路径|设计))',
    re.IGNORECASE,
)
_EVERYDAY_EXEC_MANDATE_RE = re.compile(
    r'把[^\n，,。；;]{1,28}(?:commit|push)\b'
    r'|(?:请|帮我|麻烦|直接|先|再|然后|并(?:且)?|顺便)\s*(?:commit|push)\b'
    r'|(?:^|[\s，,。；;])(?:请|帮我|麻烦|直接|先|再|然后|并(?:且)?|你(?:们)?(?:先|直接|来)?)\s*'
    r'完成(?!了?(?:哪些|多少|什么|几个|情况))[^\n，,。；;]{0,20}'
    r'(?:测试|单测|回归|验证|修复|改造|重构|开发|部署|发布|上线|迁移|交付|落地)'
    r'|(?:直接)?帮我(?:跑|测(?!试方案|试计划|试思路|什么|哪些|吗)|改|修|写|提|推|发|装|建|删|清|切|补)'
    r'(?!了?(?:哪些|多少|什么|几个|情况)|[^\n，,。；;]{0,8}的?(?:方案|思路|计划|规划|原理|风险|成本|影响|可行性|建议|评估))'
    r'|(?:照|按)(?:此|这个|这套|上述)(?:直接)?(?:落地|执行|实施|推进|改|做|办|来|处理|开发|实现)'
    r'|(?:你|你们)(?:直接|全权)?来(?:推进|做决策|拍板|决定|处理|定|主导|负责|执行|落地|搞定|收口)'
    r'|(?:设置|建|创建|配|配置|加)(?:一个?|个)?(?:定时任务|cron|schedule|闹钟|提醒)'
    r'|(?:^|[\s，,。；;])(?:请|帮我|麻烦|直接|先|再|然后|你(?:们)?(?:直接|先)?)?(?:启动|开跑|开干)(?:吧|了)?(?:$|[\s，,。；;！!])',
    re.IGNORECASE,
)
_CONFIRM_LEAD_RE = re.compile(
    r'^(?:确认|同意|认可|好的?|可以|行|没问题|批准|放行|启动|开始|继续|ok|okay|yes|lgtm|approved?|confirmed?|start|go|proceed)(?:[，,、\s！!。:：]|$)',
    re.IGNORECASE,
)
_NUMBERED_ITEM_LEAD_RE = re.compile(r'^\s*(?:1\s*[.)、:：]|（\s*1\s*）|\(\s*1\s*\)|①)\s*')
_CONFIRM_ADVERSATIVE_LEAD_RE = re.compile(
    r'^(?:但是?|不过|可是|只是|就是|问题在于|不对|不行|等等|先别|先不)'
)
_PRIOR_OFFER_PLAN_FIRST_RE = re.compile(
    r'(?:我来|我可以|帮你|给你|先)(?:出|给|拟|整理|设计)(?:一?个|一?套|一?版)?(?:详细|完整|具体|可行)?(?:方案|设计|计划|改造方案)'
)
_PRIOR_OFFER_EXEC_READY_RE = re.compile(
    r'(?:(?:你|您)?(?:可以)?(?:直接)?(?:确认|同意|拍板|回复确认)[^\n。；;]{0,28}(?:我(?:就|来|这边|立刻|马上)?|安排|开始|启动|起盘|推进|执行|修复|修改|实测|测试|实施|落地|改))'
    r'|(?:(?:确认|同意|拍板)(?:后|之后|即可)[^\n。；;]{0,24}(?:安排|开始|启动|起盘|推进|执行|修复|修改|实测|测试|实施|落地|写入|改))'
    r'|(?:是否(?:需要|要)?(?:我)?(?:立即|直接|现在|马上)?(?:开始|安排|启动)?(?:修复|修改|实施|执行|实测|测试|落地|推进|启动))'
)
_EXPLICIT_DESIGN_DEFER_RE = re.compile(
    _DEFER_CODING_RE.pattern
    + r'|先出(?:一版|个)?方案(?:再|确认|看|，|,|。|$)'
    + r'|先给(?:我)?(?:出|看)(?:一版|个)?方案'
    + r'|\bplan\s+only\b'
    + r'|\bdon[\'’]?t\s+(?:edit|modify|change|code|implement|write)\b'
    + r'|\bdo\s+not\s+(?:edit|modify|change|code|implement|write)\b',
    re.IGNORECASE,
)
_GLOBAL_CODING_DEFER_RE = re.compile(
    r'(?:先(?:别|不要|不)|暂(?:时)?不)(?:着急|急着)?(?:改代码|动代码|写代码|修改代码|编码)'
    r'|先出(?:一版|个)?方案(?:再|确认|看|，|,|。|$)'
    r'|先给(?:我)?(?:出|看)(?:一版|个)?方案'
    r'|先(?:把)?(?:方案|思路|细节)都?(?:聊|讨论|对齐|理)清楚'
    r'|先(?:聊|讨论|对齐)(?:一下)?方案'
    r'|\bplan\s+only\b'
    r'|\bdon[\'’]?t\s+(?:edit|modify|change|code|implement|write)\b'
    r'|\bdo\s+not\s+(?:edit|modify|change|code|implement|write)\b',
    re.IGNORECASE,
)
_LOCAL_ITEM_DEFER_PREFIX_RE = re.compile(
    r'(?:这个|那个|这项|那项|这一项|这一块|这块|那块|这部分|那部分|第\s*[0-9一二三四五六七八九十]+\s*[点项条步个])\s*$'
)
_DESIGN_CANCEL_RE = re.compile(
    r'(?:不用改了|暂不编码|先不改代码|取消实施|暂缓编码|不改了|先不做了|取消这次|^cancel$|\bcancel\b(?:\s+(?:implementation|coding))?)',
    re.IGNORECASE,
)
_DESIGN_OPTION_SELECTOR_RE = re.compile(
    r'(?:(?:选|用|改用|换|走|采用|采纳|按|照)\s*(?:第\s*)?(?:方案|选项|备选|计划|路线|option|plan)\s*[A-Za-z0-9一二三四五六七八九十]+'
    r'|(?:方案|选项|option|plan)\s*[A-Za-z0-9一二三四五六七八九十]+)',
    re.IGNORECASE,
)
_PURE_DESIGN_APPROVAL_RE = re.compile(
    r'^(?:(?:好的?|可以|行|没问题|同意|认可|确认|批准|放行|收到|ok|okay|lgtm|approved?|confirmed?)[，,\s]*)*'
    r'(?:(?:按(?:(?:这个|这套|此|原|上述)?方案|这个|这套|此|上述)(?:设计|思路)?|照(?:这个|此)|就这么|就这样)(?:开始)?(?:改|做|实施|执行|推进|落地|办)?'
    r'|(?:确认|同意|可以)?(?:开始)?(?:改|编码|实施|执行|推进|落地)|同意|确认|批准|放行)(?:吧|了)?$',
    re.IGNORECASE,
)


def has_execution_mandate(text):
    """Return True when text contains a clear non-question, non-deferred execution/edit mandate."""
    cleaned = strip_team_envelopes(text)
    if not cleaned:
        return False
    for sentence in _split_query_sentences(cleaned):
        sentence_is_feasibility = bool(
            _FEASIBILITY_ASK_START_RE.match(sentence) and not re.search(r'帮我|麻烦|请', sentence)
        )
        for clause in _split_query_clauses(sentence):
            if _PLAN_RECHECK_RE.search(clause) or _is_consultation_clause(clause):
                continue
            if _ORAL_PARTICLE_END_RE.search(clause):
                if _oral_imperative_stem(clause) and _is_imperative_execution_clause(
                    clause, sentence_is_feasibility=sentence_is_feasibility, sentence=sentence,
                ):
                    return True
                continue
            if _PLANNING_DEFER_CLAUSE_RE.match(clause) or _DEFER_CODING_RE.search(clause):
                if not (re.match(r'^(?:如果|假设|假如)', clause) and _HYPOTHETICAL_EXEC_OVERRIDE_RE.search(clause)):
                    continue
            if _DESIGN_REVIEW_CLAUSE_RE.search(clause) or _OBSERVED_CONTEXT_CLAUSE_RE.search(clause):
                continue
            if re.search(r'(?:上线|部署|发布|安装|重启)(?:之?后|以后)(?:你|你们|才|再)', clause):
                continue
            if re.match(r'^(?:我|我们)(?:要|得|需要)?先', clause) and (
                _is_question_clause(clause) or re.search(r'之?后.*才', sentence or clause)
            ):
                continue
            if ((sentence_is_feasibility or _is_question_clause(clause))
                    and not _is_polite_imperative_question(clause)
                    and not _CONSULTATION_EXEC_SWITCH_RE.search(clause)):
                continue
            if _DIAGNOSTIC_LOOK_CLAUSE_RE.match(clause) and not _DIAGNOSTIC_LOOK_INLINE_EXEC_RE.search(clause):
                continue
            allow_new_exec = (
                not _DECLARATIVE_NEED_RE.match(clause)
                and not _ANALYSIS_OR_PLANNING_LEAD_RE.match(clause)
            )
            if (
                _is_imperative_execution_clause(
                    clause, sentence_is_feasibility=sentence_is_feasibility, sentence=sentence,
                )
                or _COLLOQUIAL_REPAIR_EDIT_RE.search(clause)
                or _PLAN_CHOICE_EXEC_RE.search(clause)
                or _EN_EXEC_IMPERATIVE_RE.match(clause)
                or (allow_new_exec and (
                    _BRIDGED_EXEC_MANDATE_RE.search(clause)
                    or _AUTONOMOUS_EXEC_RE.search(clause)
                    or _DIRECT_IMPL_MANDATE_RE.search(clause)
                    or _EVERYDAY_EXEC_MANDATE_RE.search(clause)
                ))
            ):
                return True
    return False


def has_diagnostic_look_clause(text):
    """Return True for clause-leading inspection/read-first prompts without an execution mandate."""
    cleaned = strip_team_envelopes(text)
    if not cleaned or has_execution_mandate(cleaned):
        return False
    for sentence in _split_query_sentences(cleaned):
        for clause in _split_query_clauses(sentence):
            if _DIAGNOSTIC_LOOK_CLAUSE_RE.match(clause) or _EN_DIAGNOSTIC_LOOK_RE.match(clause):
                return True
    return False


def classify_prior_assistant_offer(text) -> str:
    """Classify the prior visible assistant reply's offer polarity (`plan_first`, `execution_ready`, or `none`)."""
    cleaned = clean_display_reply(text or '')
    if not cleaned:
        return 'none'
    tail = cleaned[-500:]
    if _PRIOR_OFFER_PLAN_FIRST_RE.search(tail):
        return 'plan_first'
    if _PRIOR_OFFER_EXEC_READY_RE.search(tail):
        return 'execution_ready'
    return 'none'


def classify_turn_commitment(
    text,
    *,
    prior_turn_was_proposal=False,
    pending_design_confirm=False,
    prior_assistant_offer='none',
    is_internal_execution=False,
):
    """Classify user speech-act commitment into `authorized`, `plan_only`, or `uncommitted`."""
    if is_internal_execution:
        return TURN_COMMITMENT_AUTHORIZED
    cleaned = strip_team_envelopes(text)
    if not cleaned:
        return TURN_COMMITMENT_UNCOMMITTED
    recheck_match = None
    for match in _PLAN_RECHECK_RE.finditer(cleaned):
        recheck_match = match
    if recheck_match is not None:
        tail = cleaned[recheck_match.end():].strip()
        if not tail or not has_execution_mandate(tail):
            return TURN_COMMITMENT_PLAN_ONLY
    defer_match = None
    for match in _EXPLICIT_DESIGN_DEFER_RE.finditer(cleaned):
        defer_match = match
    if defer_match is not None:
        tail = cleaned[defer_match.end():].strip()
        if not tail or not has_execution_mandate(tail):
            head = cleaned[:defer_match.start()].strip()
            local_window = cleaned[defer_match.start():defer_match.end() + 8]
            is_local_defer = bool(
                head
                and not _GLOBAL_CODING_DEFER_RE.search(local_window)
                and (
                    _LOCAL_ITEM_DEFER_PREFIX_RE.search(head)
                    or re.match(r'^(?:先(?:别|不要|不)|暂(?:时)?不)(?:着急|急着)?做$', defer_match.group(0))
                )
            )
            if not (is_local_defer and has_execution_mandate(head)):
                return TURN_COMMITMENT_PLAN_ONLY
    from tatai.core import goal_anchor
    allow_offer_confirm = (
        prior_assistant_offer == 'execution_ready'
        or pending_design_confirm
        or (prior_turn_was_proposal and prior_assistant_offer != 'plan_first')
    )
    if allow_offer_confirm:
        # Confirmation words can start a modal question instead of approving a proposal.
        if _ORAL_PARTICLE_END_RE.search(cleaned) and is_acceptance_query(cleaned):
            return TURN_COMMITMENT_PLAN_ONLY
        if (
            not goal_anchor.is_substantive_goal(cleaned)
            or goal_anchor.is_short_choice_approval(cleaned)
        ):
            return TURN_COMMITMENT_AUTHORIZED
        confirm_match = _CONFIRM_LEAD_RE.match(cleaned)
        if confirm_match:
            rest = cleaned[confirm_match.end():].strip()
            if not rest:
                return TURN_COMMITMENT_AUTHORIZED
            blocked_rest = (
                bool(_CONFIRM_ADVERSATIVE_LEAD_RE.match(rest))
                or is_planning_or_discussion_prompt(rest)
                or is_acceptance_query(rest)
                or has_diagnostic_look_clause(rest)
            )
            if not blocked_rest and (
                has_execution_mandate(rest)
                or goal_anchor.is_short_choice_approval(rest)
                or (
                    (prior_assistant_offer == 'execution_ready' or pending_design_confirm)
                    and not _DECLARATIVE_NEED_RE.match(rest)
                    and not _is_question_clause(rest)
                )
            ):
                return TURN_COMMITMENT_AUTHORIZED
        numbered_lead = _NUMBERED_ITEM_LEAD_RE.match(cleaned)
        if numbered_lead:
            first_line, _, trailing = cleaned[numbered_lead.end():].partition('\n')
            first_item = first_line.strip()
            first_confirm = _CONFIRM_LEAD_RE.match(first_item)
            if first_confirm and not _CONFIRM_ADVERSATIVE_LEAD_RE.match(first_item[first_confirm.end():].strip()):
                if not trailing.strip() or not _DESIGN_CANCEL_RE.search(trailing):
                    return TURN_COMMITMENT_AUTHORIZED
    if has_execution_mandate(cleaned):
        return TURN_COMMITMENT_AUTHORIZED
    if (
        is_planning_or_discussion_prompt(cleaned)
        or is_acceptance_query(cleaned)
        or has_diagnostic_look_clause(cleaned)
    ):
        return TURN_COMMITMENT_PLAN_ONLY
    return TURN_COMMITMENT_UNCOMMITTED


def classify_design_confirm_reply(text, *, has_pending_wave=False):
    """Classify a user composer reply while paused at a `design_confirm` checkpoint."""
    cleaned = strip_team_envelopes(text)
    if not cleaned:
        return 'approve'
    if _DESIGN_CANCEL_RE.search(cleaned) and not has_execution_mandate(cleaned):
        return 'cancel'
    from tatai.core import goal_anchor
    normalized_bare = re.sub(r'[\s。！!~～]+$', '', cleaned)
    has_alt_choice = bool(has_pending_wave and _DESIGN_OPTION_SELECTOR_RE.search(cleaned))
    if not has_alt_choice and not _PLAN_RECHECK_RE.search(cleaned):
        if not goal_anchor.is_substantive_goal(cleaned) or _PURE_DESIGN_APPROVAL_RE.match(normalized_bare):
            return 'approve'
    if classify_turn_commitment(cleaned, pending_design_confirm=True) == TURN_COMMITMENT_AUTHORIZED:
        return 'approve_with_revision'
    return 'revise'


def design_revision_requires_reconfirm(text):
    """Return True only when a design-confirm reply explicitly asks to recheck/defer/discuss before coding."""
    cleaned = strip_team_envelopes(text)
    if not cleaned:
        return False
    recheck_match = None
    for match in _PLAN_RECHECK_RE.finditer(cleaned):
        recheck_match = match
    if recheck_match is not None:
        tail = cleaned[recheck_match.end():].strip()
        if not tail or not has_execution_mandate(tail):
            return True
    if _EXPLICIT_DESIGN_DEFER_RE.search(cleaned):
        return True
    if has_execution_mandate(cleaned):
        return False
    return bool(
        is_planning_or_discussion_prompt(cleaned)
        or is_acceptance_query(cleaned)
        or has_diagnostic_look_clause(cleaned)
    )


def extract_user_acceptance_items(text):
    """Compatibility entry point. User requirements are distilled by the goal ledger."""
    return []


_REQUIRES_HUMAN_RE = re.compile(
    r'解锁[^\n。；;]{0,12}(?:手机|真机|设备|屏幕)'
    r'|(?:手机|真机|设备)[^\n。；;]{0,8}解锁'
    r'|真机解锁|物理手机|实体手机|人工扫码|人工确认|人工介入|手动解锁'
    r'|需要(?:用户|人工)[^\n。；;]{0,12}(?:操作|确认|授权|解锁|扫码|配合|点击)'
    r'|(?:由|请)用户(?:本人)?(?:先|手动)?(?:解锁|扫码|确认|授权|操作)'
)


def _detect_requires_human(text):
    """Conservatively detect explicit physical or human-precondition phrases in acceptance text."""
    if not isinstance(text, str) or not text.strip():
        return False
    return bool(_REQUIRES_HUMAN_RE.search(text))


class _AcceptanceDirectiveText(str):
    def __new__(cls, value, requires_human=None):
        obj = super().__new__(cls, value)
        obj.requires_human = requires_human
        return obj


def _parse_tag_attrs(attr_str):
    attrs = {}
    rest = attr_str or ''
    while rest.strip():
        m = _TAG_ATTR_RE.match(rest)
        if not m or m[1].lower() in attrs:
            break
        attrs[m[1].lower()] = next(part for part in m.groups()[1:] if part is not None)
        rest = rest[m.end():]
    return attrs


def _attrs_requires_human(attrs):
    if not isinstance(attrs, dict):
        return None
    raw_rh = attrs.get('requires_human')
    if isinstance(raw_rh, str):
        val = raw_rh.strip().lower()
        if val in {'1', 'true', 'yes'}:
            return True
        if val in {'0', 'false', 'no'}:
            return False
    kind = attrs.get('kind')
    if isinstance(kind, str) and kind.strip().lower() == 'human':
        return True
    return None


def parse_acceptance_directives(text, *, include_meta=False):
    items = []
    for block in ACCEPTANCE_TAG_RE.finditer(text or ''):
        block_attrs = _parse_tag_attrs(block.group(1))
        block_rh = _attrs_requires_human(block_attrs)
        body = block.group(2)
        tagged = list(ACCEPTANCE_ITEM_RE.finditer(body))
        if tagged:
            for item_match in tagged:
                item_attrs = _parse_tag_attrs(item_match.group(1))
                item_rh = _attrs_requires_human(item_attrs)
                rh = item_rh if item_rh is not None else block_rh
                item_text = item_match.group(2)
                items.append((item_text, rh))
        else:
            for line in body.splitlines():
                if _ACCEPTANCE_LIST_RE.match(line):
                    items.append((_ACCEPTANCE_LIST_RE.sub('', line, count=1), block_rh))
    recent = items[-20:]
    if include_meta:
        return [
            {
                'text': item_text,
                'requires_human': rh if rh is not None else _detect_requires_human(item_text),
            }
            for item_text, rh in recent
        ]
    return [_AcceptanceDirectiveText(item_text, requires_human=rh) for item_text, rh in recent]


def _acceptance_projection(root_sid, items):
    return [
        dict(item, root_session_id=root_sid, required=True,
             requires_human=bool(item['requires_human']), origin_turn_seq=0)
        for item in items if item['kind'] == 'north_star'
    ]


def list_acceptance_items(root_sid, data_dir=None):
    ledger = goal_ledger.get_session_ledger(root_sid, data_dir=data_dir)
    return _acceptance_projection(root_sid, ledger['items'])


def upsert_acceptance_items(root_sid, items, *, source='user', updated_by='system', turn_start_seq=None, data_dir=None):
    """Bridge explicit board additions to the session ledger."""
    if source not in {'user', 'lead'}:
        raise ValueError('无效的验收项来源')
    if source != 'user':
        return 0
    existing = {item['item_key']: item for item in list_acceptance_items(root_sid, data_dir)}
    changed = 0
    for item in items:
        if isinstance(item, str):
            item = {'text': item, 'requires_human': getattr(item, 'requires_human', None)}
        value = item.get('text') if isinstance(item, dict) else None
        if not isinstance(value, str):
            continue
        value = ' '.join(value.split())[:1200]
        canonical = unicodedata.normalize('NFKC', value).casefold().rstrip('.。;； ')
        if not canonical:
            continue
        key = hashlib.sha256(canonical.encode()).hexdigest()[:24]
        prior = existing.get(key)
        explicit = item.get('requires_human')
        requires_human = (explicit is True or (isinstance(explicit, str) and
                                               explicit.strip().lower() in {'1', 'true', 'yes'}))
        if prior is not None and (explicit is None or prior['requires_human'] == requires_human):
            continue
        existing[key] = goal_ledger.upsert_item(
            root_sid, key, 'north_star', value, requires_human=requires_human, data_dir=data_dir,
        )
        changed += 1
    return changed


def last_closed_gate_boundary(root_sid, *, before_seq=None, data_dir=None):
    """Return `(seq, created_at)` of the latest PASS/ACCEPTED gate ledger entry before `before_seq`, or `(0, 0.0)`."""
    if not isinstance(root_sid, str) or not root_sid:
        return (0, 0.0)
    conn = _open_db(data_dir)
    if conn is None:
        return (0, 0.0)
    with closing(conn):
        if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='team_ledger'"
        ).fetchone():
            return (0, 0.0)
        sql = "SELECT seq, meta_json, created_at FROM team_ledger WHERE root_session_id=? AND entry_kind='gate'"
        params = [root_sid]
        if isinstance(before_seq, int) and not isinstance(before_seq, bool) and before_seq > 0:
            sql += ' AND seq < ?'
            params.append(before_seq)
        sql += ' ORDER BY seq DESC'
        for row in conn.execute(sql, params):
            try:
                meta = json.loads(row['meta_json'] or '{}')
            except (TypeError, ValueError):
                continue
            if isinstance(meta, dict) and meta.get('gate_verdict') in ('PASS', 'ACCEPTED'):
                return (int(row['seq']), float(row['created_at'] or 0.0))
    return (0, 0.0)


def filter_active_turn_acceptance_items(
    items,
    *,
    turn_start_seq=0,
    turn_started_at=0.0,
    pure_query=False,
    substantive_new_goal=False,
    last_closed_seq=0,
    last_closed_at=0.0,
    goal_origin_seq=0,
    prior_goal_closed_seq=0,
    prior_goal_closed_at=0.0,
):
    """Keep north-star criteria until explicitly waived, independent of prior gate turns."""
    return [
        item for item in (items or ())
        if item.get('kind', 'north_star') == 'north_star' and item['status'] != 'waived'
    ]


def apply_gate_acceptance_updates(
    root_sid, updates, *, verified_tree_sha='', verified_seq=0, snapshot=None, data_dir=None,
):
    evidenced = [
        dict(update, evidence=update['evidence'].strip()[:2400])
        for update in updates
        if isinstance(update.get('evidence'), str) and update['evidence'].strip()
    ]
    if not evidenced:
        return 0
    return goal_ledger.apply_verification_updates(
        root_sid, evidenced, verified_tree_sha=verified_tree_sha, verified_seq=verified_seq,
        snapshot=snapshot, data_dir=data_dir,
    )


def waive_acceptance_item(root_sid, item_key, reason='', data_dir=None):
    return goal_ledger.waive_item(root_sid, item_key, reason, data_dir=data_dir)


def reopen_acceptance_item(root_sid, item_key, data_dir=None):
    return goal_ledger.reopen_item(root_sid, item_key, data_dir=data_dir)


def delete_acceptance_item(root_sid, item_key, data_dir=None):
    return goal_ledger.delete_item(root_sid, item_key, data_dir=data_dir)


def auto_waive_discussion_acceptance_items(root_sid, *, data_dir=None):
    """Compatibility entry point. Only explicit ledger status controls waiver."""
    return []


def format_acceptance_block(root_sid, *, required_only=False, active_items=None, data_dir=None):
    ledger = goal_ledger.get_session_ledger(root_sid, data_dir=data_dir)
    if required_only or active_items is not None:
        keys = None if active_items is None else {item['item_key'] for item in active_items}
        ledger['items'] = [
            item for item in filter_active_turn_acceptance_items(ledger['items'])
            if keys is None or item['item_key'] in keys
        ]
    if not (ledger['items'] or ledger['pending_messages']):
        return ''
    return goal_ledger.format_prompt_block(ledger)


def public_session_info(root_session_id, data_dir=None, *, slim=False, copy_result=True):
    """Return public team state. In-process slim readers can borrow the projection."""
    if slim:
        return team_summary_info(root_session_id, data_dir, copy_result=copy_result)
    return serialize_team_session(
        get_team_session(root_session_id, data_dir=data_dir), data_dir=data_dir,
    )


def resolve_worker_session_origin(worker_sid, data_dir=None):
    """Read current or historical worker bindings without creating/migrating a database."""
    if not isinstance(worker_sid, str) or not worker_sid:
        return None
    with _lock:
        conn = _open_db(data_dir, write=False)
        if conn is None:
            return None
        try:
            row = conn.execute(
                'SELECT root_session_id, role_id, updated_at, '
                'CASE WHEN worker_session_id=? THEN 0 ELSE 1 END AS match_rank FROM team_workers '
                'WHERE worker_session_id=? OR native_session_id=? '
                'UNION ALL SELECT root_session_id, role_id, updated_at, '
                'CASE WHEN worker_session_id=? THEN 0 ELSE 1 END AS match_rank FROM team_worker_history '
                'WHERE worker_session_id=? OR native_session_id=? '
                'ORDER BY match_rank ASC, updated_at DESC LIMIT 1', (worker_sid,) * 6,
            ).fetchone()
            return {'root_session_id': row['root_session_id'], 'role_id': row['role_id']} if row else None
        finally:
            conn.close()


def serialize_team_session(info, data_dir=None, *, slim=False):
    """Project an already-loaded team session for the API."""
    if not info or info['state'].get('enabled', True) is not True:
        return None
    cfg = info['config']
    st = info['state']
    roles = cfg.get('roles') or []
    sticky_id = sticky_role_id(cfg, st)
    sticky_mention = next((r['mention'] for r in roles if r['id'] == sticky_id), None)
    active_role_id = st.get('active_role_id')
    active_role = next((r for r in roles if r['id'] == active_role_id or r['mention'] == active_role_id), None)
    gate_state = st.get('final_gate_state')
    if slim and isinstance(gate_state, dict):
        gate_state = {
            key: gate_state[key]
            for key in ('status', 'round', 'max_rejections', 'accepted_at', 'stagnation_stop_loss')
            if key in gate_state
        }
    public_roles = []
    for role in roles:
        public_role = {
            'id': role['id'],
            'mention': role['mention'],
            'name': role['name'],
            'color': role['color'],
            'host': role['host'],
            'model': role['model'],
            'level': normalize_role_level(role.get('level')),
            'enabled': role.get('enabled', True),
            'optional': role.get('optional', False),
        }
        if is_manual_only_role(role):
            public_role['manual_only'] = True
        if not slim:
            public_role.update(
                harness=role['harness'],
                effort=role['effort'],
                permission_mode=role['permission_mode'],
                archive_mode=role.get('archive_mode') if role.get('archive_mode') in VALID_ARCHIVE_MODES else 'auto',
                session_policy=role.get('session_policy') if role.get('session_policy') in VALID_SESSION_POLICIES else 'auto',
                can_delegate=role['can_delegate'],
                review_gate=role['review_gate'],
                pause_after=role['pause_after'],
                prompt=role.get('prompt', ''),
                bound_worker_sid=(info['workers'].get(role['id']) or {}).get('worker_session_id'),
            )
        if not slim:
            for key in ('model_provider', 'codex_profile', 'fallback_channels'):
                if key in role:
                    public_role[key] = json.loads(json.dumps(role[key]))
        public_roles.append(public_role)
    effective_entry = next((r['mention'] for r in cfg['roles']
        if r['id'] == entry_role_id(cfg)), cfg.get('coordinator_role'))
    payload = {
        'enabled': True,
        'preset_id': cfg.get('id'),
        'id': cfg.get('id'),
        'name': cfg.get('name'),
        'mode': cfg.get('mode', 'dynamic'),
        'coordinator_role': cfg.get('coordinator_role'),
        'entry_role': effective_entry,
        'sticky_role_id': sticky_id,
        'sticky_role_mention': sticky_mention,
        'default_role': sticky_mention or effective_entry,
        'max_hops': cfg.get('max_hops', 6),
        'max_revisions': cfg.get('max_revisions', 2),
        'max_role_cycles': cfg.get('max_role_cycles', 3),
        'stage_budget_minutes': cfg.get('stage_budget_minutes', DEFAULT_STAGE_BUDGET_MINUTES),
        'stage_budget_uncached_tokens': cfg.get('stage_budget_uncached_tokens', DEFAULT_STAGE_BUDGET_UNCACHED_TOKENS),
        'auto_resume_on_restart': cfg.get('auto_resume_on_restart', True) is not False,
        'phase_label': st.get('phase_label'),
        'active_probe': st.get('active_probe'),
        'final_gate_state': gate_state,
        'async_review_state': st.get('async_review_state'),
        'status': st.get('status', 'idle'),
        'last_turn_outcome': st.get('last_turn_outcome'),
        'last_turn_trigger_kind': st.get('last_turn_trigger_kind'),
        'active_role_id': active_role_id,
        'active_role_name': active_role['name'] if active_role else (
            st.get('active_role_name') if active_role_id == '__final_gate__' else None
        ),
        'active_role_host': (st.get('active_role_host') or active_role['host']) if active_role else (
            st.get('active_role_host') if active_role_id == '__final_gate__' else None
        ),
        'active_harness': st.get('active_harness'),
        'active_task_brief': st.get('active_task_brief'),
        'active_worker_sid': st.get('active_worker_sid'),
        'active_roles': list(st.get('active_roles') or []),
        'stage_index': st.get('stage_index'),
        'total_stages': st.get('total_stages'),
        'revision_count': st.get('revision_count', 0),
        'hop_count': st.get('hop_count', 0),
        'budget_hop_count': st.get('budget_hop_count', 0),
        'checkpoint': st.get('checkpoint'),
        'stage_duration_notice': st.get('stage_duration_notice'),
        'last_error': st.get('last_error'),
        'aiden_degraded_channels': [
            str(ch).strip().lower()
            for ch in (st.get('aiden_degraded_channels') or ())
            if isinstance(ch, str) and ch.strip()
        ],
        'aiden_degraded_models': [
            str(m).strip().lower()
            for m in (st.get('aiden_degraded_models') or ())
            if isinstance(m, str) and m.strip()
        ],
        'aiden_degraded_reason': (
            str(st.get('aiden_degraded_reason')).strip()
            if isinstance(st.get('aiden_degraded_reason'), str) and st.get('aiden_degraded_reason').strip()
            else None
        ),
        'hosts': list(dict.fromkeys(r['host'] for r in active_roles(cfg))),
        'roles': public_roles,
    }
    if not slim and 'channel_policy' in cfg:
        payload['channel_policy'] = copy.deepcopy(cfg['channel_policy'])
    if slim:
        payload.update(slim=True, role_count=len(public_roles))
    else:
        root_sid = info['root_session_id']
        ledger = goal_ledger.serialize_public_ledger(root_sid, data_dir=data_dir)
        payload.update(
            description=cfg.get('description', ''),
            final_gate=copy.deepcopy(cfg['final_gate']),
            research_route=copy.deepcopy(cfg['research_route']),
            acceptance_items=_acceptance_projection(root_sid, ledger['items']),
            goal_ledger=ledger,
        )
    if not slim:
        for key in ('auto_chain', 'proposal_review'):
            if key in cfg:
                payload[key] = copy.deepcopy(cfg[key])
    return payload


def enable_team_session(
    root_session_id,
    team_config,
    *,
    baseline_messages=None,
    delta_messages=None,
    bind_role_id=None,
    bind_worker_sid=None,
    bind_provider=None,
    bind_native_id=None,
    virtual_root=False,
    data_dir=None,
):
    """Create or upgrade `root_session_id` into a Multi-Agent Team Session."""
    clean_cfg = validate_team_config(team_config)
    ensure_seeded(data_dir)
    now = time.time()
    with _lock:
        conn = _open_db(data_dir, write=True)
        try:
            conn.execute('BEGIN IMMEDIATE')
            existing = conn.execute(
                'SELECT config_json, state_json FROM team_sessions WHERE root_session_id=?',
                (root_session_id,),
            ).fetchone()
            state = json.loads(existing['state_json']) if existing else {
                'status': 'idle',
                'turn_read_only': False,
                'turn_id': None,
                'active_role_id': None,
                'sticky_role_id': None,
                'sticky_role_source': None,
                'active_worker_sid': None,
                'active_roles': [],
                'active_probe': None,
                'stage_index': 0,
                'total_stages': len(clean_cfg['roles']),
                'hop_count': 0,
                'budget_hop_count': 0,
                'revision_count': 0,
                'checkpoint': None,
                'last_error': None,
            }
            if virtual_root:
                state['virtual_root'] = True
            reopening = existing and state.get('enabled', True) is not True
            single_model_role_id = state.pop('single_model_role_id', None)
            legacy_history = not existing and conn.execute(
                'SELECT 1 FROM team_ledger WHERE root_session_id=? LIMIT 1', (root_session_id,),
            ).fetchone()
            if reopening:
                state['enabled'] = True
                state.pop('disabled_at', None)
                state.pop('single_model_baseline_count', None)
            if sticky_role_id(clean_cfg, state) is None:
                state['sticky_role_id'] = None
                state['sticky_role_source'] = None
            if state.get('execution_steward') is not None and active_execution_steward(clean_cfg, state) is None:
                state['execution_steward'] = None
            state['total_stages'] = len(clean_cfg['roles'])
            snapshot = _session_config_snapshot(conn, clean_cfg)
            with _session_commit(conn, data_dir, root_session_id, session=True, workers=True, ledger='import'):
                conn.execute(
                    'INSERT OR REPLACE INTO team_sessions(root_session_id, config_json, state_json, updated_at) VALUES(?,?,?,?)',
                    (root_session_id, json.dumps(snapshot, ensure_ascii=False), json.dumps(state, ensure_ascii=False), now),
                )
                last_seq = 0
                if reopening or legacy_history:
                    previous_config = json.loads(existing['config_json']) if existing else clean_cfg
                    previous_coordinator = single_model_role_id or coordinator_role_id(previous_config)
                    worker = conn.execute(
                        'SELECT worker_session_id FROM team_workers WHERE root_session_id=? AND role_id=?',
                        (root_session_id, previous_coordinator),
                    ).fetchone() if reopening else None
                    native_sid = (worker['worker_session_id'] if worker else None) or root_session_id
                    for message in delta_messages or ():
                        role = message.get('role')
                        if role not in {'user', 'assistant'}:
                            continue
                        if role == 'user':
                            cleaned_text = sanitize_team_user_message(message.get('text') or '')
                            if cleaned_text is None:
                                continue
                            message = dict(message, text=cleaned_text)
                        else:
                            _, cleaned_text = extract_and_strip_no_proposal(message.get('text') or '')
                            message = dict(message, text=cleaned_text)
                        _insert_ledger_entry(
                            conn, root_session_id, 'user' if role == 'user' else 'role_reply',
                            message.get('text') or '', previous_coordinator if role == 'assistant' else None,
                            {'single_model_message': message, 'native_session_id': native_sid}, now,
                        )
                    last_seq = _insert_ledger_entry(
                        conn, root_session_id, 'system', '已重新开启多 Agent 协作', None,
                        {'kind': 'mode_divider', 'mode': 'team'}, now,
                    )
                    if reopening:
                        conn.execute(
                            'UPDATE team_workers SET cursor_seq=?, updated_at=? WHERE root_session_id=? AND role_id=?',
                            (last_seq, now, root_session_id, previous_coordinator),
                        )
                if not existing and not legacy_history and (baseline_messages or bind_worker_sid):
                    target_role = None
                    if bind_role_id:
                        target_role = next((r for r in clean_cfg['roles'] if r['id'] == bind_role_id or r['mention'] == bind_role_id), None)
                    if target_role is None and bind_provider:
                        target_role = next((r for r in clean_cfg['roles'] if r['host'] == bind_provider), None)
                    if target_role is None:
                        target_role = clean_cfg['roles'][0]
                    for msg in baseline_messages or ():
                        if not isinstance(msg, dict):
                            continue
                        m_role = msg.get('role')
                        m_text = (msg.get('text') or '').strip()
                        if m_role == 'user' and m_text:
                            cleaned_user = sanitize_team_user_message(m_text)
                            if cleaned_user is None or not cleaned_user.strip():
                                continue
                            cur = conn.execute(
                                'INSERT INTO team_ledger(root_session_id, entry_kind, role_id, text, meta_json, created_at) VALUES(?,?,?,?,?,?)',
                                (root_session_id, 'user', None, cleaned_user, '{"imported_baseline":true}', now),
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
                        _upsert_worker_history(
                            conn, root_session_id, bind_worker_sid,
                            role_id=target_role['id'], provider=bind_provider, native_session_id=bind_native_id, now=now,
                        )
        finally:
            conn.close()
    return public_session_info(root_session_id, data_dir=data_dir)


def update_team_session_config(root_session_id, team_config, data_dir=None):
    clean_cfg = validate_team_config(team_config)
    omitted = [
        key for key in ('description', 'final_gate', 'research_route',
                        'stage_budget_minutes', 'stage_budget_uncached_tokens')
        if key not in team_config
    ]
    roles_without_prompt = [
        role for raw, role in zip(team_config['roles'], clean_cfg['roles']) if 'prompt' not in raw
    ]
    ensure_seeded(data_dir)
    now = time.time()
    with _lock:
        conn = _open_db(data_dir, write=True)
        try:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute(
                'SELECT config_json, state_json FROM team_sessions WHERE root_session_id=?',
                (root_session_id,),
            ).fetchone()
            if not row:
                raise KeyError(root_session_id)
            state = json.loads(row['state_json'])
            sticky_id = sticky_role_id(clean_cfg, state)
            check_entry_change = sticky_id is not None and 'entry_role' in team_config
            if omitted or roles_without_prompt or check_entry_change:
                previous = _resolve_session_config(conn, json.loads(row['config_json']))
                if check_entry_change and (
                        entry_role_id(previous) != entry_role_id(clean_cfg)
                        or _configured_entry_role_id(previous) != _configured_entry_role_id(clean_cfg)):
                    sticky_id = None
                for key in omitted:
                    clean_cfg[key] = previous[key]
                previous_roles = _role_index(previous)
                for role in roles_without_prompt:
                    old_role = previous_roles.get(role['id'])
                    if old_role is not None:
                        role['prompt'] = old_role['prompt']
            if sticky_id is None:
                state['sticky_role_id'] = None
                state['sticky_role_source'] = None
            if state.get('execution_steward') is not None and active_execution_steward(clean_cfg, state) is None:
                state['execution_steward'] = None
            state['total_stages'] = len(clean_cfg['roles'])
            snapshot = _session_config_snapshot(conn, clean_cfg)
            with _session_commit(conn, data_dir, root_session_id, session=True):
                conn.execute(
                    'UPDATE team_sessions SET config_json=?, state_json=?, updated_at=? WHERE root_session_id=?',
                    (json.dumps(snapshot, ensure_ascii=False), json.dumps(state, ensure_ascii=False), now, root_session_id),
                )
        finally:
            conn.close()
    return public_session_info(root_session_id, data_dir=data_dir)


def update_team_state(root_session_id, data_dir=None, *, record_manual_stop=False, **updates):
    now = time.time()
    with _lock:
        conn = _open_db(data_dir, write=True)
        try:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute(
                'SELECT state_json FROM team_sessions WHERE root_session_id=?',
                (root_session_id,),
            ).fetchone()
            if not row:
                return None
            state = json.loads(row['state_json'])
            state.update(updates)
            state['sticky_role_source'] = normalize_sticky_role_source(state.get('sticky_role_source'))
            if state.get('sticky_role_id') is None:
                state['sticky_role_source'] = None
            if record_manual_stop:
                seq = conn.execute(
                    'SELECT MAX(seq) FROM team_ledger WHERE root_session_id=?', (root_session_id,),
                ).fetchone()[0]
                state.update(manual_stop_active=True, manual_stop_seq=seq or 0)
            with _session_commit(conn, data_dir, root_session_id, session=True):
                conn.execute(
                    'UPDATE team_sessions SET state_json=?, updated_at=? WHERE root_session_id=?',
                    (json.dumps(state, ensure_ascii=False), now, root_session_id),
                )
        finally:
            conn.close()
    if isinstance(updates.get('async_review_state'), dict):
        from tatai.core.orchestration.runtime_bridge import sync_async_review_result
        sync_async_review_result(root_session_id, updates['async_review_state'], data_dir=data_dir)
    return state


def touch_inflight_checkpoint(root_session_id, data_dir=None):
    """Refresh `inflight_checkpoint.updated_at` while a running turn is still active."""
    if not isinstance(root_session_id, str) or not root_session_id:
        return False
    now = time.time()
    with _lock:
        conn = _open_db(data_dir, write=True)
        try:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute(
                'SELECT state_json FROM team_sessions WHERE root_session_id=?',
                (root_session_id,),
            ).fetchone()
            if not row:
                return False
            state = json.loads(row['state_json'])
            inflight = state.get('inflight_checkpoint')
            if state.get('status') != 'running' or not isinstance(inflight, dict):
                return False
            updated = dict(inflight)
            updated['updated_at'] = now
            state['inflight_checkpoint'] = updated
            with _session_commit(conn, data_dir, root_session_id, session=True):
                conn.execute(
                    'UPDATE team_sessions SET state_json=?, updated_at=? WHERE root_session_id=?',
                    (json.dumps(state, ensure_ascii=False), now, root_session_id),
                )
            return True
        finally:
            conn.close()


def accept_final_gate_fuse(root_session_id, *, note='', expected_round=None, verified_snapshot=None, data_dir=None):
    """Record the human ruling and its ledger event in the same transaction."""
    clean_note = note.strip()
    with _lock:
        conn = _open_db(data_dir, write=True)
        try:
            conn.execute('BEGIN IMMEDIATE')
            with _session_commit(conn, data_dir, root_session_id, session=True, ledger='append'):
                row = conn.execute('SELECT state_json FROM team_sessions WHERE root_session_id=?', (root_session_id,)).fetchone()
                if not row:
                    raise KeyError(root_session_id)
                state = json.loads(row['state_json'])
                if state.get('enabled', True) is not True:
                    raise ValueError('当前会话尚未开启多 Agent 协作')
                if state.get('status') == 'running':
                    raise RuntimeError('当前协同任务正在运行，请等待结束后再裁决')
                gate = state.get('final_gate_state') or {}
                changed = gate.get('status') != 'accepted'
                if changed:
                    if gate.get('status') != 'fuse_warning':
                        raise RuntimeError('当前会话不处于终验门禁待裁决状态')
                    if expected_round is not None and expected_round != gate.get('round'):
                        raise RuntimeError('终验状态已变化，请刷新后重试')
                    now = time.time()
                    accepted = {
                        key: gate[key] for key in (
                            'round', 'max_rejections', 'model', 'effort', 'host', 'gate_tier', 'tier_reason',
                            'summary', 'hard_issues', 'target_goal_snippet', 'stagnation_stop_loss',
                        ) if key in gate
                    }
                    accepted.update(status='accepted', gate_verdict='ACCEPTED', accepted_at=now, accepted_by='user')
                    if clean_note:
                        accepted['accept_note'] = clean_note
                    state['final_gate_state'] = accepted
                    if isinstance(verified_snapshot, dict) and verified_snapshot:
                        state['last_verified_snapshot'] = dict(verified_snapshot)
                    state.pop('recent_review_history', None)
                    conn.execute(
                        'UPDATE team_sessions SET state_json=?, updated_at=? WHERE root_session_id=?',
                        (json.dumps(state, ensure_ascii=False), now, root_session_id),
                    )
                    _insert_ledger_entry(conn, root_session_id, 'gate', '人工已采纳当前结果', None, {
                        'gate_verdict': 'ACCEPTED',
                        'round': gate.get('round'),
                        'max_rejections': gate.get('max_rejections'),
                        **({'tier_reason': gate['tier_reason']} if 'tier_reason' in gate else {}),
                        'summary': clean_note or '你已确认采纳当前结果，已解除终验门禁待裁决状态。',
                        'accepted_at': now,
                        'previous_verdict': 'FUSE_WARNING',
                        'previous_summary': gate.get('summary'),
                        'previous_hard_issues': gate.get('hard_issues') or [],
                    }, now)
        finally:
            conn.close()
        return public_session_info(root_session_id, data_dir=data_dir), changed


def get_async_review_alert(root_session_id, alert_id, data_dir=None):
    """Look up the async code review alert ledger entry matching `root_session_id` and `alert_id`."""
    if not isinstance(root_session_id, str) or not root_session_id:
        return None
    if not isinstance(alert_id, str) or not alert_id:
        return None
    with _lock:
        conn = _open_db(data_dir, write=False)
        if conn is None:
            return None
        try:
            rows = conn.execute(
                "SELECT seq, text, meta_json, created_at FROM team_ledger "
                "WHERE root_session_id=? AND entry_kind='system' ORDER BY seq DESC",
                (root_session_id,),
            ).fetchall()
            for r in rows:
                try:
                    meta = json.loads(r['meta_json'] or '{}')
                except (TypeError, json.JSONDecodeError):
                    meta = {}
                if (
                    isinstance(meta, dict)
                    and meta.get('kind') == 'async_review_alert'
                    and meta.get('alert_id') == alert_id
                ):
                    return {
                        'seq': r['seq'],
                        'text': r['text'],
                        'meta': meta,
                        'created_at': r['created_at'],
                    }
            return None
        finally:
            conn.close()


def resolve_async_review_alert(root_session_id, alert_id, *, status, resolved_by='user', data_dir=None):
    """Resolve an async review alert (`dismissed` or `fix_dispatched`) inside one transaction."""
    if status not in ('resolved', 'dismissed', 'fix_dispatched'):
        raise ValueError(f'无效的审查提醒处理状态：{status}')
    if not isinstance(root_session_id, str) or not root_session_id:
        return None, False
    if not isinstance(alert_id, str) or not alert_id:
        return public_session_info(root_session_id, data_dir=data_dir), False
    changed = False
    resolved_state = None
    with _lock:
        conn = _open_db(data_dir, write=True)
        try:
            conn.execute('BEGIN IMMEDIATE')
            with _session_commit(conn, data_dir, root_session_id, session=True, ledger='rewrite'):
                rows = conn.execute(
                    "SELECT seq, meta_json FROM team_ledger "
                    "WHERE root_session_id=? AND entry_kind='system' ORDER BY seq DESC",
                    (root_session_id,),
                ).fetchall()
                matched_seq = None
                matched_meta = None
                for r in rows:
                    try:
                        meta = json.loads(r['meta_json'] or '{}')
                    except (TypeError, json.JSONDecodeError):
                        meta = {}
                    if (
                        isinstance(meta, dict)
                        and meta.get('kind') == 'async_review_alert'
                        and meta.get('alert_id') == alert_id
                    ):
                        matched_seq = r['seq']
                        matched_meta = meta
                        break
                if matched_seq is not None and matched_meta.get('status') != status:
                    now = time.time()
                    matched_meta['status'] = status
                    matched_meta['resolved_at'] = now
                    matched_meta['resolved_by'] = resolved_by
                    if status in ('resolved', 'dismissed'):
                        matched_meta['findings'] = [dict(f, resolved=True) if isinstance(f, dict) else f
                                                   for f in matched_meta.get('findings') or []]
                    conn.execute(
                        'UPDATE team_ledger SET meta_json=? WHERE seq=?',
                        (json.dumps(matched_meta, ensure_ascii=False), matched_seq),
                    )
                    sess_row = conn.execute(
                        'SELECT state_json FROM team_sessions WHERE root_session_id=?',
                        (root_session_id,),
                    ).fetchone()
                    if sess_row:
                        state = json.loads(sess_row['state_json'])
                        state['async_review_rev'] = int(state.get('async_review_rev') or 0) + 1
                        async_state = state.get('async_review_state')
                        if isinstance(async_state, dict) and async_state.get('alert_id') == alert_id:
                            async_state['status'] = status
                            async_state['resolved_at'] = now
                            if status in ('resolved', 'dismissed'):
                                async_state['findings'] = [dict(f, resolved=True) if isinstance(f, dict) else f
                                                          for f in async_state.get('findings') or []]
                                resolved_state = dict(async_state)
                        conn.execute(
                            'UPDATE team_sessions SET state_json=?, updated_at=? WHERE root_session_id=?',
                            (json.dumps(state, ensure_ascii=False), now, root_session_id),
                        )
                    changed = True
        finally:
            conn.close()
    if resolved_state is not None:
        from tatai.core.orchestration.runtime_bridge import sync_async_review_result
        sync_async_review_result(root_session_id, resolved_state, data_dir=data_dir)
    return public_session_info(root_session_id, data_dir=data_dir), changed


def build_gate_rework_prompt(gate_state, *, note=''):
    """Use the pending findings as concrete instructions for the next turn."""
    def clean(value):
        if not isinstance(value, str):
            return ''
        value = re.sub(r'(?:执行与验证角色的)?原始回执共\s*\d+\s*条[，,]\s*省略\s*\d+\s*条[。.;；]?', '', value)
        value = re.sub(r'\b(?:needs_execution|needs_report_fix|needs_user_waiver|disclosed_blocker|unmet_criterion|hidden_failure|scope_shrinkage|FUSE_WARNING)\b', '', value)
        return re.sub(r'仍为\s*failed\b', '仍未通过', value, flags=re.I).strip(' ：:，,。\n\t')

    findings = []
    for issue in gate_state.get('hard_issues') or []:
        parts = [clean(issue.get('item_text')), clean(issue.get('reason'))] if isinstance(issue, dict) else [clean(issue)]
        text = '：'.join(dict.fromkeys(filter(None, parts)))
        if text:
            findings.append(text)
    if not findings:
        findings.append(clean(gate_state.get('summary')) or '核对上一轮终验熔断卡所列的未完成事项。')
    lines = ['请按上一轮终验门禁指出的缺口继续返修，逐项核对并完成必要的修复或补测。']
    lines.extend(f'{index}. {finding}' for index, finding in enumerate(findings, 1))
    lines.append('完成后给出各项的验证结果和证据。仍有阻塞时，请说明原因和所需的前置条件。')
    if note.strip():
        lines.append(f'我的补充要求：{note.strip()}')
    return '\n'.join(lines)


def disable_team_session(root_session_id, *, baseline_count=None, data_dir=None):
    """Exit multi-agent mode for `root_session_id` and revert to single-model session."""
    if not root_session_id:
        return False
    with _lock:
        conn = _open_db(data_dir, write=True)
        try:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute(
                'SELECT config_json, state_json FROM team_sessions WHERE root_session_id=?', (root_session_id,),
            ).fetchone()
            if not row:
                return False
            state = json.loads(row['state_json'])
            if state.get('enabled', True) is not True:
                return False
            config = _resolve_session_config(conn, json.loads(row['config_json']))
            now = time.time()
            state.update(
                enabled=False, disabled_at=now, status='idle', active_role_id=None,
                active_worker_sid=None, checkpoint=None, active_roles=[], active_harness=None,
                active_worker_baseline=0, active_task_brief=None, active_role_name=None,
                active_role_host=None, turn_id=None, turn_read_only=False, workflow_actor_sid=None,
                phase_label=None, active_probe=None, final_gate_state=None, hold_coordinator_draft=False, last_error=None,
                inflight_checkpoint=None, restart_recovery_attempts=[], sticky_role_id=None, sticky_role_source=None,
                execution_steward=None,
                single_model_role_id=coordinator_role_id(config),
            )
            if baseline_count is not None:
                state['single_model_baseline_count'] = baseline_count
            with _session_commit(conn, data_dir, root_session_id, session=True, ledger='append'):
                conn.execute(
                    'UPDATE team_sessions SET state_json=?, updated_at=? WHERE root_session_id=?',
                    (json.dumps(state, ensure_ascii=False), now, root_session_id),
                )
                _insert_ledger_entry(
                    conn, root_session_id, 'system', '已切回单模型模式 · 后续消息直接由单模型回复', None,
                    {'kind': 'mode_divider', 'mode': 'single'}, now,
                )
        finally:
            conn.close()
        return True


def base_role_id(role_key):
    """Strip parallel-slot suffix (`coder#batch123:1` -> `coder`), returning base role ID."""
    if isinstance(role_key, str) and '#' in role_key:
        return role_key.split('#', 1)[0]
    return role_key


def is_channel_bucket_suffix(part):
    """Channel isolation is not a delegated action slot."""
    return isinstance(part, str) and (part in {'aiden', 'codex-app'} or part.startswith('codex:'))


def role_key_subslot_tokens(role_key):
    """Return delegated slot dimensions, excluding channel bucket dimensions."""
    if not isinstance(role_key, str):
        return ()
    return tuple(part for part in role_key.split('#')[1:]
                 if part and not is_channel_bucket_suffix(part))


def has_delegated_subslot(role_key):
    return bool(role_key_subslot_tokens(role_key))


def _worker_history_matches(existing, root_session_id, role_id, provider, native_session_id):
    return (
        existing is not None
        and existing[0] == root_session_id
        and (role_id is None or existing[1] == role_id)
        and (provider is None or existing[2] == provider)
        and (native_session_id is None or existing[3] == native_session_id)
    )


def _remember_worker_history(db_id, worker_session_id, value):
    if db_id is None or not worker_session_id or value is None:
        return
    if _worker_history_known['db_id'] != db_id:
        _worker_history_known['db_id'] = db_id
        _worker_history_known['entries'] = OrderedDict()
    entries = _worker_history_known['entries']
    entries[worker_session_id] = value
    entries.move_to_end(worker_session_id)
    while len(entries) > _WORKER_HISTORY_KNOWN_LIMIT:
        entries.popitem(last=False)


def _upsert_worker_history(conn, root_session_id, worker_session_id, *, role_id=None, provider=None, native_session_id=None, now=None):
    """Permanently record a non-root worker session so rotations never lose hidden-worker attribution."""
    if not root_session_id or not worker_session_id or worker_session_id == root_session_id:
        return False
    existing = conn.execute(
        'SELECT root_session_id, role_id, provider, native_session_id '
        'FROM team_worker_history WHERE worker_session_id=?',
        (worker_session_id,),
    ).fetchone()
    if existing is not None:
        cur = (existing[0], existing[1], existing[2], existing[3])
        if _worker_history_matches(cur, root_session_id, role_id, provider, native_session_id):
            return True
    ts = time.time() if now is None else float(now)
    conn.execute(
        '''INSERT INTO team_worker_history(
            worker_session_id, root_session_id, role_id, provider, native_session_id, created_at, updated_at
        ) VALUES(?,?,?,?,?,?,?)
        ON CONFLICT(worker_session_id) DO UPDATE SET
            root_session_id=excluded.root_session_id,
            role_id=COALESCE(excluded.role_id, team_worker_history.role_id),
            provider=COALESCE(excluded.provider, team_worker_history.provider),
            native_session_id=COALESCE(excluded.native_session_id, team_worker_history.native_session_id),
            updated_at=excluded.updated_at''',
        (worker_session_id, root_session_id, role_id, provider, native_session_id, ts, ts),
    )
    return True


def record_worker_history(root_session_id, worker_session_id, *, role_id=None, provider=None, native_session_id=None, data_dir=None):
    """Persist a worker->root attribution without overwriting the active `team_workers` slot."""
    if not root_session_id or not worker_session_id or worker_session_id == root_session_id:
        return False
    now = time.time()
    with _lock:
        db_path = _db_file(data_dir)
        fp = _db_fingerprint(db_path)
        db_id = (str(db_path), fp[1], fp[2]) if fp is not None else None
        if db_id is not None and _worker_history_known['db_id'] == db_id:
            cached = _worker_history_known['entries'].get(worker_session_id)
            if _worker_history_matches(cached, root_session_id, role_id, provider, native_session_id):
                return True
        if db_id is not None:
            ro_conn = _open_db(data_dir, write=False)
            if ro_conn is not None:
                try:
                    existing = ro_conn.execute(
                        'SELECT root_session_id, role_id, provider, native_session_id '
                        'FROM team_worker_history WHERE worker_session_id=?',
                        (worker_session_id,),
                    ).fetchone()
                    if existing is not None:
                        cur = (existing[0], existing[1], existing[2], existing[3])
                        _remember_worker_history(db_id, worker_session_id, cur)
                        if _worker_history_matches(cur, root_session_id, role_id, provider, native_session_id):
                            return True
                except sqlite3.OperationalError:
                    pass
                finally:
                    ro_conn.close()
        conn = _open_db(data_dir, write=True)
        try:
            with _session_commit(conn, data_dir, root_session_id, workers=True):
                recorded = _upsert_worker_history(
                    conn, root_session_id, worker_session_id,
                    role_id=role_id, provider=provider, native_session_id=native_session_id, now=now,
                )
            if recorded:
                after_fp = _db_fingerprint(db_path)
                after_id = (str(db_path), after_fp[1], after_fp[2]) if after_fp is not None else None
                row = conn.execute(
                    'SELECT root_session_id, role_id, provider, native_session_id '
                    'FROM team_worker_history WHERE worker_session_id=?',
                    (worker_session_id,),
                ).fetchone()
                if row is not None:
                    _remember_worker_history(after_id, worker_session_id, (row[0], row[1], row[2], row[3]))
        finally:
            conn.close()
    return recorded


def bind_worker_session(
    root_session_id, role_id, worker_session_id, provider, native_session_id=None, cursor_seq=0, data_dir=None,
    *, app_model=None,
):
    now = time.time()
    with _lock:
        conn = _open_db(data_dir, write=True)
        try:
            with _session_commit(conn, data_dir, root_session_id, workers=True):
                # Preserve any previously bound worker before rotating this `(root_session_id, role_id)` slot.
                prev = conn.execute(
                    'SELECT worker_session_id, provider, native_session_id, created_at FROM team_workers WHERE root_session_id=? AND role_id=?',
                    (root_session_id, role_id),
                ).fetchone()
                if prev and prev['worker_session_id'] and prev['worker_session_id'] != root_session_id:
                    _upsert_worker_history(
                        conn, root_session_id, prev['worker_session_id'],
                        role_id=role_id, provider=prev['provider'],
                        native_session_id=prev['native_session_id'], now=prev['created_at'] or now,
                    )
                conn.execute(
                    '''INSERT INTO team_workers(
                        root_session_id, role_id, worker_session_id, provider, native_session_id,
                        cursor_seq, created_at, updated_at, app_model, app_model_sent_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(root_session_id, role_id) DO UPDATE SET
                        worker_session_id=excluded.worker_session_id, provider=excluded.provider,
                        native_session_id=excluded.native_session_id,
                        cursor_seq=CASE
                            WHEN team_workers.worker_session_id=excluded.worker_session_id
                                 AND team_workers.provider=excluded.provider
                            THEN MAX(team_workers.cursor_seq, excluded.cursor_seq)
                            ELSE excluded.cursor_seq
                        END,
                        updated_at=excluded.updated_at,
                        app_model=CASE
                            WHEN excluded.app_model IS NOT NULL THEN excluded.app_model
                            WHEN team_workers.worker_session_id=excluded.worker_session_id
                                 AND team_workers.provider=excluded.provider THEN team_workers.app_model
                        END,
                        app_model_sent_at=CASE
                            WHEN excluded.app_model IS NOT NULL THEN excluded.app_model_sent_at
                            WHEN team_workers.worker_session_id=excluded.worker_session_id
                                 AND team_workers.provider=excluded.provider THEN team_workers.app_model_sent_at
                            ELSE 0
                        END''',
                    (
                        root_session_id, role_id, worker_session_id, provider, native_session_id,
                        cursor_seq, now, now, app_model, now if app_model else 0,
                    ),
                )
                _upsert_worker_history(
                    conn, root_session_id, worker_session_id,
                    role_id=role_id, provider=provider, native_session_id=native_session_id, now=now,
                )
        finally:
            conn.close()


def record_worker_app_model(worker_session_id, model, *, sent_at, data_dir=None):
    """Persist an acknowledged Antigravity App model even if the worker reply is interrupted."""
    with _lock:
        conn = _open_db(data_dir, write=True)
        try:
            conn.execute('BEGIN IMMEDIATE')
            roots = tuple(row[0] for row in conn.execute(
                "SELECT DISTINCT root_session_id FROM team_workers "
                "WHERE worker_session_id=? AND provider='antigravity' AND app_model_sent_at<=?",
                (worker_session_id, sent_at),
            ))
            with _session_commit(conn, data_dir, roots, entry=True):
                conn.execute(
                    """UPDATE team_workers SET app_model=?, app_model_sent_at=?
                       WHERE worker_session_id=? AND provider='antigravity' AND app_model_sent_at<=?""",
                    (model, sent_at, worker_session_id, sent_at),
                )
        finally:
            conn.close()


def advance_worker_cursor(root_session_id, role_id, cursor_seq, data_dir=None):
    now = time.time()
    with _lock:
        conn = _open_db(data_dir, write=True)
        try:
            with _session_commit(conn, data_dir, root_session_id, entry=True):
                conn.execute(
                    'UPDATE team_workers SET cursor_seq=MAX(cursor_seq, ?), updated_at=? WHERE root_session_id=? AND role_id=?',
                    (int(cursor_seq), now, root_session_id, role_id),
                )
        finally:
            conn.close()


def _insert_ledger_entry(conn, root_session_id, entry_kind, text, role_id, meta, created_at):
    if isinstance(text, str) and '<tower-no-proposal' in text.lower():
        _, text = extract_and_strip_no_proposal(text)
    cursor = conn.execute(
        'INSERT INTO team_ledger(root_session_id, entry_kind, role_id, text, meta_json, created_at) VALUES(?,?,?,?,?,?)',
        (root_session_id, entry_kind, role_id, text or '', json.dumps(meta or {}, ensure_ascii=False), created_at),
    )
    return cursor.lastrowid


def append_ledger_entry(root_session_id, entry_kind, text='', *, role_id=None, meta=None, data_dir=None,
                        capture_cwd=None, capture_roots=()):
    now = time.time()
    with _lock:
        conn = _open_db(data_dir, write=True)
        try:
            with _session_commit(conn, data_dir, root_session_id, ledger='append'):
                seq = _insert_ledger_entry(conn, root_session_id, entry_kind, text, role_id, meta, now)
                conn.execute('UPDATE team_sessions SET updated_at=? WHERE root_session_id=?', (now, root_session_id))
        finally:
            conn.close()
    # Image IO must never hold the ledger lock or its SQLite connection.
    try:
        from inline_images import capture_images, has_inline_image_syntax
        from tatai.core.team_orchestrator import _iso_utc_timestamp
        visible = entry_kind in {
            'user', 'role_reply', 'checkpoint', 'system', 'handoff', 'user_confirmation',
        } or isinstance((meta or {}).get('single_model_message'), dict)
        parts = [text]
        if entry_kind == 'checkpoint':
            parts.extend((meta or {}).get(field) for field in ('design_proposal', 'summary'))
        imported = (meta or {}).get('single_model_message')
        if isinstance(imported, dict):
            parts.append(imported.get('text'))
        parts = [part for part in parts if has_inline_image_syntax(part)]
        if visible and parts:
            capture_images(
                '\n\n'.join(parts), root_session_id, _iso_utc_timestamp(now), 0, 0,
                data_dir or paths.DATA_DIR, cwd=capture_cwd, extra_roots=capture_roots,
            )
    except Exception:
        pass  # A preview failure cannot invalidate a committed ledger entry.
    return seq


def _normalize_qa_pairs(answers, questions=None):
    if not isinstance(answers, dict) or not answers:
        return []
    q_by_id = {}
    if isinstance(questions, (list, tuple)):
        for idx, item in enumerate(questions):
            if not isinstance(item, dict):
                continue
            q_text = str(item.get('orig_question') or item.get('question') or item.get('prompt') or '').strip()
            if not q_text:
                continue
            for key in (item.get('id'), item.get('qid'), f'q{idx}'):
                if key is not None and str(key).strip():
                    q_by_id.setdefault(str(key).strip(), q_text)
    pairs = []
    for raw_key, raw_val in answers.items():
        if isinstance(raw_val, (list, tuple)):
            a_text = '、'.join(str(v).strip() for v in raw_val if str(v).strip())
        elif isinstance(raw_val, dict):
            vals = raw_val.get('answers') or raw_val.get('values') or []
            if isinstance(vals, (list, tuple)):
                a_text = '、'.join(str(v).strip() for v in vals if str(v).strip())
            else:
                a_text = str(raw_val.get('answer') or raw_val.get('value') or '').strip()
        else:
            a_text = str(raw_val or '').strip()
        if not a_text:
            continue
        k_str = str(raw_key or '').strip()
        q_text = q_by_id.get(k_str) or k_str or '确认项'
        pairs.append({
            'question': q_text[:1000],
            'answer': a_text[:2000],
        })
    return pairs


def record_user_question_confirmation(
    session_id,
    answers,
    *,
    questions=None,
    source='board',
    provider=None,
    ticket_id=None,
    data_dir=None,
):
    """Persist an authoritative user question-card answer into the owning team's ledger."""
    if not isinstance(session_id, str) or not session_id:
        return None
    root_sid = session_id if is_team_session(session_id, data_dir) else root_for_worker_session(session_id, data_dir)
    if not root_sid:
        return None
    qa_pairs = _normalize_qa_pairs(answers, questions=questions)
    if not qa_pairs:
        return None
    info = get_team_session(root_sid, data_dir)
    if not info:
        return None
    role_id = None
    for rid, worker in (info.get('workers') or {}).items():
        if isinstance(worker, dict) and worker.get('worker_session_id') == session_id:
            role_id = rid
            break
    if not role_id:
        role_id = (info.get('state') or {}).get('active_role_id')
    tid = str(ticket_id).strip() if ticket_id is not None and str(ticket_id).strip() else None
    if tid:
        recent = list_ledger_entries(root_sid, data_dir=data_dir)[-5:]
        for entry in recent:
            if entry.get('entry_kind') == 'user_confirmation' and (entry.get('meta') or {}).get('ticket_id') == tid:
                return entry['seq']
    text = '\n'.join(f"- {pair['question']}：{pair['answer']}" for pair in qa_pairs)
    meta = {
        'qa_pairs': qa_pairs,
        'source': str(source or 'board'),
        'provider': str(provider or ''),
        'ticket_id': tid,
        'worker_session_id': session_id,
    }
    seq = append_ledger_entry(root_sid, 'user_confirmation', text, role_id=role_id, meta=meta, data_dir=data_dir)
    touch_inflight_checkpoint(root_sid, data_dir=data_dir)
    return seq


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


_COLD_TEAM_STATES = ('idle', 'completed', 'failed', 'stopped', 'canceled', 'cancelled')
_LEDGER_COLUMNS = 'seq, root_session_id, entry_kind, role_id, text, meta_json, created_at'
_COLD_LEDGER_FILTER = 'root_session_id=? AND seq<=? AND created_at<=?'


def _cold_ledger_plan(conn, cutoff, keep_recent):
    plan = []
    kept = 0
    for row in conn.execute('SELECT root_session_id, state_json FROM team_sessions WHERE updated_at<=?', (cutoff,)):
        try:
            state = json.loads(row['state_json'])
        except (TypeError, ValueError):
            continue
        if (
            not isinstance(state, dict) or state.get('status') not in _COLD_TEAM_STATES
            or state.get('last_turn_outcome') in ('awaiting_async', 'fuse_warning')
            or any(state.get(key) for key in ('checkpoint', 'inflight_checkpoint', 'active_roles',
                                             'active_worker_sid', 'active_role_id', 'turn_id',
                                             'waiting_on_approval', 'awaiting_question'))
        ):
            continue
        sid = row['root_session_id']
        boundary = conn.execute(
            'SELECT seq FROM team_ledger WHERE root_session_id=? ORDER BY seq DESC LIMIT 1 OFFSET ?',
            (sid, keep_recent),
        ).fetchone()
        total, selected = conn.execute(
            'SELECT COUNT(*), COUNT(CASE WHEN seq<=? AND created_at<=? THEN 1 END) '
            'FROM team_ledger WHERE root_session_id=?',
            (boundary[0] if boundary else None, cutoff, sid),
        ).fetchone()
        kept += total - selected
        if selected:
            plan.append((sid, boundary[0], selected))
    return plan, kept


def _open_ledger_archive(path, source):
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    except FileExistsError:
        pass
    else:
        os.close(fd)
    target = path.lstat()
    if os.path.samestat(source.lstat(), target):
        raise PermissionError('归档库必须与编队主库分开')
    for suffix in ('', '-wal', '-shm', '-journal'):
        try:
            info = target if not suffix else os.lstat(str(path) + suffix)
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise PermissionError('不安全的编队归档库路径')
    harden_db_permissions(path)
    return sqlite3.connect(path.absolute().as_uri() + '?mode=rw', uri=True, isolation_level=None, timeout=5.0)


def _copy_cold_ledger(conn, archive_path, source, plan, cutoff):
    with closing(_open_ledger_archive(archive_path, source)) as archive:
        archive.execute('PRAGMA synchronous=FULL')
        archive.execute('BEGIN IMMEDIATE')
        with archive:
            archive.execute(
                'CREATE TABLE IF NOT EXISTS team_ledger (seq INTEGER PRIMARY KEY, '
                'root_session_id TEXT NOT NULL, entry_kind TEXT NOT NULL, role_id TEXT, '
                'text TEXT NOT NULL, meta_json TEXT NOT NULL, created_at REAL NOT NULL)'
            )
            archive.execute(
                'CREATE INDEX IF NOT EXISTS idx_team_ledger_root_seq ON team_ledger(root_session_id, seq)'
            )
            for sid, boundary, _ in plan:
                with closing(conn.execute(
                    f'SELECT {_LEDGER_COLUMNS} FROM team_ledger WHERE {_COLD_LEDGER_FILTER} ORDER BY seq',
                    (sid, boundary, cutoff),
                )) as source_rows:
                    while batch := source_rows.fetchmany(256):
                        expected = {row[0]: tuple(row) for row in batch}
                        archive.executemany(
                            f'INSERT INTO team_ledger ({_LEDGER_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?) '
                            'ON CONFLICT(seq) DO NOTHING',
                            expected.values(),
                        )
                        marks = ','.join('?' for _ in expected)
                        migrated = {row[0]: row for row in archive.execute(
                            f'SELECT {_LEDGER_COLUMNS} FROM team_ledger WHERE seq IN ({marks})', tuple(expected)
                        )}
                        if migrated != expected:
                            raise sqlite3.IntegrityError('编队归档台账与源记录不一致，已保留源记录')


def archive_cold_ledger_entries(*, max_age_days=30, keep_recent_per_session=200, data_dir=None, dry_run=False):
    """Move old ledger rows out of settled teams. Kept rows count only eligible sessions."""
    if not isinstance(max_age_days, (int, float)) or isinstance(max_age_days, bool):
        raise ValueError('max_age_days 必须是非负有限数')
    try:
        age_seconds = max_age_days * 86400.0
    except OverflowError:
        raise ValueError('max_age_days 必须是非负有限数') from None
    if not math.isfinite(age_seconds) or age_seconds < 0:
        raise ValueError('max_age_days 必须是非负有限数')
    if (not isinstance(keep_recent_per_session, int) or isinstance(keep_recent_per_session, bool)
            or not 0 <= keep_recent_per_session <= 2**63 - 1):
        raise ValueError('keep_recent_per_session 必须是 SQLite 支持的非负整数')
    dry_run = bool(dry_run)
    cutoff = time.time() - age_seconds
    source = _db_file(data_dir)
    archive_path = source.with_name('teams-archive.sqlite3')
    result = {'archived_sessions': 0, 'archived_rows': 0, 'kept_rows': 0,
              'archive_path': str(archive_path), 'dry_run': dry_run}
    with _lock:
        try:
            source.lstat()
        except FileNotFoundError:
            return result
        conn = _open_db(data_dir, write=not dry_run)
        if conn is None:
            return result
        with closing(conn):
            conn.execute('BEGIN' if dry_run else 'BEGIN IMMEDIATE')
            with conn:
                plan, kept = _cold_ledger_plan(conn, cutoff, keep_recent_per_session)
                result.update(archived_sessions=len(plan), archived_rows=sum(row[2] for row in plan), kept_rows=kept)
                if dry_run or not plan:
                    return result
                # The hot database uses WAL. Commit and verify the copy before
                # deleting from it so a crash between commits can only duplicate rows.
                _copy_cold_ledger(conn, archive_path, source, plan, cutoff)
                for sid, boundary, count in plan:
                    deleted = conn.execute(
                        f'DELETE FROM team_ledger WHERE {_COLD_LEDGER_FILTER}', (sid, boundary, cutoff),
                    ).rowcount
                    if deleted != count:
                        raise sqlite3.IntegrityError('编队归档删除数量与已核验的副本不一致')
            _invalidate_cache()
            try:
                conn.execute('PRAGMA wal_checkpoint(PASSIVE)').fetchone()
            except sqlite3.Error:
                # Both transactions have committed. A later checkpoint can finish.
                pass
    return result


def latest_visible_role_reply_text(root_session_id, *, before_seq=None, data_dir=None) -> str:
    """Return the latest user-visible `role_reply` text before `before_seq`, or `''`."""
    if not isinstance(root_session_id, str) or not root_session_id:
        return ''
    with _lock:
        conn = _open_db(data_dir, write=False)
        if conn is None:
            return ''
        with closing(conn):
            if not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='team_ledger'"
            ).fetchone():
                return ''
            sql = "SELECT text, meta_json FROM team_ledger WHERE root_session_id=? AND entry_kind='role_reply'"
            params = [root_session_id]
            if isinstance(before_seq, int) and not isinstance(before_seq, bool) and before_seq > 0:
                sql += ' AND seq<?'
                params.append(before_seq)
            sql += ' ORDER BY seq DESC LIMIT 8'
            for row in conn.execute(sql, params):
                try:
                    meta = json.loads(row['meta_json'] or '{}')
                except json.JSONDecodeError:
                    meta = {}
                if not isinstance(meta, dict):
                    meta = {}
                if not meta.get('is_intermediate') and not meta.get('delegated_to'):
                    return (row['text'] or '').strip()
            return ''


def latest_turn_spec(root_session_id, *, after_seq=0, strict_after=False, exclude_role_id=None, data_dir=None) -> str:
    """Read the latest spec, optionally strictly unread and authored by another role."""
    if not isinstance(root_session_id, str) or not root_session_id:
        return ''
    with _lock:
        conn = _open_db(data_dir, write=False)
        if conn is None:
            return ''
        with closing(conn):
            if not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='team_ledger'"
            ).fetchone():
                return ''
            sql = "SELECT text FROM team_ledger WHERE root_session_id=? AND entry_kind='spec'"
            params = [root_session_id]
            if isinstance(after_seq, int) and not isinstance(after_seq, bool) and after_seq > 0:
                sql += ' AND seq>?' if strict_after else ' AND seq>=?'
                params.append(after_seq)
            if exclude_role_id:
                sql += ' AND (role_id IS NULL OR role_id!=?)'
                params.append(exclude_role_id)
            sql += ' ORDER BY seq DESC LIMIT 1'
            row = conn.execute(sql, params).fetchone()
            return (row['text'] or '').strip() if row else ''


def _ledger_rewrite_revision(conn):
    row = conn.execute("SELECT value FROM team_meta WHERE key='__ledger_rewrite_rev__'").fetchone()
    return int(row[0]) if row is not None else None


def _make_ledger_stamp(seq, count, state_hash, rewrite_rev):
    stamp = f"team:{seq}:{count}:{state_hash.split('.', 1)[0]}"
    return f'{stamp}.{rewrite_rev}' if rewrite_rev else stamp


def all_ledger_stamps(data_dir=None):
    """Return one immutable ledger snapshot; external pure appends update only touched roots."""
    db_path = _db_file(data_dir)
    with _lock:
        fp = _db_fingerprint(db_path)
        cache = _ledger_stamp_cache
        if fp is None:
            return MappingProxyType({})
        if cache['fingerprint'] == fp:
            return MappingProxyType(cache['stamps'])
        conn = _open_db(data_dir, write=False)
        if conn is None:
            return MappingProxyType({})
        with closing(conn):
            conn.execute('BEGIN')
            sessions_rev = _sessions_revision(conn)
            rewrite_rev = _ledger_rewrite_revision(conn)
            total, max_id = conn.execute('SELECT COUNT(*), COALESCE(MAX(seq), 0) FROM team_ledger').fetchone()
            added = None
            if (sessions_rev is not None and cache['fingerprint'] is not None
                    and cache['fingerprint'][:3] == fp[:3]
                    and cache.get('max_id') is not None
                    and rewrite_rev is not None and cache.get('rewrite_rev') == rewrite_rev
                    and cache.get('sessions_rev') == sessions_rev and max_id >= cache['max_id']):
                added = list(conn.execute('SELECT root_session_id, seq FROM team_ledger WHERE seq > ? ORDER BY seq',
                                          (cache['max_id'],)))
                if len(added) != total - cache['total_count']:
                    added = None
            if added is not None:
                stamps = cache['stamps']
                for sid, seq in added:
                    _, old_seq, count, state_hash = stamps.get(sid, _EMPTY_LEDGER_STAMP).split(':')
                    stamps = stamps.with_stamp(sid, _make_ledger_stamp(
                        max(int(old_seq), seq), int(count) + 1, state_hash, rewrite_rev,
                    ))
            else:
                ledger = {r[0]: (r[1], r[2]) for r in conn.execute(
                    'SELECT root_session_id, COALESCE(MAX(seq), 0), COUNT(*) FROM team_ledger GROUP BY root_session_id')}
                states = dict(conn.execute('SELECT root_session_id, state_json FROM team_sessions'))
                stamps = _LedgerStamps({
                    sid: _make_ledger_stamp(*ledger.get(sid, (0, 0)), f"{hash(states.get(sid, '')) & 0xffff:04x}",
                                            rewrite_rev)
                    for sid in ledger.keys() | states.keys()
                })
            if _db_fingerprint(db_path) == fp:
                cache.update(fingerprint=fp, db_path=str(db_path), stamps=stamps, sessions_rev=sessions_rev,
                             max_id=max_id, total_count=total, rewrite_rev=rewrite_rev)
            return MappingProxyType(stamps)


def ledger_stamp(root_session_id, data_dir=None):
    stamps = all_ledger_stamps(data_dir)
    if not stamps and not _db_file(data_dir).exists():
        return 'team:0'
    return stamps.get(root_session_id, _EMPTY_LEDGER_STAMP)



def ledger_replay_basis(root_session_id):
    """Identify the database and append-only epoch for an incremental replay."""
    with _lock:
        stamp = ledger_stamp(root_session_id)
        fp = _db_fingerprint(_db_file())
        if fp is None or fp != _ledger_stamp_cache['fingerprint']:
            return stamp, None
        rewrite = _ledger_stamp_cache.get('rewrite_rev')
        # Older read-only copies do not have rewrite triggers. Reuse an exact
        # snapshot while their file version is stable, and discard it on writes.
        return stamp, (fp[:3], rewrite) if rewrite is not None else (fp, None)


# ----- Context Sync Builder & Protocol Parsers ---------------------------------------------------------------

_ARCHIVE_POLICY_INNER_RE = re.compile(
    r'<tower-archive-policy>\s*(\{.*?\})\s*</tower-archive-policy>',
    re.DOTALL | re.IGNORECASE,
)
_INTERNAL_ORCHESTRATOR_PREFIXES = (
    '你委派的专职角色已完成执行，结果如下：',
    '终验门禁驳回单。',
)


def extract_team_archive_policy(text):
    """Parse structured `<tower-archive-policy>{...}</tower-archive-policy>` payload, or None."""
    if not isinstance(text, str) or '<tower-archive-policy>' not in text:
        return None
    match = _ARCHIVE_POLICY_INNER_RE.search(text)
    if not match:
        return None
    try:
        parsed = json.loads(match.group(1))
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def sanitize_team_user_message(text):
    """Filter internal orchestrator prompts and strip `<tower-team-context>` wrappers from user messages.

    Returns `None` when the text is an orchestrator-injected internal handoff/feedback/gate prompt
    (not a human message), or the cleaned user text otherwise.
    """
    if not isinstance(text, str):
        return ''
    if '<tower-team-context>' not in text and '<tower-archive-policy>' not in text:
        return strip_async_watch_context(text) if '<tower-async-watch-' in text else text
    policy = extract_team_archive_policy(text)
    if isinstance(policy, dict) and policy.get('user_input') is False:
        return None
    cleaned = strip_team_envelopes(text)
    cleaned = ARCHIVE_POLICY_TAG_RE.sub('', cleaned).strip()
    if not cleaned:
        return None
    if (policy is None or 'user_input' not in policy) and cleaned.startswith(_INTERNAL_ORCHESTRATOR_PREFIXES):
        return None
    return cleaned


def _find_policy_in_json_value(obj):
    if isinstance(obj, str):
        return extract_team_archive_policy(obj)
    if isinstance(obj, dict):
        for val in obj.values():
            found = _find_policy_in_json_value(val)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _find_policy_in_json_value(item)
            if found is not None:
                return found
    return None


def recover_worker_from_transcript_file(
    session_id,
    provider,
    transcript_path,
    *,
    native_session_id=None,
    data_dir=None,
    max_lines=40,
    max_bytes=512 * 1024,
):
    """One-time recovery: if a legacy transcript starts with a team worker's `<tower-archive-policy>`,
    persist its `worker -> root` link in `team_worker_history` and return `root_session_id`.
    """
    if not session_id or not transcript_path:
        return None
    path = Path(transcript_path)
    try:
        if not path.is_file() or path.is_symlink():
            return None
        bytes_read = 0
        policy = None
        with path.open('rb') as fh:
            for idx, raw_line in enumerate(fh):
                if idx >= max_lines or bytes_read >= max_bytes:
                    break
                bytes_read += len(raw_line)
                if b'<tower-archive-policy>' not in raw_line:
                    continue
                text_line = raw_line.decode('utf-8', errors='replace')
                try:
                    policy = _find_policy_in_json_value(json.loads(text_line))
                except ValueError:
                    policy = extract_team_archive_policy(text_line)
                if policy is not None:
                    break
    except OSError:
        return None
    if not isinstance(policy, dict) or policy.get('worktree_deploy'):
        return None
    root_sid = str(policy.get('root_session_id') or '').strip()
    if not root_sid or root_sid == session_id:
        return None
    if not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', root_sid):
        return None
    role_id = str(policy.get('role_id') or '').strip() or None
    if not role_id:
        return None
    record_worker_history(
        root_sid,
        session_id,
        role_id=role_id,
        provider=provider,
        native_session_id=native_session_id or session_id,
        data_dir=data_dir,
    )
    return root_sid


_ASYNC_WATCH_CONTEXT_RE = re.compile(
    r'<tower-async-watch-(status|paused)\b[^>]*>.*?</tower-async-watch-\1\s*>',
    re.DOTALL,
)


def strip_async_watch_context(text, *, keep_paused=False):
    if not isinstance(text, str):
        return text
    cleaned = _ASYNC_WATCH_CONTEXT_RE.sub(
        lambda match: match[0] if keep_paused and match[1] == 'paused' else '', text,
    )
    tail_kind = 'status' if keep_paused else '(?:status|paused)'
    return re.sub(r'<tower-async-watch-' + tail_kind + r'\b.*$', '', cleaned,
                  flags=re.DOTALL).rstrip()


def strip_team_envelopes(text):
    if not isinstance(text, str) or not text:
        return ''
    cleaned = TEAM_CONTEXT_STRIP_RE.sub('', text)
    return strip_async_watch_context(cleaned).strip()


def extract_and_strip_spec(text):
    """Extract the latest top-level spec, falling back to a spec inside a dispatch."""
    raw = strip_hallucinated_turn_tail(text)
    if '<tower-spec' not in raw.lower():
        return ('', raw)
    _, specs = _scan_delegation_controls(raw)
    if not specs:
        return ('', raw)
    top_level = nested = ''
    spans = []
    for opening, closing, delegate, contains_delegate in specs:
        body = raw[opening.end():closing.start()].strip()
        if delegate is not None:
            nested = body or nested
        else:
            top_level = body or top_level
        if delegate is not None or contains_delegate:
            spans.extend((opening.span(), closing.span()))
        else:
            spans.append((opening.start(), closing.end()))
    parts, pos = [], 0
    for start, end in sorted(spans):
        parts.append(raw[pos:start])
        pos = end
    parts.append(raw[pos:])
    spec_text = top_level or nested
    if len(spec_text) > _SPEC_LIMIT:
        from tatai.core.orchestration import steward_contract
        spec_text = (steward_contract.compact_json_spec_text(spec_text, limit=_SPEC_LIMIT)
                     or spec_text[:_SPEC_LIMIT - 1].rstrip() + '…')
    cleaned = ''.join(parts)
    if top_level:
        cleaned = _replace_control_matches(
            cleaned, _iter_control_matches(cleaned, _SPEC_GAP_SCAN_RE, 'control'), lambda _: '\n\n',
        )
    return (spec_text, cleaned.strip())


def _iter_control_matches(text, pattern, group):
    """Yield control blocks outside Markdown fences and inline code spans."""
    if pattern in _TOWER_TAG_CONTROL_SCANS:
        if '<' not in text:
            return
        lower = text.lower()
        if '<tower-' not in lower and '</tower-' not in lower:
            return
    elif pattern is _TURN_ENVELOPE_RE and '<' not in text:
        return
    elif pattern is _SPEC_GAP_SCAN_RE and text.count('\n') < 3:
        return
    if '`' not in text and '~' not in text:
        for token in pattern.finditer(text):
            if token.group(group) is not None:
                yield token
        return
    fence = None
    start = 0
    for match in _CONTROL_FENCE_RE.finditer(text):
        quote, list_marker, marker, info = match.groups()
        quote_depth = quote.count('>')
        if fence:
            delim, depth = fence
            if (quote_depth == depth and not list_marker and marker[0] == delim[0]
                    and len(marker) >= len(delim) and not info.strip()):
                fence = None
                start = match.end()
        elif marker[0] == '~' or '`' not in info:
            for token in pattern.finditer(text, start, match.start()):
                if token.group(group) is not None:
                    yield token
            fence = marker, quote_depth
    if not fence:
        for token in pattern.finditer(text, start):
            if token.group(group) is not None:
                yield token


def _control_scan_re(pattern, flags=0):
    return re.compile(r'(?P<control>' + pattern + r')|' + _INLINE_CODE_PATTERN, flags | re.DOTALL)


_DELEGATION_CONTROL_SCAN_RE = _control_scan_re(
    r'<tower-delegate(?![\w-])(?:(?P<attrs>[^<>]*)>)?'
    r'|(?P<delegate_close></tower-delegate\s*>)'
    r'|(?P<spec_open><tower-spec(?=[\s>])[^<>]*>)'
    r'|(?P<spec_close></tower-spec\s*>)', re.IGNORECASE,
)
_SPEC_GAP_SCAN_RE = _control_scan_re(r'(?:\r?\n[ \t]*){3,}')
_VERDICT_SCAN_RE = _control_scan_re(
    r'<tower-verdict\s+status=["\']?(?:PASS|REVISE)["\']?\s*>|(?P<close></tower-verdict>)',
    re.IGNORECASE,
)
_WAIT_SCAN_RE = _control_scan_re(r'<tower-wait>|(?P<close></tower-wait>)', re.IGNORECASE)
_ARCHIVE_POLICY_SCAN_RE = _control_scan_re(ARCHIVE_POLICY_TAG_RE.pattern, re.IGNORECASE)
_TURN_ENVELOPE_START = (
    r'^[ \t]*(?:The following is a (?=<SYSTEM_MESSAGE> not actually sent by the user\.))?'
    r'<(?P<envelope>SYSTEM_MESSAGE|session-board-request|tower-team-context|tower-worktree-context)>'
)
_TURN_ENVELOPE_RE = _control_scan_re(_TURN_ENVELOPE_START, re.MULTILINE | re.IGNORECASE)
_TOWER_TAG_CONTROL_SCANS = frozenset({
    _STEP_STATUS_SCAN_RE, _DESIGN_CONFIRM_SCAN_RE, _NO_PROPOSAL_SCAN_RE, _ASYNC_HANDOFF_SCAN_RE, _PROBE_SCAN_RE,
    _DELEGATION_CONTROL_SCAN_RE, _VERDICT_SCAN_RE, _WAIT_SCAN_RE, _ARCHIVE_POLICY_SCAN_RE,
})
_TURN_ENVELOPE_FEATURES = {
    'system_message': r'\[Message\] timestamp=|<session-board-request>|<tower-team-context>|<tower-worktree-context>|【看板追问】',
    'session-board-request': r'(?!)',  # Requires a complete request block.
    'tower-team-context': r'<tower-archive-policy>|协同编队：|你的当前身份：|默认职责：',
    'tower-worktree-context': r'本会话在 Tower Git Worktree 隔离目录',
}
_TURN_ENVELOPE_BOUNDARIES = {
    name: _control_scan_re(rf'(?P<close></{name}>)|(?:{features})', re.IGNORECASE)
    for name, features in _TURN_ENVELOPE_FEATURES.items()
}
_TURN_TRANSITION_RE = re.compile(
    r'[ \t]*(?:ユーザー|User[:：]?|System[:：]?|收到的结果如下[:：]|结果如下[:：]|'
    r'你委派的专职角色已完成执行，结果如下[:：])[ \t]*',
    re.IGNORECASE,
)


def truncate_hallucinated_turn_tail(text) -> tuple[str, bool]:
    """Remove a replayed host envelope while preserving the preceding assistant reply."""
    if not isinstance(text, str):
        return '', False
    if '<' not in text:
        return text, False
    lowered = text.lower()
    if not any(marker in lowered for marker in (
            '<system_message>', '<session-board-request>', '<tower-team-context>', '<tower-worktree-context>')):
        return text, False
    stripped = False
    while re.search(_TURN_ENVELOPE_START, text, re.MULTILINE | re.IGNORECASE):
        for opening in _iter_control_matches(text, _TURN_ENVELOPE_RE, 'control'):
            name = opening['envelope'].lower()
            lead = opening['control'].lstrip().lower().startswith('the following')
            payload = text[opening.end():]
            feature = False
            closing = None
            for marker in _iter_control_matches(payload, _TURN_ENVELOPE_BOUNDARIES[name], 'control'):
                if marker['close']:
                    closing = marker
                    break
                feature = True
            if not (lead or feature or (name == 'session-board-request' and closing)):
                continue

            cut = opening.start()
            previous_line = text[:cut].removesuffix('\n').removesuffix('\r')
            transition_start = previous_line.rfind('\n') + 1
            if _TURN_TRANSITION_RE.fullmatch(previous_line[transition_start:]):
                cut = transition_start
            if text[:cut].strip() or not closing:
                return text[:cut].rstrip(), True
            text = payload[closing.end():].lstrip()
            stripped = True
            break
        else:
            break
    return text, stripped


def strip_hallucinated_turn_tail(text) -> str:
    return truncate_hallucinated_turn_tail(text)[0]


def _replace_control_matches(text, matches, replacement=None):
    parts, pos = [], 0
    for match in matches:
        parts.append(text[pos:match.start()])
        if replacement is not None:
            parts.append(replacement(match))
        pos = match.end()
    parts.append(text[pos:])
    return ''.join(parts)


def _iter_paired_control_matches(text, boundary_pattern, block_pattern):
    # Real control blocks can contain fenced code, including literal closing tags.
    opening = None
    for token in _iter_control_matches(text, boundary_pattern, 'control'):
        if token['close']:
            if opening is not None:
                yield block_pattern.fullmatch(text, opening, token.end())
                opening = None
        elif opening is None:
            opening = token.start()


def _scan_delegation_controls(text):
    delegations, specs = [], []
    delegate = None
    open_specs = {}
    delegate_count = 0
    for token in _iter_control_matches(text, _DELEGATION_CONTROL_SCAN_RE, 'control'):
        if token['spec_open']:
            open_specs.setdefault(delegate, (token, delegate_count))
        elif token['spec_close']:
            spec = open_specs.pop(delegate, None)
            if spec:
                opening, prior_count = spec
                specs.append((opening, token, delegate, delegate_count != prior_count))
        elif token['delegate_close']:
            if delegate is not None:
                delegations.append((delegate, token))
                open_specs.pop(delegate, None)
                delegate = None
        else:
            if delegate is not None:
                delegations.append((delegate, None))
                open_specs.pop(delegate, None)
            delegate = token
            delegate_count += 1
    if delegate is not None:
        delegations.append((delegate, None))
    return delegations, specs


def _iter_delegation_matches(text):
    for opening, closing in _scan_delegation_controls(text)[0]:
        if closing is not None:
            match = DELEGATE_TAG_RE.fullmatch(text, opening.start(), closing.end())
            if match is not None:
                yield match


def _iter_verdict_matches(text):
    return _iter_paired_control_matches(text, _VERDICT_SCAN_RE, VERDICT_TAG_RE)


def _iter_wait_matches(text):
    return _iter_paired_control_matches(text, _WAIT_SCAN_RE, WAIT_TAG_RE)


def strip_wait_tags(text):
    return _replace_control_matches(text, _iter_wait_matches(text))


def extract_and_strip_step_status_details(text) -> tuple[str | None, str, str]:
    """Extract the last valid status and its progress, stripping tags outside Markdown code."""
    raw = strip_hallucinated_turn_tail(text)
    if '<tower-step-status' not in raw.lower():
        return (None, '', raw)
    matches = list(_iter_control_matches(raw, _STEP_STATUS_SCAN_RE, 'tag'))
    if not matches:
        return (None, '', raw)
    status = None
    progress = ''
    parts = []
    pos = 0
    for match in matches:
        candidate = (match.group('value') or '').strip().lower()
        if candidate in VALID_STEP_STATUSES:
            status = candidate
            attrs = _parse_tag_attrs(match.group('attrs'))
            progress = ' '.join(attrs.get('progress', '').split())[:240].rstrip()
        parts.append(raw[pos:match.start()])
        pos = match.end()
    parts.append(raw[pos:])
    cleaned = re.sub(r'(?:\r?\n[ \t]*){3,}', '\n\n', ''.join(parts)).strip()
    return (status, progress, cleaned)


def extract_and_strip_step_status(text) -> tuple[str | None, str]:
    """Extract the last valid status and strip tags outside Markdown code."""
    status, _, cleaned = extract_and_strip_step_status_details(text)
    return (status, cleaned)


def extract_and_strip_design_confirm(text) -> tuple[bool, str, str]:
    """Extract `<tower-design-confirm/>` or `<tower-design-confirm>...</tower-design-confirm>` outside code."""
    raw = strip_hallucinated_turn_tail(text)
    if '<tower-design-confirm' not in raw.lower():
        return (False, '', raw)
    matches = list(_iter_control_matches(raw, _DESIGN_CONFIRM_SCAN_RE, 'tag'))
    if not matches:
        return (False, '', raw)
    summary = ''
    parts = []
    pos = 0
    for match in matches:
        body = (match.group('body') or '').strip()
        if body:
            summary = body[:1200].strip()
        elif not summary:
            attrs = _parse_tag_attrs(match.group('attrs'))
            attr_sum = ' '.join((attrs.get('summary') or '').split())[:1200].strip()
            if attr_sum:
                summary = attr_sum
        parts.append(raw[pos:match.start()])
        pos = match.end()
    parts.append(raw[pos:])
    cleaned = re.sub(r'(?:\r?\n[ \t]*){3,}', '\n\n', ''.join(parts)).strip()
    return (True, summary, cleaned)


def extract_and_strip_no_proposal(text) -> tuple[bool, str]:
    """Extract the no-proposal declaration outside Markdown code examples."""
    raw = strip_hallucinated_turn_tail(text)
    matches = list(_iter_control_matches(raw, _NO_PROPOSAL_SCAN_RE, 'tag'))
    if not matches:
        return False, raw
    cleaned = _replace_control_matches(raw, matches)
    cleaned = re.sub(r'(?:\r?\n[ \t]*){3,}', '\n\n', cleaned).strip()
    return True, cleaned


def strip_acceptance_tags(text):
    _, text = extract_and_strip_spec(text)
    return _strip_acceptance_blocks(text)


def _strip_acceptance_blocks(text):
    text = ACCEPTANCE_TAG_RE.sub('', text)
    text = _ACCEPTANCE_OPEN_TAIL_RE.sub('', text)
    text = _ACCEPTANCE_CLOSE_RE.sub('', text)
    return _ACCEPTANCE_PARTIAL_TAIL_RE.sub('', text)


def _runbook_markers(text):
    """Find marker lines outside Markdown fences and inline code spans."""
    fence = None
    start = 0
    for match in _RUNBOOK_FENCE_RE.finditer(text):
        marker, info = match.groups()
        if fence:
            if marker[0] == fence[0] and len(marker) >= len(fence) and not info.strip():
                fence = None
                start = match.end()
        elif marker[0] == '~' or '`' not in info:
            yield from _RUNBOOK_MARKER_RE.finditer(text, start, match.start())
            fence = marker
    if not fence:
        yield from _RUNBOOK_MARKER_RE.finditer(text, start)


def _runbook_note_blocks(text):
    """Yield the opening and closing markers, with None for a final unmatched opener."""
    if '<tower-runbook-note' not in text.lower():
        return
    opening = None
    for marker in _runbook_markers(text):
        if marker['open']:
            opening = marker
        elif marker['close'] and opening:
            yield opening, marker
            opening = None
    if opening:
        yield opening, None


def extract_runbook_notes(text):
    """Extract distinct, bounded notes while preserving their command formatting."""
    if not isinstance(text, str):
        return []
    notes = {}
    for opening, closing in _runbook_note_blocks(text):
        if closing is None:
            break
        note = text[opening.end():closing.start()].replace('\r\n', '\n').strip()
        if len(note) > _RUNBOOK_NOTE_LIMIT:
            note = note[:_RUNBOOK_NOTE_LIMIT - 1].rstrip() + '…'
        if note:
            notes[note] = None
        if len(notes) >= _RUNBOOK_REPLY_LIMIT:
            break
    return list(notes)


def strip_runbook_notes(text, *, strip_open_tail=False):
    """Remove complete notes. Streaming previews may also hide an isolated unfinished tail."""
    if not isinstance(text, str):
        return ''
    parts, start = [], 0
    for opening, closing in _runbook_note_blocks(text):
        if closing is None:
            if not strip_open_tail or _RUNBOOK_TAIL_CONTROL_RE.search(text, opening.end()):
                break
            parts.append(text[start:opening.start()])
            start = len(text)
        else:
            parts.append(text[start:opening.start()])
            start = closing.end()
    parts.append(text[start:])
    return ''.join(parts)


def parse_probe_directive(text) -> dict | None:
    """Parse one executable probe outside Markdown, with delegation and review taking precedence."""
    text = strip_hallucinated_turn_tail(text)
    if '<tower-probe' not in text.lower():
        return None
    control = strip_acceptance_tags(strip_runbook_notes(text))
    matches = list(_iter_control_matches(control, _PROBE_SCAN_RE, 'kind'))
    if len(matches) != 1 or matches[0]['kind'].lower() != 'probe':
        return None
    match = matches[0]
    attrs = _parse_tag_attrs(match['attrs'])
    expect = attrs.get('expect', 'exit0').strip().lower()
    command = match['body'].strip(' \t\r\n')
    if expect not in {'exit0', 'change', 'nonempty'}:
        return None
    return {
        'command': command,
        'expect': expect,
        'label': ' '.join(attrs.get('label', '').split())[:120] or '等待外部依赖',
        'baseline': attrs.get('baseline'),
        **probe_limits(interval=attrs.get('interval'), timeout=attrs.get('timeout'), cmd_timeout=attrs.get('cmd_timeout')),
    }


def strip_probe_tags(text) -> str:
    if not isinstance(text, str):
        return ''
    if '<tower-probe' not in text.lower():
        return text
    parts, pos = [], 0
    for match in _iter_control_matches(text, _PROBE_SCAN_RE, 'kind'):
        if match['kind'].lower() == 'probe':
            parts.append(text[pos:match.start()])
            pos = match.end()
    return ''.join([*parts, text[pos:]])


def extract_async_handoff_directive(text):
    """Strip handoff controls and return their payload, preserving Markdown examples."""
    raw = strip_hallucinated_turn_tail(text)
    matches = list(_iter_control_matches(raw, _ASYNC_HANDOFF_SCAN_RE, 'tag'))
    if not matches:
        return raw, None
    parts, pos = [], 0
    for match in matches:
        parts.append(raw[pos:match.start()])
        pos = match.end()
    cleaned = ''.join([*parts, raw[pos:]]).strip()
    if len(matches) != 1:
        return cleaned, {'watch_id': '', 'summary': ''}
    attrs = _parse_tag_attrs(matches[0]['attrs'])
    summary = ' '.join((attrs.get('summary') or matches[0]['body'] or '').split())[:1200]
    return cleaned, {'watch_id': attrs.get('watch_id', ''), 'summary': summary}


def clean_display_reply(text):
    """Strip internal team envelopes and control blocks from a displayed reply."""
    if not isinstance(text, str):
        return ''
    s = strip_hallucinated_turn_tail(text)
    s = strip_probe_tags(strip_runbook_notes(strip_team_envelopes(s)))
    s = _replace_control_matches(s, _iter_control_matches(s, _ARCHIVE_POLICY_SCAN_RE, 'control'))
    s = strip_acceptance_tags(s)
    s, _ = extract_async_handoff_directive(s)
    _, s = extract_and_strip_step_status(s)
    _, _, s = extract_and_strip_design_confirm(s)
    _, s = extract_and_strip_no_proposal(s)
    s = _replace_control_matches(s, _iter_delegation_matches(s))
    s = strip_wait_tags(s)
    s = _replace_control_matches(
        s, _iter_verdict_matches(s), lambda m: f"\n\n> **评审结论（{m[1].upper()}）**：{m[2].strip()}",
    )
    return s.strip()


def supports_async_wait(host, harness='auto', *, antigravity_transport_mode=None):
    """Return True only when the host+harness supports post-turn reactive wakeup for `<tower-wait>`."""
    norm_host = str(host or '').strip().lower()
    if norm_host != 'antigravity':
        return False
    norm_harness = str(harness or 'auto').strip().lower() or 'auto'
    if norm_harness == 'app':
        return True
    if norm_harness == 'cli':
        return False
    if antigravity_transport_mode is not None:
        return str(antigravity_transport_mode).strip().lower() == 'app'
    return True


def parse_wait_directive(text):
    """Return a brief for a standalone wait directive at the end of a role reply."""
    if not isinstance(text, str) or '<tower-wait>' not in text.lower():
        return None
    text = strip_acceptance_tags(strip_runbook_notes(strip_hallucinated_turn_tail(text)))
    if (_scan_delegation_controls(text)[0]
            or next(_iter_verdict_matches(text), None)):
        return None
    matches = list(_iter_wait_matches(text))
    if len(matches) != 1 or text[matches[0].end():].strip():
        return None
    return ' '.join(matches[0][1].split())[:240] or None


VALID_DELEGATE_EFFORTS = ('minimal', 'low', 'medium', 'high', 'xhigh', 'max')
VALID_VERIFY_MODES = ('none', 'targeted', 'full')
VALID_ACTION_MODES = ('research', 'plan', 'code', 'ops', 'review')
_VERIFY_MODE_ALIASES = {
    'none': 'none',
    'skip': 'none',
    'targeted': 'targeted',
    'light': 'targeted',
    'fast': 'targeted',
    'full': 'full',
    'heavy': 'full',
}


def normalize_delegate_effort(value):
    effort = value.strip().lower() if isinstance(value, str) else None
    return effort if effort in VALID_DELEGATE_EFFORTS else None


def effort_rank(effort) -> int:
    """Return the shared effort order, with unknown values below valid efforts."""
    normalized = normalize_delegate_effort(effort)
    return VALID_DELEGATE_EFFORTS.index(normalized) + 1 if normalized else 0


def normalize_verify_mode(value):
    if not isinstance(value, str):
        return None
    return _VERIFY_MODE_ALIASES.get(value.strip().lower())


def normalize_delegate_task_id(value):
    """Task identity is exact, unlike the bounded display label."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or len(value) > 128 or re.search(r'[\s,，;；]', value):
        return None
    return value


def resolve_delegation_dependency_graph(delegations):
    """Resolve one atomic batch without changing it or executing any work."""
    items = list(delegations)
    metadata = [[part for part in item[4:] if isinstance(part, dict)] for item in items]
    metas = [parts[0] if parts else {} for parts in metadata]
    routing = [parts[1] if len(parts) > 1 else {} for parts in metadata]
    labels = [meta.get('task_id') or meta.get('slice') or str(i) for i, meta in enumerate(metas)]
    ids, slices, diagnostics = {}, {}, []
    for i, meta in enumerate(metas):
        if meta.get('task_id'):
            ids.setdefault(meta['task_id'], []).append(i)
        if meta.get('slice'):
            slices.setdefault(meta['slice'], []).append(i)
    available = '、'.join(dict.fromkeys([*ids, *slices])) or '无'
    def report(code, reason):
        diagnostics.append({'code': code, 'reason': reason + f'；当前批次可用 id/slice：{available}'})
    for key, indices in ids.items():
        if len(indices) > 1:
            report('duplicate_task_id', f'任务 id {key} 重复（节点 {indices}），请使用唯一 id')
    deps = [[] for _ in items]
    for i, meta in enumerate(metas):
        for dep in normalize_delegate_depends_on(meta.get('depends_on') or routing[i].get('depends_on')):
            matches = ids.get(dep) or slices.get(dep) or []
            if not matches:
                report('missing_dependency', f'任务 {labels[i]} 的前置依赖 {dep} 不存在')
            elif len(matches) > 1:
                report('ambiguous_dependency', f'任务 {labels[i]} 的前置依赖 {dep} 重名歧义，请改用唯一 id')
            elif matches[0] == i:
                report('self_dependency', f'任务 {labels[i]} 不能依赖自身 {dep}')
            elif matches[0] not in deps[i]:
                deps[i].append(matches[0])
    remaining = {i: set(ds) for i, ds in enumerate(deps)}
    order = []
    while remaining:
        ready = [i for i, ds in remaining.items() if not ds]
        if not ready:
            report('dependency_cycle', '循环依赖涉及任务：' + '、'.join(str(labels[i]) for i in remaining))
            break
        order.extend(ready)
        remaining = {i: ds - set(ready) for i, ds in remaining.items() if i not in ready}
    return {'ok': not diagnostics, 'deps_by_index': deps, 'order': order,
            'task_ids': labels, 'diagnostics': diagnostics}


def normalize_delegate_slice(value):
    """Clean whitespace and clamp `<tower-delegate slice="...">` label to 40 chars."""
    if not isinstance(value, str):
        return None
    cleaned = ' '.join(value.split())[:40].strip()
    return cleaned or None


def _normalize_scope_entry(item):
    if not isinstance(item, str):
        return ''
    path = item.strip().replace('\\', '/')
    if not path:
        return ''
    path = re.sub(r'/+', '/', path)
    if path != '/':
        path = path.rstrip('/')
    if path.startswith('/'):
        return path
    segs = [seg for seg in path.split('/') if seg != '.']
    return '/'.join(segs) if segs else '.'


_DELETION_SUFFIX = ' (已删除/还原)'


def canonicalize_workspace_path(path, cwd=None, *, preserve_deletion_suffix=False, keep_full_scope=False):
    """Use workspace-relative POSIX paths inside cwd, real absolute paths outside it."""
    if not isinstance(path, str):
        return ''
    clean = path.strip().replace('\\', '/')
    deleted = clean.endswith(_DELETION_SUFFIX)
    if deleted:
        clean = clean.removesuffix(_DELETION_SUFFIX).strip()
    if not clean:
        return ''
    if clean in {'.', '*', '**'}:
        norm = '.' if keep_full_scope else ''
    else:
        norm = _normalize_scope_entry(clean)
        if cwd and '\0' not in clean and (os.path.isabs(clean) or clean.startswith('~')):
            try:
                expanded = os.path.expanduser(clean)
                if not expanded.startswith('~'):
                    root = os.path.realpath(os.path.expanduser(os.fspath(cwd)))
                    resolved = os.path.realpath(expanded)
                    if resolved == root:
                        norm = '.' if keep_full_scope else ''
                    elif os.path.commonpath((root, resolved)) == root:
                        norm = _normalize_scope_entry(os.path.relpath(resolved, root))
                    else:
                        norm = _normalize_scope_entry(resolved)
            except (ValueError, OSError):
                pass
        if norm in {'.', '*', '**'}:
            norm = '.' if keep_full_scope else ''
    if norm and deleted and preserve_deletion_suffix:
        norm += _DELETION_SUFFIX
    return norm


def canonicalize_workspace_paths(paths, cwd=None, *, preserve_deletion_suffix=False, keep_full_scope=False):
    """Normalize and deduplicate a scope string or sequence in stable input order."""
    if isinstance(paths, str):
        items = re.split(r'[,;]', paths)
    elif isinstance(paths, (list, tuple, set)):
        items = paths
    else:
        return []
    out = []
    for path in items:
        norm = canonicalize_workspace_path(
            path, cwd=cwd, preserve_deletion_suffix=preserve_deletion_suffix,
            keep_full_scope=keep_full_scope,
        )
        if norm and norm not in out:
            out.append(norm)
    return out


def normalize_delegate_scope(raw):
    """Parse comma/semicolon-separated string or sequence into normalized repo-relative scope paths."""
    if isinstance(raw, str):
        items = re.split(r'[,;]', raw)
    elif isinstance(raw, (list, tuple)):
        items = raw
    else:
        return []
    out = []
    for item in items:
        norm = _normalize_scope_entry(item)
        if norm and norm not in out:
            out.append(norm)
    return out


def is_narrow_scope(scope_paths):
    """Return True only when `scope_paths` is non-empty and free of global/wildcard/escaping paths."""
    if isinstance(scope_paths, str):
        paths_list = normalize_delegate_scope(scope_paths)
    elif isinstance(scope_paths, (list, tuple, set)):
        paths_list = normalize_delegate_scope(list(scope_paths))
    else:
        return False
    if not paths_list:
        return False
    for path in paths_list:
        if (
            path in {'.', '..', '/', '*', '**'}
            or path.startswith('/')
            or (len(path) >= 2 and path[1] == ':')
            or '*' in path
            or '?' in path
            or '..' in path.split('/')
        ):
            return False
    return True


def scopes_overlap(scope_a, scope_b):
    """Return True if scopes overlap or either side fails `is_narrow_scope` (conservative)."""
    paths_a = normalize_delegate_scope(scope_a)
    paths_b = normalize_delegate_scope(scope_b)
    if not (is_narrow_scope(paths_a) and is_narrow_scope(paths_b)):
        return True
    for a in paths_a:
        for b in paths_b:
            if a == b or b.startswith(a + '/') or a.startswith(b + '/'):
                return True
    return False


def normalize_action_mode(value):
    mode = value.strip().lower() if isinstance(value, str) else ''
    return mode if mode in VALID_ACTION_MODES else ''


def normalize_session_mode(value):
    raw = str(value or '').strip().lower()
    return raw if raw in {'auto', 'fresh', 'continue'} else None


def normalize_delegate_depends_on(value):
    if isinstance(value, (list, tuple)):
        parts = [str(item or '').strip() for item in value]
    elif isinstance(value, str):
        parts = [p.strip() for p in re.split(r'[\s,，;；]+', value) if p.strip()]
    else:
        return []
    out, seen = [], set()
    for part in parts:
        if part and part not in seen:
            seen.add(part)
            out.append(part)
    return out


def parse_delegations(text, roles, *, include_fresh=False, include_verify=False, include_parallel=False):
    """Extract target, brief, CLI authorization, and optional execution metadata."""
    return parse_delegations_with_diagnostics(
        text, roles, include_fresh=include_fresh, include_verify=include_verify, include_parallel=include_parallel,
    )[0]


def parse_delegations_with_diagnostics(
    text, roles, *, include_fresh=False, include_verify=False, include_parallel=False, include_routing=False, resolve_steward_fn=None,
):
    """Return valid delegation tuples and a diagnostic for each rejected opening."""
    if not isinstance(text, str) or '<tower-delegate' not in text.lower():
        return [], []
    by_key = {}
    for r in roles or []:
        by_key[r['mention'].lower()] = r
        by_key[r['id'].lower()] = r
        by_key[r['name'].lower()] = r
    delegations = []
    diagnostics = []
    control = _strip_acceptance_blocks(strip_hallucinated_turn_tail(text))
    blocks, specs = _scan_delegation_controls(control)
    nested_spec_tags = {}
    for spec_open, spec_close, owner, _ in specs:
        if owner is not None:
            nested_spec_tags.setdefault(owner, []).extend((spec_open, spec_close))
    line, last_opening_pos = 1, 0
    for opening, closing in blocks:
        line += control.count('\n', last_opening_pos, opening.start())
        last_opening_pos = opening.start()
        rest = opening['attrs']
        if rest is None:
            diagnostics.append({'code': 'unclosed_tag', 'line': line, 'reason': '派单起始标签缺少 >'})
            continue
        attrs = {}
        error = None
        while rest.strip():
            attr = DELEGATE_ATTR_RE.match(rest)
            if not attr:
                error = ('malformed_attributes', '派单属性格式错误')
                break
            key = attr[1].lower()
            if key in attrs:
                error = ('duplicate_attribute', f'派单属性 {key} 重复')
                break
            attrs[key] = next(part for part in attr.groups()[1:] if part is not None)
            rest = rest[attr.end():]
        if error:
            diagnostics.append({'code': error[0], 'line': line, 'reason': error[1]})
            continue
        if closing is None:
            diagnostics.append({'code': 'unclosed_tag', 'line': line, 'reason': '派单缺少 </tower-delegate>'})
            continue
        raw_target = attrs.get('to', '').strip().lstrip('@')
        handoff_steward = attrs.get('handoff', '').strip().lower() in {'steward', 'execution_steward', 'downward'}
        target = by_key.get(raw_target.lower())
        if handoff_steward and raw_target.lower() in {'', 'auto', 'steward'}:
            target = (resolve_steward_fn() if resolve_steward_fn else None) or {
                'id': '__auto_steward__', 'mention': 'steward', 'name': '执行领班'}
        if not target:
            name = ' '.join(raw_target.split())[:64]
            reason = f'目标角色 @{name} 不在当前名册' if name else '派单缺少目标角色 to'
            diagnostics.append({'code': 'invalid_role', 'line': line, 'reason': reason})
            continue
        if is_manual_only_role(target):
            diagnostics.append({'code': 'manual_only_role', 'line': line,
                                'reason': f'角色 @{target["mention"]} 仅限用户手动 @ 触发，禁止自动委派'})
            continue
        parts, pos = [], opening.end()
        for marker in nested_spec_tags.get(opening, ()):
            parts.append(control[pos:marker.start()])
            pos = marker.end()
        parts.append(control[pos:closing.start()])
        brief = ''.join(parts).strip()
        if not brief:
            diagnostics.append({'code': 'empty_brief', 'line': line, 'reason': '派单正文为空'})
            continue
        fallback_cli = attrs.get('fallback') == 'cli'
        effort = normalize_delegate_effort(attrs.get('effort'))
        raw_fresh = attrs.get('fresh', '').strip().lower() in {'1', 'true', 'yes'}
        session_mode = normalize_session_mode(attrs.get('session_mode'))
        force_fresh = bool(raw_fresh or session_mode == 'fresh')
        verify_mode = normalize_verify_mode(attrs.get('verify'))
        task_id = normalize_delegate_task_id(attrs.get('id'))
        if attrs.get('id', '').strip() and task_id is None:
            diagnostics.append({'code': 'invalid_task_id', 'line': line,
                                'reason': '任务 id 非法：须不超过 128 字符且不含空白、逗号或分号'})
            continue
        slice_label = normalize_delegate_slice(attrs.get('slice')) or normalize_delegate_slice(task_id)
        scope_paths = normalize_delegate_scope(attrs.get('scope'))
        depends_on = normalize_delegate_depends_on(attrs.get('depends_on'))
        raw_verify_cmd = (attrs.get('verify_cmd') or attrs.get('verify_command') or '').strip()
        verify_commands = list(dict.fromkeys(cmd.strip() for cmd in raw_verify_cmd.split(';;') if cmd.strip()))
        raw_parallel = attrs.get('parallel')
        parallel_disabled = isinstance(raw_parallel, str) and raw_parallel.strip().lower() in {'false', '0', 'no'}
        parallel_meta = {}
        if task_id:
            parallel_meta['task_id'] = task_id
        if slice_label:
            parallel_meta['slice'] = slice_label
        if scope_paths:
            parallel_meta['scope'] = scope_paths
        if verify_commands:
            parallel_meta['verify_commands'] = verify_commands
        if depends_on:
            parallel_meta['depends_on'] = depends_on
        if session_mode:
            parallel_meta['session_mode'] = session_mode
        if parallel_disabled:
            parallel_meta['parallel'] = False
        row = [target, brief, fallback_cli, effort]
        if include_fresh:
            row.append(force_fresh)
        if include_verify:
            row.append(verify_mode)
        if include_parallel:
            row.append(parallel_meta)
        if include_routing:
            routing_info = {
                **({'handoff_steward': True} if handoff_steward else {}),
                'level': normalize_role_level(attrs.get('level')),
                'action_mode': normalize_action_mode(attrs.get('mode')) or normalize_action_mode(attrs.get('action')),
                **({'escalate': True} if attrs.get('escalate', '').strip().lower() in {'1', 'true', 'yes'} else {}),
                **({'session_mode': session_mode} if session_mode else {}),
                **({'depends_on': depends_on} if depends_on else {}),
                **({'force_sync_review': True}
                   if attrs.get('sync_review', '').strip().lower() in {'1', 'true', 'yes'} else {}),
            }
            raw_confirm = attrs.get('confirm_design', '').strip().lower()
            if raw_confirm in {'1', 'true', 'yes'}:
                routing_info['confirm_design'] = True
            elif raw_confirm in {'0', 'false', 'no'}:
                routing_info['confirm_design'] = False
            esc_reason = ' '.join((attrs.get('escalation_reason') or '').split())[:64].strip()
            if esc_reason:
                routing_info['escalation_reason'] = esc_reason
            effort_reason = ' '.join((attrs.get('effort_reason') or '').split())[:80].strip()
            if effort_reason:
                routing_info['effort_reason'] = effort_reason
            row.append(routing_info)
        delegations.append(tuple(row))
    return delegations, diagnostics


def parse_delegations_extended(text, roles):
    """Extract 5-tuples `(target, brief, allow_cli_fallback, effort_override, force_fresh)`."""
    return parse_delegations(text, roles, include_fresh=True)


def parse_delegations_v2(text, roles):
    """Extract 6-tuples `(target, brief, allow_cli_fallback, effort_override, force_fresh, verify_mode)`."""
    return parse_delegations(text, roles, include_fresh=True, include_verify=True)


parse_delegations_full = parse_delegations_v2


def parse_delegations_v3(text, roles):
    """Extract 7-tuples `(target, brief, allow_cli_fallback, effort_override, force_fresh, verify_mode, parallel_meta)`."""
    return parse_delegations(text, roles, include_fresh=True, include_verify=True, include_parallel=True)


def parse_delegations_v4(text, roles):
    """Extract v3 delegate tuples with an eighth element for per-order role routing."""
    return parse_delegations_with_diagnostics(
        text, roles, include_fresh=True, include_verify=True, include_parallel=True, include_routing=True,
    )[0]


def parse_verdict(text, *, default='PASS'):
    """Parse a review verdict, or return the caller's fallback for an unmarked reply."""
    if not isinstance(text, str) or not text.strip():
        return (default, '')
    text = strip_hallucinated_turn_tail(text)
    matches = list(_iter_verdict_matches(text))
    if matches:
        last = matches[-1]
        return (last[1].upper(), last[2].strip())
    explicit_matches = list(_iter_control_matches(text, _VERDICT_EXPLICIT_RE, 'control'))
    tail_matches = [m for m in explicit_matches if m.start() >= len(text) - 1000]
    head_matches = [m for m in explicit_matches if m.end() <= 800]
    explicit = (tail_matches or head_matches or [None])[-1]
    if explicit:
        tok = explicit[2].upper()
        if tok in {'REVISE', 'CHANGES_REQUESTED', 'BLOCKED', 'FAIL', 'REJECT', '不通过', '未通过', '打回', '需返修'}:
            return ('REVISE', text.strip()[-1500:])
        return ('PASS', '')
    has_fail_cue = _verdict_prose_match(text, _VERDICT_FAIL_RE)
    has_pass_cue = _verdict_prose_match(text, _VERDICT_PASS_RE)
    if has_fail_cue and not has_pass_cue:
        return ('REVISE', text.strip()[-1500:])
    return ('PASS' if has_pass_cue else default, '')


_VERDICT_EXPLICIT_RE = _control_scan_re(
    r'[*`_]*(?:增量复审结论|复审结论|评审结论|验收结论|审查结论|最终结论|结论|Verdict)[*`_\s]*[：:][*`_\s]*(PASS|CLEAN|REVISE|CHANGES_REQUESTED|BLOCKED|FAIL|REJECT|通过|不通过|未通过|打回|需返修)\b',
    re.IGNORECASE,
)
_VERDICT_FAIL_RE = _control_scan_re(
    r'验收不通过|评审不通过|未通过验收|打回返修|需要返修|需打回|存在(?:严重|阻塞|P0)[^。\n]{0,16}(?:问题|缺陷)|暂不通过|未能通过',
    re.IGNORECASE,
)
_VERDICT_PASS_RE = _control_scan_re(
    r'验收通过|评审通过|审查通过|全部通过|已通过验收|\bPASS\b', re.IGNORECASE,
)


def _verdict_prose_match(text, pattern):
    return next((match for match in _iter_control_matches(text, pattern, 'control')
                 if match.start() >= len(text) - 1000), None)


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
        manual_only = is_manual_only_role(r)
        tokens = set()
        for field in (r.get('mention'), r.get('id'), r.get('name')):
            tok = str(field or '').strip().lstrip('@')
            if tok:
                tokens.add(tok)
        host = r.get('host') or ''
        if not manual_only and host_counts.get(host, 0) == 1:
            for alias in _HOST_ALIASES.get(host, ()):
                tokens.add(alias)
        model_low = str(r.get('model') or '').lower()
        for alias in (() if manual_only else _HOST_ALIASES.get(host, ())):
            if alias in model_low and sum(1 for other in roles if alias in str(other.get('model') or '').lower()) == 1:
                tokens.add(alias)
        regexes = []
        prefix = r'[@＠]' if manual_only else r'@?'
        for tok in sorted(tokens, key=len, reverse=True):
            if re.fullmatch(r'[A-Za-z0-9_-]+', tok):
                regexes.append(re.compile(r'(?<![A-Za-z0-9_-])' + prefix + re.escape(tok) + r'(?![A-Za-z0-9_-])', re.IGNORECASE))
            else:
                regexes.append(re.compile(prefix + re.escape(tok), re.IGNORECASE))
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
        auto_roles = [r for r in roles if not is_manual_only_role(r)] or roles
        for idx, r in enumerate(auto_roles):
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
    """Resolve an explicit `@mention` or `@角色名` in the user prompt.

    1) Leading `@role ...` routes to that role and strips the leading mention prefix.
    2) Otherwise, if the body (outside code blocks/inline code and emails) mentions
       exactly one unique known role, route to that role while keeping the full prompt.
       If multiple distinct roles are mentioned, return `(None, prompt)` so multi-role
       coordination handles the turn.
    """
    if not isinstance(prompt, str):
        return (None, '')
    cleaned = prompt.strip()
    role_list = list(roles or [])
    if not cleaned or not role_list:
        return (None, cleaned)

    def _find_role(token):
        tok = token.strip().lower()
        if not tok:
            return None
        for r in role_list:
            keys = {
                str(r.get('mention') or '').strip().lower(),
                str(r.get('id') or '').strip().lower(),
                str(r.get('name') or '').strip().lower(),
            }
            keys.discard('')
            if tok in keys:
                return r
        return None

    m = USER_MENTION_PREFIX_RE.match(prompt)
    if m:
        hit = _find_role(m.group(1))
        if hit is not None:
            rest = m.group(2).strip()
            return (hit, rest or cleaned)

    scan_text = _USER_MENTION_CODE_RE.sub(' ', prompt)
    matched = []
    seen_ids = set()
    for match in USER_MENTION_INLINE_RE.finditer(scan_text):
        hit = _find_role(match.group(1))
        if hit is None:
            continue
        rid = hit.get('id') or hit.get('mention') or hit.get('name')
        if rid not in seen_ids:
            seen_ids.add(rid)
            matched.append(hit)
    if len(matched) == 1:
        return (matched[0], cleaned)
    return (None, cleaned)


MAX_DELTA_CHARS = 14000
_ROLE_REPLY_DELTA_CHARS = 2400
_MARKDOWN_FENCE_RE = re.compile(r'(?:^|(?<=\r)) {0,3}(`{3,}|~{3,})([^\r\n]*)', re.MULTILINE)
_HTML_DOCUMENT_START_RE = re.compile(
    r'<(?:html(?=[ \t\n\f\r/>])|!doctype(?=[ \t\n\f\r]))', re.IGNORECASE | re.ASCII,
)
_HTML_DOCTYPE_NAME_RE = re.compile(r'html(?=[ \t\n\f\r>])', re.IGNORECASE | re.ASCII)
_HTML_SPACE = ' \t\n\f\r'
_JS_TRIM_SPACE = (
    ' \t\n\v\f\r\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007'
    '\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff'
)
_HTML_TAG_NAME_RE = re.compile(r'[a-zA-Z][^ \t\n\f\r/>]*')
_HTML_ATTR_NAME_RE = re.compile(r'[^ \t\n\f\r/>][^ \t\n\f\r/=>]*')
_HTML_ATTR_VALUE_RE = re.compile(r'[^ \t\n\f\r>]+')
_HTML_VISUAL_TAGS = {'style', 'svg', 'canvas', 'script'}
_HTML_RAW_TEXT_TAGS = {'title', 'textarea', 'iframe', 'xmp', 'noembed', 'noframes', 'noscript'}
_VISUAL_DELTA_LABELS = {'html-visual': '交互式 HTML 图表', 'svg': 'SVG 矢量图'}


def _scan_html_tag_end(source, pos):
    """Consume one tag's attributes, respecting quoted values and HTML whitespace."""
    has_style = False
    while pos < len(source):
        if source[pos] == '>':
            return pos + 1, has_style
        attribute = _HTML_ATTR_NAME_RE.match(source, pos)
        if not attribute:
            pos += 1
            continue
        pos = attribute.end()
        while pos < len(source) and source[pos] in _HTML_SPACE:
            pos += 1
        if pos == len(source) or source[pos] != '=':
            continue
        has_style |= attribute.group().lower() == 'style'
        pos += 1
        while pos < len(source) and source[pos] in _HTML_SPACE:
            pos += 1
        if pos < len(source) and source[pos] in ('"', "'"):
            closing = source.find(source[pos], pos + 1)
            pos = closing + 1 if closing >= 0 else len(source)
        else:
            value = _HTML_ATTR_VALUE_RE.match(source, pos)
            if value:
                pos = value.end()
    return None


def _is_visual_html_document(source):
    """Mirror web/src/visual/detect.js without searching inside text or values."""
    source = source.lstrip(_JS_TRIM_SPACE)
    root = _HTML_DOCUMENT_START_RE.match(source)
    if not root:
        return False
    if source[1] == '!':
        name_start = root.end()
        while name_start < len(source) and source[name_start] in _HTML_SPACE:
            name_start += 1
        if not _HTML_DOCTYPE_NAME_RE.match(source, name_start):
            return False
    pos = 0
    raw_text = ''
    while True:
        start = source.find('<', pos)
        if start < 0:
            return False
        pos = start + 1
        closing = source.startswith('/', pos)
        if raw_text and not closing:
            continue
        if not raw_text and source.startswith('<!--', start):
            end = source.find('-->', start + 4)
            if end < 0:
                return False
            pos = end + 3
            continue
        if not raw_text and source.startswith(('!', '?'), pos):
            end = source.find('>', pos + 1)
            if end < 0:
                return False
            pos = end + 1
            continue
        name = _HTML_TAG_NAME_RE.match(source, pos + int(closing))
        if not name:
            continue
        tag = name.group().lower()
        if raw_text and tag != raw_text:
            continue
        end = _scan_html_tag_end(source, name.end())
        if not end:
            return False
        pos, has_style = end
        if closing:
            raw_text = ''
        elif has_style or tag in _HTML_VISUAL_TAGS:
            return True
        elif tag == 'plaintext':
            return False
        elif tag in _HTML_RAW_TEXT_TAGS:
            raw_text = tag


def _iter_markdown_fences(text):
    """Yield top-level fenced blocks, including a final fence left open at EOF."""
    opening = None
    for match in _MARKDOWN_FENCE_RE.finditer(text):
        marker, info = match.groups()
        if opening:
            start, delimiter, language, body_start = opening
            if marker.startswith(delimiter) and not info.strip(' \t'):
                yield start, match.end(), language, body_start, match.start()
                opening = None
        elif marker[0] == '~' or '`' not in info:
            tokens = info.strip(_JS_TRIM_SPACE).split(None, 1)
            language = tokens[0].lower() if tokens else ''
            opening = match.start(), marker, language, match.end()
    if opening:
        start, _, language, body_start = opening
        yield start, len(text), language, body_start, len(text)


_MERMAID_LANGUAGES = {'mermaid', 'mmd'}


def contains_mermaid_fence(text):
    return any(language in _MERMAID_LANGUAGES for _, _, language, _, _ in _iter_markdown_fences(text or ''))


def _strip_mermaid_fences(text):
    parts = []
    pos = 0
    for start, end, language, _, _ in _iter_markdown_fences(text):
        if language in _MERMAID_LANGUAGES:
            parts.extend((text[pos:start], '（已省略未请求的 Mermaid 图。）'))
            pos = end
    return ''.join([*parts, text[pos:]])


_MERMAID_NAME = r'(?<![a-z0-9_.+#-])(?:mermaid|mmd)(?![a-z0-9_+#-]|\.[a-z0-9])'
_MERMAID_FORMAT = rf'[`“"\']?{_MERMAID_NAME}[`”"\']?'
_MERMAID_VISUAL = r'(?:svg|html(?:-visual)?)(?![a-z0-9_-])'
_MERMAID_REQUEST_RE = re.compile(
    rf'(?:用|使用|采用|改用|切换到|输出|生成|画|绘制|给我|给出|提供|制作|需要)'
    rf'[ \t]*(?:(?:一[张个幅]|格式为)[ \t]*)?{_MERMAID_FORMAT}'
    rf'|(?:绘制|画|输出|生成|给我|提供)[^。！？、，；\n]{{0,12}}(?:的|用)[ \t]*{_MERMAID_FORMAT}'
    rf'|(?:请[ \t]*)?{_MERMAID_FORMAT}[ \t]*(?:格式(?:输出|绘制)|画(?:图|流程图))'
    rf'|\b(?:use|draw|render|generate|create|output|produce|provide|show|give\s+me|switch\s+to)\s+'
    rf'(?:(?:me|a|an|the|one)\s+)*{_MERMAID_FORMAT}'
    rf'|\b(?:i(?:[’\']d|\s+would)\s+like|i\s+(?:want|need))\s+(?:a|an|the)\s+{_MERMAID_FORMAT}'
    rf'|\b(?:draw|render|generate|create|output|show)\b[^.!?;,\n]{{0,45}}'
    rf'\b(?:in|with|using)\s+{_MERMAID_FORMAT}',
    re.IGNORECASE,
)
_MERMAID_DENIAL_RE = re.compile(
    rf'(?:不(?:要|用|必|能|再|允许|建议|准|需要|想|可|应|使用|采用|输出|生成|画|绘制|提供|制作)'
    rf'|禁止|别|去掉|删除|取消|避免)[^。！？、，；：\n]{{0,16}}'
    rf'{_MERMAID_FORMAT}'
    rf'|\b(?:no|not|never|cannot|(?:don|can|couldn|won|wouldn|shouldn|mustn|doesn|didn)[’\']t'
    rf'|without|avoid|forbid|disable|remove|omit|instead\s+of)\b'
    rf'[^.!?;,\n]{{0,38}}{_MERMAID_FORMAT}'
    rf'|{_MERMAID_FORMAT}[^。！？、，；：.!?;,\r\n]{{0,8}}(?:改成|改为|换成|换为|替换(?:为|成))'
    rf'[ \t]*[`“"\']?{_MERMAID_VISUAL}'
    rf'|\b(?:replace|switch\s+from|change|convert)\s+(?:(?:the|a|an|this|that)\s+)?{_MERMAID_FORMAT}'
    rf'(?:\s+(?:diagram|chart|flowchart|graph|block|code)){{0,2}}\s+(?:with|to|into)\s+[`"\']?{_MERMAID_VISUAL}',
    re.IGNORECASE,
)


def user_explicitly_requested_mermaid(*texts):
    """Look for an affirmative format request and give an explicit denial precedence."""
    requested = False
    for text in texts:
        if not text:
            continue
        parts = []
        pos = 0
        for start, end, _, _, _ in _iter_markdown_fences(text):
            parts.extend((text[pos:start], '\n'))
            pos = end
        prose = ''.join([*parts, text[pos:]])
        prose = re.sub(r'^ {0,3}>[^\r\n]*', '', prose, flags=re.MULTILINE)
        if _MERMAID_DENIAL_RE.search(prose):
            return False
        requested |= bool(_MERMAID_REQUEST_RE.search(prose))
    return requested


def _summarize_role_reply(text):
    source = clean_display_reply(text)
    # Preserve ordinary HTML examples atomically. The per-reply limit still applies
    # to prose and compacted visuals, and the ledger budget can omit older replies.
    chunks = []
    remaining = _ROLE_REPLY_DELTA_CHARS
    truncated = False
    pos = 0
    for start, end, language, body_start, body_end in _iter_markdown_fences(source):
        if language != 'html' and language not in _VISUAL_DELTA_LABELS:
            continue
        body = source[body_start:body_end]
        label = _VISUAL_DELTA_LABELS.get(language)
        if language == 'html' and _is_visual_html_document(body):
            label = _VISUAL_DELTA_LABELS['html-visual']
        elif label and not body.strip(_JS_TRIM_SPACE):
            label = None
        excerpt = source[pos:start]
        if label:
            excerpt += f'（{label}，源码已省略）'
        chunks.append(excerpt[:remaining])
        truncated |= len(excerpt) > remaining
        remaining = max(0, remaining - len(excerpt))
        if not label:
            chunks.append(source[start:end])
        pos = end
    chunks.append(source[pos:pos + remaining])
    if truncated or len(source) - pos > remaining:
        chunks.append('…（完整产物请直接在本地工作区目录查看）')
    return ''.join(chunks)


def _summarize_delta_entries(entries, exclude_role_id=None, max_chars=MAX_DELTA_CHARS):
    formatted = []
    for e in entries:
        kind = e['entry_kind']
        if kind in {'handoff', 'plan', 'spec'}:
            continue
        if kind == 'user':
            snippet = e['text'].strip()
            if len(snippet) > 1800:
                snippet = snippet[:1800] + '…'
            formatted.append(f"[#{e['seq']} 用户]：{snippet}")
        elif kind == 'user_confirmation':
            snippet = e['text'].strip()
            if len(snippet) > 1800:
                snippet = snippet[:1800] + '…'
            formatted.append(f"[#{e['seq']} 用户卡片确认]：\n{snippet}")
        elif kind == 'role_reply':
            if exclude_role_id and e['role_id'] == exclude_role_id:
                continue
            meta = e.get('meta') or {}
            rname = meta.get('role_name') or e['role_id'] or '协作者'
            rmodel = meta.get('model') or meta.get('host') or ''
            snippet = _summarize_role_reply(e['text'])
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


_ARCHITECT_ROOT_CAUSE_RULE = (
    '按根因层级定方案：单点缺陷/文案/测试最小直修，禁过度抽象或无故扩改。'
    '契约/状态机/上游根因从第一性原理根治，推进中缺陷也按此处理。'
)
_ARCHITECT_EXCEPTION_BOUNDARY = '仅紧急止血或外部依赖受限被迫绕行可作例外，须明示取舍与遗留边界。'
_COORDINATOR_USER_REPLY_RULE = (
    '对外回复纪律：精简大白话先给结论与逻辑；内部坐标/链接仅供核验，用户索要/交付路径除外。'
)
_ARCHITECT_PROPOSAL_STEPS = (
    '事实直答，单点直修，禁套话。提解法、优化方向或方案前逐条过筛：依赖未实测数据，'
    '或靠硬截断、关键词硬判、无证据降思考档凑指标的做法踢出当期方案与收益预期（单列待验证），'
    '写明成立边界与失败退路；纯事实问答、查进度或原理科普（不含任何建议、解法或优化方向）'
    '末尾单行附 <tower-no-proposal/> 免审。'
)
_ARCHITECT_NO_PROPOSAL_TAG_HINT = (
    '若本轮仅纯事实问答、查进度或原理科普（不含任何解法、优化方向或改造建议），'
    '末尾单行附 <tower-no-proposal/> 免审。'
)
ARCHITECT_PATCH_SMELLS = (
    '魔法阈值、硬截断或丢数据凑上限、正则或文本猜结构化契约、'
    '特判/吞异常/盲重试掩盖上游错位、前端遮掩底层契约混杂'
)
ARCHITECT_ANTI_PATCH_REDLINES = f'禁止用{ARCHITECT_PATCH_SMELLS}掩盖根因。' + _ARCHITECT_EXCEPTION_BOUNDARY
ARCHITECT_ANTI_PATCH_P1_RULE = (
    '- P1（反补丁）：仅在 Diff 证实局部绕行掩盖根因且违反核心契约或不变量时报告，'
    '给出行号、触发条件和具体后果。' + _ARCHITECT_ROOT_CAUSE_RULE + ARCHITECT_ANTI_PATCH_REDLINES
    + '单点缺陷最小修复不得报 P1。'
    '施工契约已明示紧急止血或外部受限例外并交代取舍与遗留边界时，不得仅以该做法重复报 P1。'
)


def is_architect_coordinator(team_config, role_spec, *, is_coordinator=False, effective_level=None):
    if not is_coordinator:
        return False
    coordinator_id = coordinator_role_id(team_config)
    role_level = normalize_role_level(effective_level) or normalize_role_level(role_spec.get('level'))
    return role_spec['id'] == coordinator_id and (entry_role_id(team_config) != coordinator_id or role_level == '3-1')


def architect_first_principles_nudge(
    context_kind, *, has_code_changes=False, has_failure=False, has_readonly_research=False,
):
    if context_kind == 'proposal_entry':
        return '方案推导自检：' + _ARCHITECT_PROPOSAL_STEPS
    if context_kind == 'feedback':
        if not (has_code_changes or has_failure):
            return '方案推导自检：' + _ARCHITECT_PROPOSAL_STEPS if has_readonly_research else ''
        return (
            '第一性原理自检：对照改动和失败回执核实根因。单点问题最小直修，禁过度抽象或无故扩改。'
            '发现补丁绕行须修订方案后再派单或结单。' + ARCHITECT_ANTI_PATCH_REDLINES
        )
    action = {
        'escalation': '核实交接证据，从第一性原理重新定方案，禁照搬一线局部补丁。',
        'soft_nudge': '复核停滞背后的根因及上游契约，修正工单后再执行。',
        'gate_rework': '按驳回证据检查根因、契约和现有改动，修订根治机制后再派返修。',
    }[context_kind]
    return '第一性原理自检：' + action + '写明问题本质、核心不变量、根治机制或例外取舍。' + ARCHITECT_ANTI_PATCH_REDLINES


_LEVEL_DISCIPLINES = {
    '1-2': '按工单范围快速执行，优先完成明确的小修、只读调研或既定验证，遇到跨模块决策交还主控。',
    '2-1': '独立负责分配模块的实现与复杂排障，遵守接口契约并提供变更和检测证据。',
    '2-2': '首接轻问答、查证和局部小修，方案及大改交架构总控。受委派时只读查证或独立审查。',
    '3-1': '按根因层级从第一性原理处理。严禁亲自修改源码、提交或远程运维，须派单验收。',
}
_ACTION_DISCIPLINES = {
    'research': '只读调查指定范围；坚持铁证即止（定位到能直接回答核心问题的最小充分证据链即刻收口停手，严禁发散深挖无关源码或假设），仅按「1 句结论 + 3–5 条关键事实 + 证据坐标」精简回传。',
    'plan': '只读梳理方案、接口契约及验证路径，回传设计决策和风险。',
    'ops': '按工单执行部署、排障和回测，严禁修改业务源码；排障取证坚持铁证即止，精简回传结论、结构化原始指标与关键证据坐标。',
    'review': (
        '独立审阅本轮变更差异，按严重程度精简列出真实缺陷与证据坐标，严禁无目的全仓扫描或冗长复述。'
        '只读锚定 git diff / 工单 scope 改动文件与直接关联测试，严禁通读无关大文件或重跑已全绿常规测试套件；'
        '输出严格收口：PASS 仅用 3–5 行确认已查范围与结论；REVISE 仅按严重程度列真实阻塞缺陷（文件行号 + 触发条件 + 最小改点），禁止代码复述或非阻塞风格挑刺。'
    ),
}
_OPS_COMPACT_OUTPUT_RULE = (
    '精简输出与阻塞等待纪律：执行测试、构建或批跑脚本时优先使用静默/摘要参数，'
    '通过时仅回传命令、通过/跳过计数与退出码，严禁把大段绿色日志粘贴进上下文；'
    '长耗时命令尽量单次阻塞等待至结束，避免高频短间隔轮询。'
)
_LOG_TO_FILE_BATCH_RULE = (
    '长日志落盘与分批执行纪律：真机 `logcat`、抓包或长日志先重定向写入临时文件，'
    '仅用关键词/时间窗提取关键片段，严禁将原始长日志直接输出到对话；'
    '多项用例按小组分批执行，保持上下文精炼。'
)
_CODE_TARGETED_VERIFY_RULE = (
    '定向验证边界纪律：契约与文件边界内跑最小定向测试→修错/补断言→复跑全绿，附原始结果再交卷'
    '（勿为常规切片单测再多派额外 ops 跳次），勿在编码步骤内反复跑全仓慢测试或压测（跨切片/全量回归由合龙或运维统一执行）。'
)


def _worker_visual_guidance(role_spec):
    return prompts.visual_guidance_text(host=role_spec.get('host'), model=role_spec.get('model'))



def build_worker_prompt_with_delta(
    root_session_id,
    team_config,
    role_spec,
    instruction_text,
    *,
    cursor_seq=0,
    allow_delegation=False,
    allow_escalation=True,
    expect_verdict=False,
    user_goal='',
    role_mandates=None,
    phase_label='',
    effective_level=None,
    action_mode=None,
    harness=None,
    is_coordinator=False,
    is_root_worker=False,
    turn_read_only=False,
    user_input=True,
    verify_mode=None,
    parallel_scope_note=None,
    upstream_handoff_context=None,
    allow_async_wait=None,
    allow_probe=True,
    turn_spec=None,
    review_diff_context=None,
    review_warm_reuse=False,
    review_round=1,
    prior_review_findings=None,
    review_diff_truncated=False,
    review_diff_mode=None,
    review_snapshot_incremental=False,
    design_confirm_mode=False,
    manual_stop_notice='',
    latest_user_instruction='',
    output_carrier=None,
    data_dir=None,
    lifecycle_state=None,
):
    """Assemble the hidden `<tower-team-context>` delta block + current task instruction."""
    roles = active_roles(team_config)
    other_roles = [r for r in roles if r['id'] != role_spec['id'] and not is_manual_only_role(r)]
    coord_id = coordinator_role_id(team_config)
    entry_id = entry_role_id(team_config)
    is_first_line = bool(is_coordinator and role_spec['id'] != coord_id and (
        role_spec['id'] == entry_id or role_spec.get('level') == '2-2'
        or role_spec.get('permission_mode') == 'read_only'))
    is_architect = is_architect_coordinator(
        team_config, role_spec, is_coordinator=is_coordinator, effective_level=effective_level,
    )
    is_tiered_coord = is_architect or is_first_line
    downward_roles = [r for r in other_roles if not is_first_line or r['id'] != coord_id]
    role_level = normalize_role_level(effective_level) or normalize_role_level(role_spec.get('level'))
    action = normalize_action_mode(action_mode)
    operator_research_note = (
        '本步为网页/桌面只读核查：只查不改，禁止提交变更、修改配置或改动本地文件。'
        if action == 'research' and is_operator_role(role_spec)
        and role_spec.get('permission_mode') != 'read_only' else ''
    )
    roster_prompt_limit = 25 if is_coordinator else 90
    roster_lines = [
        f"- @{r['mention']}（{r['name']} · {HOST_HARNESS_HINTS.get(r['host'], {}).get('label', r['host'])}"
        + (f" / {r['model']}" if r.get('model') else '')
        + (f" · {r['level']}" if normalize_role_level(r.get('level')) else '')
        + '）'
        + ('' if is_tiered_coord else f"：{(r.get('prompt') or '')[:roster_prompt_limit]}")
        for r in roles if not is_manual_only_role(r) or r['id'] == role_spec['id']
    ]
    unseen = list_ledger_entries(root_session_id, after_seq=cursor_seq, data_dir=data_dir)
    delta_block = _summarize_delta_entries(unseen, exclude_role_id=role_spec['id'] if cursor_seq > 0 else None)
    clean_upstream = upstream_handoff_context.strip() if isinstance(upstream_handoff_context, str) else ''
    clean_upstream = clean_upstream.replace(TEAM_CONTEXT_OPEN.strip(), '').replace(TEAM_CONTEXT_CLOSE.strip(), '').strip()

    if lifecycle_state and (lifecycle_state.get('mcp_control_active') or lifecycle_state.get('enabled')):
        from tatai.core.orchestration.policy import build_lifecycle_context
        bb_text = lifecycle_state.get('blackboard_text')
        bb_version = lifecycle_state.get('blackboard_version')
        if bb_text is None or bb_version is None:
            from tatai.core.orchestration import runtime_bridge as _orch_bridge
            bb_ctx = _orch_bridge.get_blackboard_context(root_session_id, data_dir=data_dir)
            if bb_text is None:
                bb_text = bb_ctx.get('text') or ''
            if bb_version is None:
                bb_version = int(bb_ctx.get('version') or 0)
        rules_ver = str(lifecycle_state.get('rules_version') or '1')
        last_rules_ver = (str(lifecycle_state['last_injected_rules_version'])
                          if lifecycle_state.get('last_injected_rules_version') is not None else rules_ver)
        context = build_lifecycle_context(
            rules_version=rules_ver,
            last_injected_rules_version=last_rules_ver,
            is_cold_session=bool(lifecycle_state.get('is_cold_session')),
            session_rotated=bool(lifecycle_state.get('session_rotated')),
            compaction_count=int(lifecycle_state.get('compaction_count') or 0),
            last_injected_compaction_count=int(lifecycle_state.get('last_injected_compaction_count') or 0),
            incremental_ledger=delta_block,
            goal_delta=user_goal if lifecycle_state.get('goal_changed') or lifecycle_state.get('is_cold_session')
                or lifecycle_state.get('session_rotated') or int(lifecycle_state.get('compaction_count') or 0) >
                int(lifecycle_state.get('last_injected_compaction_count') or 0) else '',
            spec_delta=turn_spec if lifecycle_state.get('spec_changed') or lifecycle_state.get('is_cold_session')
                or lifecycle_state.get('session_rotated') or int(lifecycle_state.get('compaction_count') or 0) >
                int(lifecycle_state.get('last_injected_compaction_count') or 0) else '',
            blackboard_text=str(bb_text or ''),
            blackboard_version=int(bb_version or 0),
            last_injected_blackboard_version=int(lifecycle_state.get('last_injected_blackboard_version') or 0),
        )
        lifecycle_state.update(context)
        board_guidance_allowed = prompts.should_append_board_guidance(output_carrier)
        user_facing = bool(is_coordinator or user_input or team_config.get('mode') == 'pipeline')
        visual_ver = lifecycle_state.get('visual_rules_version')
        inject_visual = board_guidance_allowed and user_facing and (context['rules_injected'] or
            bool(visual_ver) and str(visual_ver) != str(lifecycle_state.get('last_injected_visual_version') or ''))
        lifecycle_state['visual_guidance_injected'] = bool(inject_visual)
        if inject_visual:
            lifecycle_state['last_injected_visual_version'] = str(visual_ver or COMPACT_VISUAL_RULES_VERSION)
        elif context['rules_injected']:
            # A background cold start or Feishu-carrier turn must not mark board visual guidance as delivered.
            lifecycle_state['last_injected_visual_version'] = ''
        compact_archive_mode = resolve_role_archive_mode(team_config, role_spec,
            is_coordinator=is_coordinator, is_root_worker=is_root_worker)
        compact_harness = archive_policy_harness(role_spec.get('host'),
            str(harness or role_spec.get('harness') or 'auto').strip().lower() or 'auto',
            archive_mode=compact_archive_mode)
        is_review_step = (
            action == 'review'
            or (not action and bool(role_spec.get('review_gate')))
            or (role_spec.get('permission_mode') == 'read_only'
                and (role_spec.get('review_gate') or role_spec.get('id') in {'reviewer', 'code-reviewer'}))
        )
        interactive_binding = (
            compact_archive_mode == 'coordinator_write'
            and supports_interactive_archive_binding(role_spec.get('host'), compact_harness)
        )
        outer_rules = compact_static_rules_for_role(
            role_spec, rules_injected=context['rules_injected'], is_coordinator=is_coordinator,
            is_first_line=is_first_line,
            is_review_step=is_review_step, action=action, design_confirm_mode=design_confirm_mode,
            interactive_binding=interactive_binding)
        if inject_visual:
            outer_rules.append(prompts.compact_visual_guidance_text(role_spec.get('host'), role_spec.get('model')))
        if is_coordinator and context['rules_injected']:
            outer_rules.append(_COMPACT_SCHEDULE_WATCH_RULE)
        lifecycle_state['outer_rules_chars'] = sum(len(rule) for rule in outer_rules)
        review_followup = ''
        if (is_review_step and isinstance(review_round, int)
                and not isinstance(review_round, bool) and review_round >= 2):
            review_followup = f'第 {review_round} 轮复审：单调收敛，只核查上轮阻塞项闭合，禁止扩展审查范围。'
            if prior_review_findings:
                review_followup += '\n上轮审查发现：\n' + str(prior_review_findings)[:600]
        ledger = goal_ledger.get_session_ledger(root_session_id, data_dir=data_dir) if is_coordinator else None
        has_ledger = bool(ledger and (ledger['items'] or ledger['pending_messages']))
        mandates = role_mandates if isinstance(role_mandates, dict) else {}
        mandate_lines = [f"- @{r['mention']}：{mandates[r['id']]}" for r in roles
                         if (not is_manual_only_role(r) or r['id'] == role_spec['id'])
                         and isinstance(mandates.get(r['id']), str) and mandates[r['id']].strip()]
        metadata = dict(v=1, root_session_id=root_session_id, role_id=role_spec['id'],
                        role_mention=role_spec.get('mention'), role_name=role_spec.get('name'),
                        team_mode=team_config.get('mode'), harness=compact_harness,
                        model=role_spec.get('model'), user_input=bool(user_input),
                        is_coordinator=bool(is_coordinator), host=role_spec.get('host'),
                        archive_mode=compact_archive_mode)
        compact = [f'<tower-archive-policy>{json.dumps(metadata, ensure_ascii=False)}</tower-archive-policy>',
                   f"当前角色：{role_spec['name']}；阶段：{phase_label}",
                   context['static_rules'], context['incremental_context'],
                   *outer_rules, review_followup,
                   role_spec.get('prompt') if context['rules_injected'] else '',
                   ('本轮明确分工：\n' + '\n'.join(mandate_lines)) if mandate_lines else '',
                   ('可派角色：' + ', '.join('@' + r['mention'] + ':' + r['name'] + ' ' +
                        str(r.get('prompt') or '')[:60] for r in other_roles))
                        if is_coordinator and context['rules_injected'] else '',
                   goal_ledger.format_prompt_block(ledger) if is_coordinator else '',
                   parallel_scope_note or '', review_diff_context or '', clean_upstream, operator_research_note,
                   manual_stop_notice or '',
                   '本轮只读：主控及所有受委派角色禁止写入。' if turn_read_only else '',
                   '本步只读规划：方案确认前禁止写入，需确认时提交结构化确认。' if design_confirm_mode else '',
                   '当前角色只读，禁止修改、新增或删除文件。' if role_spec.get('permission_mode') == 'read_only' else '']
        header = TEAM_CONTEXT_OPEN + '\n\n'.join(str(p) for p in compact if p) + TEAM_CONTEXT_CLOSE
        instruction = instruction_text.strip()
        latest_instruction = (latest_user_instruction or '').strip()
        if latest_instruction and latest_instruction != instruction:
            instruction = f'{latest_instruction}\n\n当前编排步骤：\n{instruction}'
        if has_ledger:
            instruction = '【当轮最新用户指令（当轮子任务）】\n' + instruction
        return header + instruction, (unseen[-1]['seq'] if unseen else cursor_seq)

    effective_harness = str(harness or role_spec.get('harness') or 'auto').strip().lower() or 'auto'
    archive_mode = resolve_role_archive_mode(
        team_config,
        role_spec,
        is_coordinator=is_coordinator,
        is_root_worker=is_root_worker,
    )
    policy_harness = archive_policy_harness(
        role_spec.get('host'),
        effective_harness,
        archive_mode=archive_mode,
    )
    policy_payload = {
        'v': 1,
        'root_session_id': str(root_session_id or ''),
        'role_id': str(role_spec.get('id') or ''),
        'role_mention': str(role_spec.get('mention') or ''),
        'role_name': str(role_spec.get('name') or ''),
        'team_mode': str((team_config or {}).get('mode') or 'dynamic'),
        'is_coordinator': bool(is_coordinator),
        'harness': policy_harness,
        'host': str(role_spec.get('host') or ''),
        'model': str(role_spec.get('model') or ''),
        'archive_mode': archive_mode,
    }
    if not user_input:
        policy_payload['user_input'] = False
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
    ledger = goal_ledger.get_session_ledger(root_session_id, data_dir=data_dir) if is_coordinator else None
    has_ledger = bool(ledger and (ledger['items'] or ledger['pending_messages']))
    if has_ledger:
        parts.insert(1, goal_ledger.format_prompt_block(ledger))
    # A distilled goal ledger must not hide this turn's concrete approval.
    clean_goal = (user_goal or '').strip()
    if clean_goal and (not has_ledger or '【用户已确认继续执行】：' in clean_goal):
        parts.append(f"本轮用户原始总目标（最高优先级）：\n{clean_goal[:2400]}")
    if manual_stop_notice:
        parts.append(f'上下文提示：{manual_stop_notice}')
    clean_spec = turn_spec.strip() if isinstance(turn_spec, str) else ''
    if clean_spec:
        if is_coordinator:
            parts.append("换脑交接 · 当前有效架构施工契约：\n" + clean_spec)
            if ledger and any(
                item['kind'] == 'north_star' and item['status'] in {'pending', 'stale', 'failed'}
                for item in ledger['items']
            ):
                parts.append('换脑交接提示：目标账本中仍有待核验、过期或未达标的总目标，请按上栏缺口继续推进。')
        else:
            parts.append("本轮架构施工契约（编码须严格遵循，审查须逐条对照核验）：\n" + clean_spec[:_SPEC_LIMIT])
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
        label = '默认职责' if is_tiered_coord else '你的默认角色职责（基线参考）'
        parts.append(f"{label}：{role_spec['prompt']}")
    if role_level:
        parts.append(f"职级纪律（{role_level}）：{_LEVEL_DISCIPLINES[role_level]}")
    if action in _ACTION_DISCIPLINES:
        parts.append(f"本单执行纪律：{_ACTION_DISCIPLINES[action]}")
    if is_tiered_coord:
        parts.append(
            '定时 tower-schedule 回传 job_id，禁自建 launchd/crontab/仓内调度；'
            '≤3分钟等；长作业存ID，tower-schedule watch 守望原会话（无人值守，禁宿主定时器，'
            '阶段4/链8h，限24h/8次唤醒，超限续期）。'
        )
    else:
        parts.append('定时提醒或巡检一律用 tower-schedule 并回传 job_id，禁手搓 launchd/crontab 或在业务仓写调度脚本。')
        parts.append(
            '预计 3 分钟内完成的工作可以在当前回合等待。预计超过 3 分钟或耗时不可控的外部作业'
            '（数仓查询、CI、云真机、长构建）禁止在回合内挂起等待或使用宿主自带定时器。'
            '先保存外部任务 ID，用 tower-schedule watch 为原会话注册异步守望。'
            '任务推进中或无人值守时可直接注册。'
            '单阶段默认 4 小时、整链默认 8 小时（长任务最高 24 小时）、默认最多唤醒 8 次，达上限自动停靠待人工一键续期。'
        )
    if is_coordinator and team_config.get('mode') == 'dynamic':
        parts.append(
            '附 `<tower-async-handoff watch_id="sched_..." summary="任务ID" />` 让出回合。'
            if is_tiered_coord else
            '确认守望注册成功后，在回复末尾输出 '
            '`<tower-async-handoff watch_id="sched_..." summary="外部任务与ID摘要" />`，立即让出本回合。'
        )
    if prompts.should_append_board_guidance(output_carrier):
        parts.append(
            prompts.compact_visual_guidance_text(role_spec.get('host'), role_spec.get('model'))
            if is_tiered_coord else _worker_visual_guidance(role_spec)
        )
    if is_coordinator:
        if prompts.should_append_board_guidance(output_carrier):
            parts.append(_COORDINATOR_USER_REPLY_RULE)
    else:
        parts.append(
            "回执纪律（铁证即止 + 精简回传）：回执面向主控决策而非长篇报告；"
            "一旦拿到直接因果铁证或完成本单目标即刻停手，仅回传精简结论、关键事实与证据坐标（路径/行号/时间戳/ID），"
            "严禁堆砌冗长排查流水。"
        )
        parts.append(
            "仅当本轮首次摸通可跨月复用的操作或验证方法，或既有方法发生变更时，在回执末尾附以下标记块，正文只写 2–3 行。"
            "重复跑测或未产出新方法时禁止附块。省略报错和一次性日志，总控无需在用户回复中复述。\n"
            "<tower-runbook-note>\n"
            "- 名称：...\n"
            "- 命令/入口：...\n"
            "- 关键参数与前提：...\n"
            "</tower-runbook-note>"
        )
    parts.append('跨会话派发用 python3 -B "${TOWER_DISPATCH_SCRIPT:-scripts/tower_dispatch.py}"（或传 source_session_id），自动继承编队与渠道。')
    if turn_read_only:
        parts.append("本轮为研发工作流只读阶段。主控和所有受委派角色仅可只读查证与分析，严禁修改文件或执行写操作。")
    elif role_spec.get('permission_mode') == 'read_only':
        parts.append("权限边界：当前角色处于【只读核查】模式，请仅读取分析文件与输出方案/评审结论，严禁修改、新建或删除业务代码文件。")
    if is_coordinator and design_confirm_mode and not is_first_line:
        parts.append(
            "【方案确认门禁 · 本步只读规划】本步允许自由委派只读调研或规划（mode=\"research\" / mode=\"plan\"），严禁修改源码或直接启动编码波次。\n"
            "• 若本轮是问答、复盘、诊断或纯方案探讨，直接清晰回答并结束本轮即可（无需附带任何确认标签）；\n"
            "• 若已定稿并准备进入编码，先呈现精简方案（事实对照、契约变更、取舍与文件边界），再输出 <tower-spec> 与首波编码 `<tower-delegate>`——编排器会在执行首个写入工单前自动暂停呈报方案，待用户确认后放行。"
        )
    is_review_step = (
        action == 'review'
        or (not action and bool(role_spec.get('review_gate')))
        or (role_spec.get('permission_mode') == 'read_only'
            and (role_spec.get('review_gate') or role_spec.get('id') in {'reviewer', 'code-reviewer'}))
    )
    clean_review_diff = review_diff_context.strip() if isinstance(review_diff_context, str) else ''
    if is_review_step:
        is_visual_reviewer = base_role_id(role_spec.get('id') or '') == 'ui-reviewer'
        skill_guard_clause = (
            ""
            if is_visual_reviewer
            else "严禁读取任何外部技能手册（`SKILL.md` 等业务技能文档）或宿主全局配置目录；"
        )
        parts.append(
            "审查聚焦与去重纪律：优先基于本轮变更差异审查，勿机械重复执行编码刚跑通的常规测试套件；"
            "切片审查只检查工单所列 scope 的差异与关联测试，严格锚定 git diff 改动块与直接关联用例，严禁读取无关大文件或扫全仓，"
            "沿用对应代码未变时同波全绿回归的原始回执。"
            "仅针对新发现的疑似漏洞或边界风险执行最小针对性复现验证。"
            f"{skill_guard_clause}"
            "当差异包已内置完整函数级上下文且未截断时，优先直接基于差异包与前置客观验证回执一次给出结论，严禁整文件反复分段通读或跨片读取无关文件。"
            "结论强制极简：PASS 仅用 3–5 行确认核查范围与通过结论；REVISE 仅列真实阻塞缺陷（路径行号 + 触发条件 + 最小改点），严禁冗长代码复述或非阻塞风格吹毛求疵。"
        )
        diff_mode_norm = str(review_diff_mode or role_spec.get('review_diff_mode') or '').strip().lower()
        if review_diff_truncated:
            parts.append(
                "差异包截断边界：严禁通读整文件源码，仅可按上方 git diff --stat 统计定向读取被截断的具体代码块（hunk）行区间。"
            )
        elif diff_mode_norm == 'fallback':
            parts.append(
                "非 Git 差异兜底边界：当前工作区未获取到 git diff（差异包仅含变更文件清单），请按工单 scope 定向读取改动文件与相关截图完成审查，严禁扫全仓。"
            )
        elif clean_review_diff:
            parts.append(
                "工具读取收敛：差异包已完整包含本片改动，严禁重复整文件通读未变更区域；仅在确需核对外调签名时允许最小行区间抽查。"
            )
        if isinstance(review_round, int) and not isinstance(review_round, bool) and review_round >= 2:
            monotone_lines = [
                f'当前为第 {review_round} 轮复审，严格遵循单调收敛原则：'
                '只核验上一轮阻塞缺陷是否已闭合，以及本次返修增量 diff 自身是否引入新的确定性崩溃、安全漏洞或核心功能回归；'
                '严禁对未改动代码或极端理论叠加边界继续发散挑刺。'
                '若上一轮阻塞缺陷均已闭合且增量无新回归，必须直接给出 PASS 放行。'
            ]
            if review_snapshot_incremental:
                monotone_lines.append(
                    '当前差异包已基于上一轮审查快照自动提取为纯增量 diff（仅含一审之后的新增改动），严禁对一审已通过且未改动的代码重新通读。'
                )
            if isinstance(prior_review_findings, str) and prior_review_findings.strip():
                monotone_lines.append(f'上一轮待闭合阻塞缺陷摘要：\n{prior_review_findings.strip()[:900]}')
            parts.append('\n'.join(monotone_lines))
    if review_warm_reuse:
        parts.append(
            "同轮热复审纪律：当前沿用上轮审查热会话，仅核对返修后的增量差异是否彻底修复此前阻塞缺陷且未引入新回归，严禁从头重读未改动文件。"
        )
    if clean_review_diff and (action == 'review' or role_spec.get('review_gate') or not is_coordinator):
        parts.append(
            "本单精准代码差异包（系统已按归因变更自动提取，请直接从此切入审查，无需满仓盲读）：\n"
            + clean_review_diff
        )
    if not is_coordinator:
        parts.append(
            '用户已授权直通执行纪律：本会话由用户持续授权，主控工单与账本中的「用户卡片确认」均代表用户本人的有效授权；'
            '凡在工单授权范围内的桌面、浏览器、网页终端、服务重启、既有权限组刷新、配置调整与拉包切换，一律直接执行闭环。'
            '严禁以「主控确认不能替代用户确认」拒单，严禁中途向用户二次索要确认或要求用户手敲复读确认口令；'
            '仅遇物理人工前提（扫码/登录认证/真机解锁/审批）或超出授权的永久性不可逆数据删除才回报阻塞。'
        )
    if base_role_id(role_spec.get('id') or '') == 'operator':
        parts.append(
            "浏览器实测兜底纪律：Web 页面核验优先使用宿主内置浏览器，严禁操控或干扰用户日常系统浏览器窗口；"
            "若内置浏览器不可用或报错，直接降级启动独立临时用户目录（--user-data-dir=/tmp/...）的无头浏览器"
            "（如 Chrome --headless=new / CDP / Playwright）完成页面加载、网络状态、控制台校验与截图落盘"
            "（保存到工作区 .ui-audit/），不得仅因内置浏览器不可用而直接放弃验证。"
        )
    clean_scope_note = parallel_scope_note.strip() if isinstance(parallel_scope_note, str) else ''
    if clean_scope_note:
        parts.append(
            "同目录并行文件边界纪律：\n"
            f"{clean_scope_note}\n"
            "请仅修改本单声明 scope 范围内的文件与对应局部单测，严禁越界触碰其他并行分片或共享入口文件，"
            "严禁在并发阶段执行全局打包、全量测试或重启共享服务。"
        )
    norm_verify = normalize_verify_mode(verify_mode)
    if norm_verify and not is_coordinator:
        verify_contracts = {
            'none': '本单验证档位【免测 L0】：仅做静态/语法检查，严禁执行全量测试套件、打包或部署。',
            'targeted': (
                '本单验证档位【精准局部快测 L1】：仅运行本次改动直接相关的定向单元测试或新增回归用例'
                '（若仓库提供增量快测入口如 make test-changed 或单文件测试参数，优先使用）；'
                '严禁在当前中间开发、返修循环或简单小修中执行全量测试套件、打包、签名或重型部署。全量回归留待最终收口前统一执行一次。'
            ),
            'full': '本单验证档位【全量回归 L2】：当前为交付/收口前完整验证，请执行完整回归测试套件并汇报客观的通过/跳过/失败统计。',
        }
        if action == 'ops' or base_role_id(role_spec.get('id') or '') == 'operator':
            verify_contracts['none'] = '本单验证档位【免测 L0】：免执行代码测试套件、打包或部署；仍按本单任务要求完成运维、只读核查或浏览器实测。'
        parts.append(verify_contracts[norm_verify])
    if not is_coordinator:
        if action == 'ops':
            parts.append(_OPS_COMPACT_OUTPUT_RULE)
        if action == 'ops' or base_role_id(role_spec.get('id') or '') == 'qa':
            parts.append(_LOG_TO_FILE_BATCH_RULE)
        if action == 'code' and norm_verify != 'full':
            parts.append(_CODE_TARGETED_VERIFY_RULE)
    interactive_binding = (
        archive_mode == 'coordinator_write' and supports_interactive_archive_binding(role_spec.get('host'), effective_harness)
    )
    if interactive_binding and is_tiered_coord:
        parts.append(
            '协同执行约束：默认 direct，不进外部多阶段工作流，禁无关问卷及 sleep 等待。'
            '用户要求研发工作流或策略要求建档/命名时，允许按策略选型、确认命名与建档。'
            '未绑定顶层任务按档案插件明确要求一次性确认绑定。'
        )
    elif interactive_binding:
        workflow_note = (
            "用户未明确要求进入研发工作流时，按独立直通执行（direct / 不进入外部多阶段交付工作流），"
            "不要发起无关的开场问卷或调用 sleep 阻塞等待。"
            "用户明确要求使用研发工作流，或工作流策略针对本轮用户请求要求建档或命名确认时，"
            "允许按工作流策略完成选型、命名确认和建档，再统筹推进。"
        ) if is_coordinator else (
            "如收到外部多阶段交付工作流选型提示，一律按独立直通执行（direct / 不进入外部多阶段交付工作流）处理，"
            "严禁发起工作流选型或无关的开场问卷、严禁调用 sleep 阻塞等待。"
        )
        parts.append(
            "协同执行约束：你当前由 Tower 多模型编排器作为主控角色自动驱动。"
            + workflow_note
            + "但若问题档案插件针对当前尚未绑定的顶层任务明确请求一次问题档案绑定确认，允许完成该次一次性绑定确认后再继续统筹执行。"
        )
    else:
        if archive_mode == 'skip_context':
            archive_note = "问题档案上下文由档案插件自动静默管理（当前角色为 skip_context，自动跳过问题档案注入，无需也不要自行绑定或写入档案）。"
        elif archive_mode == 'read_only':
            archive_note = "问题档案上下文由档案插件自动静默管理（当前角色为 read_only，自动只读继承主控会话问题档案，无需也不要弹窗绑定或独立写回档案；archive_mode=read_only 仅限制问题档案，绝不禁止按授权编辑工作区代码）。"
        elif archive_mode == 'slot_write':
            archive_note = "问题档案上下文由档案插件自动静默管理（当前角色为 slot_write，由系统按槽位静默维护，无需弹窗确认）。"
        else:
            archive_note = "问题档案上下文由档案插件自动静默管理（当前为非交互 CLI 通道，严禁弹窗或等待人工确认）。"
        execution_note = (
            "协同执行约束：本步由 Tower 编排。外部路由一律 direct，禁工作流选型、开场问卷、弹窗、"
            "request_user_input_async 和 sleep 等待。"
            if is_tiered_coord else
            "协同执行约束：你当前由 Tower 多模型编排器自动驱动，并非人工新开会话入口。"
            "如收到任何外部插件或钩子的会话路由/工作流选型提示，一律按独立直通执行（direct / 不进入外部工作流）处理，"
            "严禁发起工作流选型或开场问卷（如询问“进入哪种工作流”）、严禁弹窗或调用 request_user_input_async、严禁 sleep 阻塞等待人工响应。"
        )
        parts.append(execution_note + archive_note + (
            '' if is_tiered_coord else "请直接聚焦本轮分工职责完成检查/实现并给出明确结论。"
        ))
    if roster_lines:
        parts.append("当前编队成员名册：\n" + '\n'.join(roster_lines))
    if delta_block:
        parts.append("自你上次发言以来的共享上下文增量（所有角色共享同一本地工作区目录，可直接按路径读取最新文件）：\n" + delta_block)

    if clean_upstream:
        parts.append(clean_upstream)

    if is_first_line and not is_independent_single_agent_entry(team_config, role_spec['id']):
        researcher = next((r for r in downward_roles if r['id'] == '1-2'), None) or next(
            (r for r in downward_roles if r['id'] == 'researcher'), None,
        ) or next(
            (r for r in downward_roles if r.get('level') == '1-2'), None,
        )
        light_m = researcher['mention'] if researcher else '1-2'
        senior = next((r for r in downward_roles if r['id'] == '2-1'), None) or next(
            (r for r in downward_roles if r.get('level') == '2-1'), None,
        ) or next(
            (r for r in downward_roles if r.get('permission_mode') == 'write'), None,
        )
        senior_m = senior['mention'] if senior else '2-1'
        coord = next((r for r in roles if r['id'] == coord_id), None)
        coord_m = coord['mention'] if coord else coord_id
        first_line_protocol = (
            '一线首接协议：'
            f'快通道闭环：已知事实/1–2 条只读轻查直接答零派单；长日志/外部会话/跨仓查证派 @{light_m}（mode="research" 只读或 mode="ops" 取证，可并发）；'
            f'纯文档/样式/文案/纯单测派 @{light_m}（mode="code"）；根因唯一、单模块 ≤2–3 源码文件的局部小修可直改，或派 @{senior_m} 单路编码'
            '（标 slice/scope，单片禁塞 >2–3 大核源码，省略 effort 默认 medium，返工/高危附 effort_reason 升 high）；写入后热步定向自测收口。'
            '禁止自行出 <tower-spec>、抛改造方案选项或启动超限编码。'
        )
        if allow_escalation and allow_delegation and coord:
            first_line_protocol += (
                f'方案与大改必升 @{coord_m}：新方案、机制/状态机/策略/协议/高敏核心变更、跨模块或需 ≥2 路并行编码、'
                '复盘定治理路线、终验暴露系统性缺陷。最多 1 步只读摸底，带齐事实/路径/边界末尾单发 '
                f'`<tower-delegate to="{coord_m}" escalate="true">...</tower-delegate>` 一次交棒'
                '（仅用户明确要求先审方案或永久不可逆风险时附 confirm_design="true" 与 escalation_reason="..."；常规任务勿令用户确认）。'
                f'凡需靠{ARCHITECT_PATCH_SMELLS}掩盖根因，即便仅改 1–2 文件也须升 @{coord_m}。'
            )
        elif not allow_escalation:
            first_line_protocol += f'本轮禁止向架构总控 @{coord_m} 升级交棒或直接派单；遇到超界任务说明阻塞。'
        parts.append(first_line_protocol)

    if is_first_line and is_independent_single_agent_entry(team_config, role_spec['id']):
        coord = next((r for r in roles if r['id'] == coord_id), None)
        parts.append(_COMPACT_FRONTLINE_BOUNDARY_RULE)
        if coord and allow_escalation and allow_delegation:
            parts.append(f'复杂任务带齐一手证据与边界，单发 <tower-delegate to="{coord["mention"]}" escalate="true">升级交接</tower-delegate>（仅用户明确要求先审方案或永久不可逆风险时附 confirm_design="true" 与 escalation_reason="..."；常规任务勿令用户确认）。')
        elif not allow_escalation:
            parts.append('本轮禁止升级交棒；超界说明阻塞。')

    if is_coordinator:
        operator = active_operator_role(team_config)
        if operator and role_spec['id'] not in _OPERATOR_ROLE_IDS:
            mention = operator['mention']
            if turn_read_only:
                parts.append('编队主控禁止直接调用浏览器工具。')
            elif is_tiered_coord:
                parts.append(
                    f'编队主控禁止直接调用浏览器工具，请派 `<tower-delegate to="{mention}">浏览器操作任务</tower-delegate>`。'
                )
            else:
                parts.append(
                    '编队主控禁止直接调用浏览器工具。Tower 会在工具执行前硬拦截。'
                    f'需要操作浏览器时，使用 `<tower-delegate to="{mention}">浏览器操作任务</tower-delegate>`'
                    f' 委派给 @{mention}。'
                )

    if is_coordinator:
        entry_review_id = entry_id if entry_id != coord_id else '2-2'
        entry_review = next((r for r in other_roles if r['id'] == entry_review_id), None)
        if is_architect and entry_review is not None:
            review_target_hint = f'（显式审查派 @{entry_review["mention"]} mode="review"）'
        elif entry_review is not None:
            review_target_hint = f'（如用户明确要求审查，优先 `<tower-delegate to="{entry_review["mention"]}" mode="review">`）'
        else:
            rev_role = next((r for r in downward_roles if r['id'] in {'reviewer', 'code-reviewer'}), None)
            review_target_hint = (
                f'（如用户明确要求审查，派 @{rev_role["mention"]} mode="review"）'
                if rev_role else '（如用户明确要求审查，派独立只读审查 mode="review"）'
            )
        parts.append(
            '编码验收与后台审查红线：'
            + ('常规定向自测后收口，' if is_tiered_coord else '常规改动由编码角色编写并跑通定向自测即可直接收口，')
            + '除非用户明确要求代码审查，否则结单前无需派发同步审查'
            f'{review_target_hint}；'
            + (
                '大改或高敏代码通过测试后，系统自动触发非阻塞后台异构 diff 审查，仅报实锤 P0/P1。'
                if is_tiered_coord else
                '大改或高敏源码改动在功能测试通过后，系统自动触发非阻塞后台异构 diff 审查（仅在发现实锤 P0/P1 缺陷时提醒用户），主控无需为常规审查阻塞结单。'
            )
            + (
                '显式过审后，仅微调纯测试/文档且全绿即收口。禁自审代码，禁 1 对 1 拆冷审；已定位缺陷/竞态一次修复，禁零改动重跑只读测试。'
                if is_tiered_coord else
                '若已触发显式审查且过审，后续仅微调纯测试/文档且全绿直接收口；写过代码禁自审，禁 1 对 1 拆冷审。已定位缺陷/竞态一次修复，禁零改动重跑只读测试。'
            )
            + (
                '独立入口自行完成授权改码与定向自测；浏览器、真机、安装部署仍交专职凭回执收口。'
                if is_first_line and is_independent_single_agent_entry(team_config, role_spec['id']) else
                '禁止主控代跑终验取证（含浏览器、回测）。安装/部署/浏览器/真机须派专职，凭原始回执（含 .ui-audit/ 截图）收口。'
                if is_tiered_coord else
                '禁止主控代跑终验取证：严禁主控亲自代跑浏览器或回测脚本后直接写进结单总结，'
                '安装/部署/浏览器/真机须派专职角色凭原始回执（含 .ui-audit/ 截图）收口。'
            )
        )
    if (allow_probe and is_coordinator and team_config.get('mode') == 'dynamic'
            and allow_delegation
            and (role_spec.get('can_delegate') or is_independent_single_agent_entry(team_config, role_spec['id']))
            and not expect_verdict
            and action != 'review' and not role_spec.get('review_gate')):
        if is_tiered_coord:
            parts.append(
            '探针默认 180 秒、上限 300 秒。仅白名单单行只读命令，禁 Worktree 主仓路径、同发派单/裁决。'
                '`<tower-probe interval="30" timeout="180" cmd_timeout="20" expect="exit0|nonempty|change">命令</tower-probe>`'
            '（expect 单选，change 可加 baseline）。也可用 waiting + progress。'
            )
        else:
            parts.append(
                '预计 3 分钟内完成的工作可用回合内探针，默认 180 秒，上限 300 秒。'
                '等待探针请用单行白名单只读命令，可用 |、&&、||、2>&1 和 >/dev/null。'
                '禁用 ;、$(...)、写操作和 Worktree 主仓路径，探针勿与委派或裁决同发。'
                '`<tower-probe interval="30" timeout="180" cmd_timeout="20" expect="exit0|nonempty|change" label="说明">只读命令</tower-probe>`'
                '（expect 选一项，change 可加 baseline）。'
                '例如 `<tower-probe>test -f state.json && jq -e \'.done\' state.json</tower-probe>`。'
                '也可用 waiting + progress 回报外部状态。'
            )
    if allow_delegation and downward_roles:
        valid_mentions = ', '.join(f"@{r['mention']}" for r in downward_roles)
        extra_hints = ''
        if is_coordinator:
            other_by_id = {r['id']: r for r in downward_roles}
            light_role = next((r for r in downward_roles if r.get('level') == '1-2' and r.get('permission_mode') == 'write'), None)
            coder_role = other_by_id.get('coder') or next(
                (r for r in downward_roles if r.get('permission_mode') == 'write'
                 and (r['id'] != entry_id or entry_id == coord_id)), None,
            )
            coder_mention = coder_role['mention'] if coder_role else 'coder'
            ops_role = other_by_id.get('ops')
            ops_hint = f'@{ops_role["mention"]} 默认 effort="medium"，深层排障才用 "high"。' if ops_role else ''
            light_order = (
                f'@{light_role["mention"]}（mode="code"）附 level="1-2" verify="targeted"'
                if light_role else f'`<tower-delegate to="{coder_mention}" verify="targeted">`'
            )
            fast_track = '' if is_first_line else (
                f'Fast-Track：已知事实零派单；小修直派 {light_order}，跳冗余调研/审查。'
            )
            extra_hints = fast_track + ops_hint
        else:
            coder_role = next((r for r in downward_roles if r.get('permission_mode') == 'write'), None)
            coder_mention = coder_role['mention'] if coder_role else downward_roles[0]['mention']
        spec_hint = '' if is_tiered_coord else '多文件编码先出 <tower-spec> 按里程碑推进。'
        delegation_notes = (
            'effort(low≈1-2m/medium≈3-4m/high≈9m)省略默认 medium，返工/高危/大改或附 effort_reason 升 high；非桌面加 fallback="cli"，同角色复用。'
            'slice/scope 零重叠并发，同批轻重一致防木桶，依赖标 parallel="false"。禁宿主子 Agent/Task。'
            if is_tiered_coord else
            'effort（low≈1-2m / medium≈3-4m / high≈9m）日常省略默认 medium，仅返工/核心高危/跨多文件大改或附 effort_reason 才升 high；仅无需桌面/登录态加 fallback="cli"；同角色默认持续复用原会话共享上下文与热缓存。'
            '零重叠切片标 slice/scope 自动并发（只读/非写验证可同回复并发），同批并行分片保持轻重一致防木桶干等（避免 high 重片与轻片混批），有依赖/入口重叠标 parallel="false"。'
            '调研、编码、审查与取证一律用 `<tower-delegate>` 派给名册内角色；严禁用宿主自带的子 Agent、Task 或并行子任务工具代替派单'
            '（它们不走编队职级、调研路由与额度降级，也不进台账）。'
        )
        delegation_heading = (
            '主控拆解与委派协议：按名册拆单，前置验收命令，达标直交勿附标签。\n'
            if is_tiered_coord else
            f'主控拆解与委派协议（意图翻译官，可选：{valid_mentions}）：将目标译为可执行工单并前置验收命令；达标直接交付，勿附控制标签。\n'
        )
        mode_verify_line = (
            'mode="research" 仅静态只读（待证问题/停止条件/锚点），脚本/探接口/复现派 mode="ops"（禁改码）；'
            'verify：targeted(默认)/full(全量)/none(纯文档)。'
            if is_tiered_coord else
            'mode="research" 仅静态只读（待证问题/停止条件/锚点），跑脚本/探接口/无头复现派 mode="ops"（禁改源码）；'
            'verify="targeted"（改码/集中返修默认）、verify="full"（收口全量）、verify="none"（纯文档）。'
        )
        parts.append(
            delegation_heading
            + f'`<tower-delegate to="{coder_mention}" verify="targeted" mode="research|plan|code|ops|review" '
            'level="1-2|2-1|2-2|3-1" effort="low|medium|high" id="step2" depends_on="step1" scope="路径1,路径2" parallel="false" fallback="cli">任务与验收命令</tower-delegate>`（可选 verify_cmd="验收命令"，多条用 ;; 分隔）\n'
            + mode_verify_line
            + spec_hint
            + delegation_notes
            + extra_hints
        )
    if is_coordinator and role_spec['id'] == coordinator_role_id(team_config) and resolve_execution_steward_role(team_config, role_spec['id']):
        parts.append('契约与验收命令锁定后由引擎默认交执行领班合龙集成验收与收口；越界/连续失败/P0-P1 回升。')
    if is_coordinator and not design_confirm_mode:
        parts.append(
            '方案确认：无改动指令的提问/讨论先答，禁派单改码部署。'
            '已授权任务自主直推验收，常规选型/重启/权限刷新/拉包禁二次确认。'
            '仅明令先审、登录/扫码/解锁/审批等人工前提或超授权永久不可逆破坏时，附 `<tower-design-confirm/>` 暂停一次。'
        )
    if expect_verdict:
        parts.append(
            "评审门禁协议：请在完成核查后，必须在回复最末尾附上结构化结论标签（二选一，不可省略）：\n"
            "- 若质量达标可通过：`<tower-verdict status=\"PASS\">简要通过说明</tower-verdict>`\n"
            "- 若存在必须修复的实质缺陷需打回上一棒返修：`<tower-verdict status=\"REVISE\">逐条列出必须修复的具体问题与位置</tower-verdict>`"
        )
    elif not is_coordinator:
        parts.append(
            "步骤状态标记：推荐在回复末尾单独一行直接输出 `<tower-step-status>ok</tower-step-status>`、"
            "`<tower-step-status>failed</tower-step-status>` 或 `<tower-step-status>blocked</tower-step-status>`"
            "（实际输出时不要用反引号包裹，分别表示已完成且验证通过、执行失败或需要介入的外部阻塞）。"
            '外部异步任务仍在运行或排队时使用 `<tower-step-status progress="...">waiting</tower-step-status>`。'
            "progress 填写实际观察到的任务状态、累计步数或完成数量，省略巡检时间、轮次和等待时长。"
        )

    if is_architect:
        entry = next((r for r in downward_roles if r['id'] == entry_id), None)
        light_role = next((r for r in downward_roles if r['id'] == '1-2'), None) or next(
            (r for r in downward_roles if r['id'] == 'researcher'), None,
        ) or next(
            (r for r in downward_roles if r.get('level') == '1-2' and r['id'] != entry_id), None,
        )
        senior_role = next((r for r in downward_roles if r['id'] == '2-1'), None) or next(
            (r for r in downward_roles if r.get('level') == '2-1' and r['id'] != entry_id), None,
        ) or next(
            (r for r in downward_roles if r.get('permission_mode') == 'write' and r['id'] != entry_id), None,
        )
        light_m = light_role['mention'] if light_role else '1-2'
        senior_m = senior_role['mention'] if senior_role else '2-1'
        entry_m = entry['mention'] if entry else ''
        handoff = f'收到 @{entry_m} 升级交棒或点名后' if entry else '直接接单后'
        entry_scope = (
            f'@{entry_m} 按授权负责独立实现与自测；高阶亲看必要一手源码定盘，不转包主方案。'
            if entry else ''
        )
        parts.append(
            f'架构总控协议：{handoff}复用证据禁重扫，缺证派 @{light_m} mode="research" 分片查证。'
            + entry_scope + ARCHITECT_ANTI_PATCH_REDLINES
            + _ARCHITECT_PROPOSAL_STEPS
            + '多文件先写 <tower-spec>（含文件边界、验收命令，优先用 JSON 或明确分段列出），首段写本质、不变量与根治机制或例外取舍。'
            '>12 文件或 ≥3 阶段先验 Milestone 1 再开下阶段。'
            f'均衡并发派 @{senior_m} 编码分片（标 slice/scope，单片 ≤2–3 大核源码，默认 medium、同批轻重一致）；'
            f'测试/UI微调/单模块小改与常规 ops 交 @{light_m}（mode="code"/"ops"，medium）。禁将常规 ops 派 @{senior_m}。'
        )

    async_wait_enabled = (
        supports_async_wait(role_spec.get('host'), effective_harness)
        if allow_async_wait is None else bool(allow_async_wait)
    )
    if async_wait_enabled:
        parts.append(
            "后台等待协议：本角色已启动且 3 分钟内返回的宿主后台命令/子代理可用 `<tower-wait>事项</tower-wait>`，"
            "禁同发委派/裁决。合回、部署、定时及守望回调须结束本轮接收。收到即续办，交付无标签。"
            if is_tiered_coord else
            "后台等待协议仅用于预计 3 分钟内完成的已启动后台命令或子代理回执，"
            "严禁用于等待主干合回/部署自动回调或 Tower 定时/守望唤醒（此类回调须直接结束本轮释放会话才能送达）。"
            "使用此协议时，"
            "在回复末尾仅附一个 `<tower-wait>简要说明正在等待什么</tower-wait>`。"
            "等待标签不得与 `<tower-delegate>` 或 `<tower-verdict>` 同用。"
            "收到回执后继续当前任务。直接向用户交付时不附任何控制标签。"
        )
    else:
        parts.append(
            "当前执行通道不支持宿主后台等待标签，严禁输出 `<tower-wait>`。"
            "外部长任务使用 tower-schedule watch。执行角色注册后将 job_id、外部任务 ID 和当前状态回传主控。"
        )

    if operator_research_note:
        parts.append(operator_research_note)
    header = TEAM_CONTEXT_OPEN + '\n\n'.join(parts) + TEAM_CONTEXT_CLOSE
    instruction = instruction_text.strip()
    if has_ledger:
        latest_user_instruction = (latest_user_instruction or '').strip()
        if latest_user_instruction and latest_user_instruction != instruction:
            instruction = f'{latest_user_instruction}\n\n当前编排步骤：\n{instruction}'
        instruction = '【当轮最新用户指令（当轮子任务）】\n' + instruction
    return header + instruction, (unseen[-1]['seq'] if unseen else cursor_seq)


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
    delta_text = _summarize_delta_entries(unseen, exclude_role_id=base_role_id(matched_role_id))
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
