"""Secure in-web file and folder preview resolver for SessionBoard.

Resolves `file://` URIs, workspace-relative paths, bare CLI filenames, and
Antigravity brain artifact paths for an observed session while strictly
enforcing an allowlist of session/workspace roots plus a hard denylist for
credentials, keys, and board secrets.
"""
import base64
from collections import deque
import html as html_lib
import os
from pathlib import Path
import re
import stat
from urllib.parse import quote, unquote

UUID_RE = re.compile(r'^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$', re.IGNORECASE)
FILE_URI_PREFIX_RE = re.compile(r'^file://(?:localhost)?', re.IGNORECASE)
HASH_LINE_RE = re.compile(r'#L(\d+)(?:-L?(\d+))?$', re.IGNORECASE)
COLON_LINE_RE = re.compile(r':(\d+)(?::(\d+)|-(\d+))?$')
NATURAL_SPLIT_RE = re.compile(r'(\d+)')

ANTIGRAVITY_APP_DIRS = ('antigravity', 'antigravity-ide', 'antigravity-cli')
SKIP_WALK_DIRS = frozenset({
    '.git', 'node_modules', '.venv', 'venv', 'build', 'dist',
    'DerivedData', '__pycache__', '.next',
})
SENSITIVE_DIR_PARTS = frozenset({
    '.ssh', '.gnupg', '.aws', '.kube', 'Keychains', 'Cookies',
})
SENSITIVE_DIR_PARTS_LOWER = frozenset({'.ssh', '.gnupg', '.aws', '.kube'})
SENSITIVE_KEY_NAMES = frozenset({'id_rsa', 'id_ed25519', 'id_ecdsa', 'id_dsa'})
SENSITIVE_KEY_PREFIXES = ('id_rsa.', 'id_ed25519.', 'id_ecdsa.', 'id_dsa.')
SENSITIVE_CREDENTIAL_NAMES = frozenset({'.netrc', '.npmrc', '.pypirc', '.git-credentials'})
SENSITIVE_HISTORY_NAMES = frozenset({
    '.zsh_history',
    '.bash_history',
    '.sh_history',
    '.python_history',
    '.psql_history',
    '.mysql_history',
})
SENSITIVE_KEY_EXTS = frozenset({'.pem', '.key', '.p12', '.pfx', '.p8', '.jks', '.keystore', '.mobileprovision'})
HOME_SENSITIVE_REL_PREFIXES = (
    ('.codex', 'auth.json'),
    ('.claude', '.credentials.json'),
    ('.docker', 'config.json'),
    ('library', 'mail'),
    ('library', 'messages'),
    ('library', 'safari'),
    ('library', 'accounts'),
    ('library', 'identityservices'),
    ('library', 'application support', 'google', 'chrome'),
    ('library', 'application support', 'firefox'),
    ('library', 'application support', 'arc'),
)
BOARD_SECRET_FILES = frozenset({
    'token',
    'connector-token',
    'session-secret',
    'feishu-settings.json',
    'feishu-secret.json',
    'remote-settings.json',
    'auth-settings.json',
    'permissions.json',
    'approvals.json',
    'pinned-sessions.json',
    'confirmation-settings.json',
    'confirmation-pending.json',
})
BOARD_DB_EXTS = ('.sqlite3', '.sqlite3-wal', '.sqlite3-shm', '.db', '.db-wal', '.db-shm')

MARKDOWN_EXTS = frozenset({'.md', '.markdown', '.mdx'})
HTML_EXTS = frozenset({'.html', '.htm'})
MAX_HTML_BYTES = 1024 * 1024
MAX_HTML_ASSET_BYTES = 512 * 1024
MAX_HTML_BUNDLE_BYTES = 4 * 1024 * 1024
MAX_HTML_IFRAME_DEPTH = 3
_HTML_LINK_TAG_RE = re.compile(r'<link\b([^>]*?)/?>', re.IGNORECASE | re.DOTALL)
_HTML_SCRIPT_TAG_RE = re.compile(r'<script\b([^>]*?)>\s*</script\s*>', re.IGNORECASE | re.DOTALL)
_HTML_IFRAME_TAG_RE = re.compile(r'<iframe\b([^>]*?)>', re.IGNORECASE | re.DOTALL)
_HTML_SRC_ATTR_RE = re.compile(r'\s+\bsrc\s*=\s*(?:"[^"]*"|\'[^\']*\'|[^\s"\'=<>`]+)', re.IGNORECASE)
_HTML_ASSET_ATTR_RE = re.compile(
    r'(<(?:img|source|video|audio)\b[^>]*?\bsrc\s*=\s*)(["\'])([^"\']+)\2',
    re.IGNORECASE | re.DOTALL,
)
_HTML_ATTR_RE = re.compile(r'([a-zA-Z_:][\w:.-]*)\s*(?:=\s*(?:"([^"]*)"|\'([^\']*)\'|([^\s"\'=<>`]+)))?')
_CSS_URL_RE = re.compile(r'url\(\s*(["\']?)([^)"\']+)\1\s*\)', re.IGNORECASE)
_EXTERNAL_URL_RE = re.compile(r'^(?:[a-z][a-z0-9+.-]*:|//|#)', re.IGNORECASE)
_HTML_ASSET_SHIM = """<script>(function(){
var pending={},relays={},subdocCache={},seq=0;
function isRel(u){
  u=(u||'').trim();
  if(!u)return false;
  return /^file:\\/\\/(?:localhost)?\\//i.test(u)||!/^(?:[a-z][a-z0-9+.-]*:|\\/\\/|#)/i.test(u);
}
function joinRel(baseFile,rel){
  rel=(rel||'').trim();
  if(!baseFile||!rel||/^file:\\/\\//i.test(rel)||rel.charAt(0)==='/')return rel;
  var clean=baseFile.split('#')[0].split('?')[0];
  var slash=clean.lastIndexOf('/');
  if(slash<0)return rel;
  var parts=(clean.slice(0,slash+1)+rel).split('/'),out=[];
  for(var i=0;i<parts.length;i++){
    var p=parts[i];
    if(!p||p==='.')continue;
    if(p==='..'&&out.length&&out[out.length-1]!=='..')out.pop();
    else out.push(p);
  }
  return out.join('/');
}
function findChildBase(win){
  var frames=document.querySelectorAll('iframe');
  for(var i=0;i<frames.length;i++){
    try{if(frames[i].contentWindow===win)return frames[i].dataset.towerSrc||'';}catch(e){}
  }
  return '';
}
function req(el,attr){
  if(!el||(el.tagName!=='IMG'&&el.tagName!=='SOURCE'))return;
  var raw=el.getAttribute(attr);
  if(!isRel(raw)||el.dataset.towerAssetReq===raw)return;
  el.dataset.towerAssetReq=raw;
  var id=++seq;
  pending[id]=function(d){if(d&&d.dataUrl&&el.getAttribute(attr)===raw)el.setAttribute(attr,d.dataUrl);};
  try{window.parent.postMessage({type:'tower-preview-asset',reqId:id,path:raw},'*');}catch(e){}
}
function reqSubdoc(el,raw){
  raw=(raw||'').trim();
  if(!isRel(raw))return;
  el.dataset.towerSrc=raw;
  el.removeAttribute('data-tower-pending-src');
  if(subdocCache[raw]){el.srcdoc=subdocCache[raw];return;}
  var id=++seq;
  pending[id]=function(d){
    if(d&&d.html){
      subdocCache[raw]=d.html;
      if(el.dataset.towerSrc===raw)el.srcdoc=d.html;
    }
  };
  try{window.parent.postMessage({type:'tower-preview-subdoc',reqId:id,path:raw},'*');}catch(e){}
}
var iframeDesc=typeof HTMLIFrameElement!=='undefined'?Object.getOwnPropertyDescriptor(HTMLIFrameElement.prototype,'src'):null;
if(iframeDesc&&iframeDesc.set){
  Object.defineProperty(HTMLIFrameElement.prototype,'src',{
    configurable:true,
    enumerable:true,
    get:function(){return this.dataset.towerSrc||(iframeDesc.get?iframeDesc.get.call(this):'');},
    set:function(v){
      var s=String(v||'').trim();
      if(isRel(s)){
        try{this.removeAttribute('src');}catch(e){}
        reqSubdoc(this,s);
        return;
      }
      delete this.dataset.towerSrc;
      try{this.removeAttribute('srcdoc');}catch(e){}
      iframeDesc.set.call(this,v);
    }
  });
}
var origSetAttr=typeof Element!=='undefined'&&Element.prototype?Element.prototype.setAttribute:null;
if(origSetAttr){
  Element.prototype.setAttribute=function(name,value){
    if(this.tagName==='IFRAME'&&String(name||'').toLowerCase()==='src'&&isRel(String(value||''))){
      try{this.removeAttribute('src');}catch(e){}
      reqSubdoc(this,String(value||''));
      return;
    }
    return origSetAttr.call(this,name,value);
  };
}
window.addEventListener('message',function(ev){
  var d=ev&&ev.data;
  if(!d||typeof d.type!=='string')return;
  if(ev.source&&ev.source!==window&&ev.source!==window.parent){
    if(d.type==='tower-preview-navigate'&&typeof d.path==='string'){
      var np=joinRel(findChildBase(ev.source),d.path);
      try{window.parent.postMessage({type:'tower-preview-navigate',path:np},'*');}catch(e){}
      return;
    }
    if((d.type==='tower-preview-asset'||d.type==='tower-preview-subdoc')&&typeof d.path==='string'){
      var rid=++seq,rp=joinRel(findChildBase(ev.source),d.path);
      relays[rid]={win:ev.source,reqId:d.reqId};
      try{window.parent.postMessage({type:d.type,reqId:rid,path:rp},'*');}catch(e){}
      return;
    }
  }
  if(d.type!=='tower-preview-asset-reply'&&d.type!=='tower-preview-subdoc-reply')return;
  var rel=relays[d.reqId];
  if(rel){
    delete relays[d.reqId];
    var fwd=Object.assign({},d,{reqId:rel.reqId});
    try{rel.win.postMessage(fwd,'*');}catch(e){}
    return;
  }
  var cb=pending[d.reqId];delete pending[d.reqId];
  if(cb)cb(d);
});
function handleIframe(el){
  if(!el||el.tagName!=='IFRAME')return;
  var p=el.getAttribute('data-tower-pending-src');
  if(p){reqSubdoc(el,p);return;}
  var s=el.getAttribute('src');
  if(s&&isRel(s)&&!el.hasAttribute('srcdoc')){
    try{el.removeAttribute('src');}catch(e){}
    reqSubdoc(el,s);
  }
}
function scan(root){
  if(!root||!root.querySelectorAll)return;
  var imgs=root.querySelectorAll('img[src],source[src]');
  for(var i=0;i<imgs.length;i++)req(imgs[i],'src');
  var frames=root.querySelectorAll('iframe[src],iframe[data-tower-pending-src]');
  for(var j=0;j<frames.length;j++)handleIframe(frames[j]);
}
document.addEventListener('click',function(ev){
  var t=ev&&ev.target;
  var a=t&&t.closest?t.closest('a[href]'):null;
  if(!a)return;
  var raw=a.getAttribute('href');
  if(!isRel(raw))return;
  ev.preventDefault();
  try{window.parent.postMessage({type:'tower-preview-navigate',path:raw},'*');}catch(e){}
},true);
window.addEventListener('error',function(ev){
  var t=ev&&ev.target;
  if(t&&(t.tagName==='IMG'||t.tagName==='SOURCE'))req(t,'src');
},true);
var mo=new MutationObserver(function(muts){
  for(var i=0;i<muts.length;i++){
    var m=muts[i];
    if(m.type==='attributes'&&m.target){
      if(m.target.tagName==='IMG'||m.target.tagName==='SOURCE')req(m.target,'src');
      else if(m.target.tagName==='IFRAME')handleIframe(m.target);
    }else if(m.addedNodes){
      for(var j=0;j<m.addedNodes.length;j++){
        var n=m.addedNodes[j];
        if(n&&n.nodeType===1){
          if(n.tagName==='IMG'||n.tagName==='SOURCE')req(n,'src');
          else if(n.tagName==='IFRAME')handleIframe(n);
          scan(n);
        }
      }
    }
  }
});
function start(){
  scan(document);
  if(document.body)mo.observe(document.body,{subtree:true,childList:true,attributes:true,attributeFilter:['src','data-tower-pending-src']});
}
if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',start,{once:true});
else start();
})();</script>"""
IMAGE_MIME = {
    '.png': 'image/png',
    '.jpg': 'image/jpeg',
    '.jpeg': 'image/jpeg',
    '.webp': 'image/webp',
    '.gif': 'image/gif',
    '.svg': 'image/svg+xml',
    '.bmp': 'image/bmp',
    '.ico': 'image/x-icon',
}
IMAGE_EXTS = frozenset(IMAGE_MIME)
PDF_EXTS = frozenset({'.pdf'})
PPTX_EXTS = frozenset({'.pptx', '.ppsx', '.potx'})
PPTX_MIME = 'application/vnd.openxmlformats-officedocument.presentationml.presentation'
LANGUAGE_BY_EXT = {
    '.py': 'python', '.pyi': 'python',
    '.js': 'javascript', '.mjs': 'javascript', '.cjs': 'javascript',
    '.ts': 'typescript', '.mts': 'typescript', '.cts': 'typescript',
    '.tsx': 'tsx', '.jsx': 'jsx',
    '.json': 'json', '.jsonl': 'json',
    '.yaml': 'yaml', '.yml': 'yaml',
    '.toml': 'toml',
    '.csv': 'csv', '.tsv': 'tsv',
    '.log': 'log', '.txt': 'text',
    '.html': 'html', '.htm': 'html', '.xml': 'xml',
    '.css': 'css', '.scss': 'scss', '.less': 'less',
    '.swift': 'swift',
    '.kt': 'kotlin', '.kts': 'kotlin',
    '.java': 'java',
    '.go': 'go',
    '.rs': 'rust',
    '.c': 'c', '.h': 'c', '.cpp': 'cpp', '.cc': 'cpp', '.hpp': 'cpp',
    '.m': 'objc', '.mm': 'objcpp',
    '.sh': 'bash', '.bash': 'bash', '.zsh': 'zsh',
    '.sql': 'sql',
    '.rb': 'ruby', '.php': 'php',
    '.ini': 'ini', '.cfg': 'ini', '.conf': 'conf',
    '.plist': 'xml', '.xcconfig': 'ini', '.pbxproj': 'text',
    '.gitignore': 'text', '.gitattributes': 'text',
}
TEXT_NAMES = frozenset({
    'Makefile', 'Dockerfile', 'Podfile', 'Gemfile', 'Rakefile',
    'LICENSE', 'README', 'CHANGELOG', 'Procfile', 'Justfile',
})

MAX_MARKDOWN_BYTES = 1024 * 1024          # 1 MB
MAX_TEXT_BYTES = 512 * 1024               # 512 KB
MAX_IMAGE_BYTES = 20 * 1024 * 1024        # 20 MB
MAX_PDF_BYTES = 25 * 1024 * 1024          # 25 MB
MAX_PPTX_BYTES = 50 * 1024 * 1024         # 50 MB
MAX_RAW_BYTES = 25 * 1024 * 1024          # 25 MB
MAX_DIR_ENTRIES = 200
WALK_MAX_DEPTH = 6
WALK_MAX_ENTRIES = 4000
SVG_CSP = "default-src 'none'; style-src 'unsafe-inline'; sandbox"


def _resolve_safe(path):
    try:
        return Path(path).resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return Path(path)


def _is_relative_to(path, root):
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def parse_file_ref(raw_ref, *, home=None):
    """Parse raw path/URI into `(clean_ref, line_start, line_end, is_file_uri)`."""
    if not isinstance(raw_ref, str):
        raise ValueError('无效的文件路径')
    text = raw_ref.strip()
    if not text or '\x00' in text or len(text) > 4096:
        raise ValueError('无效的文件路径')

    line_start = None
    line_end = None
    is_file_uri = bool(FILE_URI_PREFIX_RE.match(text))

    hash_match = HASH_LINE_RE.search(text)
    if hash_match:
        line_start = max(1, int(hash_match.group(1)))
        line_end = max(line_start, int(hash_match.group(2))) if hash_match.group(2) else line_start
        text = text[:hash_match.start()]
    else:
        colon_match = COLON_LINE_RE.search(text)
        if colon_match and colon_match.start() > 0:
            candidate_prefix = text[:colon_match.start()]
            # Avoid mis-stripping a scheme like file:// when nothing follows
            if not candidate_prefix.endswith(':'):
                line_start = max(1, int(colon_match.group(1)))
                if colon_match.group(3):
                    line_end = max(line_start, int(colon_match.group(3)))
                else:
                    line_end = line_start
                text = candidate_prefix

    if is_file_uri:
        text = FILE_URI_PREFIX_RE.sub('', text, count=1)
        text = text.split('#', 1)[0].split('?', 1)[0]
        text = unquote(text)
        if not (text.startswith('/') or text == '~' or text.startswith('~/')):
            raise ValueError('无效的 file:// 路径')

    if text == '~' or text.startswith('~/'):
        home_path = Path(home) if home else Path.home()
        suffix = text[2:] if text.startswith('~/') else ''
        text = str(home_path / suffix) if suffix else str(home_path)

    if not text or '\x00' in text:
        raise ValueError('无效的文件路径')

    return text, line_start, line_end, is_file_uri


def safe_user_prefixes(*, home=None):
    """Standard safe user-home & temporary prefixes permitted for file previews."""
    home_path = Path(home) if home else Path.home()
    candidates = [
        home_path,
        Path('/tmp'),
        Path('/private/tmp'),
        Path('/var/folders'),
    ]
    seen = set()
    roots = []
    for item in candidates:
        resolved = _resolve_safe(item)
        if resolved not in seen:
            seen.add(resolved)
            roots.append(resolved)
    return roots


def _board_data_dirs(*, data_dir=None, home=None):
    """Return board data directories whose secrets must never be exposed by file preview."""
    board_dirs = []
    if data_dir is not None:
        board_dirs.append(Path(data_dir))
    else:
        try:
            from tatai import paths as _tatai_paths
        except ImportError:
            _tatai_paths = None
        if _tatai_paths is not None:
            board_dirs.append(Path(_tatai_paths.DATA_DIR))
    home_path = Path(home) if home else Path.home()
    try:
        from tatai import identity as _tatai_identity
    except ImportError:
        _tatai_identity = None
    parent = _tatai_identity.DATA_DIR_PARENT if _tatai_identity is not None else '.codex'
    name = _tatai_identity.DATA_DIR_NAME if _tatai_identity is not None else 'session-board-ui'
    default_dir = home_path / parent / name
    if default_dir not in board_dirs:
        board_dirs.append(default_dir)
    app_support_dir = home_path / 'Library' / 'Application Support' / 'Tatai'
    if app_support_dir not in board_dirs:
        board_dirs.append(app_support_dir)
    return board_dirs


def _is_hard_denied(resolved, *, data_dir=None, home=None):
    """Return True if `resolved` touches any sensitive directory, credential, key, privacy vault, or board secret."""
    parts = resolved.parts
    for part in parts:
        if part in SENSITIVE_DIR_PARTS or part.lower() in SENSITIVE_DIR_PARTS_LOWER:
            return True
        if part.lower().startswith('.local-credentials'):
            return True

    name = resolved.name
    lower = name.lower()
    if (
        lower.startswith('.env')
        or lower.startswith('.local-credentials')
        or lower in SENSITIVE_CREDENTIAL_NAMES
        or lower in SENSITIVE_HISTORY_NAMES
    ):
        return True
    if lower in SENSITIVE_KEY_NAMES or any(lower.startswith(prefix) for prefix in SENSITIVE_KEY_PREFIXES):
        return True
    if resolved.suffix.lower() in SENSITIVE_KEY_EXTS:
        return True

    resolved_home = _resolve_safe(Path(home) if home else Path.home())
    if _is_relative_to(resolved, resolved_home):
        rel_parts_lower = tuple(part.lower() for part in resolved.relative_to(resolved_home).parts)
        for prefix in HOME_SENSITIVE_REL_PREFIXES:
            if rel_parts_lower[:len(prefix)] == prefix:
                return True

    for bdir in _board_data_dirs(data_dir=data_dir, home=home):
        rbdir = _resolve_safe(bdir)
        if not _is_relative_to(resolved, rbdir):
            continue
        if _is_relative_to(resolved, rbdir / 'uploads') or _is_relative_to(resolved, rbdir / 'chat'):
            continue
        if resolved == rbdir / 'relay' or _is_relative_to(resolved, rbdir / 'relay'):
            return True
        if resolved.parent == rbdir and (
            lower in BOARD_SECRET_FILES
            or (lower.startswith('feishu-') and lower.endswith('.json'))
            or lower.startswith('tunnel-ed25519')
            or lower.endswith(BOARD_DB_EXTS)
        ):
            return True
    return False


def _within_same_base_prefix(base_dir, cand, prefixes, *, home=None):
    """Check whether relative `..` traversal from `base_dir` to `cand` stays in the same containment scope.

    When the most specific matching prefix is `$HOME`, scope containment to `base_dir`'s
    top-level child folder under `$HOME` so relative `..` cannot jump across unrelated
    top-level folders (e.g. `~/cdProjects/demo -> ../../Documents/...`).
    """
    if base_dir is None:
        return False
    matching = [p for p in prefixes if _is_relative_to(base_dir, p)]
    if not matching:
        return False
    best_prefix = max(matching, key=lambda p: len(p.parts))
    resolved_home = _resolve_safe(Path(home) if home else Path.home())
    if best_prefix == resolved_home:
        rel_parts = base_dir.relative_to(resolved_home).parts
        if not rel_parts:
            return False
        return _is_relative_to(cand, resolved_home / rel_parts[0])
    return _is_relative_to(cand, best_prefix)


def is_allowed_preview_path(resolved_path, allowed_roots, *, safe_prefixes=None, data_dir=None, home=None):
    """Verify `resolved_path` is not sensitive AND resides inside `allowed_roots` or `safe_prefixes`."""
    resolved = _resolve_safe(resolved_path)
    if _is_hard_denied(resolved, data_dir=data_dir, home=home):
        return False
    prefixes = safe_user_prefixes(home=home) if safe_prefixes is None else [_resolve_safe(p) for p in safe_prefixes]
    roots = [_resolve_safe(r) for r in (allowed_roots or []) if r is not None]
    return any(_is_relative_to(resolved, root) for root in (*roots, *prefixes))


def _find_repo_root(cwd_root, *, prefixes, home=None, data_dir=None):
    """Walk up from `cwd_root` to find the nearest enclosing `.git`/`.hg` repository root.

    Never returns `cwd_root` itself, `$HOME`, `/`, `/Users`, `/tmp`, or any hard-denied
    or out-of-prefix directory.
    """
    if cwd_root is None:
        return None
    resolved_cwd = _resolve_safe(cwd_root)
    resolved_home = _resolve_safe(Path(home) if home else Path.home())
    resolved_prefixes = [_resolve_safe(p) for p in (prefixes or ())]
    stop_roots = {
        resolved_home,
        _resolve_safe(Path('/')),
        _resolve_safe(Path('/Users')),
        _resolve_safe(Path('/tmp')),
        _resolve_safe(Path('/private/tmp')),
        *resolved_prefixes,
    }
    for cand in (resolved_cwd, *resolved_cwd.parents):
        if cand == cand.parent or cand in stop_roots:
            break
        if not any(_is_relative_to(cand, p) for p in resolved_prefixes):
            break
        if _is_hard_denied(cand, data_dir=data_dir, home=home):
            continue
        try:
            has_vcs = (cand / '.git').exists() or (cand / '.hg').is_dir()
        except OSError:
            has_vcs = False
        if has_vcs:
            return cand if cand != resolved_cwd else None
    return None


def session_roots(
    task,
    *,
    child_native_ids=(),
    gemini_home=None,
    uploads_dir=None,
    home=None,
    safe_prefixes=None,
    data_dir=None,
):
    """Collect session-owned search & allowlist roots `(cwd, project_root, brain_dirs, upload_dirs)`."""
    home_path = Path(home) if home else Path.home()
    gemini_base = Path(gemini_home) if gemini_home else (home_path / '.gemini')
    prefixes = safe_user_prefixes(home=home) if safe_prefixes is None else [_resolve_safe(p) for p in safe_prefixes]

    cwd_root = None
    raw_cwd = task.get('cwd') if isinstance(task, dict) else None
    if isinstance(raw_cwd, str) and raw_cwd.strip():
        cand = _resolve_safe(raw_cwd)
        if cand.is_dir():
            cwd_root = cand

    project_root = (
        _find_repo_root(cwd_root, prefixes=prefixes, home=home, data_dir=data_dir)
        if cwd_root is not None
        else None
    )

    brain_dirs = []
    seen_uids = []
    if isinstance(task, dict):
        native_id = task.get('native_session_id')
        if isinstance(native_id, str) and UUID_RE.fullmatch(native_id):
            seen_uids.append(native_id.lower())
    for cid in (child_native_ids or ()):
        if isinstance(cid, str) and UUID_RE.fullmatch(cid) and cid.lower() not in seen_uids:
            seen_uids.append(cid.lower())
    for uid in seen_uids:
        for app_dir in ANTIGRAVITY_APP_DIRS:
            cand = _resolve_safe(gemini_base / app_dir / 'brain' / uid)
            if cand.is_dir() and cand not in brain_dirs:
                brain_dirs.append(cand)

    upload_dirs = []
    if uploads_dir is not None and isinstance(task, dict):
        ubase = _resolve_safe(uploads_dir)
        for key in ('session_id', 'launch_id'):
            val = task.get(key)
            if isinstance(val, str) and UUID_RE.fullmatch(val):
                cand = _resolve_safe(ubase / val)
                if _is_relative_to(cand, ubase) and cand.is_dir() and cand not in upload_dirs:
                    upload_dirs.append(cand)

    allowed = []
    for item in ([cwd_root, project_root] + brain_dirs + upload_dirs):
        if item is not None and item not in allowed:
            allowed.append(item)
    return {
        'cwd': cwd_root,
        'project_root': project_root,
        'brain_dirs': brain_dirs,
        'upload_dirs': upload_dirs,
        'allowed_roots': allowed,
    }


def _bounded_bare_search(filename, roots, allowed_roots, *, safe_prefixes, data_dir, home):
    """Find the most recently modified exact filename match up to `WALK_MAX_DEPTH`."""
    candidates = [filename]
    if '%' in filename:
        unquoted = unquote(filename)
        if unquoted != filename and '/' not in unquoted:
            candidates.append(unquoted)
    wanted = set(candidates)

    matches = []
    visited = 0
    seen_dirs = set()

    for root in roots:
        if root is None or not root.is_dir():
            continue
        queue = deque([(root, 0)])
        while queue and visited < WALK_MAX_ENTRIES:
            current_dir, depth = queue.popleft()
            rdir = _resolve_safe(current_dir)
            if rdir in seen_dirs:
                continue
            seen_dirs.add(rdir)
            try:
                with os.scandir(rdir) as it:
                    entries = list(it)
            except OSError:
                continue
            for entry in entries:
                visited += 1
                if visited > WALK_MAX_ENTRIES:
                    break
                name = entry.name
                if name in SKIP_WALK_DIRS or name in SENSITIVE_DIR_PARTS or name.lower() in SENSITIVE_DIR_PARTS_LOWER:
                    continue
                if name.lower().startswith('.local-credentials'):
                    continue
                try:
                    is_link = entry.is_symlink()
                    is_dir = (not is_link) and entry.is_dir(follow_symlinks=False)
                except OSError:
                    continue
                if name in wanted:
                    resolved = _resolve_safe(entry.path)
                    if is_allowed_preview_path(resolved, allowed_roots, safe_prefixes=safe_prefixes, data_dir=data_dir, home=home):
                        try:
                            mtime = resolved.stat().st_mtime
                        except OSError:
                            mtime = 0.0
                        matches.append((mtime, resolved))
                if is_dir and depth < WALK_MAX_DEPTH and not _is_hard_denied(rdir / name, data_dir=data_dir, home=home):
                    queue.append((Path(entry.path), depth + 1))

    if not matches:
        return None
    matches.sort(key=lambda item: item[0], reverse=True)
    return matches[0][1]


def resolve_preview_path(
    raw_ref,
    task,
    *,
    base=None,
    child_native_ids=(),
    gemini_home=None,
    uploads_dir=None,
    data_dir=None,
    home=None,
    safe_prefixes=None,
):
    """Resolve `raw_ref` for `task` and enforce security checks.

    Returns `(resolved_path, line_start, line_end)`.
    Raises `ValueError` (400), `PermissionError` (403), or `FileNotFoundError` (404).
    """
    clean_ref, line_start, line_end, _ = parse_file_ref(raw_ref, home=home)
    prefixes = safe_user_prefixes(home=home) if safe_prefixes is None else [_resolve_safe(p) for p in safe_prefixes]
    roots_info = session_roots(
        task,
        child_native_ids=child_native_ids,
        gemini_home=gemini_home,
        uploads_dir=uploads_dir,
        home=home,
        safe_prefixes=prefixes,
        data_dir=data_dir,
    )
    allowed_roots = roots_info['allowed_roots']
    cwd_root = roots_info['cwd']
    cwd_allows_scoped_parent = (
        cwd_root is not None
        and roots_info.get('project_root') is None
        and not any(
            _is_relative_to(cwd_root, _resolve_safe(bd))
            for bd in _board_data_dirs(data_dir=data_dir, home=home)
        )
    )

    base_dir = None
    if isinstance(base, str) and base.strip():
        clean_base, _, _, _ = parse_file_ref(base, home=home)
        if os.path.isabs(clean_base):
            resolved_base = _resolve_safe(clean_base)
            if not is_allowed_preview_path(resolved_base, allowed_roots, safe_prefixes=prefixes, data_dir=data_dir, home=home):
                raise PermissionError('不允许预览此目录')
            if resolved_base.is_dir():
                base_dir = resolved_base
        else:
            if '\x00' in clean_base or clean_base.startswith('\\'):
                raise PermissionError('不允许预览此目录')
            base_has_parent = '..' in Path(clean_base.replace('\\', '/')).parts
            base_denied = False
            for root in allowed_roots:
                cand_base = _resolve_safe(root / clean_base)
                if _is_hard_denied(cand_base, data_dir=data_dir, home=home):
                    base_denied = True
                    continue
                if base_has_parent:
                    same_cwd_prefix = (
                        cwd_allows_scoped_parent
                        and root == cwd_root
                        and _within_same_base_prefix(root, cand_base, prefixes, home=home)
                    )
                    in_session_bounds = any(_is_relative_to(cand_base, ar) for ar in allowed_roots)
                    if not (in_session_bounds or same_cwd_prefix):
                        base_denied = True
                        continue
                if not is_allowed_preview_path(cand_base, allowed_roots, safe_prefixes=prefixes, data_dir=data_dir, home=home):
                    base_denied = True
                    continue
                if cand_base.is_dir():
                    base_dir = cand_base
                    break
            if base_dir is None and base_denied:
                raise PermissionError('不允许预览此目录')

    # Case 1: Absolute path
    if os.path.isabs(clean_ref):
        resolved = _resolve_safe(clean_ref)
        if not is_allowed_preview_path(resolved, allowed_roots, safe_prefixes=prefixes, data_dir=data_dir, home=home):
            raise PermissionError('不允许预览此路径')
        if not resolved.exists() and '%' in clean_ref:
            unquoted_abs = unquote(clean_ref)
            if '\x00' in unquoted_abs:
                raise ValueError('无效的文件路径')
            alt = _resolve_safe(unquoted_abs)
            if not is_allowed_preview_path(alt, allowed_roots, safe_prefixes=prefixes, data_dir=data_dir, home=home):
                raise PermissionError('不允许预览此路径')
            if alt.exists():
                resolved = alt
        if not resolved.exists():
            raise FileNotFoundError('文件或目录不存在')
        return resolved, line_start, line_end

    # Case 2: Relative path
    search_roots = []
    for item in ([base_dir] if base_dir else []) + allowed_roots:
        if item is not None and item not in search_roots:
            search_roots.append(item)

    if not search_roots:
        # Even without search roots, check if clean_ref (or unquoted form) is obviously a sensitive path/traversal
        for variant in (clean_ref, unquote(clean_ref) if '%' in clean_ref else clean_ref):
            if '\x00' in variant or os.path.isabs(variant):
                raise PermissionError('不允许预览此路径')
            probe = _resolve_safe(variant)
            if _is_hard_denied(probe, data_dir=data_dir, home=home) or '..' in Path(variant.replace('\\', '/')).parts:
                raise PermissionError('不允许预览此路径')
        raise FileNotFoundError('当前会话没有可解析的工作目录')

    denied = False

    rel_variants = [clean_ref]
    if '%' in clean_ref:
        unquoted_rel = unquote(clean_ref)
        if unquoted_rel != clean_ref:
            rel_variants.append(unquoted_rel)

    for rel in rel_variants:
        if '\x00' in rel or os.path.isabs(rel) or rel.startswith('\\'):
            denied = True
            continue
        rel_has_parent = '..' in Path(rel.replace('\\', '/')).parts
        for root in search_roots:
            cand = _resolve_safe(root / rel)
            if _is_hard_denied(cand, data_dir=data_dir, home=home):
                denied = True
                continue
            if rel_has_parent:
                # Relative `..` may stay inside the root, inside session-owned allowed_roots,
                # or within the same scoped prefix for `base_dir` or a non-Git custom folder `cwd`.
                same_base_prefix = (
                    (
                        (base_dir is not None and root == base_dir)
                        or (cwd_allows_scoped_parent and root == cwd_root)
                    )
                    and _within_same_base_prefix(root, cand, prefixes, home=home)
                )
                in_session_bounds = _is_relative_to(cand, root) or any(_is_relative_to(cand, ar) for ar in allowed_roots)
                if not (in_session_bounds or same_base_prefix):
                    denied = True
                    continue
            if not is_allowed_preview_path(cand, allowed_roots, safe_prefixes=prefixes, data_dir=data_dir, home=home):
                denied = True
                continue
            if cand.exists():
                return cand, line_start, line_end

    if denied:
        raise PermissionError('不允许预览此路径')

    # Case 3: Bare filename bounded search (e.g. `m1-ui-verification.md`, `01-cover.png`)
    if '/' not in clean_ref and '\\' not in clean_ref and clean_ref not in {'.', '..'}:
        # Deny bare sensitive filenames immediately even before walking
        if _is_hard_denied(search_roots[0] / clean_ref, data_dir=data_dir, home=home):
            raise PermissionError('不允许预览此路径')
        walk_roots = []
        for r in ([base_dir, roots_info['cwd'], roots_info.get('project_root')] + roots_info['brain_dirs']):
            if r is not None and r not in walk_roots:
                walk_roots.append(r)
        found = _bounded_bare_search(
            clean_ref,
            walk_roots,
            allowed_roots,
            safe_prefixes=prefixes,
            data_dir=data_dir,
            home=home,
        )
        if found is not None:
            return found, line_start, line_end

    raise FileNotFoundError('文件或目录不存在')


def _natural_key(name):
    return [int(part) if part.isdigit() else part.lower() for part in NATURAL_SPLIT_RE.split(name)]


def _raw_url(session_id, path_obj, *, download=False):
    url = f'/api/sessions/{session_id}/file-raw?path={quote(str(path_obj), safe="")}'
    return url + '&download=1' if download else url


def _read_regular_bounded(resolved, max_bytes):
    """Open `resolved` non-blockingly, verify it is a regular file, and read up to `max_bytes + 1` bytes.

    Prevents blocking DoS on FIFOs / device nodes and TOCTOU size bypasses.
    """
    flags = os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_CLOEXEC', 0)
    try:
        fd = os.open(str(resolved), flags)
    except (FileNotFoundError, IsADirectoryError):
        raise
    except OSError as exc:
        raise PermissionError('仅支持预览常规文件') from exc
    try:
        st = os.fstat(fd)
        if stat.S_ISDIR(st.st_mode):
            raise IsADirectoryError('不能直接读取目录原始字节')
        if not stat.S_ISREG(st.st_mode):
            raise PermissionError('仅支持预览常规文件')
        chunks = []
        remaining = max_bytes + 1
        while remaining > 0:
            piece = os.read(fd, min(65536, remaining))
            if not piece:
                break
            chunks.append(piece)
            remaining -= len(piece)
        return st, b''.join(chunks)
    finally:
        os.close(fd)


def _parse_html_attrs(attr_str):
    attrs = {}
    for m in _HTML_ATTR_RE.finditer(attr_str or ''):
        name = m.group(1).lower()
        val = m.group(2) if m.group(2) is not None else (m.group(3) if m.group(3) is not None else (m.group(4) or ''))
        attrs[name] = val
    return attrs


def _bundle_html_preview(
    html_text,
    html_path,
    *,
    allowed_roots=(),
    safe_prefixes=None,
    data_dir=None,
    home=None,
    _depth=0,
    _seen=None,
    _budget=None,
):
    """Inline authorized relative CSS/JS/small image/iframe HTML assets for sandboxed preview."""
    base_dir = html_path.parent
    seen = set(_seen or ())
    seen.add(_resolve_safe(html_path))
    budget = _budget if _budget is not None else [MAX_HTML_BUNDLE_BYTES - len(html_text.encode('utf-8', errors='ignore'))]

    def resolve_rel(raw_ref, rel_base=None):
        ref = (raw_ref or '').strip()
        if not ref or _EXTERNAL_URL_RE.match(ref):
            return None
        clean_ref = unquote(ref.split('#', 1)[0].split('?', 1)[0]).strip()
        if not clean_ref:
            return None
        cand = _resolve_safe((rel_base or base_dir) / clean_ref)
        if not is_allowed_preview_path(
            cand,
            allowed_roots,
            safe_prefixes=safe_prefixes,
            data_dir=data_dir,
            home=home,
        ):
            return None
        try:
            st = cand.stat()
            if not stat.S_ISREG(st.st_mode):
                return None
        except OSError:
            return None
        return cand

    def to_data_uri(cand, limit=MAX_HTML_ASSET_BYTES):
        if cand is None or budget[0] <= 0:
            return None
        try:
            st, data = _read_regular_bounded(cand, min(limit, budget[0]))
        except OSError:
            return None
        if len(data) > limit or len(data) > budget[0]:
            return None
        mime = IMAGE_MIME.get(cand.suffix.lower()) or 'application/octet-stream'
        b64 = base64.b64encode(data).decode('ascii')
        budget[0] -= len(b64)
        return f'data:{mime};base64,{b64}'

    def inline_css_urls(css_text, css_dir):
        def _repl(m):
            quote_ch = m.group(1) or ''
            ref = m.group(2)
            cand = resolve_rel(ref, rel_base=css_dir)
            uri = to_data_uri(cand)
            return f'url({quote_ch}{uri}{quote_ch})' if uri else m.group(0)
        return _CSS_URL_RE.sub(_repl, css_text)

    def _replace_link(m):
        attrs = _parse_html_attrs(m.group(1))
        rel = (attrs.get('rel') or '').lower()
        href = attrs.get('href') or ''
        if not href:
            return m.group(0)
        if 'stylesheet' in rel.split():
            cand = resolve_rel(href)
            if cand is not None and budget[0] > 0:
                try:
                    _, raw = _read_regular_bounded(cand, min(MAX_HTML_ASSET_BYTES, budget[0]))
                    if len(raw) <= MAX_HTML_ASSET_BYTES and len(raw) <= budget[0]:
                        css = raw.decode('utf-8', errors='replace')
                        css = inline_css_urls(css, cand.parent)
                        css = css.replace('</style', '<\\/style')
                        budget[0] -= len(css.encode('utf-8', errors='ignore'))
                        return f'<style data-inlined="{href}">\n{css}\n</style>'
                except OSError:
                    pass
        elif 'icon' in rel:
            cand = resolve_rel(href)
            uri = to_data_uri(cand, limit=128 * 1024)
            if uri:
                return f'<link rel="{rel}" href="{uri}">'
        return m.group(0)

    deferred_scripts = []

    def _replace_script(m):
        attrs = _parse_html_attrs(m.group(1))
        src = attrs.get('src') or ''
        if not src:
            return m.group(0)
        cand = resolve_rel(src)
        if cand is None or budget[0] <= 0:
            return m.group(0)
        try:
            _, raw = _read_regular_bounded(cand, min(MAX_HTML_ASSET_BYTES, budget[0]))
            if len(raw) > MAX_HTML_ASSET_BYTES or len(raw) > budget[0]:
                return m.group(0)
            js = raw.decode('utf-8', errors='replace').replace('</script', '<\\/script')
            budget[0] -= len(js.encode('utf-8', errors='ignore'))
            script_type = attrs.get('type')
            type_attr = f' type="{script_type}"' if script_type else ''
            tag = f'<script{type_attr} data-inlined="{src}">\n{js}\n</script>'
            if 'defer' in attrs or script_type == 'module':
                deferred_scripts.append(tag)
                return ''
            return tag
        except OSError:
            return m.group(0)

    def _replace_asset_attr(m):
        prefix, qch, ref = m.group(1), m.group(2), m.group(3)
        cand = resolve_rel(ref)
        uri = to_data_uri(cand)
        return f'{prefix}{qch}{uri}{qch}' if uri else m.group(0)

    def _replace_iframe(m):
        attr_str = m.group(1) or ''
        attrs = _parse_html_attrs(attr_str)
        if 'srcdoc' in attrs:
            return m.group(0)
        src = (attrs.get('src') or '').strip()
        if not src or _EXTERNAL_URL_RE.match(src):
            return m.group(0)
        rest_attrs = _HTML_SRC_ATTR_RE.sub('', attr_str)
        safe_src = html_lib.escape(src, quote=True)
        clean_src = unquote(src.split('#', 1)[0].split('?', 1)[0]).strip()
        if not clean_src or clean_src.startswith('/'):
            return f'<iframe{rest_attrs} data-tower-src="{safe_src}">'
        cand = resolve_rel(src)
        if (
            cand is not None
            and cand.suffix.lower() in HTML_EXTS
            and cand not in seen
            and _depth < MAX_HTML_IFRAME_DEPTH
            and budget[0] > 0
        ):
            try:
                _, raw = _read_regular_bounded(cand, min(MAX_HTML_BYTES, budget[0]))
                if len(raw) <= MAX_HTML_BYTES and len(raw) <= budget[0]:
                    sub_text = raw.decode('utf-8', errors='replace')
                    sub_budget = [budget[0] - len(raw)]
                    sub_bundled = _bundle_html_preview(
                        sub_text,
                        cand,
                        allowed_roots=allowed_roots,
                        safe_prefixes=safe_prefixes,
                        data_dir=data_dir,
                        home=home,
                        _depth=_depth + 1,
                        _seen=seen | {cand},
                        _budget=sub_budget,
                    )
                    escaped = html_lib.escape(sub_bundled, quote=True)
                    escaped_bytes = len(escaped.encode('utf-8', errors='ignore'))
                    if escaped_bytes <= budget[0]:
                        budget[0] -= escaped_bytes
                        return f'<iframe{rest_attrs} data-tower-src="{safe_src}" srcdoc="{escaped}">'
            except OSError:
                pass
        if cand is not None:
            return f'<iframe{rest_attrs} data-tower-src="{safe_src}" data-tower-pending-src="{safe_src}">'
        return f'<iframe{rest_attrs} data-tower-src="{safe_src}">'

    out = _HTML_LINK_TAG_RE.sub(_replace_link, html_text)
    out = _HTML_SCRIPT_TAG_RE.sub(_replace_script, out)
    out = _HTML_ASSET_ATTR_RE.sub(_replace_asset_attr, out)
    out = _HTML_IFRAME_TAG_RE.sub(_replace_iframe, out)

    if re.search(r'<head\b[^>]*>', out, re.IGNORECASE):
        out = re.sub(r'(<head\b[^>]*>)', r'\1\n' + _HTML_ASSET_SHIM, out, count=1, flags=re.IGNORECASE)
    else:
        out = _HTML_ASSET_SHIM + '\n' + out

    if deferred_scripts:
        joined = '\n'.join(deferred_scripts)
        if re.search(r'</body\s*>', out, re.IGNORECASE):
            out = re.sub(r'(</body\s*>)', lambda _: joined + '\n</body>', out, count=1, flags=re.IGNORECASE)
        else:
            out = out + '\n' + joined
    return out


def build_preview_payload(
    resolved_path,
    session_id,
    *,
    line_start=None,
    line_end=None,
    allowed_roots=(),
    safe_prefixes=None,
    data_dir=None,
    home=None,
):
    """Build the JSON preview payload for an already-authorized `resolved_path`."""
    resolved = _resolve_safe(resolved_path)
    prefixes = safe_user_prefixes(home=home) if safe_prefixes is None else [_resolve_safe(p) for p in safe_prefixes]
    resolved_home = _resolve_safe(Path(home) if home else Path.home())
    parent_cand = resolved.parent if resolved != resolved.parent and resolved != resolved_home else None
    parent_allowed = (
        parent_cand is not None
        and is_allowed_preview_path(
            parent_cand,
            allowed_roots,
            safe_prefixes=prefixes,
            data_dir=data_dir,
            home=home,
        )
    )
    parent_dir = str(parent_cand) if parent_allowed else None

    st = resolved.stat()
    if stat.S_ISDIR(st.st_mode):
        raw_entries = []
        try:
            with os.scandir(resolved) as it:
                for entry in it:
                    if entry.name.startswith('.'):
                        continue
                    entry_resolved = _resolve_safe(entry.path)
                    if not is_allowed_preview_path(
                        entry_resolved,
                        allowed_roots,
                        safe_prefixes=prefixes,
                        data_dir=data_dir,
                        home=home,
                    ):
                        continue
                    try:
                        entry_st = entry_resolved.stat()
                    except OSError:
                        continue
                    is_dir = stat.S_ISDIR(entry_st.st_mode)
                    if not is_dir and not stat.S_ISREG(entry_st.st_mode):
                        continue
                    ext = entry_resolved.suffix.lower()
                    is_image = (not is_dir) and (ext in IMAGE_EXTS)
                    raw_entries.append({
                        'name': entry.name,
                        'path': str(entry_resolved),
                        'is_dir': is_dir,
                        'size': 0 if is_dir else entry_st.st_size,
                        'mtime': entry_st.st_mtime,
                        'is_image': is_image,
                        'raw_url': _raw_url(session_id, entry_resolved) if is_image else None,
                    })
        except OSError as exc:
            raise PermissionError('无法读取目录内容') from exc
        raw_entries.sort(key=lambda item: (0 if item['is_dir'] else 1, _natural_key(item['name'])))
        total = len(raw_entries)
        return {
            'kind': 'directory',
            'name': resolved.name or str(resolved),
            'path': str(resolved),
            'dir': str(resolved),
            'parent_dir': parent_dir,
            'entries': raw_entries[:MAX_DIR_ENTRIES],
            'total': total,
            'truncated': total > MAX_DIR_ENTRIES,
        }

    if not stat.S_ISREG(st.st_mode):
        raise PermissionError('仅支持预览常规文件')

    size = st.st_size
    ext = resolved.suffix.lower()
    raw_url = _raw_url(session_id, resolved)
    download_url = _raw_url(session_id, resolved, download=True)

    if ext in MARKDOWN_EXTS:
        st, chunk = _read_regular_bounded(resolved, MAX_MARKDOWN_BYTES)
        size = st.st_size
        truncated = len(chunk) > MAX_MARKDOWN_BYTES
        text = chunk[:MAX_MARKDOWN_BYTES].decode('utf-8', errors='replace')
        payload = {
            'kind': 'markdown',
            'name': resolved.name,
            'path': str(resolved),
            'dir': parent_dir,
            'size': size,
            'content': text,
            'truncated': truncated,
            'raw_url': raw_url,
            'download_url': download_url,
        }
        if line_start is not None:
            payload['line_start'] = line_start
            payload['line_end'] = line_end or line_start
        return payload

    if ext in HTML_EXTS:
        st, chunk = _read_regular_bounded(resolved, MAX_HTML_BYTES)
        size = st.st_size
        truncated = len(chunk) > MAX_HTML_BYTES
        text = chunk[:MAX_HTML_BYTES].decode('utf-8', errors='replace')
        total_lines = len(text.splitlines()) if text else 0
        bundled = _bundle_html_preview(
            text,
            resolved,
            allowed_roots=allowed_roots,
            safe_prefixes=prefixes,
            data_dir=data_dir,
            home=home,
        )
        return {
            'kind': 'html',
            'name': resolved.name,
            'path': str(resolved),
            'dir': parent_dir,
            'size': size,
            'language': 'html',
            'content': text,
            'bundled_html': bundled,
            'total_lines': total_lines,
            'line_start': line_start,
            'line_end': line_end,
            'truncated': truncated,
            'raw_url': raw_url,
            'download_url': download_url,
        }

    if ext in IMAGE_EXTS and size <= MAX_IMAGE_BYTES:
        return {
            'kind': 'image',
            'name': resolved.name,
            'path': str(resolved),
            'dir': parent_dir,
            'size': size,
            'raw_url': raw_url,
            'download_url': download_url,
        }

    if ext in PDF_EXTS and size <= MAX_PDF_BYTES:
        return {
            'kind': 'pdf',
            'name': resolved.name,
            'path': str(resolved),
            'dir': parent_dir,
            'size': size,
            'raw_url': raw_url,
            'download_url': download_url,
        }

    if ext in PPTX_EXTS and size <= MAX_PPTX_BYTES:
        import pptx_preview
        try:
            parsed = pptx_preview.parse_pptx(resolved)
        except ValueError as exc:
            return {
                'kind': 'binary',
                'name': resolved.name,
                'path': str(resolved),
                'dir': parent_dir,
                'size': size,
                'download_url': download_url,
                'preview_error': str(exc),
            }
        return {
            'kind': 'pptx',
            'name': resolved.name,
            'path': str(resolved),
            'dir': parent_dir,
            'size': size,
            'width': parsed['width'],
            'height': parsed['height'],
            'total_slides': parsed['total_slides'],
            'truncated': parsed['truncated'],
            'slides': parsed['slides'],
            'media': parsed['media'],
            'content': parsed['content'],
            'raw_url': raw_url,
            'download_url': download_url,
        }

    # Text/code detection: known text extension/name OR no NUL byte in first 8 KB
    is_known_text = ext in LANGUAGE_BY_EXT or resolved.name in TEXT_NAMES
    st, chunk = _read_regular_bounded(resolved, MAX_TEXT_BYTES)
    size = st.st_size
    head = chunk[:8192]
    has_nul = b'\x00' in head
    if not has_nul and (is_known_text or (ext not in IMAGE_EXTS and ext not in PDF_EXTS and ext not in PPTX_EXTS)):
        truncated = len(chunk) > MAX_TEXT_BYTES
        text = chunk[:MAX_TEXT_BYTES].decode('utf-8', errors='replace')
        total_lines = len(text.splitlines()) if text else 0
        return {
            'kind': 'text',
            'name': resolved.name,
            'path': str(resolved),
            'dir': parent_dir,
            'size': size,
            'language': LANGUAGE_BY_EXT.get(ext, 'text'),
            'content': text,
            'total_lines': total_lines,
            'line_start': line_start,
            'line_end': line_end,
            'truncated': truncated,
            'raw_url': raw_url,
            'download_url': download_url,
        }

    return {
        'kind': 'binary',
        'name': resolved.name,
        'path': str(resolved),
        'dir': parent_dir,
        'size': size,
        'download_url': download_url,
    }


def _attachment_header(filename):
    ascii_fallback = re.sub(r'[^A-Za-z0-9._-]', '_', filename) or 'download'
    utf8_name = quote(filename, safe='')
    return f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\'\'{utf8_name}'


def read_raw_file(resolved_path, *, download=False):
    """Read raw bytes and safe response headers for `GET /api/sessions/<sid>/file-raw`.

    Returns `(data_bytes, content_type, extra_headers)`.
    Raises `IsADirectoryError` (400), `PermissionError` (403), or `OverflowError` (413).
    """
    resolved = _resolve_safe(resolved_path)
    st = resolved.stat()
    if stat.S_ISDIR(st.st_mode):
        raise IsADirectoryError('不能直接读取目录原始字节')
    if not stat.S_ISREG(st.st_mode):
        raise PermissionError('仅支持预览常规文件')
    ext = resolved.suffix.lower()
    raw_limit = MAX_PPTX_BYTES if (download and ext in PPTX_EXTS) else MAX_RAW_BYTES
    limit_mb = raw_limit // (1024 * 1024)
    if st.st_size > raw_limit:
        raise OverflowError(f'文件过大，超过 {limit_mb} MB 预览限制')
    _, data = _read_regular_bounded(resolved, raw_limit)
    if len(data) > raw_limit:
        raise OverflowError(f'文件过大，超过 {limit_mb} MB 预览限制')
    extra_headers = {}

    if download:
        content_type = (
            IMAGE_MIME.get(ext)
            or ('application/pdf' if ext in PDF_EXTS else None)
            or (PPTX_MIME if ext in PPTX_EXTS else 'application/octet-stream')
        )
        extra_headers['Content-Disposition'] = _attachment_header(resolved.name)
        if ext == '.svg':
            extra_headers['Content-Security-Policy'] = SVG_CSP
        elif ext not in IMAGE_MIME and ext not in PDF_EXTS:
            extra_headers['Content-Security-Policy'] = "default-src 'none'; sandbox"
        return data, content_type, extra_headers

    if ext in IMAGE_MIME:
        content_type = IMAGE_MIME[ext]
        if ext == '.svg':
            extra_headers['Content-Security-Policy'] = SVG_CSP
        return data, content_type, extra_headers

    if ext in PDF_EXTS:
        return data, 'application/pdf', extra_headers

    # Never serve arbitrary HTML/JS inline on the board origin
    extra_headers['Content-Disposition'] = _attachment_header(resolved.name)
    extra_headers['Content-Security-Policy'] = "default-src 'none'; sandbox"
    return data, 'application/octet-stream', extra_headers
