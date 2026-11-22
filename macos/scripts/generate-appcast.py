#!/usr/bin/env python3
"""Generate Sparkle 2 appcast.xml and release-manifest.json for domestic CDN releases (M5-1).

Python 3.9+ standard library only.

Produces:
- Sparkle 2 RSS 2.0 appcast XML (`xmlns:sparkle`, `sparkle:version`,
  `sparkle:shortVersionString`, `sparkle:minimumSystemVersion`, optional
  `sparkle:channel`, `<enclosure>` with CDN URL, byte length, and optional
  `sparkle:edSignature`, plus safely HTML-escaped Chinese release notes).
- Machine-readable `release-manifest.json` carrying SHA-256, byte size, CDN URL,
  EdDSA signature, minimum macOS version, and multi-release history.
"""
import argparse
from datetime import datetime, timezone
from email.utils import format_datetime
import hashlib
import html
import json
from pathlib import Path
import re
import sys
from urllib.parse import quote, urlsplit
import xml.etree.ElementTree as ET

SPARKLE_NS = 'http://www.andymatuschak.org/xml-namespaces/sparkle'
DC_NS = 'http://purl.org/dc/elements/1.1/'
DEFAULT_PRODUCT_TITLE = '塔台（Tatai）'
DEFAULT_MIN_MACOS = '13.0'
DEFAULT_LANGUAGE = 'zh-cn'
DEFAULT_DESCRIPTION = '塔台（Tatai）macOS 客户端更新源'

_SAFE_VERSION_RE = re.compile(r'^[0-9A-Za-z][0-9A-Za-z._+-]{0,63}$')
_SAFE_BUILD_RE = re.compile(r'^[0-9A-Za-z][0-9A-Za-z._-]{0,31}$')
_SHA256_RE = re.compile(r'^[0-9a-fA-F]{64}$')
_EDSIG_RE = re.compile(r'^[A-Za-z0-9+/=]{16,256}$')


class AppcastError(ValueError):
    """Raised when release metadata or artifact inputs are invalid."""


def compute_sha256_and_size(artifact_path):
    """Return `(sha256_hex, size_bytes)` for a regular release artifact."""
    path = Path(artifact_path)
    if not path.is_file() or path.is_symlink():
        raise AppcastError('发布产物文件不存在或不是普通文件: ' + str(path))
    digest = hashlib.sha256()
    total = 0
    with path.open('rb') as handle:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            digest.update(chunk)
            total += len(chunk)
    return digest.hexdigest(), total


def validate_cdn_base(cdn_base, *, allow_http=False):
    """Normalize and validate the domestic CDN release prefix URL."""
    raw = str(cdn_base or '').strip()
    if not raw:
        raise AppcastError('必须提供国内 CDN 下载地址前缀（--cdn-base）')
    parsed = urlsplit(raw)
    allowed_schemes = ('https', 'http') if allow_http else ('https',)
    if parsed.scheme not in allowed_schemes or not parsed.netloc:
        raise AppcastError('CDN 下载前缀必须是合法的 https:// URL: ' + raw)
    if parsed.query or parsed.fragment:
        raise AppcastError('CDN 下载前缀不应包含查询参数或片段: ' + raw)
    return raw.rstrip('/') + '/'


def render_notes_html(notes_text):
    """Convert plain/bulleted Chinese release notes into safe HTML with full escaping."""
    text = str(notes_text or '').replace('\r\n', '\n').replace('\r', '\n').strip()
    if not text:
        return '<p>常规稳定性与体验改进。</p>'
    blocks = []
    list_items = []

    def flush_list():
        if list_items:
            blocks.append('<ul>' + ''.join(f'<li>{item}</li>' for item in list_items) + '</ul>')
            list_items.clear()

    for raw_line in text.split('\n'):
        line = raw_line.strip()
        if not line:
            flush_list()
            continue
        if line.startswith(('- ', '* ', '• ')):
            list_items.append(html.escape(line[2:].strip(), quote=True))
        elif line.startswith('### '):
            flush_list()
            blocks.append('<h4>' + html.escape(line[4:].strip(), quote=True) + '</h4>')
        elif line.startswith('## '):
            flush_list()
            blocks.append('<h3>' + html.escape(line[3:].strip(), quote=True) + '</h3>')
        elif line.startswith('# '):
            flush_list()
            blocks.append('<h3>' + html.escape(line[2:].strip(), quote=True) + '</h3>')
        else:
            flush_list()
            blocks.append('<p>' + html.escape(line, quote=True) + '</p>')
    flush_list()
    return '\n'.join(blocks)


def build_release_entry(
    *,
    version,
    build,
    cdn_base,
    filename=None,
    artifact_path=None,
    size=None,
    sha256=None,
    min_macos=DEFAULT_MIN_MACOS,
    ed_signature=None,
    notes='',
    pub_date=None,
    channel=None,
    title_prefix='塔台',
    allow_http=False,
    require_ed_signature=False,
):
    """Validate inputs and construct a canonical release record."""
    ver = str(version or '').strip()
    bld = str(build or '').strip()
    if not _SAFE_VERSION_RE.match(ver):
        raise AppcastError('版本号格式不合法: ' + repr(ver))
    if not _SAFE_BUILD_RE.match(bld):
        raise AppcastError('构建号格式不合法: ' + repr(bld))

    base = validate_cdn_base(cdn_base, allow_http=allow_http)

    if artifact_path is not None:
        computed_sha, computed_size = compute_sha256_and_size(artifact_path)
        sha_val = sha256 or computed_sha
        size_val = computed_size if size is None else int(size)
        if sha256 and sha256.lower() != computed_sha.lower():
            raise AppcastError('传入的 SHA-256 与产物文件内容不一致')
        file_name = filename or Path(artifact_path).name
    else:
        if not filename or size is None or not sha256:
            raise AppcastError('未指定 --artifact 时必须同时提供 --filename、--size 和 --sha256')
        file_name = str(filename).strip()
        size_val = int(size)
        sha_val = str(sha256).strip().lower()

    if '/' in file_name or '\\' in file_name or file_name in ('', '.', '..'):
        raise AppcastError('产物文件名不合法: ' + repr(file_name))
    if size_val <= 0:
        raise AppcastError('产物字节大小必须大于 0')
    if not _SHA256_RE.match(sha_val):
        raise AppcastError('SHA-256 必须为 64 位十六进制字符串')

    sig = (str(ed_signature).strip() if ed_signature else None) or None
    if require_ed_signature and not sig:
        raise AppcastError('缺少 Sparkle EdDSA 签名（--ed-signature）')
    if sig is not None and not _EDSIG_RE.match(sig):
        raise AppcastError('Sparkle EdDSA 签名格式不合法（应为 Base64 字符串）')

    min_os = str(min_macos or DEFAULT_MIN_MACOS).strip()
    if not re.match(r'^\d+\.\d+(?:\.\d+)?$', min_os):
        raise AppcastError('最低 macOS 版本格式不合法: ' + repr(min_os))

    if pub_date:
        pub_str = str(pub_date).strip()
    else:
        pub_str = format_datetime(datetime.now(timezone.utc), usegmt=True)

    url = base + quote(file_name, safe='-._~')
    notes_raw = str(notes or '').strip()
    notes_html = render_notes_html(notes_raw)

    entry = {
        'title': f'{title_prefix} {ver}',
        'version': ver,
        'build': bld,
        'min_macos': min_os,
        'filename': file_name,
        'url': url,
        'size': size_val,
        'sha256': sha_val.lower(),
        'ed_signature': sig,
        'pub_date': pub_str,
        'notes': notes_raw,
        'notes_html': notes_html,
    }
    if channel:
        entry['channel'] = str(channel).strip()
    return entry


def merge_releases(new_entry, previous_releases=None):
    """Prepend `new_entry` and deduplicate by `(version, build, channel)`."""
    merged = [new_entry]
    seen = {(new_entry['version'], new_entry['build'], new_entry.get('channel') or '')}
    for item in (previous_releases or []):
        if not isinstance(item, dict):
            continue
        key = (
            str(item.get('version') or ''),
            str(item.get('build') or ''),
            str(item.get('channel') or ''),
        )
        if not key[0] or key in seen:
            continue
        seen.add(key)
        merged.append(item)
    return merged


def _indent_xml(elem, level=0):
    """Python 3.9 compatible XML pretty-printer (ET.indent exists in 3.9, keep deterministic)."""
    indent = '\n' + '  ' * level
    if len(elem):
        if not elem.text or not elem.text.strip():
            elem.text = indent + '  '
        for idx, child in enumerate(elem):
            _indent_xml(child, level + 1)
            if not child.tail or not child.tail.strip():
                child.tail = indent + ('  ' if idx + 1 < len(elem) else '')
    elif level and (not elem.tail or not elem.tail.strip()):
        elem.tail = indent


def render_appcast_xml(
    releases,
    *,
    channel_title=DEFAULT_PRODUCT_TITLE,
    channel_link='https://tatai.example.cn/',
    channel_description=DEFAULT_DESCRIPTION,
    language=DEFAULT_LANGUAGE,
):
    """Render a Sparkle 2 compatible RSS 2.0 XML string."""
    ET.register_namespace('sparkle', SPARKLE_NS)
    ET.register_namespace('dc', DC_NS)

    rss = ET.Element('rss', {'version': '2.0'})
    channel = ET.SubElement(rss, 'channel')
    ET.SubElement(channel, 'title').text = str(channel_title)
    ET.SubElement(channel, 'link').text = str(channel_link)
    ET.SubElement(channel, 'description').text = str(channel_description)
    ET.SubElement(channel, 'language').text = str(language)

    for rel in releases:
        item = ET.SubElement(channel, 'item')
        ET.SubElement(item, 'title').text = str(rel['title'])
        ET.SubElement(item, 'pubDate').text = str(rel['pub_date'])
        ET.SubElement(item, f'{{{SPARKLE_NS}}}version').text = str(rel['build'])
        ET.SubElement(item, f'{{{SPARKLE_NS}}}shortVersionString').text = str(rel['version'])
        ET.SubElement(item, f'{{{SPARKLE_NS}}}minimumSystemVersion').text = str(rel['min_macos'])
        if rel.get('channel'):
            ET.SubElement(item, f'{{{SPARKLE_NS}}}channel').text = str(rel['channel'])
        # ElementTree XML-escapes <description> text automatically so the embedded
        # HTML (already escaped per-line via html.escape) stays well-formed XML.
        ET.SubElement(item, 'description').text = str(rel['notes_html'])

        enclosure_attrs = {
            'url': str(rel['url']),
            'length': str(int(rel['size'])),
            'type': 'application/octet-stream',
            f'{{{SPARKLE_NS}}}os': 'macos',
        }
        if rel.get('ed_signature'):
            enclosure_attrs[f'{{{SPARKLE_NS}}}edSignature'] = str(rel['ed_signature'])
        ET.SubElement(item, 'enclosure', enclosure_attrs)

    _indent_xml(rss)
    body = ET.tostring(rss, encoding='unicode', xml_declaration=False)
    return '<?xml version="1.0" encoding="utf-8"?>\n' + body + '\n'


def build_release_manifest(
    releases,
    *,
    cdn_base,
    product_title=DEFAULT_PRODUCT_TITLE,
    homepage='https://tatai.example.cn/',
    appcast_url=None,
    channel='stable',
):
    """Build the JSON manifest consumed by the website and domestic CDN tooling."""
    latest = releases[0] if releases else None
    return {
        'schema': 1,
        'product': product_title,
        'channel': channel or 'stable',
        'homepage': homepage,
        'cdn_base_url': cdn_base,
        'appcast_url': appcast_url or (cdn_base.rstrip('/') + '/appcast.xml'),
        'generated_at': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
        'latest': latest,
        'releases': list(releases),
    }


def _atomic_write_text(path, content):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name('.' + target.name + '.tmp')
    tmp.write_text(content, encoding='utf-8')
    tmp.replace(target)


def build_parser():
    parser = argparse.ArgumentParser(
        description='生成兼容 Sparkle 2 的 appcast.xml 与国内 CDN release-manifest.json'
    )
    parser.add_argument('--artifact', type=Path, default=None, help='发布产物路径（.dmg 或 .zip）')
    parser.add_argument('--filename', default=None, help='产物文件名（默认取 --artifact 文件名）')
    parser.add_argument('--size', type=int, default=None, help='产物字节数（未传 --artifact 时必填）')
    parser.add_argument('--sha256', default=None, help='产物 SHA-256（未传 --artifact 时必填）')
    parser.add_argument('--version', required=True, help='人类可读版本号（sparkle:shortVersionString，如 1.0.0）')
    parser.add_argument('--build', required=True, help='递增构建号（sparkle:version，如 120）')
    parser.add_argument('--cdn-base', required=True, help='国内 CDN 下载前缀（如 https://dl.example.cn/releases/）')
    parser.add_argument('--min-macos', default=DEFAULT_MIN_MACOS, help='最低 macOS 系统版本（默认 13.0）')
    parser.add_argument('--ed-signature', default=None, help='Sparkle EdDSA 签名（sparkle:edSignature）')
    parser.add_argument('--require-ed-signature', action='store_true', help='正式发布时强制要求 --ed-signature')
    parser.add_argument('--notes', default='', help='中文更新日志文本')
    parser.add_argument('--notes-file', type=Path, default=None, help='中文更新日志文件路径（UTF-8）')
    parser.add_argument('--pub-date', default=None, help='RFC 2822 发布时间（默认当前 UTC）')
    parser.add_argument('--channel', default=None, help='可选 Sparkle 更新通道（如 beta）')
    parser.add_argument('--title', default=DEFAULT_PRODUCT_TITLE, help='更新源频道标题')
    parser.add_argument('--link', default='https://tatai.example.cn/', help='产品官网首页链接')
    parser.add_argument('--appcast-url', default=None, help='appcast.xml 线上 URL（写入 release-manifest.json）')
    parser.add_argument('--previous-manifest', type=Path, default=None, help='上一版 release-manifest.json，用于保留历史版本')
    parser.add_argument('--appcast-out', type=Path, required=True, help='输出 appcast.xml 路径')
    parser.add_argument('--manifest-out', type=Path, required=True, help='输出 release-manifest.json 路径')
    parser.add_argument('--allow-http', action='store_true', help='允许 http://（仅限本地测试）')
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        notes = args.notes
        if args.notes_file is not None:
            notes = args.notes_file.read_text(encoding='utf-8')
        previous_releases = []
        if args.previous_manifest is not None and args.previous_manifest.is_file():
            prev_obj = json.loads(args.previous_manifest.read_text(encoding='utf-8'))
            if isinstance(prev_obj, dict) and isinstance(prev_obj.get('releases'), list):
                previous_releases = prev_obj['releases']

        cdn_base = validate_cdn_base(args.cdn_base, allow_http=args.allow_http)
        entry = build_release_entry(
            version=args.version,
            build=args.build,
            cdn_base=cdn_base,
            filename=args.filename,
            artifact_path=args.artifact,
            size=args.size,
            sha256=args.sha256,
            min_macos=args.min_macos,
            ed_signature=args.ed_signature,
            notes=notes,
            pub_date=args.pub_date,
            channel=args.channel,
            allow_http=args.allow_http,
            require_ed_signature=args.require_ed_signature,
        )
        releases = merge_releases(entry, previous_releases)
        xml_text = render_appcast_xml(
            releases,
            channel_title=args.title,
            channel_link=args.link,
        )
        manifest = build_release_manifest(
            releases,
            cdn_base=cdn_base,
            product_title=args.title,
            homepage=args.link,
            appcast_url=args.appcast_url,
            channel=args.channel or 'stable',
        )
        _atomic_write_text(args.appcast_out, xml_text)
        _atomic_write_text(
            args.manifest_out,
            json.dumps(manifest, ensure_ascii=False, indent=2) + '\n',
        )
        print(json.dumps({
            'ok': True,
            'appcast': str(args.appcast_out),
            'manifest': str(args.manifest_out),
            'version': entry['version'],
            'build': entry['build'],
            'sha256': entry['sha256'],
            'size': entry['size'],
            'url': entry['url'],
            'releases_count': len(releases),
        }, ensure_ascii=False))
        return 0
    except (AppcastError, OSError, ValueError) as exc:
        print(json.dumps({'ok': False, 'error': str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
