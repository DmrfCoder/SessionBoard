"""Request a one-time local browser bootstrap URL from the running board and print it.

This helper only prints the URL to stdout and never invokes ``open`` or any browser directly.
"""
import argparse
import http.client
import json
import os
from pathlib import Path
import stat
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(1, str(ROOT))

from tatai import identity, paths
from tatai.web.auth import DEFAULT_BOOTSTRAP_TTL, HEADER_BOARD_TOKEN, validate_next_path


def _read_board_token(data_dir):
    token_path = Path(data_dir) / 'token'
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0)
    try:
        fd = os.open(str(token_path), flags)
    except OSError as exc:
        raise RuntimeError(f'无法读取本机令牌文件（{token_path}）：{exc}') from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise RuntimeError(f'本机令牌文件状态异常（{token_path}）')
        raw = os.read(fd, 4096).decode('utf-8', errors='strict').strip()
    finally:
        os.close(fd)
    if not raw:
        raise RuntimeError(f'本机令牌文件为空（{token_path}）')
    return raw


def request_bootstrap_url(data_dir=None, host=None, port=None, next_path='/', ttl=DEFAULT_BOOTSTRAP_TTL, timeout=5.0):
    """Call POST /internal/auth/bootstrap-ticket over loopback and return the one-time URL."""
    safe_next = validate_next_path(next_path)
    actual_dir = Path(data_dir) if data_dir is not None else paths.DATA_DIR
    actual_host = host or paths.HOST
    actual_port = int(port) if port is not None else paths.PORT
    token = _read_board_token(actual_dir)
    body = json.dumps({'next': safe_next, 'ttl': ttl}, ensure_ascii=False).encode('utf-8')
    headers = {
        'Host': f'{actual_host}:{actual_port}',
        HEADER_BOARD_TOKEN: token,
        'Content-Type': 'application/json',
        'Content-Length': str(len(body)),
    }
    conn = http.client.HTTPConnection(actual_host, actual_port, timeout=timeout)
    try:
        conn.request('POST', '/internal/auth/bootstrap-ticket', body=body, headers=headers)
        response = conn.getresponse()
        raw = response.read()
    except OSError as exc:
        raise RuntimeError(f'连接本机看板服务失败（{actual_host}:{actual_port}）：{exc}') from None
    finally:
        conn.close()
    try:
        payload = json.loads(raw.decode('utf-8')) if raw else {}
    except ValueError:
        payload = {}
    if response.status != 200 or not isinstance(payload, dict) or not payload.get('url'):
        detail = payload.get('message') or payload.get('error') or f'HTTP {response.status}'
        raise RuntimeError(f'申请一次性引导链接失败：{detail}')
    return payload['url']


def main(argv=None):
    parser = argparse.ArgumentParser(description='向本机看板申请一次性浏览器引导链接并打印 URL（不自动打开浏览器）。')
    parser.add_argument('--data-dir', default=os.environ.get(identity.ENV_DATA_DIR) or str(paths.DATA_DIR))
    parser.add_argument('--port', type=int, default=int(os.environ.get(identity.ENV_PORT, str(paths.PORT))))
    parser.add_argument('--next', dest='next_path', default='/', help='鉴权后跳转的站内相对路径（默认 /）')
    parser.add_argument('--ttl', type=int, default=DEFAULT_BOOTSTRAP_TTL, help='票据有效期（秒，默认 300）')
    args = parser.parse_args(argv)
    try:
        url = request_bootstrap_url(data_dir=args.data_dir, port=args.port, next_path=args.next_path, ttl=args.ttl)
    except (RuntimeError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(url)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
