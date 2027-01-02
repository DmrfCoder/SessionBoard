"""Guard the Tower HTTPS snippet's cache policies, sandboxes and relay routes."""

from pathlib import Path
import re
import unittest


CONFIG = Path(__file__).resolve().parents[1] / 'deploy' / 'jofun-tower.conf'
HASHED_SANDBOX = r'~ "^/tower/(?:.+/)?(visual-sandbox-[0-9a-f]{16}\.html)$"'
LEGACY_SANDBOX = r'~ ^/tower/(?:.+/)?visual-sandbox\.html$'


class DeployNginxConfigTest(unittest.TestCase):
    def test_managed_security_headers_match_shell_csp(self):
        root = CONFIG.parent.parent
        source = (CONFIG.parent / 'tower-security-headers.conf').read_text()
        headers = dict(re.findall(r'^add_header ([\w-]+) "([^"]+)" always;$', source, re.M))
        self.assertEqual(len(source.splitlines()), 8)
        csp = headers.pop('Content-Security-Policy')
        self.assertEqual(headers, {
            'Strict-Transport-Security': 'max-age=31536000; includeSubDomains',
            'X-Content-Type-Options': 'nosniff', 'X-Frame-Options': 'DENY',
            'Referrer-Policy': 'no-referrer', 'Cross-Origin-Opener-Policy': 'same-origin',
            'Cross-Origin-Resource-Policy': 'same-origin',
            'Permissions-Policy': 'camera=(), microphone=(), geolocation=()',
        })
        self.assertIn("media-src 'self' blob:", csp)
        build = (root / 'web' / 'build.mjs').read_text()
        shell = re.search(r'export const SHELL_CSP = \[(.*?)\]\.join', build, re.S).group(1)
        directives = re.findall(r'"([^"]+)"', shell)
        self.assertEqual(csp.split('; '),
                         [d.replace('<relay-host>', 'jofun.net') for d in directives]
                         + ['upgrade-insecure-requests'])

    @classmethod
    def setUpClass(cls):
        cls.locations = dict(re.findall(r'^location (.+?) \{\n(.*?)^\}', CONFIG.read_text(), re.M | re.S))

    def test_compression_and_existing_asset_policies(self):
        for location in (
            '^~ /tower/assets/', '/tower/', '= /tower/files.json', '= /tower/SHA256SUMS',
            r'~ ^/tower/(?:.+/)?preview-frame\.html$', r'~ ^/tower/(?:.+/)?mermaid-frame\.html$',
            HASHED_SANDBOX, LEGACY_SANDBOX,
        ):
            with self.subTest(location=location):
                body = self.locations[location]
                for directive in ('gzip on;', 'gzip_static on;', 'gzip_vary on;', 'gzip_comp_level 5;', 'gzip_min_length 1024;'):
                    self.assertIn(f'    {directive}', body.splitlines())

        assets = self.locations['^~ /tower/assets/']
        index = self.locations['/tower/']
        types = 'gzip_types text/plain text/css application/javascript text/javascript application/json image/svg+xml;'
        include = 'include /etc/nginx/snippets/tower-security-headers.conf;'
        self.assertIn(types, assets)
        self.assertIn(types, index)
        self.assertIn(include, assets)
        self.assertIn(include, index)
        self.assertIn('try_files $uri /tower/index.html;', index)
        self.assertIn('add_header Cache-Control "no-store" always;', index)
        self.assertIn(r'location ~ ^/tower/assets/(?:vendor/mermaid-|mermaid-frame-)[0-9a-f]+\.(?:js|css)$', assets)
        self.assertIn('add_header Access-Control-Allow-Origin "*" always;', assets)
        self.assertIn('add_header Cross-Origin-Resource-Policy "cross-origin" always;', assets)
        self.assertIn('try_files $uri =404;', assets)

        preview_frame = self.locations[r'~ ^/tower/(?:.+/)?preview-frame\.html$']
        csp_match = re.search(r'add_header Content-Security-Policy "([^"]+)" always;', preview_frame)
        self.assertIsNotNone(csp_match)
        preview_policy = dict(d.strip().split(' ', 1) for d in csp_match.group(1).split(';'))
        self.assertEqual(preview_policy['default-src'], "'none'")
        self.assertEqual(preview_policy['connect-src'], "'none'")
        self.assertEqual(preview_policy['frame-src'], 'blob: data:')
        self.assertEqual(preview_policy['child-src'], 'blob: data:')
        self.assertEqual(preview_policy['frame-ancestors'], 'https://jofun.net')

    def test_hashed_sandbox_shares_strict_headers_with_legacy_route(self):
        hashed = self.locations[HASHED_SANDBOX]
        legacy = self.locations[LEGACY_SANDBOX]
        self.assertLess(list(self.locations).index(HASHED_SANDBOX), list(self.locations).index(LEGACY_SANDBOX))
        self.assertIn('try_files /tower/$1 =404;', hashed)
        self.assertIn('add_header Cache-Control "public, max-age=31536000, immutable" always;', hashed)
        self.assertIn('try_files /tower/visual-sandbox.html =404;', legacy)
        self.assertIn('add_header Cache-Control "no-cache" always;', legacy)

        header_pattern = r'^    add_header (?!Cache-Control)([\w-]+) "([^"]+)" always;'
        headers = dict(re.findall(header_pattern, hashed, re.M))
        self.assertEqual(headers, dict(re.findall(header_pattern, legacy, re.M)))
        policy = dict(directive.strip().split(' ', 1) for directive in headers['Content-Security-Policy'].split(';'))
        self.assertEqual(policy['sandbox'], 'allow-scripts')
        self.assertEqual(policy['frame-ancestors'], 'https://jofun.net')
        self.assertEqual(policy['script-src'], "'unsafe-inline'")
        for directive in ('default-src', 'connect-src', 'frame-src', 'child-src', 'object-src', 'media-src', 'form-action', 'base-uri'):
            self.assertEqual(policy[directive], "'none'", directive)
        self.assertEqual(headers['X-Frame-Options'], 'SAMEORIGIN')
        self.assertEqual(headers['Strict-Transport-Security'], 'max-age=31536000; includeSubDomains')
        self.assertEqual(headers['X-Content-Type-Options'], 'nosniff')
        self.assertEqual(headers['Referrer-Policy'], 'no-referrer')

    def test_relay_websockets_keep_upgrade_headers_and_reject_unknown_routes(self):
        for endpoint in ('agent', 'client', 'feishu-agent'):
            with self.subTest(endpoint=endpoint):
                body = self.locations[f'= /tower/v1/{endpoint}']
                for directive in (
                    'if ($host != jofun.net) { return 404; }',
                    'proxy_pass http://127.0.0.1:50560;', 'proxy_http_version 1.1;',
                    'proxy_set_header Upgrade $http_upgrade;', 'proxy_set_header Connection $tower_connection_upgrade;',
                    'proxy_set_header Host $host;', 'proxy_set_header X-Real-IP $remote_addr;',
                    'proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;',
                    'proxy_set_header X-Forwarded-Proto https;', 'proxy_buffering off;', 'proxy_request_buffering off;',
                    'proxy_read_timeout 3600s;', 'proxy_send_timeout 3600s;', 'client_max_body_size 16m;',
                    'access_log /var/log/nginx/sz-traffic.log sz_traffic buffer=64k flush=5s;',
                ):
                    self.assertIn(directive, body)
        self.assertEqual(self.locations['^~ /tower/v1/'].strip(), 'return 404;')
