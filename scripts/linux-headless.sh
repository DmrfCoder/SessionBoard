#!/usr/bin/env bash
set -euo pipefail

# Headless Linux (Debian DevBox, user-space Python 3.12) lifecycle and health check for Tower.
#
# Environment variables:
#   BOARD_DATA_DIR        Runtime data directory (default: ~/.tower-devbox)
#   BOARD_PORT            Loopback HTTP port (default: 50544)
#   BOARD_WORKSPACE_ROOTS Colon-separated extra safe workspace roots for headless sessions
#   TOWER_PYTHON          Explicit Python >= 3.10 interpreter override
#   PIP_INDEX_URL         Optional internal PyPI mirror URL for install-deps
#   PIP_TRUSTED_HOST      Optional trusted host for internal PyPI mirror
#   HEALTH_TIMEOUT        Seconds to wait for /health during start (default: 15)

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

export BOARD_DATA_DIR="${BOARD_DATA_DIR:-${HOME}/.tower-devbox}"
export BOARD_PORT="${BOARD_PORT:-50544}"
export PYTHONDONTWRITEBYTECODE=1
if [ -n "${BOARD_WORKSPACE_ROOTS:-}" ]; then
    export BOARD_WORKSPACE_ROOTS
fi

# Prioritize ~/.local/bin so user-space aiden / codex / claude win over system binaries.
case ":${PATH:-}:" in
    *":${HOME}/.local/bin:"*)
        # Move ~/.local/bin to the very front even if it appeared later in PATH.
        export PATH="${HOME}/.local/bin:${PATH}"
        ;;
    *)
        export PATH="${HOME}/.local/bin:${PATH:-/usr/local/bin:/usr/bin:/bin}"
        ;;
esac

PID_FILE="${BOARD_DATA_DIR}/server.pid"
LOG_FILE="${BOARD_DATA_DIR}/server.log"
VENV_DIR="${BOARD_DATA_DIR}/venv"
HEALTH_TIMEOUT="${HEALTH_TIMEOUT:-15}"

die() {
    printf 'tower-headless: %s\n' "$*" >&2
    exit 1
}

validate_port() {
    case "${BOARD_PORT}" in
        ''|*[!0-9]*) die "BOARD_PORT must be an integer (got: ${BOARD_PORT})" ;;
    esac
    if [ "${BOARD_PORT}" -lt 1 ] || [ "${BOARD_PORT}" -gt 65535 ]; then
        die "BOARD_PORT must be between 1 and 65535 (got: ${BOARD_PORT})"
    fi
}

python_is_usable() {
    [ -n "${1:-}" ] && [ -x "${1}" ] && "${1}" -c 'import sys; sys.exit(sys.version_info < (3, 10))' >/dev/null 2>&1
}

resolve_python() {
    if [ -n "${TOWER_PYTHON:-}" ]; then
        if python_is_usable "${TOWER_PYTHON}"; then
            printf '%s\n' "${TOWER_PYTHON}"
            return 0
        fi
        die "TOWER_PYTHON is not a usable Python >= 3.10 interpreter: ${TOWER_PYTHON}"
    fi
    if python_is_usable "${VENV_DIR}/bin/python"; then
        printf '%s\n' "${VENV_DIR}/bin/python"
        return 0
    fi
    local candidate resolved
    for candidate in python3.12 python3.13 python3.11 python3.10 python3; do
        resolved="$(command -v "${candidate}" 2>/dev/null || true)"
        if python_is_usable "${resolved}"; then
            printf '%s\n' "${resolved}"
            return 0
        fi
    done
    die "Python >= 3.10 not found in PATH"
}

pid_is_tower() {
    local pid="$1"
    [ -n "${pid}" ] || return 1
    kill -0 "${pid}" 2>/dev/null || return 1
    if [ -r "/proc/${pid}/cmdline" ]; then
        tr '\0' ' ' < "/proc/${pid}/cmdline" 2>/dev/null | grep -q 'scripts/server.py' && return 0
        return 1
    fi
    ps -p "${pid}" -o command= 2>/dev/null | grep -q 'scripts/server.py'
}

read_pid() {
    if [ -f "${PID_FILE}" ] && [ ! -L "${PID_FILE}" ]; then
        local pid
        IFS= read -r pid < "${PID_FILE}" || true
        case "${pid}" in
            ''|*[!0-9]*) return 1 ;;
            *) printf '%s\n' "${pid}"; return 0 ;;
        esac
    fi
    return 1
}

probe_health() {
    local py="$1"
    "${py}" -B - "${BOARD_PORT}" <<'PY'
import json
import sys
import urllib.error
import urllib.request

port = int(sys.argv[1])
url = f"http://127.0.0.1:{port}/health"
try:
    with urllib.request.urlopen(url, timeout=2.0) as resp:
        raw = resp.read(65536).decode("utf-8", errors="replace")
        data = json.loads(raw)
        if resp.status == 200 and isinstance(data, dict) and (
            data.get("ok") is True
            or (bool(data.get("service")) and isinstance(data.get("pid"), int) and not isinstance(data.get("pid"), bool))
        ):
            print(json.dumps(data, ensure_ascii=False))
            sys.exit(0)
except Exception:
    pass
sys.exit(1)
PY
}

cmd_env() {
    validate_port
    local py
    py="$(resolve_python)"
    printf 'REPO_ROOT=%s\n' "${REPO_ROOT}"
    printf 'BOARD_DATA_DIR=%s\n' "${BOARD_DATA_DIR}"
    printf 'BOARD_PORT=%s\n' "${BOARD_PORT}"
    printf 'BOARD_WORKSPACE_ROOTS=%s\n' "${BOARD_WORKSPACE_ROOTS:-}"
    printf 'PYTHON_BIN=%s\n' "${py}"
    printf 'PATH=%s\n' "${PATH}"
    printf 'AIDEN_BIN=%s\n' "$(command -v aiden 2>/dev/null || true)"
    printf 'CODEX_BIN=%s\n' "$(command -v codex 2>/dev/null || true)"
    printf 'CLAUDE_BIN=%s\n' "$(command -v claude 2>/dev/null || true)"
}

cmd_start() {
    validate_port
    local py existing_pid
    py="$(resolve_python)"
    mkdir -p "${BOARD_DATA_DIR}"
    chmod 700 "${BOARD_DATA_DIR}" 2>/dev/null || true

    if existing_pid="$(read_pid)" && pid_is_tower "${existing_pid}"; then
        if probe_health "${py}" >/dev/null; then
            printf 'Tower headless already running (pid=%s port=%s data_dir=%s)\n' "${existing_pid}" "${BOARD_PORT}" "${BOARD_DATA_DIR}"
            return 0
        fi
        die "PID ${existing_pid} is running but /health on 127.0.0.1:${BOARD_PORT} is unhealthy; run stop or restart"
    fi

    rm -f "${PID_FILE}"
    nohup "${py}" -B "${REPO_ROOT}/scripts/server.py" >>"${LOG_FILE}" 2>&1 </dev/null &
    local new_pid="$!"
    printf '%s\n' "${new_pid}" > "${PID_FILE}"

    local elapsed=0
    local max_ticks=$((HEALTH_TIMEOUT * 5))
    while [ "${elapsed}" -lt "${max_ticks}" ]; do
        if ! kill -0 "${new_pid}" 2>/dev/null; then
            rm -f "${PID_FILE}"
            printf 'Tower headless exited early. Recent log:\n' >&2
            tail -n 40 "${LOG_FILE}" >&2 || true
            exit 1
        fi
        if [ -f "${BOARD_DATA_DIR}/token" ] && probe_health "${py}" >/dev/null; then
            printf 'Tower headless started (pid=%s port=%s data_dir=%s)\n' "${new_pid}" "${BOARD_PORT}" "${BOARD_DATA_DIR}"
            return 0
        fi
        sleep 0.2
        elapsed=$((elapsed + 1))
    done

    printf 'Tower headless did not become healthy within %ss. Recent log:\n' "${HEALTH_TIMEOUT}" >&2
    tail -n 40 "${LOG_FILE}" >&2 || true
    exit 1
}

cmd_stop() {
    local pid
    if ! pid="$(read_pid)"; then
        printf 'Tower headless is not running (no pid file at %s)\n' "${PID_FILE}"
        return 0
    fi
    if ! pid_is_tower "${pid}"; then
        rm -f "${PID_FILE}"
        printf 'Removed stale pid file (pid=%s was not Tower)\n' "${pid}"
        return 0
    fi
    kill -TERM "${pid}" 2>/dev/null || true
    local i=0
    while [ "${i}" -lt 50 ]; do
        if ! kill -0 "${pid}" 2>/dev/null; then
            rm -f "${PID_FILE}"
            printf 'Tower headless stopped (pid=%s)\n' "${pid}"
            return 0
        fi
        sleep 0.2
        i=$((i + 1))
    done
    kill -KILL "${pid}" 2>/dev/null || true
    rm -f "${PID_FILE}"
    printf 'Tower headless killed (pid=%s)\n' "${pid}"
}

cmd_health() {
    validate_port
    local json_mode=0
    while [ "$#" -gt 0 ]; do
        case "$1" in
            --json) json_mode=1 ;;
            *) die "Unknown option for health/status: $1" ;;
        esac
        shift
    done
    local py pid="" pid_alive=0 healthy=0 health_json=""
    py="$(resolve_python)"
    if pid="$(read_pid)" && pid_is_tower "${pid}"; then
        pid_alive=1
    else
        pid=""
    fi
    if health_json="$(probe_health "${py}")"; then
        healthy=1
    fi

    "${py}" -B - "${json_mode}" "${healthy}" "${pid_alive}" "${pid}" "${BOARD_PORT}" "${BOARD_DATA_DIR}" "${health_json}" <<'PY'
import importlib.util
import json
import os
from pathlib import Path
import shutil
import stat
import sys

json_mode = sys.argv[1] == "1"
healthy = sys.argv[2] == "1"
pid_alive = sys.argv[3] == "1"
pid = int(sys.argv[4]) if sys.argv[4] else None
port = int(sys.argv[5])
data_dir = Path(sys.argv[6])
health_payload = json.loads(sys.argv[7]) if sys.argv[7] else None

token_path = data_dir / "token"
token_ok = False
try:
    st = token_path.lstat()
    token_ok = stat.S_ISREG(st.st_mode) and stat.S_IMODE(st.st_mode) == 0o600
except OSError:
    token_ok = False

report = {
    "ok": bool(healthy),
    "running": bool(pid_alive or healthy),
    "pid": pid,
    "port": port,
    "data_dir": str(data_dir),
    "token_ready": token_ok,
    "python": sys.executable,
    "python_version": ".".join(map(str, sys.version_info[:3])),
    "binaries": {
        name: shutil.which(name) for name in ("aiden", "codex", "claude")
    },
    "optional_packages": {
        pkg: importlib.util.find_spec(pkg) is not None for pkg in ("cryptography", "websockets")
    },
    "workspace_roots": [p for p in (os.environ.get("BOARD_WORKSPACE_ROOTS") or "").split(os.pathsep) if p.strip()],
    "health": health_payload,
}

if json_mode:
    print(json.dumps(report, ensure_ascii=False))
else:
    state = "healthy" if report["ok"] else ("unhealthy" if report["running"] else "stopped")
    print(f"Tower headless: {state} (port={port}, pid={pid}, data_dir={data_dir}, token_ready={token_ok})")
    bins = ", ".join(f"{k}={v or 'missing'}" for k, v in report["binaries"].items())
    pkgs = ", ".join(f"{k}={'ok' if v else 'missing'}" for k, v in report["optional_packages"].items())
    print(f"  python: {report['python']} ({report['python_version']})")
    print(f"  bins:   {bins}")
    print(f"  deps:   {pkgs}")

sys.exit(0 if report["ok"] else 1)
PY
}

cmd_install_deps() {
    local mode="venv"
    local index_url="${PIP_INDEX_URL:-}"
    local trusted_host="${PIP_TRUSTED_HOST:-}"
    while [ "$#" -gt 0 ]; do
        case "$1" in
            --user) mode="user" ;;
            --venv) mode="venv" ;;
            --index-url)
                [ "$#" -ge 2 ] || die "--index-url requires a URL"
                index_url="$2"
                shift
                ;;
            --trusted-host)
                [ "$#" -ge 2 ] || die "--trusted-host requires a host"
                trusted_host="$2"
                shift
                ;;
            *) die "Unknown option for install-deps: $1" ;;
        esac
        shift
    done

    local base_py
    base_py="$(resolve_python)"
    local pip_args=(-m pip install --disable-pip-version-check)
    if [ -n "${index_url}" ]; then
        pip_args+=(--index-url "${index_url}")
    fi
    if [ -n "${trusted_host}" ]; then
        pip_args+=(--trusted-host "${trusted_host}")
    fi

    if [ "${mode}" = "venv" ]; then
        mkdir -p "${BOARD_DATA_DIR}"
        chmod 700 "${BOARD_DATA_DIR}" 2>/dev/null || true
        if [ ! -x "${VENV_DIR}/bin/python" ]; then
            "${base_py}" -m venv "${VENV_DIR}"
        fi
        "${VENV_DIR}/bin/python" "${pip_args[@]}" "cryptography>=44,<49" "websockets>=14,<16"
        printf 'Installed optional deps into %s\n' "${VENV_DIR}"
    else
        "${base_py}" "${pip_args[@]}" --user "cryptography>=44,<49" "websockets>=14,<16"
        printf 'Installed optional deps into user site-packages for %s\n' "${base_py}"
    fi
}

usage() {
    cat <<'EOF'
Usage: scripts/linux-headless.sh <command> [options]

Commands:
  start                  Start Tower headless daemon on 127.0.0.1:$BOARD_PORT
  stop                   Gracefully stop the managed daemon
  restart                Stop then start the managed daemon
  status [--json]        Report process, /health, CLI binaries, and optional packages
  health [--json]        Alias for status
  install-deps [opts]    Install optional cryptography & websockets (--venv|--user, --index-url, --trusted-host)
  env                    Print resolved paths, port, Python, and CLI binaries
EOF
}

cmd="${1:-}"
if [ -z "${cmd}" ]; then
    usage >&2
    exit 2
fi
shift

case "${cmd}" in
    start) cmd_start "$@" ;;
    stop) cmd_stop "$@" ;;
    restart) cmd_stop; cmd_start "$@" ;;
    status|health) cmd_health "$@" ;;
    install-deps) cmd_install_deps "$@" ;;
    env|print-env) cmd_env "$@" ;;
    -h|--help|help) usage ;;
    *) die "Unknown command: ${cmd}" ;;
esac

