"""The page, brand icons, and vendored scripts the board serves, read from assets/ once at import."""
from tatai import paths

PAGE = (paths.ASSETS_DIR / 'dashboard.html').read_text(encoding='utf-8')
FAVICON_ICO = (paths.ASSETS_DIR / 'favicon.ico').read_bytes()
APPLE_TOUCH_ICON_PNG = (paths.ASSETS_DIR / 'apple-touch-icon.png').read_bytes()
VENDOR_SCRIPTS = {'/assets/vendor/marked.umd.js': (paths.ASSETS_DIR / 'vendor' / 'marked.umd.js').read_bytes(), '/assets/vendor/purify.min.js': (paths.ASSETS_DIR / 'vendor' / 'purify.min.js').read_bytes()}
