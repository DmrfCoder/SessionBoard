"""Per-turn duration and token consumption normalization across all hosts.

Every host transcript reader (Codex, Claude, Antigravity, TRAE, Teams) funnels
through these helpers so that:
- Every completed turn's final assistant message carries a uniform `turn_metrics`
  dict (`duration_ms`, `tokens`, `input_tokens`, `cache_read_tokens`,
  `cache_write_tokens`, `output_tokens`, optional `reasoning_tokens`, `steps`).
- Active (running) turns expose live `current_turn_metrics` (`started_at`,
  elapsed `duration_ms`, accumulated `tokens` and breakdown) for real-time UI.
- Token sums stay strictly consistent with the board's existing `last_turn_tokens`
  convention across Codex, Claude, and Antigravity.
"""
from datetime import datetime
import time

from tatai.core.turn_triggers import is_turn_boundary_message


def parse_timestamp_seconds(value):
    """Parse an ISO-8601 string or Unix epoch (s or ms) into float epoch seconds."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        num = float(value)
        if num <= 0:
            return None
        return num / 1000.0 if num > 1e11 else num
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            num = float(raw)
            if num > 0:
                return num / 1000.0 if num > 1e11 else num
        except ValueError:
            pass
        try:
            return datetime.fromisoformat(raw.replace('Z', '+00:00')).timestamp()
        except ValueError:
            return None
    return None


def _nonneg_int(val):
    if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
        return val
    return None


def normalize_usage(
    *,
    input_tokens=None,
    cache_read_tokens=None,
    cache_write_tokens=None,
    output_tokens=None,
    reasoning_tokens=None,
    total_tokens=None,
    codex_style=False,
):
    """Normalize raw host usage counters into the board's canonical breakdown dict.

    When ``codex_style`` is True, ``input_tokens`` already includes cached reads
    (OpenAI/Codex convention), so non-cached input is ``max(0, input - cache_read)``
    and ``total_tokens`` equals ``raw_input + raw_output`` (or explicit total).
    """
    raw_in = _nonneg_int(input_tokens)
    raw_cr = _nonneg_int(cache_read_tokens)
    raw_cw = _nonneg_int(cache_write_tokens)
    raw_out = _nonneg_int(output_tokens)
    raw_reason = _nonneg_int(reasoning_tokens)
    raw_total = _nonneg_int(total_tokens)

    if all(v is None for v in (raw_in, raw_cr, raw_cw, raw_out, raw_total)):
        return None

    cr = raw_cr or 0
    cw = raw_cw or 0
    out = raw_out or 0
    if codex_style:
        uncached_in = max(0, (raw_in or 0) - cr)
        total = raw_total if raw_total is not None else ((raw_in or 0) + out)
    else:
        uncached_in = raw_in or 0
        total = raw_total if raw_total is not None else (uncached_in + cr + cw + out)

    result = {
        'total_tokens': total,
        'input_tokens': uncached_in,
        'cache_read_tokens': cr,
        'cache_write_tokens': cw,
        'output_tokens': out,
    }
    if raw_reason and raw_reason > 0:
        result['reasoning_tokens'] = raw_reason
    return result


def subtract_usage(current, baseline, *, codex_style=True):
    """Compute non-negative token delta between cumulative `current` and `baseline` dicts."""
    if not isinstance(current, dict):
        return None
    base = baseline if isinstance(baseline, dict) else {}

    def _delta(key):
        cur_v = _nonneg_int(current.get(key))
        if cur_v is None:
            return None
        base_v = _nonneg_int(base.get(key)) or 0
        return max(0, cur_v - base_v)

    return normalize_usage(
        input_tokens=_delta('input_tokens'),
        cache_read_tokens=_delta('cached_input_tokens') if codex_style else _delta('cache_read_tokens'),
        cache_write_tokens=_delta('cache_write_input_tokens') if codex_style else _delta('cache_write_tokens'),
        output_tokens=_delta('output_tokens'),
        reasoning_tokens=_delta('reasoning_output_tokens') if codex_style else _delta('reasoning_tokens'),
        total_tokens=_delta('total_tokens'),
        codex_style=codex_style,
    )


def merge_usage_list(usages):
    """Sum a sequence of normalized usage dicts into one turn-level usage dict."""
    valid = [u for u in usages if isinstance(u, dict) and isinstance(u.get('total_tokens'), int)]
    if not valid:
        return None
    total = sum(u['total_tokens'] for u in valid)
    inp = sum(int(u.get('input_tokens') or 0) for u in valid)
    cr = sum(int(u.get('cache_read_tokens') or 0) for u in valid)
    cw = sum(int(u.get('cache_write_tokens') or 0) for u in valid)
    out = sum(int(u.get('output_tokens') or 0) for u in valid)
    reason = sum(int(u.get('reasoning_tokens') or 0) for u in valid)
    merged = {
        'total_tokens': total,
        'input_tokens': inp,
        'cache_read_tokens': cr,
        'cache_write_tokens': cw,
        'output_tokens': out,
        'steps': len(valid),
    }
    first = next((u for u in valid if sum(
        int(u.get(key) or 0) for key in ('input_tokens', 'cache_read_tokens', 'cache_write_tokens')
    ) > 0), valid[0])
    merged['first_call_input_tokens'] = int(first.get('input_tokens') or 0)
    merged['first_call_cache_read_tokens'] = int(first.get('cache_read_tokens') or 0)
    if int(first.get('cache_write_tokens') or 0) > 0:
        merged['first_call_cache_write_tokens'] = int(first['cache_write_tokens'])
    if reason > 0:
        merged['reasoning_tokens'] = reason
    return merged


def _build_turn_metrics_dict(duration_ms=None, usage=None, *, started_at=None, active=False):
    metrics = {}
    if isinstance(duration_ms, (int, float)) and not isinstance(duration_ms, bool) and duration_ms >= 0:
        metrics['duration_ms'] = int(round(duration_ms))
    if isinstance(usage, dict) and isinstance(usage.get('total_tokens'), int) and usage['total_tokens'] >= 0:
        metrics['tokens'] = usage['total_tokens']
        metrics['input_tokens'] = int(usage.get('input_tokens') or 0)
        metrics['cache_read_tokens'] = int(usage.get('cache_read_tokens') or 0)
        metrics['cache_write_tokens'] = int(usage.get('cache_write_tokens') or 0)
        metrics['output_tokens'] = int(usage.get('output_tokens') or 0)
        if int(usage.get('reasoning_tokens') or 0) > 0:
            metrics['reasoning_tokens'] = int(usage['reasoning_tokens'])
        if int(usage.get('steps') or 0) > 0:
            metrics['steps'] = int(usage['steps'])
    if isinstance(usage, dict):
        for key in ('first_call_input_tokens', 'first_call_cache_read_tokens', 'first_call_cache_write_tokens'):
            value = _nonneg_int(usage.get(key))
            if value is not None:
                metrics[key] = value
    if isinstance(started_at, (int, float)) and not isinstance(started_at, bool) and started_at > 0:
        metrics['started_at'] = float(started_at)
    if active:
        metrics['active'] = True
    return metrics or None


def attach_turn_metrics(
    messages,
    *,
    open_turn=False,
    fallback_turn_started_at=None,
    fallback_last_duration_ms=None,
    fallback_last_tokens=None,
    fallback_last_usage=None,
):
    """Attach per-turn `turn_metrics` onto assistant messages and return `(current_turn_metrics, revision_bump)`.

    Internal helper fields (`_usage`, `_usage_key`, `_turn_usages`, `_codex_turn_metrics`)
    are popped from every message so the public transcript payload stays clean.
    """
    if not isinstance(messages, list):
        return None, 0

    # Consecutive boundaries before any assistant output advance the turn start
    # to the latest input that triggered the reply.
    turns = []
    current_turn = None
    for idx, msg in enumerate(messages):
        if not isinstance(msg, dict):
            continue
        role = msg.get('role')
        if is_turn_boundary_message(msg):
            ts = parse_timestamp_seconds(msg.get('timestamp'))
            if current_turn is not None and not current_turn['assistant_indices']:
                if ts is not None:
                    current_turn['user_ts'] = ts
                current_turn['user_idx'] = idx
            else:
                current_turn = {
                    'user_idx': idx,
                    'user_ts': ts,
                    'assistant_indices': [],
                    'usage_by_key': {},
                    'usage_list': [],
                    'codex_metrics': None,
                    'last_asst_ts': None,
                }
                turns.append(current_turn)
        elif role == 'assistant':
            if current_turn is None:
                current_turn = {
                    'user_idx': None,
                    'user_ts': None,
                    'assistant_indices': [],
                    'usage_by_key': {},
                    'usage_list': [],
                    'codex_metrics': None,
                    'last_asst_ts': None,
                }
                turns.append(current_turn)
            current_turn['assistant_indices'].append(idx)
            ts = parse_timestamp_seconds(msg.get('timestamp'))
            if ts is not None:
                if current_turn['last_asst_ts'] is None or ts >= current_turn['last_asst_ts']:
                    current_turn['last_asst_ts'] = ts

            extra_map = msg.pop('_turn_usages', None)
            if isinstance(extra_map, dict):
                for ukey, uval in extra_map.items():
                    if isinstance(uval, dict):
                        current_turn['usage_by_key'][ukey] = uval

            raw_u = msg.pop('_usage', None)
            ukey = msg.pop('_usage_key', None)
            if isinstance(raw_u, dict):
                if ukey is not None:
                    current_turn['usage_by_key'][ukey] = raw_u
                else:
                    current_turn['usage_list'].append(raw_u)

            codex_m = msg.pop('_codex_turn_metrics', None)
            if isinstance(codex_m, dict):
                current_turn['codex_metrics'] = codex_m
        else:
            msg.pop('_usage', None)
            msg.pop('_usage_key', None)
            msg.pop('_turn_usages', None)
            msg.pop('_codex_turn_metrics', None)

    current_turn_metrics = None
    metrics_rev = 0

    for t_idx, turn in enumerate(turns):
        is_last = (t_idx == len(turns) - 1)
        is_active = bool(is_last and open_turn)
        asst_indices = turn['assistant_indices']

        codex_m = turn['codex_metrics']
        duration_ms = None
        usage = None
        started_at = turn['user_ts']

        if isinstance(codex_m, dict):
            if isinstance(codex_m.get('started_at'), (int, float)):
                started_at = float(codex_m['started_at'])
            if isinstance(codex_m.get('duration_ms'), (int, float)) and codex_m['duration_ms'] >= 0:
                duration_ms = int(round(codex_m['duration_ms']))
            if isinstance(codex_m.get('usage'), dict):
                usage = dict(codex_m['usage'])

        if usage is None:
            combined = list(turn['usage_by_key'].values()) + list(turn['usage_list'])
            if combined:
                usage = merge_usage_list(combined)

        if duration_ms is None and not is_active:
            if started_at is not None and turn['last_asst_ts'] is not None and turn['last_asst_ts'] >= started_at:
                delta_ms = round((turn['last_asst_ts'] - started_at) * 1000)
                if 0 <= delta_ms <= 24 * 3600 * 1000:
                    duration_ms = int(delta_ms)

        if is_last:
            if is_active:
                if started_at is None and isinstance(fallback_turn_started_at, (int, float)) and fallback_turn_started_at > 0:
                    started_at = float(fallback_turn_started_at)
                if usage is None and isinstance(fallback_last_usage, dict):
                    usage = dict(fallback_last_usage)
                elif usage is None and isinstance(fallback_last_tokens, int) and fallback_last_tokens >= 0:
                    usage = {'total_tokens': fallback_last_tokens}
            else:
                if duration_ms is None and isinstance(fallback_last_duration_ms, (int, float)) and fallback_last_duration_ms >= 0:
                    duration_ms = int(round(fallback_last_duration_ms))
                if usage is None and isinstance(fallback_last_usage, dict):
                    usage = dict(fallback_last_usage)
                elif usage is None and isinstance(fallback_last_tokens, int) and fallback_last_tokens >= 0:
                    usage = {'total_tokens': fallback_last_tokens}

        if is_active:
            elapsed_ms = None
            if started_at is not None:
                elapsed_ms = max(0, int(round((time.time() - started_at) * 1000)))
            current_turn_metrics = _build_turn_metrics_dict(
                duration_ms=elapsed_ms,
                usage=usage,
                started_at=started_at,
                active=True,
            )
            # Attach live accumulated token count onto the latest assistant step when present,
            # without fabricating a final completed duration on a still-running message.
            if asst_indices and usage is not None:
                metrics_rev += int(usage.get('total_tokens') or 0)
            continue

        metrics = _build_turn_metrics_dict(duration_ms=duration_ms, usage=usage)
        if is_last:
            current_turn_metrics = metrics
        if metrics is None or not asst_indices:
            continue

        # Attach to the turn's last formal final_answer, or fallback to its last assistant message.
        target_idx = None
        for idx in reversed(asst_indices):
            if messages[idx].get('phase') == 'final_answer':
                target_idx = idx
                break
        if target_idx is None:
            target_idx = asst_indices[-1]
        messages[target_idx]['turn_metrics'] = metrics
        metrics_rev += 1 + (int(metrics.get('tokens') or 0) % 1000003) + (int(metrics.get('duration_ms') or 0) // 100)

    if open_turn and current_turn_metrics is None and isinstance(fallback_turn_started_at, (int, float)) and fallback_turn_started_at > 0:
        elapsed_ms = max(0, int(round((time.time() - float(fallback_turn_started_at)) * 1000)))
        fb_usage = dict(fallback_last_usage) if isinstance(fallback_last_usage, dict) else (
            {'total_tokens': fallback_last_tokens} if isinstance(fallback_last_tokens, int) and fallback_last_tokens >= 0 else None
        )
        current_turn_metrics = _build_turn_metrics_dict(
            duration_ms=elapsed_ms,
            usage=fb_usage,
            started_at=float(fallback_turn_started_at),
            active=True,
        )

    # Also keep a compact integer revision delta so transcripts invalidate cleanly when
    # post-answer metrics (e.g. Codex task_complete/token_count) arrive milliseconds later.
    return current_turn_metrics, (metrics_rev % 1000000007)
