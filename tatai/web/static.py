"""Static pages, icons and scripts served from assets/."""
from hashlib import sha256

from tatai import paths

PAGE = (paths.ASSETS_DIR / 'dashboard.html').read_text(encoding='utf-8')
FAVICON_ICO = (paths.ASSETS_DIR / 'favicon.ico').read_bytes()
APPLE_TOUCH_ICON_PNG = (paths.ASSETS_DIR / 'apple-touch-icon.png').read_bytes()
MERMAID_FRAME_HTML = (paths.ASSETS_DIR / 'mermaid-frame.html').read_bytes()
MERMAID_FRAME_JS = (paths.ASSETS_DIR / 'mermaid-frame.js').read_bytes()
MERMAID_FRAME_CSS = (paths.ASSETS_DIR / 'mermaid-frame.css').read_bytes()
VISUAL_SANDBOX_HTML = (paths.ASSETS_DIR / 'visual-sandbox.html').read_bytes()
VISUAL_SANDBOX_HASH = sha256(VISUAL_SANDBOX_HTML).hexdigest()[:16]
VISUAL_SANDBOX_HASHED_NAME = f'visual-sandbox-{VISUAL_SANDBOX_HASH}.html'
LOCAL_PAGE_BYTES = PAGE.replace(
    '<title>', f'<meta name="board-visual-sandbox" content="/{VISUAL_SANDBOX_HASHED_NAME}">\n<title>', 1,
).encode('utf-8')

VENDOR_SCRIPTS = {
    f'/assets/vendor/{name}': paths.ASSETS_DIR / 'vendor' / name
    for name in ('marked.umd.js', 'purify.min.js', 'mermaid.min.js')
}
