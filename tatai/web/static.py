"""Static pages, icons and scripts served from assets/."""
from tatai import paths

PAGE = (paths.ASSETS_DIR / 'dashboard.html').read_text(encoding='utf-8')
FAVICON_ICO = (paths.ASSETS_DIR / 'favicon.ico').read_bytes()
APPLE_TOUCH_ICON_PNG = (paths.ASSETS_DIR / 'apple-touch-icon.png').read_bytes()
MERMAID_FRAME_HTML = (paths.ASSETS_DIR / 'mermaid-frame.html').read_bytes()
MERMAID_FRAME_JS = (paths.ASSETS_DIR / 'mermaid-frame.js').read_bytes()
MERMAID_FRAME_CSS = (paths.ASSETS_DIR / 'mermaid-frame.css').read_bytes()
VISUAL_SANDBOX_HTML = (paths.ASSETS_DIR / 'visual-sandbox.html').read_bytes()

VENDOR_SCRIPTS = {
    f'/assets/vendor/{name}': paths.ASSETS_DIR / 'vendor' / name
    for name in ('marked.umd.js', 'purify.min.js', 'mermaid.min.js')
}
