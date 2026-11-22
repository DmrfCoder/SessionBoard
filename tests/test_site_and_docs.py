"""M5-3 verification tests for LICENSE, README, docs/guide/*, and offline standalone site/."""
from html.parser import HTMLParser
from pathlib import Path
import re
import shutil
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]
GUIDE_DIR = ROOT / 'docs' / 'guide'
SITE_DIR = ROOT / 'site'

EXPECTED_GUIDES = (
    'install.md',
    'hosts.md',
    'permissions.md',
    'remote-relay.md',
    'feishu.md',
    'troubleshooting.md',
)

_MD_LINK_RE = re.compile(r'!?\[[^\]]*\]\(([^)]+)\)')
_FENCE_RE = re.compile(r'```.*?```', re.DOTALL)
_EXTERNAL_URL_RE = re.compile(r'(?:https?:)?//', re.IGNORECASE)


class _SiteHTMLValidator(HTMLParser):
    VOID_TAGS = frozenset({
        'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input',
        'link', 'meta', 'param', 'source', 'track', 'wbr',
        # SVG self-closing elements when written with /> are handled by handle_startendtag
    })

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.errors = []
        self.tags_seen = set()
        self.subresources = []
        self.anchors = []
        self.act_tabs = []
        self.matrix_rows = 0
        self.in_matrix_body = False
        self.faq_items = 0

    def _inspect_attrs(self, tag, attrs):
        attr_map = dict(attrs)
        self.tags_seen.add(tag)
        if tag in ('script', 'img', 'iframe', 'source', 'audio', 'video'):
            src = attr_map.get('src')
            if src:
                self.subresources.append((tag, 'src', src))
        if tag == 'link':
            href = attr_map.get('href')
            if href:
                self.subresources.append((tag, 'href', href))
        if tag == 'a':
            href = attr_map.get('href')
            if href:
                self.anchors.append(href)
        if tag == 'button' and 'data-act' in attr_map:
            self.act_tabs.append(attr_map['data-act'])
        if tag == 'tbody' and attr_map.get('id') == 'matrix-body':
            self.in_matrix_body = True
        if tag == 'tr' and self.in_matrix_body:
            self.matrix_rows += 1
        if tag == 'details':
            self.faq_items += 1

    def handle_starttag(self, tag, attrs):
        self._inspect_attrs(tag, attrs)
        if tag not in self.VOID_TAGS:
            self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        self._inspect_attrs(tag, attrs)

    def handle_endtag(self, tag):
        if tag == 'tbody' and self.in_matrix_body:
            self.in_matrix_body = False
        if tag in self.VOID_TAGS:
            return
        if not self.stack or self.stack[-1] != tag:
            self.errors.append(f'Unbalanced closing tag </{tag}> (stack tail={self.stack[-3:]})')
            return
        self.stack.pop()


def _extract_markdown_relative_links(md_text):
    stripped = _FENCE_RE.sub('', md_text)
    links = []
    for match in _MD_LINK_RE.finditer(stripped):
        raw = match.group(1).strip()
        # Strip optional title part: path "title"
        target = raw.split()[0].strip('<>')
        if not target or target.startswith('#') or target.startswith(('http://', 'https://', 'mailto:')):
            continue
        path_only = target.split('#', 1)[0].split('?', 1)[0]
        if path_only:
            links.append(path_only)
    return links


class LicenseAndDocsTests(unittest.TestCase):
    def test_license_is_standard_apache_2_0(self):
        lic = ROOT / 'LICENSE'
        self.assertTrue(lic.is_file() and not lic.is_symlink())
        text = lic.read_text(encoding='utf-8')
        self.assertIn('Apache License', text)
        self.assertIn('Version 2.0, January 2004', text)
        self.assertIn('TERMS AND CONDITIONS FOR USE, REPRODUCTION, AND DISTRIBUTION', text)
        self.assertIn('END OF TERMS AND CONDITIONS', text)
        self.assertGreater(len(text), 9000)

    def test_readme_and_legacy_readme_archive(self):
        readme = ROOT / 'README.md'
        legacy = ROOT / 'docs' / 'legacy-readme.md'
        # project_install.py requires README.md to be a regular file (never a symlink).
        self.assertTrue(readme.is_file() and not readme.is_symlink())
        self.assertTrue(legacy.is_file() and not legacy.is_symlink())

        readme_text = readme.read_text(encoding='utf-8')
        self.assertIn('塔台（Tatai）', readme_text)
        self.assertIn('Apache License 2.0', readme_text)
        for guide in EXPECTED_GUIDES:
            self.assertIn(f'docs/guide/{guide}', readme_text)

        legacy_text = legacy.read_text(encoding='utf-8')
        self.assertIn('# SessionBoard', legacy_text)
        self.assertIn('project_lifecycle.py install', legacy_text)

    def test_all_six_user_guides_exist_and_have_key_sections(self):
        for name in EXPECTED_GUIDES:
            path = GUIDE_DIR / name
            self.assertTrue(path.is_file() and not path.is_symlink(), f'Missing guide: {path}')
            text = path.read_text(encoding='utf-8')
            self.assertGreater(len(text), 1200, f'Guide looks too short: {name}')

        relay_doc = (GUIDE_DIR / 'remote-relay.md').read_text(encoding='utf-8')
        self.assertIn('make build-shell', relay_doc)
        self.assertIn('Content-Security-Policy', relay_doc)
        self.assertIn('SHA256SUMS', relay_doc)
        self.assertIn('/v1/', relay_doc)

        feishu_doc = (GUIDE_DIR / 'feishu.md').read_text(encoding='utf-8')
        self.assertIn('card.action.trigger', feishu_doc)
        self.assertIn('allowed_operators', feishu_doc)
        self.assertIn('第 9 步', feishu_doc)

    def test_no_broken_relative_links_in_readme_and_guides(self):
        files_to_check = [ROOT / 'README.md'] + [GUIDE_DIR / name for name in EXPECTED_GUIDES]
        broken = []
        for md_file in files_to_check:
            text = md_file.read_text(encoding='utf-8')
            for rel in _extract_markdown_relative_links(text):
                resolved = (md_file.parent / rel).resolve()
                if not resolved.exists():
                    broken.append(f'{md_file.relative_to(ROOT)} -> {rel}')
        self.assertEqual(broken, [], 'Broken relative links found:\n' + '\n'.join(broken))


class StandaloneSiteTests(unittest.TestCase):
    def test_site_files_exist_and_contain_zero_external_assets(self):
        index_html = SITE_DIR / 'index.html'
        styles_css = SITE_DIR / 'styles.css'
        app_js = SITE_DIR / 'app.js'
        for p in (index_html, styles_css, app_js):
            self.assertTrue(p.is_file() and not p.is_symlink(), f'Missing site file: {p}')

        html_text = index_html.read_text(encoding='utf-8')
        css_text = styles_css.read_text(encoding='utf-8')
        js_text = app_js.read_text(encoding='utf-8')

        # Strict offline domestic self-containment: zero external URLs in CSS/JS or HTML subresources.
        self.assertIsNone(_EXTERNAL_URL_RE.search(css_text), 'site/styles.css must not reference external URLs')
        self.assertNotIn('@import', css_text, 'site/styles.css must not use @import')
        self.assertIsNone(
            re.search(r'https?://', js_text, re.IGNORECASE),
            'site/app.js must not reference external http(s) resources',
        )
        self.assertNotIn('fonts.googleapis.com', html_text)
        self.assertNotIn('fonts.gstatic.com', html_text)

        parser = _SiteHTMLValidator()
        parser.feed(html_text)
        parser.close()

        self.assertEqual(parser.errors, [], 'HTML parse errors: ' + '; '.join(parser.errors))
        self.assertEqual(parser.stack, [], f'Unclosed HTML tags: {parser.stack}')
        for required_tag in ('html', 'head', 'body', 'header', 'main', 'footer', 'svg'):
            self.assertIn(required_tag, parser.tags_seen)

        # Every subresource (<link>, <script>, <img>, etc.) must be local and exist on disk.
        self.assertGreaterEqual(len(parser.subresources), 2)
        for tag, attr, val in parser.subresources:
            self.assertFalse(
                bool(_EXTERNAL_URL_RE.search(val)) or val.lower().startswith(('http:', 'https:')),
                f'External subresource forbidden in site/index.html: <{tag} {attr}="{val}">',
            )
            local_target = (SITE_DIR / val).resolve()
            self.assertTrue(local_target.is_file(), f'Missing local site asset: {val}')

        # Verify all relative <a href> links in site/index.html resolve cleanly.
        for href in parser.anchors:
            if href.startswith('#') or href.startswith(('http://', 'https://', 'mailto:')):
                continue
            path_only = href.split('#', 1)[0]
            if path_only:
                self.assertTrue(
                    (SITE_DIR / path_only).resolve().exists(),
                    f'Broken link in site/index.html: {href}',
                )

        # Structural product assertions: 4-act demo tabs, 7 endpoints, FAQ accordion.
        self.assertEqual(parser.act_tabs, ['0', '1', '2', '3'])
        self.assertEqual(parser.matrix_rows, 7)
        self.assertGreaterEqual(parser.faq_items, 4)

    def test_site_javascript_syntax_is_valid(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('node not available on PATH')
        check = subprocess.run(
            [node, '--check', str(SITE_DIR / 'app.js')],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(check.returncode, 0, f'site/app.js syntax error:\n{check.stderr}')


if __name__ == '__main__':
    unittest.main()
