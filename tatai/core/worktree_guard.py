"""Validate isolated tool paths and defer production deployment to the main checkout."""

import json
import os
import re
import shlex
import sys

WORKTREE_CONTEXT_MARKER = '<tower-worktree-context>'
WORKTREE_CONTEXT_INTRO = '本会话在 Tower Git Worktree 隔离目录 '
WORKTREE_STATUS_MARKER = '<tower-worktree-status>'
WORKTREE_STATUS_END = '</tower-worktree-status>'
DEPLOY_HANDOFF_TAG = 'tower-deploy-after-merge'
POST_DEPLOY_VERIFY_TAG = 'tower-post-deploy-verify'
MERGE_HANDOFF_TAG = 'tower-merge-to-main'
CANCEL_DEPLOY_CALLBACK_TAG = 'tower-cancel-deploy-callback'
POST_DEPLOY_REPORT_TAG = 'tower-post-deploy-report'
LEGACY_DEPLOY_HANDOFF_GUIDANCE = (
    '若用户本轮明确要求部署、发布或安装，在完成隔离区修改与验证后，'
    f'请在最终回复末尾单独一行附上 <{DEPLOY_HANDOFF_TAG}>部署要求摘要</{DEPLOY_HANDOFF_TAG}>。'
    '使用实际部署目标和要求替换摘要，未获授权时不要添加这个标签。'
)
_PREVIOUS_DEPLOY_HANDOFF_GUIDANCE = LEGACY_DEPLOY_HANDOFF_GUIDANCE + (
    '摘要仅写主干部署与基础健康核验。长耗时评测、业务验收与多轮迭代留给原隔离会话。'
    '若发布完成后需唤醒本隔离会话继续验收或迭代，请改用 '
    f'<{DEPLOY_HANDOFF_TAG} continue="true">部署要求摘要</{DEPLOY_HANDOFF_TAG}>。'
)
_REPO_DEPLOY_RESTRICTION = (
    '严禁在隔离区内直接覆盖安装本机应用、发包或部署线上服务，'
    '适用范围为使用当前隔离副本中的源码、配置或构建产物的操作。'
)
_EXTERNAL_PLATFORM_GUIDANCE = (
    '不依赖当前代码仓合回的独立外部平台操作（如数据平台建表、同步、看板、配置、实验、工单、文档），'
    '经用户本轮明确授权后可在当前会话直接执行，无需合回主干，也不要添加部署交接标签。'
)
_REPO_DEPLOY_HANDOFF = (
    '若用户本轮明确要求基于当前代码仓部署、发包或覆盖安装，在完成隔离区修改与验证后，'
    f'请在最终回复末尾单独一行附上 <{DEPLOY_HANDOFF_TAG}>部署要求摘要</{DEPLOY_HANDOFF_TAG}>。'
    '使用实际部署目标和要求替换摘要，未获授权时不要添加这个标签。'
)
_PREVIOUS_REPO_DEPLOY_HANDOFF_GUIDANCE = _REPO_DEPLOY_HANDOFF + (
    '摘要仅写主干部署与基础健康核验。长耗时评测、业务验收与多轮迭代留给原隔离会话。'
    '若发布完成后需唤醒本隔离会话继续验收或迭代，请改用 '
    f'<{DEPLOY_HANDOFF_TAG} continue="true">部署要求摘要</{DEPLOY_HANDOFF_TAG}>。'
)
_PREVIOUS_CONTEXT_DEPLOY_HANDOFF_GUIDANCE = _REPO_DEPLOY_HANDOFF + (
    '交接时只需简述隔离区验证，标签摘要仅写主干部署与基础健康核验。部署提交后仍在等待结果，请勿宣称已上线。'
    'Tower 会在主干部署结束并取得真实回执后自动唤醒本会话，由你输出最终验收回复。'
    '若部署后还需继续评测或迭代，请改用 '
    f'<{DEPLOY_HANDOFF_TAG} continue="true">部署要求摘要</{DEPLOY_HANDOFF_TAG}>。'
)
WORKTREE_DEPLOY_INTRO = '当前会话在 Tower 托管的 Worktree 中。只能在隔离目录开发和验证。'
_PREVIOUS_WORKTREE_DEPLOY_NOTICE = WORKTREE_DEPLOY_INTRO + (
    '严禁在隔离副本直接覆盖安装、发布或生产部署。请先完成本轮并合回主干，'
    '部署由 Tower 在合回后基于主仓目录接力。'
)
_PREVIOUS_REPO_WORKTREE_DEPLOY_NOTICE = WORKTREE_DEPLOY_INTRO + _REPO_DEPLOY_RESTRICTION + (
    '请先完成本轮并合回主干，部署由 Tower 在合回后基于主仓目录接力。'
) + _EXTERNAL_PLATFORM_GUIDANCE
_PREVIOUS_AUTO_DEPLOY_HANDOFF_GUIDANCE = (
    '本会话已开启「合回后自动部署」。本轮产生实际代码改动且用户未明确要求暂不部署时，'
    '完成隔离区修改与验证后，无需询问是否部署，请在最终回复末尾单独一行附上 '
    f'<{DEPLOY_HANDOFF_TAG}>部署要求摘要</{DEPLOY_HANDOFF_TAG}>。'
    '仅写实际主干部署目标与基础健康核验。纯问答、调研或本轮无代码改动时，以及用户明确要求暂不部署时，不要添加这个标签。'
    '长耗时评测、业务验收与多轮迭代留给原隔离会话。若发布完成后需唤醒本隔离会话继续验收或迭代，请改用 '
    f'<{DEPLOY_HANDOFF_TAG} continue="true">部署要求摘要</{DEPLOY_HANDOFF_TAG}>。'
)
WORKTREE_DEPLOY_NOTICE = WORKTREE_DEPLOY_INTRO + _REPO_DEPLOY_RESTRICTION + (
    '需要合回或部署时，由 Tower 基于主仓目录接力执行。'
) + _EXTERNAL_PLATFORM_GUIDANCE
_HOLD_DELIVERY_GUIDANCE = (
    '结合对话上下文自主决定本轮是否交付。纯问答、调研、Demo 预览、未验收、等待用户确认或用户要求暂缓时，'
    '请省略所有交接标签，改动会暂留隔离分支。每轮最多输出一种交接标签。'
)
_MERGE_DELIVERY_GUIDANCE = (
    '代码已完成并验证、适合合回但暂不部署时，在最终回复末尾单独一行附上 '
    f'<{MERGE_HANDOFF_TAG} />，Tower 仅合回主干。'
)
_LEGACY_DEPLOY_DELIVERY_DETAILS = (
    '标签摘要仅写主干部署目标与基础健康核验。若部署后仍需唤醒原隔离会话继续验收或迭代，请改用 '
    f'<{DEPLOY_HANDOFF_TAG} continue="true">部署要求摘要</{DEPLOY_HANDOFF_TAG}>。'
)
_PREVIOUS_AUTONOMOUS_MERGE_HANDOFF_GUIDANCE = (
    '本会话已授权你自主决定何时合回主干，自动部署已关闭。'
    + _HOLD_DELIVERY_GUIDANCE + _MERGE_DELIVERY_GUIDANCE + _REPO_DEPLOY_HANDOFF + _LEGACY_DEPLOY_DELIVERY_DETAILS
)
_PREVIOUS_AUTONOMOUS_DEPLOY_HANDOFF_GUIDANCE = (
    '本会话已授权你自主决定何时合回主干与部署。'
    + _HOLD_DELIVERY_GUIDANCE + _MERGE_DELIVERY_GUIDANCE
    + '代码已完成并验证、符合用户意图且适合上线时，无需询问是否部署，在最终回复末尾单独一行附上 '
    f'<{DEPLOY_HANDOFF_TAG}>部署要求摘要</{DEPLOY_HANDOFF_TAG}>。'
    + _LEGACY_DEPLOY_DELIVERY_DETAILS
)
_DEPLOY_HANDOFF_DISPOSITION_GUIDANCE = (
    '上线对象是主干最新提交。隔离分支没有新改动且仅凭自动部署授权时，只有该提交尚未成功部署才会执行。'
    '若该提交已成功部署，请求会被拒绝并写明原因。重新部署同一提交须由用户明确下令。'
    'Tower 会告知每个部署交接标签的执行或拒绝结果。收到拒绝后不要等待部署回执。'
)
_APP_DISTRIBUTION_HANDOFF_GUIDANCE = (
    'App 内测分发（如 TestFlight 打包上传）同属基于当前代码仓的发包：完成隔离区修改与验证后，'
    '同样经部署交接标签交给 Tower 在合回后的主干执行，并在标签摘要写明发布目标（如「构建并上传 TestFlight 内测」）。'
    '不要让用户回主仓手动下令。项目规则文件（AGENTS.md、CLAUDE.md 等）中用户已给出的长期发布授权'
    '（如「改完自动发 TestFlight」）视同本轮明确授权；正式提审等仍按项目规则逐次确认。'
)
_PREVIOUS_MERGE_ONLY_HANDOFF_GUIDANCE = _PREVIOUS_AUTONOMOUS_MERGE_HANDOFF_GUIDANCE + _DEPLOY_HANDOFF_DISPOSITION_GUIDANCE
_PREVIOUS_AUTO_DISPOSITION_HANDOFF_GUIDANCE = (
    _PREVIOUS_AUTONOMOUS_DEPLOY_HANDOFF_GUIDANCE + _DEPLOY_HANDOFF_DISPOSITION_GUIDANCE
)
_DEPLOY_DELIVERY_DETAILS = _LEGACY_DEPLOY_DELIVERY_DETAILS + (
    f'可在部署标签正文附上 <{POST_DEPLOY_VERIFY_TAG}>JSON 步骤列表</{POST_DEPLOY_VERIFY_TAG}>，'
    '预设部署后只读验收链（最多6步，仅 ops/research/review）；全部通过默认收口，'
    'continue="true" 默认继续，可用 auto_close="true|false" 显式指定。'
)
MERGE_ONLY_HANDOFF_GUIDANCE = (
    _PREVIOUS_MERGE_ONLY_HANDOFF_GUIDANCE + _APP_DISTRIBUTION_HANDOFF_GUIDANCE
    + _DEPLOY_DELIVERY_DETAILS[len(_LEGACY_DEPLOY_DELIVERY_DETAILS):]
)
AUTO_DEPLOY_HANDOFF_GUIDANCE = (
    _PREVIOUS_AUTO_DISPOSITION_HANDOFF_GUIDANCE + _APP_DISTRIBUTION_HANDOFF_GUIDANCE
    + _DEPLOY_DELIVERY_DETAILS[len(_LEGACY_DEPLOY_DELIVERY_DETAILS):]
)
HOLD_ONLY_HANDOFF_GUIDANCE = (
    '本会话未开启自动合回。改动完成后留在隔离分支，由用户手动合并或在后续回合处理。'
    f'不要添加 <{MERGE_HANDOFF_TAG} /> 或部署交接标签。'
)
DEPLOY_HANDOFF_GUIDANCE = MERGE_ONLY_HANDOFF_GUIDANCE
_CONTEXT_DEPLOY_RECEIPT_GUIDANCE = (
    '交接时只需简述隔离区验证。部署提交后仍在等待结果，请勿宣称已上线。'
    'Tower 会在主干部署结束并取得真实回执后自动唤醒本会话，由你输出最终验收回复。'
)
_PREVIOUS_CONTEXT_AUTO_DEPLOY_HANDOFF_GUIDANCE = _PREVIOUS_AUTO_DEPLOY_HANDOFF_GUIDANCE + _CONTEXT_DEPLOY_RECEIPT_GUIDANCE
_CONTEXT_DEPLOY_HANDOFF_GUIDANCE = MERGE_ONLY_HANDOFF_GUIDANCE + _CONTEXT_DEPLOY_RECEIPT_GUIDANCE
_CONTEXT_AUTO_DEPLOY_HANDOFF_GUIDANCE = AUTO_DEPLOY_HANDOFF_GUIDANCE + _CONTEXT_DEPLOY_RECEIPT_GUIDANCE
WORKTREE_MERGE_ONLY_CONSTRAINT = WORKTREE_DEPLOY_NOTICE + MERGE_ONLY_HANDOFF_GUIDANCE
WORKTREE_DEPLOY_CONSTRAINT = WORKTREE_MERGE_ONLY_CONSTRAINT
WORKTREE_AUTO_DEPLOY_CONSTRAINT = WORKTREE_DEPLOY_NOTICE + AUTO_DEPLOY_HANDOFF_GUIDANCE
WORKTREE_HOLD_ONLY_CONSTRAINT = WORKTREE_DEPLOY_NOTICE + HOLD_ONLY_HANDOFF_GUIDANCE
WORKTREE_DEPLOY_NOTICES = (
    WORKTREE_DEPLOY_NOTICE, _PREVIOUS_REPO_WORKTREE_DEPLOY_NOTICE, _PREVIOUS_WORKTREE_DEPLOY_NOTICE,
)
DEPLOY_HANDOFF_GUIDANCES = (
    MERGE_ONLY_HANDOFF_GUIDANCE, AUTO_DEPLOY_HANDOFF_GUIDANCE, HOLD_ONLY_HANDOFF_GUIDANCE,
    _PREVIOUS_MERGE_ONLY_HANDOFF_GUIDANCE + _APP_DISTRIBUTION_HANDOFF_GUIDANCE,
    _PREVIOUS_AUTO_DISPOSITION_HANDOFF_GUIDANCE + _APP_DISTRIBUTION_HANDOFF_GUIDANCE,
    _PREVIOUS_MERGE_ONLY_HANDOFF_GUIDANCE + _CONTEXT_DEPLOY_RECEIPT_GUIDANCE,
    _PREVIOUS_AUTO_DISPOSITION_HANDOFF_GUIDANCE + _CONTEXT_DEPLOY_RECEIPT_GUIDANCE,
    _PREVIOUS_MERGE_ONLY_HANDOFF_GUIDANCE, _PREVIOUS_AUTO_DISPOSITION_HANDOFF_GUIDANCE,
    _PREVIOUS_AUTONOMOUS_MERGE_HANDOFF_GUIDANCE + _CONTEXT_DEPLOY_RECEIPT_GUIDANCE,
    _PREVIOUS_AUTONOMOUS_DEPLOY_HANDOFF_GUIDANCE + _CONTEXT_DEPLOY_RECEIPT_GUIDANCE,
    _PREVIOUS_AUTONOMOUS_MERGE_HANDOFF_GUIDANCE, _PREVIOUS_AUTONOMOUS_DEPLOY_HANDOFF_GUIDANCE,
    _PREVIOUS_CONTEXT_DEPLOY_HANDOFF_GUIDANCE, _PREVIOUS_CONTEXT_AUTO_DEPLOY_HANDOFF_GUIDANCE,
    _PREVIOUS_REPO_DEPLOY_HANDOFF_GUIDANCE, _PREVIOUS_AUTO_DEPLOY_HANDOFF_GUIDANCE,
    _PREVIOUS_DEPLOY_HANDOFF_GUIDANCE, LEGACY_DEPLOY_HANDOFF_GUIDANCE,
)
WORKTREE_DEPLOY_CONSTRAINTS = tuple(
    notice + guidance for notice in WORKTREE_DEPLOY_NOTICES for guidance in DEPLOY_HANDOFF_GUIDANCES
)

_HANDOFF_OPEN = re.compile(rf'<{DEPLOY_HANDOFF_TAG}(?=$|[^\w:-])', re.IGNORECASE)
_HANDOFF_ATTRIBUTE = re.compile(
    r"""(?P<name>[\w:-]+)[ \t]*=[ \t]*(?P<value>"[^"\r\n]*"|'[^'\r\n]*'|[^\s"'=<>\x60]+)"""
)
_HANDOFF_BLOCK = re.compile(
    rf'<{DEPLOY_HANDOFF_TAG}(?P<attrs>(?:[ \t]+{_HANDOFF_ATTRIBUTE.pattern})*)[ \t]*>'
    rf'(?P<summary>.*?)</{DEPLOY_HANDOFF_TAG}>',
    re.IGNORECASE | re.DOTALL,
)
_POST_DEPLOY_VERIFY_BLOCK = re.compile(
    rf'<{POST_DEPLOY_VERIFY_TAG}(?P<attrs>(?:[ \t]+{_HANDOFF_ATTRIBUTE.pattern})*)[ \t]*'
    rf'(?:/>(?P<empty>)|>(?P<payload>.*?)</{POST_DEPLOY_VERIFY_TAG}>)',
    re.IGNORECASE | re.DOTALL,
)
_POST_DEPLOY_VERIFY_MARKER = re.compile(
    rf'</?{POST_DEPLOY_VERIFY_TAG}(?=$|[^\w:-])', re.IGNORECASE,
)
_MERGE_HANDOFF_OPEN = re.compile(rf'<{MERGE_HANDOFF_TAG}(?=$|[^\w:-])', re.IGNORECASE)
_MERGE_HANDOFF_BLOCK = re.compile(
    rf'<{MERGE_HANDOFF_TAG}[ \t]*(?:/>|>(?P<summary>[^\r\n]*?)</{MERGE_HANDOFF_TAG}>)',
    re.IGNORECASE,
)
_CALLBACK_CANCEL_OPEN = re.compile(rf'<{CANCEL_DEPLOY_CALLBACK_TAG}(?=$|[^\w:-])', re.IGNORECASE)
_CALLBACK_CANCEL_BLOCK = re.compile(
    rf'<{CANCEL_DEPLOY_CALLBACK_TAG}(?P<attrs>(?:[ \t]+{_HANDOFF_ATTRIBUTE.pattern})*)[ \t]*'
    rf'(?:/>|>(?P<reason>.*?)</{CANCEL_DEPLOY_CALLBACK_TAG}>)',
    re.IGNORECASE | re.DOTALL,
)
_NON_PROSE = re.compile(
    r'^[ \t]{0,3}(?P<fence>(?P<fencechar>[\x60~])(?P=fencechar){2,})[^\n]*'
    r'(?:\n.*?(?:^[ \t]{0,3}(?P=fence)(?P=fencechar)*[ \t]*(?=\r?$)|\Z)|\Z)'
    r'|^[ \t]*>[^\n]*'
    r'|^(?: {4}|[ ]{0,3}\t)[^\n]*'
    r'|(?<!\x60)(?P<ticks>\x60+)(?!\x60)[^\n]*?(?<!\x60)(?P=ticks)(?!\x60)',
    re.MULTILINE | re.DOTALL,
)
_HANDOFF_EXAMPLE = re.compile(
    r'(?:示例|例如|样例|模板|\b(?:example|sample|template|placeholder)\b)[^。!?！？:：]{0,36}[:：]?\s*$'
    r'|(?:格式|\bformat\b)\s*[:：]\s*$',
    re.IGNORECASE,
)
_DEPLOY_ACTION = r'(?:部署|发布|发包|上线|(?:覆盖|重新)?安装|\b(?:re-?deploy|deploy|publish|release|reinstall|install|go live)\b)'
_ZH_DEPLOY_APPROVAL = (
    r'(?:(?:等(?:到)?|待)\s*)?(?:(?:我|用户|人工|负责人|你)\s*)?'
    r'(?:满意|确认|拍板|审批(?:通过)?|审阅(?:通过)?|看完|\breview\b)(?:了|完毕|完成|完|一下)?'
)
_EN_DEPLOY_APPROVAL = (
    r'(?:(?:manual|human|user|my|your|our|the)\s+)?'
    r'(?:approval|confirmation|sign[- ]?off|review|approved|confirmed|signed off|reviewed\b'
    r'|(?:i|we|you|(?:the )?(?:user|reviewer))\s+(?:approv(?:e|es)|confirms?|signs? off|reviews?)\b)'
)
_MANUAL_DEPLOY_GATE = re.compile(
    rf'{_ZH_DEPLOY_APPROVAL}(?:\s*(?:以后|之后|后)[,，\s]*(?:再|才)?|[,，\s]*(?:再|才))'
    rf'\s*(?:(?:会|能|可以|开始|直接|正式|帮我)\s*)*(?:{_DEPLOY_ACTION}|发(?=$|[,，。\s]))'
    rf'|先\s*(?:出|做|看|给我看|给我出|给我做)\s*(?:[一两]?(?:个|版|份))?\s*(?:demo(?![a-z0-9_-])|预览|演示)'
    rf'[^。！？!?]{{0,100}}?(?:再|才)\s*{_DEPLOY_ACTION}'
    rf'|\b(?:after|once|when|until|pending)\s+{_EN_DEPLOY_APPROVAL}\b[^.!?]{{0,80}}?{_DEPLOY_ACTION}'
    rf'|{_DEPLOY_ACTION}[^.!?]{{0,80}}?\b(?:after|once|when|until|pending)\s+{_EN_DEPLOY_APPROVAL}\b',
    re.IGNORECASE,
)
_DEPLOY_NEGATION = re.compile(
    rf'(?:不要|暂不|先不|不必|无需|不需要|不允许|拒绝|取消|禁止|严禁|不得|切勿|勿|别|仅讨论|只讨论)[ \t]*'
    # A Chinese list delimiter extends the negation to the next item within the same clause.
    rf'(?:[^、,，;；.。！？!?\r\n]+、)*[ \t]*'
    rf'(?:(?:实际|直接|自动|立即|先|再|执行|帮我|做|进行|本轮|这次|提交|合并|推送|或|及|和)[ \t]*)*'
    rf'(?:在(?:生产|线上|本机)[ \t]*)?{_DEPLOY_ACTION}'
    rf'|\b(?:do not|don[’\']t|never|no need to|hold off on|avoid|without|skip|no|not)\s+'
    rf'(?:actually\s+|automatically\s+|yet\s+)?(?:{_DEPLOY_ACTION}|deploying|deployments?|publishing|installation)\b'
    rf'|{_DEPLOY_ACTION}[\s，,]*(?:先不|先别|暂缓|暂停|暂不|等我确认|需要我确认)'
    r'|(?:不部署|不发布|不上线)(?:[，。！？\s;；]|$)',
    re.IGNORECASE,
)
_DEPLOY_DISCUSSION = re.compile(
    r'怎么|如何|为何|为什么|能否|能不能|可否|是否|假如|假设|如果|比如|例如|讨论|设计|[吗嘛](?:\s|$)|'
    r'部署时|发布时|上线时|安装时|部署会(?!话)|部署要|部署的|发布的'
    r'|\b(?:how|why|whether|what if|should (?:we|i)|if|when deploying|design|discuss|simulate|automate)\b',
    re.IGNORECASE,
)
_ZH_EXTERNAL_TARGET = (
    r'(?:数据(?:表|集|源|同步|看板)|宽表|底表|(?:同步|采集|清洗|离线|调度)任务|风神(?:看板)?|'
    r'(?:监控|指标)看板|仪表盘|大盘|报表|图表|指标|实验|白名单|开关|规则|告警|监控项|'
    r'工单|审批|表单|多维表格|知识库|wiki\b|群通知|卡片|日程|消息|文档)'
    r'(?!\s*(?:代码|源码|服务|应用|客户端|系统|后端|前端|组件|镜像|插件))'
)
_ZH_EXTERNAL_QUALIFIER = (
    r'(?:(?:这|那)(?:个|张|份|条|项|套|批|些)|该|本次|当前|新的?|最新的?|已有的?|现有的?|上述|'
    r'刚(?:建|配|创建|配置|更新)(?:好|完)?的|(?:我们|你们)的|[一两](?:个|张|份|条|项|套|批))'
)
_ZH_EXTERNAL_OBJECT = (
    rf'(?:{_ZH_EXTERNAL_QUALIFIER}\s*(?:(?!代码|源码|版本|应用|服务|并|然后)[\w-]){{0,24}}?)?'
    rf'{_ZH_EXTERNAL_TARGET}'
)
_EN_EXTERNAL_TARGET = (
    r'(?:dashboards?|tables?|datasets?|metrics?|charts?|sync(?: jobs?| tasks?)?|data pipelines?|'
    r'experiments?|whitelists?|flags?|alerts?|rules?|tickets?|forms?|wikis?|cards?|schedules?)\b'
    r'(?!\s+(?:code|services?|apps?|applications?|clients?|systems?|backends?|frontends?|plugins?)\b)'
)
_EN_EXTERNAL_OBJECT = (
    rf'(?:(?:the|an?|our|this|that|these|those|new|updated|existing)\s+)*'
    rf'(?:(?:data|sales|monitoring|metrics|analytics|reporting|feature)\s+)?{_EN_EXTERNAL_TARGET}'
)
_NON_DEPLOY_TARGET = re.compile(
    rf'^(?:{_ZH_EXTERNAL_OBJECT}|{_EN_EXTERNAL_OBJECT})'
    r'|'
    r'^(?:(?:部署|发布|上线|安装)\s*)?(?:脚本|流程|功能|方案|机制|策略|配置|能力|问题|并发|失败|故障|'
    r'按钮|权限|逻辑|命令|守卫|状态|窗口|文档|步骤|规范|说明|计划|包|记录|日志|测试|效果|验证|'
    r'后|前|成功|完成|是否|结果|由|需要|应由|将在|报告|通知|公告|文章|纪要)'
    r'|^(?:(?:the|an?|our|this)\s+)?(?:(?:deployment|release)\s+)?(?:scripts?|workflows?|pipelines?|failures?|issues?|errors?|'
    r'config(?:uration)?|docs?|documentation|instructions?|plans?|process(?:es)?|strategy|mechanism|'
    r'buttons?|permissions?|commands?|guards?|packages?|status|guides?|notes?|logs?|tests?|results?|'
    r'reports?|messages?|articles?|announcements?|documents?|nothing)\b',
    re.IGNORECASE,
)
_EXTERNAL_PLATFORM_OPERATION = re.compile(
    rf'(?:在|到|用|通过)\s*风神|建表|(?:创建|新建|配置|更新|修改|同步|提交|发布|上线)\s*'
    rf'{_ZH_EXTERNAL_OBJECT}'
    rf'|\b(?:create|add|update|configure|submit|schedule|run|publish|release)\s+{_EN_EXTERNAL_OBJECT}',
    re.IGNORECASE,
)
_REPO_DEPLOY_ANCHOR = re.compile(
    r'源码|代码|应用|客户端|服务|后端|前端|镜像|构建产物|安装包|版本|会话看板|'
    r'(?:到|至|在)\s*(?:生产|线上|预发|正式环境|测试环境|本机)|'
    r'\b(?:code|source|apps?|applications?|clients?|services?|builds?|binar(?:y|ies)|artifacts?|versions?)\b|'
    r'\b(?:to|in|on)\s+(?:the\s+)?(?:prod(?:uction)?|staging|live|test environment)\b',
    re.IGNORECASE,
)
_GENERIC_PUBLICATION_ACTIONS = {'发布', '上线', 'publish', 'release', 'go live'}
_ZH_DEPLOY_REQUEST = re.compile(
    r'^(?:(?:请|麻烦|帮我|给我|希望你|我希望你|直接|立即|现在|正式|顺便|继续|再次|再|也|先|执行|可以|开始|'
    r'(?:把|将)(?:它|(?:这个|当前|最新)(?:版本|应用|客户端|改动|代码))|'
    r'(?:(?:改完|修好)\s*)?(?:验证通过|测试通过)(?:以后|之后|后)|'
    r'(?:改完|修好|合并|合回(?:主干|主分支)?|完成)(?:以后|之后|后)|'
    r'(?:在|基于)主(?:干|分支)|(?:在)?本机)\s*)*'
    r'(?P<action>重新部署|部署|发布|发包|上线|覆盖安装|重新安装|安装)(?P<tail>.*)$',
)
_EN_DEPLOY_REQUEST = re.compile(
    r'^(?:(?:please|kindly|help me|can you|could you|go ahead(?: and)?|now|then|also|actually|'
    r'after (?:merging|tests pass|tests are green|the merge))\s+)*'
    r'(?P<action>re-?deploy|deploy|publish|release|reinstall|install|go live)\b(?P<tail>.*)$',
    re.IGNORECASE,
)
_APP_INSTALL_TARGET = re.compile(
    r'应用|客户端|桌面端|到(?:本机|手机)|\btower\b|\b(?:app|application|client|build)\b'
    r'|\.(?:app|dmg|pkg|apk)\b', re.IGNORECASE,
)
_DEPLOY_DISCUSSION_INTRO = re.compile(
    r'^\s*(?:(?:请|帮我|麻烦|先)\s*)*(?:设计|规划|讨论|排查|分析|解释|调研|梳理|修复|优化)'
    r'[^。！？!?\n]{0,48}(?:部署|发布|上线|安装)'
    r'|^\s*(?:(?:please|help me|can you)\s+)*(?:design|plan|discuss|investigate|troubleshoot|debug|'
    r'explain|analyze|review|fix)\b[^.!?\n]{0,100}\b(?:deploy\w*|release\w*|publish\w*|install\w*)\b',
    re.IGNORECASE,
)
_DEPLOY_SENTENCE_BOUNDARY = re.compile(r'([。！？!?\n;；]|(?<=\S)\.(?=\s|$))')
_ZH_POST_DEPLOY = re.compile(
    r'^(?:请|麻烦|等到?|等待|待|在|由|他|她|你|我们|集成发布器|发布器|Tower|这次|本轮|先|\s)*'
    r'(?:部署|发布|上线)(?:(?:到|至)(?:预发|测试|生产|线上|正式)(?:环境)?)?(?:'
    r'(?:完毕|完成|结束|成功|完)(?:了)?(?:以后|之后|后)?|(?:以后|之后|后)|[，,\s]*(?:然后|再))'
    r'(?:你|我们|请|麻烦|然后|再|由|回到原(?:隔离)?会话|[,，\s])*'
    r'(?:继续|接着|接手|开始|恢复)?\s*(?:把|将)?'
    r'(?:完成|跑|做|执行|处理|推进|跟进|验收|核验|评测|验证|迭代|回测|实测|测试|修复)',
    re.IGNORECASE,
)
_EN_CONTINUE_ACTION = (
    r'(?:continue|resume|carry on(?: with)?)\s+'
    r'(?:with\s+)?(?:\w+\s+){0,4}'
    r'(?:tests?|testing|validation|validating|verification|verifying|evaluation|evaluating|'
    r'acceptance|iteration|iterating|work|tasks?|implementation|fix(?:es|ing)?)\b'
)
_EN_DEPLOY_EVENT = (
    r'(?:(?:the\s+)?(?:deployment|release|rollout|publication)'
    r'(?:\s+(?:is\s+complete|completes?|finishes?|succeeds?|ends?))?'
    r'|(?:(?:it|this|the\s+(?:app|build|version))\s+(?:is\s+|has\s+been\s+))?(?:deployed|released|published))'
)
_EN_POST_DEPLOY = re.compile(
    rf'^(?:(?:please|kindly|(?:can|could|would) you)\s+)?'
    rf'(?:(?:after|once|when)\s+{_EN_DEPLOY_EVENT}[,\s]+(?:please\s+|you\s+)?{_EN_CONTINUE_ACTION}'
    rf'|{_EN_CONTINUE_ACTION}\s+(?:after|once|when)\s+{_EN_DEPLOY_EVENT})',
    re.IGNORECASE,
)


def _request_prose(prompt):
    # Preserve offsets and line boundaries so handoff text can be extracted from the original reply.
    return _NON_PROSE.sub(lambda match: re.sub(r'[^\r\n]', ' ', match[0]), prompt)


def worktree_deploy_declined(prompt):
    return isinstance(prompt, str) and bool(_DEPLOY_NEGATION.search(_request_prose(prompt).replace('**', '')))


def _worktree_deploy_prose(prompt):
    if not isinstance(prompt, str):
        return ''
    prose = _request_prose(prompt).replace('**', '').strip()
    if _DEPLOY_NEGATION.search(prose):
        return ''
    if _DEPLOY_DISCUSSION_INTRO.match(prose) and re.search(r'[:：]\s*\n|\n\s*(?:\d+[.)、]|[-*]\s)', prose):
        return ''
    return prose


def _deploy_sentences(prose):
    parts = _DEPLOY_SENTENCE_BOUNDARY.split(prose)
    previous_external = False
    for sentence, ending in zip(parts[::2], [*parts[1::2], '']):
        sentence = re.sub(r'^\s*(?:[-*]\s+|\d+[.)、]\s*)?', '', sentence).strip()
        if sentence:
            external = bool(_EXTERNAL_PLATFORM_OPERATION.search(sentence))
            yield sentence, ending, external or previous_external
            previous_external = external


def _post_deploy_continue_sentence(prose):
    for sentence, ending, external in _deploy_sentences(prose):
        if _DEPLOY_DISCUSSION.search(sentence) or _MANUAL_DEPLOY_GATE.search(sentence):
            continue
        if ending in ('?', '？') and not re.match(r'^(?:can|could|would) you\b', sentence, re.IGNORECASE):
            continue
        if external and not _REPO_DEPLOY_ANCHOR.search(sentence):
            continue
        if _ZH_POST_DEPLOY.match(sentence) or _EN_POST_DEPLOY.match(sentence):
            return sentence
    return ''


def detect_worktree_post_deploy_continue(prompt):
    """Recognize an explicit request to resume work once deployment finishes."""
    return bool(_post_deploy_continue_sentence(_worktree_deploy_prose(prompt)))


_APP_DISTRIBUTION_TARGET = r'(?:testflight|内测包|内测版)'
_APP_DISTRIBUTION_REQUEST = re.compile(
    rf'(?:发|上传|提交|打包|打(?!开|听|算|印|扰)|推送|送测)[^。！？!?\n]{{0,20}}?{_APP_DISTRIBUTION_TARGET}'
    rf'|{_APP_DISTRIBUTION_TARGET}[^。！？!?\n]{{0,12}}?(?:上传|发布|提交|分发)'
    rf'|\b(?:upload|ship|push|submit|send|publish|release|distribute)\b[^.!?\n]{{0,30}}?testflight',
    re.IGNORECASE,
)
_APP_DISTRIBUTION_NEGATION = re.compile(
    r'(?:不|别|勿|暂不|先不|不要|无需|不用|不必|\b(?:do not|don[’\']t|never|no need to|skip|without))\s*$',
    re.IGNORECASE,
)


def _app_distribution_request(sentence):
    """Recognize requests such as 「发 TestFlight」 that ship an App beta build."""
    return any(
        not _APP_DISTRIBUTION_NEGATION.search(sentence[max(0, match.start() - 12):match.start()])
        for match in _APP_DISTRIBUTION_REQUEST.finditer(sentence)
    )


def detect_worktree_deploy_intent(prompt):
    """Recognize explicit requests to execute deployment, publication, or app installation."""
    prose = _worktree_deploy_prose(prompt)
    continuation = _post_deploy_continue_sentence(prose)
    for sentence, _, external in _deploy_sentences(prose):
        if _DEPLOY_DISCUSSION.search(sentence) or _MANUAL_DEPLOY_GATE.search(sentence):
            continue
        clauses = re.split(
            r'[,，]|然后|并且|(?:并|后再|再)(?=\s*(?:重新部署|部署|发布|发包|上线|覆盖安装|安装))'
            r'|\b(?:and then|then|and)\b',
            sentence,
        )
        for clause in [sentence, *clauses]:
            clause = re.sub(r'^\s*(?:[-*]\s+|\d+[.)、]\s*)?', '', clause).strip()
            match = _ZH_DEPLOY_REQUEST.match(clause) or _EN_DEPLOY_REQUEST.match(clause)
            if not match:
                continue
            action, tail = match['action'].lower(), match['tail'].strip()
            if _NON_DEPLOY_TARGET.match(tail):
                continue
            if external and action in _GENERIC_PUBLICATION_ACTIONS and not _REPO_DEPLOY_ANCHOR.search(tail):
                continue
            if action in {'安装', 'install', 'reinstall'} and not _APP_INSTALL_TARGET.search(tail):
                continue
            return {'requested': True, 'deploy_summary': sentence.strip()[:1200],
                    'continue_after_deploy': bool(continuation)}
        if _app_distribution_request(sentence):
            return {'requested': True, 'deploy_summary': sentence.strip()[:1200],
                    'continue_after_deploy': bool(continuation)}
    if continuation:
        return {'requested': True, 'deploy_summary': continuation[:1200], 'continue_after_deploy': True}
    return {'requested': False}


def _handoff_openings(prose, pattern):
    return [
        item for item in pattern.finditer(prose)
        if not _HANDOFF_EXAMPLE.search(prose[:item.start()].rstrip().rsplit('\n', 1)[-1].strip())
    ]


def _normalize_post_deploy_verify(payload):
    """Validate a bounded read-only DAG; never silently drop invalid input."""
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('duplicate field')
            result[key] = value
        return result

    items = json.loads(payload, object_pairs_hook=unique_object)
    if not isinstance(items, list) or not 1 <= len(items) <= 6:
        raise ValueError('expected 1..6 steps')
    steps, ids = [], set()
    allowed = {'id', 'to', 'mode', 'brief', 'depends_on', 'effort'}
    for index, item in enumerate(items, 1):
        if not isinstance(item, dict) or set(item) - allowed:
            raise ValueError('unknown field or non-object step')
        step = dict(item)
        identifier = step.get('id', f'verify-{index}')
        if (not isinstance(identifier, str) or not identifier or len(identifier) > 64
                or any(char.isspace() for char in identifier) or identifier in ids):
            raise ValueError('invalid step id')
        ids.add(identifier)
        step['id'] = identifier
        if 'to' in step:
            if not isinstance(step['to'], str):
                raise ValueError('invalid target')
            step['to'] = step['to'].strip().lstrip('@')
            if not step['to'] or len(step['to']) > 64:
                raise ValueError('invalid target')
        mode = step.get('mode', 'ops')
        if not isinstance(mode, str) or mode not in {'ops', 'research', 'review'}:
            raise ValueError('invalid mode')
        step['mode'] = mode
        brief = step.get('brief')
        if not isinstance(brief, str) or not brief.strip() or len(brief) > 1200:
            raise ValueError('invalid brief')
        step['brief'] = brief.strip()
        dependencies = step.get('depends_on', [])
        if (not isinstance(dependencies, list)
                or any(not isinstance(dep, str) for dep in dependencies)):
            raise ValueError('invalid dependencies')
        step['depends_on'] = dependencies
        if 'effort' in step and (not isinstance(step['effort'], str)
                                or step['effort'] not in {'low', 'medium', 'high'}):
            raise ValueError('invalid effort')
        steps.append(step)
    for step in steps:
        if any(dep not in ids or dep == step['id'] for dep in step['depends_on']):
            raise ValueError('unknown or self dependency')
    resolved = set()
    while len(resolved) < len(steps):
        ready = {step['id'] for step in steps if step['id'] not in resolved
                 and set(step['depends_on']) <= resolved}
        if not ready:
            raise ValueError('cyclic dependencies')
        resolved.update(ready)
    return steps


def _deploy_handoff(text):
    """Read a standalone trailing handoff and explain rejected protocol declarations."""
    empty = {'summary': '', 'continue_after_deploy': False, 'post_verify': [],
             'post_verify_auto_close': False, 'post_verify_declared': False, 'explicit_disabled': False,
             'rejected_reason': '', 'warning': ''}
    if not isinstance(text, str) or WORKTREE_CONTEXT_MARKER in text:
        return empty, None
    prose = _request_prose(text)
    openings = _handoff_openings(prose, _HANDOFF_OPEN)
    if not openings:
        return empty, None

    def rejected(reason, detail):
        return {**empty, 'rejected_reason': reason, 'warning': f'发布交接未生效：{detail}'}, None

    if len(openings) != 1:
        return rejected('multiple_tags', '仅允许一处交接标签，且不能嵌套。')
    match = _HANDOFF_BLOCK.match(prose, openings[0].start())
    if not match:
        return rejected('invalid_tag', '交接标签未闭合或属性格式有误。')
    prefix = text[:match.start()]
    if text[match.end():].strip() or prefix.rsplit('\n', 1)[-1].strip():
        return rejected('not_trailing', '请将交接标签独立放在回复末尾。')
    start, end = match.span('summary')
    summary = text[start:end].strip()
    post_verify = []
    markers = list(_POST_DEPLOY_VERIFY_MARKER.finditer(summary))
    if markers:
        empty['post_verify_declared'] = True
        blocks = list(_POST_DEPLOY_VERIFY_BLOCK.finditer(summary))
        if (len(blocks) != 1 or len(markers) != (1 if blocks[0]['empty'] is not None else 2)):
            return rejected('invalid_post_verify', '后置验收链必须完整闭合且仅允许一处，不能嵌套。')
        block = blocks[0]
        try:
            attrs = list(_HANDOFF_ATTRIBUTE.finditer(block['attrs']))
            if len(attrs) > 1 or any(attr['name'].lower() != 'disabled' for attr in attrs):
                raise ValueError('invalid disabled attribute')
            disabled = attrs[0]['value'].strip("\"'").lower() if attrs else 'false'
            if disabled not in {'true', 'false', '1', '0', 'yes', 'no'}:
                raise ValueError('invalid disabled value')
            empty['explicit_disabled'] = disabled in {'true', '1', 'yes'}
            if empty['explicit_disabled']:
                if (block['payload'] or '').strip().lower() not in {'', 'none', 'off', '[]'}:
                    raise ValueError('disabled declaration contains steps')
            else:
                post_verify = _normalize_post_deploy_verify(block['payload'])
        except (ValueError, TypeError, RecursionError):
            return rejected('invalid_post_verify', '后置验收链 JSON 或只读步骤、依赖关系无效。')
        summary = (summary[:block.start()] + summary[block.end():]).strip()
    if summary.strip('<>[]{}\x60 ').lower() in {'', '...', '…', '部署要求摘要', '部署摘要', 'summary', 'deployment summary'}:
        return rejected('placeholder_summary', '请填写实际部署目标和要求。')
    continuations = [attr['value'].strip('"\x27').lower() for attr in _HANDOFF_ATTRIBUTE.finditer(match['attrs'])
                     if attr['name'].lower() == 'continue']
    if len(continuations) > 1:
        return rejected('duplicate_continue', 'continue 属性只能填写一次。')
    auto_close = [attr['value'].strip('"\x27').lower() for attr in _HANDOFF_ATTRIBUTE.finditer(match['attrs'])
                  if attr['name'].lower() == 'auto_close']
    if len(auto_close) > 1:
        return rejected('duplicate_auto_close', 'auto_close 属性只能填写一次。')
    if auto_close and auto_close[0] not in {'true', 'false', '1', '0', 'yes', 'no'}:
        return rejected('invalid_auto_close', 'auto_close 必须为布尔值。')
    continue_after_deploy = continuations in (['true'], ['1'], ['yes'])
    return {**empty, 'summary': summary[:1200], 'continue_after_deploy': continue_after_deploy,
            'post_verify': post_verify,
            'post_verify_auto_close': not empty['explicit_disabled'] and (auto_close[0] in {'true', '1', 'yes'} if auto_close
                                       else bool(post_verify) and not continue_after_deploy)}, match


def parse_worktree_deploy_handoff(text):
    return _deploy_handoff(text)[0]


def strip_trailing_worktree_deploy_handoff_tag(text):
    """Hide only a valid standalone trailing deployment control declaration."""
    _, match = _deploy_handoff(text)
    return text[:match.start()].rstrip() if match else text


def extract_worktree_deploy_handoff(text):
    return parse_worktree_deploy_handoff(text)['summary']


def strip_worktree_deploy_handoff_tag(text):
    if not isinstance(text, str):
        return text
    for match in reversed(list(_HANDOFF_BLOCK.finditer(_request_prose(text)))):
        text = text[:match.start()] + text[match.end():]
    return text.rstrip()


def _merge_handoff(text):
    empty = {'requested': False, 'summary': '', 'rejected_reason': '', 'warning': ''}
    if not isinstance(text, str) or WORKTREE_CONTEXT_MARKER in text:
        return empty, None
    prose = _request_prose(text)
    openings = _handoff_openings(prose, _MERGE_HANDOFF_OPEN)
    if not openings:
        return empty, None

    def rejected(reason, detail):
        return {**empty, 'rejected_reason': reason, 'warning': f'合回交接未生效：{detail}'}, None

    if len(openings) != 1:
        return rejected('multiple_tags', '仅允许一处合回标签，且不能嵌套。')
    start = openings[0].start()
    match = _MERGE_HANDOFF_BLOCK.match(text, start)
    prose_match = _MERGE_HANDOFF_BLOCK.match(prose, start)
    if not match or not prose_match or match.end() != prose_match.end():
        return rejected('invalid_tag', '合回标签未闭合或格式有误。')
    if text[match.end():].strip() or text[:start].rsplit('\n', 1)[-1].strip():
        return rejected('not_trailing', '请将合回标签单独放在回复末尾。')
    return {**empty, 'requested': True, 'summary': (match['summary'] or '').strip()[:1200]}, match


def parse_worktree_merge_handoff(text):
    return _merge_handoff(text)[0]


def strip_worktree_merge_handoff_tag(text):
    _, match = _merge_handoff(text)
    return text[:match.start()].rstrip() if match else text


def parse_worktree_delivery_decision(text):
    text = strip_worktree_deploy_callback_cancel(text)
    deploy = parse_worktree_deploy_handoff(text)
    merge = parse_worktree_merge_handoff(text)
    decision = {
        'action': 'hold', 'summary': '', 'continue_after_deploy': False,
        'post_verify': [], 'post_verify_auto_close': False,
        'rejected_reason': '', 'warning': '', 'deploy_parsed': deploy, 'merge_parsed': merge,
    }
    if (deploy['summary'] or deploy['rejected_reason']) and (merge['requested'] or merge['rejected_reason']):
        decision.update(rejected_reason='conflicting_tags', warning='交付交接未生效：不能同时输出合回标签与部署交接标签。')
    elif deploy['summary']:
        decision.update(action='deploy', summary=deploy['summary'], continue_after_deploy=deploy['continue_after_deploy'],
                        post_verify=deploy['post_verify'], post_verify_auto_close=deploy['post_verify_auto_close'],
                        post_verify_declared=deploy['post_verify_declared'], explicit_disabled=deploy['explicit_disabled'])
    elif merge['requested']:
        decision.update(action='merge', summary=merge['summary'])
    elif rejected := next((parsed for parsed in (deploy, merge) if parsed['rejected_reason']), None):
        decision.update(rejected_reason=rejected['rejected_reason'], warning=rejected['warning'])
    return decision


def _deploy_callback_cancel(text):
    empty = {'requested': False, 'batch_seq': None, 'batch_id': None, 'reason': ''}
    if not isinstance(text, str) or WORKTREE_CONTEXT_MARKER in text:
        return empty, None
    prose = _request_prose(text)
    openings = _handoff_openings(prose, _CALLBACK_CANCEL_OPEN)
    if len(openings) != 1:
        return empty, None
    start = openings[0].start()
    match = _CALLBACK_CANCEL_BLOCK.match(text, start)
    prose_match = _CALLBACK_CANCEL_BLOCK.match(prose, start)
    if not match or text[match.end():].strip() or text[:match.start()].rsplit('\n', 1)[-1].strip():
        return empty, None
    if not prose_match or prose_match.end() != match.end():
        return empty, None
    values = {}
    for attr in _HANDOFF_ATTRIBUTE.finditer(match['attrs']):
        name, value = attr['name'].lower(), attr['value'].strip('"\x27').strip()
        if name not in {'batch_seq', 'batch_id'} or name in values or not value:
            return empty, None
        if name == 'batch_seq':
            if not re.fullmatch(r'[0-9]{1,19}', value) or int(value) < 1:
                return empty, None
            value = int(value)
        values[name] = value
    start, end = match.span('reason')
    reason = text[start:end].strip()[:1200] if start >= 0 else ''
    return {**empty, **values, 'requested': True, 'reason': reason}, match


def parse_worktree_deploy_callback_cancel(text):
    return _deploy_callback_cancel(text)[0]


def strip_worktree_deploy_callback_cancel(text):
    _, match = _deploy_callback_cancel(text)
    return text[:match.start()].rstrip() if match else text


def build_deploy_callback_guidance(callback):
    if not callback or callback.get('state') not in {'armed', 'pending'}:
        return []
    seq = callback.get('batch_seq')
    batch = f'第 {seq} 批' if seq is not None else '当前批次'
    attribute = f' batch_seq="{seq}"' if seq is not None else ''
    return [
        f'{batch}部署后的自动回调仍有效，普通追问不会取消回调。',
        f'等待{batch}部署回执时直接结束本轮释放会话即可，严禁输出 <tower-wait> 占位（占位会阻塞自动回调投递）。',
        f'仅当用户本轮明确要求取消或放弃{batch}部署后的自动回调时，'
        f'才在回复末尾单独一行输出 <{CANCEL_DEPLOY_CALLBACK_TAG}{attribute} />。',
    ]


def build_worktree_status_block(lines):
    content = '\n'.join(line.strip() for line in lines or () if isinstance(line, str) and line.strip())
    if not content:
        return ''
    for marker in (WORKTREE_STATUS_MARKER, WORKTREE_STATUS_END):
        content = content.replace(marker, '&lt;' + marker[1:])
    return f'{WORKTREE_STATUS_MARKER}\n{content}\n{WORKTREE_STATUS_END}'


_DIRECTORY_KEYS = {'cwd', 'workingdirectory', 'workdir'}
_PATH_KEYS = _DIRECTORY_KEYS | {
    'path', 'paths', 'absolutepath', 'absolutepaths', 'filepath', 'filepaths',
    'file', 'files', 'filename', 'targetfile', 'targetfiles', 'targetpath', 'directorypath', 'searchpath',
    'searchpaths', 'searchdirectory', 'targetdirectory', 'directory', 'directories',
    'dir', 'folder', 'folderpath', 'rootpath', 'sourcepath', 'destinationpath',
    'sourcefile', 'destinationfile', 'oldpath', 'newpath', 'frompath', 'topath',
}
_FILE_TOOLS = {
    'read', 'write', 'edit', 'multiedit', 'readfile', 'writefile', 'viewfile',
    'editfile', 'viewfileoutline', 'viewcodeitem', 'writetofile', 'replacefilecontent',
    'multireplacefilecontent', 'deletefile', 'movefile', 'grep', 'grepsearch', 'glob',
    'findbyname', 'findfiles', 'listdir', 'listdirectory', 'applypatch',
}
_SHELL_TOOLS = {
    'runcommand', 'bash', 'shell', 'exec', 'execcommand', 'executecommand',
    'shellcommand', 'terminal', 'terminalcommand', 'runterminalcommand', 'runshellcommand', 'functionsexeccommand',
}
_TERMINAL_INPUT_TOOLS = {'sendcommandinput', 'writestdin'}
_COMMAND_KEYS = {'commandline', 'command', 'cmd'}
_SHELL_TOKEN = re.compile(
    r"""(?P<word>(?:'[^']*'|"(?:\\.|[^"\\])*"|\\[^\n]|[^\s'"\\;&|<>(){}])+)"""
    r"""|(?P<separator>&&|\|\||[;|\n])|(?P<redirect>[<>]&[0-9]+|>{1,2}|<)(?![<>])"""
    r"""|(?P<space>[ \t\r]+)|(?P<unsupported>.)""",
    re.VERBOSE | re.DOTALL,
)
_DEPLOY_TOKEN = re.compile(
    r'(?P<redirection>[0-9]*(?:<<<|<<-?|>>?|<)(?:&[0-9]+)?)|' + _SHELL_TOKEN.pattern,
    _SHELL_TOKEN.flags,
)
_SHELL_WORD_BOUNDARY = frozenset(' \t\r\n;&|<>(){}')
_BACKTICK_TOKEN = re.compile(r'\\.|(?P<end>\x60)', re.DOTALL)
_EMBEDDED_PATH = re.compile(
    r"""(?P<quote>['"])(?P<quoted>/(?:[^\r\n])*?)(?P=quote)"""
    r"""|(?:^|[\s=:,('"])(?P<bare>/[^\s,'");|&<>\]}]+)"""
)
_SHELL_CONTROL = {
    '!', '.', 'source', 'eval', 'pushd', 'popd', 'if', 'then', 'elif', 'else',
    'fi', 'for', 'while', 'until', 'do', 'done', 'case', 'esac', 'function',
    'export', 'alias', 'unalias', 'unset', 'set', 'setopt', 'unsetopt', 'trap', 'chdir',
    'declare', 'typeset', 'local', 'readonly', 'read', 'hash', 'enable', 'time',
}
_SHELLS = {'sh', 'bash', 'zsh', 'dash', 'ksh'}
_DEPLOY_MAKE_TARGETS = {'macos-install', 'install-app', 'deploy', 'publish', 'release'}
_DEPLOY_SCRIPT = re.compile(r'.*(?:deploy|publish|release).*\.sh$')
_PRODUCTION_REMOTE = re.compile(r'(?:[^/@:]+@)?(?:47\.113\.223\.247|(?:[\w-]+\.)*jofun\.net)\.?[:/]', re.I)
_TOWER_LAUNCHD = re.compile(r'(?:^|/)(?:net\.jofun\.tower(?:\.[\w-]+)*|tower)(?:$|/)', re.I)
_TOWER_APP = '/applications/tower.app'
_MAKE_OPTIONS_WITH_VALUE = {
    '-C', '-f', '-I', '-o', '-W', '-E', '--directory', '--file', '--makefile',
    '--include-dir', '--old-file', '--assume-old', '--what-if', '--new-file', '--assume-new',
    '--eval',
}
_TRANSFER_SHORT_OPTIONS_WITH_VALUE = {
    'rsync': 'BefMT', 'scp': 'cDFiJloPSX', 'cp': 'S', 'mv': 'S', 'ditto': 'U',
}
_TRANSFER_LONG_OPTIONS_WITH_VALUE = {
    'rsync': {
        '--address', '--backup-dir', '--block-size', '--bwlimit', '--checksum-choice', '--checksum-seed',
        '--chmod', '--compare-dest', '--compress-choice', '--compress-level', '--contimeout', '--copy-as',
        '--copy-dest', '--debug', '--exclude', '--exclude-from', '--files-from', '--filter', '--groupmap',
        '--iconv', '--include', '--include-from', '--info', '--link-dest', '--log-file', '--log-file-format',
        '--max-alloc', '--max-delete', '--max-size', '--min-size', '--modify-window', '--only-write-batch',
        '--out-format', '--partial-dir', '--password-file', '--port', '--protocol', '--read-batch',
        '--remote-option', '--rsh', '--rsync-path', '--skip-compress', '--sockopts', '--stop-after',
        '--stop-at', '--suffix', '--temp-dir', '--timeout', '--usermap', '--write-batch',
    },
    'cp': {'--suffix'},
    'mv': {'--suffix'},
    'ditto': {'--arch', '--bom', '--lang', '--outBom', '--zlibCompressionLevel',
              '--keepBinariesList', '--keepBinariesPattern'},
}
_SHELL_ASSIGNMENT = re.compile(r'^([A-Za-z_][A-Za-z0-9_]*)=')
_UNSAFE_SHELL_ENVIRONMENT = {
    'CDPATH', 'PWD', 'OLDPWD', 'PATH', 'HOME', 'ENV', 'BASH_ENV', 'ZDOTDIR',
    'GIT_DIR', 'GIT_WORK_TREE', 'GIT_COMMON_DIR', 'GIT_INDEX_FILE', 'GIT_NAMESPACE',
    'GIT_OBJECT_DIRECTORY', 'GIT_ALTERNATE_OBJECT_DIRECTORIES',
    'SHELLOPTS', 'BASHOPTS', 'IFS',
}


def build_worktree_prompt_context(worktree_path, repo_root, branch_name='', *, auto_merge=True, auto_deploy=False):
    branch = f'（分支 {branch_name}）' if branch_name else ''
    if not auto_merge:
        guidance = HOLD_ONLY_HANDOFF_GUIDANCE
    else:
        guidance = _CONTEXT_AUTO_DEPLOY_HANDOFF_GUIDANCE if auto_deploy else _CONTEXT_DEPLOY_HANDOFF_GUIDANCE
    return (
        f'{WORKTREE_CONTEXT_MARKER}\n'
        f'{WORKTREE_CONTEXT_INTRO}{worktree_path}{branch} 中执行。\n'
        f'禁止直接读取、写入、检索或修改主仓目录 {repo_root}。\n'
        f'所有文件读写、编辑和检索均须使用 {worktree_path} 内的绝对路径。'
        f'执行终端命令时，将工作目录设为 {worktree_path}，或先切换到该目录。\n'
        f'{_REPO_DEPLOY_RESTRICTION}'
        '如需交接此类操作，请先完成开发、单测与提交收口，待系统合回主干后再基于主干目录执行部署。\n'
        f'{_EXTERNAL_PLATFORM_GUIDANCE}\n'
        f'{guidance}\n'
        '</tower-worktree-context>'
    )


def inject_worktree_prompt_context(prompt, *, worktree_path, repo_root, branch_name='', auto_merge=True, auto_deploy=False):
    before_close, close, _ = prompt.partition('</tower-worktree-context>')
    if close and WORKTREE_CONTEXT_MARKER in before_close:
        return prompt
    context = build_worktree_prompt_context(worktree_path, repo_root, branch_name,
                                            auto_merge=auto_merge, auto_deploy=auto_deploy)
    return f'{context}\n\n{prompt}' if prompt else context


def _decision(category, reason='', mapped_path=''):
    return {'allow': not reason, 'reason': reason, 'mapped_path': mapped_path, 'category': category}


def _normalize_key(key):
    return re.sub(r'[^a-z0-9]', '', str(key).lower())


def _decode(value):
    # Some desktop versions encode each structured argument as a JSON string.
    if isinstance(value, str) and value.lstrip().startswith(('{', '[', '"')):
        try:
            return json.loads(value)
        except ValueError:
            pass
    return value


MAIN_READONLY_REASON = '当前会话为主仓只读问答模式，禁止修改主仓文件；如需改码请新建隔离分支会话'
_MAIN_READ_TOOLS = {
    'read', 'readfile', 'viewfile', 'viewfileoutline', 'viewcodeitem', 'grep', 'grepsearch',
    'glob', 'findbyname', 'findfiles', 'ls', 'listdir', 'listdirectory', 'commandstatus',
    'askquestion', 'askuserquestion', 'requestuserinput',
}
_MAIN_READ_COMMANDS = {
    'ls', 'cat', 'head', 'tail', 'wc', 'grep', 'egrep', 'fgrep', 'rg', 'pwd', 'stat',
    'du', 'df', 'cut', 'nl', 'diff', 'cmp', 'basename', 'dirname', 'realpath', 'readlink',
}
_MAIN_GIT_QUERIES = {
    'status', 'diff', 'log', 'show', 'blame', 'ls-files', 'ls-tree', 'rev-parse', 'describe',
    'cat-file', 'merge-base', 'rev-list', 'shortlog',
}
_MAIN_GIT_BRANCH_FLAGS = {
    '-a', '-r', '-v', '-vv', '-av', '-va', '--all', '--list', '--remotes', '--show-current', '--verbose',
}
_MAIN_GIT_BLOCKED_OPTIONS = {
    '--output', '--ext-diff', '--textconv', '--show-signature', '--recurse-submodules', '--open-files-in-pager',
}
_MAIN_FIND_FLAGS = {
    '-name', '-iname', '-path', '-ipath', '-type', '-maxdepth', '-mindepth', '-size', '-mtime',
    '-mmin', '-print', '-print0', '-prune', '-not', '-and', '-or', '-a', '-o', '-xdev', '-depth',
}


def _main_readonly_git(args):
    while args and args[0] in {'-C', '--no-pager', '-P', '--no-optional-locks'}:
        args = args[2:] if args[0] == '-C' else args[1:]
    if not args:
        return False
    subcommand, *options = args
    if subcommand == 'branch':
        return all(option in _MAIN_GIT_BRANCH_FLAGS for option in options) or (
            options[:1] == ['--list'] and all(not option.startswith('-') for option in options[1:])
        )
    if subcommand == 'grep' and any(
        option.startswith('-') and not option.startswith('--') and 'O' in option for option in options
    ):
        return False
    return subcommand in _MAIN_GIT_QUERIES and not any(
        any(blocked.startswith(option.split('=', 1)[0]) for blocked in _MAIN_GIT_BLOCKED_OPTIONS)
        for option in options if option.startswith('--') and option != '--'
    )


def _main_readonly_command(command):
    # Reject shell composition and expansions before shlex removes the original quoting.
    if not isinstance(command, str) or not command.strip() or re.search(r'[\x00-\x1f\x7f]', command.replace('\t', '')):
        return False
    words = []
    for token in _SHELL_TOKEN.finditer(command):
        if token.lastgroup == 'space':
            continue
        raw = token.group()
        if token.lastgroup != 'word' or re.search(r'[\x60$\\#]', raw):
            return False
        words.extend(shlex.split(raw))
    executable, *args = words
    directory, name = os.path.split(executable)
    if directory not in {'', '/bin', '/usr/bin', '/opt/homebrew/bin', '/usr/local/bin'}:
        return False
    if name == 'git':
        return _main_readonly_git(args)
    if name == 'find':
        return all(not arg.startswith('-') or arg in _MAIN_FIND_FLAGS for arg in args)
    if name == 'sed':
        return (len(args) >= 3 and args[0] == '-n'
                and bool(re.fullmatch(r'(?:\d+|\$)(?:,(?:\d+|\$))?p', args[1]))
                and all(not arg.startswith('-') for arg in args[2:]))
    if name == 'rg':
        return not any(arg.startswith(('--pre', '--hostname-bin', '--search-zip'))
                       or (arg.startswith('-') and not arg.startswith('--') and 'z' in arg) for arg in args)
    return name in _MAIN_READ_COMMANDS


def evaluate_main_readonly_guard(tool_name, tool_input, *, repo_root):
    """Allow data reads and a single recognized query. Unknown tools and shell forms fail closed."""
    tool = _normalize_key(tool_name)
    if tool in _MAIN_READ_TOOLS:
        return _decision('main_readonly')
    if tool in _SHELL_TOOLS and repo_root:
        try:
            decoded = _decode(tool_input)
            if isinstance(decoded, dict) and any(
                _normalize_key(key) in {'env', 'environment', 'environmentvariables', 'shell', 'login'}
                for key in decoded
            ):
                return _decision('main_readonly', MAIN_READONLY_REASON)
            commands = [decoded] if isinstance(decoded, str) else list(_arguments(decoded, _COMMAND_KEYS))
            if len(commands) == 1 and _main_readonly_command(commands[0]):
                return _decision('main_readonly')
        except (ValueError, RecursionError):
            pass
    return _decision('main_readonly', MAIN_READONLY_REASON)


def _arguments(value, keys, matching=False):
    value = _decode(value)
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _arguments(item, keys, _normalize_key(key) in keys)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _arguments(item, keys, matching)
    elif matching and isinstance(value, str) and value.strip():
        yield value


def sanitize_audit_command_preview(tool_input, *, max_chars=160) -> str:
    """Extract shell command text and redact secrets before bounding log output."""
    decoded = _decode(tool_input)
    commands = [decoded] if isinstance(decoded, str) else list(_arguments(decoded, _COMMAND_KEYS))
    text = ' '.join(' '.join(commands).split())
    # Redact before truncation, including quoted values containing spaces.
    value = r'(?:"[^"\r\n]*"|\'[^\'\r\n]*\'|[^\s;|&]+)'
    text = re.sub(r'(?i)(authorization\s*:\s*(?:bearer|basic)\s+)[^\s"\';]+',
                  r'\1[REDACTED]', text)
    text = re.sub(r'(?i)(\b[\w-]*(?:token|secret|password|api[_-]?key|cookie)[\w-]*\s*=\s*)' + value,
                  r'\1[REDACTED]', text)
    text = re.sub(r'(?i)(--(?:[\w-]*token|secret|password|api[_-]?key|cookie)(?:=|\s+))' + value,
                  r'\1[REDACTED]', text)
    text = re.sub(r'(?i)(cookie\s*:\s*)[^"\'\r\n]+', r'\1[REDACTED]', text)
    return text[:max(0, max_chars)]


def is_deploy_script_syntax_check_command(tool_name, tool_input, *, repo_root, worktree_path) -> bool:
    """Observe only an already-admitted, safe noexec check of a deploy script."""
    if (_normalize_key(tool_name) not in _SHELL_TOOLS or not repo_root or not worktree_path
            or os.path.realpath(repo_root) == os.path.realpath(worktree_path)):
        return False
    if not evaluate_worktree_deploy_command(
            tool_name, tool_input, repo_root=repo_root, worktree_path=worktree_path)['allow']:
        return False
    decoded = _decode(tool_input)
    commands = [decoded] if isinstance(decoded, str) else list(_arguments(decoded, _COMMAND_KEYS))
    directories = list(_arguments(decoded, _DIRECTORY_KEYS))
    cwd = os.path.join(worktree_path, directories[0]) if len(directories) == 1 else worktree_path
    # Only a literal leading cd && may precede the single syntax check.
    if len(commands) != 1:
        return False
    segments = list(_deploy_segments(commands[0]))
    if len(segments) == 2:
        words, writes, expansions, raw, following = segments[0]
        if (len(words) != 2 or words[0] != 'cd' or words[1].startswith(('-', '~'))
                or writes or expansions or following != '&&' or '<' in raw or '>' in raw):
            return False
        cwd = os.path.normpath(os.path.join(cwd, words[1]))
    elif len(segments) != 1:
        return False
    words, writes, expansions, _, following = segments[-1]
    program, args = _shell_program(words)
    return bool(not following and _is_shell_syntax_check(
        program, args, cwd, raw_words=words, writes=writes, expansions=expansions,
        repo_root=repo_root, worktree_path=worktree_path)
        and _deployment_script(args[-1], (), cwd))


def _relative_to(path, root):
    """Get the suffix under a canonical root, including alternate case on macOS."""
    if os.path.commonpath((path, root)) == root:
        return os.path.relpath(path, root)
    if sys.platform == 'darwin':
        # Compare existing ancestors by inode so new files and case-sensitive volumes
        # are handled correctly too. realpath alone preserves the caller's letter case.
        suffix = []
        while path != os.path.dirname(path):
            try:
                if os.path.samefile(path, root):
                    return os.path.join(*reversed(suffix)) if suffix else '.'
            except OSError:
                pass
            path, part = os.path.split(path)
            suffix.append(part)
    return None


def _mapped_path(worktree, relative):
    candidate = os.path.realpath(os.path.join(worktree, relative))
    return candidate if _relative_to(candidate, worktree) is not None else worktree


def _absolute_path_violation(path, repo, worktree):
    resolved = os.path.realpath(path)
    if _relative_to(resolved, worktree) is not None:
        return ''
    relative = _relative_to(resolved, repo)
    if relative is not None:
        return _mapped_path(worktree, relative)
    # A spelling under the worktree may escape through a symbolic link or '..'.
    if _relative_to(path, worktree) is not None or path.startswith(worktree + os.sep):
        return worktree
    relative = _relative_to(path, repo)
    if relative is not None:
        return _mapped_path(worktree, relative)
    return ''


def _evaluate_file(tool, tool_input, repo, worktree):
    paths = list(_arguments(tool_input, _PATH_KEYS))
    if not paths and tool in _FILE_TOOLS:
        return _decision('file', f'请显式指定隔离目录内的绝对路径：{worktree}', worktree)
    for path in paths:
        if not os.path.isabs(path):
            mapped = _mapped_path(worktree, path)
            return _decision('file', f'相对路径可能由桌面端在主仓解析，请改用绝对路径：{mapped}', mapped)
        mapped = _absolute_path_violation(path, repo, worktree)
        if mapped:
            return _decision('file', f'该路径不在允许的工作区内，请改用 Worktree 路径：{mapped}', mapped)
    return _decision('file' if paths else 'other')


def _quoted_worktree(worktree):
    return '"' + re.sub(r'([\\$"\x60])', r'\\\1', worktree) + '"'


def _shell_segments(command, worktree):
    """Split a simple shell command list, preserving quoted operators as words."""
    words, invocation_words = [], []
    redirects = redirect_operand = False
    fd_end = -1
    literal_worktree = False
    quoted_worktree = _quoted_worktree(worktree)
    for token in _SHELL_TOKEN.finditer(command):
        raw = token.group()
        if token.lastgroup == 'space':
            continue
        if token.lastgroup == 'separator':
            if words:
                yield words, redirects, raw, literal_worktree, invocation_words
                words, invocation_words = [], []
                redirects = redirect_operand = False
                fd_end = -1
                literal_worktree = False
            elif raw != '\n':
                raise ValueError('empty shell segment')
            continue
        if token.lastgroup == 'redirect':
            redirects = True
            if fd_end == token.start():
                invocation_words.pop()
            redirect_operand = '&' not in raw
            continue
        # Recognize the exact escaped worktree operand without mistaking its
        # literal dollars and backticks for shell expansions.
        if words == ['cd'] and raw == quoted_worktree:
            literal_worktree = True
            parts = [worktree]
        elif token.lastgroup != 'word' or raw.startswith('#') or '\x60' in raw or '$(' in raw:
            raise ValueError('unsupported shell syntax')
        else:
            parts = shlex.split(raw)
        words.extend(parts)
        if not redirect_operand:
            invocation_words.extend(parts)
        fd_end = token.end() if not redirect_operand and raw.isascii() and raw.isdecimal() else -1
        redirect_operand = False
    if words:
        yield words, redirects, '', literal_worktree, invocation_words


def _resolve_directory(value, cwd, worktree):
    if not value or value.startswith('-') or any(char in value for char in '$\x60*?['):
        return ''
    if not os.path.isabs(value) and (not cwd or value.startswith('~')):
        return ''
    candidate = os.path.realpath(os.path.join(cwd, value))
    return candidate if _relative_to(candidate, worktree) is not None else ''


def _environment_probe(program, args):
    if program == 'uname':
        return all(re.fullmatch(r'-[amnrspv]+', arg) for arg in args)
    if program == 'which':
        return bool(args) and all(re.fullmatch(r'[a-zA-Z0-9_.+-]+', arg) for arg in args)
    return args == ['--version'] and bool(re.fullmatch(
        r'(?:git|node|npm|make|pytest|python(?:3(?:\.\d+)?)?)', program,
    ))


def _command_path_violation(words, cwd, repo, worktree):
    for word in words:
        if re.match(r'^-[A-Za-z].', word):
            value = word[2:].removeprefix('=')
        else:
            key, separator, operand = word.partition('=')
            value = operand if separator and '/' not in key else word
        expanded = os.path.expanduser(value)
        if os.path.isabs(expanded):
            mapped = _absolute_path_violation(expanded, repo, worktree)
            if mapped:
                return mapped
            if ':/' not in value:
                continue
        elif cwd and value and not value.startswith('-'):
            resolved = os.path.realpath(os.path.join(cwd, value))
            if _relative_to(resolved, worktree) is None:
                relative = _relative_to(resolved, repo)
                return _mapped_path(worktree, relative) if relative is not None else worktree
        # Also catch explicit path operands embedded in one shell word, e.g. a
        # Python -c string, rsync operand or option containing multiple paths.
        for match in _EMBEDDED_PATH.finditer(word):
            mapped = _absolute_path_violation(match['quoted'] or match['bare'], repo, worktree)
            if mapped:
                return mapped
    return ''


def _shell_invocation(words):
    """Extract the command after shell assignments and transparent builtins."""
    offset = 0
    while offset < len(words) and (assignment := _SHELL_ASSIGNMENT.match(words[offset])):
        name = assignment[1]
        if name in _UNSAFE_SHELL_ENVIRONMENT or name.startswith(('GIT_CONFIG', 'LD_', 'DYLD_')):
            return None
        offset += 1
    invocation = words[offset:]
    while invocation and invocation[0] in {'command', 'builtin'}:
        invocation = invocation[1:]
        if invocation[:1] == ['--']:
            invocation = invocation[1:]
    if not invocation or invocation[0].startswith('-') or _SHELL_ASSIGNMENT.match(invocation[0]):
        return None
    return invocation


def _shell_payload(args):
    """Return the command text or the script file and its arguments."""
    index = 0
    command = stdin = False
    while index < len(args):
        option = args[index]
        index += 1
        if option == '--':
            break
        if option.startswith('--'):
            if option in {'--init-file', '--rcfile', '--emulate'}:
                index += 1
            continue
        if len(option) < 2 or option[0] not in '-+':
            index -= 1
            break
        flags = option[1:]
        if option[0] == '-':
            command |= 'c' in flags
            stdin |= 's' in flags
        if 'o' in flags and index < len(args) and not args[index].startswith(('-', '+')):
            index += 1
    operands = args[index:]
    if command:
        return operands[0] if operands else '', []
    return '', [] if stdin else operands


def _shell_script(args):
    return _shell_payload(args)[0]


def _command_anchored(segments, cwd, repo, worktree, *, depth=0):
    if not segments or depth > 8:
        return False, ''
    initial_cwd = cwd
    # Corrections for explicit main-repo paths take precedence over missing anchors.
    for words, _, _, _, _ in segments:
        mapped = _command_path_violation(words, '', repo, worktree)
        if mapped:
            return False, mapped
    previous = ''
    for words, redirects, following, literal_worktree, invocation_words in segments:
        invocation = _shell_invocation(words)
        if invocation is None:
            return False, ''
        program, *args = invocation
        executable = os.path.basename(program)
        if program in _SHELL_CONTROL or executable in {'env', 'exec'}:
            return False, ''
        if cwd and (mapped := _command_path_violation(words, cwd, repo, worktree)):
            return False, mapped
        is_cd = program == 'cd'
        git_cwd = ''
        git_options = args
        while executable == 'git' and git_options and git_options[0].startswith('-C'):
            option, *git_options = git_options
            value = option[2:]
            if not value and git_options:
                value, *git_options = git_options
            git_cwd = _resolve_directory(value, git_cwd or cwd, worktree)
            if not git_cwd:
                return False, ''
        if git_cwd and git_cwd != cwd and (mapped := _command_path_violation(words, git_cwd, repo, worktree)):
            return False, mapped
        if is_cd:
            value = args[0] if len(args) == 1 else ''
            # Only absolute and dot-relative destinations bypass an inherited CDPATH.
            explicit = os.path.isabs(value) or value in {'.', '..'} or value.startswith(('./', '../'))
            destination = worktree if literal_worktree and value == worktree else (
                _resolve_directory(value, cwd, worktree) if explicit else ''
            )
            if not destination or redirects:
                return False, ''
            # Only the successful side of && can rely on a newly executed cd.
            if following == '&&' and previous != '|':
                cwd = destination
            elif following in {';', '\n', '||'} and destination != cwd:
                cwd = ''
        elif not cwd and not (git_cwd and not redirects):
            if redirects or not _environment_probe(program, args):
                return False, ''
        if executable in _SHELLS:
            script, operands = _shell_payload(args)
            if operands and redirects:
                # Redirection operands still count as paths, but do not turn
                # a shell reading its standard input into a script invocation.
                shell = _shell_invocation(invocation_words)
                _, operands = _shell_payload(shell[1:]) if shell and shell[0] == program else ('', [])
            if not operands:
                nested = list(_shell_segments(script, worktree))
                anchored, mapped = _command_anchored(nested, cwd, repo, worktree, depth=depth + 1)
                if not anchored:
                    return False, mapped
            elif not operands[0] or operands[0] == '-' or any(char in operands[0] for char in '$*?[') or (
                os.path.realpath(os.path.join(cwd, operands[0])) in {'/dev/stdin', '/dev/fd/0'}
            ):
                return False, ''
        if following in {';', '\n', '||'} and cwd != initial_cwd:
            cwd = ''
        previous = following
    return True, ''


def _simple_worktree_command_denial(worktree):
    return _decision('command', f'请将命令拆成可单独校验的简单命令，在隔离目录 {worktree} 内执行。', worktree)


def _evaluate_command(tool_input, repo, worktree, *, supports_overwrite=False, check_retry=True):
    commands = list(_arguments(tool_input, _COMMAND_KEYS))
    if len(commands) != 1:
        return _decision('command', f'请提供一条可校验的终端命令，并将工作目录设为 {worktree}', worktree)
    command = commands[0]
    directories = list(_arguments(tool_input, _DIRECTORY_KEYS))
    cwd = _resolve_directory(directories[0], '', worktree) if len(directories) == 1 else ''
    try:
        segments = list(_shell_segments(command, worktree))
        anchored, mapped = _command_anchored(segments, cwd, repo, worktree)
    except ValueError:
        anchored, mapped = False, ''
        segments = []
    if segments and anchored:
        return _decision('command')
    if segments and not mapped and not directories and check_retry and isinstance(tool_input, dict):
        keys = [key for key in tool_input if _normalize_key(key) in _COMMAND_KEYS]
        if len(keys) == 1 and tool_input[keys[0]] == command:
            overwrite = {keys[0]: f'cd {_quoted_worktree(worktree)} && {command}'}
            verdict = _evaluate_command({**tool_input, **overwrite}, repo, worktree, check_retry=False)
            if verdict['allow']:
                verdict['overwrite'] = overwrite
                return verdict
            if supports_overwrite:
                return verdict
    if mapped:
        return _decision('command', f'命令引用了隔离区外的工作路径，请改用 Worktree 路径：{mapped}', mapped)
    return _simple_worktree_command_denial(worktree)


def _command_substitution_end(command, start, *, backtick, depth):
    if backtick:
        return next((token.start() for token in _BACKTICK_TOKEN.finditer(command, start)
                     if token.lastgroup == 'end'), None)
    parens = 1
    cursor = start
    while cursor < len(command):
        token = _DEPLOY_TOKEN.match(command, cursor)
        cursor = token.end()
        if token.group() == '(':
            parens += 1
        elif token.group() == ')':
            parens -= 1
            if not parens:
                return token.start()
        elif token.lastgroup == 'word':
            if token.group().startswith('#'):
                cursor = command.find('\n', token.start())
                if cursor == -1:
                    break
            else:
                cursor, _, _ = _deploy_word(command, token.start(), depth=depth)
    return None


def _deploy_word(command, start, *, depth=0):
    """Preserve shell quoting while extracting executable substitutions in a word."""
    quote = ''
    cursor = chunk_start = start
    literal, expansions = [], []
    while cursor < len(command):
        char = command[cursor]
        if not quote and char in _SHELL_WORD_BOUNDARY:
            break
        if char == '\\' and quote != "'":
            # shlex leaves these escapes intact inside double quotes. The outer
            # shell drops them before passing the word to a nested shell.
            if quote == '"' and command[cursor + 1:cursor + 2] in {'$', '\x60'}:
                literal.append(command[chunk_start:cursor])
                chunk_start = cursor + 1
            cursor += min(2, len(command) - cursor)
            continue
        if char in {'"', "'"} and (not quote or char == quote):
            quote = '' if quote else char
        elif quote != "'" and depth < 16 and (char == '\x60' or command.startswith('$(', cursor)):
            backtick = char == '\x60'
            body_start = cursor + (1 if backtick else 2)
            end = _command_substitution_end(command, body_start, backtick=backtick, depth=depth + 1)
            if end is not None:
                body = command[body_start:end]
                if backtick:
                    body = re.sub(r'\\([$\x60\\])', r'\1', body)
                expansions.append(body)
                literal.extend((command[chunk_start:cursor], '__shell_expansion__'))
                cursor = chunk_start = end + 1
                continue
        cursor += 1
    literal.append(command[chunk_start:cursor])
    return cursor, ''.join(literal), expansions


def _deploy_segments(command):
    """Extract literal command segments, including commands inside shell groups."""
    words, raw_words, writes, heredocs, expansions = [], [], [], [], []
    redirection = ''
    command = command.replace('\\\n', '')
    cursor = 0
    while cursor < len(command):
        token = _DEPLOY_TOKEN.match(command, cursor)
        cursor = token.end()
        raw = token.group()
        if raw == '\n':
            for delimiter, strip_tabs in heredocs:
                prefix = r'\t*' if strip_tabs else ''
                ending = re.compile(r'^' + prefix + re.escape(delimiter) + r'\r?$', re.MULTILINE)
                match = ending.search(command, cursor)
                cursor = match.end() if match else len(command)
            heredocs = []
        if token.lastgroup == 'space':
            continue
        if token.lastgroup == 'word' and raw.startswith('#'):
            newline = command.find('\n', token.start())
            cursor = len(command) if newline == -1 else newline
            continue
        if token.lastgroup == 'separator' or raw in {'(', ')', '{', '}', '&'}:
            if words or writes or expansions or raw in {'(', ')'}:
                yield words, writes, expansions, ' '.join(raw_words), raw
                words, raw_words, writes, expansions = [], [], [], []
            redirection = ''
        elif token.lastgroup == 'redirection':
            redirection = raw.lstrip('0123456789') if '&' not in raw else ''
            raw_words.append(raw)
        elif token.lastgroup == 'word':
            cursor, literal, nested = _deploy_word(command, token.start())
            raw = command[token.start():cursor]
            if redirection in {'<<', '<<-'}:
                literal = raw  # A heredoc delimiter is quoted but never expanded.
            else:
                expansions.extend(nested)
            try:
                parts = shlex.split(literal, comments=False)
            except ValueError:
                parts = []
            if redirection:
                if redirection.startswith('>'):
                    writes.extend(parts)
                elif redirection in {'<<', '<<-'}:
                    heredocs.extend((part, redirection == '<<-') for part in parts)
                redirection = ''
            else:
                words.extend(parts)
            raw_words.append(raw)
    if words or writes or expansions:
        yield words, writes, expansions, ' '.join(raw_words), ''


def _shell_program(words):
    """Strip common wrappers while retaining the command's own arguments."""
    index = 0
    while index < len(words):
        word = words[index]
        if (_SHELL_ASSIGNMENT.match(word) or word in {'!', 'if', 'then', 'elif', 'else',
                                                     'do', 'time', '--'}):
            index += 1
            continue
        if os.path.basename(word) not in {'command', 'builtin', 'exec', 'env', 'sudo', 'nohup'}:
            return os.path.basename(word), words[index + 1:]
        index += 1
        while index < len(words) and words[index].startswith('-'):
            if words[index] in {'-v', '-V'} and word == 'command':
                return '', []  # command lookup only
            index += 2 if words[index] in {'-u', '-g', '-C', '--user', '--group', '--chdir', '--unset'} else 1
    return '', []


def _deployment_script(script, args, cwd):
    name = os.path.basename(script)
    if name == 'build-release-dmg.sh':
        for index, arg in enumerate(args):
            option, equals, output = arg.partition('=')
            if option != '--output-dir':
                continue
            if not equals and index + 1 < len(args):
                output = args[index + 1]
            if output and (_tower_app_path(output, cwd) or _applications_directory(output, cwd)):
                return True
        return False
    return name == 'install-app.sh' or bool(_DEPLOY_SCRIPT.fullmatch(name))


def _make_deployment(args):
    for index, arg in enumerate(args):
        if arg in _DEPLOY_MAKE_TARGETS:
            previous = args[index - 1] if index else ''
            if previous not in _MAKE_OPTIONS_WITH_VALUE:
                return True
    return False


def _tower_app_path(path, cwd):
    normalized = os.path.normpath(os.path.join(cwd, path)).lower()
    return normalized == _TOWER_APP or normalized.startswith(_TOWER_APP + '/')


def _applications_directory(path, cwd):
    return os.path.normpath(os.path.join(cwd, path)).lower() == '/applications'


def _production_destination(value):
    remote = value.removeprefix('scp://').removeprefix('rsync://')
    if _PRODUCTION_REMOTE.match(remote):
        return True
    path = os.path.normpath(remote.split(':', 1)[-1].lstrip(':'))
    return path == '/srv/tower' or path.startswith('/srv/tower/')


def _transfer_operands(program, args):
    """Skip flags and their values while retaining source and destination operands."""
    operands = []
    options = True
    short_values = _TRANSFER_SHORT_OPTIONS_WITH_VALUE.get(program, '')
    long_values = _TRANSFER_LONG_OPTIONS_WITH_VALUE.get(program, ())
    arguments = iter(args)
    for arg in arguments:
        if not options or not arg.startswith('-') or arg == '-':
            operands.append(arg)
        elif arg == '--':
            options = False
        elif arg.startswith('--'):
            if arg in long_values:
                next(arguments, None)
        else:
            for index, flag in enumerate(arg[1:], start=1):
                if flag in short_values:
                    if index == len(arg) - 1:
                        next(arguments, None)
                    break
    return operands


_PRODUCTION_CLI_ACTIONS = {
    'twine': {'upload'},
    'cargo': {'publish'},
    'gem': {'push', 'publish'},
    'poetry': {'publish'},
    'uv': {'publish'},
    'wrangler': {'deploy'},
    'fly': {'deploy'},
    'flyctl': {'deploy'},
    'firebase': {'deploy'},
    'serverless': {'deploy'},
    'sls': {'deploy'},
    'cdk': {'deploy'},
    'terraform': {'apply'},
    'pulumi': {'up'},
    'helm': {'install', 'upgrade'},
    'kubectl': {'apply', 'rollout', 'set'},
    'docker': {'push'},
    'fastlane': {'deploy', 'release', 'beta'},
}
_CLI_GLOBAL_OPTIONS_WITH_VALUE = {
    '--prefix', '--dir', '--cwd', '-C', '--config', '--project', '-P', '--workspace', '-w', '--filter', '-F',
    '--context', '--kube-context', '--kubeconfig', '--namespace', '-n', '--host', '-H',
    '--profile', '--stack', '--app', '-a', '--package', '-p',
}


def _production_cli_deployment(program, args):
    if program not in _PRODUCTION_CLI_ACTIONS and program not in {
        'npm', 'pnpm', 'yarn', 'bun', 'vercel', 'netlify', 'gh', 'npx', 'bunx',
    }:
        return False
    if {'--help', '-h', '--version'}.intersection(args):
        return False
    operands = iter(enumerate(args))
    command = []
    positions = []
    for index, arg in operands:
        if arg in _CLI_GLOBAL_OPTIONS_WITH_VALUE or (program == 'pulumi' and arg == '-s'):
            next(operands, None)
        elif not arg.startswith('-'):
            command.append(arg)
            positions.append(index)
            if len(command) == 3:
                break
    if not command:
        return False
    action = command[0]
    if program in {'npm', 'pnpm', 'yarn', 'bun'}:
        if action in {'exec', 'dlx'} and len(command) > 1:
            return _production_cli_deployment(command[1], args[positions[1] + 1:])
        return action == 'publish' or (action in {'run', 'run-script'} and
                                       command[1:2] in (['deploy'], ['publish'], ['release']))
    if program in {'npx', 'bunx'}:
        return _production_cli_deployment(action, args[positions[0] + 1:])
    if program in {'vercel', 'netlify'}:
        return action == 'deploy' and '--prod' in args
    if program == 'gh':
        return command[:2] == ['release', 'create']
    if program == 'docker' and action in {'image', 'buildx'}:
        return command[1:2] == ['push'] or (
            action == 'buildx' and command[1:2] == ['build'] and '--push' in args
        )
    if program == 'kubectl' and command[:2] in (['rollout', 'status'], ['rollout', 'history']):
        return False
    return action in _PRODUCTION_CLI_ACTIONS[program]


def _is_shell_syntax_check(program, args, cwd, *, raw_words=(), writes=(),
                           expansions=(), repo_root='', worktree_path=''):
    """Recognize only a safe, explicit noexec invocation of one script."""
    if program not in _SHELLS or writes or expansions:
        return False
    if raw_words:
        offset = len(raw_words) - len(args) - 1
        if offset < 0 or os.path.basename(raw_words[offset]) != program:
            return False
        for word in raw_words[:offset]:
            assignment = _SHELL_ASSIGNMENT.match(word)
            if not assignment:
                return False
            name = assignment[1]
            if name in _UNSAFE_SHELL_ENVIRONMENT or name.startswith(('GIT_CONFIG', 'LD_', 'DYLD_')):
                return False
    noexec = False
    index = 0
    while index < len(args):
        option = args[index]
        index += 1
        if option.startswith('+'):
            return False
        if option == '--':
            break
        if option.startswith('--'):
            if option not in {'--noprofile', '--norc', '--posix'}:
                return False
            continue
        if not option.startswith('-') or option == '-':
            index -= 1
            break
        flags = option[1:]
        for position, flag in enumerate(flags):
            if flag == 'o':
                if position != len(flags) - 1 or index >= len(args):
                    return False
                name = args[index]
                index += 1
                if name not in {'noexec', 'pipefail', 'errexit', 'nounset', 'verbose', 'xtrace', 'posix'}:
                    return False
                noexec |= name == 'noexec'
            elif flag in {'n', 'v', 'x', 'u', 'e'}:
                noexec |= flag == 'n'
            else:
                return False
    operands = args[index:]
    if not noexec or len(operands) != 1 or not operands[0] or operands[0] == '-':
        return False
    path = os.path.join(cwd, operands[0])
    if os.path.realpath(path) in {'/dev/stdin', '/dev/fd/0'}:
        return False
    if repo_root and worktree_path and _absolute_path_violation(
            path, os.path.realpath(repo_root), os.path.realpath(worktree_path)):
        return False
    return True


def _is_deployment(program, args, cwd, *, raw_words=(), writes=(), expansions=(),
                   repo_root='', worktree_path=''):
    if _deployment_script(program, args, cwd):
        return True
    if program in _SHELLS or program in {'.', 'source'}:
        if _is_shell_syntax_check(program, args, cwd, raw_words=raw_words, writes=writes,
                                  expansions=expansions, repo_root=repo_root,
                                  worktree_path=worktree_path):
            return False
        # A noexec-looking invocation must not evade deployment detection via -s.
        if program in _SHELLS and any(
                arg == 'noexec' or (arg.startswith('-') and not arg.startswith('--') and 'n' in arg[1:])
                for arg in args) and any(_deployment_script(arg, [], cwd) for arg in args):
            return True
        if program in _SHELLS:
            _, operands = _shell_payload(args)
        else:
            operands = args[1:] if args[:1] == ['--'] else args
        return bool(operands and _deployment_script(operands[0], operands[1:], cwd))
    if program in {'make', 'gmake'}:
        return _make_deployment(args)
    if _production_cli_deployment(program, args):
        return True
    if program == 'launchctl':
        return bool(args and args[0] in {'kickstart', 'stop', 'start', 'bootout', 'bootstrap',
                                        'unload', 'load', 'remove', 'kill', 'disable'}
                    and any(_TOWER_LAUNCHD.search(arg) for arg in args[1:]))
    if not args or program not in {'rm', 'cp', 'mv', 'ditto', 'rsync', 'scp'}:
        return False
    if program == 'rm':
        return any(_tower_app_path(arg, cwd) for arg in args)
    operands = _transfer_operands(program, args)
    if not operands:
        return False
    *sources, destination = operands
    if program in {'rsync', 'scp'} and _production_destination(destination):
        return True
    if _tower_app_path(destination, cwd):
        return True
    if program == 'mv' and any(_tower_app_path(arg, cwd) for arg in sources):
        return True
    return (_applications_directory(destination, cwd)
            and any(os.path.basename(arg.rstrip('/')).lower() == 'tower.app' for arg in sources))


def _blocked_deployment(command, cwd, *, depth=0, repo_root='', worktree_path=''):
    if depth > 8:
        return ''
    subshells = []
    for words, writes, expansions, original, following in _deploy_segments(command):
        program, args = _shell_program(words)
        if _is_deployment(program, args, cwd, raw_words=words, writes=writes,
                          expansions=expansions, repo_root=repo_root,
                          worktree_path=worktree_path) or any(_tower_app_path(path, cwd) for path in writes):
            return original
        if program in _SHELLS and (script := _shell_script(args)):
            expansions.append(script)
        for expansion in expansions:
            if blocked := _blocked_deployment(expansion, cwd, depth=depth + 1,
                                             repo_root=repo_root, worktree_path=worktree_path):
                return blocked
        if program == 'cd' and len(args) == 1 and not args[0].startswith(('-', '~')):
            if following not in {'|', '&', '||'}:
                cwd = os.path.normpath(os.path.join(cwd, args[0]))
        if following == '(':
            subshells.append(cwd)
        elif following == ')' and subshells:
            cwd = subshells.pop()
    return ''


def evaluate_worktree_deploy_command(tool_name, tool_input, *, repo_root, worktree_path,
                                     branch_name='', target_branch='') -> dict:
    """Check production actions for a tool call bound to a managed Worktree."""
    result = {'allow': True, 'reason': '', 'blocked_command': '', 'category': 'deploy'}
    if (_normalize_key(tool_name) not in _SHELL_TOOLS or not repo_root or not worktree_path
            or os.path.realpath(repo_root) == os.path.realpath(worktree_path)):
        return result
    decoded = _decode(tool_input)
    commands = [decoded] if isinstance(decoded, str) else _arguments(decoded, _COMMAND_KEYS)
    directories = list(_arguments(decoded, _DIRECTORY_KEYS))
    cwd = os.path.join(worktree_path, directories[0]) if len(directories) == 1 else worktree_path
    for command in commands:
        if blocked := _blocked_deployment(command, cwd, repo_root=repo_root, worktree_path=worktree_path):
            return {
                'allow': False, 'blocked_command': blocked, 'category': 'deploy',
                'reason': '当前处于 Git Worktree 隔离副本。'
                          f'{_REPO_DEPLOY_RESTRICTION}'
                          '请先完成隔离区修改、测试与提交并收口，系统将自动合回主干分支 '
                          f'`{target_branch or "原分支"}`，再基于合并后的主干目录 `{repo_root}` 执行部署。'
                          f'{_EXTERNAL_PLATFORM_GUIDANCE}',
            }
    return result


def evaluate_antigravity_tool_call(tool_name, tool_input, *, repo_root, worktree_path,
                                   branch_name='', target_branch='', supports_overwrite=False):
    tool = _normalize_key(tool_name)
    category = 'command' if tool in (_SHELL_TOOLS | _TERMINAL_INPUT_TOOLS) else 'file'
    try:
        if not os.path.isabs(repo_root) or not os.path.isabs(worktree_path):
            raise ValueError('expected absolute paths')
        repo, worktree = (os.path.realpath(path) for path in (repo_root, worktree_path))
        if _relative_to(repo, worktree) is not None:
            raise ValueError('invalid isolation roots')
        if tool in _TERMINAL_INPUT_TOOLS:
            return _decision('command', f'无法核验已有终端的当前目录，请在 {worktree} 中发起新命令。', worktree)
        if category == 'command':
            verdict = _evaluate_command(tool_input, repo, worktree, supports_overwrite=supports_overwrite)
            if verdict['allow']:
                overwrite = verdict.get('overwrite')
                effective_input = {**tool_input, **overwrite} if overwrite else tool_input
                deploy = evaluate_worktree_deploy_command(
                    tool_name, effective_input, repo_root=repo, worktree_path=worktree,
                    branch_name=branch_name, target_branch=target_branch,
                )
                if overwrite and not supports_overwrite:
                    if not deploy['allow']:
                        return _simple_worktree_command_denial(worktree)
                    retry = next(iter(overwrite.values()))
                    return _decision(
                        'command', f'请在隔离目录内执行命令。可用以下写法重试：\n{retry}', worktree,
                    )
                if not deploy['allow']:
                    return deploy
            return verdict
        return _evaluate_file(tool, tool_input, repo, worktree)
    except (OSError, TypeError, ValueError):
        return _decision(category, '无法确认本次调用的 Worktree 隔离路径。')
