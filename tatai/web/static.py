"""The page and the vendored scripts the board serves, read from assets/ once at import."""
from tatai import paths

PAGE = (paths.ASSETS_DIR / 'dashboard.html').read_text(encoding='utf-8')
VENDOR_SCRIPTS = {'/assets/vendor/marked.umd.js': (paths.ASSETS_DIR / 'vendor' / 'marked.umd.js').read_bytes(), '/assets/vendor/purify.min.js': (paths.ASSETS_DIR / 'vendor' / 'purify.min.js').read_bytes()}
