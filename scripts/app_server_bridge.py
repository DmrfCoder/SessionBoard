"""Run new or follow-up Codex turns through `codex app-server`.

Supports all three D7 permission tiers (`ask`, `auto_edit`, `turbo`):
- `turbo` (default): `approvalPolicy: "never"` + `sandbox: "danger-full-access"`.
- `ask` / `auto_edit`: `approvalPolicy: "untrusted"` + `sandbox: "workspace-write"`
  (automatically degrading to `on-request` + `read-only` if a newer Codex version
  rejects `untrusted`), mapping all five Codex approval RPCs onto `ApprovalStore`
  tickets, correlating `item/started` file diffs by `itemId`, and performing
  board-side `auto_edit` approval for workspace file changes.
"""

from datetime import datetime
import json
import math
import os
from pathlib import Path
import queue
import re
import selectors
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from urllib.parse import quote, urlparse, urlsplit, urlunsplit
import urllib.error
import urllib.request

try:
    import tomllib
except ImportError:
    tomllib = None

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(1, _REPO_ROOT)

from tatai import identity
from tatai.core import concurrency
from tatai.core.approvals import model as amodel, policy as apolicy, rules as arules
from tatai.core.prompts import BOARD_IMAGES_MARKER, image_prompt

STOPPED_ERROR = "这条追问已在看板上停止，没有执行完"
DENY_STOPPED_ERROR = "已在看板上拒绝这次操作并停止这一轮"
CODEX_PROCESS_GONE_REASON = "Codex 进程已退出，请重新发起"
MAX_CONCURRENT_APP_SERVERS = concurrency.DEFAULT_MAX_CODEX_BRIDGES
BRIDGE_SLOT_WAIT_TIMEOUT = 120.0
MAX_CONCURRENT_SHORT_RPCS = 4
SHORT_RPC_SLOT_WAIT_TIMEOUT = 30.0
IDLE_RECEIVE_TIMEOUT_SECONDS = 900.0
MODEL_IDLE_RECEIVE_TIMEOUT_SECONDS = 240.0
AIDEN_DEFAULT_STREAM_IDLE_TIMEOUT_MS = 180_000
AIDEN_DEFAULT_STREAM_MAX_RETRIES = 1
_LOCAL_TOOL_ITEM_TYPES = frozenset({
    "commandExecution", "mcpToolCall", "fileChange", "webSearch", "toolCall", "functionCall",
})
CHANNEL_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_CHANNEL_SECTIONS = ("model_providers", "profiles")
_PROFILE_KEYS = ("model_provider", "model", "model_reasoning_effort", "reasoning_effort")
_PROVIDER_KEYS = ("base_url", "wire_api", "env_key")
_CHANNEL_HEADER_RE = re.compile(
    r"""^\[\s*(model_providers|profiles)\s*\.\s*(?:"([^"]+)"|'([^']+)'|([\w-]+))\s*\]\s*(?:#.*)?$"""
)
_CHANNEL_VALUE_RE = re.compile(
    r"""^([a-z_]+)\s*=\s*(?:"([^"\\]*)"|'([^']*)')\s*(?:#.*)?$"""
)

# The bridge limiter and process registry share one condition so slot waiters
# wake on either process exit or cancellation. Short metadata / housekeeping
# RPCs (query_app_server / start_named_thread) use an isolated pool so they
# never steal foreground slots or stall behind long turns.
_bridge_slots = concurrency.codex_bridge_limiter().condition
_active_bridges = {}
_reaped_idle_count = 0

_short_rpc_slots = threading.Condition()
_active_short_rpcs = {}
_waiting_short_rpcs = 0

APPROVAL_METHODS = frozenset({
    "item/commandExecution/requestApproval",
    "item/fileChange/requestApproval",
    "item/permissions/requestApproval",
    "execCommandApproval",
    "applyPatchApproval",
})
LEGACY_APPROVAL_METHODS = frozenset({"execCommandApproval", "applyPatchApproval"})


class BridgeError(Exception):
    pass


class BridgeTimeoutError(BridgeError):
    is_timeout = True


class _ReceiveTimeout(BridgeError):
    pass


class _BridgeInterruptEvent(threading.Event):
    def set(self):
        super().set()
        with _bridge_slots:
            _bridge_slots.notify_all()
        with _short_rpc_slots:
            _short_rpc_slots.notify_all()


class _ThreadReadyEvent(threading.Event):
    """Startup callers abandon the launch when their readiness wait expires."""

    def __init__(self, interrupted):
        super().__init__()
        self._interrupted = interrupted

    def wait(self, timeout=None):
        ready = super().wait(timeout)
        if not ready:
            self._interrupted.set()
        return ready


def _positive_env(name, default, parse):
    try:
        value = parse(os.environ[name])
    except (KeyError, ValueError):
        return default
    return value if value > 0 and (parse is int or math.isfinite(value)) else default


def _bridge_limit():
    return concurrency.codex_bridge_limiter().stats()["limit_total"]


def _latest_active_bridge_activity():
    # Called while _bridge_slots (shared pool condition) is already locked.
    return max((getattr(b, "last_activity_at", 0.0) or 0.0 for b in list(_active_bridges)), default=0.0)


def _short_rpc_limit():
    return _positive_env("TOWER_MAX_CODEX_SHORT_RPCS", MAX_CONCURRENT_SHORT_RPCS, int)


def _resolve_bridge_provider_lightweight(bridge):
    prov = getattr(bridge, "model_provider", None)
    if isinstance(prov, str) and prov.strip():
        return prov.strip()
    model = getattr(bridge, "model", None)
    if isinstance(model, str) and model.strip():
        parsed_prov, _ = parse_model_spec(model, known_providers=())
        if parsed_prov:
            return parsed_prov
    codex_profile = getattr(bridge, "codex_profile", None)
    if codex_profile or model:
        try:
            channel = resolve_codex_launch_channel(
                model=model,
                model_provider=prov,
                codex_profile=codex_profile,
            )
            if isinstance(channel, dict):
                return channel.get("model_provider") or None
        except Exception:
            pass
    return None


def _acquire_bridge_slot(bridge, *, pool="worker"):
    global _waiting_short_rpcs
    is_short_rpc = pool == "short_rpc"
    bridge._slot_pool = "short_rpc" if is_short_rpc else "worker"
    interrupt_ev = getattr(bridge, "interrupt_requested", None)
    slot_ev = getattr(bridge, "slot_acquired", None)

    if is_short_rpc:
        timeout_secs = SHORT_RPC_SLOT_WAIT_TIMEOUT
        timeout_msg = f"Codex 短查询并发已满，排队等待超过 {timeout_secs:g} 秒"
        deadline = time.monotonic() + timeout_secs
        with _short_rpc_slots:
            _waiting_short_rpcs += 1
            try:
                while not (interrupt_ev is not None and interrupt_ev.is_set()):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise BridgeError(timeout_msg)
                    if len(_active_short_rpcs) < _short_rpc_limit():
                        _active_short_rpcs[bridge] = None
                        if slot_ev is not None:
                            slot_ev.set()
                        return
                    _short_rpc_slots.wait(timeout=remaining)
                bridge._stopped_by_user = True
                raise BridgeError(STOPPED_ERROR)
            finally:
                _waiting_short_rpcs -= 1

    provider = _resolve_bridge_provider_lightweight(bridge)
    bridge._resolved_provider = provider
    lane = concurrency.normalize_lane(getattr(bridge, "lane", None), default=concurrency.LANE_WORKER)
    timeout_secs = BRIDGE_SLOT_WAIT_TIMEOUT
    queued_notice = None
    previous_phase = None
    team_sid = getattr(bridge, "team_root_session_id", None)

    def on_wait(stats):
        nonlocal queued_notice, previous_phase
        bottleneck = stats.get('wait_bottleneck')
        active = stats.get('active_total', 0)
        total = stats.get('limit_total', 0)
        if bottleneck == 'pool_worker':
            detail = (f"后台槽位已满 {stats.get('active_worker', active)}/{stats.get('limit_worker', total)}，"
                      f"前台预留 {stats.get('priority_reserve', max(0, total - stats.get('limit_worker', total)))} 个")
        elif bottleneck == 'pool_priority_pending':
            detail = f"优先保障前台排队，当前在途 {active}/{total}"
        elif bottleneck == 'global_worker':
            parent = stats.get('global_pool') or {}
            detail = f"全局后台槽位已满 {parent.get('active_worker', 0)}/{parent.get('limit_worker', 0)}"
        elif bottleneck == 'extra_pool':
            upstream = stats.get('extra_pool') or {}
            upstream_lane = stats.get('wait_lane', lane)
            if upstream_lane == concurrency.LANE_WORKER and upstream.get('active_total', 0) < upstream.get('limit_total', 0):
                used, limit = upstream.get('active_worker', 0), upstream.get('limit_worker', 0)
            else:
                used, limit = upstream.get('active_total', 0), upstream.get('limit_total', 0)
            detail = f"上游通道 {upstream.get('name', 'Codex')} 槽位已满 {used}/{limit}"
        elif bottleneck == 'pool_total':
            detail = f"总槽位已满，当前在途 {active}/{total}"
        else:
            detail = f"当前在途 {active}/{total}"
        summary = concurrency.codex_throttle_summary()
        reason = summary.get('throttle_reason')
        if reason:
            detail += f"；动态缩容：{reason}，当前/配置上限 {summary.get('effective_limit')}/{summary.get('configured_limit')}"
        queued_notice = f"排队等待 Codex 并发槽位（{detail}，排队 {stats.get('queued', 0)}）…"
        # Use existing visible follow-up state rather than inventing an ignored progress field.
        if team_sid:
            from tatai.core import teams
            previous_phase = ((teams.get_team_session(team_sid) or {}).get('state') or {}).get('phase_label')
            teams.update_team_state(team_sid, phase_label=queued_notice)
        bridge.changed(status="waiting_session", notice=queued_notice)

    try:
        lease = concurrency.acquire_codex_bridge_slot(
            lane=lane,
            provider=provider,
            cancel_event=interrupt_ev,
            timeout=timeout_secs,
            progress_aware=True,
            activity_probe=_latest_active_bridge_activity,
            on_wait=on_wait,
        )
    except concurrency.SlotCancelledError as exc:
        bridge._stopped_by_user = True
        raise BridgeError(STOPPED_ERROR) from exc
    except concurrency.SlotTimeoutError as exc:
        raise BridgeError(str(exc) or f"Codex 并发已满，排队等待超过 {timeout_secs:g} 秒") from exc
    if queued_notice is not None:
        try:
            if team_sid:
                from tatai.core import teams
                state = ((teams.get_team_session(team_sid) or {}).get('state') or {})
                if state.get('phase_label') == queued_notice:
                    teams.update_team_state(team_sid, phase_label=previous_phase)
            bridge.changed(status="running", notice=None)
        except Exception:
            # Progress rendering must never lose a successfully acquired lease.
            pass
    with _bridge_slots:
        bridge._slot_lease = lease
        _active_bridges[bridge] = None
        if slot_ev is not None:
            slot_ev.set()


def bridge_runtime_stats():
    limiter_stats = concurrency.codex_bridge_limiter().stats()
    with _bridge_slots:
        stats = {
            "active_count": len(_active_bridges),
            "max_concurrent": _bridge_limit(),
            "waiting_count": limiter_stats["queued"],
            "active_pids": sorted(pid for pid in _active_bridges.values() if pid is not None),
            "reaped_idle_count": _reaped_idle_count,
            "active_worker": limiter_stats["active_worker"],
            "active_priority": limiter_stats["active_priority"],
            "limit_worker": limiter_stats["limit_worker"],
            "limit_total": limiter_stats["limit_total"],
            "queued": limiter_stats["queued"],
            "total_wait_ms": limiter_stats["total_wait_ms"],
        }
    with _short_rpc_slots:
        stats["short_rpc_active_count"] = len(_active_short_rpcs)
        stats["short_rpc_max_concurrent"] = _short_rpc_limit()
        stats["short_rpc_waiting_count"] = _waiting_short_rpcs
    return stats


AIDEN_LOCAL_PLACEHOLDER_ENV_KEY = "AIDEN_CODEX_APP_PLACEHOLDER"
AIDEN_LOCAL_PLACEHOLDER_VALUE = "aiden-local-placeholder"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _codex_home(codex_home=None):
    return Path(codex_home or os.environ.get("CODEX_HOME") or Path.home() / ".codex")


_PROFILE_LAUNCH_FIELDS = (
    "model_reasoning_effort", "model_supports_reasoning_summaries", "model_catalog_json",
    "model_context_window", "model_auto_compact_token_limit", "model_verbosity",
)
_PROVIDER_LAUNCH_FIELDS = (
    "name", "base_url", "wire_api", "supports_websockets", "requires_openai_auth",
    "env_key", "env_key_instructions", "request_max_retries", "stream_max_retries",
    "stream_idle_timeout_ms",
)
_CREDENTIAL_FIELD_RE = re.compile(r"authorization|token|key|secret|password|credential", re.I)
_BEARER_VALUE_RE = re.compile(r"\bBearer\s+[^ \t\r\n\"',;}\]]+", re.I)
_CREDENTIAL_VALUE_RE = re.compile(
    r"""(?i)(\b[\w.-]*(?:api[-_]?key|token|secret|password|authorization|credential)[\w.-]*["']?\s*[:=]\s*)"""
    r"""(?:"[^"]*"|'[^']*'|[^\s,;&}\]]+)"""
)
_TOKEN_VALUE_RE = re.compile(r"\b(?:sk-[A-Za-z0-9_-]+|(?:eyJ|ghp_|gho_|xox[baprs]-)[A-Za-z0-9_.-]+|[A-Za-z0-9_+/=-]{28,})")


def redact_codex_error(message, *, secrets=()):
    for secret in sorted(set(secrets), key=len, reverse=True):
        if secret:
            message = message.replace(secret, "[已脱敏]")
    message = _BEARER_VALUE_RE.sub("Bearer [已脱敏]", message)
    message = _CREDENTIAL_VALUE_RE.sub(r"\1[已脱敏]", message)
    message = re.sub(r"(https?://)[^/\s@]+@", r"\1[已脱敏]@", message, flags=re.I)
    return _TOKEN_VALUE_RE.sub("[已脱敏]", _redact_compliance_error_links(message))


def _redact_compliance_error_links(message):
    """Strip privacy references without altering ordinary host error codes."""
    # Import lazily to avoid the final_gate / bridge module initialization cycle.
    from tatai.core.compliance_sanitizer import redact_compliance_error
    return redact_compliance_error(message)


def _read_launch_toml(path, *, optional=False):
    try:
        with path.open("rb") as source:
            return tomllib.load(source)
    except FileNotFoundError:
        if optional:
            return None
    except (OSError, ValueError):
        pass
    raise BridgeError(f"无法读取或解析 Codex 配置：{path.name}") from None


def _toml_literal(value):
    if type(value) is bool:
        return "true" if value else "false"
    if type(value) is int:
        return str(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False).replace("\x7f", r"\u007f")
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml_literal(item) for item in value) + "]"
    if isinstance(value, dict):
        return "{" + ", ".join(f"{_toml_literal(key)} = {_toml_literal(item)}" for key, item in value.items()) + "}"
    raise BridgeError("Codex 档案包含不支持的启动参数类型")


def _profile_launch_overrides(profile, provider, wire_model, env):
    if tomllib is None:
        raise BridgeError("加载 Codex 配置档案需要支持 TOML 的 Python 运行时")
    if not _channel_name(profile):
        raise BridgeError("Codex 配置档案名称无效")
    home = _codex_home(env.get("CODEX_HOME")).absolute()
    main = _read_launch_toml(home / "config.toml", optional=True) or {}
    settings = _read_launch_toml(home / f"{profile}.config.toml", optional=True)
    if settings is None:
        profiles = main.get("profiles")
        settings = profiles.get(profile) if isinstance(profiles, dict) else None
        if not isinstance(settings, dict):
            raise BridgeError(f"未找到 Codex 配置档案：{profile}")
    if not _channel_name(provider):
        raise BridgeError("Codex 档案未配置有效的模型服务商")

    global_providers = main.get("model_providers", {})
    local_providers = settings.get("model_providers", {})
    if not isinstance(global_providers, dict) or not isinstance(local_providers, dict):
        raise BridgeError("Codex 档案的服务商配置无效")
    global_settings = global_providers.get(provider, {})
    local_settings = local_providers.get(provider, {})
    if not isinstance(global_settings, dict) or not isinstance(local_settings, dict):
        raise BridgeError("Codex 档案的服务商配置无效")
    if provider != "openai" and provider not in global_providers and provider not in local_providers:
        raise BridgeError(f"未找到 Codex 模型服务商：{provider}")

    overrides = {"model_provider": provider}
    if not wire_model and "model" in settings:
        overrides["model"] = settings["model"]
    for key in _PROFILE_LAUNCH_FIELDS:
        if key in settings:
            overrides[key] = settings[key]
    if "model_reasoning_effort" not in overrides and "reasoning_effort" in settings:
        overrides["model_reasoning_effort"] = settings["reasoning_effort"]
    if catalog := overrides.get("model_catalog_json"):
        if not isinstance(catalog, str):
            raise BridgeError("Codex 档案的模型目录路径无效")
        overrides["model_catalog_json"] = str(home / catalog)

    merged = {**global_settings, **local_settings}
    if provider == "openai" and not merged:
        return overrides, (), {}
    fields = {key: merged[key] for key in _PROVIDER_LAUNCH_FIELDS if key in merged}
    fields["name"] = fields.get("name") or provider
    if "base_url" in fields:
        fields["base_url"] = _safe_channel_url(fields["base_url"])
        if not fields["base_url"]:
            raise BridgeError("Codex 档案的服务商地址无效")
    query = merged.get("query_params")
    if isinstance(query, dict):
        fields["query_params"] = {
            key: value for key, value in query.items()
            if isinstance(value, str) and not _CREDENTIAL_FIELD_RE.search(key) and redact_codex_error(value) == value
        }

    secrets = []
    for config in (global_settings, local_settings):
        if isinstance(config.get("experimental_bearer_token"), str):
            secrets.append(config["experimental_bearer_token"])
    token = merged.get("experimental_bearer_token")
    if token:
        if not isinstance(token, str):
            raise BridgeError("Codex 档案的 Bearer 凭据格式无效")
        env["TOWER_CODEX_PROFILE_BEARER_TOKEN"] = token
        fields["env_key"] = "TOWER_CODEX_PROFILE_BEARER_TOKEN"
    env_headers = merged.get("env_http_headers", {})
    headers = merged.get("http_headers", {})
    if not isinstance(env_headers, dict) or not isinstance(headers, dict):
        raise BridgeError("Codex 档案的请求头配置无效")
    env_headers = dict(env_headers)
    for index, (key, value) in enumerate(headers.items()):
        if not isinstance(value, str):
            raise BridgeError("Codex 档案的请求头配置无效")
        name = f"TOWER_CODEX_PROFILE_HDR_{index}"
        env[name] = value
        env_headers[key] = name
    if env_headers:
        fields["env_http_headers"] = env_headers
    for key in (fields.get("env_key"), *env_headers.values()):
        if isinstance(key, str) and env.get(key):
            secrets.append(env[key])
    # Clear any inherited static credentials before loading the allowlisted provider fields.
    if "." in provider:
        # Codex splits override paths at dots, even inside quotes. A TOML
        # inline table preserves a literal dotted provider name.
        overrides["model_providers"] = {provider: fields}
    else:
        prefix = f"model_providers.{provider}"
        overrides[prefix] = {}
        overrides.update({f"{prefix}.{key}": value for key, value in fields.items()})
    return overrides, tuple(filter(None, secrets)), fields


def _read_codex_channel_toml(path):
    try:
        source = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None
    if tomllib is not None:
        try:
            return tomllib.loads(source)
        except ValueError:
            pass
    # Limit fallback to simple quoted scalar assignments. Never interpret
    # text inside a multiline string as a configuration section.
    data = {section: {} for section in _CHANNEL_SECTIONS}
    target = data
    keys = (*_PROFILE_KEYS, "name")
    for line in source.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if '"""' in line or "'''" in line:
            return None
        if line.startswith("["):
            header = _CHANNEL_HEADER_RE.fullmatch(line)
            target = None
            if header:
                section, *names = header.groups()
                name = next(name for name in names if name is not None)
                if CHANNEL_NAME_RE.fullmatch(name):
                    target = data[section].setdefault(name, {})
                    keys = (*_PROVIDER_KEYS, "name") if section == "model_providers" else (*_PROFILE_KEYS, "name")
        elif target is not None:
            assignment = _CHANNEL_VALUE_RE.fullmatch(line)
            if assignment and assignment[1] in keys:
                target[assignment[1]] = assignment[2] if assignment[2] is not None else assignment[3]
    return data


def _channel_name(value):
    return isinstance(value, str) and CHANNEL_NAME_RE.fullmatch(value) is not None


def _safe_channel_url(value):
    if not isinstance(value, str):
        return ""
    try:
        url = urlsplit(value.strip())
        if url.scheme in ("http", "https") and url.hostname:
            host = url.netloc.rsplit("@", 1)[-1]
            return urlunsplit((url.scheme, host, url.path, "", "")).rstrip("/")
    except ValueError:
        pass
    return ""


def _provider_metadata(data, source):
    section = data.get("model_providers")
    if not isinstance(section, dict):
        return {}
    providers = {}
    for name, settings in section.items():
        if not _channel_name(name) or not isinstance(settings, dict):
            continue
        entry = {"id": name, "source": source}
        for key in ("wire_api", "env_key"):
            value = settings.get(key)
            if _channel_name(value):
                entry[key] = value
        url = _safe_channel_url(settings.get("base_url"))
        if url:
            entry["base_url"] = url
        providers[name] = entry
    return providers


def _profile_metadata(name, settings, source, providers):
    entry = {"id": name, "source": source}
    provider = settings.get("model_provider")
    if _channel_name(provider):
        entry["model_provider"] = provider
        info = providers.get(provider, {})
        entry.update({key: info[key] for key in _PROVIDER_KEYS if key in info})
    model = settings.get("model")
    if isinstance(model, str):
        entry["model"] = model.strip()
    effort = settings.get("model_reasoning_effort", settings.get("reasoning_effort"))
    if _channel_name(effort):
        entry["reasoning_effort"] = effort
    return entry


def _profile_providers(data, global_providers):
    local_providers = _provider_metadata(data, "file")
    return {
        name: {**global_providers.get(name, {}), **info}
        for name, info in local_providers.items()
    }


def is_agentplan_model(model_or_item):
    """Recognize disabled Plan models without changing lexical model parsing."""
    if isinstance(model_or_item, dict):
        if any(str(model_or_item.get(key) or "").strip().lower() == "plan"
               for key in ("source", "owned_by")):
            return True
        model_or_item = model_or_item.get("id", "")
    model = str(model_or_item or "").strip().lower()
    return any(part.strip() == "agentplan" for part in model.split("/")[:-1])


def is_agentplan_channel(channel_id="", *, name="", model_provider=""):
    """Recognize Plan channel labels, including normalized human-readable names."""
    return any("agentplan" in value or "agent-plan" in value or value == "ark-connector" for value in (
        re.sub(r"[_\s]+", "-", str(item or "").strip().lower())
        for item in (channel_id, name, model_provider)
    ))


def _read_codex_channels(codex_home):
    home = _codex_home(codex_home)
    main = _read_codex_channel_toml(home / "config.toml") or {}

    def blocked_providers(data):
        section = data.get("model_providers") or {}
        if not isinstance(section, dict):
            return set()
        return {pid for pid, info in section.items()
                if isinstance(info, dict) and is_agentplan_channel(pid, name=info.get("name"))}

    blocked = blocked_providers(main)
    providers = {pid: info for pid, info in _provider_metadata(main, "config").items()
                 if pid not in blocked}

    def allowed_profile(name, settings, denied):
        return (_channel_name(name) and isinstance(settings, dict)
                and not is_agentplan_channel(name, name=settings.get("name"),
                                             model_provider=settings.get("model_provider"))
                and settings.get("model_provider") not in denied
                and not is_agentplan_model(settings.get("model")))

    embedded = main.get("profiles")
    profiles = {
        name: _profile_metadata(name, settings, "config", providers)
        for name, settings in embedded.items()
        if allowed_profile(name, settings, blocked)
    } if isinstance(embedded, dict) else {}
    scoped_providers = {}
    for path in sorted(home.glob("*.config.toml")):
        name = path.name[:-len(".config.toml")]
        if not _channel_name(name) or not path.is_file():
            continue
        data = _read_codex_channel_toml(path)
        if data is None:
            continue
        denied = blocked | blocked_providers(data)
        scoped = {pid: info for pid, info in _profile_providers(data, providers).items()
                  if pid not in denied}
        scoped_providers[name] = scoped
        if allowed_profile(name, data, denied):
            profiles[name] = _profile_metadata(name, data, "file", {**providers, **scoped})
        else:
            profiles.pop(name, None)
    return profiles, providers, scoped_providers


def codex_configured_channels(codex_home=None) -> dict:
    profiles, providers, scoped_providers = _read_codex_channels(codex_home)
    for scoped in scoped_providers.values():
        for name, info in scoped.items():
            providers.setdefault(name, info)
    return {
        "profiles": [profiles[name] for name in sorted(profiles)],
        "providers": [providers[name] for name in sorted(providers)],
    }


def resolve_codex_profile(profile_name, codex_home=None):
    if _channel_name(profile_name):
        return _read_codex_channels(codex_home)[0].get(profile_name)
    return None


def resolve_codex_provider(provider_name, codex_home=None):
    if _channel_name(provider_name):
        return next((info for info in codex_configured_channels(codex_home)["providers"]
                     if info["id"] == provider_name), None)
    return None


def _read_aiden_gw_provider_settings(codex_home=None):
    """Read `[model_providers.aiden_gw]` base_url and optional env_key from ~/.codex/config.toml."""
    cfg = _codex_home(codex_home) / "config.toml"
    try:
        text = cfg.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return {}
    m = re.search(r"^\s*\[model_providers\.aiden_gw\]\s*$", text, re.MULTILINE)
    if not m:
        return {}
    rest = text[m.end():]
    next_sec = re.search(r"^\s*\[", rest, re.MULTILINE)
    section = rest[:next_sec.start()] if next_sec else rest
    result = {}
    bm = re.search(r'^\s*base_url\s*=\s*(["\x27])([^"\x27]+)\1', section, re.MULTILINE)
    if bm:
        url = bm.group(2).strip().rstrip("/")
        if url:
            result["base_url"] = url
    em = re.search(r'^\s*env_key\s*=\s*(["\x27])([^"\x27]+)\1', section, re.MULTILINE)
    if em:
        env_key = em.group(2).strip()
        if env_key:
            result["env_key"] = env_key
    return result


def _read_aiden_gw_config():
    """Read `[model_providers.aiden_gw]` base_url from ~/.codex/config.toml if configured."""
    return _read_aiden_gw_provider_settings().get("base_url")


def _apply_aiden_placeholder_env(env, *, aiden_cfg=None):
    """Inject local Aiden placeholder env var ONLY for loopback aiden_gw + AIDEN_CODEX_APP_PLACEHOLDER."""
    cfg = _read_aiden_gw_provider_settings() if aiden_cfg is None else (aiden_cfg or {})
    base_url = cfg.get("base_url") if isinstance(cfg, dict) else None
    env_key = cfg.get("env_key") if isinstance(cfg, dict) else None
    if env_key != AIDEN_LOCAL_PLACEHOLDER_ENV_KEY or not base_url:
        return env
    host = (urlparse(base_url).hostname or "").strip().lower()
    if host not in _LOOPBACK_HOSTS:
        return env
    if not str(env.get(AIDEN_LOCAL_PLACEHOLDER_ENV_KEY) or "").strip():
        env[AIDEN_LOCAL_PLACEHOLDER_ENV_KEY] = AIDEN_LOCAL_PLACEHOLDER_VALUE
    return env


def _find_aiden_bin():
    """Locate the aiden CLI, honoring PATH first, then ~/.local/bin, then system bin dirs."""
    aiden_bin = shutil.which("aiden")
    if aiden_bin:
        return aiden_bin
    local_candidate = Path.home() / ".local" / "bin" / "aiden"
    if local_candidate.is_file() and os.access(local_candidate, os.X_OK):
        return str(local_candidate)
    if not os.environ.get("TATAI_TEST_GUARD_LOG"):
        for fallback in (Path("/opt/homebrew/bin/aiden"), Path("/usr/local/bin/aiden")):
            if fallback.is_file() and os.access(fallback, os.X_OK):
                return str(fallback)
    return None


def _ensure_aiden_gateway_running(base_url):
    """Ensure local `aiden x gateway` is listening when base_url points to loopback."""
    parsed = urlparse(base_url or "")
    host = parsed.hostname or ""
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if host not in {"127.0.0.1", "localhost", "::1"}:
        return True
    def _open():
        try:
            with socket.create_connection((host, port), timeout=0.4):
                return True
        except OSError:
            return False
    if _open():
        with _AIDEN_ROUTE_LOCK:
            _AIDEN_ENSURE_STATE["last_failed_at"] = 0.0
            _AIDEN_ENSURE_STATE["last_error"] = None
        return True
    aiden_bin = _find_aiden_bin()
    if not aiden_bin:
        with _AIDEN_ROUTE_LOCK:
            _AIDEN_ENSURE_STATE["last_error"] = "aiden binary not found"
        return False
    try:
        subprocess.Popen(
            [aiden_bin, "x", "gateway"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    except OSError as exc:
        with _AIDEN_ROUTE_LOCK:
            _AIDEN_ENSURE_STATE["last_error"] = f"spawn failed: {exc}"
        return False
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if _open():
            with _AIDEN_ROUTE_LOCK:
                _AIDEN_ENSURE_STATE["last_failed_at"] = 0.0
                _AIDEN_ENSURE_STATE["last_error"] = None
            return True
        time.sleep(0.2)
    with _AIDEN_ROUTE_LOCK:
        _AIDEN_ENSURE_STATE["last_error"] = "aiden gateway did not start listening within 5s"
    return False


_ORIG_ENSURE_AIDEN_GATEWAY_RUNNING = _ensure_aiden_gateway_running
AIDEN_GATEWAY_ENSURE_COOLDOWN_SECS = 60.0
_AIDEN_ENSURE_STATE = {"last_failed_at": 0.0, "last_error": None}


_AIDEN_MODEL_CACHE = {"ts": 0.0, "models": [], "ids": set()}
AIDEN_NEON_MODEL = "gemini-4-neon"
AIDEN_GW_PROVIDER = "aiden_gw"
ABUNDANT_POOL_PROVIDERS = (AIDEN_GW_PROVIDER,)
AIDEN_GEMINI_MODEL = f"{AIDEN_GW_PROVIDER}/{AIDEN_NEON_MODEL}"
AIDEN_61_PRIMARY_MODEL = "aiden_gw/gpt-6.1-sol"
AIDEN_61_AIU_FALLBACK_MODEL = "aiden_gw/aiu-gpt-6.1-sol"
AIDEN_61_FALLBACK_MODEL = AIDEN_61_AIU_FALLBACK_MODEL
AIDEN_61_FALLBACK_MODELS = (AIDEN_61_AIU_FALLBACK_MODEL, "aiden_gw/team-gpt-6.1")
AIDEN_61_MIN_QUOTA_PERCENT = 2.0
AIDEN_61_COOLDOWN_SECS = 600.0
_AIDEN_ROUTE_LOCK = threading.Lock()
_AIDEN_GEMINI_START_LOCK = threading.Lock()
_AIDEN_GATEWAY_START_LOCK = _AIDEN_GEMINI_START_LOCK
_AIDEN_RAW_IDS_CACHE = {"ts": 0.0, "ids": frozenset(), "ttl": 0.0}
_AIDEN_QUOTA_PCT_CACHE = {}
_AIDEN_MODEL_COOLDOWNS = {}
_AIDEN_QUEUE_OR_QUOTA_ERROR_RE = re.compile(
    r"(?<![a-z0-9])(?:"
    r"queu(?:e|es|ed|ing)|busy|overload(?:ed|ing)?"
    r"|rate[\s_-]*limit(?:ed|ing|s)?|too\s+many\s+requests"
    r"|429|502|503|504"
    r"|quota|balance|credits?|insufficient|exhausted|capacity"
    r"|timed?\s*out|timeout"
    r"|connection[\s_-]*refused|econnrefused"
    r"|bad[\s_-]*gateway|service[\s_-]*unavailable|gateway[\s_-]*timeout"
    r"|aiden[\s_-]*(?:gateway|gw)[\s_-]*(?:unavailable|unconfigured|offline|down)"
    r")(?![a-z0-9])"
    r"|排队|拥堵|繁忙|过载|余额不足|额度不足|额度已用完|配额|限流|网关不可用|网关未配置",
    re.IGNORECASE,
)
# Tower-local Codex process pool / startup / cancellation errors must NOT be
# misclassified as Aiden gateway outages (otherwise local concurrency pressure
# triggers global Aiden cooldown and sticky downgrade to slower models).
_LOCAL_CODEX_BRIDGE_ERROR_RE = re.compile(
    r"Codex\s*(?:短查询)?并发已满"
    r"|Codex\s*创建(?:子会话|任务)超时"
    r"|Codex\s*进程已退出"
    r"|Codex\s*App\s*Server\s*(?:已退出|连接已关闭|响应超时)"
    r"|等待\s*Codex\s*App\s*Server\s*响应超时"
    r"|已在看板上(?:停止|拒绝)"
    r"|协同任务已停止|用户已停止|已被用户取消|拒绝了本次授权",
    re.IGNORECASE,
)
# Pure Python programming/logic exceptions inside Tower itself are not Aiden
# model/gateway unavailability signals.
_INTERNAL_PYTHON_ERROR_RE = re.compile(
    r"^\s*(?:SyntaxError|TypeError|NameError|KeyError|AttributeError"
    r"|IndentationError|ImportError|ModuleNotFoundError|AssertionError"
    r"|IndexError|ZeroDivisionError|UnboundLocalError)\s*:"
    r"|^\s*ValueError\s*:\s*invalid\s+literal\b",
    re.IGNORECASE,
)


def _aiden_gateway_origin(base_url):
    parsed = urlparse(base_url or "")
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}"
    return re.sub(r"/v\d+/?$", "", (base_url or "").strip().rstrip("/"))


def _is_loopback_base_url(base_url):
    parsed = urlparse(base_url or "")
    return (parsed.hostname or "").lower() in {"127.0.0.1", "localhost", "::1"}


def _loopback_listening(base_url, timeout=0.35):
    parsed = urlparse(base_url or "")
    host = parsed.hostname or ""
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _finite_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def _parse_aiden_epoch_seconds(ms_value, text_value=None):
    num = _finite_number(ms_value)
    if num is not None and num > 0:
        return num / 1000.0 if num >= 1e11 else num
    if isinstance(text_value, str) and text_value.strip():
        raw = text_value.strip()
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                return parsed.astimezone().timestamp()
            return parsed.timestamp()
        except (ValueError, OverflowError):
            pass
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S"):
            try:
                return datetime.strptime(raw, fmt).astimezone().timestamp()
            except (ValueError, OverflowError):
                pass
    return None


def _extract_aiden_quota_window(item):
    if not isinstance(item, dict):
        return None
    remaining = _finite_number(item.get("quota_available_percent"))
    if remaining is None:
        remaining = _finite_number(item.get("quota_remaining_percent"))
    if remaining is None:
        rem_tok = _finite_number(item.get("remaining_tokens"))
        lim_tok = _finite_number(item.get("limit_tokens"))
        if rem_tok is not None and lim_tok is not None and lim_tok > 0:
            remaining = (rem_tok / lim_tok) * 100.0
    if remaining is None:
        return None
    remaining = round(max(0.0, min(100.0, remaining)), 2)

    hours = _finite_number(item.get("quota_window_hours"))
    if hours is None or hours <= 0:
        hours = 24.0
    duration_mins = max(1, int(round(hours * 60)))
    if duration_mins % 60 == 0:
        whole_hours = duration_mins // 60
        window_label = f"{whole_hours} 小时"
        short_label = f"{whole_hours}h"
    else:
        window_label = f"{duration_mins} 分钟"
        short_label = f"{duration_mins}m"

    window = {
        "windowDurationMins": duration_mins,
        "windowLabel": window_label,
        "shortWindowLabel": short_label,
        "remainingPercent": remaining,
    }
    resets_at = _parse_aiden_epoch_seconds(
        item.get("quota_reset_time_ms"),
        item.get("quota_reset_time") or item.get("quota_next_refresh_time"),
    )
    if resets_at is not None:
        window["resetsAt"] = resets_at
    window_start = _parse_aiden_epoch_seconds(
        item.get("window_start_time_ms"),
        item.get("window_start_time"),
    )
    if window_start is not None:
        window["windowStartAt"] = window_start
    release_mode = item.get("quota_release_mode")
    if isinstance(release_mode, str) and release_mode.strip():
        window["releaseMode"] = release_mode.strip()
    return window


def _fetch_aiden_json(url, timeout=2.5):
    req = urllib.request.Request(
        url,
        headers={"Accept": "application/json", "Accept-Encoding": "identity"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="ignore"))


def aiden_model_usage_limits(model_id=AIDEN_NEON_MODEL, force=False):
    """Read the 24h rolling/fixed quota window for an Aiden Gateway model (default: gemini-4-neon)."""
    target = (model_id or AIDEN_NEON_MODEL).strip() or AIDEN_NEON_MODEL
    base_url = _read_aiden_gw_config()
    result = {
        "installed": False,
        "configured": False,
        "model": target,
        "displayName": "Gemini Neon" if target == AIDEN_NEON_MODEL else target,
        "provider": "aiden_gw",
        "windows": [],
        "updatedAt": time.time(),
    }
    if not base_url:
        return result

    result["installed"] = True
    result["configured"] = True
    if _is_loopback_base_url(base_url):
        if force:
            if not _ensure_aiden_gateway_running(base_url):
                result["gatewayOffline"] = True
                return result
        elif not _loopback_listening(base_url):
            result["gatewayOffline"] = True
            return result

    origin = _aiden_gateway_origin(base_url)
    target_lower = target.lower()
    candidate = None
    last_error = None

    quota_url = f"{origin}/v2/quota?model={quote(target, safe='')}"
    if force:
        quota_url += "&refresh=true"
    try:
        payload = _fetch_aiden_json(quota_url, timeout=2.5)
        rows = payload.get("data") if isinstance(payload, dict) else None
        if isinstance(rows, list):
            for row in rows:
                if not isinstance(row, dict):
                    continue
                name = str(row.get("model") or row.get("id") or "").strip().lower()
                if name == target_lower:
                    candidate = row
                    break
    except (urllib.error.URLError, OSError, ValueError) as exc:
        last_error = str(exc)

    if candidate is None:
        try:
            payload = _fetch_aiden_json(f"{base_url}/models", timeout=2.5)
            rows = payload.get("data") if isinstance(payload, dict) else None
            if isinstance(rows, list):
                for row in rows:
                    if isinstance(row, dict) and str(row.get("id") or "").strip().lower() == target_lower:
                        candidate = row
                        break
        except (urllib.error.URLError, OSError, ValueError) as exc:
            last_error = str(exc)

    window = _extract_aiden_quota_window(candidate)
    if window is not None:
        result["windows"] = [window]
        result["gatewayOffline"] = False
        result["updatedAt"] = time.time()
        rem = _finite_number(window.get("remainingPercent"))
        if rem is None:
            used = _finite_number(window.get("usedPercent"))
            if used is not None:
                rem = max(0.0, 100.0 - float(used))
        if rem is not None and float(rem) >= AIDEN_RECOVERY_MIN_QUOTA_PERCENT:
            record_aiden_recovery(model=target, reason="quota_window_recovered", at=result["updatedAt"])
        return result

    if last_error:
        result["error"] = last_error[:300]
    return result


def aiden_gateway_models(existing_ids=()):
    """Discover extra models exposed by local `[model_providers.aiden_gw]` without overriding official models."""
    base_url = _read_aiden_gw_config()
    if not base_url:
        return []
    now = time.time()
    raw_items = None
    if _AIDEN_MODEL_CACHE["models"] and now - _AIDEN_MODEL_CACHE["ts"] < 120:
        raw_items = _AIDEN_MODEL_CACHE["models"]
    else:
        try:
            req = urllib.request.Request(f"{base_url}/models", headers={"Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=1.5) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="ignore"))
                if isinstance(data, dict) and isinstance(data.get("data"), list):
                    raw_items = [x for x in data["data"] if isinstance(x, dict) and isinstance(x.get("id"), str)]
        except Exception:
            raw_items = None
        if raw_items is None:
            cat = Path.home() / ".aiden" / "codex-app" / "model-catalog.json"
            try:
                data = json.loads(cat.read_text(encoding="utf-8", errors="ignore"))
                if isinstance(data, dict) and isinstance(data.get("data"), list):
                    raw_items = [x for x in data["data"] if isinstance(x, dict) and isinstance(x.get("id"), str)]
                elif isinstance(data, list):
                    raw_items = [x for x in data if isinstance(x, dict) and isinstance(x.get("id"), str)]
            except Exception:
                raw_items = None
        if not raw_items:
            raw_items = [{"id": "gemini-4-neon", "display_name": "gemini-4-neon", "reasoning_effort": "high"}]
        _AIDEN_MODEL_CACHE["ts"] = now
    raw_items = [item for item in raw_items if not is_agentplan_model(item)]
    _AIDEN_MODEL_CACHE["models"] = raw_items
    _AIDEN_MODEL_CACHE["ids"] = {x["id"] for x in raw_items if x.get("id")}

    official = set(existing_ids or ())
    ordered = sorted(
        raw_items,
        key=lambda x: (0 if "gemini-4-neon" in x.get("id", "").lower() else 1, x.get("id", "")),
    )
    out = []
    for item in ordered:
        mid = item.get("id", "").strip()
        if not mid or mid in official or item.get("visible") is False:
            continue
        display = (item.get("display_name") or mid).strip()
        out.append({
            "id": mid,
            "name": f"{display} (Aiden)",
            "efforts": ["low", "medium", "high", "xhigh", "max"],
            "default_effort": item.get("reasoning_effort") or "high",
            "model_provider": "aiden_gw",
        })
    return out


def parse_model_spec(model_spec, *, known_providers=None):
    """Split a recognized provider prefix while preserving slash-bearing model IDs."""
    mid = (model_spec or "").strip() if isinstance(model_spec, str) else str(model_spec or "").strip()
    prefix, slash, wire = mid.partition("/")
    if slash and _channel_name(prefix):
        if prefix.lower() == AIDEN_GW_PROVIDER:
            return (AIDEN_GW_PROVIDER, wire.strip()) if wire.strip() else (None, "")
        if known_providers is None:
            known_providers = {item["id"] for item in codex_configured_channels()["providers"]}
        if prefix in known_providers and wire.strip():
            return (prefix, wire.strip())
    return (None, mid)


def resolve_model_provider(model_id, *, codex_home=None):
    """Return `'aiden_gw'` when `model_id` should route through the optional Aiden Gateway."""
    explicit_provider, wire_model = parse_model_spec(model_id, known_providers=())
    prefix, separator, _ = str(model_id or "").partition("/")
    if (not wire_model or is_agentplan_model(wire_model) or is_agentplan_model(model_id)
            or (separator and is_agentplan_channel(prefix))):
        return None
    base_url = (
        _read_aiden_gw_config() if codex_home is None
        else _read_aiden_gw_provider_settings(codex_home).get("base_url")
    )
    if not base_url:
        return None
    if explicit_provider == AIDEN_GW_PROVIDER:
        return AIDEN_GW_PROVIDER
    low = wire_model.lower()
    if low.startswith(("gpt-", "o1", "o3", "o4", "codex-")):
        return None
    if low.startswith(("gemini-", "doubao-", "ark-", "dycoder", "aiu-", "team-gpt-")):
        return "aiden_gw"
    if wire_model in _AIDEN_MODEL_CACHE["ids"]:
        return "aiden_gw"
    return None


def resolve_model_provider_and_wire_model(model_id):
    """Return `(provider, wire_model)` for `model_id`."""
    return (resolve_model_provider(model_id), parse_model_spec(model_id, known_providers=())[1])


def resolve_codex_launch_channel(*, model=None, model_provider=None, codex_profile=None, codex_home=None) -> dict:
    profile = codex_profile or ""
    provider = model_provider or ""
    prefix, separator, _ = str(model or "").partition("/")
    if (is_agentplan_model(model) or is_agentplan_channel(profile, model_provider=provider)
            or (separator and is_agentplan_channel(prefix))):
        raise BridgeError("Agent Plan 渠道已停用")
    for value, label in ((profile, "配置档案"), (provider, "模型服务商")):
        if value and not _channel_name(value):
            raise BridgeError(f"Codex {label}名称无效")

    profiles, providers, scoped_providers = _read_codex_channels(codex_home)
    profile_info = profiles.get(profile)
    known_providers = set(providers)
    for scoped in scoped_providers.values():
        known_providers.update(scoped)
    prefix, wire_model = parse_model_spec(model, known_providers=known_providers)
    provider = provider or prefix or (profile_info or {}).get("model_provider") or ""
    if not profile and not provider:
        provider = resolve_model_provider(model, codex_home=codex_home) or ""
    provider_info = scoped_providers.get(profile, {}).get(provider) or providers.get(provider)
    return {
        "codex_profile": profile, "model_provider": provider, "wire_model": wire_model,
        "profile_info": profile_info, "provider_info": provider_info,
        "is_official": not (profile or provider),
    }


def aiden_gateway_raw_model_ids(force=False):
    """Return raw model IDs advertised by `[model_providers.aiden_gw]` `/models` without filtering official IDs."""
    base_url = _read_aiden_gw_config()
    if not base_url:
        return frozenset()
    now = time.time()
    with _AIDEN_ROUTE_LOCK:
        if (
            not force
            and _AIDEN_RAW_IDS_CACHE["ttl"] > 0.0
            and (now - _AIDEN_RAW_IDS_CACHE["ts"]) < _AIDEN_RAW_IDS_CACHE["ttl"]
        ):
            return _AIDEN_RAW_IDS_CACHE["ids"]
    if _is_loopback_base_url(base_url) and not _loopback_listening(base_url):
        with _AIDEN_ROUTE_LOCK:
            _AIDEN_RAW_IDS_CACHE["ts"] = time.time()
            _AIDEN_RAW_IDS_CACHE["ids"] = frozenset()
            _AIDEN_RAW_IDS_CACHE["ttl"] = 15.0
        return frozenset()
    ids = frozenset()
    try:
        data = _fetch_aiden_json(f"{base_url}/models", timeout=1.5)
        rows = data.get("data") if isinstance(data, dict) else None
        if isinstance(rows, list):
            ids = frozenset(
                item["id"].strip()
                for item in rows
                if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"].strip()
                and not is_agentplan_model(item)
            )
    except Exception:
        ids = frozenset()
    ttl = 60.0 if ids else 15.0
    with _AIDEN_ROUTE_LOCK:
        _AIDEN_RAW_IDS_CACHE["ts"] = time.time()
        _AIDEN_RAW_IDS_CACHE["ids"] = ids
        _AIDEN_RAW_IDS_CACHE["ttl"] = ttl
    return ids


_ORIG_AIDEN_GATEWAY_RAW_MODEL_IDS = aiden_gateway_raw_model_ids


def _aiden_model_quota_available_percent(base_url, wire_model, *, force=False):
    """Return available quota percent for `wire_model`, or `None` on fail-open / missing endpoint."""
    wire = (wire_model or "").strip()
    if not base_url or not wire:
        return None
    cache_key = (str(base_url).strip(), wire.lower())
    now = time.time()
    with _AIDEN_ROUTE_LOCK:
        cached = _AIDEN_QUOTA_PCT_CACHE.get(cache_key)
        if not force and cached is not None and (now - cached["ts"]) < 60.0:
            return cached["pct"]

    pct = None
    try:
        origin = _aiden_gateway_origin(base_url)
        payload = _fetch_aiden_json(f"{origin}/v2/quota?model={quote(wire, safe='')}", timeout=1.5)
        rows = payload.get("data") if isinstance(payload, dict) else None
        if isinstance(rows, dict):
            rows = [rows]
        elif rows is None and isinstance(payload, dict) and (payload.get("model") or payload.get("id")):
            rows = [payload]
        if isinstance(rows, list):
            wire_lower = wire.lower()
            match = None
            for row in rows:
                if not isinstance(row, dict):
                    continue
                name = str(row.get("model") or row.get("id") or "").strip().lower()
                if name == wire_lower:
                    match = row
                    break
            if match is not None:
                for key in ("quota_available_percent", "remaining_percent", "available_percent"):
                    num = _finite_number(match.get(key))
                    if num is not None:
                        pct = float(num)
                        break
                if pct is None:
                    win = _extract_aiden_quota_window(match)
                    if isinstance(win, dict):
                        rem = _finite_number(win.get("remainingPercent"))
                        if rem is not None:
                            pct = float(rem)
                        else:
                            used = _finite_number(win.get("usedPercent"))
                            if used is not None:
                                pct = max(0.0, 100.0 - float(used))
    except Exception:
        pct = None

    fetched_at = time.time()
    with _AIDEN_ROUTE_LOCK:
        _AIDEN_QUOTA_PCT_CACHE[cache_key] = {"ts": fetched_at, "pct": pct}
    if pct is not None and pct >= AIDEN_RECOVERY_MIN_QUOTA_PERCENT:
        record_aiden_recovery(model=wire, reason="quota_pct_recovered", at=fetched_at)
    return pct


AIDEN_RECOVERY_MIN_QUOTA_PERCENT = 15.0
_AIDEN_LAST_RECOVERY_AT = {"channels": {}, "models": {}}


def aiden_channel_for_model(model_spec):
    """Map an Aiden model spec or wire name to `'aiden_gemini'` or `'aiden_codex'`, else `None`."""
    prefix, separator, _ = str(model_spec or "").partition("/")
    if is_agentplan_model(model_spec) or (separator and is_agentplan_channel(prefix)):
        return None
    prov, wire = parse_model_spec(model_spec)
    low = (wire or str(model_spec or "")).strip().lower()
    if not low:
        return None
    if low in {AIDEN_NEON_MODEL, AIDEN_GEMINI_MODEL} or low.startswith("gemini-"):
        return "aiden_gemini"
    if prov == AIDEN_GW_PROVIDER or low in {"gpt-6.1-sol", "team-gpt-6.1"} or low.startswith(("team-gpt-", "aiu-gpt-")):
        return "aiden_codex"
    return None


def _aiden_model_recovery_keys(model_spec):
    prov, wire = parse_model_spec(model_spec)
    raw = str(model_spec or "").strip().lower()
    keys = set()
    if raw:
        keys.add(raw)
    w = (wire or "").strip().lower()
    if w:
        keys.add(w)
        if prov == AIDEN_GW_PROVIDER or aiden_channel_for_model(w) is not None:
            keys.add(f"{AIDEN_GW_PROVIDER}/{w}")
    return keys


def record_aiden_recovery(*, channel=None, model=None, reason="", at=None):
    """Passively record that an Aiden channel/model succeeded or showed recovered 24h quota."""
    ts = float(time.time() if at is None else at)
    clean_ch = str(channel).strip().lower() if isinstance(channel, str) and channel.strip() else None
    if clean_ch is None and model:
        clean_ch = aiden_channel_for_model(model)
    model_keys = _aiden_model_recovery_keys(model) if model else set()
    if clean_ch == "aiden_gemini":
        model_keys.update(_aiden_model_recovery_keys(AIDEN_GEMINI_MODEL))
    if not clean_ch and not model_keys:
        return ts
    with _AIDEN_ROUTE_LOCK:
        if clean_ch:
            prev_ch = _AIDEN_LAST_RECOVERY_AT["channels"].get(clean_ch, 0.0)
            if ts > prev_ch:
                _AIDEN_LAST_RECOVERY_AT["channels"][clean_ch] = ts
        for key in model_keys:
            prev_m = _AIDEN_LAST_RECOVERY_AT["models"].get(key, 0.0)
            if ts > prev_m:
                _AIDEN_LAST_RECOVERY_AT["models"][key] = ts
            if reason == "success":
                _AIDEN_MODEL_COOLDOWNS.pop(key, None)
    return ts


def get_aiden_last_recovery_at(*, channel=None, model=None):
    """Return the latest passive recovery epoch timestamp for `channel` or `model` (0.0 if none)."""
    clean_ch = str(channel).strip().lower() if isinstance(channel, str) and channel.strip() else None
    model_keys = _aiden_model_recovery_keys(model) if model else set()
    best = 0.0
    with _AIDEN_ROUTE_LOCK:
        if clean_ch:
            best = max(best, float(_AIDEN_LAST_RECOVERY_AT["channels"].get(clean_ch, 0.0)))
        for key in model_keys:
            best = max(best, float(_AIDEN_LAST_RECOVERY_AT["models"].get(key, 0.0)))
    return best


def clear_aiden_recovery_state():
    """Reset in-memory passive Aiden recovery timestamps (primarily for isolated tests)."""
    with _AIDEN_ROUTE_LOCK:
        _AIDEN_LAST_RECOVERY_AT["channels"].clear()
        _AIDEN_LAST_RECOVERY_AT["models"].clear()


def _aiden_model_cooldown_keys(model_spec):
    raw = str(model_spec or "").strip().lower()
    if not raw:
        return []
    _, wire = parse_model_spec(model_spec, known_providers=())
    keys = []

    def _add(k):
        if k and k not in keys:
            keys.append(k)

    _add(raw)
    w = (wire or "").strip().lower()
    if w:
        _add(w)
        _add(f"{AIDEN_GW_PROVIDER}/{w}")
    return keys


def mark_aiden_model_cooldown(model_spec, *, reason="", ttl_secs=AIDEN_61_COOLDOWN_SECS, until=None):
    """Put `model_spec` into temporary cooldown and return the expiry epoch timestamp."""
    keys = _aiden_model_cooldown_keys(model_spec)
    if until is not None:
        exp = float(until)
    else:
        exp = time.time() + max(1.0, float(ttl_secs))
    if keys:
        entry = {"until": exp, "reason": str(reason or "")}
        with _AIDEN_ROUTE_LOCK:
            for key in keys:
                _AIDEN_MODEL_COOLDOWNS[key] = dict(entry)
    return exp


def get_aiden_model_cooldown_info(model_spec):
    """Return unexpired `{'until': float, 'reason': str}` for `model_spec`, pruning expired entries."""
    keys = _aiden_model_cooldown_keys(model_spec)
    if not keys:
        return None
    now = time.time()
    best = None
    with _AIDEN_ROUTE_LOCK:
        for key in keys:
            entry = _AIDEN_MODEL_COOLDOWNS.get(key)
            if not entry:
                continue
            until = float(entry.get("until") or 0.0)
            if until > now:
                if best is None or until > best["until"]:
                    best = {"until": until, "reason": str(entry.get("reason") or "")}
            else:
                _AIDEN_MODEL_COOLDOWNS.pop(key, None)
    return best


def is_aiden_model_in_cooldown(model_spec):
    """Return True if `model_spec` is currently in cooldown, pruning expired entries."""
    return get_aiden_model_cooldown_info(model_spec) is not None


def clear_aiden_model_cooldown(model_spec):
    """Clear cooldown keys and quota cache for a single Aiden model; return True if a cooldown entry was removed."""
    keys = _aiden_model_cooldown_keys(model_spec)
    _, parsed_wire = parse_model_spec(model_spec, known_providers=())
    wire_lower = (parsed_wire or str(model_spec or "")).strip().lower()
    removed = False
    with _AIDEN_ROUTE_LOCK:
        for key in keys:
            if _AIDEN_MODEL_COOLDOWNS.pop(key, None) is not None:
                removed = True
        if wire_lower:
            for cache_key in list(_AIDEN_QUOTA_PCT_CACHE.keys()):
                if isinstance(cache_key, tuple) and len(cache_key) >= 2 and str(cache_key[1]).lower() == wire_lower:
                    _AIDEN_QUOTA_PCT_CACHE.pop(cache_key, None)
    return removed


_AIDEN_QUOTA_EXHAUSTION_REASON_RE = re.compile(
    r"quota|exhausted|balance|insufficient|credits?|daily[\s_-]*limit|daily_exhausted|额度|配额|余额",
    re.IGNORECASE,
)
_AIDEN_TIMEOUT_OR_ABORT_REASON_RE = re.compile(
    r"timed?\s*out|timeout|upstream\s+stream\s+error|\baborted\b|超时|审查命令超过|未返回消息",
    re.IGNORECASE,
)
_AIDEN_TRANSIENT_NON_QUOTA_REASON_RE = re.compile(
    r"\b(?:502|503|504)\b|bad[\s_-]*gateway|service[\s_-]*unavailable|gateway[\s_-]*timeout|"
    r"connection[\s_-]*refused|econnrefused|stream\s+error|\baborted\b",
    re.IGNORECASE,
)


def _is_aiden_quota_exhaustion_reason(reason):
    text = str(reason or "").strip()
    return bool(text and _AIDEN_QUOTA_EXHAUSTION_REASON_RE.search(text))


def _is_aiden_timeout_or_abort_reason(reason):
    text = str(reason or "").strip()
    if not text or _is_aiden_quota_exhaustion_reason(text):
        return False
    return bool(_AIDEN_TIMEOUT_OR_ABORT_REASON_RE.search(text))


def is_aiden_timeout_error(exc_or_text) -> bool:
    """Identify transient timeouts without overriding explicit quota exhaustion."""
    text = str(exc_or_text or "")
    if _is_aiden_quota_exhaustion_reason(text):
        return False
    return bool(getattr(exc_or_text, 'is_timeout', False)
                or isinstance(exc_or_text, TimeoutError)
                or _is_aiden_timeout_or_abort_reason(text))


def _is_aiden_transient_non_quota_reason(reason):
    text = str(reason or "").strip()
    if not text or _is_aiden_quota_exhaustion_reason(text) or re.search(r"\b429\b", text):
        return False
    return bool(_AIDEN_TRANSIENT_NON_QUOTA_REASON_RE.search(text))


def _extract_aiden_quota_available_pct(match):
    if not isinstance(match, dict):
        return None
    for key in ("quota_available_percent", "remaining_percent", "available_percent"):
        num = _finite_number(match.get(key))
        if num is not None:
            return float(num)
    win = _extract_aiden_quota_window(match)
    if isinstance(win, dict):
        rem = _finite_number(win.get("remainingPercent"))
        if rem is not None:
            return float(rem)
        used = _finite_number(win.get("usedPercent"))
        if used is not None:
            return max(0.0, 100.0 - float(used))
    return None


def _extract_aiden_quota_reset_at(match):
    if not isinstance(match, dict):
        return None
    win = _extract_aiden_quota_window(match)
    if isinstance(win, dict):
        resets_at = _finite_number(win.get("resetsAt"))
        if resets_at is not None:
            return float(resets_at)
    fallback_reset = _parse_aiden_epoch_seconds(
        match.get("quota_reset_time_ms"),
        match.get("quota_reset_time") or match.get("quota_next_refresh_time") or match.get("resetsAt"),
    )
    return float(fallback_reset) if fallback_reset is not None else None


def _fetch_aiden_model_quota_row(wire_model, *, force=False):
    """Fetch a single model quota row from local Aiden `/v2/quota?model=...`; returns `(base_url, row)`."""
    _, parsed_wire = parse_model_spec(wire_model, known_providers=())
    wire = (parsed_wire or str(wire_model or "")).strip()
    if not wire:
        return None, None
    base_url = _read_aiden_gw_config()
    if not base_url:
        return None, None
    if _is_loopback_base_url(base_url):
        try:
            if not _loopback_listening(base_url):
                return base_url, None
        except Exception:
            return base_url, None
    try:
        origin = _aiden_gateway_origin(base_url)
        quota_url = f"{origin}/v2/quota?model={quote(wire, safe='')}"
        if force:
            quota_url += "&refresh=true"
        payload = _fetch_aiden_json(quota_url, timeout=1.5)
    except Exception:
        return base_url, None

    rows = payload.get("data") if isinstance(payload, dict) else None
    if isinstance(rows, dict):
        rows = [rows]
    elif rows is None and isinstance(payload, dict) and (payload.get("model") or payload.get("id")):
        rows = [payload]
    if not isinstance(rows, list):
        return base_url, None

    wire_lower = wire.lower()
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = str(row.get("model") or row.get("id") or "").strip().lower()
        if name == wire_lower:
            return base_url, row
    return base_url, None


def aiden_model_quota_reset_at(wire_model, *, force=False):
    """Read `resetsAt` epoch seconds from local Aiden `/v2/quota?model=...`; fail-open to `None`."""
    _, match = _fetch_aiden_model_quota_row(wire_model, force=force)
    return _extract_aiden_quota_reset_at(match)


_ORIG_AIDEN_MODEL_QUOTA_RESET_AT = aiden_model_quota_reset_at
_ORIG_AIDEN_MODEL_QUOTA_AVAILABLE_PERCENT = _aiden_model_quota_available_percent


def mark_aiden_model_exhausted(
    model_spec,
    *,
    reason="",
    fallback_ttl_secs=AIDEN_61_COOLDOWN_SECS,
    transient_ttl_secs=60.0,
    is_timeout=False,
):
    """Cooldown `model_spec` based on live quota and error type, avoiding 24h lockouts on transient failures."""
    now = time.time()
    _, parsed_wire = parse_model_spec(model_spec, known_providers=())
    wire = (parsed_wire or str(model_spec or "")).strip()
    available_pct = None
    resets_at = None
    if wire:
        try:
            if _aiden_model_quota_available_percent is not _ORIG_AIDEN_MODEL_QUOTA_AVAILABLE_PERCENT:
                # Respect an injected quota reader instead of bypassing it with live I/O.
                available_pct = _aiden_model_quota_available_percent(_read_aiden_gw_config(), wire, force=True)
            elif aiden_model_quota_reset_at is _ORIG_AIDEN_MODEL_QUOTA_RESET_AT:
                base_url, match = _fetch_aiden_model_quota_row(wire, force=True)
                if match is not None:
                    available_pct = _extract_aiden_quota_available_pct(match)
                    resets_at = _extract_aiden_quota_reset_at(match)
                    if base_url:
                        cache_key = (str(base_url).strip(), wire.lower())
                        with _AIDEN_ROUTE_LOCK:
                            _AIDEN_QUOTA_PCT_CACHE[cache_key] = {"ts": now, "pct": available_pct}
            else:
                resets_at = aiden_model_quota_reset_at(wire)
        except Exception:
            available_pct = None
            resets_at = None

    pure_timeout = bool(is_timeout) or _is_aiden_timeout_or_abort_reason(reason)
    short_ttl = min(max(1.0, float(fallback_ttl_secs)), max(1.0, float(transient_ttl_secs)))

    if available_pct is not None and available_pct >= AIDEN_61_MIN_QUOTA_PERCENT:
        if pure_timeout:
            return 0.0, "skipped_transient"
        until = now + short_ttl
        mark_aiden_model_cooldown(model_spec, reason=reason, until=until)
        return until, "transient_ttl"

    if available_pct is not None and available_pct < AIDEN_61_MIN_QUOTA_PERCENT:
        if not _is_aiden_quota_exhaustion_reason(reason):
            original_reason = str(reason or '').strip()[:120]
            reason = f'配额已耗尽（剩余 {available_pct:g}%）'
            if original_reason:
                reason += f'；{original_reason}'
        if resets_at is not None and now < resets_at <= now + 86700.0:
            until = float(resets_at)
            source = "quota_reset"
        else:
            until = now + max(1.0, float(fallback_ttl_secs))
            source = "ttl"
        mark_aiden_model_cooldown(model_spec, reason=reason, until=until)
        return until, source

    if pure_timeout and not _is_aiden_quota_exhaustion_reason(reason):
        return 0.0, "skipped_transient"
    # A normal daily reset timestamp is not evidence of quota exhaustion.
    # Unknown failures and queue/rate limits must recover after a bounded TTL.
    if not _is_aiden_quota_exhaustion_reason(reason):
        until = now + short_ttl
        mark_aiden_model_cooldown(model_spec, reason=reason, until=until)
        return until, "transient_ttl"
    if resets_at is not None and now < resets_at <= now + 86700.0:
        until = float(resets_at)
        source = "quota_reset"
    else:
        until = now + max(1.0, float(fallback_ttl_secs))
        source = "ttl"
    mark_aiden_model_cooldown(model_spec, reason=reason, until=until)
    return until, source


def clear_aiden_model_cooldowns():
    """Clear all Aiden model cooldowns, passive recovery state, ensure state, and route caches."""
    with _AIDEN_ROUTE_LOCK:
        _AIDEN_MODEL_COOLDOWNS.clear()
        _AIDEN_LAST_RECOVERY_AT["channels"].clear()
        _AIDEN_LAST_RECOVERY_AT["models"].clear()
        _AIDEN_RAW_IDS_CACHE["ts"] = 0.0
        _AIDEN_RAW_IDS_CACHE["ids"] = frozenset()
        _AIDEN_RAW_IDS_CACHE["ttl"] = 0.0
        _AIDEN_QUOTA_PCT_CACHE.clear()
        _AIDEN_ENSURE_STATE["last_failed_at"] = 0.0
        _AIDEN_ENSURE_STATE["last_error"] = None


def is_aiden_unavailable_error(error_text):
    """Return True for any Aiden gateway/model failure except local bridge, cancel, or Python logic bugs."""
    if not error_text:
        return False
    text = error_text if isinstance(error_text, str) else str(error_text)
    stripped = text.strip()
    if not stripped:
        return False
    if _LOCAL_CODEX_BRIDGE_ERROR_RE.search(stripped):
        return False
    if _INTERNAL_PYTHON_ERROR_RE.search(stripped):
        return False
    return True


def is_aiden_queue_or_quota_error(error_text):
    """Backward-compatible alias: any non-local Aiden failure triggers cooldown and fallback."""
    return is_aiden_unavailable_error(error_text)


def is_model_queue_or_quota_error(error_text):
    """Classify explicit capacity and quota signals without treating every failure as a quota error."""
    return bool(_AIDEN_QUEUE_OR_QUOTA_ERROR_RE.search(error_text))


def _ensure_aiden_gateway_singleflight(base_url, *, cooldown_secs=AIDEN_GATEWAY_ENSURE_COOLDOWN_SECS):
    """Single-flight auto-start for local Aiden gateway with failure cooldown."""
    if not _is_loopback_base_url(base_url):
        return True
    now = time.monotonic()
    with _AIDEN_ROUTE_LOCK:
        failed_at = _AIDEN_ENSURE_STATE["last_failed_at"]
        if failed_at > 0.0 and (now - failed_at) < float(cooldown_secs):
            return False
    with _AIDEN_GATEWAY_START_LOCK:
        now = time.monotonic()
        with _AIDEN_ROUTE_LOCK:
            failed_at = _AIDEN_ENSURE_STATE["last_failed_at"]
            if failed_at > 0.0 and (now - failed_at) < float(cooldown_secs):
                return False
        if _loopback_listening(base_url):
            with _AIDEN_ROUTE_LOCK:
                _AIDEN_ENSURE_STATE["last_failed_at"] = 0.0
                _AIDEN_ENSURE_STATE["last_error"] = None
            return True
        with _AIDEN_ROUTE_LOCK:
            _AIDEN_ENSURE_STATE["last_error"] = None
        try:
            started = bool(_ensure_aiden_gateway_running(base_url))
        except (OSError, ValueError) as exc:
            started = False
            with _AIDEN_ROUTE_LOCK:
                _AIDEN_ENSURE_STATE["last_error"] = str(exc)[:200]
        with _AIDEN_ROUTE_LOCK:
            if started:
                _AIDEN_ENSURE_STATE["last_failed_at"] = 0.0
                _AIDEN_ENSURE_STATE["last_error"] = None
            else:
                _AIDEN_ENSURE_STATE["last_failed_at"] = time.monotonic()
                if not _AIDEN_ENSURE_STATE["last_error"]:
                    _AIDEN_ENSURE_STATE["last_error"] = "aiden gateway failed to start"
        return started


def resolve_aiden_model_availability(model_spec, *, exclude_models=(), ensure_running=True):
    """Preflight any explicit Aiden model without choosing an implicit fallback."""
    provider, wire = parse_model_spec(model_spec, known_providers=())
    wire = wire or str(model_spec or '').strip()
    spec = f'{AIDEN_GW_PROVIDER}/{wire}'
    route = dict(available=False, model=spec, wire_model=wire, provider=AIDEN_GW_PROVIDER)
    prefix, separator, _ = str(model_spec or "").partition("/")
    if (is_agentplan_model(model_spec) or is_agentplan_model(wire)
            or (separator and is_agentplan_channel(prefix))):
        return dict(route, reason='agentplan_disabled')
    base_url = _read_aiden_gw_config()
    if not base_url:
        return dict(route, reason='no_aiden_gw')
    names = {spec.lower(), wire.lower()}
    if names.intersection(str(m).strip().lower() for m in exclude_models or ()):
        return dict(route, reason='excluded')
    if is_aiden_model_in_cooldown(spec) or is_aiden_model_in_cooldown(wire):
        return dict(route, reason='cooldown')
    refresh_models = False
    try:
        if _is_loopback_base_url(base_url) and not _loopback_listening(base_url):
            if not ensure_running or not _ensure_aiden_gateway_singleflight(base_url):
                return dict(route, reason='aiden_gw_unavailable')
            refresh_models = True
        available = aiden_gateway_raw_model_ids(force=refresh_models)
        if not available:
            return dict(route, reason='aiden_gw_unavailable')
        if wire not in available:
            return dict(route, reason='model_missing')
        quota = _aiden_model_quota_available_percent(base_url, wire)
        if quota is not None and quota < AIDEN_61_MIN_QUOTA_PERCENT:
            return dict(route, reason='low_quota')
    except (OSError, ValueError, BridgeError):
        return dict(route, reason='aiden_gw_unavailable')
    return dict(route, available=True, reason='available')


def resolve_aiden_gemini_route(*, exclude_models=(), ensure_running=False):
    """Check the Gemini route without selecting a replacement model."""
    route = {
        "model": AIDEN_GEMINI_MODEL,
        "wire_model": AIDEN_NEON_MODEL,
        "provider": AIDEN_GW_PROVIDER,
        "tier": "aiden_gemini",
        "available": False,
    }
    base_url = _read_aiden_gw_config()
    if not base_url:
        return dict(route, reason="no_aiden_gw")
    names = (AIDEN_GEMINI_MODEL, AIDEN_NEON_MODEL)
    excluded = {str(model).strip().lower() for model in (exclude_models or ())}
    if excluded.intersection(names):
        return dict(route, reason="excluded")
    if any(is_aiden_model_in_cooldown(model) for model in names):
        return dict(route, reason="cooldown")

    refresh_models = False
    try:
        if _is_loopback_base_url(base_url) and not _loopback_listening(base_url):
            if not ensure_running:
                return dict(route, reason="aiden_gw_unavailable")
            if not _ensure_aiden_gateway_singleflight(base_url):
                return dict(route, reason="aiden_gw_unavailable")
            refresh_models = True
    except (OSError, ValueError):
        return dict(route, reason="aiden_gw_unavailable")

    model_ids = aiden_gateway_raw_model_ids(force=refresh_models)
    if not model_ids:
        return dict(route, reason="aiden_gw_unavailable")
    if AIDEN_NEON_MODEL not in model_ids:
        return dict(route, reason="model_missing")
    quota = _aiden_model_quota_available_percent(base_url, AIDEN_NEON_MODEL)
    if quota is not None and quota < AIDEN_61_MIN_QUOTA_PERCENT:
        return dict(route, reason="low_quota")
    return dict(route, available=True, reason="available")


def resolve_aiden_61_route(*, exclude_models=(), official_model="gpt-6.2-sol", ensure_running=True):
    """Select the active route for Codex 6.1: Aiden primary -> Aiden fallback -> official."""
    base_url = _read_aiden_gw_config()
    if not base_url:
        return {
            "model": official_model,
            "wire_model": official_model,
            "provider": None,
            "tier": "official",
            "fallback_from": None,
            "reason": "no_aiden_gw",
        }
    available = aiden_gateway_raw_model_ids()
    if not available and ensure_running and _is_loopback_base_url(base_url):
        allow_ensure = (
            aiden_gateway_raw_model_ids is _ORIG_AIDEN_GATEWAY_RAW_MODEL_IDS
            or _ensure_aiden_gateway_running is not _ORIG_ENSURE_AIDEN_GATEWAY_RUNNING
        )
        if allow_ensure and _ensure_aiden_gateway_singleflight(base_url):
            available = aiden_gateway_raw_model_ids(force=True)
    if not available:
        return {
            "model": official_model,
            "wire_model": official_model,
            "provider": None,
            "tier": "official",
            "fallback_from": None,
            "reason": "aiden_gw_unavailable",
            "aiden_unavailable_reason": "aiden_gw_unavailable",
        }
    excluded = {str(m).strip().lower() for m in (exclude_models or ()) if str(m).strip()}

    def _check_candidate(spec, wire):
        if wire not in available:
            return (False, "model_missing")
        if spec.lower() in excluded or wire.lower() in excluded:
            return (False, "excluded")
        if is_aiden_model_in_cooldown(spec) or is_aiden_model_in_cooldown(wire):
            return (False, "cooldown")
        pct = _aiden_model_quota_available_percent(base_url, wire)
        if pct is not None and pct < AIDEN_61_MIN_QUOTA_PERCENT:
            return (False, "low_quota")
        return (True, "available")

    primary_ok, primary_reason = _check_candidate(AIDEN_61_PRIMARY_MODEL, "gpt-6.1-sol")
    if primary_ok:
        return {
            "model": AIDEN_61_PRIMARY_MODEL,
            "wire_model": "gpt-6.1-sol",
            "provider": AIDEN_GW_PROVIDER,
            "tier": "aiden_primary",
            "fallback_from": None,
            "reason": "aiden_primary_available",
        }

    fallback_reasons = []
    last_present_fallback = None
    for fallback_spec in AIDEN_61_FALLBACK_MODELS:
        wire = parse_model_spec(fallback_spec, known_providers=())[1]
        fallback_ok, fallback_reason = _check_candidate(fallback_spec, wire)
        if wire in available:
            last_present_fallback = fallback_spec
            fallback_reasons.append(fallback_reason)
        if fallback_ok:
            return {
                "model": fallback_spec,
                "wire_model": wire,
                "provider": AIDEN_GW_PROVIDER,
                "tier": "aiden_fallback",
                "fallback_from": AIDEN_61_PRIMARY_MODEL,
                "reason": f"primary_{primary_reason}",
            }
    if not fallback_reasons:
        fallback_reasons.append("model_missing")
    return {
        "model": official_model,
        "wire_model": official_model,
        "provider": None,
        "tier": "official",
        "fallback_from": last_present_fallback or AIDEN_61_PRIMARY_MODEL,
        "reason": "aiden_all_unavailable:" + ",".join([primary_reason, *fallback_reasons]),
    }


def aiden_gateway_runtime_status():
    """Return a strictly read-only, side-effect-free runtime snapshot of the Aiden Gateway."""
    base_url = _read_aiden_gw_config() or ""
    configured = bool(base_url)
    now = time.time()
    cooldowns = {}
    with _AIDEN_ROUTE_LOCK:
        for key, entry in list(_AIDEN_MODEL_COOLDOWNS.items()):
            until = entry.get("until", 0.0)
            if until > now:
                cooldowns[key] = {
                    "until": until,
                    "remaining_secs": round(max(0.0, until - now), 1),
                    "reason": entry.get("reason", ""),
                }
        last_ensure_error = _AIDEN_ENSURE_STATE["last_error"]

    online = False
    available_set = frozenset()
    if configured:
        if _is_loopback_base_url(base_url):
            try:
                online = bool(_loopback_listening(base_url))
            except (OSError, ValueError):
                online = False
            if online:
                available_set = frozenset(aiden_gateway_raw_model_ids() or ())
        else:
            available_set = frozenset(aiden_gateway_raw_model_ids() or ())
            online = bool(available_set)

    def _model_ready(spec, wire):
        return (
            wire in available_set
            and spec.lower() not in cooldowns
            and wire.lower() not in cooldowns
        )

    aiden_61_ready = bool(
        configured
        and online
        and (
            _model_ready(AIDEN_61_PRIMARY_MODEL, "gpt-6.1-sol")
            or any(_model_ready(spec, parse_model_spec(spec, known_providers=())[1])
                   for spec in AIDEN_61_FALLBACK_MODELS)
        )
    )
    return {
        "configured": configured,
        "online": online,
        "base_url": base_url,
        "available_models": sorted(available_set),
        "cooldowns": cooldowns,
        "aiden_61_ready": aiden_61_ready,
        "last_ensure_error": last_ensure_error,
    }


def resolve_codex_cli():
    """Use the desktop runtime so model discovery matches the App version."""
    resources = os.environ.get("CODEX_ELECTRON_RESOURCES_PATH")
    roots = [Path(resources)] if resources else []
    if sys.platform == "darwin":
        roots.extend((
            Path("/Applications/ChatGPT.app/Contents/Resources"),
            Path("/Applications/Codex.app/Contents/Resources"),
        ))
    for root in roots:
        for rel in ("codex-cli/bin/codex", "codex"):
            candidate = root / rel
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
    codex = shutil.which("codex")
    if not codex:
        for fallback in (
            Path.home() / ".local/bin/codex",
            Path("/opt/homebrew/bin/codex"),
            Path("/usr/local/bin/codex"),
        ):
            if fallback.is_file() and os.access(fallback, os.X_OK):
                codex = str(fallback)
                break
    if not codex:
        raise BridgeError("找不到 Codex CLI；请确认 Codex App 或 CLI 已安装")
    return codex


_MCP_SERVER_HEADER_RE = re.compile(
    r"""^\[\s*mcp_servers\s*\.\s*(?:"([^"]+)"|'([^']+)'|([A-Za-z0-9_-]+))(?:\s*\..+)?\s*\]\s*(?:#.*)?$"""
)


def _is_executable_file(path):
    try:
        return bool(path) and os.path.isfile(path) and os.access(path, os.X_OK)
    except OSError:
        return False


def resolve_node_bin() -> str | None:
    """Resolve an executable Node.js binary for running JS-based MCP servers."""
    candidates = []
    env_node = (os.environ.get("TOWER_NODE_BIN") or "").strip()
    if env_node:
        candidates.append(env_node)
    which_node = shutil.which("node")
    if which_node:
        candidates.append(which_node)
    candidates.extend((
        "/opt/homebrew/bin/node",
        "/usr/local/bin/node",
        "/Applications/ChatGPT.app/Contents/Resources/cua_node/bin/node",
    ))
    seen = set()
    for candidate in candidates:
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        if _is_executable_file(candidate):
            return str(candidate)
    return None


def _has_node_shebang(path):
    try:
        with open(path, "rb") as handle:
            first_line = handle.readline(256).decode("utf-8", errors="ignore")
    except OSError:
        return False
    return first_line.startswith("#!") and "node" in first_line.lower()


def resolve_chrome_devtools_mcp() -> tuple[str, list[str]] | None:
    """Resolve chrome-devtools-mcp command and base args without modifying user config."""
    candidates = []
    env_bin = (os.environ.get("TOWER_CHROME_DEVTOOLS_MCP_BIN") or "").strip()
    if env_bin:
        candidates.append(env_bin)
    try:
        from tatai import paths as _tatai_paths
        data_dir = getattr(_tatai_paths, "DATA_DIR", None)
    except Exception:
        data_dir = None
    if data_dir is not None:
        mcp_root = Path(data_dir) / "tools" / "chrome-devtools-mcp"
        candidates.extend((
            str(mcp_root / "node_modules" / ".bin" / "chrome-devtools-mcp"),
            str(mcp_root / "build" / "src" / "bin" / "chrome-devtools-mcp.js"),
            str(mcp_root / "build" / "src" / "index.js"),
        ))
    which_mcp = shutil.which("chrome-devtools-mcp")
    if which_mcp:
        candidates.append(which_mcp)
    antigravity_rel = Path(
        "Applications/Antigravity.app/Contents/Resources/app.asar.unpacked/"
        "node_modules/chrome-devtools-mcp/build/src/bin/chrome-devtools-mcp.js"
    )
    candidates.extend((
        str(Path("/") / antigravity_rel),
        str(Path.home() / antigravity_rel),
    ))

    seen = set()
    for candidate in candidates:
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        try:
            if not os.path.exists(candidate):
                continue
            real_path = os.path.realpath(candidate)
            if not os.path.isfile(real_path):
                continue
        except OSError:
            continue
        if real_path.lower().endswith((".js", ".mjs")) or _has_node_shebang(real_path):
            node_bin = resolve_node_bin()
            if node_bin:
                return (node_bin, [real_path])
            continue
        if _is_executable_file(real_path):
            return (real_path, [])
    return None


def _read_codex_mcp_server_names(codex_home=None) -> set[str]:
    """Read configured `[mcp_servers.<name>]` names from Codex config.toml (read-only)."""
    try:
        config_path = _codex_home(codex_home) / "config.toml"
        if not config_path.is_file():
            return set()
        raw = config_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return set()
    if tomllib is not None:
        try:
            parsed = tomllib.loads(raw)
            servers = parsed.get("mcp_servers")
            if isinstance(servers, dict):
                return {str(name) for name in servers.keys() if isinstance(name, str) and name}
            return set()
        except Exception:
            pass
    names = set()
    for line in raw.splitlines():
        match = _MCP_SERVER_HEADER_RE.fullmatch(line.strip())
        if match:
            name = match.group(1) or match.group(2) or match.group(3)
            if name:
                names.add(name)
    return names


def _active_writer_conflict(message):
    text = (message or "").lower()
    return "already has an active writer" in text or "active writer" in text


def _archived_thread_error(message):
    text = (message or "").lower()
    return "is archived" in text and ("unarchive" in text or "session " in text or "thread " in text)


def _is_untrusted_rejected(message):
    text = (message or "").lower()
    if "untrusted" in text:
        return True
    return "approval" in text and any(
        word in text for word in ("invalid", "unsupported", "unknown", "deprecated", "removed", "variant")
    )


def _map_change_kind(raw_kind):
    if isinstance(raw_kind, dict):
        ktype = raw_kind.get("type")
        move_path = raw_kind.get("move_path") or raw_kind.get("movePath")
    else:
        ktype = raw_kind
        move_path = None
    k = str(ktype or "").lower()
    if k in {"add", "create", "new"}:
        return "add", move_path
    if k in {"delete", "remove"}:
        return "delete", move_path
    if k in {"move", "rename"}:
        return "move", move_path
    return "update", move_path


def _normalize_codex_file_changes(raw_changes):
    """Normalize Codex v2 `changes` lists or v1 `fileChanges` dicts into ticket `detail.files`."""
    files = []
    if isinstance(raw_changes, list):
        for ch in raw_changes:
            if not isinstance(ch, dict):
                continue
            path = ch.get("path")
            if not isinstance(path, str) or not path:
                continue
            change, move_path = _map_change_kind(ch.get("kind"))
            entry = {"path": path, "change": change}
            if ch.get("diff") is not None:
                entry["diff"] = ch.get("diff")
            if ch.get("newText") is not None:
                entry["new_text"] = ch.get("newText")
            elif ch.get("content") is not None:
                entry["new_text"] = ch.get("content")
            if ch.get("oldText") is not None:
                entry["old_text"] = ch.get("oldText")
            if move_path:
                entry["move_path"] = move_path
            files.append(entry)
    elif isinstance(raw_changes, dict):
        for path, info in raw_changes.items():
            if not isinstance(path, str) or not path:
                continue
            if not isinstance(info, dict):
                files.append({"path": path, "change": "update"})
                continue
            if "add" in info and isinstance(info["add"], dict):
                entry = {"path": path, "change": "add"}
                if info["add"].get("content") is not None:
                    entry["new_text"] = info["add"]["content"]
            elif "delete" in info:
                entry = {"path": path, "change": "delete"}
                if isinstance(info["delete"], dict) and info["delete"].get("content") is not None:
                    entry["old_text"] = info["delete"]["content"]
            elif "update" in info and isinstance(info["update"], dict):
                upd = info["update"]
                move_path = upd.get("move_path") or upd.get("movePath")
                entry = {"path": path, "change": "move" if move_path else "update"}
                if upd.get("unified_diff") is not None:
                    entry["diff"] = upd["unified_diff"]
                elif upd.get("diff") is not None:
                    entry["diff"] = upd["diff"]
                if move_path:
                    entry["move_path"] = move_path
            else:
                change, move_path = _map_change_kind(info.get("type") or info.get("kind"))
                entry = {"path": path, "change": change}
                if info.get("diff") is not None:
                    entry["diff"] = info["diff"]
                elif info.get("unified_diff") is not None:
                    entry["diff"] = info["unified_diff"]
                if info.get("content") is not None:
                    entry["new_text"] = info["content"]
                if move_path:
                    entry["move_path"] = move_path
            files.append(entry)
    return files


TRANSIENT_CODEX_ERROR_RE = re.compile(
    r"(?:workspace routing discovery failed"
    r"|connection\s+(?:reset|refused|closed|aborted|timed?\s*out)"
    r"|broken pipe|unexpected eof|timed?\s*out|timeout"
    r"|temporary failure|service unavailable|bad gateway|gateway timeout"
    r"|stream disconnected|network error|transport error|overloaded"
    r"|rate[\s_-]*limit|\b(?:429|502|503|504)\b|dns|upstream)",
    re.IGNORECASE,
)
TRANSIENT_CODEX_ERROR_CODES = frozenset({
    "httpconnectionfailed",
    "serveroverloaded",
    "internalservererror",
    "responsestreamdisconnected",
    "ratelimitexceeded",
    "timeout",
    "networkerror",
})


_HTTP_STATUS_KEYS = ("httpStatusCode", "http_status_code", "statusCode", "status")


def _coerce_http_status(value):
    """Return an integer HTTP status code (100..599) when valid, else None."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if 100 <= value <= 599 else None
    if isinstance(value, str):
        raw = value.strip()
        if raw.isdigit():
            num = int(raw)
            return num if 100 <= num <= 599 else None
    return None


def _extract_http_status_from_error_dict(raw_err):
    """Extract an HTTP status code from a Codex error payload (including nested codexErrorInfo)."""
    if not isinstance(raw_err, dict):
        return None
    for key in ("codexErrorInfo", "codex_error_info", "code"):
        nested = raw_err.get(key)
        if isinstance(nested, dict):
            for sk in _HTTP_STATUS_KEYS:
                status = _coerce_http_status(nested.get(sk))
                if status is not None:
                    return status
            for val in nested.values():
                if isinstance(val, dict):
                    for sk in _HTTP_STATUS_KEYS:
                        status = _coerce_http_status(val.get(sk))
                        if status is not None:
                            return status
    for sk in _HTTP_STATUS_KEYS:
        status = _coerce_http_status(raw_err.get(sk))
        if status is not None:
            return status
    return None


def _extract_codex_error_details(raw_err):
    """Return `(message, code, http_status)` extracted from a Codex error dict or string."""
    if isinstance(raw_err, str):
        return raw_err.strip(), "", None
    if not isinstance(raw_err, dict):
        return "", "", None
    http_status = _extract_http_status_from_error_dict(raw_err)
    code = raw_err.get("codexErrorInfo") or raw_err.get("codex_error_info") or raw_err.get("code") or ""
    if isinstance(code, dict):
        code = next((str(k) for k in code.keys()), "")
    code_str = str(code).strip() if code else ""
    for key in ("message", "additionalDetails", "detail", "reason"):
        val = raw_err.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip(), code_str, http_status
    return code_str, code_str, http_status


def _extract_codex_error_message(raw_err):
    """Return `(message, code)` extracted from a Codex error dict or string."""
    err_msg, err_code, _ = _extract_codex_error_details(raw_err)
    return err_msg, err_code


def _extract_turn_completed_error_details(params):
    """Return `(is_failed, err_msg, err_code, http_status)` from a `turn/completed` payload."""
    if not isinstance(params, dict):
        return False, "", "", None
    turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
    turn_status = str(turn.get("status") or params.get("status") or "").strip().lower()
    raw_err = turn.get("error") or params.get("error")
    err_msg, err_code, http_status = _extract_codex_error_details(raw_err)
    is_failed = (turn_status == "failed") or bool(err_msg)
    return is_failed, err_msg, err_code, http_status


def _extract_turn_completed_error(params):
    """Return `(is_failed, err_msg, err_code)` from a `turn/completed` notification payload."""
    is_failed, err_msg, err_code, _ = _extract_turn_completed_error_details(params)
    return is_failed, err_msg, err_code


_OVERFLOW_ERROR_CODES = frozenset({
    "contextwindowexceeded",
    "context_length_exceeded",
    "contextlengthexceeded",
    "payload_too_large",
    "payloadtoolarge",
    "request_too_large",
    "requesttoolarge",
    "request_entity_too_large",
    "requestentitytoolarge",
})

_PAYLOAD_OR_CONTEXT_OVERFLOW_RE = re.compile(
    r"(?:\b(?:status|http|code|error)\s*[:=]?\s*413\b"
    r"|\b413\s+(?:payload|request\s+entity|content)\s+too\s+large\b"
    r"|payload\s+too\s+large"
    r"|request\s+entity\s+too\s+large"
    r"|content\s+too\s+large"
    r"|entry\s+too\s+big"
    r"|request\s+body\s+too\s+large"
    r"|context_length_exceeded"
    r"|contextwindowexceeded"
    r"|context_window_exceeded"
    r"|maximum\s+context\s+length"
    r"|exceeds\s+the\s+context\s+window"
    r"|prompt\s+is\s+too\s+long"
    r"|input\s+is\s+too\s+long"
    r"|request_too_large)",
    re.IGNORECASE,
)

_HTTP_4XX_IN_TEXT_RE = re.compile(
    r"(?:\b(?:http(?:/\d(?:\.\d)?)?|status(?:\s+code)?|code|error)\s*[:=]?\s*(4\d\d)\b"
    r"|\b(4(?:00|01|03|04|05|06|09|10|11|12|13|14|15|16|17|22|26|31|51))\s+"
    r"(?:bad\s+request|unauthorized|forbidden|not\s+found|method\s+not\s+allowed"
    r"|conflict|payload\s+too\s+large|request\s+entity\s+too\s+large"
    r"|content\s+too\s+large|unprocessable(?:\s+entity|\s+content)?)\b)",
    re.IGNORECASE,
)


def is_payload_or_context_overflow_error(exc_or_text, err_code="", *, http_status=None):
    """Single source of truth for deterministic HTTP 413 / context window overflow errors."""
    if _coerce_http_status(http_status) == 413:
        return True
    if isinstance(err_code, str) and err_code.strip():
        norm_code = re.sub(r"[\s-]+", "_", err_code.strip().lower())
        if norm_code in _OVERFLOW_ERROR_CODES or norm_code.replace("_", "") in _OVERFLOW_ERROR_CODES:
            return True
    text = str(exc_or_text or "").strip()
    if not text:
        return False
    return bool(_PAYLOAD_OR_CONTEXT_OVERFLOW_RE.search(text))


_NON_TRANSIENT_CODEX_ERROR_RE = re.compile(
    r"(?:\b(?:401|403|404)\b\s*(?:unauthorized|forbidden|not\s+found)?"
    r"|currently\s+unavailable\s+for\s+your\s+account"
    r"|please\s+try\s+another\s+model"
    r"|model[\s_-]*not[\s_-]*found"
    r"|permission[\s_-]*denied"
    r"|invalid[\s_-]*api[\s_-]*key"
    r"|unsupported[\s_-]*model)",
    re.IGNORECASE,
)


def _has_deterministic_4xx_in_text(err_msg):
    if not isinstance(err_msg, str) or not err_msg:
        return False
    for match in _HTTP_4XX_IN_TEXT_RE.finditer(err_msg):
        raw = match.group(1) or match.group(2)
        status = _coerce_http_status(raw)
        if status is not None and 400 <= status < 500 and status not in (408, 429):
            return True
    return False


def _is_transient_codex_turn_error(err_msg, err_code="", *, http_status=None):
    """True when a Codex turn failed due to a transient routing/network/upstream error."""
    if is_payload_or_context_overflow_error(err_msg, err_code, http_status=http_status):
        return False
    status = _coerce_http_status(http_status)
    if status is not None and 400 <= status < 500 and status not in (408, 429):
        return False
    if _has_deterministic_4xx_in_text(err_msg):
        return False
    if isinstance(err_msg, str) and _NON_TRANSIENT_CODEX_ERROR_RE.search(err_msg):
        return False
    if status in (408, 429) or (status is not None and 500 <= status < 600):
        return True
    if isinstance(err_code, str) and err_code.strip().lower() in TRANSIENT_CODEX_ERROR_CODES:
        return True
    if isinstance(err_msg, str) and TRANSIENT_CODEX_ERROR_RE.search(err_msg):
        return True
    return False


class AppServerBridge:
    DEFAULT_QUESTION_TIMEOUT = 3600.0
    INTERRUPT_COMPLETE_GRACE = 5.0
    TRANSIENT_TURN_RETRY_DELAYS = (3.0, 8.0)
    IDLE_RECEIVE_TIMEOUT_SECONDS = IDLE_RECEIVE_TIMEOUT_SECONDS
    MODEL_IDLE_RECEIVE_TIMEOUT_SECONDS = MODEL_IDLE_RECEIVE_TIMEOUT_SECONDS

    def __init__(
        self,
        task_id,
        prompt,
        on_change,
        log_path,
        model=None,
        effort=None,
        start_params=None,
        *,
        root_session_id=None,
        read_only=False,
        cwd=None,
        on_fork=None,
        on_complete=None,
        clean_prompt=None,
        permission_tier=apolicy.TURBO,
        approval_store=None,
        endpoint="codex_cli",
        ticket_ttl=None,
        workspace_roots=(),
        thread_name=None,
        lane=concurrency.LANE_WORKER,
        model_provider=None,
        codex_profile=None,
        source_session_id=None,
        team_root_session_id=None,
        team_role_id=None,
        team_role_mention=None,
        enable_browser_mcp=False,
        orchestration_mcp_env=None,
    ):
        context = identity.runner_dispatch_identity()
        self.source_session_id = source_session_id
        self.team_root_session_id = team_root_session_id or context.get('team_root_session_id')
        self.team_role_id = team_role_id or context.get('team_role_id')
        self.team_role_mention = team_role_mention or context.get('team_role_mention')
        self.task_id = task_id
        self.root_session_id = root_session_id or task_id
        # New task: this same process creates the thread and runs its first turn.
        self.start_params = start_params
        self.read_only = bool(read_only)
        self.cwd = cwd or ((start_params or {}).get("cwd") if isinstance(start_params, dict) else None)
        self.on_fork = on_fork
        self.on_complete = on_complete
        self.clean_prompt = clean_prompt
        self.thread_name = thread_name
        self.lane = concurrency.normalize_lane(lane, default=concurrency.LANE_WORKER)
        self.permission_tier = permission_tier if permission_tier in apolicy.TIERS else apolicy.TURBO
        self.approval_store = approval_store
        self.endpoint = endpoint or "codex_cli"
        self.ticket_ttl = ticket_ttl
        self.workspace_roots = tuple(workspace_roots or ())

        self.forked = False
        self.forked_from = None
        self.latest_agent_text = ""
        self._slot_pool = "worker"
        self._slot_lease = None
        self._resolved_provider = None
        self._process_pgid = None
        self.slot_acquired = threading.Event()
        self.interrupt_requested = _BridgeInterruptEvent()
        self.thread_ready = _ThreadReadyEvent(self.interrupt_requested)
        self.proceed = threading.Event()
        self.start_error = None
        self.prompt = prompt
        self.model = model
        self.model_provider = model_provider
        self.codex_profile = codex_profile
        self.orchestration_mcp_env = dict(orchestration_mcp_env or {})
        self.enable_browser_mcp = bool(enable_browser_mcp)
        self._wire_model = ""
        self.effort = effort
        self.on_change = on_change
        self.log_path = log_path
        self._profile_secrets = ()
        self.approval_reply = queue.Queue(maxsize=1)
        self.question_reply = queue.Queue(maxsize=1)
        self._question_lock = threading.Lock()
        self._pending_question = None
        self._expired_question_ids = set()
        self.process = None
        self.buffer = b""
        self.next_id = 0
        self.completed = False
        self.active_turn_id = None
        self.last_activity_at = time.monotonic()
        self._idle_reap = False
        self._active_tool_items = set()

        self.untrusted_degraded = False
        self.degrade_notice = None
        self.waiting_on_approval = False
        self.denied_and_stopped = False
        self._stopped_by_user = False
        self.turn_error = None
        self._turn_error_code = ""
        self._turn_error_http_status = None
        self._last_turn_error = None
        self._last_turn_error_code = ""
        self._last_turn_error_http_status = None
        self._turn_had_items = False
        self._turn_retry_count = 0
        self._defer_terminal_error = False
        self.tickets = []
        self.auto_approvals = []
        self._send_lock = threading.Lock()
        self._steer_lock = threading.Lock()
        self._steer_closed = False
        self._pending_steers = {}
        self.steered_prompts = []
        self._open_lock = threading.Lock()
        self._open_approvals = {}       # rpc_id -> dict
        self._file_changes_by_item = {}  # itemId -> normalized list of file dicts
        self._approval_policy, self._sandbox_mode, self._turn_sandbox = self._initial_policy()

    def _effective_workspace_roots(self):
        roots = []
        for candidate in list(self.workspace_roots) + [self.cwd]:
            if isinstance(candidate, str) and candidate.strip():
                real = arules.resolve_path(candidate) or candidate.strip()
                if real not in roots:
                    roots.append(real)
        return roots

    def _initial_policy(self):
        if self.read_only:
            return ("never", "read-only", {"type": "readOnly", "networkAccess": True})
        if self.permission_tier == apolicy.TURBO:
            return ("never", "danger-full-access", {"type": "dangerFullAccess"})
        roots = self._effective_workspace_roots()
        turn_sb = {"type": "workspaceWrite", "writableRoots": roots} if roots else {"type": "workspaceWrite"}
        return ("untrusted", "workspace-write", turn_sb)

    def _degrade_untrusted(self, reason=""):
        self._approval_policy = "on-request"
        self._sandbox_mode = "read-only"
        self._turn_sandbox = {"type": "readOnly", "networkAccess": True}
        self.untrusted_degraded = True
        self.degrade_notice = "当前 Codex 版本不支持 untrusted 审批策略，已自动降级为 on-request + read-only"
        if reason:
            self.degrade_notice += f"（{reason[:120]}）"
        if self.board_session_id:
            self.changed(degrade_notice=self.degrade_notice)

    @property
    def board_session_id(self):
        return self.root_session_id or self.task_id

    def changed(self, **values):
        self.on_change(self.board_session_id, **values)

    def _safe_error(self, message):
        return redact_codex_error(message, secrets=self._profile_secrets) if self.codex_profile else _redact_compliance_error_links(message)

    def pending_questions(self):
        with self._question_lock:
            group = self._pending_question
            if group is None:
                return []
            exp = group.get("expires_at")
            if isinstance(exp, (int, float)) and time.time() >= exp:
                self._expired_question_ids.add(group["id"])
                self._pending_question = None
                return []
            return [dict(group)]

    def was_question_expired(self, question_id):
        if question_id is None:
            return False
        with self._question_lock:
            return str(question_id) in self._expired_question_ids

    def answer_question(self, payload, *, before_sync_reply=None):
        if not isinstance(payload, dict) or not isinstance(payload.get("answers"), dict):
            raise ValueError("答案格式不正确")
        with self._question_lock:
            group = self._pending_question
            if group is not None:
                exp = group.get("expires_at")
                if isinstance(exp, (int, float)) and time.time() >= exp:
                    self._expired_question_ids.add(group["id"])
                    self._pending_question = None
                    group = None
            if group is None or payload.get("question_id") != group["id"]:
                raise BridgeError("此问题已回答或已过期，请刷新看板")
            expected_ids = {q["id"] for q in group["questions"]}
            answers = payload["answers"]
            if set(answers) != expected_ids:
                raise ValueError("请回答本组所有问题")
            cleaned = {}
            for qid, val in answers.items():
                if isinstance(val, dict):
                    val = next(
                        (
                            val[k]
                            for k in ("other", "custom", "text", "value")
                            if isinstance(val.get(k), str) and val[k].strip()
                        ),
                        None,
                    )
                if isinstance(val, list):
                    items = [item.strip() for item in val if isinstance(item, str) and item.strip()]
                    if not items or sum(len(item) for item in items) > 4000:
                        raise ValueError("答案不能为空，且每项最多 4000 字")
                    cleaned[qid] = items
                elif isinstance(val, str) and val.strip() and len(val) <= 4000:
                    cleaned[qid] = [val.strip()]
                else:
                    raise ValueError("答案不能为空，且每项最多 4000 字")
            is_async = group.get("kind") == "async"
            if is_async:
                self._pending_question = None
        if is_async:
            replies = [
                {
                    "questionItemId": q["id"],
                    "question": q["question"],
                    "answer": ", ".join(cleaned[q["id"]]) if isinstance(cleaned[q["id"]], list) else str(cleaned[q["id"]]),
                }
                for q in group["questions"]
            ]
            text = (
                "<send_user_message_question_reply>\n"
                + json.dumps(replies, ensure_ascii=False)
                + "\n</send_user_message_question_reply>"
            )
            steer_id = self._next_request_id()
            self.send({
                "id": steer_id,
                "method": "turn/steer",
                "params": {
                    "threadId": self.task_id,
                    "expectedTurnId": group["turn_id"],
                    "input": [{"type": "text", "text": text, "text_elements": []}],
                },
            })
            self.changed(status="running", awaiting_question=False)
            return {"ok": True, "resolved": True, "notice": "答案已提交，任务继续执行"}
        if callable(before_sync_reply):
            try:
                before_sync_reply(group, cleaned)
            except Exception:
                pass
        try:
            self.question_reply.put_nowait(cleaned)
        except queue.Full as exc:
            raise BridgeError("答案正在提交中，请稍候") from exc
        return {"ok": True, "resolved": True, "notice": "答案已提交，任务继续执行"}

    def _next_request_id(self):
        with self._send_lock:
            self.next_id += 1
            return self.next_id

    def can_steer(self) -> bool:
        return bool(
            not self._steer_closed
            and not self.completed
            and not self._stopped_by_user
            and not self.denied_and_stopped
            and not self.interrupt_requested.is_set()
            and not self.waiting_on_approval
            and not self._open_approvals
            and (self._pending_question or {}).get("kind") != "blocking"
            and self.active_turn_id
            and self.process is not None
            and self.process.poll() is None
        )

    def steer(self, text: str, image_paths=None, timeout: float = 15.0) -> dict:
        """Send an additional user message to the active turn and wait for its RPC result."""
        prompt = text if BOARD_IMAGES_MARKER in text else image_prompt(text, image_paths)
        request_id = self._next_request_id()
        event = threading.Event()
        pending = {"event": event, "text": text}
        with self._steer_lock:
            if not self.can_steer():
                raise BridgeError("Codex 当前回合无法直接接收追问")
            turn_id = self.active_turn_id
            self._pending_steers[request_id] = pending
        try:
            self.send({
                "id": request_id,
                "method": "turn/steer",
                "params": {
                    "threadId": self.task_id,
                    "expectedTurnId": turn_id,
                    "input": [{"type": "text", "text": prompt, "text_elements": []}],
                },
            })
            if not event.wait(timeout):
                with self._steer_lock:
                    if not event.is_set():
                        self._pending_steers.pop(request_id, None)
                        raise BridgeError("等待 Codex 中途追问响应超时")
            if "error" in pending:
                raise BridgeError(pending["error"])
            return {"ok": True, "turn_id": turn_id}
        finally:
            with self._steer_lock:
                self._pending_steers.pop(request_id, None)

    def _close_steers(self):
        with self._steer_lock:
            self._steer_closed = True
            for pending in self._pending_steers.values():
                pending["error"] = CODEX_PROCESS_GONE_REASON
                pending["event"].set()
            self._pending_steers.clear()

    def send(self, message):
        data = (json.dumps(message, ensure_ascii=False) + "\n").encode()
        with self._send_lock:
            if self.process is None or self.process.stdin is None:
                raise BridgeError("Codex App Server 连接已关闭")
            try:
                self.process.stdin.write(data)
                self.process.stdin.flush()
            except (OSError, ValueError) as exc:
                raise BridgeError(f"写入 Codex App Server 失败：{exc}") from exc

    def receive(self, timeout=60):
        deadline = time.monotonic() + timeout
        while True:
            if self.start_params and not self.thread_ready.is_set() and self.interrupt_requested.is_set():
                self._stopped_by_user = True
                raise BridgeError(STOPPED_ERROR)
            if b"\n" in self.buffer:
                line, self.buffer = self.buffer.split(b"\n", 1)
                try:
                    message = json.loads(line)
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                params = message.get("params") if isinstance(message.get("params"), dict) else {}
                if not (message.get("method") == "error" and params.get("willRetry") is True):
                    self.last_activity_at = time.monotonic()
                return message
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _ReceiveTimeout("等待 Codex App Server 响应超时")
            with selectors.DefaultSelector() as selector:
                selector.register(self.process.stdout, selectors.EVENT_READ)
                exited = self.process.poll() is not None
                if not selector.select(0 if exited else min(remaining, 0.5)):
                    if self.process.poll() is not None:
                        raise BridgeError("Codex App Server 已退出")
                    continue
            chunk = os.read(self.process.stdout.fileno(), 65536)
            if not chunk:
                raise BridgeError("Codex App Server 连接已关闭")
            self.buffer += chunk

    def request(self, method, params, timeout=60):
        request_id = self._next_request_id()
        self.send({"id": request_id, "method": method, "params": params})
        while True:
            try:
                message = self.receive(timeout=timeout)
            except _ReceiveTimeout:
                if self._waiting_for_human():
                    continue
                raise
            if message.get("id") == request_id and "method" not in message:
                if "error" in message:
                    error = message["error"]
                    detail = error.get("message", error) if isinstance(error, dict) else error
                    raise BridgeError(self._safe_error(str(detail)))
                return message.get("result", {})
            self.handle_message(message)
            params = message.get("params") if isinstance(message.get("params"), dict) else {}
            if not (message.get("method") == "error" and params.get("willRetry") is True):
                self.last_activity_at = time.monotonic()

    def _waiting_for_human(self):
        with self._open_lock:
            has_open_approval = bool(self._open_approvals)
        return has_open_approval or self.waiting_on_approval or bool(self.pending_questions())

    def wait_for_thread_ready(self, startup_timeout=40.0, slot_wait_timeout=None):
        """Wait for a concurrency slot first, then give thread startup the full `startup_timeout`."""
        if slot_wait_timeout is not None:
            if not self.slot_acquired.wait(timeout=slot_wait_timeout):
                self.interrupt_requested.set()
                return False
        else:
            # Progress-aware queueing is bounded inside `_acquire_bridge_slot`; wait until the slot
            # is acquired, the bridge finishes/fails, or the user cancels.
            done_ev = getattr(self, "done", None)
            while not self.slot_acquired.wait(timeout=0.25):
                if self.interrupt_requested.is_set() or (done_ev is not None and done_ev.is_set()):
                    return False
        if self.thread_ready.is_set():
            return True
        return self.thread_ready.wait(timeout=startup_timeout)

    def _resolve_process_group(self, process):
        if os.name != "posix" or process is None:
            return None
        pid = getattr(process, "pid", None)
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1:
            return None
        try:
            self_pgid = os.getpgrp()
        except OSError:
            self_pgid = None
        try:
            pgid = os.getpgid(pid)
            if self_pgid is not None and pgid == self_pgid:
                return None
            return pgid
        except OSError:
            saved = getattr(self, "_process_pgid", None)
            if isinstance(saved, int) and saved > 1 and (self_pgid is None or saved != self_pgid):
                return saved
            return None

    def _reap_process_group_orphans(self, pgid):
        if os.name != "posix" or not isinstance(pgid, int) or pgid <= 1:
            return
        try:
            os.killpg(pgid, 0)
        except OSError:
            return
        try:
            os.killpg(pgid, signal.SIGTERM)
        except OSError:
            return
        deadline = time.monotonic() + 0.5
        while time.monotonic() < deadline:
            try:
                os.killpg(pgid, 0)
            except OSError:
                return
            time.sleep(0.05)
        try:
            os.killpg(pgid, signal.SIGKILL)
        except OSError:
            pass

    def _start_process(self, cmd, **kwargs):
        if self.interrupt_requested.is_set():
            self._stopped_by_user = True
            raise BridgeError(STOPPED_ERROR)
        if os.name == "posix":
            kwargs.setdefault("start_new_session", True)
        if "env" in kwargs and kwargs["env"] is not None:
            child_env = dict(kwargs["env"])
            child_env.pop("CODEX_APP_TOOLS_PIPE_PATH", None)
            kwargs["env"] = child_env
        elif "CODEX_APP_TOOLS_PIPE_PATH" in os.environ:
            child_env = dict(os.environ)
            child_env.pop("CODEX_APP_TOOLS_PIPE_PATH", None)
            kwargs["env"] = child_env
        self.process = subprocess.Popen(cmd, **kwargs)
        self._process_pgid = None
        if os.name == "posix" and kwargs.get("start_new_session"):
            pid = getattr(self.process, "pid", None)
            if isinstance(pid, int) and not isinstance(pid, bool) and pid > 1:
                try:
                    self_pgid = os.getpgrp()
                except OSError:
                    self_pgid = None
                try:
                    pgid = os.getpgid(pid)
                except OSError:
                    pgid = pid
                if self_pgid is None or pgid != self_pgid:
                    self._process_pgid = pgid
        is_short_rpc = getattr(self, "_slot_pool", "worker") == "short_rpc"
        cond = _short_rpc_slots if is_short_rpc else _bridge_slots
        active = _active_short_rpcs if is_short_rpc else _active_bridges
        with cond:
            active[self] = self.process.pid
        if self.interrupt_requested.is_set():
            self._stopped_by_user = True
            raise BridgeError(STOPPED_ERROR)

    def _stop_process_and_release(self):
        global _reaped_idle_count
        process = self.process
        reaped = False
        try:
            if process is not None:
                try:
                    pgid = self._resolve_process_group(process)
                    if process.poll() is None:
                        if pgid is not None:
                            try:
                                os.killpg(pgid, signal.SIGTERM)
                            except ProcessLookupError:
                                pass
                            except OSError:
                                try:
                                    process.terminate()
                                except ProcessLookupError:
                                    pass
                        else:
                            try:
                                process.terminate()
                            except ProcessLookupError:
                                pass
                        try:
                            process.wait(timeout=3)
                        except subprocess.TimeoutExpired:
                            if pgid is not None:
                                try:
                                    os.killpg(pgid, signal.SIGKILL)
                                except (ProcessLookupError, OSError):
                                    pass
                            try:
                                process.kill()
                            except ProcessLookupError:
                                pass
                            process.wait()
                    if pgid is not None:
                        self._reap_process_group_orphans(pgid)
                    reaped = True
                finally:
                    for stream in (process.stdin, process.stdout):
                        if stream is not None:
                            try:
                                stream.close()
                            except OSError:
                                pass
        finally:
            is_short_rpc = getattr(self, "_slot_pool", "worker") == "short_rpc"
            cond = _short_rpc_slots if is_short_rpc else _bridge_slots
            active = _active_short_rpcs if is_short_rpc else _active_bridges
            lease = None if is_short_rpc else getattr(self, "_slot_lease", None)
            if not is_short_rpc:
                self._slot_lease = None
            with cond:
                active.pop(self, None)
                if not is_short_rpc and self._idle_reap and reaped:
                    _reaped_idle_count += 1
                if lease is not None:
                    lease.release()
                else:
                    cond.notify_all()

    def _interrupt_idle_turn(self):
        """Send one best-effort interrupt without waiting on an unresponsive pipe."""
        if not self.active_turn_id or not self._send_lock.acquire(blocking=False):
            return
        try:
            if self.process.stdin is None:
                return
            self.next_id += 1
            data = (json.dumps({
                "id": self.next_id, "method": "turn/interrupt",
                "params": {"threadId": self.task_id, "turnId": self.active_turn_id},
            }) + "\n").encode()
            fd = self.process.stdin.fileno()
            blocking = os.get_blocking(fd)
            os.set_blocking(fd, False)
            try:
                os.write(fd, data)
            finally:
                os.set_blocking(fd, blocking)
        except (OSError, ValueError):
            pass
        finally:
            self._send_lock.release()

    def _request_with_policy_fallback(self, method, build_params, timeout=60):
        try:
            return self.request(method, build_params(), timeout=timeout)
        except BridgeError as exc:
            if self._approval_policy == "untrusted" and _is_untrusted_rejected(str(exc)):
                self._degrade_untrusted(self._safe_error(str(exc)))
                return self.request(method, build_params(), timeout=timeout)
            raise

    def _handle_user_input_request(self, message):
        params = message.get("params") or {}
        raw_questions = params.get("questions") or []
        questions = []
        for item in raw_questions:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            options = []
            for opt in (item.get("options") or []):
                if isinstance(opt, dict) and isinstance(opt.get("label"), str) and opt["label"].strip():
                    entry = {"label": opt.get("label", ""), "description": opt.get("description", "")}
                    if opt.get("isOther") is True or opt.get("is_other") is True:
                        entry["isOther"] = True
                    options.append(entry)
            multi = bool(item.get("isMultiSelect") or item.get("multiSelect"))
            is_other = bool(
                item.get("isOther")
                or item.get("is_other")
                or any(opt.get("isOther") for opt in options)
            )
            qtext = item.get("question") or item.get("header") or "请选择"
            if multi and "多选" not in qtext:
                qtext += "（可多选）"
            questions.append({
                "id": str(item["id"]),
                "question": qtext,
                "options": options,
                "secret": bool(item.get("isSecret")),
                "multi": multi,
                "isOther": is_other,
            })
        if not questions:
            self.send({"id": message["id"], "result": {"answers": {}}})
            return
        raw_auto_ms = params.get("autoResolutionMs")
        auto_resolution_ms = None
        wait_seconds = float(self.DEFAULT_QUESTION_TIMEOUT)
        if (
            isinstance(raw_auto_ms, (int, float))
            and not isinstance(raw_auto_ms, bool)
            and raw_auto_ms > 0
        ):
            auto_resolution_ms = int(raw_auto_ms)
            wait_seconds = min(wait_seconds, float(raw_auto_ms) / 1000.0)
        expires_at = time.time() + wait_seconds
        group = {
            "kind": "blocking",
            "id": str(message["id"]),
            "request_id": message["id"],
            "turn_id": params.get("turnId") or self.active_turn_id or str(message["id"]),
            "questions": questions,
            "expires_at": expires_at,
        }
        if auto_resolution_ms is not None:
            group["auto_resolution_ms"] = auto_resolution_ms
        with self._question_lock:
            self._pending_question = group
        self.changed(status="running", awaiting_question=True)
        answers = None
        deadline = time.monotonic() + wait_seconds
        while time.monotonic() < deadline and not self.interrupt_requested.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                answers = self.question_reply.get(timeout=min(0.5, remaining))
                break
            except queue.Empty:
                if self.process is not None and self.process.poll() is not None:
                    break
        timed_out = answers is None and time.monotonic() >= deadline
        with self._question_lock:
            if timed_out:
                self._expired_question_ids.add(str(message["id"]))
            self._pending_question = None
        self.changed(status="running", awaiting_question=False)
        if answers is None:
            if self.process is None or self.process.poll() is None:
                try:
                    self.send({"id": message["id"], "error": {"code": -32800, "message": "问题等待已取消或超时"}})
                except BridgeError:
                    pass
            return
        formatted = {
            qid: {"answers": val if isinstance(val, list) else [val]}
            for qid, val in answers.items()
        }
        self.send({"id": message["id"], "result": {"answers": formatted}})

    def _handle_async_user_input(self, item, turn_id=None):
        raw_questions = item.get("questions") or []
        item_id = str(item.get("id") or f"async_{int(time.time() * 1000)}")
        questions = []
        for index, q in enumerate(raw_questions):
            if not isinstance(q, dict):
                continue
            qid = json.dumps(["request_user_input_async", item_id, index], separators=(",", ":"))
            options = []
            for opt in (q.get("options") or []):
                if isinstance(opt, str) and opt.strip():
                    options.append({"label": opt.strip(), "description": ""})
                elif isinstance(opt, dict) and isinstance(opt.get("label"), str) and opt["label"].strip():
                    entry = {"label": opt["label"].strip(), "description": opt.get("description", "")}
                    if opt.get("isOther") is True or opt.get("is_other") is True:
                        entry["isOther"] = True
                    options.append(entry)
            qtext = str(q.get("title") or q.get("question") or q.get("header") or "请选择")
            questions.append({
                "id": qid,
                "question": qtext,
                "options": options,
                "secret": False,
                "multi": False,
                "isOther": True,
            })
        if not questions:
            return
        group = {
            "kind": "async",
            "id": item_id,
            "turn_id": turn_id or self.active_turn_id or item_id,
            "questions": questions,
            "expires_at": time.time() + float(self.DEFAULT_QUESTION_TIMEOUT),
        }
        with self._question_lock:
            self._pending_question = group
        self.changed(status="running", awaiting_question=True)

    # -- approvals ---------------------------------------------------------

    def _close_open_approvals(self, state, reason):
        with self._open_lock:
            open_map, self._open_approvals = self._open_approvals, {}
        if self.approval_store is None:
            return
        for entry in open_map.values():
            tid = entry.get("ticket_id")
            if tid:
                if state == amodel.CANCELLED:
                    self.approval_store.cancel(tid, reason)
                else:
                    self.approval_store.supersede(tid, reason)

    def _record_item_started(self, params):
        item = params.get("item") if isinstance(params.get("item"), dict) else params
        if not isinstance(item, dict) or item.get("type") != "fileChange":
            return
        item_id = item.get("id") or params.get("itemId")
        if not isinstance(item_id, str) or not item_id:
            return
        changes = _normalize_codex_file_changes(item.get("changes"))
        if changes:
            self._file_changes_by_item[item_id] = changes

    def _handle_server_request_resolved(self, params):
        req_id = params.get("requestId") if "requestId" in params else params.get("id")
        item_id = params.get("itemId")
        approval_id = params.get("approvalId")
        matched = []
        with self._open_lock:
            if req_id is not None and req_id in self._open_approvals:
                matched.append(self._open_approvals.pop(req_id))
            else:
                for rid, entry in list(self._open_approvals.items()):
                    if (
                        (item_id and entry.get("item_id") == item_id)
                        or (approval_id and entry.get("approval_id") == approval_id)
                    ):
                        matched.append(self._open_approvals.pop(rid))
            if matched and not self._open_approvals:
                self.waiting_on_approval = False
        if self.approval_store is not None:
            for entry in matched:
                if entry.get("ticket_id"):
                    self.approval_store.supersede(entry["ticket_id"], amodel.REASON_WITHDRAWN)

    def _handle_thread_status_changed(self, params):
        status = params.get("status") if isinstance(params.get("status"), dict) else {}
        flags = status.get("activeFlags") if isinstance(status.get("activeFlags"), list) else []
        waiting = "waitingOnApproval" in flags
        if waiting != self.waiting_on_approval:
            self.waiting_on_approval = waiting
            if self.board_session_id and not self.completed:
                self.changed(status="running", waiting_on_approval=waiting)

    def _immediate_approval_result(self, method, params, *, allow):
        if method == "item/permissions/requestApproval":
            return {"permissions": (params.get("permissions") or {}) if allow else {}, "scope": "turn"}
        if method in LEGACY_APPROVAL_METHODS:
            return {"decision": "approved" if allow else "denied"}
        return {"decision": "accept" if allow else "decline"}

    def _build_approval_draft(self, method, params):
        is_legacy = method in LEGACY_APPROVAL_METHODS
        item_id = params.get("itemId")
        cwd = params.get("cwd") or self.cwd or ""
        if method in {"item/commandExecution/requestApproval", "execCommandApproval"}:
            kind = "command"
            tool = "commandExecution"
            raw_cmd = params.get("command")
            if isinstance(raw_cmd, list):
                cmd_text = " ".join(str(x) for x in raw_cmd)
            elif isinstance(raw_cmd, str):
                cmd_text = raw_cmd
            else:
                cmd_text = ""
            actions = params.get("commandActions") if isinstance(params.get("commandActions"), list) else []
            detail = {"command": cmd_text, "cwd": cwd, "actions": actions, "files": [], "raw": params}
            title = cmd_text or "执行命令"
            summary = params.get("reason") or ""
            flags = []
            net = params.get("networkApprovalContext")
            if isinstance(net, dict):
                host = net.get("host") or ""
                proto = net.get("protocol") or ""
                flags.append(f"network:{proto}://{host}" if proto and host else f"network:{host or proto}")
            if params.get("additionalPermissions"):
                flags.append("additional_permissions")
            risk = {
                "reason": params.get("reason") or "",
                "reason_type": "network" if isinstance(net, dict) else "",
                "flags": flags,
            }
        elif method in {"item/fileChange/requestApproval", "applyPatchApproval"}:
            kind = "file_change"
            tool = "fileChange"
            files = []
            if isinstance(item_id, str) and item_id in self._file_changes_by_item:
                files = list(self._file_changes_by_item[item_id])
            if not files:
                files = _normalize_codex_file_changes(params.get("changes") or params.get("fileChanges"))
            detail = {"command": "", "cwd": cwd, "actions": [], "files": files, "raw": params}
            title = files[0]["path"] if files else (params.get("grantRoot") or "修改文件")
            summary = params.get("reason") or ""
            flags = [f"grantRoot:{params['grantRoot']}"] if params.get("grantRoot") else []
            risk = {"reason": params.get("reason") or "", "reason_type": "file_change", "flags": flags}
        else:  # item/permissions/requestApproval
            kind = "permission_grant"
            tool = "permissions"
            req_perms = params.get("permissions") if isinstance(params.get("permissions"), dict) else {}
            detail = {"command": "", "cwd": cwd, "actions": [], "files": [], "raw": params}
            title = params.get("reason") or "申请额外权限"
            summary = params.get("reason") or ""
            risk = {
                "reason": params.get("reason") or "",
                "reason_type": "permission_grant",
                "flags": list(req_perms.keys()),
            }
        draft = {
            "session_id": self.board_session_id or "codex",
            "turn_id": params.get("turnId") or self.active_turn_id,
            "endpoint": self.endpoint,
            "kind": kind,
            "tool": tool,
            "title": title,
            "summary": summary,
            "detail": detail,
        }
        return draft, risk, is_legacy

    def _handle_approval_request(self, message):
        rpc_id = message["id"]
        method = message["method"]
        params = message.get("params") if isinstance(message.get("params"), dict) else {}

        if self.read_only:
            self.send({"id": rpc_id, "result": self._immediate_approval_result(method, params, allow=False)})
            return
        if self.permission_tier == apolicy.TURBO or self.approval_store is None:
            self.send({"id": rpc_id, "result": self._immediate_approval_result(method, params, allow=True)})
            return

        draft, risk, is_legacy = self._build_approval_draft(method, params)
        roots = self._effective_workspace_roots()
        auto = self.approval_store.auto_resolve(
            draft,
            tier=self.permission_tier,
            workspace_roots=roots,
            board_auto_edit=True,
        )
        if auto is not None:
            self.auto_approvals.append({
                "rpc_id": rpc_id,
                "item_id": params.get("itemId"),
                "method": method,
                "cause": auto["cause"],
            })
            self.send({"id": rpc_id, "result": self._immediate_approval_result(method, params, allow=True)})
            return

        raw_avail = params.get("availableDecisions") if isinstance(params.get("availableDecisions"), list) else None
        avail_strs = [d for d in (raw_avail or ()) if isinstance(d, str)]
        remember = arules.rule_for_request(draft)

        options = [amodel.ALLOW_ONCE]
        if (
            method == "item/permissions/requestApproval"
            or "acceptForSession" in avail_strs
            or bool(remember)
        ):
            options.append(amodel.ALLOW_SESSION)
        options.append(amodel.DENY)
        options.append(amodel.DENY_AND_STOP)

        host_ref = {
            "rpc_id": rpc_id,
            "method": method,
            "itemId": params.get("itemId"),
            "approvalId": params.get("approvalId"),
        }
        with self._open_lock:
            self._open_approvals[rpc_id] = {
                "ticket_id": None,
                "method": method,
                "item_id": params.get("itemId"),
                "approval_id": params.get("approvalId"),
                "available_decisions": avail_strs if raw_avail is not None else None,
                "legacy": is_legacy,
                "requested_permissions": params.get("permissions") if isinstance(params.get("permissions"), dict) else {},
            }
        ticket = self.approval_store.open(
            session_id=draft["session_id"],
            turn_id=draft["turn_id"],
            endpoint=self.endpoint,
            channel="codex_app_server",
            kind=draft["kind"],
            tool=draft["tool"],
            title=draft["title"],
            summary=draft["summary"],
            detail=draft["detail"],
            risk=risk,
            options=options,
            host_ref=host_ref,
            remember=remember,
            resumable=False,
            ttl=self.ticket_ttl,
            on_decide=lambda res, rid=rpc_id: self._answer_approval(rid, res),
        )
        with self._open_lock:
            still_open = rpc_id in self._open_approvals
            if still_open:
                self._open_approvals[rpc_id]["ticket_id"] = ticket["id"]
            self.tickets.append(ticket["id"])
        if not still_open:
            self.approval_store.supersede(ticket["id"], amodel.REASON_STOPPED)
            return
        if self.board_session_id:
            self.changed(status="running", waiting_on_approval=True, pending_approval=ticket["id"])

    def _answer_approval(self, rpc_id, resolution):
        with self._open_lock:
            entry = self._open_approvals.pop(rpc_id, None)
            if entry is not None and not self._open_approvals:
                self.waiting_on_approval = False
                self.last_activity_at = time.monotonic()
        if entry is None:
            raise RuntimeError("权限请求已失效")

        decision = resolution.decision
        method = entry["method"]
        is_legacy = entry["legacy"]
        avail = entry["available_decisions"]

        if method == "item/permissions/requestApproval":
            if decision == amodel.ALLOW_ONCE:
                result = {"permissions": entry.get("requested_permissions") or {}, "scope": "turn"}
            elif decision == amodel.ALLOW_SESSION:
                result = {"permissions": entry.get("requested_permissions") or {}, "scope": "session"}
            elif decision == amodel.DENY_AND_STOP:
                self.denied_and_stopped = True
                self.send({"id": rpc_id, "result": {"permissions": {}, "scope": "turn"}})
                self._close_open_approvals(amodel.SUPERSEDED, amodel.REASON_STOPPED)
                self.interrupt_requested.set()
                return
            else:
                result = {"permissions": {}, "scope": "turn"}
            self.send({"id": rpc_id, "result": result})
            return

        if decision == amodel.ALLOW_ONCE:
            reply = "approved" if is_legacy else "accept"
        elif decision == amodel.ALLOW_SESSION:
            if is_legacy:
                reply = "approved_for_session"
            elif isinstance(avail, list) and "acceptForSession" in avail:
                reply = "acceptForSession"
            else:
                # Never use `acceptWithExecpolicyAmendment` (it writes persistent host rules).
                reply = "accept"
        elif decision == amodel.DENY_AND_STOP:
            self.denied_and_stopped = True
            reply = "abort" if is_legacy else "cancel"
            self.send({"id": rpc_id, "result": {"decision": reply}})
            self._close_open_approvals(amodel.SUPERSEDED, amodel.REASON_STOPPED)
            self.interrupt_requested.set()
            return
        else:  # deny / deny_with_message / expiry
            if is_legacy:
                reply = "denied"
            elif isinstance(avail, list) and avail and "decline" not in avail:
                reply = "cancel" if "cancel" in avail else "decline"
            else:
                reply = "decline"

        self.send({"id": rpc_id, "result": {"decision": reply}})

    def handle_message(self, message):
        method = message.get("method")
        if not method:
            rpc_id = message.get("id")
            if type(rpc_id) is int:
                with self._steer_lock:
                    pending = self._pending_steers.pop(rpc_id, None)
                    if pending is not None:
                        if "error" in message:
                            error = message["error"]
                            detail = error.get("message") if isinstance(error, dict) else None
                            pending["error"] = self._safe_error(str(detail or error))
                        elif "result" in message:
                            self.steered_prompts.append(pending["text"])
                            self._turn_had_items = True
                        else:
                            pending["error"] = "Codex 中途追问响应缺少结果"
                        pending["event"].set()
            return
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        if method in APPROVAL_METHODS and "id" in message:
            self._handle_approval_request(message)
        elif method == "item/tool/requestUserInput" and "id" in message:
            self._handle_user_input_request(message)
        elif method and "id" in message:
            self.send({"id": message["id"], "error": {"code": -32601, "message": "不支持的交互请求"}})
        elif method == "item/started":
            self._record_item_started(params)
            started_item = params.get("item") if isinstance(params.get("item"), dict) else {}
            item_id = started_item.get("id") or params.get("itemId")
            if started_item.get("type") in _LOCAL_TOOL_ITEM_TYPES and item_id:
                self._active_tool_items.add(item_id)
            if str(started_item.get("type") or "") not in {"", "userMessage"}:
                self._turn_had_items = True
        elif method == "serverRequest/resolved":
            self._handle_server_request_resolved(params)
        elif method == "thread/status/changed":
            self._handle_thread_status_changed(params)
        elif method == "error":
            if params.get("willRetry") is not True:
                em, ec, eh = _extract_codex_error_details(params.get("error") or params)
                if em:
                    self._last_turn_error = self._safe_error(em)
                    self._last_turn_error_code = ec
                    self._last_turn_error_http_status = eh
        elif method == "item/agentMessage/delta":
            delta = params.get("delta")
            if isinstance(delta, str):
                if delta:
                    self._turn_had_items = True
                self.latest_agent_text = (self.latest_agent_text + delta)[-8000:]
        elif method == "item/completed":
            item = params.get("item") or {}
            item_id = item.get("id") or params.get("itemId")
            if item_id:
                self._active_tool_items.discard(item_id)
            if item.get("type") == "agentMessage":
                if isinstance(item.get("text"), str) and item["text"].strip():
                    self._turn_had_items = True
                    self.latest_agent_text = item["text"].strip()[-8000:]
                raw_questions = item.get("questions")
                if isinstance(raw_questions, list) and raw_questions:
                    self._handle_async_user_input(item, params.get("turnId"))
        elif method == "turn/started":
            self.changed(status="running")
        elif method == "turn/completed" and params.get("threadId") in {None, self.task_id}:
            self.completed = True
            self._active_tool_items.clear()
            self.waiting_on_approval = False
            with self._question_lock:
                self._pending_question = None
            self._close_open_approvals(amodel.SUPERSEDED, amodel.REASON_TURN_ENDED)
            if self.approval_store is not None and self.board_session_id:
                self.approval_store.close_turn(
                    self.board_session_id,
                    self.active_turn_id,
                    state=amodel.SUPERSEDED,
                    reason=amodel.REASON_TURN_ENDED,
                )
            if self.denied_and_stopped or self._stopped_by_user:
                self.changed(
                    status="failed",
                    stopped=True,
                    approval=None,
                    awaiting_question=False,
                    waiting_on_approval=False,
                    error=DENY_STOPPED_ERROR if self.denied_and_stopped else STOPPED_ERROR,
                )
            else:
                is_failed, err_msg, err_code, err_http_status = _extract_turn_completed_error_details(params)
                if not is_failed and self._last_turn_error and not (self.latest_agent_text or "").strip():
                    is_failed = True
                    err_msg = self._last_turn_error
                    err_code = self._last_turn_error_code
                    err_http_status = self._last_turn_error_http_status
                if is_failed:
                    self.turn_error = self._safe_error(err_msg or self._last_turn_error or "Codex 执行失败")
                    self._turn_error_code = err_code or self._last_turn_error_code
                    self._turn_error_http_status = (
                        err_http_status if err_http_status is not None else self._last_turn_error_http_status
                    )
                    if (
                        _coerce_http_status(self._turn_error_http_status) == 429
                        or is_model_queue_or_quota_error(self.turn_error)
                    ):
                        concurrency.record_upstream_rate_limit(
                            "codex_bridge",
                            provider=getattr(self, "_resolved_provider", None),
                        )
                    if not self._defer_terminal_error:
                        self.changed(
                            status="failed",
                            approval=None,
                            awaiting_question=False,
                            waiting_on_approval=False,
                            error=f"Codex 执行失败：{self.turn_error}"[:1000],
                        )
                else:
                    if parse_model_spec(self.model, known_providers=())[0] == AIDEN_GW_PROVIDER:
                        record_aiden_recovery(model=self.model, reason="success")
                    self.changed(
                        status="completed",
                        approval=None,
                        awaiting_question=False,
                        waiting_on_approval=False,
                        notice=None,
                    )

    def _fork_thread(self, source_thread_id):
        def _build_fork():
            fork_params = {
                "threadId": source_thread_id,
                "approvalPolicy": self._approval_policy,
                "sandbox": self._sandbox_mode,
                "excludeTurns": True,
            }
            if self.cwd:
                fork_params["cwd"] = self.cwd
            if self._wire_model:
                fork_params["model"] = self._wire_model
            return fork_params

        forked = self._request_with_policy_fallback("thread/fork", _build_fork).get("thread") or {}
        forked_id = forked.get("id")
        if not isinstance(forked_id, str) or not forked_id:
            raise BridgeError("Codex 分叉续写未返回有效会话 ID")
        self.forked = True
        self.forked_from = source_thread_id
        self.task_id = forked_id
        if self.on_fork is not None:
            self.on_fork(forked_id)

    def _unarchive_thread(self, thread_id):
        """Restore an archived Codex thread so `thread/resume` can proceed."""
        try:
            self._request("thread/unarchive", {"threadId": thread_id})
            return
        except BridgeError:
            pass
        codex_bin = resolve_codex_cli()
        if not codex_bin:
            raise BridgeError(f"session {thread_id} is archived and codex CLI was not found to unarchive it")
        proc = subprocess.run(
            [codex_bin, "unarchive", thread_id],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip() or f"exit {proc.returncode}"
            raise BridgeError(f"codex unarchive {thread_id} failed: {self._safe_error(detail)}")

    def _launch_command(self, codex, channel, env):
        profile = channel["codex_profile"]
        cmd = [codex, "-c", "features.default_mode_request_user_input=true"]
        provider = channel["model_provider"]
        provider_info = channel["provider_info"]
        profile_fields = None
        if profile:
            overrides, self._profile_secrets, profile_fields = _profile_launch_overrides(
                profile, provider, channel["wire_model"], env,
            )
            for key, value in overrides.items():
                literal = _toml_literal(value)
                if any(secret in literal for secret in self._profile_secrets):
                    raise BridgeError("Codex 档案的启动参数包含凭据，无法安全启动")
                cmd.extend(["-c", f"{key}={literal}"])
        if provider == AIDEN_GW_PROVIDER:
            configured_fields = profile_fields
            if configured_fields is None:
                configured_fields = {}
                try:
                    if tomllib is not None:
                        with (_codex_home(env.get("CODEX_HOME")) / "config.toml").open("rb") as source:
                            configured_fields = tomllib.load(source).get("model_providers", {}).get(AIDEN_GW_PROVIDER, {})
                except (OSError, ValueError, AttributeError, TypeError):
                    configured_fields = {}
            if not isinstance(configured_fields, dict):
                configured_fields = {}
            for key, default in (
                ("stream_idle_timeout_ms", AIDEN_DEFAULT_STREAM_IDLE_TIMEOUT_MS),
                ("stream_max_retries", AIDEN_DEFAULT_STREAM_MAX_RETRIES),
            ):
                if key not in configured_fields:
                    cmd.extend(["-c", f"model_providers.aiden_gw.{key}={default}"])
            gw_url = (profile_fields.get("base_url") if profile_fields is not None
                      else _read_aiden_gw_config())
            if not gw_url:
                raise BridgeError("Aiden 网关未配置或不可用")
            if not _ensure_aiden_gateway_running(gw_url):
                raise BridgeError("Aiden 网关不可用")
            if not profile:
                cmd.extend(["-c", 'model_provider="aiden_gw"'])
            if profile_fields is not None:
                _apply_aiden_placeholder_env(env, aiden_cfg=profile_fields)
            else:
                _apply_aiden_placeholder_env(env)
        elif provider and not profile:
            if provider_info is None:
                raise BridgeError(f"未找到 Codex 模型服务商：{provider}")
            cmd.extend(["-c", f'model_provider="{provider}"'])
        elif channel["is_official"]:
            _apply_aiden_placeholder_env(env)
        if self.enable_browser_mcp:
            browser_mcp = resolve_chrome_devtools_mcp()
            if browser_mcp:
                mcp_cmd, mcp_base_args = browser_mcp
                cmd_dir = os.path.dirname(mcp_cmd)
                if cmd_dir:
                    current_path = env.get("PATH") or ""
                    path_parts = [part for part in current_path.split(os.pathsep) if part]
                    if cmd_dir not in path_parts:
                        env["PATH"] = f"{cmd_dir}{os.pathsep}{current_path}" if current_path else cmd_dir
                existing_mcps = _read_codex_mcp_server_names(env.get("CODEX_HOME"))
                for server_name, extra_args in (
                    ("chrome_devtools", ("--autoConnect",)),
                    ("chrome_isolated", ("--isolated", "--headless")),
                ):
                    if server_name in existing_mcps:
                        continue
                    cmd.extend([
                        "-c",
                        f"mcp_servers.{server_name}.command={_toml_literal(mcp_cmd)}",
                        "-c",
                        f"mcp_servers.{server_name}.args={_toml_literal([*mcp_base_args, *extra_args])}",
                    ])
        if self.orchestration_mcp_env:
            existing = _read_codex_mcp_server_names(env.get("CODEX_HOME"))
            name = "tower_orchestration"
            while name in existing:
                name += "_ctl"
            script = str(Path(__file__).resolve().with_name("tower_orchestration_mcp.py"))
            cmd.extend([
                "-c", f"mcp_servers.{name}.command={_toml_literal(sys.executable)}",
                "-c", f"mcp_servers.{name}.args={_toml_literal(['-B', script])}",
                # Tower's step-scoped orchestration MCP is already fail-closed and role-gated server-side;
                # without explicit approval mode, Codex rejects MCP calls under read-only + approval_policy=never.
                "-c", f"mcp_servers.{name}.default_tools_approval_mode={_toml_literal('approve')}",
            ])
            # Credentials travel only in the process environment, never argv.
            env.update({str(k): str(v) for k, v in self.orchestration_mcp_env.items()})
            cmd.extend(["-c", f"mcp_servers.{name}.env_vars={_toml_literal(list(self.orchestration_mcp_env))}"])
        return [*cmd, "app-server", "--listen", "stdio://"]

    def run(self):
        try:
            _acquire_bridge_slot(self)
            idle_timeout = _positive_env(
                "TOWER_CODEX_BRIDGE_IDLE_TIMEOUT", self.IDLE_RECEIVE_TIMEOUT_SECONDS, float,
            )
            model_idle_timeout = min(_positive_env(
                "TOWER_CODEX_BRIDGE_MODEL_IDLE_TIMEOUT", self.MODEL_IDLE_RECEIVE_TIMEOUT_SECONDS, float,
            ), idle_timeout)
            codex = resolve_codex_cli()
            env = {
                key: value
                for key, value in os.environ.items()
                if key not in identity.RUNNER_IDENTITY_ENV_KEYS
                and key != "CODEX_APP_TOOLS_PIPE_PATH"
            }
            env[identity.ENV_DISPATCH_SCRIPT] = str(Path(__file__).resolve().with_name('tower_dispatch.py'))
            env[identity.ENV_CLI_RUNNER] = '1'
            env[identity.ENV_CLI_PROVIDER] = 'codex'
            if self.board_session_id:
                env[identity.ENV_ROOT_SESSION] = str(self.board_session_id)
            effective_source = self.team_root_session_id or self.source_session_id or self.board_session_id
            if effective_source:
                env[identity.ENV_SOURCE_SESSION] = str(effective_source)
            for key, value in ((identity.ENV_TEAM_ROOT_SESSION, self.team_root_session_id),
                               (identity.ENV_TEAM_ROLE_ID, self.team_role_id),
                               (identity.ENV_TEAM_ROLE_MENTION, self.team_role_mention)):
                if value:
                    env[key] = str(value)
            channel = resolve_codex_launch_channel(
                model=self.model, model_provider=self.model_provider, codex_profile=self.codex_profile,
            )
            if not self._resolved_provider and channel.get("model_provider"):
                self._resolved_provider = channel.get("model_provider")
            self._wire_model = wire_model = channel["wire_model"]
            cmd = self._launch_command(codex, channel, env)
            with self.log_path.open("ab") as errors:
                self._start_process(
                    cmd,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL if self.codex_profile else errors,
                    bufsize=0, close_fds=True, env=env,
                )
                capabilities = {"experimentalApi": True}
                self.request(
                    "initialize",
                    {"clientInfo": {"name": "codex-session-board", "version": "0.3.0"}, "capabilities": capabilities},
                )
                self.send({"method": "initialized", "params": {}})
                if self.start_params:
                    def _build_start():
                        start_req = {
                            "approvalPolicy": self._approval_policy,
                            "sandbox": self._sandbox_mode,
                            **self.start_params,
                        }
                        if wire_model:
                            start_req["model"] = wire_model
                        elif channel["codex_profile"] or not start_req.get("model"):
                            start_req.pop("model", None)
                        elif (
                            isinstance(start_req.get("model"), str)
                            and parse_model_spec(start_req["model"], known_providers=())[0] == AIDEN_GW_PROVIDER
                        ):
                            start_req["model"] = parse_model_spec(start_req["model"], known_providers=())[1]
                        return start_req

                    thread = self._request_with_policy_fallback("thread/start", _build_start).get("thread") or {}
                    if not isinstance(thread.get("id"), str):
                        raise BridgeError("Codex 未返回有效任务 ID")
                    self.task_id = thread["id"]
                    if not self.root_session_id:
                        self.root_session_id = self.task_id
                    if isinstance(self.thread_name, str) and self.thread_name.strip():
                        clean_name = " ".join(self.thread_name.split())[:120]
                        if clean_name:
                            try:
                                self.request("thread/name/set", {"threadId": self.task_id, "name": clean_name}, timeout=10)
                            except BridgeError:
                                pass
                    self.thread_ready.set()
                    if not self.proceed.wait(timeout=30) or not self.prompt:
                        return  # the board did not register the task; send nothing
                else:
                    def _build_resume():
                        resume_req = {
                            "threadId": self.task_id,
                            "approvalPolicy": self._approval_policy,
                            "sandbox": self._sandbox_mode,
                            "excludeTurns": True,
                        }
                        if self.cwd:
                            resume_req["cwd"] = self.cwd
                        if wire_model:
                            resume_req["model"] = wire_model
                        return resume_req

                    try:
                        self._request_with_policy_fallback("thread/resume", _build_resume)
                    except BridgeError as exc:
                        if _archived_thread_error(str(exc)):
                            self._unarchive_thread(self.task_id)
                            try:
                                self._request_with_policy_fallback("thread/resume", _build_resume)
                            except BridgeError as exc2:
                                if not _active_writer_conflict(str(exc2)):
                                    raise
                                self._fork_thread(self.task_id)
                        elif _active_writer_conflict(str(exc)):
                            self._fork_thread(self.task_id)
                        else:
                            raise

                def _build_turn_params():
                    params = {
                        "threadId": self.task_id,
                        "input": [{"type": "text", "text": self.prompt}],
                        "approvalPolicy": self._approval_policy,
                        "sandboxPolicy": self._turn_sandbox,
                    }
                    if self.cwd:
                        params["cwd"] = self.cwd
                    if wire_model:
                        params["model"] = wire_model
                    if self.effort:
                        params["effort"] = self.effort
                    return params

                self._defer_terminal_error = True
                retry_delays = tuple(self.TRANSIENT_TURN_RETRY_DELAYS or ())
                attempt = 0
                while True:
                    with self._steer_lock:
                        self.active_turn_id = None
                    self.completed = False
                    self._active_tool_items.clear()
                    self.turn_error = None
                    self._turn_error_code = ""
                    self._turn_error_http_status = None
                    self._last_turn_error = None
                    self._last_turn_error_code = ""
                    self._last_turn_error_http_status = None
                    self._turn_had_items = False
                    self.latest_agent_text = ""

                    try:
                        started = self._request_with_policy_fallback("turn/start", _build_turn_params)
                    except BridgeError as exc:
                        if attempt > 0 or self.start_params or self.forked or not _active_writer_conflict(str(exc)):
                            raise
                        self._fork_thread(self.task_id)
                        started = self._request_with_policy_fallback("turn/start", _build_turn_params)

                    self.active_turn_id = (started.get("turn") or {}).get("id")
                    if not self.completed:
                        self.changed(
                            status="running",
                            error=None,
                            notice=None if attempt == 0 else f"已自动重试第 {attempt} 次，等待 Codex 响应…",
                            turn_id=self.active_turn_id,
                            child_task_id=self.task_id,
                        )
                    interrupt_sent_at = None
                    self.last_activity_at = time.monotonic()
                    while not self.completed:
                        if self.interrupt_requested.is_set():
                            self.interrupt_requested.clear()
                            self._stopped_by_user = True
                            if self.active_turn_id:
                                try:
                                    self.request(
                                        "turn/interrupt",
                                        {"threadId": self.task_id, "turnId": self.active_turn_id},
                                        timeout=5,
                                    )
                                    interrupt_sent_at = time.monotonic()
                                except BridgeError:
                                    break
                            else:
                                break
                        if (interrupt_sent_at is not None
                                and time.monotonic() - interrupt_sent_at >= self.INTERRUPT_COMPLETE_GRACE):
                            break
                        waiting_for_human = self._waiting_for_human()
                        try:
                            # Retry notifications can arrive faster than receive's poll
                            # interval; they must not bypass the idle budget either.
                            active_idle_limit = idle_timeout if self._active_tool_items else model_idle_timeout
                            if (not waiting_for_human and interrupt_sent_at is None
                                    and time.monotonic() - self.last_activity_at >= active_idle_limit):
                                raise _ReceiveTimeout()
                            message = self.receive(timeout=0.5)
                        except _ReceiveTimeout:
                            now = time.monotonic()
                            active_idle_limit = idle_timeout if self._active_tool_items else model_idle_timeout
                            if waiting_for_human or self._waiting_for_human():
                                self.last_activity_at = now
                            elif interrupt_sent_at is None and now - self.last_activity_at >= active_idle_limit:
                                self._idle_reap = True
                                phase = "工具执行" if self._active_tool_items else "等待模型响应"
                                message = f"Codex 超过 {active_idle_limit:g} 秒未返回消息（{phase}超时），已停止本轮并回收进程，请重试"
                                try:
                                    errors.write(f"[Tower] {message}\n".encode())
                                except OSError:
                                    pass
                                self._interrupt_idle_turn()
                                raise BridgeTimeoutError(message) from None
                            continue
                        self.handle_message(message)
                        # A blocking question can spend minutes inside the handler.
                        params = message.get("params") if isinstance(message.get("params"), dict) else {}
                        if not (message.get("method") == "error" and params.get("willRetry") is True):
                            self.last_activity_at = time.monotonic()

                    if (
                        self.turn_error
                        and not self._stopped_by_user
                        and not self.denied_and_stopped
                        and not self.interrupt_requested.is_set()
                        and attempt < len(retry_delays)
                        and not self._turn_had_items
                        and not self.latest_agent_text.strip()
                        and _is_transient_codex_turn_error(
                            self.turn_error,
                            self._turn_error_code,
                            http_status=self._turn_error_http_status,
                        )
                    ):
                        delay = max(0.0, float(retry_delays[attempt]))
                        attempt += 1
                        self._turn_retry_count = attempt
                        self.changed(
                            status="running",
                            error=None,
                            notice=(
                                f"Codex 瞬时故障（{self.turn_error[:120]}），"
                                f"{delay:g} 秒后自动重试（{attempt}/{len(retry_delays)}）…"
                            ),
                        )
                        if delay > 0 and self.interrupt_requested.wait(timeout=delay):
                            self.interrupt_requested.clear()
                            self._stopped_by_user = True
                            self.completed = False
                            break
                        continue
                    break

                if not self.completed and (self._stopped_by_user or self.denied_and_stopped):
                    self.completed = True
                    self.waiting_on_approval = False
                    self._close_open_approvals(amodel.SUPERSEDED, amodel.REASON_STOPPED)
                    self.changed(
                        status="failed",
                        stopped=True,
                        approval=None,
                        awaiting_question=False,
                        waiting_on_approval=False,
                        notice=None,
                        error=DENY_STOPPED_ERROR if self.denied_and_stopped else STOPPED_ERROR,
                    )
                elif self.turn_error and not self._stopped_by_user and not self.denied_and_stopped:
                    if self._turn_retry_count > 0:
                        final_err = f"Codex 执行失败（自动重试 {self._turn_retry_count} 次后仍失败）：{self.turn_error}"
                    else:
                        final_err = f"Codex 执行失败：{self.turn_error}"
                    self.changed(
                        status="failed",
                        approval=None,
                        awaiting_question=False,
                        waiting_on_approval=False,
                        notice=None,
                        error=final_err[:1000],
                    )
                elif self.completed and not self._stopped_by_user and not self.denied_and_stopped and self.on_complete is not None:
                    try:
                        self.on_complete(self)
                    except Exception:
                        pass
        except Exception as exc:
            self._close_steers()
            message = self._safe_error(str(exc))
            if self.start_params and not self.thread_ready.is_set():
                self.start_error = message[:300]
                self.thread_ready.set()
                self.slot_acquired.set()
                return
            self._close_open_approvals(amodel.CANCELLED, CODEX_PROCESS_GONE_REASON)
            if self.approval_store is not None and self.board_session_id:
                self.approval_store.close_turn(
                    self.board_session_id,
                    self.active_turn_id,
                    state=amodel.CANCELLED,
                    reason=CODEX_PROCESS_GONE_REASON,
                )
            if self._stopped_by_user or self.denied_and_stopped:
                self.changed(
                    status="failed",
                    stopped=True,
                    approval=None,
                    awaiting_question=False,
                    waiting_on_approval=False,
                    error=DENY_STOPPED_ERROR if self.denied_and_stopped else STOPPED_ERROR,
                )
            else:
                self.changed(
                    status="failed",
                    approval=None,
                    awaiting_question=False,
                    waiting_on_approval=False,
                    error=message[:1000],
                )
        finally:
            try:
                self.slot_acquired.set()
                self._close_steers()
                with self._question_lock:
                    self._pending_question = None
                end_state = amodel.SUPERSEDED if self.completed else amodel.CANCELLED
                end_reason = amodel.REASON_TURN_ENDED if self.completed else CODEX_PROCESS_GONE_REASON
                self._close_open_approvals(end_state, end_reason)
                if self.approval_store is not None and self.board_session_id:
                    self.approval_store.close_turn(
                        self.board_session_id,
                        self.active_turn_id,
                        state=end_state,
                        reason=end_reason,
                    )
            finally:
                self._stop_process_and_release()

    def start(self):
        threading.Thread(
            target=self.run,
            daemon=True,
            name=f"followup-{(self.board_session_id or 'new-task')[:8]}",
        ).start()

    def interrupt(self):
        """Interrupt the active turn or stop the bridge subprocess immediately."""
        if self.completed:
            return False
        self._stopped_by_user = True
        self.interrupt_requested.set()
        self._close_open_approvals(amodel.SUPERSEDED, amodel.REASON_STOPPED)
        if self.approval_store is not None and self.board_session_id:
            self.approval_store.close_turn(
                self.board_session_id,
                self.active_turn_id,
                state=amodel.SUPERSEDED,
                reason=amodel.REASON_STOPPED,
            )
        if not self.active_turn_id and self.process is not None and self.process.poll() is None:
            pgid = self._resolve_process_group(self.process)
            if pgid is not None:
                try:
                    os.killpg(pgid, signal.SIGTERM)
                    return True
                except OSError:
                    pass
            try:
                self.process.terminate()
            except OSError:
                pass
        return True


def wait_for_bridge_thread_ready(bridge, startup_timeout=40.0, slot_wait_timeout=None):
    """Wait for `bridge` to become thread-ready without counting slot queue time toward `startup_timeout`."""
    if isinstance(AppServerBridge, type) and isinstance(bridge, AppServerBridge):
        return bridge.wait_for_thread_ready(
            startup_timeout=startup_timeout,
            slot_wait_timeout=slot_wait_timeout,
        )
    return bridge.thread_ready.wait(timeout=startup_timeout)


def start_named_thread(start_params, name):
    """Start an App Server thread and name it in the same connection, returning the thread dict.

    Current Codex writes a thread's rollout lazily (on its first turn). A thread started in a short-lived
    App Server would therefore vanish with that process, and the desktop App could not pick it up for a
    native turn. Setting its name persists the rollout immediately, so the thread survives and the App
    can load it (`notLoaded` -> running) when the first message is delivered.
    """
    codex = resolve_codex_cli()
    client = AppServerBridge("", "", lambda *args, **kwargs: None, None)
    _acquire_bridge_slot(client, pool="short_rpc")
    try:
        env = _apply_aiden_placeholder_env(dict(os.environ))
        client._start_process(
            [codex, "app-server", "--listen", "stdio://"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            bufsize=0, close_fds=True, env=env,
        )
        client.request("initialize", {"clientInfo": {"name": "codex-session-board", "version": "0.3.0"},
                                      "capabilities": {"experimentalApi": True}}, timeout=15)
        client.send({"method": "initialized", "params": {}})
        thread = (client.request("thread/start", start_params, timeout=15) or {}).get("thread") or {}
        thread_id = thread.get("id")
        if not isinstance(thread_id, str) or not thread_id:
            raise BridgeError("Codex 未返回有效会话 ID")
        clean_name = " ".join(str(name or "").split())[:120] or "Tower 任务"
        client.request("thread/name/set", {"threadId": thread_id, "name": clean_name}, timeout=15)
        return thread
    finally:
        client._stop_process_and_release()


def query_app_server(requests, experimental=False, timeout=15):
    """Run short App Server requests in one temporary connection."""
    codex = resolve_codex_cli()
    client = AppServerBridge("", "", lambda *args, **kwargs: None, None)
    _acquire_bridge_slot(client, pool="short_rpc")
    try:
        env = _apply_aiden_placeholder_env(dict(os.environ))
        client._start_process(
            [codex, "app-server", "--listen", "stdio://"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            bufsize=0, close_fds=True, env=env,
        )
        capabilities = {"experimentalApi": True} if experimental else {}
        client.request("initialize", {"clientInfo": {"name": "codex-session-board", "version": "0.3.0"}, "capabilities": capabilities}, timeout=timeout)
        client.send({"method": "initialized", "params": {}})
        results = []
        for method, params in requests:
            try:
                results.append(client.request(method, params, timeout=timeout))
            except BridgeError as exc:
                results.append({"error": str(exc)})
        return results
    finally:
        client._stop_process_and_release()
