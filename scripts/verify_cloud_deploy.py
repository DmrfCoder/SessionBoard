"""Read-only acceptance checks for Tower's cloud shell and signed OTA feed."""
from __future__ import annotations

import argparse
import hashlib
from html.parser import HTMLParser
from http.client import HTTPException
import json
from pathlib import Path
import sys
import tempfile
from urllib.parse import urljoin, urlsplit
from urllib.request import Request, urlopen

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
from tatai.core import ed25519_sig, runtime_updater

DEFAULT_BASE_URL = 'https://jofun.net/tower/'
BASE_PATH = '/tower'
FRAME_ORIGIN = 'https://jofun.net'
SHELL_FILES = ('index.html', 'files.json', 'SHA256SUMS')


class VerificationError(RuntimeError):
    pass


class ShellMetadata(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.values = {}
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag != 'meta':
            return
        fields = dict(attrs)
        name = fields.get('name')
        if name in {'board-base-path', 'board-visual-sandbox'}:
            if name in self.values:
                raise VerificationError(f'首页重复声明 {name}')
            self.values[name] = fields.get('content')


def get(url, timeout, *, limit=None, headers_only=False):
    request = Request(url, headers={'Cache-Control': 'no-cache'})
    with urlopen(request, timeout=timeout) as response:
        if response.status != 200:
            raise VerificationError(f'{url} 返回 HTTP {response.status}，要求 HTTP 200')
        if headers_only:
            return b'', response.headers, response.url
        body = response.read() if limit is None else response.read(limit + 1)
        if limit is not None and len(body) > limit:
            raise VerificationError(f'{url} 响应体超过 {limit} 字节')
        return body, response.headers, response.url


def verify_shell_csp(headers):
    policies = headers.get_all('Content-Security-Policy', [])
    if not policies:
        raise VerificationError('首页缺少 Content-Security-Policy')
    # Multiple enforced policies intersect; each must allow video playback.
    for header in policies:
        for policy in header.split(','):
            directives = {}
            for directive in policy.split(';'):
                fields = directive.strip().split()
                if fields:
                    directives.setdefault(fields[0].lower(), fields[1:])
            for name in ('default-src', 'object-src'):
                if directives.get(name) != ["'none'"]:
                    raise VerificationError(f"首页 CSP 要求 {name} 'none'")
            if not {"'self'", 'blob:'}.issubset(directives.get('media-src', [])):
                raise VerificationError("首页 CSP 缺少 media-src 'self' blob:")


def verify_sandbox(url, timeout):
    _, headers, _ = get(url, timeout, headers_only=True)
    if any(value.strip().upper() == 'DENY'
           for line in headers.get_all('X-Frame-Options', []) for value in line.split(',')):
        raise VerificationError('沙箱返回 X-Frame-Options: DENY')

    sandboxes, ancestor_lists = [], []
    for header in headers.get_all('Content-Security-Policy', []):
        for policy in header.split(','):
            directives = {}
            for directive in policy.split(';'):
                fields = directive.strip().split()
                if fields:
                    directives.setdefault(fields[0].lower(), fields[1:])
            if 'sandbox' in directives:
                sandboxes.append(directives['sandbox'])
            if 'frame-ancestors' in directives:
                ancestor_lists.append(directives['frame-ancestors'])
    if not sandboxes or any('allow-scripts' not in tokens for tokens in sandboxes):
        raise VerificationError('沙箱 CSP 缺少 sandbox allow-scripts')
    if any("'none'" in tokens for tokens in ancestor_lists):
        raise VerificationError("沙箱 CSP 包含 frame-ancestors 'none'")
    if not ancestor_lists or any(FRAME_ORIGIN not in tokens for tokens in ancestor_lists):
        raise VerificationError(f'沙箱 CSP 未通过 frame-ancestors 放行 {FRAME_ORIGIN}')


def verify_browser(url, sandbox_url, timeout, screenshot):
    # Import the browser harness directly. The tests package itself requires the
    # unit-test isolation guard, which intentionally blocks this live read-only audit.
    sys.path.insert(0, str(REPO_ROOT / 'tests' / 'harness'))
    from ui_audit import BrowserAuditor

    class CloudBrowserAuditor(BrowserAuditor):
        def __init__(self):
            super().__init__(timeout=timeout)
            self.successful_types = set()

        def _event(self, method, params):
            super()._event(method, params)
            if method == 'Network.responseReceived':
                response = params['response']
                resource_type = params.get('type')
                if urlsplit(response['url']).scheme not in {'http', 'https'}:
                    return
                if response['status'] == 200:
                    self.successful_types.add(resource_type)
                elif response['status'] < 400 and not (
                    resource_type == 'Preflight' and response['status'] == 204
                ):
                    self._http_failure(response['url'], status=response['status'])
                # The shell does not require a live session stream. If one does
                # open, check its HTTP status but do not wait for it to close.
                if resource_type != 'EventSource':
                    self.pending_headers.add(params['requestId'])
            elif method == 'Network.loadingFailed' and params.get('canceled'):
                if params.get('type') in {'Document', 'Stylesheet', 'Script', 'Image', 'Font'}:
                    self._http_failure(self.requests.get(params['requestId'], ''),
                                       error=params.get('errorText', 'resource canceled'))

    with CloudBrowserAuditor() as browser:
        browser.command('Network.setCacheDisabled', cacheDisabled=True)
        navigation = browser.command('Page.navigate', url=url)
        if navigation.get('errorText'):
            raise VerificationError(f"云端首页加载失败：{navigation['errorText']}")
        browser.wait_for("document.readyState === 'complete' && location.protocol.startsWith('http')",
                         '云端首页加载')
        browser.settle()
        report = browser.report()
        if not report['passed']:
            raise VerificationError(f'云端浏览器检查失败：{json.dumps(report, ensure_ascii=False)}')
        if not {'Document', 'Stylesheet', 'Script'}.issubset(browser.successful_types):
            raise VerificationError('云端首页或 CSS/JS 子资源未成功加载')
        page = browser.evaluate("""(() => {
            const shell = document.querySelector('main#shell');
            const sandbox = document.querySelector('meta[name="board-visual-sandbox"]')?.content;
            const rendered = element => {
                const bounds = element?.getBoundingClientRect();
                return Boolean(bounds?.width && bounds?.height && element.innerText.trim()
                    && getComputedStyle(element).visibility === 'visible');
            };
            return {
                basePath: document.querySelector('meta[name="board-base-path"]')?.content,
                sandboxUrl: sandbox ? new URL(sandbox, document.baseURI).href : null,
                rendered: Boolean(shell && (rendered(shell) || rendered(document.querySelector('#tatai-overlay')))),
            };
        })()""")
        if page.get('basePath') != BASE_PATH or page.get('sandboxUrl') != sandbox_url:
            raise VerificationError('浏览器中的子路径或沙箱地址与验收首页不一致')
        if not page.get('rendered'):
            raise VerificationError('云端首页主容器未渲染')
        if screenshot:
            screenshot.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix='.tower-screenshot-', dir=screenshot.parent) as temp:
                capture = Path(temp) / 'capture.png'
                browser.capture(capture)
                capture.replace(screenshot)
    print('云端浏览器：首屏已渲染，HTTP、控制台及页面错误均为 0')


def verify_shell(base_url, timeout, *, shell_dir=None, screenshot=None, skip_browser=False):
    index, headers, page_url = get(base_url, timeout)
    verify_shell_csp(headers)
    if shell_dir is not None:
        for name in SHELL_FILES:
            remote = index if name == 'index.html' else get(urljoin(page_url, name), timeout)[0]
            local = (shell_dir / name).read_bytes()
            if hashlib.sha256(local).digest() != hashlib.sha256(remote).digest():
                raise VerificationError(f'线上与本地 SHA-256 不一致：{name}')
        print('云端静态壳：3 份文件 SHA-256 一致')
    metadata = ShellMetadata(index.decode('utf-8')).values
    if metadata.get('board-base-path') != BASE_PATH:
        raise VerificationError(f'首页 board-base-path 必须为 {BASE_PATH}')
    sandbox_ref = metadata.get('board-visual-sandbox')
    if not sandbox_ref or not sandbox_ref.strip():
        raise VerificationError('首页缺少 board-visual-sandbox')
    sandbox_url = urljoin(page_url, sandbox_ref)
    if urlsplit(sandbox_url).scheme not in {'https', 'http'}:
        raise VerificationError('首页沙箱地址必须为 HTTP(S)')
    if not skip_browser:
        verify_browser(page_url, sandbox_url, timeout, screenshot)
    verify_sandbox(sandbox_url, timeout)
    print('云端沙箱：HTTP 200，CSP 与嵌入响应头通过')


def verify_ota(url, timeout, *, version=None, build=None):
    url = runtime_updater.validate_release_url(url)
    body, _, feed_url = get(url, timeout, limit=runtime_updater.MAX_MANIFEST_BYTES)
    feed_url = runtime_updater.validate_release_url(feed_url)
    key = ed25519_sig.parse_public_key_hex(runtime_updater.PINNED_UPDATE_PUBLIC_KEY_HEX)
    if key is None:
        raise VerificationError('运行时固定公钥缺失或格式无效')
    manifest = runtime_updater.validate_signed_manifest(json.loads(body), key, feed_url=feed_url)
    if version is not None and manifest['version'] != version:
        raise VerificationError(f"OTA 版本不一致：线上 {manifest['version']}，预期 {version}")
    if build is not None and manifest['build'] != build:
        raise VerificationError(f"OTA build 不一致：线上 {manifest['build']}，预期 {build}")
    print(f"OTA：固定公钥验签通过，version={manifest['version']} build={manifest['build']}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--shell-dir', type=Path)
    parser.add_argument('--base-url', default=DEFAULT_BASE_URL)
    parser.add_argument('--timeout', type=float, default=25)
    parser.add_argument('--screenshot', type=Path)
    parser.add_argument('--verify-ota-url')
    parser.add_argument('--verify-ota-version')
    parser.add_argument('--verify-ota-build', type=int)
    parser.add_argument('--skip-browser', action='store_true', help='仅供本地单测使用')
    parser.add_argument('--ota-only', action='store_true', help='仅验证 OTA，用于显式跳过静态壳发布')
    args = parser.parse_args(argv)
    if not 0 < args.timeout < float('inf'):
        parser.error('--timeout 必须为有限正数')
    if args.ota_only and (not args.verify_ota_url or args.shell_dir or args.skip_browser or args.screenshot):
        parser.error('--ota-only 必须指定 OTA 地址且不能同时指定静态壳选项')
    if args.screenshot and args.skip_browser:
        parser.error('--screenshot 需要浏览器验收')
    if not args.verify_ota_url and (args.verify_ota_version is not None or args.verify_ota_build is not None):
        parser.error('核对 OTA 版本或 build 时必须指定 OTA 地址')
    try:
        if not args.ota_only:
            verify_shell(args.base_url, args.timeout, shell_dir=args.shell_dir,
                         screenshot=args.screenshot, skip_browser=args.skip_browser)
        if args.verify_ota_url:
            verify_ota(args.verify_ota_url, args.timeout,
                       version=args.verify_ota_version, build=args.verify_ota_build)
    except (OSError, RuntimeError, ValueError, HTTPException) as exc:
        print(f'云端发布验收失败：{exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
